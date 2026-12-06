"""交互升级回归：置信度分档、拖拽/粘贴选图、历史记录、并排对比入口、旧记录清理。

这些功能都在界面层，纯逻辑测试覆盖不到，所以真的开窗口、真的塞数据。
配置目录指到临时目录，绝不碰用户自己的 data/config.json。
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tkinter.messagebox as mb  # noqa: E402

mb.askyesno = lambda *a, **k: True
mb.showinfo = lambda *a, **k: None
mb.showerror = lambda *a, **k: None

from PIL import Image  # noqa: E402

from app import config as cfgmod  # noqa: E402

TMP = ROOT / "tmp_ui_upgrade"
TMP.mkdir(exist_ok=True)
cfgmod._CONFIG_PATH = TMP / "config.json"          # 隔离配置，别动真配置
cfgmod.config_dir = lambda: TMP                    # runs / pasted 也落在临时目录
# 粘贴落盘改走 writable_data_dir（B7：配置目录只读时 config_dir()/pasted 永远失败），
# 测试里把它也指到临时目录，绝不往用户真实的 LOCALAPPDATA 里写
cfgmod.writable_data_dir = lambda: TMP
(TMP / "config.json").write_text(json.dumps({"welcomed": True, "keep_runs": 2}), encoding="utf-8")

import tkinter as tk  # noqa: E402

from app.ui import App, HistoryDialog  # noqa: E402

ok = True


def check(cond, msg):
    global ok
    if not cond:
        ok = False
        print(f"  ✗ {msg}")
    else:
        print(f"  ok   {msg}")


def fixture() -> Path:
    for p in (ROOT / "data/fixtures/street_sign.jpg", ROOT / "data/fixtures/gugong.jpg",
              ROOT / "data/fixtures/sign_night.jpg", ROOT / "data/fixtures/navy.png"):
        if p.exists():
            return p
    raise SystemExit("找不到测试图")


def make_run(name: str, age_sec: int, img: Path) -> Path:
    d = TMP / "runs" / f"run_{name}"
    d.mkdir(parents=True, exist_ok=True)
    rep = {
        "cancelled": False, "work_dir": str(d), "image": str(img), "mode": "text",
        "ranked": [], "final": {"final": {"name": f"地点{name}", "lat": 31.0, "lon": 118.0,
                                          "level": "building", "confidence": 0.82},
                                "confidence": {}, "explanation": "", "evidence_chain": [],
                                "next_steps": []},
        "verify": {"enabled": False, "items": []}, "evidence_map": "", "evidence": {},
        "llm": {}, "errors": [], "started": "2026-10-30T12:00:00",
    }
    (d / "report.json").write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
    old = time.time() - age_sec
    os.utime(d, (old, old))
    return d


def main() -> int:
    img = fixture()
    app = App()
    app.cfg.keep_runs = 2
    app.cfg.welcomed = True
    app.update_idletasks()

    # --- 1. 置信度分档：数字必须配一个词，否则 95% 会被当成"就是这里"
    print("\n--- 置信度分档 ---")
    cases = [(0.95, "高"), (0.80, "高"), (0.79, "中"), (0.55, "中"), (0.54, "低"),
             (0.0, "低"), (None, "—"), ("0.9", "—")]
    got = {str(v): app._conf_band(v)[0] for v, _ in cases}
    for v, want in cases:
        check(got[str(v)] == want, f"{v!r} → {got[str(v)]}（期望 {want}）")

    # --- 2. 选图：拖拽 / 粘贴 / 非法文件
    print("\n--- 选图入口 ---")
    txt = TMP / "note.txt"
    txt.write_text("not an image", encoding="utf-8")
    app.image_path = None
    app._use_image(txt)
    check(app.image_path is None, "非图片文件被拒绝")
    app._on_drop([str(txt), str(img)])
    check(app.image_path == img, f"拖拽取第一个图片文件（实际 {app.image_path}）")

    # 粘贴：模拟剪贴板里是一张位图（截图场景，没有文件路径）
    from PIL import ImageGrab

    shot = Image.new("RGB", (40, 30), (10, 20, 30))
    real = ImageGrab.grabclipboard
    ImageGrab.grabclipboard = lambda: shot
    try:
        app._paste_image()
    finally:
        ImageGrab.grabclipboard = real
    pasted = app.image_path
    check(bool(pasted and "pasted" in str(pasted) and Path(str(pasted)).exists()),
          f"粘贴位图落盘并选中（实际 {pasted}）")
    if pasted and Path(str(pasted)).exists():
        with Image.open(pasted) as im:
            check(im.size == (40, 30), f"粘贴的图尺寸正确（{im.size}）")

    # --- 3. 并排对比按钮：候选 ≥2 才出现
    print("\n--- 并排对比 ---")

    def fake_report(n):
        ranked = [{"name": f"候选{i}", "lat": 30.0 + i, "lon": 120.0 + i, "level": "building",
                   "confidence": 0.6, "reason": "", "origin": "候选", "sat": None}
                  for i in range(n)]
        return {"cancelled": False, "work_dir": str(TMP), "image": str(img), "mode": "text",
                "ranked": ranked, "final": {"final": ranked[0], "confidence": {},
                                            "explanation": "", "evidence_chain": [],
                                            "next_steps": []},
                "verify": {"enabled": False, "items": []}, "evidence_map": "",
                "evidence": {}, "llm": {}, "errors": []}

    app._finish(fake_report(1))
    app.update_idletasks()
    check(not app.btn_compare.winfo_ismapped(), "只有一个候选时不显示「并排对比」")
    app._finish(fake_report(3))
    app.update_idletasks()
    check(app.btn_compare.winfo_ismapped(), "两个以上候选时出现「并排对比」")

    # --- 4. 历史：默认只提示不删除；显式开启自动清理才动手
    print("\n--- 历史清理 ---")
    for i, age in enumerate((3600, 1800, 600, 60)):
        make_run(f"old{i}", age, img)
    app.cfg.auto_clean = False
    app._maybe_cleanup_runs()
    left = sorted(p.name for p in (TMP / "runs").iterdir() if p.is_dir())
    check(len(left) == 4, f"默认不自动删除历史（实际留下 {len(left)} 个）")
    app.cfg.auto_clean = True
    app._maybe_cleanup_runs()
    left = sorted(p.name for p in (TMP / "runs").iterdir() if p.is_dir())
    check(left == ["run_old2", "run_old3"], f"开启后只保留最新 2 次（实际 {left}）")

    # --- 5. 历史窗口：能列出来、点一条能载回主界面
    print("\n--- 历史窗口 ---")
    dlg = HistoryDialog(app)
    dlg.update_idletasks()
    rows = [w for w in dlg.inner.winfo_children()]
    check(len(rows) == 2, f"列出 {len(rows)} 条记录（应为 2）")
    target = TMP / "runs" / "run_old3"
    dlg._open(target)
    app.update_idletasks()
    final = (app.report or {}).get("final", {}).get("final", {})
    check(final.get("name") == "地点old3", f"点历史载入了结论（实际 {final.get('name')}）")
    check(app.image_path == img, "历史记录把原图也接回了")

    # --- 6. 运行中动历史必须被拒（B2 回归）：载入会砸掉运行状态（_finish 覆盖整页、
    # 任务停不掉），清空会删掉正在写入的运行目录
    print("\n--- 运行中的历史门禁 ---")
    blocker = threading.Thread(target=lambda: time.sleep(30), daemon=True)
    app.worker = blocker
    blocker.start()
    try:
        dlg2 = HistoryDialog(app)
        dlg2.update_idletasks()
        before_name = (app.report or {}).get("final", {}).get("final", {}).get("name")
        dlg2._open(TMP / "runs" / "run_old2")          # 运行中点开旧记录：必须被拒
        after_name = (app.report or {}).get("final", {}).get("final", {}).get("name")
        try:
            alive = bool(dlg2.winfo_exists())
        except Exception:
            alive = False
        check(after_name == before_name and alive,
              f"运行中载入历史被拒绝（报告没被换掉 {after_name!r}、窗口没关 {alive}）")
        dlg2._clear()                                  # 运行中清空：必须被拒
        left = sorted(p.name for p in (TMP / "runs").iterdir() if p.is_dir())
        check(left == ["run_old2", "run_old3"], f"运行中清空历史被拒绝，记录还在（实际 {left}）")
        dlg2.destroy()
    finally:
        app.worker = None

    app.destroy()
    print("\n结果:", "OK" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
