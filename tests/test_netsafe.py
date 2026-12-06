"""证书被拦截时的行为。

现场（2026-11-02 一次运行）：同样的自签证书错误在日志里出现 12 次，LLM 还
重试了 3 次、白等 7 秒，最后结论只到国别——用户完全不知道该怎么办。

这里钉住四件事：
1. 认得出「证书不被信任」（requests 的 SSLError 文本 + playwright 的 ERR_CERT_*）
2. 合成的 CA 包真的包含 certifi 与 Windows 证书库，并且能交给 requests
3. 证书错误**不重试**，一次就说清楚
4. 用户自己指的根证书会被并进包里
"""
import os
import ssl
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import netsafe

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


PEM = "-----BEGIN CERTIFICATE-----"


def main() -> int:
    print("1) 错误识别")

    class SSLErrorLike(Exception):
        pass

    ssl_text = (
        "HTTPSConnectionPool(host='api.deepseek.com', port=443): Max retries exceeded "
        "with url: /chat/completions (Caused by SSLError(SSLCertVerificationError(1, "
        "'[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
        "self-signed certificate (_ssl.c:1010)')))"
    )
    check("requests 的自签证书原文", netsafe.is_tls_error(SSLErrorLike(ssl_text)))
    check("playwright 的 ERR_CERT_AUTHORITY_INVALID",
          netsafe.is_tls_error("Error: net::ERR_CERT_AUTHORITY_INVALID at https://st.so.com/"))
    check("ERR_CERT_COMMON_NAME_INVALID",
          netsafe.is_tls_error("net::ERR_CERT_COMMON_NAME_INVALID"))
    check("超时不算证书问题", not netsafe.is_tls_error("ReadTimeout: 连接超时"))
    check("404 不算证书问题", not netsafe.is_tls_error("HTTPError: 404 Client Error"))
    check("None 不算", not netsafe.is_tls_error(None))
    check("中文说明指向可操作的入口", "根证书" in netsafe.GUIDE and "杀毒" in netsafe.GUIDE)
    check("非证书异常原样返回", "ReadTimeout" in netsafe.explain(RuntimeError("ReadTimeout")))

    print("2) CA 包合并")
    netsafe.reset_cache()
    path = netsafe.ca_bundle()
    check("拿到了 CA 包路径", path is not None and Path(path).exists(), str(path))
    body = Path(path).read_text(encoding="ascii", errors="ignore") if path else ""
    n_all = body.count(PEM)
    check("包里有证书", n_all > 50, f"{n_all} 张")

    import certifi

    n_certifi = Path(certifi.where()).read_text(encoding="ascii", errors="ignore").count(PEM)
    roots = netsafe.windows_roots_pem()
    if roots or os.name == "nt":
        check("Windows 证书库被并进来了", n_all > n_certifi, f"{n_all} vs certifi {n_certifi}")

    # 用户手填的根证书（这里拿 certifi 的第一张冒充）：必须出现在包里
    first = ""
    ci = Path(certifi.where()).read_text(encoding="ascii", errors="ignore")
    if PEM in ci:
        first = ci[ci.index(PEM): ci.index("-----END CERTIFICATE-----") + 25] + "\n"
    with tempfile.TemporaryDirectory() as tmp:
        extra = Path(tmp) / "corp-root.pem"
        extra.write_text(first, encoding="ascii")
        netsafe.reset_cache()
        p2 = netsafe.ca_bundle(str(extra))
        n2 = Path(p2).read_text(encoding="ascii", errors="ignore").count(PEM) if p2 else 0
        check("自定义根证书并进了包", n2 == n_all + 1, f"{n2} vs {n_all}")
        # 目录形式也要认
        netsafe.reset_cache()
        p3 = netsafe.ca_bundle(str(Path(tmp)))
        check("也接受目录（装着一堆 .pem）", p3 is not None and Path(p3).exists())
        netsafe.reset_cache()
        check("不存在的路径不炸", netsafe.ca_bundle(str(Path(tmp) / "nope.pem")) is not None)

    print("3) apply 把包交给 requests")
    old = {k: os.environ.get(k) for k in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "CURL_CA_BUNDLE")}
    for k in old:
        os.environ.pop(k, None)
    netsafe.reset_cache()
    info = netsafe.apply()
    check("apply 成功", info.get("ok") is True, str(info))
    check("环境变量已设上", bool(os.environ.get("REQUESTS_CA_BUNDLE")), os.environ.get("REQUESTS_CA_BUNDLE", ""))
    check("路径真的存在", Path(os.environ.get("REQUESTS_CA_BUNDLE", "")).exists())

    import requests

    s = requests.Session()
    merged = s.merge_environment_settings("https://api.deepseek.com", {}, None, None, None)
    check("requests 会用它校验", os.path.abspath(str(merged.get("verify"))) ==
          os.path.abspath(os.environ["REQUESTS_CA_BUNDLE"]), str(merged.get("verify")))

    # 用户自己在环境里指定了 CA：不该被覆盖
    os.environ["REQUESTS_CA_BUNDLE"] = "C:/custom/ca.pem"
    netsafe.reset_cache()
    info2 = netsafe.apply()
    check("已有环境变量时不覆盖", os.environ["REQUESTS_CA_BUNDLE"] == "C:/custom/ca.pem"
          and info2.get("source") == "env", str(info2))
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    netsafe.reset_cache()

    print("4) 握手探测给出三态")
    check("连不上的端口判 down",
          netsafe.probe("127.0.0.1", timeout=0.4, port=9)[0] == "down")

    class FakeCtx:
        def wrap_socket(self, sock, server_hostname=None):
            raise ssl.SSLCertVerificationError(
                1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
                   "self-signed certificate (_ssl.c:1010)")

    class FakeConn:
        def __enter__(self):
            return object()

        def __exit__(self, *a):
            return False

    real_ctx, real_conn = netsafe.ssl.create_default_context, netsafe.socket.create_connection
    netsafe.ssl.create_default_context = lambda **kw: FakeCtx()
    netsafe.socket.create_connection = lambda *a, **kw: FakeConn()
    try:
        verdict, why = netsafe.probe("graph.baidu.com")
    finally:
        netsafe.ssl.create_default_context, netsafe.socket.create_connection = real_ctx, real_conn
    check("自签证书判 tls", verdict == "tls", verdict)
    check("探测把原始错误带出来", "self-signed" in why, why[:60])

    print("5) 证书错误不重试")
    from app import llm as llmmod
    from app.config import Config

    calls = []

    class Boom(Exception):
        pass

    def fake_post(*a, **kw):
        calls.append(1)
        raise llmmod.requests.exceptions.SSLError(ssl_text)

    real_post = llmmod.requests.post
    llmmod.requests.post = fake_post
    logs = []
    try:
        client = llmmod.LLM(Config(api_key="sk-test", base_url="https://api.deepseek.com",
                                   model="deepseek-flash"),
                            logger=lambda m, l="info": logs.append((l, m)))
        err = None
        try:
            client._post("https://api.deepseek.com/chat/completions", "sk-test",
                         {"model": "deepseek-flash", "messages": []}, 30)
        except llmmod.LLMError as exc:
            err = exc
        check("抛的是 LLMError", err is not None, "没抛")
        check("只请求了 1 次（原来 3 次）", len(calls) == 1, f"{len(calls)} 次")
        check("报错里带修复建议", bool(err) and "根证书" in str(err), str(err)[:80] if err else "")
    finally:
        llmmod.requests.post = real_post

    print("6) 抓拦截方证书")
    netsafe._CAPTURED.clear()
    cap = netsafe.capture_peer("api.deepseek.com")
    check("真实握手能抓到证书", cap.get("ok") is True, str(cap)[:80])
    check("签发者解析出来了", bool(cap.get("issuer")), str(cap.get("issuer")))
    check("指纹算出来了", (cap.get("fingerprint") or "").startswith("sha256:"))
    check("PEM 落到了配置目录",
          cap.get("pem_path") and Path(cap["pem_path"]).exists()
          and PEM in Path(cap["pem_path"]).read_text(encoding="ascii"),
          str(cap.get("pem_path")))
    rep = netsafe.capture_report("api.deepseek.com", again=True)
    check("报告指得到 .pem 路径", ".pem" in rep and "设置 → 根证书" in rep, rep[:80])
    check("同一主机第二次不再刷", netsafe.capture_report("api.deepseek.com") == "")
    # 假装被拦：伪造一次握手，验证「抓不到时不炸、抓到时内容完整」
    class FakeSS:
        def getpeercert(self, binary_form=False):
            import certifi as _c

            text = Path(_c.where()).read_text(encoding="ascii", errors="ignore")
            first = text[text.index(PEM): text.index("-----END CERTIFICATE-----") + 25]
            return ssl.PEM_cert_to_DER_cert(first)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    class FakeSSLContext:
        def __init__(self, *a, **kw):
            pass

        def wrap_socket(self, sock, server_hostname=None):
            return FakeSS()

    real_sc, real_cc = netsafe.ssl.SSLContext, netsafe.socket.create_connection
    netsafe.ssl.SSLContext = FakeSSLContext
    netsafe.socket.create_connection = lambda *a, **kw: FakeConn()
    try:
        cap2 = netsafe.capture_peer("graph.baidu.com")
    finally:
        netsafe.ssl.SSLContext, netsafe.socket.create_connection = real_sc, real_cc
    check("伪造握手也能走完全程", cap2.get("ok") is True, str(cap2)[:80])
    check("伪造路径下文件照存", bool(cap2.get("pem_path")))

    print("7) 中文压缩文案也能认出证书拦截（C2 兜底回归）")
    check("「HTTPS 被本地拦截（自签证书）」认得出",
          netsafe.is_tls_error("HTTPS 被本地拦截（自签证书）"))
    check("单独「自签证书」认得出", netsafe.is_tls_error("网关出示的是自签证书，验不过"))
    check("普通中文报错不误判", not netsafe.is_tls_error("搜狗没返回相似图"))

    print("8) 换/删根证书保存即生效（C3 回归）")
    # 用带唯一标记的假 PEM 当根证书：块数恒为 1，换的只是内容——
    # 正是旧代码「只数 PEM 块数」栽的场景。标记带连字符，真实 base64 里不可能出现
    fake_a = "-----BEGIN CERTIFICATE-----\nQQ-FAKE-ROOT-A\n-----END CERTIFICATE-----\n"
    fake_b = "-----BEGIN CERTIFICATE-----\nQQ-FAKE-ROOT-B\n-----END CERTIFICATE-----\n"
    with tempfile.TemporaryDirectory() as tmp:
        f = Path(tmp) / "root.pem"
        f.write_text(fake_a, encoding="ascii")
        netsafe.reset_cache()
        pa = netsafe.ca_bundle(str(f))
        body_a = Path(pa).read_text(encoding="ascii", errors="ignore") if pa else ""
        check("A 并进了包", "QQ-FAKE-ROOT-A" in body_a, str(pa))
        # 不 reset 缓存：缓存键必须带 extra 的**内容**，路径没变内容变了要重算
        f.write_text(fake_b, encoding="ascii")
        pb = netsafe.ca_bundle(str(f))
        body_b = Path(pb).read_text(encoding="ascii", errors="ignore") if pb else ""
        check("同块数换证书也生效（内容比对，不数块数）",
              "QQ-FAKE-ROOT-B" in body_b and "QQ-FAKE-ROOT-A" not in body_b)
        f.unlink()                       # 删除根证书
        pc = netsafe.ca_bundle(str(f))
        body_c = Path(pc).read_text(encoding="ascii", errors="ignore") if pc else ""
        check("删除根证书后包里不再有",
              "QQ-FAKE-ROOT-A" not in body_c and "QQ-FAKE-ROOT-B" not in body_c)
    netsafe.reset_cache()

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
