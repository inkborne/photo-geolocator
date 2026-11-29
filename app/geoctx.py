"""地理上下文：地名→坐标、距离、坐标格式化、地图链接。

地名→坐标走一条 provider 链，按配置逐级退让：

    高德（配了 key 才启用） → 百度（配了 key 才启用） → OSM photon（永远兜底）

前两家对中文 POI 的覆盖远好于 photon——photon 连"景枫中心"都查不到。
没配 key 时链里就没有它，行为跟以前完全一样。
"""
from __future__ import annotations

import contextlib
import contextvars
import math
from urllib.parse import quote
import re
import threading
import time

import requests

from . import geomap

UA = "GeoLocator/1.0 (local desktop app)"
PHOTON = "https://photon.komoot.io/api/"
PHOTON_REVERSE = "https://photon.komoot.io/reverse"

# 第三方结果的质量门槛。低于这个分说明查询串基本没被解释，
# 宁可降到下一家，也不要拿一个"看起来像"的坐标糊弄。
_QUALITY = 10.5

# 请求节流。高德个人 key 是 3 次/秒，0.34s 间隔刚好卡在限制内；
# photon 被限流时返回的是**空结果**（不是 429），看起来就像"查不到"，
# 不节流会把后面的查询全饿死。
_MIN_GAP = 0.34
_last_call = 0.0
_backoff_until = 0.0
_dead_until = 0.0          # photon 连续连不上就整轮放弃，别再让用户等
_fail_streak = 0
_call_lock = threading.Lock()

_keys = {"amap": "", "baidu": ""}       # 进程默认存储（set_keys 写这里）
_prov_dead: dict[str, float] = {}

# 线程/上下文隔离的临时覆盖：设置页「测试连接」要换一套 Key 试探，不能动默认
# 存储——流水线的工作线程正用着它（B4 遗留竞态的根）。ContextVar 按线程隔离，
# 试探和流水线互不相见。
_ctx_keys = contextvars.ContextVar("geo_keys", default=None)


def _cur_keys() -> dict:
    return _ctx_keys.get() or _keys


@contextlib.contextmanager
def using(amap: str = "", baidu: str = ""):
    """`with using(a, b):` 在当前线程上下文里临时换一套 Key，退出自动恢复。

    只换 Key 本体：熔断/缓存与 Key 无关，动它们反而会打扰正在跑的流水线。
    """
    tok = _ctx_keys.set({"amap": (amap or "").strip(), "baidu": (baidu or "").strip()})
    try:
        yield
    finally:
        _ctx_keys.reset(tok)


def set_keys(amap: str = "", baidu: str = "") -> None:
    """配置第三方地理编码 key。留空表示不用这家。每次跑之前调一次。

    熔断和退避状态是**进程级全局变量**，必须在这里一起归零。否则上一次运行因为
    断网被熔断之后，网络已经恢复，新的一轮仍然卡在 10 分钟冷却里 —— 用户看到的
    就是"重跑还是全部没有坐标"。反查缓存同理：补配了高德/百度 Key 之后，
    旧 OSM 的街道级地址不该再从缓存里冒出来。
    """
    global _dead_until, _fail_streak, _backoff_until
    _keys["amap"] = (amap or "").strip()
    _keys["baidu"] = (baidu or "").strip()
    _prov_dead.clear()
    with _call_lock:
        _dead_until = 0.0
        _fail_streak = 0
        _backoff_until = 0.0
    _rev_cache.clear()


def providers() -> list[str]:
    """当前可用的第三方 provider，按优先级。没配 key 的根本不在列表里。"""
    now = time.time()
    return [n for n in ("amap", "baidu") if _cur_keys().get(n) and now >= _prov_dead.get(n, 0.0)]


def alive() -> bool:
    """本轮还能不能指望地理编码。"""
    return bool(providers()) or time.time() >= _dead_until


def _note_fail(severe: bool = False) -> None:
    global _fail_streak, _dead_until
    with _call_lock:
        _fail_streak += 1
        # 连接层失败基本等于"这个网到不了 photon"，没必要再一个个候选地等超时。
        # 空响应则可能是限流，忍两次再说。
        if severe or _fail_streak >= 2:
            _dead_until = time.time() + 600


def _note_ok() -> None:
    global _fail_streak
    with _call_lock:
        _fail_streak = 0


def _throttle() -> None:
    global _last_call
    with _call_lock:
        wait = max(_MIN_GAP - (time.time() - _last_call), _backoff_until - time.time())
        if wait > 0:
            time.sleep(wait)
        _last_call = time.time()


def _cool_down(seconds: float = 1.2) -> None:
    """收到空结果就整体退让一会儿——被限流时连发的每一条都是白发的。"""
    global _backoff_until
    with _call_lock:
        _backoff_until = max(_backoff_until, time.time() + seconds)


def geocode(name: str, session: requests.Session | None = None, limit: int = 5) -> list[dict]:
    """地名 → 坐标。高德 → 百度 → photon 依次尝试，第一个给出可信结果的胜出。

    各家返回结构统一成 {name, lat, lon, country, state, city, osm_type, provider}，
    lat/lon 一律是 **WGS-84**（geomap 里已把 GCJ-02 / BD-09 转过来）。
    """
    if not name or not name.strip():
        return []
    s = session or requests
    for prov in providers():
        _throttle()
        try:
            hits = geomap.PROVIDERS[prov](name, _cur_keys()[prov], s)
        except geomap.MapError as exc:
            # key 失效/无权限：本轮别再打它了，每个候选都白等 8 秒没意义
            _prov_dead[prov] = time.time() + (3600 if exc.fatal else 30)
            continue
        except Exception:
            _prov_dead[prov] = time.time() + 30
            continue
        good = []
        for h in hits:
            if h.pop("_score", 0) < _QUALITY:
                continue
            h["provider"] = prov
            good.append(h)
        if good:
            _note_ok()
            return good[:limit]
    try:
        return _photon(name, s, limit)
    except Exception:
        # 兜底：_photon 内部已逐字段收口，这里防的是没想到的载荷形状。
        # 一条脏响应不许把整条定位链打断（下游终判/卫星回验全指望这里返回列表）。
        # 记一次轻度失败：解析炸掉大概率是被限流后的怪响应，连续两次就歇一会儿。
        _note_fail()
        return []


def _photon(name: str, session, limit: int = 5) -> list[dict]:
    """OSM photon。国内可达（nominatim 与 esri geocode 都不通），作为兜底。

    空结果会重试一次：限流和"真查不到"在 HTTP 上完全一样，只能重试来区分。
    """
    if not alive():
        return []
    feats: list = []
    for i in range(2):
        _throttle()
        try:
            r = session.get(PHOTON, params={"q": name, "limit": limit, "lang": "default"},
                            headers={"User-Agent": UA}, timeout=8)
            if r.status_code == 200:
                feats = (r.json() or {}).get("features") or []
                _note_ok()
            else:
                _note_fail(severe=True)
        except Exception:
            _note_fail(severe=True)
            return []
        if feats:
            break
        if i == 0:
            _cool_down()
    out = []
    for f in feats:
        # 畸形 feature 是常态（coordinates:[null,null]、字符串坐标、NaN、
        # properties 整个不是 dict……）。以前 float(coords[1]) 一炸就沿
        # _photon→geocode→geocode_best→pipeline 冒到外层，第二轮终判、
        # 卫星回验、证据图全部丢光。逐字段收口：坏了只跳过这一条。
        try:
            if not isinstance(f, dict):
                continue
            props = f.get("properties")
            if not isinstance(props, dict):
                continue
            geom = f.get("geometry")
            geom = geom if isinstance(geom, dict) else {}
            coords = geom.get("coordinates") or []
            if not isinstance(coords, (list, tuple)) or len(coords) < 2:
                continue
            lat = float(coords[1])
            lon = float(coords[0])
            if not (math.isfinite(lat) and math.isfinite(lon)):
                continue
        except (TypeError, ValueError, OverflowError):
            continue
        out.append(
            {
                "name": props.get("name") or name,
                "lat": round(lat, 6),
                "lon": round(lon, 6),
                "country": props.get("country", ""),
                "state": props.get("state", ""),
                "city": props.get("city", ""),
                "osm_type": props.get("osm_value", ""),
                "provider": "photon",
            }
        )
    return out


# ------------------------------------------------------------ 坐标 → 详细地址
# 光看经纬度没人能在地图上"看见"自己在哪条街，所以结论旁边要挂一条完整地址链。
# 高德最详细（带街道、门牌、建筑名、商圈），百度次之，photon 只要网络通就能用
# （没配任何 Key 时它是唯一能给地址的一家）。
_rev_cache: dict[tuple[float, float], dict] = {}

# photon 的 name 只有在这些键下才是"这个点叫什么"，其余多是道路/区域名。
# 特意不收 building：OSM 里建筑常常只有"兜率"这种殿名/单元名，挂到地址后面反而误导。
_POI_KEYS = {"tourism", "amenity", "historic", "man_made", "landuse",
             "leisure", "shop", "office", "healthcare", "railway"}


def reverse(lat: float, lon: float, session: requests.Session | None = None) -> dict | None:
    """坐标 → 地址链（含国家/省/市/区/街道/门牌/建筑名）。失败返回 None。

    同一张图里结论和备选常常是同一个点，按坐标缓存，别重复打接口。
    """
    try:
        key = (round(float(lat), 4), round(float(lon), 4))   # ~11m，够去重了
    except (TypeError, ValueError):
        return None
    if key in _rev_cache:
        return _rev_cache[key]
    s = session or requests
    out = None
    for prov in providers():
        _throttle()
        try:
            out = geomap.REGEO[prov](lat, lon, _cur_keys()[prov], s)
        except geomap.MapError as exc:
            _prov_dead[prov] = time.time() + (3600 if exc.fatal else 30)
            continue
        except Exception:
            _prov_dead[prov] = time.time() + 30
            continue
        if out and out.get("chain"):
            _note_ok()
            break
        out = None
    if out is None:
        out = _photon_reverse(lat, lon, s)
    if out and out.get("chain"):
        if len(_rev_cache) >= 512:      # 上限护栏：长会话只增不减（FIFO 丢最旧）
            _rev_cache.pop(next(iter(_rev_cache)))
        _rev_cache[key] = out
        return out
    return None


def _photon_reverse(lat: float, lon: float, session, timeout: int = 8) -> dict | None:
    """OSM photon 反查。没有 Key 时的兜底，字段比高德少（通常没有门牌）。"""
    if not alive():
        return None
    _throttle()
    try:
        r = session.get(PHOTON_REVERSE, params={"lat": lat, "lon": lon,
                                               "lang": "default", "limit": 1},
                        headers={"User-Agent": UA}, timeout=timeout)
        if r.status_code != 200:
            _note_fail(severe=True)
            return None
        feats = (r.json() or {}).get("features") or []
        _note_ok()
    except Exception:
        _note_fail(severe=True)
        return None
    if not feats:
        return None
    p = feats[0].get("properties") or {}
    sub = str(p.get("district") or "")
    # photon 把"大雁塔街道"放进 district 字段，得按收尾字判断它是街道还是区
    town = sub if sub.endswith(("街道", "镇", "乡", "苏木")) else ""
    name = str(p.get("name") or "")
    return geomap._addr(
        country=str(p.get("country") or ""),
        province=str(p.get("state") or ""),
        city=str(p.get("city") or p.get("county") or ""),
        district="" if town else sub,
        township=town,
        street=str(p.get("street") or ""),
        number=str(p.get("housenumber") or ""),
        poi=name if p.get("osm_key") in _POI_KEYS else "",
        source="photon",
        near=[name] if name else [],
    )


_ADMIN_TYPES = {
    "state", "province", "city", "county", "district", "municipality",
    "administrative", "town", "village", "region", "suburb", "quarter",
}

def _score(hit: dict, query: str) -> float:
    """结果和查询串的贴合度。数字越大越可信。"""
    name = str(hit.get("name") or "")
    if not name:
        return -99.0
    s = 0.0
    if name == query:
        s += 10
    elif name in query:
        s += 6          # 返回的比查询短：更像"上级行政区"
    elif query in name:
        s += 3 - (len(name) - len(query))   # 挂着查询串的某个 POI，尾巴越长越可疑
    else:
        s -= 5
    if hit.get("osm_type") in _ADMIN_TYPES:
        s += 4
    return s - len(name) * 0.05


def _rank(hits: list[dict], query: str) -> list[dict]:
    return sorted(hits, key=lambda h: _score(h, query), reverse=True)


def _norm(s: str) -> str:
    """去掉括号补充说明和空白，只留主体名。"""
    s = re.sub(r"[（(【\[][^）)】\]]*[）)】\]]", "", str(s or ""))
    return re.sub(r"\s+", "", s)


_Q_PROV = re.compile(r"([\u4e00-\u9fff]{2,8}?(?:省|自治区))")
_Q_CITY = re.compile(r"([\u4e00-\u9fff]{2,8}?(?:市|自治州|地区|盟))")
_ADMIN_SUFFIX = ("自治区", "自治州", "地区", "省", "市", "盟")


def _stem(name: str) -> str:
    """去掉行政区后缀，"成都市" 和 "成都" 算同一个地方。"""
    n = str(name or "").strip()
    # "江苏省南京市" 这种连写：懒匹配会把整串当成一个"…市"，先把省那一段剁掉
    for marker in ("省", "自治区"):
        i = n.rfind(marker)
        if i != -1 and i + len(marker) < len(n):
            n = n[i + len(marker):]
    for suf in _ADMIN_SUFFIX:
        if n.endswith(suf) and len(n) > len(suf):
            return n[: -len(suf)]
    return n


def _admin_keys(s: str) -> set[str]:
    """从一串文字里抠省/市级行政区名（去掉后缀）。

    只认省和市：区/县太容易被普通词撞上（"阳光小区"也是"…区"），
    拿它做硬校验会把好结果误杀。
    """
    t = str(s or "")
    out = set()
    for rx in (_Q_PROV, _Q_CITY):
        for m in rx.finditer(t):
            k = _stem(m.group(1))
            if k:
                out.add(k)
    return out


def _reliable(hits: list[dict], query: str) -> bool:
    """头一条结果是不是真的对得上查询串。

    photon 会把"江苏省南京市"解析成"江苏省南京市高淳区人民检察院"——名字里
    确实包含查询串，但它是 80 公里外的一个 POI。只看"包含"会给出这种坐标，
    地图上就是把图钉扔进了荒野。

    另一类坑：OSM 里有别处同名的小区。"杭州西湖断桥" 会返回高雄市一个叫
    "杭州西湖"的住宅区（22.72,120.32），名字完全包含在查询串里，但城市对不上。
    地址类 POI 只在名字与查询串完全相等时才认。
    """
    if not hits:
        return False
    name = str(hits[0].get("name") or "")
    if not name:
        return False
    # 高德/百度已经按「名字贴合度 + 结果精细等级」筛过一遍（geomap._rank），
    # 它们对中文地名比下面这套 photon 启发式靠谱得多，不再重复判断。
    if hits[0].get("provider") in ("amap", "baidu"):
        return True
    # 括号里是补充说明（"成都东站(西广场)"），不参与比对
    name_n = _norm(name)
    q_n = _norm(query)
    if name_n == q_n:
        return True
    # 跨城同名道路：查询串自带省市，命中结果的省市却对不上，那就不是这条路。
    # 现场：查"成都市武侯区人民南路四段"，photon 返回南京的"人民南路"，
    # 名字是查询串的子串、看着很贴，坐标却在 1600 公里外。
    q_admin = _admin_keys(query)
    if q_admin:
        hit_admin = _admin_keys(" ".join(
            str(hits[0].get(k) or "") for k in ("state", "city", "county", "district")))
        if hit_admin and not (q_admin & hit_admin):
            return False
    if hits[0].get("osm_type") in {"residential", "landuse", "building", "house", "apartments", "plot"}:
        return False
    if name_n and name_n in q_n:
        return True
    if q_n and q_n in name_n:
        return len(name_n) - len(q_n) <= 2      # 只允许"…站前广场"这种极短尾巴
    return False


def geocode_best(name: str, hints: list[str] | tuple = (), session=None) -> tuple[list[dict], str]:
    """逐级降级地地理编码，返回 (结果, 实际命中的查询串)。

    photon 对中文**连写的地名**完全无能：
      "北京颐和园佛香阁" → 0 条，"颐和园" → 39.99,116.26（正确）
      "故宫太和殿"       → 0 条
    而模型给的候选名恰恰爱这么连写。所以按"越完整越先试"排一条降级链：
      1) 原名 / 清掉括号说明的原名
      2) 反搜标题里抽出的、与候选名有包含关系的短地名（hints）
      3) 尾段 3 字——中文地名的核心在末尾（"…佛香阁" → "佛香阁"）
      4) 掐掉开头的限定词（"南京景枫中心" → "景枫中心"）

    hints 必须排在尾段之前：hint 是完整地标名（"宽窄巷子"），
    尾段只是末尾三字（"窄巷子"——甘肃真有个村子叫这个）。

    每一级都要过 _reliable：photon 对任何查询都会返回点什么，
    拿到结果不等于拿到了对的结果。
    """
    tried: set[str] = set()
    tried_po: set[str] = set()      # photon_only 走过的查询，和常规查询分开记

    def attempt(q: str, photon_only: bool = False) -> list[dict]:
        q = (q or "").strip()
        seen = tried_po if photon_only else tried
        if not q or q in seen or len(q) < 2:
            return []
        seen.add(q)
        # photon_only：尾段/掐头是给 photon"连写无能"补的碎片查询，
        # 高德/百度的模糊匹配拿它只会撞出上级地名，这两组只打 photon。
        hits = _photon(q, session or requests) if photon_only else geocode(q, session)
        # 高德/百度在 geomap 里已经按「贴合度 + 精细等级 + 附属设施」排好序，
        # 再用下面这套给 photon 写的启发式重排，会把"颐和园-佛香阁"降级成"颐和园"。
        if hits and hits[0].get("provider") in ("amap", "baidu"):
            return hits
        return _rank(hits, q)

    raw = (name or "").strip()
    # 模型爱在候选名后面挂说明："北京市海淀区颐和园（昆明湖/万寿山一带）"。
    # 不清掉的话，尾段会切出 "山一带）" 这种垃圾，photon 照样能返回一条结果。
    clean = re.sub(r"[（(【\[][^）)】\]]*[）)】\]]", "", raw)
    clean = re.sub(r"[\s·•,，。；:：/、\\|]+", "", clean).strip()
    base = clean or raw

    def try_first(cands: list[str], photon_only: bool = False) -> tuple[list[dict], str] | None:
        for q in cands:
            hits = attempt(q, photon_only=photon_only)
            if hits and _reliable(hits, q):
                return hits, q
        return None

    # 完整名 → hints → 尾段 → 掐头。
    # 包含关系是 hints 的硬约束：hints 是全图共用的，不加约束会把
    # "故宫太和殿" 安到"颐和园"的坐标上。
    picked = [str(h).strip() for h in (hints or ()) if str(h).strip()]
    picked = [q for q in picked if q != base and (q in base or base in q)]
    picked.sort(key=len, reverse=True)     # 长的更具体
    tail = [base[-3:]] if len(base) > 3 and base[-3:] != base else []
    heads = [base[k:] for k in (2, 3) if len(base) - k >= 3]

    # 尾段和掐头是专门绕开 photon"连写无能"的补丁：photon 查不到
    # "北京颐和园佛香阁"，只能拿末尾三字去撞。高德/百度的检索本身就是模糊匹配，
    # 再用这套补丁只会把"颐和园"这种上级地名撞出来，还多花十几秒——所以这两组
    # 只走 photon（attempt 的 photon_only）。它们固定排在最后：配了 Key 时
    # 前面几组全失败才轮到，别抢在正经查询前面把坐标给了碎片串。
    groups = [[raw, clean], picked]
    for group in groups:
        hit = try_first([q for q in group if q])
        if hit:
            return hit
    for group in (tail, heads):
        hit = try_first([q for q in group if q], photon_only=True)
        if hit:
            return hit
    return [], ""


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371008.8
    try:
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp = p2 - p1
        dl = math.radians(lon2 - lon1)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    except (TypeError, ValueError, OverflowError):
        return float("nan")
    if not math.isfinite(a):
        # NaN 入参会把 a 变成 nan：下游拿 nan 比大小全是 False，静默烂掉，
        # 不如明着返回 nan 让调用方看得见"这个距离算不出来"。
        return float("nan")
    # 对跖点附近浮点误差能把 a 顶出 [0,1]，sqrt/asin 直接 math domain error。
    # 数学上 a 必然落在 [0,1]，clamp 是纯防御。
    a = max(0.0, min(1.0, a))
    return 2 * r * math.asin(math.sqrt(a))


def fmt_coord(lat: float, lon: float) -> str:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    return f"{abs(lat):.5f}°{ns}, {abs(lon):.5f}°{ew}"


def map_links(lat: float, lon: float) -> dict[str, str]:
    return {
        "OSM": f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=17/{lat}/{lon}",
        "高德": f"https://uri.amap.com/marker?position={lon},{lat}&name={quote('目标位置')}&coordinate=wgs84&callnative=0",
        "Google": f"https://www.google.com/maps/@{lat},{lon},17z",
        "Esri 卫星": f"https://www.arcgis.com/home/webmap/viewer.html?center={lon},{lat}&level=17&basemapUrl=https://services.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer",
    }


def error_radius(level: str) -> int | None:
    """按置信层级给一个粗误差半径（米）。这些是保守量级，不是测量值。"""
    return {
        "building": 60,
        "street": 500,
        "district": 8000,
        "city": 35000,
        "region": 200000,
        "country": 900000,
    }.get(level)
