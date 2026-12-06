"""多答案合并的纯逻辑测试（不联网、不开界面）。

覆盖：去重、按等级打折、省市区不进列表、上限 5 个、tag_only 标记、
"结论只到市一级就换更具体的点"、"够不够格只报一个"。
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.pipeline import _is_certain, _merge_places, _prefer_specific  # noqa: E402

# 南京新街口 / 江宁景枫中心 / 苏州平江路
NANJING = (32.0603, 118.7969)
JINGFENG = (31.93227, 118.81497)
SUZHOU = (31.3206, 120.6301)

ok = True


def check(cond, msg):
    global ok
    if not cond:
        ok = False
        print(f"  ✗ {msg}")


def item(name, lat, lon, conf, level="building", tag_only=False, ts=0):
    return {"name": name, "lat": lat, "lon": lon, "level": level,
            "confidence": conf, "reason": "", "tag_only": tag_only, "title_support": ts}


def main() -> int:
    # --- 1. 备选的兜底分要打折；省/市/区一律不进列表
    final = {"final": {"name": "海军博物馆", "lat": 36.0546, "lon": 120.3226,
                       "level": "building", "confidence": 0.75},
             "alternatives": [{"name": "平江路", "lat": 31.3206, "lon": 120.6301,
                               "level": "street", "confidence": 0.8, "reason": "另一处相似"},
                              {"name": "百色起义纪念碑", "lat": 23.908, "lon": 106.626,
                               "level": "building", "confidence": 0.12, "reason": "只有标签"}]}
    cands = [item("海军博物馆", 36.0546, 120.3226, 0.7, ts=3),
             item("青岛市", 36.0667, 120.3775, 0.9, level="city"),
             item("山东省", 36.6699, 117.0148, 0.8, level="region"),
             item("百色起义纪念碑", 23.908, 106.626, 0.5, tag_only=True)]
    r = _merge_places(final, cands, {})
    print("排序:", [(x["name"], x["level"], x["confidence"]) for x in r])
    check(r[0]["name"] == "海军博物馆", "首选必须排第一")
    check(r[0]["confidence"] == 0.75, f"首选置信度被改了: {r[0]['confidence']}")
    check(all(x["confidence"] < r[0]["confidence"] for x in r[1:]), "备选不得追平/超过首选")
    check(not any(x["level"] in ("country", "region", "city", "district") for x in r),
          f"列表里出现了行政区级: {[(x['name'], x['level']) for x in r]}")
    check(not any(x["name"] in ("青岛市", "山东省") for x in r), "省市没被过滤掉")
    street = next((x for x in r if x["name"] == "平江路"), None)
    check(street is not None and street["confidence"] < 0.75,
          f"街道路级应打折并压在首选之下: {street}")
    check(len(r) == 3, f"应 3 条（首选+平江路+百色），实际 {len(r)}")

    check(any(x["fallback"] for x in r if x["name"] == "百色起义纪念碑"), "tag_only 标记丢了")

    # --- 2. 名字不同但坐标几乎一样 → 视作同一处
    dup = {"final": {"name": "故宫博物院", "lat": 39.9163, "lon": 116.3972,
                     "level": "building", "confidence": 0.8},
           "alternatives": []}
    r2 = _merge_places(dup, [item("故宫博物院（午门）", 39.91631, 116.39721, 0.7)], {})
    check(len(r2) == 1, f"同一点应合并，实际 {[x['name'] for x in r2]}")

    # --- 3. 上限 5 个
    many = {"final": {"name": "起点", "lat": 30.0, "lon": 120.0, "level": "building",
                      "confidence": 0.9}, "alternatives": []}
    cs = [item(f"地方{i}", 31.0 + i * 0.5, 121.0 + i * 0.5, 0.5 - i * 0.01) for i in range(8)]
    r3 = _merge_places(many, cs, {})
    check(len(r3) == 5, f"应截到 5 个，实际 {len(r3)}")

    # --- 4. 备选只有名字没有坐标 → 回候选表里配
    nc = {"final": {"name": "西湖", "lat": None, "lon": None, "level": "building",
                    "confidence": 0.7},
          "alternatives": [{"name": "断桥", "lat": None, "lon": None, "confidence": 0.5}]}
    r4 = _merge_places(nc, [item("西湖", 30.2489, 120.1450, 0.7),
                            item("断桥残雪", 30.2580, 120.1470, 0.6)], {})
    print("回填:", [(x["name"], x["lat"], x["lon"]) for x in r4])
    check(len(r4) == 2 and all(x["lat"] is not None for x in r4), "没坐标的备选没配上候选坐标")

    # --- 5. 卫星回验分数要落到对应行
    ver = {"items": [{"id": "A", "name": "西湖", "lat": 30.2489, "lon": 120.1450,
                      "score": 0.86, "mismatch": ""}]}
    r5 = _merge_places(nc, [item("西湖", 30.2489, 120.1450, 0.7)], ver)
    check(r5[0]["sat"] == 0.86, f"回验分没落上: {r5[0].get('sat')}")

    # --- 6. 够不够格只报一个
    cases = [
        ([{"name": "a", "confidence": 0.9, "sat": None},
          {"name": "b", "confidence": 0.4, "sat": None}], True, "0.9 甩开 0.5 应只报一个"),
        ([{"name": "a", "confidence": 0.75, "sat": None},
          {"name": "b", "confidence": 0.5, "sat": None}], False, "75% 别装成定论"),
        ([{"name": "a", "confidence": 0.62, "sat": 0.8},
          {"name": "b", "confidence": 0.4, "sat": 0.2}], True, "回验 0.8 应能收口"),
        ([{"name": "a", "confidence": 0.62, "sat": 0.5},
          {"name": "b", "confidence": 0.55, "sat": 0.2}], False, "回验不够高就别收口"),
        ([{"name": "a", "confidence": 0.3, "sat": None}], True, "只有一个候选时天然成立"),
        ([], False, "空列表不算确定"),
        ([{"name": "a", "confidence": 0.82, "sat": None, "support": 1},
          {"name": "b", "confidence": 0.4, "sat": None}], False,
         "80% 但只有 1 条来源支持，仍要列出备选"),
        ([{"name": "a", "confidence": 0.82, "sat": None, "support": 3},
          {"name": "b", "confidence": 0.4, "sat": None}], True,
         "80% 且 3 条来源支持，可以只报一个"),
    ]
    for rows, want, why in cases:
        got = _is_certain(rows)
        check(got == want, f"{why}（期望 {want}，实际 {got}）")

    # --- 7. 票数要带到行上（_is_certain 靠它判断）
    r7 = _merge_places(final, cands, {})
    head_sup = r7[0].get("support")
    check(head_sup is not None, f"首选的来源票数没带上来: {head_sup}")

    # --- 8. 结论只到市一级 → 换同一范围内更具体的点（用户报的"景枫中心"事故）
    city_final = {"final": {"name": "南京市", "lat": NANJING[0], "lon": NANJING[1],
                            "level": "city", "confidence": 0.6}}
    jf = item("景枫中心（南京江宁）", JINGFENG[0], JINGFENG[1], 0.45)
    p1 = _prefer_specific(city_final["final"], [jf])
    print("换点:", p1 and p1["name"])
    check(p1 is not None and p1["name"] == "景枫中心（南京江宁）",
          f"市内 15km 的建筑应能顶上市级结论: {p1}")

    # 差 200 公里的同等级候选不能顶（那是另一个城市，不是"更具体"）
    far = item("平江路", SUZHOU[0], SUZHOU[1], 0.45, level="street")
    check(_prefer_specific(city_final["final"], [far]) is None, "跨市的候选不该被当成更具体的点")

    # 可信度差太多（不足原结论 6 成）也不顶
    weak = item("某小区", JINGFENG[0], JINGFENG[1], 0.3)
    check(_prefer_specific(city_final["final"], [weak]) is None, "太弱的候选不该顶掉市级结论")

    # 0.72 的市 + 0.5 的楼：这种也要顶（用户那次就是 0.72 / 0.5）
    strong_city = {"name": "南京市", "lat": NANJING[0], "lon": NANJING[1],
                   "level": "city", "confidence": 0.72}
    p15 = _prefer_specific(strong_city, [item("景枫中心", JINGFENG[0], JINGFENG[1], 0.5)])
    check(p15 is not None, "0.72 市 + 0.5 楼应当换点")

    # 已经是建筑级 → 不需要换
    check(_prefer_specific({"name": "x", "level": "building", "lat": 1, "lon": 2,
                            "confidence": 0.9}, [jf]) is None, "已经是建筑级不该再换")

    # 换完之后列表里只有具体地点，市名被过滤
    promoted = dict(city_final["final"])
    promoted.update({"name": p1["name"], "lat": p1["lat"], "lon": p1["lon"],
                     "level": p1["level"], "confidence": p1["confidence"]})
    r8 = _merge_places({"final": promoted}, [jf, far,
                                             item("南京市", NANJING[0], NANJING[1], 0.6, level="city")], {})
    print("换后排序:", [(x["name"], x["confidence"]) for x in r8])
    check(r8 and r8[0]["name"] == "景枫中心（南京江宁）", "换点后应排第一")
    check(all(x["level"] not in ("city", "region", "country", "district") for x in r8),
          "换点后列表里还有行政区")

    # --- 9. 结论本身就是市级、且没有可换的点 → 不列候选（只有结论本身）
    r9 = _merge_places(city_final, [item("南京市", NANJING[0], NANJING[1], 0.6, level="city")], {})
    check(r9 == [], f"市级结论不该生成候选排行，实际 {[(x['name'], x['level']) for x in r9]}")

    print("\n结果:", "OK" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
