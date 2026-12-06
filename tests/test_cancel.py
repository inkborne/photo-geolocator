"""回归测试：界面路径把 threading.Event 当 cancel 传进来时必须正常跑（曾经 100% 崩）。

    python test_cancel.py

覆盖两个场景：
  1. 未取消 → 流程走完、有 final、无 errors；
  2. 一开始就取消 → 报告 cancelled=True，而不是抛异常。
"""
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image

from app import pipeline
from app.config import Config

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    img = ROOT / "data" / "fixtures" / "street_sign.jpg"
    if not img.exists():
        img.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (900, 600), (150, 160, 170)).save(img)

    cfg = Config()
    cfg.api_key = ""  # 只验本地取证 + 取消链路，不打真实 API
    cfg.enable_reverse_search = False
    runs = ROOT / "data" / "runs"

    # 1) 未取消
    rep = pipeline.run(img, cfg, runs, cancel=threading.Event())
    assert not rep.get("errors"), f"未取消却报错：{rep.get('errors')}"
    assert not rep.get("cancelled")
    assert (rep.get("final") or {}).get("final") is not None, "没有产出 final"
    print("[1/4] 未取消：正常完成 →", (rep["final"]["final"] or {}).get("name") or "(本地取证)")

    # 2) 一开始就取消
    ev = threading.Event()
    ev.set()
    rep2 = pipeline.run(img, cfg, runs, cancel=ev)
    assert rep2.get("cancelled") is True, "取消没有生效"
    print("[2/4] 已取消：cancelled=True，无异常")

    # 3) 反搜：已取消时不许启动浏览器（以前连 cancel 参数都没有，
    #    点「停止」要等浏览器跑完 + 24 张缩略图串行下载才有反应）
    import tempfile
    import time

    import requests

    from app import imaging, revsearch

    # 落在项目内的 data/_tmp：本机 tempfile.gettempdir() 会退化成当前目录
    tmp_root = ROOT / "data" / "_tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="geo_cancel_", dir=tmp_root))
    t0 = time.time()
    rev = revsearch.baidu_reverse(img, tmp / "rev", cancel=lambda: True)
    dt = time.time() - t0
    assert rev.get("status") == "cancelled", rev
    assert dt < 5, f"取消后反搜还跑了 {dt:.1f}s"
    print(f"[3/4] 反搜已取消：立刻返回 status=cancelled（{dt:.2f}s，未启动浏览器）")

    # 4) 证据图：最多 25 张瓦片 × 25 秒，必须能中途退出
    t0 = time.time()
    out = imaging.evidence_map(30.0, 120.0, tmp / "map.jpg", tmp / "tiles",
                               requests.Session(), cancel=lambda: True)
    dt = time.time() - t0
    assert out is None, out
    assert dt < 5, f"取消后还在抓瓦片（{dt:.1f}s）"
    print(f"[4/4] 证据图已取消：没下瓦片就返回（{dt:.2f}s）")

    import shutil

    shutil.rmtree(tmp, ignore_errors=True)
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
