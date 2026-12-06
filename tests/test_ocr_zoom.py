"""回归：远处招牌的二次放大复核。

真实故障：一张夜景照片，楼体上明明白白写着"景枫中心 KINGFENG CENTER"，
整图 OCR 只吐出 "GFENG" 三个字母，于是大模型看不到这个地名，
最后靠车牌只能定到"南京市"，模型还把候选写成了别的地方。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

from app import imaging, ocr  # noqa: E402
from app.pipeline import _needs_zoom, _scale_box  # noqa: E402

FIXTURE = ROOT / "data" / "fixtures" / "sign_night.jpg"


def first_pass(im):
    lines = []
    for name, variant, sc in imaging.ocr_variants(im):
        for ln in ocr.read_image(variant):
            ln["pass"] = name
            ln["box"] = _scale_box(ln.get("box"), 1.0 / sc if sc else 1.0)
            lines.append(ln)
    return lines


def zoom_pass(im, lines):
    got = []
    for ln in [x for x in lines if _needs_zoom(x)][:4]:
        z = imaging.text_zoom(im, ln.get("box"))
        if not z:
            continue
        sub, (ox, oy, sc) = z
        for m in ocr.read_image(sub):
            m["pass"] = "zoom"
            m["box"] = _scale_box(m.get("box"), 1.0 / sc, ox, oy)
            got.append(m)
    return got


def main() -> int:
    if not FIXTURE.exists():
        print(f"跳过：缺少测试图片 {FIXTURE}")
        return 0

    im = imaging.open_image(FIXTURE)
    assert im.size == (1280, 1707), im.size

    # 1) 选择逻辑本身
    assert _needs_zoom({"text": "GFENG", "conf": 0.98})
    assert _needs_zoom({"text": "THLON", "conf": 0.85})
    assert not _needs_zoom({"text": "MI", "conf": 0.7}), "两字母的店标不值得放大"
    assert not _needs_zoom({"text": "苏A·DR9856", "conf": 0.97}), "车牌不需要放大复核"

    base = first_pass(im)
    texts = [x["text"] for x in base]
    print("首轮:", texts)
    assert not any("中心" in t for t in texts), "这张图首轮本来就读不到'中心'，否则测试没意义"

    more = zoom_pass(im, base)
    texts2 = texts + [x["text"] for x in more]
    print("复核:", [x["text"] for x in more])
    assert any("中心" in t for t in texts2), "放大复核没读出招牌"
    assert any(t.startswith("景") or "景" in t for t in texts2), "招牌首字'景'仍缺失"

    # 坐标必须还原到原图尺度：放大框落在招牌附近，而不是跑出画面
    for x in more:
        if "中心" in x["text"]:
            x0, y0, x1, y1 = x["box"]
            assert 600 < x0 < 1100 and 650 < y0 < 950, x["box"]
            break
    else:
        raise AssertionError("没有可校验的框")

    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
