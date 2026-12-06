"""GUI 全流程冒烟测试：真开窗口 → 选图 → 开始定位 → 等结论 → 再测中途停止。

跑法：.venv\\Scripts\\python.exe test_gui_flow.py
不需要 API Key（无 Key 时走本地取证兜底），也不需要网络（关掉反向搜图）。
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tkinter.messagebox as mb  # noqa: E402

# 无 Key 时会弹"要继续吗"，测试里直接放行
mb.askyesno = lambda *a, **k: True
mb.showinfo = lambda *a, **k: None
mb.showerror = lambda *a, **k: print("  [弹窗-错误]", a)

import os  # noqa: E402

# 测试不许碰用户真实的 data/ 目录（历史记录、配置都在里面）
os.environ["GEO_CONFIG_DIR"] = str(Path(__file__).resolve().parent.parent / "tmp_cfg_gui_flow")

from app.ui import App  # noqa: E402

IMG = ROOT / "data" / "fixtures" / "street_sign.jpg"


def run_once(label: str, cancel_after: float | None = None) -> bool:
    print(f"--- {label} ---")
    app = App()
    app.cfg.enable_reverse_search = False
    app.cfg.api_key = ""  # 强制走本地取证，避免测试真实调用模型
    app.image_path = IMG
    app._load_preview()
    app.update_idletasks()

    t0 = time.time()
    app.start()
    sent = {"v": False}
    ok = {"v": False}

    def poll():
        if cancel_after is not None and not sent["v"] and time.time() - t0 > cancel_after:
            app.stop()
            sent["v"] = True
            print(f"  已发送停止（{time.time() - t0:.1f}s）")
        if app.report is not None:
            rep = app.report
            final = (rep.get("final") or {}).get("final") or {}
            print(f"  耗时 {time.time() - t0:.1f}s | 取消={rep.get('cancelled')} | errors={rep.get('errors')}")
            print(f"  结论区: {app.lbl_conclusion.cget('text')!r}")
            print(f"  坐标区: {app.lbl_coord.cget('text')!r}")
            print(f"  阶段栏: {app.lbl_stage.cget('text')!r} | 进度={app.pbar['value']}")
            print(f"  按钮: start={app.btn_start.cget('state')} stop={app.btn_stop.cget('state')} pick={app.btn_pick.cget('state')}")
            print(f"  日志行数: {len(app.txt_log.get('1.0', 'end').strip().splitlines())}")
            ok["v"] = True
            app.destroy()
            return
        if time.time() - t0 > 180:
            print("  !! 超时未出结论")
            app.destroy()
            return
        app.after(250, poll)

    app.after(250, poll)
    app.mainloop()
    return ok["v"]


def main() -> int:
    a = run_once("正常跑完")
    b = run_once("运行中停止", cancel_after=0.8)
    print("\n结果:", "OK" if (a and b) else "失败")
    return 0 if (a and b) else 1


if __name__ == "__main__":
    raise SystemExit(main())
