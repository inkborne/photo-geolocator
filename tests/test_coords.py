"""画面里印着的坐标：水印坐标要能被本地正则读出来，并压过跑偏的模型结论。

现场：3072×4552 的小米水印图，模型第一轮 JSON 断掉 → 整轮"未定 0%"，
可 OCR 里明明有「40°13'50"N 118°18'8"E」。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import coords, pipeline

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def near(a, b, tol=1e-4):
    return abs(a - b) <= tol


def test_dms():
    print("[1] 度分秒（小米/徕卡水印原样）")
    c = coords.from_text('40°13\'50"N 118°18\'8"E')
    check("能解析", c, c)
    check("纬度 40.2306", c and near(c["lat"], 40.230556), c)
    check("经度 118.3022", c and near(c["lon"], 118.302222), c)
    check("带原始写法", c and "40°13" in c["raw"], c)

    s = coords.from_text('40°13\'50"S 118°18\'8"W')
    check("南纬西经为负", s and near(s["lat"], -40.230556) and near(s["lon"], -118.302222), s)


def test_orders():
    print("[2] 各种排列/写法")
    cases = {
        'N 40°13\'50" E 118°18\'8"': (40.230556, 118.302222),
        "北纬 40.2306 东经 118.3022": (40.2306, 118.3022),
        "118.3022°E 40.2306°N": (40.2306, 118.3022),
        "40.2306°N, 118.3022°E": (40.2306, 118.3022),
        "北纬39度54分 东经116度23分": (39.9, 116.383333),
        '湖心半岛 40°13\'50"N 118°18\'8"E 小米15': (40.230556, 118.302222),
    }
    for text, (lat, lon) in cases.items():
        c = coords.from_text(text)
        check(f"{text[:22]}…", c and near(c["lat"], lat, 2e-3) and near(c["lon"], lon, 2e-3), c)


def test_garbage():
    print("[3] 不该乱认")
    for text in ["ISO 50 1/62 23mm f1.62 1793m", "xiaomi 15 S 50 E 30", "40.2306, 118.3022",
                 '0°0\'0"N 0°0\'0"E', "", "3072x4552"]:
        check(f"拒绝 {text[:20]!r}", coords.from_text(text) is None, coords.from_text(text))


def test_lookup_wiring():
    print("[4] 查表结果里带 text_coords")
    lk = pipeline._compute_lookups('xiaomi 15 40°13\'50"N 118°18\'8"E', "")
    check("lookups 有 text_coords", lk.get("text_coords"), lk.get("text_coords"))
    check("值正确", lk["text_coords"] and near(lk["text_coords"]["lat"], 40.230556), lk.get("text_coords"))


def test_fallback_uses_coords():
    print("[5] 模型挂了也能给出水印坐标")
    rep = {"evidence": {"exif": {}, "lookups": {"text_coords": {"lat": 40.230556, "lon": 118.302222,
                                                               "raw": '40°13\'50"N 118°18\'8"E'}}}}
    out = pipeline._local_only_fallback(rep, None, None, reason="JSON 不完整：…")
    fin = out["final"]
    check("给出坐标", near(fin["lat"], 40.230556) and near(fin["lon"], 118.302222), fin)
    check("标明来源是水印", "水印" in fin["name"] or "水印" in (fin.get("coord_source") or ""), fin)
    check("不再说未定/未配置", "未配置" not in out["explanation"], out["explanation"])
    check("说明提到水印", "印着" in out["explanation"], out["explanation"])


def test_override():
    print("[6] 模型结论跑偏 → 以水印为准")
    logs = []
    f = {"name": "成都市", "lat": 30.66, "lon": 104.06, "level": "city", "confidence": 0.7}
    final = {"explanation": "模型说在成都"}
    tc = {"lat": 40.230556, "lon": 118.302222, "raw": '40°13\'50"N 118°18\'8"E'}
    changed = pipeline._apply_text_coords(f, final, tc, lambda m, l="info": logs.append(m))
    check("发生覆盖", changed)
    check("坐标换成水印", near(f["lat"], 40.230556), f)
    check("行政区名保留", f["name"] == "成都市", f["name"])
    check("旧坐标进备选", any(a.get("name") == "成都市" and near(a["lat"], 30.66)
                          for a in final.get("alternatives") or []), final)
    check("说明前插水印来源", final["explanation"].startswith("（坐标取自"), final["explanation"])
    check("日志说明差多远", any("km" in m for m in logs), logs)

    print("[6b] 点级结论跑偏 → 名字作废")
    f1 = {"name": "某栋楼", "lat": 30.66, "lon": 104.06, "level": "building", "confidence": 0.7}
    final1 = {"explanation": "x"}
    pipeline._apply_text_coords(f1, final1, tc, lambda m, l="info": None)
    check("点级名字换成水印坐标", f1["name"] == "画面水印坐标", f1["name"])

    print("[7] 差得近就不动")
    f2 = {"name": "迁西雨花谷", "lat": 40.23097, "lon": 118.30293, "level": "building", "confidence": 0.85}
    final2 = {"explanation": "原说明"}
    changed2 = pipeline._apply_text_coords(f2, final2, tc, lambda m, l="info": None)
    check("60 米不覆盖", not changed2)
    check("名字保留", f2["name"] == "迁西雨花谷", f2["name"])
    check("说明不动", final2["explanation"] == "原说明", final2["explanation"])

    print("[8] 模型没给坐标 → 直接用水印")
    f3 = {"name": "", "lat": None, "lon": None, "level": "country", "confidence": 0.0}
    final3 = {"explanation": "没坐标"}
    check("补上坐标", pipeline._apply_text_coords(f3, final3, tc, lambda m, l="info": None))
    check("坐标正确", near(f3["lat"], 40.230556), f3)


if __name__ == "__main__":
    test_dms()
    test_orders()
    test_garbage()
    test_lookup_wiring()
    test_fallback_uses_coords()
    test_override()
    print()
    if FAILS:
        print(f"{len(FAILS)} 项失败：{FAILS}")
        sys.exit(1)
    print("全绿")
