"""测试地图按钮改为"复制链接"：主线程复制剪贴板 + 弹窗（toast）提示。

不依赖 pytest：__main__ 自己驱动，能进 run_checks 的体检清单。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.ui import App  # noqa: E402


class Stub:
    def __init__(self):
        self.logs = []
        self.clip = None
        self.toasts = []
        self._active_coord = (34.220818, 108.949420)
        self.report = {}

    def log(self, msg, level="info"):
        self.logs.append((msg, level))

    def clipboard_clear(self):
        self.clip = ""

    def clipboard_append(self, text):
        self.clip = text

    def _toast(self, title, detail=""):
        self.toasts.append((title, detail))


def bind(stub):
    stub.open_map = lambda which: App.open_map(stub, which)


def test_copy_writes_clipboard_and_toast():
    stub = Stub(); bind(stub)
    stub.open_map("高德")
    assert stub.clip and "amap.com" in stub.clip, stub.clip
    assert any("已复制到粘贴板" == t for t, _ in stub.toasts), stub.toasts
    assert any("已复制" in m for m, _ in stub.logs)


def test_unknown_source_no_copy():
    stub = Stub(); bind(stub)
    stub.open_map("不存在")
    assert stub.clip is None
    assert any("未知的地图源" in m for m, _ in stub.logs)


def test_no_coord_no_copy():
    stub = Stub(); bind(stub)
    stub._active_coord = None
    stub.report = {}
    stub.open_map("高德")
    assert stub.clip is None
    assert any("还没有可用坐标" in m for m, _ in stub.logs)


def test_clipboard_failure_reports_and_toasts():
    stub = Stub(); bind(stub)

    def boom(text):
        raise OSError("剪贴板不可用")

    stub.clipboard_append = boom
    stub.open_map("高德")
    assert any("复制失败" in t for t, _ in stub.toasts), stub.toasts
    assert any("复制失败" in m for m, _ in stub.logs)


def test_each_source_url_distinct():
    stub = Stub(); bind(stub)
    urls = {}
    # 逐源调用并分别捕获
    for src in ("OSM", "高德", "Google", "Esri 卫星"):
        stub.clipboard_append = lambda t, s=src: urls.__setitem__(s, t)
        stub.open_map(src)
    assert "openstreetmap.org" in urls["OSM"]
    assert "amap.com" in urls["高德"]
    assert "google.com/maps" in urls["Google"]
    assert "arcgis.com" in urls["Esri 卫星"]


ALL = (
    test_copy_writes_clipboard_and_toast,
    test_unknown_source_no_copy,
    test_no_coord_no_copy,
    test_clipboard_failure_reports_and_toasts,
    test_each_source_url_distinct,
)


def main() -> int:
    fails = []
    for fn in ALL:
        try:
            fn()
            print("  ok  ", fn.__name__)
        except AssertionError as exc:
            fails.append(fn.__name__)
            print("  FAIL", fn.__name__, "->", exc)
    print(f"\n{len(ALL) - len(fails)}/{len(ALL)} 通过")
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(main())
