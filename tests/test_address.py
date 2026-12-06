"""详细地址（坐标 → 国家/省/市/区/街道/门牌）的测试。

三件事必须守住：
  1. 地址链不能拼接出"中国 北京市 北京市 东城区"这种叠字；
  2. 高德/百度/photon 三家字段名不同，归一化之后要长得一样；
  3. 没 Key、接口挂了不能把定位流程带崩——地址只是备注，不是结论。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import geoctx, geomap, pipeline

ok = []


def check(name, cond, detail=""):
    ok.append((name, bool(cond), detail))


# ---------------------------------------------------------------- 地址链拼接
a = geomap._addr(country="中国", province="北京市", city="北京市", district="东城区",
                 township="东华门街道", street="北池子大街", number="4号")
check("直辖市不叠字", a["chain"] == ["中国", "北京市", "东城区", "东华门街道", "北池子大街4号"], a["chain"])
check("门牌连在一起", a["lane"] == "北池子大街4号", a["lane"])
check("text 用空格分级", a["text"] == "中国 北京市 东城区 东华门街道 北池子大街4号", a["text"])

a = geomap._addr(country="中国", province="陕西省", city="西安市", district="西安市")
check("相邻重复只留一个", a["chain"] == ["中国", "陕西省", "西安市"], a["chain"])

a = geomap._addr(country="中国", province="陕西省", district="雁塔区", township="大雁塔街道")
check("缺省市级也能拼", a["text"] == "中国 陕西省 雁塔区 大雁塔街道", a["text"])
check("空字段不进链", "" not in a["chain"], a["chain"])


# ---------------------------------------------------------------- 假的 HTTP 会话
class Resp:
    def __init__(self, payload):
        self._p = payload
        self.status_code = 200

    def json(self):
        return self._p


class FakeSession:
    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params or {}))
        for frag, payload in self.payloads:
            if frag in url:
                return Resp(payload)
        return Resp({})


AMAP_OK = {"status": "1", "info": "OK", "regeocode": {
    "formatted_address": "陕西省西安市雁塔区大雁塔街道大雁塔",
    "addressComponent": {
        "country": "中国", "province": "陕西省", "city": "西安市", "district": "雁塔区",
        "township": "大雁塔街道",
        "streetNumber": {"street": "慈恩路", "number": "1号"},
        "building": {"name": "大雁塔"},
        "businessAreas": [{"name": "曲江新区"}],
    },
    "pois": [{"name": "大雁塔"}, {"name": "大慈恩寺"}],
}}

BAIDU_OK = {"status": 0, "result": {
    "formatted_address": "陕西省西安市雁塔区大雁塔街道芙蓉东路6-1号",
    "addressComponent": {"country": "中国", "province": "陕西省", "city": "西安市",
                         "district": "雁塔区", "town": "大雁塔街道",
                         "street": "芙蓉东路", "street_number": "6-1号"},
}}

PHOTON_OK = {"features": [{"properties": {
    "osm_key": "landuse", "osm_value": "commercial", "name": "景枫中心",
    "street": "", "district": "秣陵街道", "city": "南京市", "state": "江苏省",
    "country": "中国",
}}]}

s = FakeSession([("restapi.amap.com", AMAP_OK)])
a = geomap.regeo_amap(34.21952, 108.95947, "k", s)
check("高德字段归一", a["text"] == "中国 陕西省 西安市 雁塔区 大雁塔街道 慈恩路1号", a["text"])
check("高德带建筑名", a["poi"] == "大雁塔", a["poi"])
check("高德带商圈", a["business"] == "曲江新区", a["business"])
check("高德带周边 POI", "大慈恩寺" in a["near"], a["near"])
# 高德吃 GCJ-02：入参 WGS-84 必须转过，否则门牌差一条街
q = s.calls[0][1]["location"]
check("高德坐标已转 GCJ-02", q != "108.959470,34.219520" and q.startswith("108.9"), q)

s = FakeSession([("api.map.baidu.com", BAIDU_OK)])
a = geomap.regeo_baidu(34.21952, 108.95947, "k", s)
check("百度字段归一", a["text"] == "中国 陕西省 西安市 雁塔区 大雁塔街道 芙蓉东路6-1号", a["text"])
check("百度用 coordtype=wgs84ll", s.calls[0][1].get("coordtype") == "wgs84ll", s.calls[0][1])

try:
    geomap.regeo_amap(34.2, 108.9, "k", FakeSession([("restapi.amap.com", {"status": "0", "info": "INVALID_USER_KEY", "infocode": "10001"})]))
    check("高德无权限抛 MapError", False)
except geomap.MapError as exc:
    check("高德无权限抛 MapError", exc.fatal is True, str(exc))


# ---------------------------------------------------------------- provider 链
geoctx.set_keys("amap-key", "baidu-key")
s = FakeSession([("restapi.amap.com", AMAP_OK)])
a = geoctx.reverse(34.21952, 108.95947, s)
check("有 Key 走高德", a["source"] == "amap" and "慈恩路" in a["text"], a["source"])

geoctx.set_keys("", "")
geoctx._rev_cache.clear()
s = FakeSession([("photon.komoot.io", PHOTON_OK)])
a = geoctx.reverse(31.931974, 118.815058, s)
check("没 Key 退到 photon", a["source"] == "photon", a)
check("photon 拿 landuse 名当建筑名", a["poi"] == "景枫中心", a.get("poi"))

# 同一坐标第二次不再打接口
n_before = len(s.calls)
geoctx.reverse(31.931974, 118.815058, s)
check("同坐标走缓存", len(s.calls) == n_before, f"{n_before} -> {len(s.calls)}")

geoctx._rev_cache.clear()
geoctx.set_keys("", "")
s = FakeSession([("photon.komoot.io", {"features": []})])
check("全都查不到返回 None", geoctx.reverse(1.0, 2.0, s) is None)

geoctx.set_keys("", "")


# ---------------------------------------------------------------- 流水线落点
def _rep(name="大雁塔", lat=34.21952, lon=108.95947, ranked=None):
    return {
        "final": {"final": {"name": name, "lat": lat, "lon": lon, "level": "building",
                            "confidence": 0.8},
                  "explanation": "x", "evidence_chain": []},
        "ranked": ranked or [],
        "errors": [],
    }


class StubGeo:
    def __init__(self, table, boom=False):
        self.table = table
        self.boom = boom
        self.seen = []

    def __call__(self, lat, lon, session=None):
        self.seen.append((round(lat, 4), round(lon, 4)))
        if self.boom:
            raise RuntimeError("接口挂了")
        return self.table.get((round(lat, 4), round(lon, 4)))


real_reverse = geoctx.reverse
logs = []
try:
    geoctx.reverse = StubGeo({
        (34.2195, 108.9595): {"chain": ["中国", "陕西省", "西安市", "雁塔区", "大雁塔街道", "慈恩路1号"],
                              "text": "中国 陕西省 西安市 雁塔区 大雁塔街道 慈恩路1号",
                              "poi": "大雁塔", "source": "amap"},
        (31.9320, 118.8151): {"chain": ["中国", "江苏省", "南京市", "江宁区", "秣陵街道"],
                              "text": "中国 江苏省 南京市 江宁区 秣陵街道", "poi": "",
                              "source": "amap"},
    })
    rep = _rep(ranked=[{"name": "大雁塔（大慈恩寺）", "lat": 34.21952, "lon": 108.95947,
                        "confidence": 0.8},
                       {"name": "景枫中心", "lat": 31.931974, "lon": 118.815058,
                        "confidence": 0.4}])
    pipeline._attach_address(rep, None, lambda m, l="info": logs.append(m))
    f = rep["final"]["final"]
    check("结论挂上地址", (f.get("address") or {}).get("text", "").endswith("慈恩路1号"), f.get("address"))
    check("备选也挂地址", (rep["ranked"][1].get("address") or {}).get("poi", "") == "",
          rep["ranked"][1].get("address"))
    check("同坐标只查一次", geoctx.reverse.seen.count((34.2195, 108.9595)) == 1, geoctx.reverse.seen)
    check("报告顶层带 address", (rep.get("address") or {}).get("source") == "amap", rep.get("address"))
    check("证据链插到第一条", str(rep["final"]["evidence_chain"][0]).startswith("详细地址"),
          rep["final"]["evidence_chain"])
    check("日志有地址", any("详细地址：中国 陕西省" in m for m in logs), logs)

    # 没有坐标：不该去查，也不该报错
    geoctx.reverse = StubGeo({})
    rep = _rep(lat=None, lon=None)
    pipeline._attach_address(rep, None, lambda m, l="info": None)
    check("没坐标直接跳过", geoctx.reverse.seen == [] and "address" not in rep["final"]["final"],
          geoctx.reverse.seen)

    # 接口全挂：不能抛，只能记一条 warn
    geoctx.reverse = StubGeo({}, boom=True)
    logs = []
    rep = _rep()
    try:
        pipeline._attach_address(rep, None, lambda m, l="info": logs.append((l, m)))
        survived = True
    except Exception as exc:
        survived = False
        print("  异常:", exc)
    check("接口挂了不炸流程", survived)
    check("接口挂了记 warn", any(l == "warn" for l, _ in logs), logs)
    check("接口挂了地址为空", rep["final"]["final"].get("address") is None,
          rep["final"]["final"].get("address"))
finally:
    geoctx.reverse = real_reverse

bad = [x for x in ok if not x[1]]
for name, good, detail in ok:
    print(("  ok  " if good else "  FAIL"), name, "" if good else f"-> {detail}")
print(f"\n{len(ok) - len(bad)}/{len(ok)} 通过")
sys.exit(1 if bad else 0)
