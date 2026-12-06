"""多答案列表的界面行为：几个候选就画几行、点一行换地图、只有一个时收起。

不跑流水线，直接塞带 ranked 字段的假报告给 _finish。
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
os.environ["GEO_CONFIG_DIR"] = str(Path(__file__).resolve().parent.parent / "tmp_cfg_ui_ranked")

from app.ui import App  # noqa: E402

TMP = ROOT / "tmp_ui_ranked"
ok = True


def check(cond, msg):
    global ok
    if not cond:
        ok = False
        print(f"  ✗ {msg}")


def assets():
    TMP.mkdir(exist_ok=True)
    emap = TMP / "evidence_map.jpg"
    Image.new("RGB", (768, 768), (46, 48, 54)).save(emap)
    return emap


def row(name, lat, lon, conf, level="building", origin="候选", reason="", sat=None, fb=False):
    return {"name": name, "lat": lat, "lon": lon, "level": level,
            "confidence": conf, "reason": reason, "origin": origin,
            "sat": sat, "fallback": fb}


PLACES = [
    row("中国人民解放军海军博物馆", 36.05461, 120.32266, 0.62, reason="4 条来源标题指向这里", origin="首选"),
    row("青岛栈桥", 36.06030, 120.31670, 0.40, reason="另一处相似的海滨地标"),
    row("百色起义纪念碑", 23.90804, 106.62612, 0.35, reason="只有识图标签", fb=True),
    row("八大关景区", 36.05700, 120.34800, 0.30, level="street", reason="城区内的备选"),
]


def report(ranked, emap):
    top = ranked[0] if ranked else {"name": "", "lat": None, "lon": None}
    return {
        "cancelled": False,
        "work_dir": str(TMP),
        "mode": "text",
        "image": str(TMP / "x.jpg"),
        "ranked": ranked,
        "ranked_certain": len(ranked) <= 1,
        "final": {
            "final": {"name": top["name"], "lat": top["lat"], "lon": top["lon"],
                      "level": top.get("level", ""), "confidence": top.get("confidence", 0.0)},
            "confidence": {"country": 0.9, "city": 0.6},
            "explanation": "测试用。",
            "evidence_chain": [],
            "next_steps": [],
        },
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

    # --- 多个候选
    app._finish(report(PLACES, emap))
    app.update()
    rows = app.alt_rows
    shown = len(rows)
    vis = bool(app.alt_card.winfo_ismapped())
    print(f"4 个候选 → 画出 {shown} 行, 面板可见={vis}")
    check(shown == 4, f"应画 4 行，实际 {shown}")
    check(vis, "面板不可见")

    names = [r._full_name for r in rows]
    check(names[0] == "中国人民解放军海军博物馆", f"第一行应是首选，实际 {names[0]!r}")
    check(names == [p["name"] for p in PLACES], f"行顺序不对: {names}")
    check(app.lbl_name.cget("text") == PLACES[0]["name"], "标题没显示首选")
    print(f"第一行显示：{rows[0].lbl_name.cget('text')!r}")
    check(rows[0]._active and not rows[1]._active, "默认高亮不是第一行")

    # 置信度必须单调不增（首选除外永远在第一）
    confs = [r.item["confidence"] for r in rows]
    check(confs == sorted(confs, reverse=True), f"置信度不是降序: {confs}")

    # --- 点第三行：标题/坐标/高亮都要跟着换（地图用缓存，别联网）
    app._map_cache[2] = str(emap)
    app._pick_ranked(rows[2])
    app.update()
    check(app.lbl_name.cget("text") == "百色起义纪念碑", f"点击后标题={app.lbl_name.cget('text')!r}")
    check(app._active_rank == 2, f"_active_rank={app._active_rank}")
    check(rows[2]._active and not rows[0]._active, "高亮没转移")
    check(app._active_coord == (23.90804, 106.62612), f"_active_coord={app._active_coord}")

    # --- 超过 5 个只画 5 行
    many = PLACES + [row(f"候选{i}", 30.0 + i, 110.0 + i, 0.2) for i in range(4)]
    app._finish(report(many, emap))
    app.update()
    print(f"8 个候选 → 画出 {len(app.alt_rows)} 行（上限 5）")
    check(len(app.alt_rows) == 5, f"应截到 5 行，实际 {len(app.alt_rows)}")

    # --- 省/市/区级不进列表（哪怕报告里塞进来了，界面也要挡掉）
    mixed = PLACES[:2] + [row("南京市", 32.0603, 118.7969, 0.9, level="city"),
                          row("江苏省", 32.06, 118.79, 0.8, level="region")]
    app._finish(report(mixed, emap))
    app.update()
    shown_names = [r._full_name for r in app.alt_rows]
    print(f"混入省市 → 画出 {len(app.alt_rows)} 行: {shown_names}")
    check(len(app.alt_rows) == 2, f"省市应被挡掉，实际 {shown_names}")
    check(not any(n in ("南京市", "江苏省") for n in shown_names), "列表里出现了省市")

    # --- 只有一个候选：整块收起
    app._finish(report(PLACES[:1], emap))
    app.update()
    hidden = not app.alt_card.winfo_ismapped()
    print(f"1 个候选 → 面板隐藏={hidden}")
    check(hidden, "只有一个答案时不该占地方")

    # --- 没有 ranked 字段的旧报告：不崩，按 final 画一个并收起
    old = report([], emap)
    old.pop("ranked")
    old.pop("ranked_certain")
    old["final"]["final"] = {"name": "北京故宫博物院", "lat": 39.916438, "lon": 116.390787,
                             "level": "building", "confidence": 0.62}
    app._finish(old)
    app.update()
    check(app.lbl_name.cget("text") == "北京故宫博物院", f"旧报告标题={app.lbl_name.cget('text')!r}")
    check(not app.alt_card.winfo_ismapped(), "旧报告不该出现候选面板")

    # --- 字段收口（B3 回归）：手改/老版本报告的字符串数字、百分制置信度、
    # 缺字段、说明是列表——不许崩；数值统一归一到 0~1 浮点
    dirty = report([row("手改候选", "36.05", "120.32", "62")], emap)
    dirty["final"]["final"] = {"name": "手改报告", "lat": "36.05", "lon": "120.32",
                               "level": "building", "confidence": "85", "coarse": True}
    dirty["final"]["explanation"] = ["说明是列表", "也不许崩"]
    dirty["verify"] = {"enabled": True, "verdict": "A 更吻合",
                       "items": [{"id": 1, "name": 7, "score": "85"},
                                 {"score": 0.5}]}
    dirty["evidence"] = "证据块不是 dict"
    app._finish(dirty)
    app.update()
    check(app._active_coord == (36.05, 120.32), f"字符串坐标归一成浮点（实际 {app._active_coord}）")
    it0 = app.report["verify"]["items"][0]
    check(isinstance(it0["score"], float) and abs(it0["score"] - 0.85) < 1e-9,
          f"百分制分数归一成 0.85（实际 {it0['score']!r}）")
    check(it0["id"] == "1" and it0["name"] == "7",
          f"回验条目字段收口（实际 {it0['id']!r}/{it0['name']!r}）")
    check(app.report["verify"]["items"][1]["id"] == "2", "缺 id 的条目补了序号")
    check(app.report["final"]["final"]["confidence"] == 0.85,
          f"百分制置信度归一成 0.85（实际 {app.report['final']['final']['confidence']!r}）")
    expl = app.txt_expl.get("1.0", "end")
    check("吻合度 85%" in expl, f"回验行按归一后的分数显示（实际 {expl[:120]!r}）")

    app.destroy()
    print("\n结果:", "OK" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
