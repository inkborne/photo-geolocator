"""高德 / 百度地理编码的回归测试。

**坐标转换是这里唯一能悄悄错掉、而且错了以后整套结果全废的一环**：
GCJ-02 或 BD-09 当成 WGS-84 用，图钉会偏 300~600 米——卫星图上就是"隔一条街"。

纯离线部分不联网也能跑（CI 里安全）；带 --net 时才真去请求两家 API。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import geomap, geoctx

FAIL: list[str] = []


def check(cond: bool, msg: str) -> None:
    if not cond:
        FAIL.append(msg)
        print(f"  FAIL {msg}")


def near(a: float, b: float, tol: float) -> bool:
    return abs(a - b) <= tol


# ---------------------------------------------------------------- 坐标系
def test_roundtrip() -> None:
    print("[1] 坐标往返")
    # 取几个分布很开的真实点：北京、南京、成都、乌鲁木齐
    for lat, lon in [(39.908722, 116.397499), (31.931974, 118.815058),
                     (30.657, 104.053), (43.826, 87.617)]:
        g = geomap.wgs84_to_gcj02(lat, lon)
        back = geomap.gcj02_to_wgs84(*g)
        check(near(back[0], lat, 1e-6) and near(back[1], lon, 1e-6),
              f"gcj 往返漂了 {abs(back[0]-lat):.2e}/{abs(back[1]-lon):.2e} @ {lat},{lon}")

        b = geomap.gcj02_to_bd09(*g)
        back2 = geomap.bd09_to_wgs84(*b)
        check(near(back2[0], lat, 1e-5) and near(back2[1], lon, 1e-5),
              f"bd09 往返漂了 {abs(back2[0]-lat):.2e}/{abs(back2[1]-lon):.2e} @ {lat},{lon}")


def test_offset_direction() -> None:
    """偏移方向必须是往东北。反过来就说明经纬度传参顺序写反了——
    这个 bug 眼睛看不出来，但每个点都会偏到几十公里外。"""
    print("[2] 偏移方向")
    lat, lon = 39.908722, 116.397499
    glat, glon = geomap.wgs84_to_gcj02(lat, lon)
    check(glat > lat, f"GCJ 纬度没往北偏：{lat} → {glat}")
    check(glon > lon, f"GCJ 经度没往东偏：{lon} → {glon}")
    check(0.001 < glat - lat < 0.01, f"北京纬度偏移量异常：{glat-lat:.5f}")
    check(0.001 < glon - lon < 0.01, f"北京经度偏移量异常：{glon-lon:.5f}")


def test_out_of_china() -> None:
    print("[3] 境外不偏移")
    # 东京、纽约：GCJ-02 只在中国境内加密，境外的"转换"必须是恒等
    for lat, lon in [(35.68, 139.76), (40.71, -74.00)]:
        g = geomap.wgs84_to_gcj02(lat, lon)
        check(g == (lat, lon), f"境外点被偏移了：{lat},{lon} → {g}")


# ---------------------------------------------------------------- 打分
def test_affinity() -> None:
    print("[4] 名字贴合度")
    cases = [
        ("景枫中心", "景枫中心", 1.0),
        ("颐和园-佛香阁", "北京颐和园佛香阁", None),      # 包含关系，应当 >= 0.8
        ("北京南站(南进站口)", "北京南站", None),          # 包含但名字长，应当 < 0.8
        ("陕西省西安市未央区太和殿", "故宫太和殿", None),   # 只共享"太和殿"
        ("故宫博物院-太和殿", "故宫太和殿", None),
    ]
    vals = {}
    for name, query, want in cases:
        v = geomap._affinity(name, query)
        vals[name] = v
        if want is not None:
            check(near(v, want, 1e-6), f"{name!r} vs {query!r} 期望 {want}，得到 {v:.3f}")
        check(0.0 <= v <= 1.0, f"贴合度越界：{name!r} = {v}")

    check(vals["颐和园-佛香阁"] > 0.8, "「颐和园-佛香阁」没被认成高度贴合")
    check(vals["故宫博物院-太和殿"] > vals["陕西省西安市未央区太和殿"],
          "正确的「故宫博物院-太和殿」没能压过西安那条")


def test_penalty() -> None:
    print("[5] 附属设施降权")
    cases = [
        ("宽窄巷子(地铁站)", "成都宽窄巷子"),
        ("景枫中心地下停车场", "景枫中心"),
        ("杭州西湖断桥店", "杭州西湖断桥"),
        ("北京南站(南进站口)", "北京南站"),
        ("宽窄巷子(B口)", "成都宽窄巷子"),
        ("外婆家(西湖断桥店)", "杭州西湖断桥"),
    ]
    for name, query in cases:
        check(geomap._penalty(name, query) > 0, f"{name!r} 没被识别成附属设施")
    # 用户自己就问"停车场"时不能降权，否则永远找不到
    check(geomap._penalty("景枫中心地下停车场", "景枫中心地下停车场") == 0,
          "查询本身就是停车场，却被降权了")
    check(geomap._penalty("景枫中心", "景枫中心") == 0, "本体被误降权了")


def test_rank() -> None:
    print("[6] 排序")
    items = [
        {"name": "宽窄巷子(地铁站)", "level": "兴趣点"},
        {"name": "宽窄巷子景区", "level": "兴趣点"},
        {"name": "宽窄巷子(B口)", "level": "兴趣点"},
    ]
    top = geomap._rank([dict(x) for x in items], "成都宽窄巷子")[0]["name"]
    check(top == "宽窄巷子景区", f"排序第一名是 {top!r}，应该是景区本体")

    items2 = [
        {"name": "北京南站(地铁站)", "level": "兴趣点"},
        {"name": "北京南站", "level": "兴趣点"},
    ]
    top2 = geomap._rank([dict(x) for x in items2], "北京南站")[0]["name"]
    check(top2 == "北京南站", f"排序第一名是 {top2!r}，应该是车站本体")


def test_admin_bonus() -> None:
    """行政区同名要压过"行政名 + 后缀"的 POI。

    现场案例：查"北京市东城区"，高德返回的「北京市东城区图书馆」得分高于「东城区」，
    因为查询串被结果名完整包含时按长度比打折——带后缀反而更像。
    """
    print("[6b] 行政区加分")
    cases = [("北京市东城区", "东城区"), ("江苏省南京市", "南京市"),
             ("江苏省南京市江宁区", "江宁区"), ("内蒙古自治区呼和浩特市", "呼和浩特市")]
    for q, seg in cases:
        got = geomap._admin_last(q)
        check(got == seg, f"_admin_last({q!r}) 得到 {got!r}，应为 {seg!r}")
    # 不含行政区的查询不能乱切，否则边缘字会被当成"区/县/市"
    for q in ("成都宽窄巷子", "杭州西湖断桥", "景枫中心", "西安钟楼", "南京路"):
        check(geomap._admin_last(q) == "", f"{q!r} 被切出了行政区 {geomap._admin_last(q)!r}")

    check(geomap._admin_bonus("东城区", "北京市东城区") > 0, "同名行政区没加分")
    check(geomap._admin_bonus("东城区", "东城区") > 0, "查询就是区名时没加分")
    check(geomap._admin_bonus("北京市东城区图书馆", "北京市东城区") == 0,
          "带后缀的 POI 不该共享行政区加分")
    check(geomap._admin_bonus("南山区科技园", "深圳市南山区") == 0,
          "以区名开头的园区不该共享行政区加分")

    items = [
        {"name": "北京市东城区图书馆", "level": "兴趣点"},
        {"name": "北京市东城区文化馆", "level": "兴趣点"},
        {"name": "东城区", "level": "兴趣点"},
    ]
    top = geomap._rank([dict(x) for x in items], "北京市东城区")[0]["name"]
    check(top == "东城区", f"排序第一名是 {top!r}，应为行政区本体")


def test_level_map() -> None:
    print("[7] 等级映射")
    check(geomap._level_rank("门牌号") > geomap._level_rank("道路") > geomap._level_rank("市")
          > geomap._level_rank("省"), "精细等级没有单调性")
    check(geomap._osm_type("市") == "city" and geomap._osm_type("区县") == "district"
          and geomap._osm_type("兴趣点") == "poi", "osm_type 映射不对")


# ---------------------------------------------------------------- provider 链
def test_keys() -> None:
    print("[8] key 开关")
    geoctx.set_keys("", "")
    check(geoctx.providers() == [], "没配 key 时不该有第三方 provider")
    check(geoctx.alive(), "没配 key 时 alive() 仍应为真（还有 OSM）")

    geoctx.set_keys("k1", "")
    check(geoctx.providers() == ["amap"], "只配高德时 provider 列表不对")

    geoctx.set_keys("k1", "k2")
    check(geoctx.providers() == ["amap", "baidu"], "两家都配时顺序应为 高德→百度")

    geoctx.set_keys("  ", " k2 ")
    check(geoctx.providers() == ["baidu"], "空白 key 不该算作已配置")

    geoctx.set_keys("", "")
    check(geoctx.providers() == [], "清空后应回到空列表")


def test_map_error() -> None:
    print("[9] 错误分类")
    e = geomap.MapError("bad key", fatal=True)
    check(e.fatal and not e.busy, "fatal 标记丢了")
    e2 = geomap.MapError("qps", busy=True)
    check(e2.busy and not e2.fatal, "busy 标记丢了")
    # 高德的 key 类错误码必须都在 FATAL 里，否则坏 key 会被反复重试
    for code in ("10001", "10002", "10009"):
        check(code in geomap._AMAP_FATAL, f"高德错误码 {code} 没归到 fatal")


# ---------------------------------------------------------------- 联网（可选）
def test_network(amap_key: str, baidu_key: str) -> None:
    print("[10] 真实请求")
    from app import config

    cfg = config.load()
    amap_key = amap_key or cfg.amap_key
    baidu_key = baidu_key or cfg.baidu_key
    if not amap_key:
        print("  跳过：没有高德 key")
        return
    import requests

    s = requests.Session()
    s.headers["User-Agent"] = "GeoLocator/test"

    geoctx.set_keys(amap_key, baidu_key)
    hits, used = geoctx.geocode_best("景枫中心", [], s)
    check(bool(hits), "高德查不到「景枫中心」")
    if hits:
        h = hits[0]
        print(f"  景枫中心 → {h['lat']:.6f},{h['lon']:.6f} [{h['provider']}] {h['name']}")
        # 南京江宁区景枫中心的 WGS-84 大致位置
        check(near(h["lat"], 31.932, 0.02) and near(h["lon"], 118.815, 0.02),
              f"景枫中心坐标跑偏了：{h['lat']},{h['lon']}")

    hits2, _ = geoctx.geocode_best("故宫太和殿", [], s)
    check(bool(hits2), "高德查不到「故宫太和殿」")
    if hits2:
        h = hits2[0]
        print(f"  太和殿 → {h['lat']:.6f},{h['lon']:.6f} {h['name']}")
        # 高德的 geocode/geo 会把"故宫太和殿"猜成西安，这里必须有 116 度
        check(near(h["lon"], 116.39, 0.05), f"太和殿被解析到 {h['lon']}（西安是 108.9）")


def main() -> int:
    test_roundtrip()
    test_offset_direction()
    test_out_of_china()
    test_affinity()
    test_penalty()
    test_rank()
    test_admin_bonus()
    test_level_map()
    test_keys()
    test_map_error()
    if "--net" in sys.argv:
        test_network("", "")
    print()
    if FAIL:
        print(f"失败 {len(FAIL)} 项：")
        for f in FAIL:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
