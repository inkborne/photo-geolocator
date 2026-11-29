"""HTTPS / 证书自保层。

为什么需要这个模块
------------------
真实踩到的现场（2026-11-02，一次运行里同样的错误出现 12 次）：

    SSLError(... [SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed:
             self-signed certificate (_ssl.c:1010))
    playwright: net::ERR_CERT_AUTHORITY_INVALID at https://graph.baidu.com/...

这不是网站坏了，而是本机 HTTPS 被**中间人**接管了：杀毒软件的「网页防护」、
公司上网网关、代理软件的 HTTPS 解密，都会现签一张自签证书再转发。
这类软件的根证书装在 **Windows 证书库**里，但 `requests` 只认 certifi 自带的那
一份（一堆公开 CA），两边不重合，于是全都验不过。

于是这里做三件事：
1. `apply()`：把 certifi + Windows 根证书合成一个 PEM，通过环境变量
   `REQUESTS_CA_BUNDLE` / `SSL_CERT_FILE` 交给 requests 与 urllib——绝大多数
   「杀软/企业网关解密」的情况，这一步就自动修好，用户什么都不用做。
2. `is_tls_error()`：认出这类错误，别再当成「网络抖动」重试三次白等 60 秒。
3. `explain()`：给一句能照做的中文，而不是把 OpenSSL 的原文糊到日志里。
"""
from __future__ import annotations

import hashlib
import os
import re
import socket
import ssl
import tempfile
import threading
from pathlib import Path

_LOCK = threading.Lock()
_CAP_LOCK = threading.Lock()      # _CAPTURED 的读改写要串行，别让并发线程重复抓
_STATE: dict = {"bundle": None, "certs": 0, "error": "", "applied": False, "extra_key": None}
_CAPTURED: set = set()          # 本进程已抓过证书的主机：同样的报告只出一次

# 这些关键词说明「对端证书不被信任」，不是超时、不是 DNS、不是 4xx
_TLS_MARKS = (
    "certificate_verify_failed",
    "sslcertverificationerror",
    "certificate verify failed",
    "self-signed certificate",
    "self signed certificate",
    "unable to get local issuer",
    "unable to verify the first certificate",
    "err_cert_authority_invalid",
    "err_cert_common_name_invalid",
    "err_cert_date_invalid",
    "err_cert_",
    # 中文兜底：revsearch._err_text 把证书错误压成一句中文后，
    # 英文关键词就配不上了，这里补上压缩文案里的词（C2 断链的兜底）
    "被本地拦截",
    "自签证书",
)

GUIDE = (
    "HTTPS 被本地拦截（对方出示的是自签证书）。常见于杀毒软件的网页防护、"
    "公司上网网关、代理软件的「HTTPS 解密」。"
    "已自动信任 Windows 证书库；若仍不通，按顺序试："
    "① 暂时关掉杀软的 HTTPS 扫描 / 代理的 MITM；"
    "② 把拦截软件的根证书导出成 .pem，在「设置 → 根证书」里选中它；"
    "③ 换一个网络（手机热点）再试。"
)


def is_tls_error(exc) -> bool:
    """是这个异常/这段文字属于「证书不被信任」吗？

    参数可以是异常对象，也可以是日志里的一段字符串——反搜那几家把错误
    先拼成了文本，两种都得认。
    """
    if exc is None:
        return False
    text = exc if isinstance(exc, str) else f"{type(exc).__name__}: {exc}"
    low = text.lower()
    return any(mark in low for mark in _TLS_MARKS)


def explain(exc=None) -> str:
    """一句话说清「为什么全挂了 + 怎么办」。"""
    if exc is not None and not is_tls_error(exc):
        return f"{type(exc).__name__}: {exc}"
    return GUIDE


def _count_pem(text: str) -> int:
    return text.count("-----BEGIN CERTIFICATE-----")


def _certifi_pem() -> str:
    try:
        import certifi

        return Path(certifi.where()).read_text(encoding="ascii", errors="ignore")
    except Exception:
        return ""


def windows_roots_pem() -> str:
    """Windows 证书库里的根证书（ROOT + 中间 CA），转成 PEM。

    非 Windows 上 `ssl.enum_certificates` 不存在，直接返回空串——
    调用方拼起来照样能用，只是少了这一部分。
    """
    enum = getattr(ssl, "enum_certificates", None)
    if enum is None:
        return ""
    out: list[str] = []
    seen: set[str] = set()
    for store in ("ROOT", "CA"):
        try:
            entries = enum(store)
        except Exception:
            continue
        for der, enc, _trust in entries:
            if enc != "x509_asn" or not der:
                continue
            try:
                pem = ssl.DER_cert_to_PEM_cert(der)
            except Exception:
                continue
            if pem in seen:
                continue
            seen.add(pem)
            out.append(pem)
    return "".join(out)


def _extra_pem(path: str) -> str:
    """用户自己指定的根证书：.pem/.crt 单文件，或装了一堆 .pem 的目录。"""
    p = (path or "").strip().strip('"')
    if not p:
        return ""
    try:
        target = Path(p).expanduser()
        if target.is_dir():
            chunks = []
            for f in sorted(target.glob("*")):
                if f.suffix.lower() in (".pem", ".crt", ".cer") and f.is_file():
                    chunks.append(f.read_text(encoding="utf-8", errors="ignore"))
            return "".join(chunks)
        if target.is_file():
            raw = target.read_bytes()
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = ""
            if "-----BEGIN CERTIFICATE-----" in text:
                return text
            # 用户很可能直接选了 .cer/.der：转一道
            try:
                return ssl.DER_cert_to_PEM_cert(raw)
            except Exception:
                return ""
    except Exception:
        return ""
    return ""


def ca_bundle(extra: str = "") -> Path | None:
    """certifi + Windows 根证书 (+ 用户根证书) 合并后的 PEM 路径。

    结果缓存到配置目录，同一份内容只算一次：`ssl.enum_certificates` 在
    证书多的机器上要几百毫秒，每次请求都算一遍纯属浪费。
    缓存键是 **extra 的内容哈希**（不是路径）：用户在同一路径换/删根证书后
    下一次必须重算，否则旧包继续生效，README 里「保存即生效」就成了空话。
    """
    with _LOCK:
        extra_pem = _extra_pem(extra)
        # 键带上 extra 内容：extra 变化（换证书/删证书）→ 键变 → 重算
        key = hashlib.sha256(extra_pem.encode("utf-8", "ignore")).hexdigest()
        cached = _STATE.get("bundle")
        if _STATE.get("extra_key") == key and cached and Path(cached).exists():
            return Path(cached)
        parts = [_certifi_pem(), windows_roots_pem(), extra_pem]
        body = "".join(p for p in parts if p)
        if not body:
            _STATE["error"] = "拿不到任何根证书"
            return None
        try:
            from .config import config_dir

            target = config_dir() / "ca-bundle.pem"
        except Exception:
            target = Path(tempfile.gettempdir()) / "geolocator-ca-bundle.pem"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            data = body.encode("ascii", errors="ignore")
            # 落盘判断按**内容**比对，不数 PEM 块数：根证书 A 换 B（块数一样）
            # 也必须重写，否则新证书永远不会被信任
            if not target.exists() or target.read_bytes() != data:
                tmp = target.with_suffix(".tmp")
                tmp.write_bytes(data)
                os.replace(tmp, target)
        except Exception as exc:
            _STATE["error"] = f"写临时 CA 包失败：{exc}"
            return None
        _STATE.update(bundle=str(target), certs=_count_pem(body), error="", extra_key=key)
        return target


def apply(cfg=None, extra: str = "") -> dict:
    """把合并后的 CA 包挂到进程环境变量上。返回一份状态，供日志/诊断用。

    故意让环境变量优先：用户自己在启动脚本里设了 `REQUESTS_CA_BUNDLE`，
    那是明确的意愿，不该被我们覆盖。
    """
    info = {"ok": False, "bundle": "", "certs": 0, "source": "", "error": ""}
    # SSL_CERT_FILE 也算「用户自己指了 CA」：probe / urllib 同样信它，
    # 不算进来会把用户的明确意愿覆盖掉
    env_set = any(os.environ.get(k) for k in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
                                              "SSL_CERT_FILE"))
    extra = str(extra or getattr(cfg, "ca_bundle", "") or "").strip() if (extra or cfg) else ""
    try:
        path = ca_bundle(extra)
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        _STATE["applied"] = True
        return info
    if path is None:
        info["error"] = _STATE.get("error") or "合并 CA 失败"
        _STATE["applied"] = True
        return info
    info["bundle"] = str(path)
    info["certs"] = _STATE.get("certs", 0)
    # 用户显式指定的根证书必须生效，哪怕环境变量已经设过
    if env_set and not extra:
        info["source"] = "env"
        info["ok"] = True
        _STATE["applied"] = True
        return info
    os.environ["REQUESTS_CA_BUNDLE"] = str(path)
    os.environ.setdefault("SSL_CERT_FILE", str(path))
    info["ok"] = True
    info["source"] = "merged"
    _STATE["applied"] = True
    return info


def _close_quiet(r) -> None:
    try:
        r.close()
    except Exception:
        pass


def abort_response(r) -> None:
    """把还在传输中的 HTTP 响应**立刻**掐断（取消时用）。

    为什么不能直接 `r.close()`（实测踩坑）：响应对象的缓冲读锁正被后台读
    线程握着，close() 要等那把锁——也就是等整段读完才返回，取消就被拖到
    超时才生效。这里直接对底层 socket `shutdown(SHUT_RDWR)`：后台线程的
    recv 立刻报错退出，服务端也看到连接断开、停止继续生成（不白烧 token）。
    只 shutdown 不 close：真正的 close 由后台线程自己收尾，避免跨线程抢锁。
    """
    sock = None
    try:
        raw = getattr(r, "raw", None)
        conn = getattr(raw, "_connection", None)
        sock = getattr(conn, "sock", None)
        if sock is None:
            fp = getattr(raw, "_fp", None)        # urllib3 持有的 http.client.HTTPResponse
            buf = getattr(fp, "fp", None)         # socket 的缓冲读层（锁就在这）
            io_ = getattr(buf, "raw", None)       # socket.SocketIO
            sock = getattr(io_, "_sock", None)
    except Exception:
        sock = None
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        return
    # 找不到底层 socket（响应还没握手完/测试替身）：close 丢给旁路线程做，
    # 别让持锁的读把取消卡住
    threading.Thread(target=_close_quiet, args=(r,), name="netsafe-abort",
                     daemon=True).start()


def _connect_limited(host: str, port: int, timeout: float):
    """连接（连带 DNS 解析）限时，返回已连接的 socket。

    `socket.create_connection` 内部的 getaddrinfo **不吃 timeout**：
    烂网络下解析能挂几十秒，抓证书/探测就成了卡死点。把连接丢到后台线程，
    主线程 join 等结果，超时就判失败（迟到的 socket 由线程自己收掉）。
    """
    box: dict = {}

    def work() -> None:
        try:
            sock = socket.create_connection((host, port), timeout=timeout)
        except BaseException as exc:  # noqa: BLE001 - 原样交回主线程判断
            box["err"] = exc
            return
        box["sock"] = sock
        if box.get("abandoned"):      # 主线程已放弃：迟到的连接就地关掉
            try:
                sock.close()
            except Exception:
                pass

    th = threading.Thread(target=work, name="netsafe-connect", daemon=True)
    th.start()
    th.join(max(1.0, float(timeout)) + 1.0)
    if "sock" in box:
        return box["sock"]
    if th.is_alive():
        box["abandoned"] = True
        late = box.get("sock")
        if late is not None:
            try:
                late.close()
            except Exception:
                pass
        raise TimeoutError(f"连接 {host}:{port} 超过 {timeout}s 无响应（含 DNS 解析）")
    raise box.get("err") or TimeoutError(f"连接 {host}:{port} 失败")


def capture_peer(host: str, timeout: float = 4.0, port: int = 443) -> dict:
    """把「正在拦截我们的那家伙」出示的证书拽下来。

    为什么需要：如果对方直接甩一张**自签**证书（不是「用某个受信根签发」），
    合并再多 CA 库也没用——那张证书本身必须被信任。可用户不知道它是谁发的、
    更不知道怎么导出。这里替用户做：不校验地握一次手，解析签发者，
    把 PEM 落到配置目录，用户认出是自己的杀软/代理后，到「设置 → 根证书」
    选它即可。**认不出来就别信**——那可能是真的劫持。

    返回 {ok, issuer, subject_cn, fingerprint, pem_path, error}。
    """
    out = {"ok": False, "issuer": "", "subject_cn": "", "fingerprint": "",
           "pem_path": "", "error": ""}
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        with _connect_limited(host, port, timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ss:
                der = ss.getpeercert(binary_form=True)
    except Exception as exc:                      # noqa: BLE001 - 抓证书不该抛
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out
    if not der:
        out["error"] = "对方没有出示证书"
        return out

    out["fingerprint"] = "sha256:" + hashlib.sha256(der).hexdigest()[:32]
    pem = ssl.DER_cert_to_PEM_cert(der)

    # stdlib 私有解析器：`_test_decode_cert` 只认文件，写个临时件换回 dict。
    # 私有 API 在 CPython 3.x 一直稳定存在，且这是唯一零依赖的解析路径；
    # 失败也不影响主流程，只是少了签发者名字。
    try:
        import tempfile

        with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False,
                                         encoding="ascii") as tf:
            tf.write(pem)
            tmp = tf.name
        try:
            info = ssl._ssl._test_decode_cert(tmp)   # type: ignore[attr-defined]
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass
        iss = dict(x[0] for x in info.get("issuer") or [])
        sub = dict(x[0] for x in info.get("subject") or [])
        out["issuer"] = iss.get("organizationName") or iss.get("commonName") or ""
        out["subject_cn"] = sub.get("commonName") or ""
    except Exception:
        pass

    # 落盘：文件名带主机，多个域名被拦时各自一张。
    # 主机名可能带端口/奇怪字符（"host:8443"、IPv6），直接拼文件名会出非法路径，
    # 统一替换成 [^\w.-] → _
    try:
        from .config import config_dir

        safe = re.sub(r"[^\w.-]", "_", str(host or "")) or "unknown"
        target = config_dir() / f"intercepted-{safe}.pem"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(pem, encoding="ascii")
        out["pem_path"] = str(target)
    except Exception:
        pass
    out["ok"] = True
    return out


def capture_report(host: str, again: bool = False) -> str:
    """给日志用的一段话：对方是谁、证书存哪了、下一步做什么。

    同一主机只报一次（LLM 重试、四家识图挨个失败时不重复刷）；
    `again=True` 强制再抓。抓不到返回空串，调用方按需跳过。
    """
    with _CAP_LOCK:
        if host in _CAPTURED and not again:
            return ""
    cap = capture_peer(host)
    if not cap["ok"]:
        # 只在**成功后**占坑：一次网络抖动就永久静音太亏，失败留着重试的机会
        return f"（连对方的证书都抓不到：{cap['error']}）"
    with _CAP_LOCK:
        _CAPTURED.add(host)
    who = cap.get("issuer") or cap.get("subject_cn") or "未知签发者"
    lines = [f"拦截方证书签发者：{who}（{cap.get('subject_cn') or host}，"
             f"指纹 {cap.get('fingerprint', '')[:24]}）"]
    if cap.get("pem_path"):
        lines.append(f"证书已存：{cap['pem_path']}")
        lines.append("如果这是你自己的杀软 / 代理软件，把上面这个 .pem 选进"
                     "「设置 → 根证书」就能用了；如果你不认识这个签发者，"
                     "先别信——查一下是哪个软件在动你的网络。")
    else:
        lines.append("（证书没能存盘，手动导出后填进「设置 → 根证书」）")
    return "\n".join(lines)


def status() -> dict:
    return dict(_STATE)


def _verify_source() -> str | None:
    """与 apply() **实际生效**一致的校验来源：env 设了就用 env 的，否则用合并包。

    probe 直连却只信合并包时，用户 env 里指了自己的 CA 而合并包不含它，
    握手必然失败——纯 HTTP 的搜狗这类引擎也会被一起跳过（误伤）。
    """
    for k in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "SSL_CERT_FILE"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    bundle = _STATE.get("bundle")
    return str(bundle) if bundle and Path(bundle).exists() else None


def probe(host: str, timeout: float = 2.5, port: int = 443) -> tuple[str, str]:
    """握手一次，判断「能不能正常说 HTTPS」。返回 (结论, 说明)。

    结论三态：
      ok   —— 证书链验得过，后面该发请求就发
      tls  —— 被中间人接管（自签证书）：后面四家识图**一定**同样失败，
              再挨个试只是每家白等 90 秒
      down —— 连不上（离线 / DNS / 防火墙）
    只握手不请求，成本约 0.2~0.5 秒，换掉的是最坏情况下的六分钟。
    """
    try:
        src = _verify_source()
        if src and Path(src).exists():
            ctx = ssl.create_default_context(cafile=src)
        else:
            ctx = ssl.create_default_context()
        with _connect_limited(host, port, timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ss:
                ss.getpeercert()
        return "ok", ""
    except Exception as exc:                      # noqa: BLE001 - 探测不该抛
        if is_tls_error(exc):
            return "tls", f"{type(exc).__name__}: {exc}"
        return "down", f"{type(exc).__name__}: {exc}"


def reset_cache() -> None:
    """测试用：假装这个进程还没算过。"""
    with _LOCK:
        _STATE.update(bundle=None, certs=0, error="", applied=False, extra_key=None)
