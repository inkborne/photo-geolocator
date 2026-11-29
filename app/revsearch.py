"""反向图片搜索：百度识图 / 必应视觉搜索 / 搜狗识图 / 360 识图。

四家的上传方式不一样，各按各的来：
  · 百度  —— 只能开浏览器点上传（裸 HTTP 会被 Reject）
  · 必应  —— 同样得开浏览器；国内版没上传入口，先探测再决定
  · 搜狗  —— 有可用的 HTTP 上传口（`pic/upload_pic.jsp`），返回一张公网图床地址，
             再拿这个地址去 `ris?query=` 取结果页，结果直接渲染在 HTML 里，不用开浏览器
  · 360   —— 表单提交被页面 JS 接管，只能开浏览器；结果页是服务端渲染的

产出：结果页截图、相似图缩略图列表（含来源站）、页面给出的语义标签。

`reverse_search()` 是给 pipeline 用的编排层：默认「先百度，没结果再必应」；
`all` 是「火力全开」，四家全跑、来源轮流合并。
"""
from __future__ import annotations

import html
import io
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests
from PIL import Image

from . import netsafe

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)

# 一把全局锁包住「redirect 临时目录 → restore」全程（C4）。
# 旧写法三个引擎各一把锁，但 TEMP/TMP 环境变量是**进程级**的：
# 跨引擎并发时 A 改了 TEMP、B 还没 restore，两边互相污染。
# 合成一把后，浏览器引擎（百度/必应/360）整个会话串行，进程级状态不再交错。
_browser_lock = threading.Lock()


_TAG_RE = re.compile(r"图中可能[是包]含?[：:]?\s*(\S.{0,39})$")
# 结果页上的按钮/标签，不是内容
_CHROME = {"全部", "图书", "相似图片", "辅 助", "辅助", "模 式", "模式", "识图一下", "文字提取", "知道啦"}


def _site(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
        return host.replace("www.", "")
    except Exception:
        return ""


def _site_from_title(title: str) -> str:
    """从「标题 - 站点」里猜站点名。

    360 和搜狗的相似图**不给来源页 URL**，只在标题尾巴上挂站名：
    「拉萨纪念碑摄影图__建筑摄影_..._昵图网nipic.com」「…伊朗旅游攻略 - 蚂蜂窝」。
    不猜的话，合并后这几十条就成了「一线索无出处」，票数完全用不上。
    猜错也只是少一票，不会把结论带反，所以宁可猜。
    """
    t = str(title or "").strip()
    if not t:
        return ""
    for sep in (" - ", "－", "_", "__", "|", "｜"):
        if sep in t:
            tail = t.rsplit(sep, 1)[-1].strip()
            if 2 <= len(tail) <= 20 and not re.search(r"[，。！？；、,]", tail):
                return tail
    return ""


def split_zones(body: str) -> dict:
    """把百度识图结果页正文切成三块，因为这三块的可信度差着一个数量级。

    现场案例（青岛海军博物馆那张）：页面写着"图中可能是百色起义纪念碑"，
    百度随即拿这句话去搜了一圈商品的——于是「相关商品」里全是
    "4K广西百色起义纪念馆纪念碑…右江风景航拍视频素材"、"天坛公园+中国国家博物馆手机智能讲解"。
    模型把它们当成了"独立出现的互证"，把 1900 公里外的百色定成了答案。

    实际上商品区是**标签的回声**：标签说是 A，商品就都是 A。拿它去印证 A
    属于循环论证，证据价值为零。真正独立的是「图片来源」——那是 24 张相似图各自
    出处页面的标题，来自不同的人、不同的站，才有票数意义。

    三块的边界靠页面上固定的分区标题定位：
        相关商品 … 图片来源 … 相似图片
    """
    lines = [ln.strip() for ln in str(body or "").splitlines()]
    lines = [ln for ln in lines if ln and ln not in _CHROME]

    tags = []
    for ln in lines:
        m = _TAG_RE.match(ln)
        if m:
            tags.append(m.group(1).strip())

    def idx(word: str) -> int:
        for i, ln in enumerate(lines):
            if ln == word or ln.startswith(word):
                return i
        return -1

    i_prod, i_src, i_end = idx("相关商品"), idx("图片来源"), idx("相似图片")

    # 商品区：相关商品 → 图片来源。缺边界就当作没有，宁可少给也不要把广告当证据。
    products: list[str] = []
    if i_prod >= 0 and i_src > i_prod:
        products = [ln for ln in lines[i_prod + 1:i_src]
                    if not re.fullmatch(r"[￥¥]?\s*[\d.]+", ln)]

    # 来源区：图片来源 → 相似图片。排布是「标题 / 站点」交替，
    # 站点行都很短且不含标点，用它把标题配对出来。
    sources: list[dict] = []
    if i_src >= 0:
        zone = lines[i_src + 1: i_end if i_end > i_src else len(lines)]
        for ln in zone:
            short = len(ln) <= 6 and not re.search(r"[。，,、！!？?（）()《》]", ln) and not re.search(r"\d", ln)
            if short and sources:
                sources[-1]["site"] = ln
            elif short and not sources:
                continue          # 开头孤零零的站点名，扔掉
            else:
                sources.append({"title": ln, "site": ""})
    return {"tags": tags, "products": products, "sources": sources}


def _abs_url(u, base: str) -> str:
    """缩略图地址补全成绝对 URL（C6）。

    `//host/x` 这种协议相对地址直接丢给 requests 会炸（症状：报告里
    「有 24 条结果但没图」）；相对路径也按引擎页面的 base 解析出来。
    """
    s = str(u or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        return "https:" + s
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:", s):
        return s                      # 已带 scheme（http/https/data…）
    try:
        return urljoin(base, s)
    except Exception:
        return s


def _fetch_thumb(url: str, session: requests.Session, timeout: int = 12,
                 referer: str = "https://graph.baidu.com/") -> Image.Image | None:
    """抓一张缩略图。缩略图是**第三方不可信输入**：限量读，别整包吃进内存。"""
    cap = 8 * 1024 * 1024             # 8MB：任何缩略图都够了，再大多半是把我们当下载器
    r = None
    try:
        r = session.get(url, headers={"User-Agent": UA, "Referer": referer},
                        timeout=timeout, stream=True)
        if r.status_code != 200:
            return None
        try:
            if int(r.headers.get("Content-Length") or 0) > cap:
                return None
        except Exception:
            pass
        chunks: list[bytes] = []
        got = 0
        for chunk in r.iter_content(65536):
            if not chunk:
                continue
            chunks.append(chunk)
            got += len(chunk)
            if got > cap:
                return None
        data = b"".join(chunks)
        if len(data) > 800:
            im = Image.open(io.BytesIO(data))
            return im.convert("RGB")
    except Exception:
        return None
    finally:
        if r is not None:
            try:
                r.close()
            except Exception:
                pass
    return None


def _stopped(cancel) -> bool:
    """「是否已取消」。容忍 Event / 可调用对象 / None。"""
    try:
        if cancel is None:
            return False
        if hasattr(cancel, "is_set"):
            return bool(cancel.is_set())
        return bool(cancel())
    except Exception:
        return False


def _err_text(exc) -> str:
    """给用户看的一行失败原因。

    证书不被信任时 OpenSSL 原文有 4 行长，四家引擎各抄一遍就是满屏红字，
    而这四行讲的是**同一件事**。这里压成一句，完整原文仍留在报告里。
    """
    if netsafe.is_tls_error(exc):
        return "HTTPS 被本地拦截（自签证书）"
    return f"{type(exc).__name__}: {exc}"


def _wait_url(page, pattern, seconds: int, log, cancel, label: str = "结果页",
              beat: int = 10) -> bool:
    """等页面跳到结果页，但这段时间里**必须有声**。

    用一整段 `wait_for_url(timeout=90_000)` 的写法，用户在界面上看到的是
    「上传图片…」之后整整 90 秒一动不动——分不清是慢还是死。
    这里切成 1 秒一片，每 10 秒报一次「还在等」，取消也能 1 秒内生效。
    """
    total = max(1, int(seconds))
    waited = 0
    while waited < total:
        if _stopped(cancel):
            return False
        try:
            page.wait_for_url(pattern, timeout=1000)
            return True
        except Exception:
            pass
        waited += 1
        if beat and waited % beat == 0 and waited < total:
            log(f"{label}还没出来，已等 {waited}s（最长 {total}s）…", "info")
    return False


def _upload(page, handle, image_path: Path, timeout_s: int, log) -> None:
    """点开上传。给 set_input_files 带上超时，别让它无限期挂住。

    页面上的 change 事件常常同步发一个上传 XHR：网络一卡，这次调用就一起卡，
    而它默认没有上限。
    """
    budget = max(8, min(int(timeout_s or 60), 30))
    try:
        handle.set_input_files(str(image_path), timeout=budget * 1000)
    except TypeError:                    # 老版本 playwright 不认 timeout
        handle.set_input_files(str(image_path))


def _session(proxy: str = "") -> requests.Session:
    s = requests.Session()
    p = (proxy or "").strip()
    if p:
        p = p if "://" in p else "http://" + p
        s.proxies = {"http": p, "https": p}
    return s


def _launch_kwargs(chrome_path: str, proxy: str) -> dict:
    """两个引擎共用的浏览器启动参数。

    proxy 只填 127.0.0.1:7890 时 playwright 认不出协议，得自己补 http://。
    """
    kw: dict = {
        "headless": True,
        "args": ["--disable-blink-features=AutomationControlled"],
        "timeout": 30000,
    }
    if proxy:
        kw["proxy"] = {"server": proxy if "://" in proxy else "http://" + proxy}
    else:
        kw["args"].append("--no-proxy-server")
    if chrome_path and Path(chrome_path).exists():
        kw["executable_path"] = chrome_path
    else:
        kw["channel"] = "chrome"      # Chrome for Testing / 系统装的路由到默认通道
    return kw


def _temp_redirect(out_dir: Path):
    """把 playwright 的临时目录指到工作目录下，返回还原函数。

    playwright 会在系统 TEMP 下建 artifacts 目录；TEMP 不可写（受限账户/加固系统）时
    直接抛 EPERM。os.environ / tempfile.tempdir 是进程级的，用完必须还原，
    否则后面所有临时文件都会落到 runs\\.pwtmp，越攒越多。
    """
    old_env = {var: os.environ.get(var) for var in ("TEMP", "TMP", "TMPDIR")}
    old_tempdir = tempfile.tempdir

    def restore() -> None:
        for var, val in old_env.items():
            if val is None:
                os.environ.pop(var, None)
            else:
                os.environ[var] = val
        tempfile.tempdir = old_tempdir

    try:
        # resolve：TEMP 会被 Chrome 的 crashpad 子进程继承，
        # 相对路径在那个进程里解析不到，浏览器会 self-terminate
        tmp = (out_dir.parent / ".pwtmp").resolve()
        tmp.mkdir(parents=True, exist_ok=True)
        for var in old_env:
            os.environ[var] = str(tmp)
        tempfile.tempdir = str(tmp)
    except Exception:
        pass
    return restore


def baidu_reverse(image_path: Path, out_dir: Path, chrome_path: str = "",
                  max_similar: int = 24, timeout_s: int = 90, logger=None,
                  proxy: str = "", cancel=None) -> dict:
    """对一张图跑百度识图。返回 dict（status / similar / tags / screenshot / error）。

    cancel 会在这条链路的几个卡口上检查：开浏览器前、进结果页后、滚动时、
    每张缩略图下载前。不接的话点了「停止」要等浏览器跑完 + 24 张图串行下完
    才有反应，用户会以为按钮坏了。
    """
    log = logger or (lambda m, l="info": None)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem = image_path.stem
    shot = out_dir / f"{stem}_baidu.png"
    result: dict = {"engine": "baidu", "status": "failed", "similar": [], "tags": [],
                    "screenshot": "", "tls_blocked": False}
    if _stopped(cancel):
        result["status"] = "cancelled"
        return result

    with _browser_lock:  # 浏览器实例不要并发；临时目录是进程级的，全程一把锁
        restore_env = _temp_redirect(out_dir)
        browser = None

        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            result["error"] = f"playwright 未安装：{exc}"
            log(result["error"], "error")
            restore_env()
            return result

        captured: list[dict] = []
        jumped = False

        def on_response(resp):
            if "graph.baidu.com/ajax/pcsimi" not in resp.url:
                return
            try:
                payload = resp.json()
            except Exception:
                return
            try:
                items = payload["data"]["list"]
            except Exception:
                return
            # 坏载荷能炸穿整个反搜阶段（C1）：挂在 playwright 事件回调里的异常
            # 会在**下一次 API 调用时重抛**，百度整轮以莫名错误报废。
            # 非 dict 元素直接丢；thumb/src 一律 str 归一，dict/list 转字符串
            # 后也能安全进 set 去重（unhashable TypeError 的根源）。
            if not isinstance(items, list):
                return
            for it in items or []:
                if not isinstance(it, dict):
                    continue
                thumb = _abs_url(str(it.get("thumbUrl") or ""), "https://graph.baidu.com/")
                src = str(it.get("fromUrl") or "")
                # 标题/描述字段名各版本不一，能捞到哪个算哪个——
                # 「故宫太和殿」这七个字比两轮推理都硬，扔了太可惜
                title = ""
                for k in ("desc", "title", "keyword", "word", "name"):
                    v = it.get(k)
                    if isinstance(v, str) and v.strip():
                        title = v.strip()[:120]
                        break
                if thumb:
                    captured.append({"thumb": thumb, "from": src, "site": _site(src), "title": title})

        try:
            if _stopped(cancel):
                result["status"] = "cancelled"
                log("已取消，反搜不再启动浏览器", "warn")
                return result
            with sync_playwright() as p:
                browser = p.chromium.launch(**_launch_kwargs(chrome_path, proxy))
                ctx = browser.new_context(
                    user_agent=UA,
                    viewport={"width": 1440, "height": 900},
                    locale="zh-CN",
                )
                page = ctx.new_page()
                page.on("response", on_response)
                log("打开百度识图…")
                page.goto("https://graph.baidu.com/pcpage/index?tpl_from=pc", wait_until="domcontentloaded", timeout=timeout_s * 1000)
                if _stopped(cancel):
                    result["status"] = "cancelled"
                    log("已取消，停在结果页之前", "warn")
                    return result
                inp = page.query_selector("input[type=file]")
                if inp is None:
                    page.wait_for_timeout(2500)
                    inp = page.query_selector("input[type=file]")
                if inp is None:
                    result["error"] = "页面上找不到上传控件（百度可能改版或需要验证）"
                    log(result["error"], "error")
                    try:
                        page.screenshot(path=str(shot))
                        result["screenshot"] = str(shot)
                    except Exception:
                        pass
                    result["status"] = "blocked"
                    browser.close()
                    browser = None
                    return result

                log("上传图片…")
                _upload(page, inp, image_path, timeout_s, log)

                # 等跳转到结果页
                if _wait_url(page, re.compile(r"graph\.baidu\.com/s"), timeout_s, log, cancel,
                             label="百度结果页"):
                    jumped = True
                elif _stopped(cancel):
                    result["status"] = "cancelled"
                    log("已取消，百度不再继续", "warn")
                    return result
                else:
                    log("没等到结果页跳转，可能触发验证码", "warn")

                # 滚动两次，多拿一些相似图
                for _ in range(2):
                    if _stopped(cancel):
                        break
                    try:
                        page.mouse.wheel(0, 2400)
                        page.wait_for_timeout(1500)
                    except Exception:
                        break

                # 取消置位后不再写截图：点了「停止」还落盘，报告里会多出一张
                # 用户没见过的图（C6）
                if not _stopped(cancel):
                    try:
                        page.wait_for_timeout(1200)
                        page.screenshot(path=str(shot), full_page=False)
                        result["screenshot"] = str(shot)
                    except Exception:
                        pass

                # 页面上可能的语义标签（"图中可能包含…"）
                try:
                    body = page.inner_text("body") if page.query_selector("body") else ""
                except Exception:
                    body = ""
                zones = split_zones(body)
                if zones["tags"]:
                    result["tags"] = zones["tags"]
                result["products"] = zones["products"]
                result["sources"] = zones["sources"]
                # 正文只保留「标签 + 图片来源」两段。
                # 商品区是标签的回声，留在正文里等于给模型递了一份假互证材料。
                head = body.split("相关商品")[0] if "相关商品" in body else body
                tail = "\n".join(
                    f"{s['title']}" + (f" —— {s['site']}" if s["site"] else "")
                    for s in zones["sources"]
                )
                result["page_excerpt"] = (head + ("\n图片来源\n" + tail if tail else ""))[:4000]
                browser.close()
                browser = None

            # 只有真进了结果页（或至少抓到相似图）才算成功；
            # 否则多半是被验证码拦了，别在报告里写成「ok，0 张相似图」。
            if jumped or captured:
                result["status"] = "ok"
            else:
                result["status"] = "blocked" if result.get("screenshot") else "empty"
                result["error"] = result.get("error") or "没进到结果页（可能触发了百度验证码）"
        except Exception as exc:
            # tls_blocked 按**原始异常**判定写入（C2）：error 里存的是压缩文案，
            # 拿它去配 netsafe 的英文关键词永远配不上，跨模块契约就断在这里
            result["tls_blocked"] = netsafe.is_tls_error(exc)
            result["error"] = _err_text(exc)
            log(f"百度识图失败：{exc}", "warn")
            return result
        finally:
            restore_env()
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass

    # 下载缩略图拼图
    if captured:
        session = _session(proxy)
        try:
            # 去重段也套一层 try（C1）：captured 来自页面回调，字段已 str 归一，
            # 但坏数据再冒出来也不能让它穿出 reverse_search——all 模式下
            # 搜狗/360/必应会全部不再跑。
            seen, items = set(), []
            try:
                for c in captured:
                    key = str(c.get("thumb") or "")
                    if not key or key in seen:
                        continue
                    seen.add(key)
                    items.append(c)
                    if len(items) >= max_similar:
                        break
            except Exception as exc:
                log(f"缩略图去重失败（跳过下载）：{exc}", "warn")
                items = []
            log(f"相似图 {len(items)} 张，正在下载缩略图…")
            thumbs = []
            total = len(items)
            for i, it in enumerate(items, 1):
                if _stopped(cancel):
                    log(f"已取消缩略图下载（{i - 1}/{total}）", "warn")
                    break
                im = _fetch_thumb(it["thumb"], session)
                thumbs.append({"image": im, "site": it["site"], "from": it["from"], "title": it.get("title", "")})
                # 串行下载，最坏 24×12 秒；不给进度的话日志会安静一分钟，看着像卡死
                if i % 6 == 0 or i == total:
                    log(f"缩略图 {i}/{total}")
            if not thumbs and _stopped(cancel):
                result["status"] = "cancelled"
            result["similar"] = [
                {"site": t["site"], "from": t["from"], "title": t["title"], "ok": t["image"] is not None} for t in thumbs
            ]
            result["_thumbs"] = thumbs
        finally:
            try:
                session.close()      # Session 用完就关，别攒 socket
            except Exception:
                pass
    return result

# ---------------------------------------------------------------- 必应视觉搜索
#
# 入口比百度麻烦：必应没有独立的视觉搜索页了（visualsearch 会 302 到宣传页），
# 上传控件藏在图片搜索结果页搜索框的相机图标里。而**国内版根本没有相机图标**——
# cn.bing.com 把 iss=sbi 相关 URL 全都 302 回普通图片搜索页，搜索框里只剩麦克风。
# 所以先发一个轻量 HTTP 探测：跳走了就直接判不可用，
# 别为了一个注定失败的入口去启动浏览器白等十几秒。
BING_SBI_URL = (
    "https://www.bing.com/images/search?view=detailv2&iss=sbi"
    "&FORM=SBIIDP&sbisrc=ImgPicker&idpbck=1&mkt=en-us"
)
BING_FALLBACK_URL = "https://www.bing.com/images/search?q=image&form=HDRSC2&mkt=en-us"

# 上传控件在不同版本里挂在不同位置，按可能性从高到低试
_BING_FILE_SELECTORS = (
    "input[type=file]",
    "#sb_sbi input[type=file]",
    "#img_file",
    "input[accept*='image']",
)
# 相机图标：点了才会把上传面板塞进 DOM 的版本
_BING_CAMERA_SELECTORS = (
    "#sb_sbi",
    "label[for='sb_sbi']",
    "a[aria-label='Visual Search']",
    "div.b_searchboxForm a[aria-label*='isual']",
)


# 探测阶段的**网络失败**标记：断线/证书错不是「国内版没有上传入口」，
# 上层按它把 status 记成 failed 并保留原文案，别误导用户去填代理（C6）
_NET_ERR_PREFIX = "网络错误："


def _bing_reachable(proxy: str = "", timeout: int = 10) -> tuple[bool, str]:
    """必应视觉搜索在当前网络下是否还有上传入口。返回 (可用, 说明)。

    说明以 `_NET_ERR_PREFIX` 开头时含义是「探测请求本身没发出去/没回来」，
    不是入口缺失。
    """
    session = _session(proxy)
    try:
        r = session.get(
            BING_SBI_URL,
            headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
            timeout=(10, timeout),
            allow_redirects=True,
        )
    except Exception as exc:
        return False, f"{_NET_ERR_PREFIX}{type(exc).__name__}: {exc}"
    finally:
        try:
            session.close()
        except Exception:
            pass
    if "iss=sbi" in (r.url or "").lower():
        return True, r.url
    # 中国区会跳成 ".../images/search?q=世界旅游胜地&form=HDRSC2"
    return False, f"被重定向到普通图片搜索（{r.url[:80]}）"


def _find_file_input(page):
    for sel in _BING_FILE_SELECTORS:
        try:
            el = page.query_selector(sel)
        except Exception:
            el = None
        if el is not None:
            return el
    return None


def _bing_items(page, limit: int = 40) -> list[dict]:
    """结果页的相似图。每个 a.iusc 的 m 属性是一段 JSON，比解析 DOM 文本稳得多。"""
    try:
        nodes = page.query_selector_all("a.iusc")
    except Exception:
        nodes = []
    out: list[dict] = []
    seen: set[str] = set()
    for a in nodes:
        if len(out) >= limit:
            break
        raw = a.get_attribute("m") or ""
        if not raw:
            continue
        try:
            m = json.loads(html.unescape(raw))
        except Exception:
            continue
        if not isinstance(m, dict):   # m 属性是页面塞的任意 JSON，可能不是对象（C4）
            continue
        thumb = _abs_url(str(m.get("turl") or ""), "https://www.bing.com/")
        purl = str(m.get("purl") or "")
        title = str(m.get("t") or "").strip()[:120]
        if not thumb or thumb in seen:
            continue
        seen.add(thumb)
        out.append({"thumb": thumb, "from": purl, "site": _site(purl), "title": title})
    return out


def _bing_tags(page) -> list[str]:
    """相关搜索：必应对这张图的理解，和相似图来源是两拨人给的，可以当弱票。"""
    tags: list[str] = []
    for sel in ("#relatedSearches a", "a.b_rs", "#detailMeta a"):
        try:
            nodes = page.query_selector_all(sel)
        except Exception:
            nodes = []
        for n in nodes[:8]:
            try:
                t = (n.inner_text() or "").strip()
            except Exception:
                continue
            if t and t not in tags and len(t) <= 40:
                tags.append(t)
        if tags:
            break
    return tags


def bing_reverse(image_path: Path, out_dir: Path, chrome_path: str = "",
                 max_similar: int = 24, timeout_s: int = 90, logger=None,
                 proxy: str = "", cancel=None) -> dict:
    """对一张图跑必应视觉搜索。返回结构与 baidu_reverse 一致，便于上层互换。"""
    log = logger or (lambda m, l="info": None)
    out_dir.mkdir(parents=True, exist_ok=True)
    shot = out_dir / f"{image_path.stem}_bing.png"
    result: dict = {"engine": "bing", "status": "failed", "similar": [], "tags": [],
                    "sources": [], "products": [], "screenshot": "", "page_excerpt": "",
                    "tls_blocked": False}
    if _stopped(cancel):
        result["status"] = "cancelled"
        return result

    ok, why = _bing_reachable(proxy)
    if not ok:
        if why.startswith(_NET_ERR_PREFIX) or netsafe.is_tls_error(why):
            # 探测请求本身失败（断线/证书）：报 failed 并保留原文案（C6），
            # 别把「连不上」说成「国内版没有上传入口」误导用户去填代理
            result["tls_blocked"] = netsafe.is_tls_error(why)
            result["error"] = f"必应视觉搜索探测失败：{why}"
            log(f"必应视觉搜索探测失败：{why}", "warn")
        else:
            result["status"] = "unavailable"
            result["error"] = ("必应视觉搜索在当前网络下不可用：国内版没有图片上传入口"
                               f"（{why}）。在设置里填一个能出境的代理后会重新尝试。")
            log("必应视觉搜索不可用：国内版没有图片上传入口", "warn")
        return result

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        result["error"] = f"playwright 未安装：{exc}"
        log(result["error"], "error")
        return result

    captured: list[dict] = []
    jumped = False

    with _browser_lock:   # 与百度/360 共用一把：临时目录是进程级的，全程串行
        restore_env = _temp_redirect(out_dir)
        browser = None
        try:
            if _stopped(cancel):
                result["status"] = "cancelled"
                return result
            with sync_playwright() as p:
                browser = p.chromium.launch(**_launch_kwargs(chrome_path, proxy))
                ctx = browser.new_context(
                    user_agent=UA,
                    viewport={"width": 1440, "height": 900},
                    locale="en-US",
                    extra_http_headers={"Accept-Language": "en-US,en;q=0.9"},
                )
                page = ctx.new_page()
                inp = None
                for url in (BING_SBI_URL, BING_FALLBACK_URL):
                    if _stopped(cancel):
                        result["status"] = "cancelled"
                        log("已取消，必应不再继续", "warn")
                        return result
                    log("打开必应视觉搜索…")
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=timeout_s * 1000)
                    except Exception as exc:
                        log(f"必应打开失败：{exc}", "warn")
                        continue
                    page.wait_for_timeout(2000)
                    inp = _find_file_input(page)
                    if inp is None:      # 有的版本要先点相机图标才把上传框插进 DOM
                        for sel in _BING_CAMERA_SELECTORS:
                            try:
                                el = page.query_selector(sel)
                            except Exception:
                                el = None
                            if el is not None:
                                try:
                                    el.click(force=True)
                                    page.wait_for_timeout(1500)
                                except Exception:
                                    pass
                                inp = _find_file_input(page)
                                if inp is not None:
                                    break
                    if inp is not None:
                        break

                if inp is None:
                    result["status"] = "unavailable"
                    result["error"] = "必应页面上找不到图片上传控件（可能改版或未开放）"
                    log(result["error"], "warn")
                    try:
                        page.screenshot(path=str(shot))
                        result["screenshot"] = str(shot)
                    except Exception:
                        pass
                    return result

                log("上传图片…")
                _upload(page, inp, image_path, timeout_s, log)
                if _wait_url(page, re.compile(r"insightsToken", re.I), timeout_s, log, cancel,
                             label="必应结果页"):
                    jumped = True
                elif _stopped(cancel):
                    result["status"] = "cancelled"
                    log("已取消，必应不再继续", "warn")
                    return result
                else:
                    log("没等到必应结果页，可能只是相似图直出", "warn")

                for _ in range(2):
                    if _stopped(cancel):
                        break
                    try:
                        page.mouse.wheel(0, 2400)
                        page.wait_for_timeout(1200)
                    except Exception:
                        break

                # 取消置位后不再写截图（C6）
                if not _stopped(cancel):
                    try:
                        page.wait_for_timeout(1200)
                        page.screenshot(path=str(shot), full_page=False)
                        result["screenshot"] = str(shot)
                    except Exception:
                        pass

                captured = _bing_items(page, limit=max(max_similar, 40))
                result["tags"] = _bing_tags(page)
                try:
                    body = page.inner_text("body") if page.query_selector("body") else ""
                except Exception:
                    body = ""
                result["page_excerpt"] = str(body or "")[:4000]
                result["sources"] = [{"title": c["title"], "site": c["site"]}
                                     for c in captured if c.get("title")][:16]
                browser.close()
                browser = None

            if jumped or captured:
                result["status"] = "ok"
            else:
                result["status"] = "blocked" if result.get("screenshot") else "empty"
                result["error"] = result.get("error") or "没进到必应结果页"
        except Exception as exc:
            # tls_blocked 按原始异常判定（C2），不判压缩后的 error 文案
            result["tls_blocked"] = netsafe.is_tls_error(exc)
            result["error"] = _err_text(exc)
            log(f"必应视觉搜索失败：{exc}", "warn")
            return result
        finally:
            restore_env()
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass

    if captured:
        session = _session(proxy)
        try:
            log(f"相似图 {len(captured)} 张，正在下载缩略图…")
            thumbs = []
            total = min(len(captured), max_similar)
            for i, it in enumerate(captured[:max_similar], 1):
                if _stopped(cancel):
                    log(f"已取消缩略图下载（{i - 1}/{total}）", "warn")
                    break
                im = _fetch_thumb(it["thumb"], session, referer="https://www.bing.com/")
                thumbs.append({"image": im, "site": it["site"], "from": it["from"],
                               "title": it.get("title", "")})
                if i % 6 == 0 or i == total:
                    log(f"缩略图 {i}/{total}")
            if not thumbs and _stopped(cancel):
                result["status"] = "cancelled"
            result["similar"] = [
                {"site": t["site"], "from": t["from"], "title": t["title"], "ok": t["image"] is not None}
                for t in thumbs
            ]
            result["_thumbs"] = thumbs
        finally:
            try:
                session.close()
            except Exception:
                pass
    return result


# ---------------------------------------------------------------- 360 识图
#
# 首页 https://st.so.com/ 里就有一个 <input type=file id=stUpload>，但表单提交被页面 JS
# 接管（纯 HTTP POST 会被 302 回首页），所以只能开浏览器点上传。
# 结果页是服务端渲染的，相似图在 #similarity li.cell 里，标题带站名尾巴。
SO360_URL = "https://st.so.com/"


def _so360_items(page, limit: int = 40) -> list[dict]:
    try:
        nodes = page.query_selector_all("#similarity li.cell")
    except Exception:
        nodes = []
    if not nodes:
        try:
            nodes = page.query_selector_all(".similarity li")
        except Exception:
            nodes = []
    out: list[dict] = []
    seen: set[str] = set()
    for li in nodes:
        if len(out) >= limit:
            break
        try:
            a = li.query_selector("a.entity") or li.query_selector("a[title]")
            img = li.query_selector("img")
            title = (a.get_attribute("title") if a is not None else "") or ""
            if not title:
                span = li.query_selector("span.txt")
                title = (span.inner_text() if span is not None else "") or ""
            thumb = ""
            if img is not None:
                thumb = img.get_attribute("src") or img.get_attribute("data-src") or ""
        except Exception:
            continue
        title = str(title).strip()[:120]
        # 协议相对（//host/x）/相对路径补全成绝对地址，否则 requests 直接炸（C6）
        thumb = _abs_url(str(thumb).strip(), SO360_URL)
        if not thumb or thumb in seen or "loading" in thumb:
            continue
        seen.add(thumb)
        out.append({"thumb": thumb, "from": "", "site": _site_from_title(title), "title": title})
    return out


def _so360_tags(page) -> list[str]:
    """「搜索图中元素」那排词。命中率不高，拿不到就返回空——不强求。"""
    tags: list[str] = []
    for sel in ("#stTagList a", ".tag-list a", ".img-tags a", "#elementList a", ".kw-list a"):
        try:
            nodes = page.query_selector_all(sel)
        except Exception:
            nodes = []
        for n in nodes[:8]:
            try:
                t = (n.inner_text() or "").strip()
            except Exception:
                continue
            if t and t not in tags and len(t) <= 24:
                tags.append(t)
        if tags:
            break
    return tags


def so360_reverse(image_path: Path, out_dir: Path, chrome_path: str = "",
                  max_similar: int = 24, timeout_s: int = 90, logger=None,
                  proxy: str = "", cancel=None) -> dict:
    """对一张图跑 360 识图。返回结构与 baidu_reverse 一致，便于上层互换。"""
    log = logger or (lambda m, l="info": None)
    out_dir.mkdir(parents=True, exist_ok=True)
    shot = out_dir / f"{image_path.stem}_so360.png"
    result: dict = {"engine": "so360", "status": "failed", "similar": [], "tags": [],
                    "sources": [], "products": [], "screenshot": "", "page_excerpt": "",
                    "tls_blocked": False}
    if _stopped(cancel):
        result["status"] = "cancelled"
        return result

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        result["error"] = f"playwright 未安装：{exc}"
        log(result["error"], "error")
        return result

    captured: list[dict] = []
    jumped = False

    with _browser_lock:   # 与百度/必应共用一把：临时目录是进程级的，全程串行
        restore_env = _temp_redirect(out_dir)
        browser = None
        try:
            if _stopped(cancel):
                result["status"] = "cancelled"
                return result
            with sync_playwright() as p:
                browser = p.chromium.launch(**_launch_kwargs(chrome_path, proxy))
                ctx = browser.new_context(
                    user_agent=UA,
                    viewport={"width": 1440, "height": 900},
                    locale="zh-CN",
                )
                page = ctx.new_page()
                log("打开 360 识图…")
                page.goto(SO360_URL, wait_until="domcontentloaded", timeout=timeout_s * 1000)
                page.wait_for_timeout(1200)
                if _stopped(cancel):
                    result["status"] = "cancelled"
                    log("已取消，360 不再继续", "warn")
                    return result

                inp = page.query_selector("#stUpload") or page.query_selector("input[type=file]")
                if inp is None:
                    page.wait_for_timeout(1500)
                    inp = page.query_selector("#stUpload") or page.query_selector("input[type=file]")
                if inp is None:
                    result["status"] = "blocked"
                    result["error"] = "360 首页上找不到上传控件（可能改版）"
                    log(result["error"], "warn")
                    try:
                        page.screenshot(path=str(shot))
                        result["screenshot"] = str(shot)
                    except Exception:
                        pass
                    return result

                log("上传图片…")
                _upload(page, inp, image_path, timeout_s, log)
                if _wait_url(page, re.compile(r"st\.so\.com/(r|stu)\?"), timeout_s, log, cancel,
                             label="360 结果页"):
                    jumped = True
                elif _stopped(cancel):
                    result["status"] = "cancelled"
                    log("已取消，360 不再继续", "warn")
                    return result
                else:
                    log("没等到 360 结果页跳转", "warn")
                try:
                    page.wait_for_selector("#similarity", timeout=15000)
                except Exception:
                    pass

                for _ in range(2):
                    if _stopped(cancel):
                        break
                    try:
                        page.mouse.wheel(0, 2400)
                        page.wait_for_timeout(1200)
                    except Exception:
                        break

                # 取消置位后不再写截图（C6）
                if not _stopped(cancel):
                    try:
                        page.wait_for_timeout(1000)
                        page.screenshot(path=str(shot), full_page=False)
                        result["screenshot"] = str(shot)
                    except Exception:
                        pass

                captured = _so360_items(page, limit=max(max_similar, 40))
                result["tags"] = _so360_tags(page)
                try:
                    body = page.inner_text("body") if page.query_selector("body") else ""
                except Exception:
                    body = ""
                result["page_excerpt"] = str(body or "")[:4000]
                result["sources"] = [{"title": c["title"], "site": c["site"]}
                                     for c in captured if c.get("title")][:16]
                browser.close()
                browser = None

            if jumped or captured:
                result["status"] = "ok"
            else:
                result["status"] = "blocked" if result.get("screenshot") else "empty"
                result["error"] = result.get("error") or "没进到 360 结果页"
        except Exception as exc:
            # tls_blocked 按原始异常判定（C2）
            result["tls_blocked"] = netsafe.is_tls_error(exc)
            result["error"] = _err_text(exc)
            log(f"360 识图失败：{exc}", "warn")
            return result
        finally:
            restore_env()
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass

    if captured:
        session = _session(proxy)
        try:
            log(f"相似图 {len(captured)} 张，正在下载缩略图…")
            thumbs = []
            total = min(len(captured), max_similar)
            for i, it in enumerate(captured[:max_similar], 1):
                if _stopped(cancel):
                    log(f"已取消缩略图下载（{i - 1}/{total}）", "warn")
                    break
                im = _fetch_thumb(it["thumb"], session, referer="https://st.so.com/")
                thumbs.append({"image": im, "site": it["site"], "from": it["from"],
                               "title": it.get("title", "")})
                if i % 6 == 0 or i == total:
                    log(f"缩略图 {i}/{total}")
            if not thumbs and _stopped(cancel):
                result["status"] = "cancelled"
            result["similar"] = [
                {"site": t["site"], "from": t["from"], "title": t["title"], "ok": t["image"] is not None}
                for t in thumbs
            ]
            result["_thumbs"] = thumbs
        finally:
            try:
                session.close()
            except Exception:
                pass
    return result


# ---------------------------------------------------------------- 搜狗识图
#
# 搜狗是四家里唯一能纯 HTTP 跑完的：
#   1) POST pic.sogou.com/pic/upload_pic.jsp（字段名就叫 pic_path），返回一条公网图床地址
#   2) GET  pic.sogou.com/ris?query=<该地址>&flag=1&drag=0，相似图直接渲染在返回的 HTML 里
# 所以它不需要浏览器、不用等 JS，一次约 3 秒，是全开模式下最便宜的一家。
_SOGOU_UPLOAD = "https://pic.sogou.com/pic/upload_pic.jsp"


class _ReqCancelled(Exception):
    """内部信号：取消置位时中断正在进行中的 HTTP 请求。"""


def _request_cancellable(session: requests.Session, method: str, url: str, cancel,
                         **kw) -> tuple[int, bytes]:
    """发一次 HTTP 请求，全程可取消。返回 (status_code, body)；取消时抛 _ReqCancelled。

    套用 llm._send 的「后台线程 + 轮询取消」模式（C4）：搜狗的上传/取页是
    整段阻塞的 HTTP 调用，只在步骤之间查取消的话，点「停止」后最长还要干等
    一个 read 超时才有反应。请求丢后台线程，主线程每 100ms 看一眼取消标志；
    一旦置位就 close() 掐掉连接，读到一半的响应立刻断。
    """
    if _stopped(cancel):
        raise _ReqCancelled()
    box: dict = {}
    held: dict = {}

    def work() -> None:
        try:
            r = session.request(method, url, stream=True, **kw)
            held["r"] = r
            try:
                chunks: list[bytes] = []
                for chunk in r.iter_content(65536):
                    if chunk:
                        chunks.append(chunk)
                box["status"] = r.status_code
                box["body"] = b"".join(chunks)
            finally:
                try:
                    r.close()      # 单独 try：关连接失败不该盖掉真正的结果/异常
                except Exception:
                    pass
        except BaseException as exc:  # noqa: BLE001 - 原样交回主线程判断
            box["err"] = exc

    th = threading.Thread(target=work, name="revsearch-http", daemon=True)
    th.start()
    while th.is_alive():
        th.join(0.1)
        if _stopped(cancel):
            r = held.get("r")
            if r is not None:
                # 真断连接（shutdown 底层 socket）；close() 会卡在读线程的
                # 缓冲锁上直到读完，取消就假了
                netsafe.abort_response(r)
            raise _ReqCancelled()
    if "err" in box:
        raise box["err"]
    return box.get("status", 0), box.get("body", b"")


def _sogou_upload(image_path: Path, session: requests.Session, cancel=None) -> str:
    """上传到搜狗图床，返回公网可访问的图片地址。"""
    suffix = image_path.suffix.lower().lstrip(".") or "jpg"
    mime = {"png": "image/png", "webp": "image/webp", "gif": "image/gif",
            "bmp": "image/bmp"}.get(suffix, "image/jpeg")
    name = image_path.name if image_path.suffix else image_path.name + ".jpg"
    status, body = _request_cancellable(
        session, "POST", _SOGOU_UPLOAD, cancel,
        files={"pic_path": (name, image_path.read_bytes(), mime)},
        timeout=(10, 30))          # 拆小：连接 10s，读 30s（原 60s 单值）
    url = (body.decode("utf-8", "replace") or "").strip()
    if not url.startswith("http"):
        raise RuntimeError(f"图床上传失败（HTTP {status}，返回 {url[:60] or '空'}）")
    return url


_SOGOU_STATE = "window.__INITIAL_STATE__="


def _sogou_state(page_html: str) -> dict | None:
    """结果页把数据整段塞在 `window.__INITIAL_STATE__=` 后面，直接切成 JSON 就拿到了。

    比解析 DOM 强得多：DOM 里只有标题和缩略图，JSON 里还有来源页 URL、摘要、像素尺寸。
    """
    text = str(page_html or "")
    i = text.find(_SOGOU_STATE)
    if i < 0:
        return None
    try:
        obj, _ = json.JSONDecoder().raw_decode(text[i + len(_SOGOU_STATE):])
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _sogou_items(page_html: str, limit: int = 40) -> list[dict]:
    """相似图列表。优先读内联 JSON，读不到再退回解析 DOM。"""
    text = str(page_html or "")
    out: list[dict] = []
    seen: set[str] = set()

    state = _sogou_state(text)
    if state:
        try:
            raw = state["risDetail"]["risResult"]["sim"]["items"] or []
        except Exception:
            raw = []
        for it in raw:
            if len(out) >= limit:
                break
            # 一条坏数据（非 dict）只跳过它自己，别截断其后全部（C6：原写法是 break）
            if not isinstance(it, dict):
                continue
            thumb = _abs_url(str(it.get("thumbUrl") or it.get("pic_url")
                                  or it.get("ori_pic_url") or "").strip(),
                             "https://pic.sogou.com/")
            if not thumb or thumb in seen:
                continue
            seen.add(thumb)
            title = str(it.get("markedTitle") or it.get("title") or "").strip()[:120]
            page = str(it.get("page_url") or "").strip()
            out.append({"thumb": thumb, "from": page,
                        "site": _site(page) or _site_from_title(title),
                        "title": title,
                        "content": str(it.get("content") or "").strip()[:160]})
        if out:
            return out

    starts = [m.start() for m in re.finditer(r'class="img-layout"', text)]
    for i, pos in enumerate(starts):
        if len(out) >= limit:
            break
        chunk = text[pos: starts[i + 1] if i + 1 < len(starts) else pos + 4000]
        m_img = re.search(r"<img[^>]*\ssrc=\"([^\"]+)\"", chunk)
        if not m_img:
            continue
        thumb = _abs_url(html.unescape(m_img.group(1)).strip(), "https://pic.sogou.com/")
        if not thumb or thumb in seen:
            continue
        head = chunk.split("<img", 1)[0]
        m_t = re.search(r"<p>(.*?)</p>", head, re.S)
        title = html.unescape(m_t.group(1)).strip()[:120] if m_t else ""
        seen.add(thumb)
        out.append({"thumb": thumb, "from": "", "site": _site_from_title(title),
                    "title": title, "content": ""})
    return out


def sogou_reverse(image_path: Path, out_dir: Path, chrome_path: str = "",
                  max_similar: int = 24, timeout_s: int = 90, logger=None,
                  proxy: str = "", cancel=None) -> dict:
    """对一张图跑搜狗识图（纯 HTTP，不用浏览器）。

    chrome_path 只为与其他引擎保持同一签名单，这里用不上；timeout_s 收敛
    读超时上限（连接固定 10s）。
    """
    log = logger or (lambda m, l="info": None)
    out_dir.mkdir(parents=True, exist_ok=True)
    result: dict = {"engine": "sogou", "status": "failed", "similar": [], "tags": [],
                    "sources": [], "products": [], "screenshot": "", "page_excerpt": "",
                    "tls_blocked": False}
    if _stopped(cancel):
        result["status"] = "cancelled"
        return result

    session = _session(proxy)
    session.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    try:
        try:
            session.get("https://pic.sogou.com/", timeout=(10, 20))   # 拿 cookie，缺了上传会 500
        except Exception:
            pass

        try:
            if _stopped(cancel):          # 上传前的取消点（C4）
                result["status"] = "cancelled"
                return result
            hosted = _sogou_upload(image_path, session, cancel)
            log(f"搜狗图床：{hosted.rsplit('/', 1)[-1][:16]}…")
            if _stopped(cancel):          # 取页前的取消点（C4）
                result["status"] = "cancelled"
                return result
            ris = f"https://pic.sogou.com/ris?query={quote(hosted, safe='')}&flag=1&drag=0"
            read_to = max(5, min(int(timeout_s or 30), 30))
            status, body = _request_cancellable(
                session, "GET", ris, cancel,
                headers={"Referer": "https://pic.sogou.com/"},
                timeout=(10, read_to))    # 拆小：连接 10s，读按块算（C4）
            if status != 200:
                raise RuntimeError(f"结果页 HTTP {status}")
            captured = _sogou_items(body.decode("utf-8", "replace"), limit=max(max_similar, 40))
            # 摘要（content）是出处页那段正文，能给模型一点上下文；标题才是硬线索。
            # 两者都进正文，但只用标题做「票」。
            result["page_excerpt"] = "\n".join(
                f"{c['title']}" + (f" —— {c['site']}" if c.get("site") else "")
                + (f"（{c['content'][:80]}）" if c.get("content") else "")
                for c in captured if c.get("title"))[:4000]
            result["sources"] = [{"title": c["title"], "site": c["site"]}
                                 for c in captured if c.get("title")][:16]
            if not captured:
                result["status"] = "empty"
                result["error"] = "搜狗没返回相似图"
                log("搜狗识图没有返回相似图", "warn")
                return result
            result["status"] = "ok"
            log(f"搜狗识图：{len(captured)} 张相似图")
        except _ReqCancelled:
            result["status"] = "cancelled"
            log("已取消，搜狗不再继续", "warn")
            return result
        except Exception as exc:
            # tls_blocked 按原始异常判定（C2）
            result["tls_blocked"] = netsafe.is_tls_error(exc)
            result["error"] = _err_text(exc)
            log(f"搜狗识图失败：{exc}", "warn")
            return result

        thumbs = []
        total = min(len(captured), max_similar)
        log(f"相似图 {len(captured)} 张，正在下载缩略图…")
        for i, it in enumerate(captured[:max_similar], 1):
            if _stopped(cancel):
                log(f"已取消缩略图下载（{i - 1}/{total}）", "warn")
                break
            im = _fetch_thumb(it["thumb"], session, referer="https://pic.sogou.com/")
            thumbs.append({"image": im, "site": it["site"], "from": it["from"],
                           "title": it.get("title", "")})
            if i % 6 == 0 or i == total:
                log(f"缩略图 {i}/{total}")
        if not thumbs and _stopped(cancel):
            result["status"] = "cancelled"
        result["similar"] = [
            {"site": t["site"], "from": t["from"], "title": t["title"], "ok": t["image"] is not None}
            for t in thumbs
        ]
        result["_thumbs"] = thumbs
        return result
    finally:
        try:
            session.close()      # Session 用完就关，别攒 socket（C6）
        except Exception:
            pass


# ---------------------------------------------------------------- 编排层
_ENGINE_NAME = {"baidu": "百度识图", "bing": "必应视觉搜索",
                "sogou": "搜狗识图", "so360": "360识图"}
# 「火力全开」的跑法：先强后弱。百度对中文 POI 最准，搜狗是纯 HTTP 最便宜，
# 360 次之，必应放最后——它在国内经常根本没有上传入口，失败也不心疼。
ALL_ORDER = ("baidu", "sogou", "so360", "bing")


def _engine(name: str):
    """按名字取引擎函数。

    故意每次现取模块属性而不是在 import 时做成常量表：测试要替换假引擎，
    常量表会一直握着旧函数，mock 就失效了（踩过）。
    """
    return {"baidu": baidu_reverse, "bing": bing_reverse,
            "sogou": sogou_reverse, "so360": so360_reverse}[name]


def _empty(engine: str, status: str = "off") -> dict:
    return {"engine": engine, "engines": [], "status": status, "similar": [], "tags": [],
            "sources": [], "products": [], "page_excerpt": "", "screenshot": "",
            "error": "", "_thumbs": [], "attempts": []}


def _merge_runs(runs: list[dict], engine: str, max_similar: int) -> dict:
    """把多个引擎的结果并成一份，字段与单引擎一致。

    「票数」只从各自的 similar / sources 里取：全开模式下四家都成功时票会翻倍，
    但那是四个独立引擎给出的独立来源，算四票并不算错。

    相似图**轮流取**（第 1 张来自 A、第 2 张来自 B、再回到 A）：如果按引擎顺序拼接，
    第一名就把 24 个名额占满了，后面几家等于白跑——而全开的意义正是「多几家的视角」。
    """
    if not runs:
        out = _empty(engine, "failed")
        out["error"] = "反搜没有执行"
        return out

    ok_runs = [r for r in runs if r.get("status") == "ok"]
    src_runs = ok_runs or runs
    base = src_runs[0]

    out = _empty(engine)
    out["engine"] = ("+".join(r.get("engine", "") for r in ok_runs)
                     if len(ok_runs) > 1 else base.get("engine", ""))
    out["engines"] = [r.get("engine") for r in runs]
    out["status"] = base.get("status", "failed")
    out["screenshot"] = next((r["screenshot"] for r in src_runs if r.get("screenshot")), "")

    queues = [(r.get("engine", ""), r.get("similar") or [], r.get("_thumbs") or [])
              for r in src_runs]
    ptrs = [0] * len(queues)
    similar, thumbs, seen = [], [], set()
    while len(similar) < max_similar:
        advanced = False
        for qi, (eng, sim, th) in enumerate(queues):
            if len(similar) >= max_similar:
                break
            while ptrs[qi] < len(sim):
                i = ptrs[qi]
                ptrs[qi] += 1
                s = dict(sim[i])
                key = str(s.get("from") or "") or str(s.get("title") or "")
                if key and key in seen:
                    continue
                if key:
                    seen.add(key)
                s["engine"] = eng           # 报告里要能看出这张是谁找的
                similar.append(s)
                if i < len(th):
                    thumbs.append(th[i])
                advanced = True
                break
        if not advanced:
            break

    for r in src_runs:
        for t in r.get("tags") or []:
            if t not in out["tags"]:
                out["tags"].append(t)
        for s in r.get("sources") or []:
            if isinstance(s, dict) and s not in out["sources"]:
                out["sources"].append(s)
        for p in r.get("products") or []:
            if p not in out["products"]:
                out["products"].append(p)

    out["similar"] = similar
    out["_thumbs"] = thumbs
    excerpts = [(f"【{_ENGINE_NAME.get(r.get('engine'), r.get('engine'))}】\n"
                 + (r.get("page_excerpt") or ""))
                for r in src_runs if r.get("page_excerpt")]
    out["page_excerpt"] = "\n\n".join(excerpts)[:4000]

    # tls_blocked 必须进 attempts（C2 跨模块契约）：pipeline 优先读这个布尔字段，
    # 不再从压缩过的 error 文案里猜
    out["attempts"] = [{"engine": r.get("engine"), "status": r.get("status"),
                        "similar": len(r.get("similar") or []),
                        "error": r.get("error", ""),
                        "tls_blocked": bool(r.get("tls_blocked"))} for r in runs]
    errs = [f"{_ENGINE_NAME.get(r.get('engine'), r.get('engine'))}：{r['error']}"
            for r in runs if r.get("error")]
    out["error"] = "；".join(errs)
    if ok_runs:
        out["status"] = "ok"
    elif any(r.get("status") == "cancelled" for r in runs):
        out["status"] = "cancelled"
    # 第一个引擎没成、后面的成了 —— 报告里要能看出这是「退而求其次」的结果。
    # 但 both / all 本来就是每家都跑：百度失败、搜狗成了不叫「退回」，标了反而误导。
    if ok_runs and runs[0] is not ok_runs[0] and engine not in ("both", "all"):
        out["fallback_from"] = runs[0].get("engine")
    return out


def reverse_search(image_path: Path, out_dir: Path, engine: str = "baidu",
                   chrome_path: str = "", max_similar: int = 24, timeout_s: int = 90,
                   logger=None, proxy: str = "", cancel=None) -> dict:
    """按 engine 跑反搜。`baidu`（默认）= 先百度，没拿到结果再必应。

    engine 取值：
      baidu —— 百度优先，失败或 0 张相似图时自动退到必应
      bing  —— 只跑必应（百度被验证码拦死时用）
      sogou —— 只跑搜狗（纯 HTTP，最快）
      so360 —— 只跑 360
      both  —— 百度 + 必应，来源合并
      all   —— 火力全开：百度 → 搜狗 → 360 → 必应，四家全跑、来源轮流合并
      none  —— 不打网络请求
    """
    log = logger or (lambda m, l="info": None)
    name = str(engine or "baidu").strip().lower()
    if name in ("none", "off", "关"):
        return _empty("none")
    if name in ("all", "full", "火力全开"):
        name, order = "all", list(ALL_ORDER)
    elif name in _ENGINE_NAME:
        order = [name]
    elif name == "both":
        order = ["baidu", "bing"]
    else:                     # 未知值都按「百度优先」处理
        name, order = "baidu", ["baidu", "bing"]
    if name == "baidu" and len(order) == 1:
        order = ["baidu", "bing"]

    keep_going = name in ("both", "all")
    runs: list[dict] = []
    for i, eng in enumerate(order):
        if _stopped(cancel):
            break
        if i:
            prev = runs[-1] if runs else {}
            if prev.get("status") == "cancelled":
                break
            if keep_going:
                log(f"再跑{_ENGINE_NAME.get(eng, eng)}做交叉验证…")
            else:
                log(f"{_ENGINE_NAME.get(prev.get('engine'), '上一个引擎')}没拿到结果，"
                    f"改用{_ENGINE_NAME.get(eng, eng)}…", "warn")
        _t0 = time.time()
        runs.append(_engine(eng)(
            image_path,
            out_dir,
            chrome_path=chrome_path,
            max_similar=max_similar,
            timeout_s=timeout_s,
            logger=log,
            proxy=proxy,
            cancel=cancel,
        ))
        # 耗时必须报出来：同样的「没结果」，「0.3s 就失败」和「等满 90s」是两种病
        _cost = time.time() - _t0
        log(f"{_ENGINE_NAME.get(eng, eng)} 用时 {_cost:.1f}s，"
            f"{len(runs[-1].get('similar') or [])} 张相似图（{runs[-1].get('status')}）",
            "ok" if runs[-1].get("status") == "ok" else "info")
        got = runs[-1].get("status") == "ok" and bool(runs[-1].get("similar"))
        if not keep_going and got:
            break

    return _merge_runs(runs, name, max_similar)
