"""上一轮的卫星图不许画到新一轮的画布上。

现场：点候选 2 开始取瓦片 → 立刻点"开始定位" → 瓦片回来时 _pump 认为
rank 还是当前的 2，于是把上一轮那张图贴到"正在定位…"的画布上。

这里直接往队列里塞 ("map", (seq, rank, path)) 三种组合，看 _pump 怎么处理。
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
os.environ["GEO_CONFIG_DIR"] = str(Path(__file__).resolve().parent.parent / "tmp_cfg_ui_stale")

from app.ui import App  # noqa: E402

TMP = ROOT / "tmp_ui_stale"
ok = True


def check(cond, msg):
    global ok
    if not cond:
        ok = False
        print(f"  ✗ {msg}")
    else:
        print(f"  ok   {msg}")


def assets() -> Path:
    TMP.mkdir(exist_ok=True)
    p = TMP / "evidence_map_c1.jpg"
    Image.new("RGB", (256, 256), (46, 48, 54)).save(p)
    return p


def report(emap: Path) -> dict:
    place = {"name": "青岛栈桥", "lat": 36.0603, "lon": 120.3167, "level": "building",
             "confidence": 0.5, "reason": "", "origin": "首选", "sat": None}
    return {
        "cancelled": False,
        "work_dir": str(TMP),
        "mode": "text",
        "image": str(TMP / "x.jpg"),
        "ranked": [place, {**place, "name": "八大关景区", "lat": 36.057, "lon": 120.348}],
        "ranked_certain": True,
        "final": {"final": dict(place), "confidence": {}, "explanation": "测试用。",
                  "evidence_chain": [], "next_steps": []},
        "verify": {"enabled": False, "items": []},
        "evidence_map": str(emap),
        "evidence": {"ocr": [], "reverse": {}},
        "llm": {"round1": {"clues": [], "candidates": []}},
        "errors": [],
    }


def main() -> int:
    emap = assets()
    app = App()
    app.update()
    app._finish(report(emap))
    app.update()

    draws = {"n": 0}
    real_set = app.ev_canvas.set_image

    def counting_set(img=None, *a, **k):
        draws["n"] += 1
        return real_set(img, *a, **k)

    app.ev_canvas.set_image = counting_set

    seq_now = app._run_seq
    app._active_rank = 1                      # 假装用户点了候选 2
    app._map_cache = {}

    # --- 1. 同一轮、路径在本轮 work_dir 里：该画
    before = draws["n"]
    app.q.put(("map", (seq_now, 1, str(emap))))
    app._pump()
    check(draws["n"] == before + 1, "本轮瓦片正常画上画布")
    check(app._map_cache.get(1) == str(emap), "本轮瓦片进了缓存")

    # --- 2. 上一轮的瓦片（序号对不上）：必须丢掉
    app._map_cache = {}
    app._active_rank = 1
    stale_seq = seq_now - 1
    before = draws["n"]
    app.q.put(("map", (stale_seq, 1, str(emap))))
    app._pump()
    check(draws["n"] == before, "旧序号的瓦片没画上画布")
    check(1 not in app._map_cache, "旧序号的瓦片没进缓存")

    # --- 3. 新一轮正在跑（report 为空）时，任何瓦片都不该画
    app._run_seq = seq_now + 1
    app.report = None
    app._map_cache = {}
    app._active_rank = 1
    before = draws["n"]
    app.q.put(("map", (app._run_seq, 1, str(emap))))
    app._pump()
    check(draws["n"] == before, "跑动期间的瓦片没画上画布")
    check(1 not in app._map_cache, "跑动期间的瓦片没进缓存")

    # --- 4. 路径不在本轮 work_dir 里（同名不同内容）：也要丢
    app.report = report(emap)
    other = ROOT / "tmp_ui_stale_other"
    other.mkdir(exist_ok=True)
    op = other / "evidence_map_c1.jpg"
    Image.new("RGB", (256, 256), (10, 10, 10)).save(op)
    app._map_cache = {}
    before = draws["n"]
    app.q.put(("map", (app._run_seq, 1, str(op))))
    app._pump()
    check(draws["n"] == before, "别的目录的图没画上画布")

    # --- 5. 丢掉之后 _map_busy 必须复位，否则后续点击全被挡
    check(app._map_busy is False, "_map_busy 已复位")

    # --- 6. 一条消息处理失败不许带走整个轮询链（B1 回归）：
    # 塞一条必然抛 TypeError 的 "log"（payload 少一个参数），后面的 map 必须照常处理
    app.report = report(emap)
    app._map_cache = {}
    app._active_rank = 1
    app.q.put(("log", ("只有 msg 没有 level",)))
    before = draws["n"]
    app.q.put(("map", (app._run_seq, 1, str(emap))))
    app._pump()
    check(draws["n"] == before + 1, "坏消息没把轮询链带停，后续 map 照常处理")
    check(bool(app._pump_job), "after(120) 重排在 finally 里续上了")

    # --- 7. done/crash 带运行序号：旧一轮的完成/报错不许砸掉这一轮（B2 回归）
    app.report = None
    stage_before = app.lbl_stage.cget("text")
    stale = app._run_seq - 1
    app.q.put(("done", (stale, report(emap))))
    app.q.put(("crash", (stale, "上一轮的错误")))
    app._pump()
    check(app.report is None, "旧序号的 done 被丢掉，没覆盖新一轮的状态")
    check(app.lbl_stage.cget("text") == stage_before, "旧序号的 crash 没改状态栏")
    app.q.put(("done", (app._run_seq, report(emap))))
    app._pump()
    check(app.report is not None, "本轮序号的 done 正常生效")

    app.destroy()
    print("\n结果:", "OK" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
