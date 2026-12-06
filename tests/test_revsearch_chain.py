"""反搜编排层回归：先百度后必应、四家引擎、火力全开的合并规则。

不改真实网络：四个 *_reverse 都被替换成假函数，只验证编排与解析逻辑。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
_TMP_ROOT = _ROOT / "data" / "_tmp"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ["GEO_CONFIG_DIR"] = tempfile.mkdtemp(prefix="geo_rev_", dir=_TMP_ROOT)

from app import revsearch  # noqa: E402

FAILS: list[str] = []
_TMP: list[Path] = []


def check(name: str, cond: bool, extra="") -> None:
    if cond:
        print(f"  OK   {name}")
    else:
        print(f"  FAIL {name} {extra}")
        FAILS.append(name)


def tmpdir() -> Path:
    d = Path(tempfile.mkdtemp(prefix="geo_rev_run_", dir=_TMP_ROOT))
    _TMP.append(d)
    return d


def fake(engine: str, status: str = "ok", n: int = 2, tags=None, err: str = "",
         calls: list | None = None, tls_blocked: bool = False):
    """造一个和真引擎同形状的返回。tls_blocked：引擎按原始异常写下的 TLS 判定（C2）。"""
    def run(image_path, out_dir, **kw):
        if calls is not None:
            calls.append(engine)
        sims = [{"site": f"{engine}{i}.com", "from": f"https://{engine}{i}.com/p",
                 "title": f"{engine}标题{i}", "ok": True} for i in range(n)]
        thumbs = [{"image": None, "site": s["site"], "from": s["from"],
                   "title": s["title"]} for s in sims]
        return {"engine": engine, "status": status, "similar": sims,
                "tags": list(tags or []), "sources": [{"title": s["title"], "site": s["site"]}
                                                      for s in sims],
                "products": [], "page_excerpt": f"{engine} 结果页正文",
                "screenshot": f"/tmp/{engine}.png", "_thumbs": thumbs,
                "error": err, "tls_blocked": tls_blocked}
    return run


def main() -> int:
    real = {k: getattr(revsearch, f"{k}_reverse")
            for k in ("baidu", "bing", "sogou", "so360")}
    img = _ROOT / "data" / "fixtures" / "street_sign.jpg"

    def patch(**kw):
        for k, fn in kw.items():
            setattr(revsearch, f"{k}_reverse", fn)

    try:
        print("[1] 百度成功 → 不启动必应")
        calls: list[str] = []
        patch(baidu=fake("baidu", "ok", 3, calls=calls),
              bing=fake("bing", "ok", 2, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="baidu")
        check("只跑了百度", calls == ["baidu"], calls)
        check("状态 ok", r["status"] == "ok", r["status"])
        check("3 张相似图", len(r["similar"]) == 3, len(r["similar"]))
        check("没有 fallback_from", "fallback_from" not in r, r.get("fallback_from"))
        check("engine=baidu", r["engine"] == "baidu", r["engine"])

        print("[2] 百度被拦 → 自动退必应")
        calls = []
        patch(baidu=fake("baidu", "blocked", 0, err="验证码", calls=calls),
              bing=fake("bing", "ok", 2, tags=["钟楼"], calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="baidu")
        check("两家都跑了、顺序对", calls == ["baidu", "bing"], calls)
        check("最终 ok", r["status"] == "ok", r["status"])
        check("engine=bing", r["engine"] == "bing", r["engine"])
        check("记下 fallback_from", r.get("fallback_from") == "baidu", r.get("fallback_from"))
        check("相似图来自必应", all(s["site"].startswith("bing") for s in r["similar"]),
              [s["site"] for s in r["similar"]])
        check("保留必应标签", r["tags"] == ["钟楼"], r["tags"])
        check("attempts 两条", len(r["attempts"]) == 2, r["attempts"])
        check("错误里带百度原因", "验证码" in (r["error"] or ""), r["error"])

        print("[3] 百度 ok 但 0 张相似图 → 仍然退必应")
        calls = []
        patch(baidu=fake("baidu", "ok", 0, calls=calls),
              bing=fake("bing", "ok", 1, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="baidu")
        check("退到必应", calls == ["baidu", "bing"], calls)
        check("拿到 1 张", len(r["similar"]) == 1, len(r["similar"]))

        print("[4] both：两家都跑并合并")
        calls = []
        patch(baidu=fake("baidu", "ok", 2, tags=["A"], calls=calls),
              bing=fake("bing", "ok", 2, tags=["B"], calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="both")
        check("两家都跑", calls == ["baidu", "bing"], calls)
        check("合起来 4 张", len(r["similar"]) == 4, len(r["similar"]))
        check("engine 标明双引擎", r["engine"] == "baidu+bing", r["engine"])
        check("标签合并", r["tags"] == ["A", "B"], r["tags"])
        check("没有 fallback_from", "fallback_from" not in r)

        print("[5] 只跑必应")
        calls = []
        patch(baidu=fake("baidu", "ok", 2, calls=calls),
              bing=fake("bing", "ok", 2, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="bing")
        check("没碰百度", calls == ["bing"], calls)
        check("engine=bing", r["engine"] == "bing", r["engine"])

        print("[6] none：一个引擎都不跑")
        calls = []
        patch(baidu=fake("baidu", "ok", 2, calls=calls),
              bing=fake("bing", "ok", 2, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="none")
        check("零调用", calls == [], calls)
        check("status=off", r["status"] == "off", r["status"])

        print("[7] 两家都没成 → 状态与错误都要能看出为什么")
        patch(baidu=fake("baidu", "blocked", 0, err="验证码"),
              bing=fake("bing", "unavailable", 0, err="国内版无上传入口"))
        r = revsearch.reverse_search(img, tmpdir(), engine="baidu")
        check("status 不是 ok", r["status"] != "ok", r["status"])
        check("两个原因都在", "验证码" in r["error"] and "上传入口" in r["error"], r["error"])

        print("[8] 已取消 → 不启动任何引擎")
        import threading
        ev = threading.Event()
        ev.set()
        calls = []
        patch(baidu=fake("baidu", "ok", 2, calls=calls),
              bing=fake("bing", "ok", 2, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="both", cancel=ev)
        check("零调用", calls == [], calls)

        print("[9] 合并时按来源去重、按上限截断")
        dup = {"engine": "baidu", "status": "ok",
               "similar": [{"site": "x.com", "from": "https://x.com/1", "title": "同一条", "ok": True},
                           {"site": "y.com", "from": "https://y.com/2", "title": "另一条", "ok": True}],
               "tags": [], "sources": [], "products": [], "page_excerpt": "",
               "screenshot": "", "_thumbs": []}
        dup2 = {"engine": "bing", "status": "ok",
                "similar": [{"site": "x.com", "from": "https://x.com/1", "title": "同一条", "ok": True}],
                "tags": [], "sources": [], "products": [], "page_excerpt": "",
                "screenshot": "", "_thumbs": []}
        merged = revsearch._merge_runs([dup, dup2], "both", 10)
        check("重复来源只算一次", len(merged["similar"]) == 2, len(merged["similar"]))
        merged2 = revsearch._merge_runs([dup, dup2], "both", 1)
        check("按上限截断", len(merged2["similar"]) == 1, len(merged2["similar"]))

        print("[10] 必应解析：m 属性里的 JSON（含 HTML 实体）")
        class FakeNode:
            def __init__(self, m):
                self._m = m

            def get_attribute(self, k):
                return self._m if k == "m" else None

        class FakePage:
            def __init__(self, nodes):
                self._n = nodes

            def query_selector_all(self, sel):
                return self._n

        node = FakeNode('{&quot;turl&quot;:&quot;https://t/x.jpg&quot;,'
                        '&quot;purl&quot;:&quot;https://www.meipian.cn/p/1&quot;,'
                        '&quot;t&quot;:&quot;成都 人民南路&quot;}')
        bad = FakeNode("not json")
        empty = FakeNode('{"turl": "", "purl": "https://a.com"}')
        items = revsearch._bing_items(FakePage([node, bad, empty, node]), limit=10)
        check("解出 1 条（坏的、空缩略图、重复的都丢掉）", len(items) == 1, items)
        if items:
            check("站点去 www.", items[0]["site"] == "meipian.cn", items[0]["site"])
            check("标题取 t", items[0]["title"] == "成都 人民南路", items[0]["title"])
            check("缩略图取 turl", items[0]["thumb"] == "https://t/x.jpg", items[0]["thumb"])

        print("[11] 必应不可用时：不启动浏览器，直接说清原因")
        revsearch.bing_reverse = real["bing"]        # 这一段要用真的 bing_reverse
        real_reach = revsearch._bing_reachable
        revsearch._bing_reachable = lambda proxy="", timeout=10: (False, "被重定向到普通图片搜索")
        r = revsearch.bing_reverse(img, tmpdir())
        revsearch._bing_reachable = real_reach
        check("status=unavailable", r["status"] == "unavailable", r["status"])
        check("错误里指出国内版没有入口", "国内版" in r["error"], r["error"])

        print("[12] 只跑搜狗 / 只跑 360")
        calls = []
        patch(baidu=fake("baidu", "ok", 2, calls=calls),
              bing=fake("bing", "ok", 2, calls=calls),
              sogou=fake("sogou", "ok", 2, tags=["海军博物馆"], calls=calls),
              so360=fake("so360", "ok", 2, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="sogou")
        check("只跑搜狗", calls == ["sogou"], calls)
        check("engine=sogou", r["engine"] == "sogou", r["engine"])
        check("拿到标签", r["tags"] == ["海军博物馆"], r["tags"])
        calls = []
        patch(baidu=fake("baidu", "ok", 2, calls=calls),
              sogou=fake("sogou", "ok", 2, calls=calls),
              so360=fake("so360", "ok", 2, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="so360")
        check("只跑 360", calls == ["so360"], calls)

        print("[13] 火力全开：四家全跑、轮流合并、每家都有代表")
        calls = []
        patch(baidu=fake("baidu", "ok", 3, tags=["A"], calls=calls),
              sogou=fake("sogou", "ok", 3, tags=["B"], calls=calls),
              so360=fake("so360", "ok", 3, tags=["C"], calls=calls),
              bing=fake("bing", "ok", 3, tags=["D"], calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="all", max_similar=12)
        check("四家顺序：百度→搜狗→360→必应",
              calls == ["baidu", "sogou", "so360", "bing"], calls)
        check("12 张全收", len(r["similar"]) == 12, len(r["similar"]))
        engines_seen = [s.get("engine") for s in r["similar"][:4]]
        check("前四张分别来自四家（轮流取，不是一家占满）",
              engines_seen == ["baidu", "sogou", "so360", "bing"], engines_seen)
        check("engine 字段列出四家", r["engine"].count("+") == 3, r["engine"])
        check("四家的标签都在", r["tags"] == ["A", "B", "C", "D"], r["tags"])
        check("每家都有条数记录", len(r["attempts"]) == 4
              and all(a["similar"] == 3 for a in r["attempts"]), r["attempts"])

        print("[14] 火力全开时某几家失败：其余照跑，原因都留下")
        calls = []
        patch(baidu=fake("baidu", "blocked", 0, err="验证码", calls=calls),
              sogou=fake("sogou", "ok", 2, calls=calls),
              so360=fake("so360", "ok", 2, calls=calls),
              bing=fake("bing", "unavailable", 0, err="国内版无上传入口", calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="all")
        check("四家都尝试过", calls == ["baidu", "sogou", "so360", "bing"], calls)
        check("最终 ok（有两家成了）", r["status"] == "ok", r["status"])
        check("4 张来自搜狗+360", len(r["similar"]) == 4, len(r["similar"]))
        check("百度与必应的原因都在", "验证码" in r["error"] and "上传入口" in r["error"], r["error"])
        check("没有 fallback_from（不是退化，是全开）", "fallback_from" not in r)

        print("[15] 搜狗解析：优先读内联 JSON（带来源页 URL）")
        state = {"risDetail": {"risResult": {"sim": {"items": [
            {"thumbUrl": "https://t1.sogoucdn.com/a", "page_url": "https://www.mafengwo.cn/i/1.html",
             "markedTitle": "青岛海军博物馆游记 - 蚂蜂窝", "content": "博物馆前言"},
            {"thumbUrl": "https://t1.sogoucdn.com/a", "page_url": "https://x.com/dup",
             "markedTitle": "重复缩略图"},
            {"pic_url": "https://t2.sogoucdn.com/b", "page_url": "",
             "title": "海军博物馆门票_携程"},
        ]}}}}
        html = ("<html><script>window.__INITIAL_STATE__="
                + json.dumps(state, ensure_ascii=False) + ";</script></html>")
        items = revsearch._sogou_items(html, limit=10)
        check("解出 2 条（重复缩略图丢掉）", len(items) == 2, len(items))
        if items:
            check("来源页当 from", items[0]["from"] == "https://www.mafengwo.cn/i/1.html", items[0]["from"])
            check("站点从 URL 取", items[0]["site"] == "mafengwo.cn", items[0]["site"])
            check("标题取 markedTitle", "海军博物馆" in items[0]["title"], items[0]["title"])
            check("没有 page_url 时按标题尾巴猜站点", items[1]["site"] == "携程", items[1]["site"])
            check("pic_url 也能当缩略图", items[1]["thumb"] == "https://t2.sogoucdn.com/b", items[1]["thumb"])

        print("[16] 搜狗没有内联 JSON 时回退解析 DOM")
        dom = ('<div class="img-layout"><div class="about-img"><p>青岛栈桥 - 马蜂窝</p></div>'
               '<img src="https://t3.sogoucdn.com/c"></div>')
        items = revsearch._sogou_items(dom, limit=10)
        check("DOM 回退也能解出 1 条", len(items) == 1, items)
        if items:
            check("标题解出来", "青岛栈桥" in items[0]["title"], items[0]["title"])
            check("站点按标题猜", items[0]["site"] == "马蜂窝", items[0]["site"])

        print("[17] 360 解析：标题里的站名当站点，无来源页 URL")
        class _A:
            def __init__(self, title=""):
                self.title = title

            def get_attribute(self, k):
                return self.title if k == "title" else None

        class _Img:
            def __init__(self, src):
                self.src = src

            def get_attribute(self, k):
                return self.src if k == "src" else None

        class _Li:
            def __init__(self, title, src):
                self._a, self._img = _A(title), _Img(src)

            def query_selector(self, sel):
                if sel.startswith("a"):
                    return self._a
                if sel == "img":
                    return self._img
                return None

        class _P:
            def __init__(self, lis):
                self._lis = lis

            def query_selector_all(self, sel):
                return self._lis

        page = _P([_Li("百团大战纪念碑(馆)_奇骏论坛_XCAR 爱卡汽车俱乐部", "https://p1.ssl.qhimgs1.com/a.jpg"),
                   _Li("", "https://p1.ssl.qhimgs1.com/b.jpg"),
                   _Li("重复", "https://p1.ssl.qhimgs1.com/a.jpg")])
        got = revsearch._so360_items(page, limit=10)
        check("解出 2 条（空标题仍保留、重复缩略图丢掉）", len(got) == 2, len(got))
        if got:
            check("站点从标题尾巴猜", got[0]["site"] == "XCAR 爱卡汽车俱乐部", got[0]["site"])
            check("没有 from", got[0]["from"] == "", got[0]["from"])

        print("[18] tls_blocked 字段透传到 attempts（C2 回归）")
        calls = []
        patch(baidu=fake("baidu", "failed", 0, err="HTTPS 被本地拦截（自签证书）",
                         tls_blocked=True, calls=calls),
              sogou=fake("sogou", "failed", 0, err="HTTPS 被本地拦截（自签证书）",
                         tls_blocked=True, calls=calls),
              so360=fake("so360", "failed", 0, err="HTTPS 被本地拦截（自签证书）",
                         tls_blocked=True, calls=calls),
              bing=fake("bing", "failed", 0, err="HTTPS 被本地拦截（自签证书）",
                        tls_blocked=True, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="all")
        check("attempts 每条都带 tls_blocked=True",
              len(r["attempts"]) == 4 and all(a.get("tls_blocked") is True for a in r["attempts"]),
              r["attempts"])
        check("tls_blocked 是纯布尔（pipeline 按 `att.get(...)` 直接消费）",
              all(isinstance(a.get("tls_blocked"), bool) for a in r["attempts"]), r["attempts"])

        calls = []
        patch(baidu=fake("baidu", "failed", 0, err="HTTPS 被本地拦截（自签证书）",
                         tls_blocked=True, calls=calls),
              sogou=fake("sogou", "ok", 1, calls=calls),
              so360=fake("so360", "failed", 0, err="超时", tls_blocked=False, calls=calls),
              bing=fake("bing", "failed", 0, err="网络错误：断线", tls_blocked=False, calls=calls))
        r = revsearch.reverse_search(img, tmpdir(), engine="all")
        got = [a.get("tls_blocked") for a in r["attempts"]]
        check("混着失败时各判各的（只有百度是证书问题）",
              got == [True, False, False, False], got)

        # 老式 run 没有 tls_blocked 字段也不能炸，归一成 False
        m = revsearch._merge_runs([{"engine": "x", "status": "failed", "similar": [],
                                    "tags": [], "sources": [], "products": [],
                                    "page_excerpt": "", "screenshot": "", "_thumbs": [],
                                    "error": "e"}], "x", 5)
        check("缺字段的 run 归一成 False", m["attempts"][0].get("tls_blocked") is False,
              m["attempts"])

    finally:
        for k, fn in real.items():
            setattr(revsearch, f"{k}_reverse", fn)
        for d in _TMP:
            try:
                import shutil
                shutil.rmtree(d, ignore_errors=True)
            except Exception:
                pass

    print("OK" if not FAILS else f"FAILED: {FAILS}")
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
