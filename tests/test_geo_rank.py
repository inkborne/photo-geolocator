"""回归：地理编码结果的排序与可信度判断（纯离线，不打网络）。

真实故障：photon 把"江苏省南京市"解析成"江苏省南京市高淳区人民检察院"，
那是高淳区（离主城 80 公里）的一个 POI。程序取第一条，地图上就把图钉
扔进了荒野，而结论明明写着"江苏省南京市"。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from app import geoctx  # noqa: E402
from app.geoctx import _rank, _reliable  # noqa: E402


def hit(name, lat, lon, osm_type="", city="", state="", country="中国"):
    return {"name": name, "lat": lat, "lon": lon, "osm_type": osm_type,
            "city": city, "state": state, "country": country}


def check_hit(name, want):
    print(f"  {name[:26]:28s} → {want}")
    assert want, name


def main() -> int:
    print("[1] 行政区查询不能落到下属 POI 上")
    hits = [
        hit("江苏省南京市高淳区人民检察院", 31.34043, 118.864705, "courthouse"),
        hit("南京市", 32.043828, 118.778863, "city", "南京市", "江苏省"),
        hit("南京市第三高级中学", 32.031423, 118.784403, "school"),
    ]
    ranked = _rank(hits, "江苏省南京市")
    assert ranked[0]["name"] == "南京市", ranked[0]
    assert _reliable(ranked, "江苏省南京市"), "应该接受'南京市'"
    print("  排序:", [x["name"] for x in ranked])

    print("[2] 只返回一个挂名的 POI 时，必须判为不可信")
    only = [hit("江苏省南京市高淳区人民检察院", 31.34043, 118.864705, "courthouse")]
    assert not _reliable(_rank(only, "江苏省南京市"), "江苏省南京市"), "80 公里外的检察院不能当南京"
    print("  检察院 → 拒绝")

    print("[3] 同名住宅区不能被当成地标")
    fake = [hit("杭州西湖", 22.727197, 120.323009, "residential", "高雄市")]
    assert not _reliable(_rank(fake, "杭州西湖断桥"), "杭州西湖断桥"), "高雄的'杭州西湖'小区"
    park = [hit("杭州西湖", 30.245984, 120.143132, "lake", "杭州市")]
    assert _reliable(_rank(park, "杭州西湖"), "杭州西湖"), "真西湖可以"
    print("  高雄同名小区 → 拒绝；真西湖 → 接受")

    print("[4] 完全对得上的名字照常通过")
    for q, name, kind in (
        ("景枫中心", "景枫中心", "commercial"),
        ("太和殿", "太和殿", "palace"),
        ("外滩", "外滩", "pedestrian"),
        ("成都东站", "成都东站(西广场)", "station"),
    ):
        assert _reliable([hit(name, 0, 0, kind)], q), q
        print(f"  {q} → 接受（{name}）")

    print("[5] 完全不相干的结果要拒")
    assert not _reliable([hit("白玉兰广场", 0, 0, "mall")], "市外滩")
    print("  '市外滩' → 白玉兰广场：拒绝")

    print("[6] 跨城同名道路：查询串带省市，命中结果的省市对不上就拒")
    # 现场：查「成都市武侯区人民南路四段」，photon 返回南京的「人民南路」。
    # 名字是查询串的子串，看着很贴，坐标却在 1600 公里外。
    nanjing = [hit("人民南路", 32.04, 118.78, "road", "南京市", "江苏省")]
    assert not _reliable(nanjing, "成都市武侯区人民南路四段"), "南京的人民南路不是成都的"
    chengdu = [hit("人民南路", 30.64, 104.04, "road", "成都市", "四川省")]
    assert _reliable(chengdu, "成都市武侯区人民南路四段"), "成都的应当接受"
    # 没省市信息的命中不能因为"查不到"就被误杀
    assert _reliable([hit("人民南路", 0, 0, "road")], "成都市武侯区人民南路四段"), "无行政区字段时放行"
    # "小区"也以「区」结尾，但它不是行政区，不能拿来当硬校验
    assert _reliable([hit("阳光小区", 0, 0, "residential", "成都市")], "阳光小区"), "小区不是行政区"
    assert _reliable([hit("南京市", 32.04, 118.78, "city", "南京市", "江苏省")], "江苏省南京市")
    print("  南京同名路 → 拒绝；成都同一条 → 接受")

    print("[7] photon 畸形 feature 不能炸掉整轮（D1 回归）")
    # 真实故障：coordinates:[null,null] 穿过 or [] 防线，float(None) 沿
    # _photon→geocode→geocode_best 冒到外层，第二轮终判/卫星回验全部丢光。
    # 这里纯离线喂假响应（不打网络），钉住"逐字段跳过、异常不出 _photon/geocode"。

    class _Resp:
        status_code = 200

        def __init__(self, payload):
            self._p = payload

        def json(self):
            return self._p

    class _Sess:
        def __init__(self, payload):
            self._p = payload

        def get(self, url, params=None, headers=None, timeout=None):
            return _Resp(self._p)

    bad_feats = [
        {"geometry": {"coordinates": [None, None]}, "properties": {"name": "空坐标"}},
        {"geometry": {"coordinates": ["x", "y"]}, "properties": {"name": "字符串坐标"}},
        {"geometry": {"coordinates": [float("nan"), 118.8]}, "properties": {"name": "NaN"}},
        {"geometry": {"coordinates": [118.8, 31.9]}, "properties": "props 不是 dict"},
        {"geometry": "geometry 不是 dict", "properties": {"name": "坏几何"}},
        "整条不是 dict",
    ]
    geoctx.set_keys("", "")
    assert geoctx._photon("测试", _Sess({"features": list(bad_feats)})) == [], \
        "畸形 feature 应全部跳过并返回 []，不许抛异常"
    assert geoctx.geocode("测试", _Sess({"features": list(bad_feats)})) == [], \
        "geocode 对畸形载荷必须返回 []，不许抛异常"
    good = {"geometry": {"coordinates": [118.815, 31.932]},
            "properties": {"name": "景枫中心", "city": "南京市", "state": "江苏省",
                           "country": "中国", "osm_value": "commercial"}}
    hits = geoctx._photon("测试", _Sess({"features": bad_feats + [good]}))
    check_hit("坏条目跳过、好条目保留", len(hits) == 1 and hits[0]["name"] == "景枫中心"
              and abs(hits[0]["lat"] - 31.932) < 1e-6)
    # geocode 对 _photon 自己炸掉也要有兜底（返回 []），异常绝不穿出
    real_photon = geoctx._photon
    geoctx._photon = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("模拟坏载荷"))
    try:
        assert geoctx.geocode("测试", _Sess({"features": []})) == [], \
            "geocode 必须吞掉 _photon 的异常并返回 []"
    finally:
        geoctx._photon = real_photon
    print("  畸形 feature → 跳过/空结果；异常不出 _photon / geocode")

    print("OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
