"""回验结果在界面上的呈现：按钮出现、点一下能切到对比图、再点能切回来。

不跑真实流水线，直接塞一份带 verify 字段的假报告给 _finish。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tkinter.messagebox as mb  # noqa: E402

mb.askyesno = lambda *a, **k: True
mb.showinfo = lambda *a, **k: None
mb.showerror = lambda *a, **k: print("  [弹窗-错误]", a)

from PIL import Image  # noqa: E402

import os  # noqa: E402

# 测试不许碰用户真实的 data/ 目录（历史记录、配置都在里面）
os.environ["GEO_CONFIG_DIR"] = str(Path(__file__).resolve().parent.parent / "tmp_cfg_ui_verify")

from app.ui import App  # noqa: E402

TMP = ROOT / "tmp_ui_verify"


def make_assets():
    TMP.mkdir(exist_ok=True)
    sheet = TMP / "compare.jpg"
    emap = TMP / "evidence_map.jpg"
    Image.new("RGB", (1020, 374), (32, 34, 40)).save(sheet)
    Image.new("RGB", (768, 768), (46, 48, 54)).save(emap)
    return sheet, emap


def fake_report(sheet: Path, emap: Path) -> dict:
    return {
        "cancelled": False,
        "work_dir": str(TMP),
        "mode": "text",
        "image": str(TMP / "x.jpg"),
        "final": {
            "final": {"name": "北京颐和园佛香阁", "lat": 39.998056, "lon": 116.267937,
                      "level": "building", "confidence": 0.8},
            "confidence": {"country": 0.95, "city": 0.85, "street": 0.6},
            "explanation": "识图标签直接命中颐和园佛香阁。",
            "evidence_chain": ["识图标签 → 颐和园佛香阁"],
            "next_steps": ["用街景确认万寿山前山视角"],
        },
        "verify": {
            "enabled": True,
            "skipped": "",
            "items": [
                {"id": "A", "name": "北京市东城区", "lat": 39.9173, "lon": 116.3908,
                 "score": 0.85, "match": "宫殿中轴对称", "mismatch": "视角差较大", "map": str(emap)},
                {"id": "B", "name": "成都市武侯区", "lat": 30.6468, "lon": 103.9802,
                 "score": 0.15, "match": "都是建成区", "mismatch": "路网为棋盘格", "map": str(emap)},
            ],
            "best": "北京市东城区",
            "verdict": "A 明显更吻合",
            "sheet": str(sheet),
        },
        "evidence_map": str(emap),
        "evidence": {"ocr": [{"text": "国", "conf": 0.9, "box": [1, 1, 9, 9]}],
                     "reverse": {"similar": [{"site": "a.com"}], "titles": ["颐和园佛香阁"]}},
        "llm": {"round1": {"clues": [{"text": "x"}], "candidates": [{"name": "y"}]}},
        "errors": [],
    }


def main() -> int:
    sheet, emap = make_assets()
    ok = True

    app = App()
    app.update()
    app._finish(fake_report(sheet, emap))
    app.update()

    mapped = bool(app.btn_verify.winfo_ismapped())
    print(f"按钮可见: {mapped}")
    if not mapped:
        ok = False
        print("  ✗ 有回验结果时按钮没出现")

    expl = app.txt_expl.get("1.0", "end")
    has_block = "卫星回验" in expl and "85%" in expl
    print(f"说明区含回验段落: {has_block}")
    if not has_block:
        ok = False
        print(f"  ✗ 说明区内容: {expl[:200]!r}")

    # 切到对比图
    app._toggle_verify()
    app.update()
    chip1 = app.chip_geo._text
    print(f"切换后角标: {chip1!r} | 按钮: {app.btn_verify.cget('text')!r}")
    if chip1 != "回验对比":
        ok = False
        print("  ✗ 没切到回验视图")

    # 切回卫星图
    app._toggle_verify()
    app.update()
    chip2 = app.chip_geo._text
    print(f"切回后角标: {chip2!r} | 按钮: {app.btn_verify.cget('text')!r}")
    if chip2 != "卫星影像":
        ok = False
        print("  ✗ 没切回卫星影像")

    # 没有回验的报告：按钮必须消失
    rep = fake_report(sheet, emap)
    rep["verify"] = {"enabled": False, "skipped": "未配置视觉模型", "items": []}
    app._finish(rep)
    app.update()
    gone = not app.btn_verify.winfo_ismapped()
    print(f"无回验时按钮隐藏: {gone}")
    if not gone:
        ok = False
        print("  ✗ 没有回验结果却还留着按钮")

    app.destroy()
    print("\n结果:", "OK" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
