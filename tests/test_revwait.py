"""等结果页那段时间必须「有声」。

现场（2026-11-02）：界面上停在「上传图片…」整整 90 秒一动不动，用户以为卡死，
实际上是网络被拦、`wait_for_url` 在死等。这里钉住：分片等待、定期心跳、
取消 1 秒内生效、上传带超时。
"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import revsearch

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


class Page:
    """jump_after = 第几次 wait_for_url 时「跳转成功」。"""

    def __init__(self, jump_after=None):
        self.calls = 0
        self.jump_after = jump_after

    def wait_for_url(self, pattern, timeout=0):
        self.calls += 1
        # 真的 wait_for_url 会占满 timeout；这里睡一点点，让「按秒切」可被观察
        time.sleep(0.02)
        if self.jump_after is not None and self.calls >= self.jump_after:
            return None
        raise RuntimeError("Timeout 1000ms exceeded.")


class Handle:
    def __init__(self, accept_timeout=True):
        self.kw = {}
        self.accept = accept_timeout

    def set_input_files(self, path, **kw):
        if kw and not self.accept:
            raise TypeError("unexpected keyword 'timeout'")
        self.kw = kw
        self.path = path


def main() -> int:
    print("1) 分片等待 + 心跳")
    logs = []
    page = Page(jump_after=3)
    t0 = time.time()
    ok = revsearch._wait_url(page, "x", 10, lambda m, l="info": logs.append(m), None, label="百度结果页")
    dt = time.time() - t0
    check("跳转成功就立刻返回", ok is True)
    check("没有多等", dt < 4, f"{dt:.1f}s")
    check("成功后不刷心跳", not logs, str(logs))

    logs.clear()
    page = Page(jump_after=None)
    t0 = time.time()
    ok = revsearch._wait_url(page, "x", 3, lambda m, l="info": logs.append(m), None,
                             label="360 结果页", beat=1)
    dt = time.time() - t0
    check("等不到就返回 False", ok is False)
    check("按秒切分（不是一次死等）", page.calls >= 3, f"{page.calls} 次")
    check("不会超过上限", dt < 6, f"{dt:.1f}s")
    check("有「还在等」的心跳", any("还没出来" in m and "360" in m for m in logs), str(logs))
    check("心跳带已等秒数", any("已等" in m and "最长" in m for m in logs), str(logs))

    print("2) 取消要快")
    logs.clear()
    stop = {"v": False}
    page = Page(jump_after=None)

    def cancel():
        stop["v"] = page.calls >= 2
        return stop["v"]

    t0 = time.time()
    ok = revsearch._wait_url(page, "x", 90, lambda m, l="info": logs.append(m), cancel,
                             label="必应结果页")
    dt = time.time() - t0
    check("取消后立刻返回", ok is False)
    check("取消不用等到 90 秒", dt < 5, f"{dt:.1f}s")
    check("取消后不再碰 page", page.calls <= 3, f"{page.calls} 次")

    print("3) 上传带超时")
    h = Handle()
    revsearch._upload(None, h, Path("a.jpg"), 90, lambda m, l="info": None)
    check("set_input_files 收到 timeout", "timeout" in h.kw, str(h.kw))
    check("超时被夹在 30 秒内", 8000 <= h.kw.get("timeout", 0) <= 30000, str(h.kw))
    check("传的是图片路径", str(h.path).endswith("a.jpg"))
    h2 = Handle(accept_timeout=False)
    try:
        revsearch._upload(None, h2, Path("a.jpg"), 60, lambda m, l="info": None)
        check("老版本不认 timeout 也能用", True)
    except TypeError:
        check("老版本不认 timeout 也能用", False, "TypeError 冒出来了")

    print("4) 报错文案压缩")
    tls = ("HTTPSConnectionPool(host='pic.sogou.com', port=443): Max retries exceeded "
           "(Caused by SSLError(SSLCertVerificationError(1, '[SSL: CERTIFICATE_VERIFY_FAILED] "
           "certificate verify failed: self-signed certificate (_ssl.c:1010)')))")
    short = revsearch._err_text(RuntimeError(tls))
    check("证书错误压成一句话", short == "HTTPS 被本地拦截（自签证书）", short)
    other = revsearch._err_text(RuntimeError("net::ERR_NAME_NOT_RESOLVED"))
    check("别的错误保留原文", "ERR_NAME_NOT_RESOLVED" in other, other)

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
