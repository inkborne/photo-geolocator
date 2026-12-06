"""只到省级的结论：说清"在哪个省"，别给假门牌。"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import pipeline
from app import conclusion  # noqa: E402

ok: list[tuple[str, bool, object]] = []


def check(name: str, cond, extra=""):
    ok.append((name, bool(cond), extra))


def mk(status="country", name="中国（城市无法确定）", conf=0.55, lat=None, lon=None):
    ev = {
        "lookups": {},
        "reverse": {"tags": ["晚霞"], "sources": [
            {"title": "好时光都该被宝贝因为有限。挑战最美日落大学#学校的天空"},
            {"title": "40度夏日的晚霞"},
        ]},
        "ocr": [],
    }
    report = {"evidence": ev}
    final = {
        "final": {"name": name, "lat": lat, "lon": lon, "level": status, "confidence": conf},
        "explanation": "图里没有 EXIF/GPS，24 张相似图都来自中国大陆平台，蓝色彩钢厂房与通信铁塔属城郊开发区形貌。",
        "confidence": {"country": 0.55, "region": 0.15, "city": 0.03, "street": 0.0},
        "evidence_chain": [],
    }
    return report, final


def nolog(*a, **k):
    pass


# ---------- 1. 只到国别：不改坐标，改名字，补场景
report, final = mk()
scope = pipeline._apply_coarse(report, final, final["final"], nolog)
f = final["final"]
check("认成国别级", scope == "country", scope)
check("名字说清省份未定", f["name"] == "中国（省份未定）", f["name"])
check("不硬给坐标", f["lat"] is None and f["lon"] is None, f)
check("坐标来源不编", "coord_source" not in f, f.get("coord_source"))
check("地址链退到国别", f["address"]["chain"] == ["中国"] and f["address"]["coarse"], f["address"])
check("场景推测写进说明", final["explanation"].startswith("场景推测："), final["explanation"][:40])
check("场景认出校园", "学校" in final["explanation"] or "校园" in final["explanation"],
      final["explanation"][:80])
check("场景带上来源标题", "来源标题" in final["explanation"] and "学校" in final["explanation"],
      final["explanation"][:120])

# ---------- 2. 模型给了省：名字换成"广东省（城市未定）"
old_pt = conclusion._province_point
conclusion._province_point = lambda region, session=None: (23.135, 113.265)
report, final = mk(name="中国（城市无法确定）")
final["region_guess"] = {"name": "广东省", "confidence": 0.42, "reason": "盛夏高温 + 华南城郊"}
scope = pipeline._apply_coarse(report, final, final["final"], nolog)
f = final["final"]
check("认成省级", scope == "province", scope)
check("名字带省名", f["name"] == "广东省（城市未定）", f["name"])
check("层级改成 region", f["level"] == "region", f["level"])
check("可信度按省一级", abs(f["confidence"] - 0.42) < 1e-6, f["confidence"])
check("地址只到省", f["address"]["chain"] == ["中国", "广东省"], f["address"])
check("省中心仅示意", "仅示意" in str(f.get("coord_source")), f.get("coord_source"))
check("报告记下省", report.get("coarse", {}).get("region") == "广东省", report.get("coarse"))

# ---------- 3. 有坐标就不动（真定到点的结论不走这条路）
report, final = mk(status="city", name="南京市", conf=0.7, lat=32.06, lon=118.79)
f = final["final"]
before = dict(f)
check("有坐标不处理", pipeline._apply_coarse(report, final, f, nolog) is None, f)
check("有坐标不改名", f["name"] == before["name"], f["name"])

# ---------- 3b. 省级结论却带着候选坐标：那个点要丢掉（否则反查出假门牌）
report, final = mk(name="广东省", conf=0.5, lat=23.13, lon=113.26)
final["final"]["coord_source"] = "取自候选「某某大楼」"
conclusion._province_point = lambda region, session=None: (23.135, 113.265)
f = final["final"]
pipeline._apply_coarse(report, final, f, nolog)
check("省级结论改用省中心", f.get("coord_source") == "广东省的省级中心，仅示意（不是拍摄点）",
      f.get("coord_source"))
check("名字仍标明城市未定", f["name"] == "广东省（城市未定）", f["name"])

# ---------- 3c. EXIF GPS 优先，不降级
report, final = mk(name="广东省", conf=0.5, lat=23.13, lon=113.26)
final["final"]["coord_source"] = "照片 EXIF GPS"
check("EXIF 坐标不被丢弃", pipeline._apply_coarse(report, final, final["final"], nolog) is None)

# ---------- 4. 水印坐标优先，别被"只到省级"覆盖
report, final = mk()
report["evidence"]["lookups"]["text_coords"] = {"lat": 40.23, "lon": 118.30, "raw": "40°13'50\"N"}
check("水印坐标存在就不降级", pipeline._apply_coarse(report, final, final["final"], nolog) is None)

# ---------- 5. 省名从车牌来（离线表是硬证据）
report, final = mk()
report["evidence"]["lookups"]["plates"] = [
    {"plate": "粤B·12345", "strength": "strong", "admin1": "广东省", "admin2": "深圳市"}]
nm, conf, why = pipeline._guess_region(final, final["final"], report)
check("车牌给省名", nm == "广东省", (nm, conf, why))
check("车牌理由写清", "车牌" in why, why)

# ---------- 6. 备选里的省也算
report, final = mk()
final["alternatives"] = [{"name": "江苏省", "level": "region", "confidence": 0.3}]
nm, _c, _w = pipeline._guess_region(final, final["final"], report)
check("备选里的省可用", nm == "江苏省", nm)

# ---------- 7. 省名识别：别把"中国"当省，别把连写当地名
check("识别省", pipeline._prov_name("广东省") == "广东省")
check("识别自治区", pipeline._prov_name("广西壮族自治区") == "广西壮族自治区")
check("识别直辖市", pipeline._prov_name("北京市") == "北京市")
check("连写取省", pipeline._prov_name("广东省湛江市") == "广东省", pipeline._prov_name("广东省湛江市"))
check("中国不是省", pipeline._prov_name("中国") == "", pipeline._prov_name("中国"))
check("括号说明去掉", pipeline._prov_name("广东省（城市未定）") == "广东省")

# ---------- 8. 粗结论的地址不会被反查成门牌
calls = []
pipeline.geoctx.reverse = lambda lat, lon, session=None: calls.append((lat, lon)) or {"chain": ["中国", "广东省", "广州市"]}
report, final = mk(name="中国（城市无法确定）")
conclusion._province_point = lambda region, session=None: (23.135, 113.265)
final["region_guess"] = {"name": "广东省", "confidence": 0.4}
pipeline._apply_coarse(report, final, final["final"], nolog)
pipeline._attach_address(report, None, nolog)
check("粗结论不反查门牌", not calls, calls)
check("地址还是省那条", final["final"]["address"]["chain"] == ["中国", "广东省"],
      final["final"]["address"])

# ---------- 9. 只到省级时不许把候选顶上来
report, final = mk()
final["final"]["coarse"] = "country"
cands = [{"name": "某某大楼", "lat": 23.1, "lon": 113.2, "level": "building", "confidence": 0.8}]
check("粗结论不换点", pipeline._prefer_specific(final["final"], cands) is None)

# ---------- 10. 场景识别：模型自己的说法也要能用
check("场景：厂房", pipeline._scene_guess({}, "典型开发区、城郊物流园的钢构厂房")[0][0].startswith("厂房"))
check("场景：空", pipeline._scene_guess({}, "什么也看不出来") == [])
check("场景句不含重复", pipeline._scene_text([("学校 / 校园", ["学校的天空"])], "省份").count("学校") >= 1)

# ---------- 11. 只到大区：比"中国"有用，但不装成省
report, final = mk()
final["region_guess"] = {"name": "华东或华南（长江中下游/南方）", "confidence": 0.2, "reason": ""}
scope = pipeline._apply_coarse(report, final, final["final"], nolog)
f = final["final"]
check("认成大区", scope == "area", scope)
check("大区名", f["name"] == "华东或华南一带（省份未定）", f["name"])
check("大区地址", f["address"]["chain"] == ["中国", "华东或华南一带"], f["address"])
check("大区不给坐标", f["lat"] is None, f)
check("大区识别", pipeline._area_of("华东或华南（长江中下游/南方）") == "华东或华南",
      pipeline._area_of("华东或华南（长江中下游/南方）"))
check("大区不误伤", pipeline._area_of("中国") == "", pipeline._area_of("中国"))

conclusion._province_point = old_pt

bad = [x for x in ok if not x[1]]
for name, good, extra in ok:
    print(("  ok  " if good else "  FAIL") + f" {name}" + ("" if good else f"  ← {extra!r}"))
print(f"\n{len(ok) - len(bad)}/{len(ok)} 通过")
sys.exit(1 if bad else 0)
