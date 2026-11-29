"""高德 / 百度地理编码。中文 POI 覆盖远超 OSM photon。

photon 查不到"景枫中心"，只能靠尾字降级硬凑；而高德的 place/text 直接给出
"景枫中心 118.820195,31.929897 江苏省南京市江宁区"。

**坐标系是这里最容易出错的地方。** 两家返回的都不是 WGS-84：

    高德 = GCJ-02（火星坐标，国测局加密，偏移 300~600 米）
    百度 = BD-09（在 GCJ-02 上又叠了一层）

程序下游全部按 WGS-84 处理——Esri 卫星瓦片、OSM/Google 链接、photon 结果。
不转换的话图钉会偏到两三百米外，正好是"隔一条街"和"对面小区"的差别。

调用策略（都是实测踩出来的）：

    "故宫太和殿" → geocode/geo 说在**陕西省西安市未央区**（错得离谱）
                   place/text 说是"故宫博物院-太和殿 116.397056,39.917321"（对）
    "中山路18号" → place/text 返回隔壁的"南京丽思卡尔顿酒店"（近但不是它）
                   geocode/geo 返回"门址 118.784765,32.044277"（准）
    "杭州西湖断桥" → geocode/geo 第一条是余杭区一个"断桥村"
                     place/text 给"杭州西湖风景名胜区-断桥残雪"

所以不能硬分先后，两路都查，按「名字贴合度 × 10 + 结果精细等级」打分取最优。
"""
from __future__ import annotations

import math
from collections import Counter

import requests

AMAP_POI = "https://restapi.amap.com/v3/place/text"
AMAP_GEO = "https://restapi.amap.com/v3/geocode/geo"
AMAP_REGEO = "https://restapi.amap.com/v3/geocode/regeo"
BAIDU_POI = "https://api.map.baidu.com/place/v2/search"
BAIDU_GEO = "https://api.map.baidu.com/geocoding/v3/"
BAIDU_REGEO = "https://api.map.baidu.com/reverse_geocoding/v3/"

# 结果精细程度。数字越大越具体，用来在同名结果里挑更靠得住的那个。
_LEVELS = {
    "门牌号": 6, "门址": 6, "单元号": 6, "兴趣点": 6, "旅游景点": 6,
    "购物": 6, "餐饮": 6, "教育": 6, "医疗": 6, "酒店": 6,
    "道路交叉路口": 5, "道路": 5, "热点商圈": 5, "公交地铁站点": 5,
    "村庄": 4, "乡镇": 4, "开发区": 4, "suburb": 4,
    "区县": 3, "district": 3,
    "市": 2, "城市": 2, "city": 2,
    "省": 1, "省份": 1, "province": 1,
    "国家": 0, "country": 0,
}

# 高德：key 无效/无权限这类错误重试也没用，本轮直接别再用它
_AMAP_FATAL = {"10001", "10002", "10005", "10009", "10011", "10012", "10044"}
# 高德：被限流，歇一会儿还能用
_AMAP_BUSY = {"10003", "10004", "10010", "10013", "10021"}
# 百度：5=ak非法 3=权限 101=服务禁用 301=永久配额 → 弄不好是 key 的问题
_BAIDU_FATAL = {3, 5, 101, 301}
_BAIDU_BUSY = {2, 4, 302, 401, 402}


class MapError(Exception):
    """provider 级别的失败。fatal=True 表示 key 或权限有问题，本轮不必再试。"""

    def __init__(self, msg: str, fatal: bool = False, busy: bool = False) -> None:
        super().__init__(msg)
        self.fatal = fatal
        self.busy = busy


# ------------------------------------------------------------ 坐标系转换
_PI = math.pi
_A = 6378245.0                      # 克拉索夫斯基椭球长半轴
_EE = 0.00669342162296594323        # 第一偏心率平方
_X_PI = math.pi * 3000.0 / 180.0


def _out_of_china(lat: float, lon: float) -> bool:
    """境外不做偏移。国内别的地方也在偏移范围内，但这里只判国家范围。"""
    return not (72.004 <= lon <= 137.8347 and 0.8293 <= lat <= 55.8271)


def _tlat(x: float, y: float) -> float:
    ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(y * _PI) + 40.0 * math.sin(y / 3.0 * _PI)) * 2.0 / 3.0
    ret += (160.0 * math.sin(y / 12.0 * _PI) + 320.0 * math.sin(y * _PI / 30.0)) * 2.0 / 3.0
    return ret


def _tlon(x: float, y: float) -> float:
    ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * math.sqrt(abs(x))
    ret += (20.0 * math.sin(6.0 * x * _PI) + 20.0 * math.sin(2.0 * x * _PI)) * 2.0 / 3.0
    ret += (20.0 * math.sin(x * _PI) + 40.0 * math.sin(x / 3.0 * _PI)) * 2.0 / 3.0
    ret += (150.0 * math.sin(x / 12.0 * _PI) + 300.0 * math.sin(x / 30.0 * _PI)) * 2.0 / 3.0
    return ret


def wgs84_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    if _out_of_china(lat, lon):
        return lat, lon
    dlat = _tlat(lon - 105.0, lat - 35.0)
    dlon = _tlon(lon - 105.0, lat - 35.0)
    rad = lat / 180.0 * _PI
    magic = 1 - _EE * math.sin(rad) ** 2
    sq = math.sqrt(magic)
    dlat = (dlat * 180.0) / ((_A * (1 - _EE)) / (magic * sq) * _PI)
    dlon = (dlon * 180.0) / (_A / sq * math.cos(rad) * _PI)
    return lat + dlat, lon + dlon


def gcj02_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    """正解没有闭式表达，用不动点迭代反解。6 次已经到厘米级。"""
    if _out_of_china(lat, lon):
        return lat, lon
    wlat, wlon = lat, lon
    for _ in range(6):
        glat, glon = wgs84_to_gcj02(wlat, wlon)
        wlat += lat - glat
        wlon += lon - glon
    return wlat, wlon


def gcj02_to_bd09(lat: float, lon: float) -> tuple[float, float]:
    z = math.sqrt(lon * lon + lat * lat) + 0.00002 * math.sin(lat * _X_PI)
    theta = math.atan2(lat, lon) + 0.000003 * math.cos(lon * _X_PI)
    return z * math.sin(theta) + 0.006, z * math.cos(theta) + 0.0065


def bd09_to_gcj02(lat: float, lon: float) -> tuple[float, float]:
    x, y = lon - 0.0065, lat - 0.006
    z = math.sqrt(x * x + y * y) - 0.00002 * math.sin(y * _X_PI)
    theta = math.atan2(y, x) - 0.000003 * math.cos(x * _X_PI)
    return z * math.sin(theta), z * math.cos(theta)


def bd09_to_wgs84(lat: float, lon: float) -> tuple[float, float]:
    return gcj02_to_wgs84(*bd09_to_gcj02(lat, lon))


# ------------------------------------------------------------ 打分
import re

# 这些词出现在结果名里，说明它是本体旁边的附属设施：
# "宽窄巷子(地铁站)" 离宽窄巷子 300 米，"景枫中心地下停车场" 也不是那个商场。
_ACCESSORY = (
    "地铁站", "地铁口", "停车场", "停车库", "公寓", "民宿", "酒店", "宾馆", "饭店",
    "售票处", "售票", "进站口", "出站口", "入口", "出口", "公交站", "站台",
    "便利店", "超市", "分店", "旗舰店", "专卖店", "体验店", "服务中心", "营业厅",
    "取款机", "卫生间", "洗手间", "地下车库", "展厅", "分部",
)


def _key(s: str) -> str:
    """只留汉字和字母数字。**括号里的内容必须保留**——

    "宽窄巷子(地铁站)" 和 "宽窄巷子" 是两个地方，把括号连同内容扔掉，
    地铁站就拿到了和本体一样贴合度，然后靠排序的偶然性决定给哪个坐标。
    """
    s = re.sub(r"[（(【\[]", " ", str(s or ""))
    s = re.sub(r"[）)】\]]", " ", s)
    return re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]", "", s)


def _lcs(a: str, b: str) -> int:
    """最长公共**连续**子串长度。名字都很短，直接 DP。"""
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        ai = a[i - 1]
        for j in range(1, len(b) + 1):
            if ai == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def _affinity(name: str, query: str) -> float:
    """返回结果名有多像查询串。0~1。

    不是用"字符命中率"——"陕西省西安市未央区太和殿" 里"太和殿"三个字全中，
    但它跟"故宫太和殿"差了 1000 公里。用最长公共**连续**子串才分得开：
    前者是 3，后者("故宫博物院太和殿")也是 3，但先出现的 POI 排在前面能救回来；
    而"杭州西湖风景名胜区断桥残雪"能拿到 4 个字。

    查询串整体出现在结果名里时按长度比打折："北京南站" ⊂ "北京南站(南进站口)"，
    名字越长越可能是附带的那个。这里**不能**再取 lcs 的满分——
    "杭州西湖断桥店" 的 lcs 就是 6 个字（"杭州西湖断桥"），跟本体一模一样。
    """
    a, b = _key(name), _key(query)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if b in a or a in b:
        # 0.5 是底薪：被包含说明确实是同一个东西，只是名字长短不同。
        # "外滩" ⊂ "上海外滩" 是对的；但 "上海外滩" ⊂ "上海外滩悦榕庄" 不是。
        ratio = min(len(a), len(b)) / max(len(a), len(b))
        return 0.5 + 0.5 * ratio
    # 连续子串说明"有没有整块对上"，字符覆盖率说明"用了查询里多少个字"。
    # 只看前者时，"故宫博物院-太和殿" 和 "陕西省西安市未央区太和殿" 都是 3 个字
    # （太和殿），分不出来；加上覆盖率就分得开——前者 5/5，后者 3/5。
    ca, cb = Counter(a), Counter(b)
    cover = sum((ca & cb).values()) / sum(cb.values())
    return 0.7 * (_lcs(a, b) / len(b)) + 0.3 * cover


def _penalty(name: str, query: str) -> float:
    """附属设施扣分。查询里没提"店/站/口"，结果却有，那多半不是用户要找的那个点。"""
    raw = str(name or "")
    q = _key(query)
    inner = " ".join(re.findall(r"[（(【\[](.*?)[）)】\]]", raw))
    core = _key(re.sub(r"[（(【\[].*?[）)】\]]", "", raw))
    for w in _ACCESSORY:
        if w not in q and (w in core or w in inner):
            return 4.0
    # 括号里以"口/店/站"收尾：A口 / 1号口 / 西湖断桥店 / 地铁站，
    # 都是本体旁边的某个出入口或分店。"西广场"不在其列——那是合理的子区域。
    tail = inner.strip()[-1:]
    if tail and tail in "口店站" and not q.endswith(tail):
        return 4.0
    if core and core[-1] in "店口站场" and not q.endswith(core[-1]):
        return 4.0
    return 0.0


# 行政区收尾字。查询串里最后一个这样的实体才是"要找的那一级"。
_ADMIN_UNIT = re.compile(
    r"[\u4e00-\u9fff]{1,6}?(?:特别行政区|自治区|自治州|自治县|自治旗|地区|省|市|盟|区|县|旗|镇|乡|街道|村)")


def _admin_last(query: str) -> str:
    """抽出查询串里最后一个行政区实体。"北京市东城区" → "东城区"。

    非贪婪的 {1,6}? 保证切点尽量靠前，这样 "内蒙古自治区" 不会被切成
    "内蒙古" + "自治区" 以外的怪东西，"江苏省南京市江宁区" 拿到的是 "江宁区"。
    """
    toks = _ADMIN_UNIT.findall(_key(query))
    return toks[-1] if toks else ""


def _admin_bonus(name: str, query: str) -> float:
    """结果名恰好就是查询里的行政区时加分。

    现场案例：查"北京市东城区"，高德 POI 返回
      北京市东城区图书馆  0.833×10 + 6 = 14.3
      北京市东城区文化馆  同上
      东城区              0.75 ×10 + 6 = 13.5   ← 真正要的那个排最后
    原因是"查询串被结果名完整包含"按长度比打折，名字带个后缀反而更像，
    而「区县」这一级在高德 POI 里同样标成「兴趣点」，靠 level 分不开。

    所以补一条只认同名的强信号：核心名正好等于行政区名才加，不加近似。
    这样"北京市东城区图书馆"（≠东城区）拿不到，"南山区科技园"（≠南山区）也拿不到。
    """
    seg = _admin_last(query)
    if not seg or len(seg) < 2:
        return 0.0
    core = _key(re.sub(r"[（(【\[].*?[）)】\]]", "", str(name or "")))
    return 3.0 if core == seg else 0.0


def _level_rank(level: str) -> int:
    return _LEVELS.get(str(level or "").strip(), 3)


def _mk(name: str, lat: float, lon: float, level: str, *,
        province: str = "", city: str = "", district: str = "",
        source: str = "", address: str = "") -> dict:
    wlat, wlon = (gcj02_to_wgs84(lat, lon) if source == "amap" else bd09_to_wgs84(lat, lon))
    return {
        "name": name,
        "lat": round(wlat, 6),
        "lon": round(wlon, 6),
        "country": "中国",
        "state": province,
        "city": city,
        "osm_type": _osm_type(level),
        "level": level,
        "address": address,
        "source": source,
        # 原始坐标留着，方便核对"是不是转错了"
        "raw": f"{lat:.6f},{lon:.6f}",
    }


def _osm_type(level: str) -> str:
    """把中文 level 映射到 OSM 风格的取值，好让下游的 _ADMIN_TYPES / _score 直接复用。"""
    lv = str(level or "")
    if lv in ("国家",):
        return "country"
    if lv in ("省", "省份"):
        return "state"
    if lv in ("市", "城市"):
        return "city"
    if lv in ("区县",):
        return "district"
    if lv in ("开发区", "热点商圈"):
        return "suburb"
    if lv in ("乡镇",):
        return "town"
    if lv in ("村庄",):
        return "village"
    if lv in ("道路", "道路交叉路口"):
        return "road"
    return "poi"


def _txt(v) -> str:
    """高德空字段会返回 []，不能直接 str()。"""
    return v if isinstance(v, str) else ""


def _valid_coord(lat: float, lon: float) -> bool:
    """坐标合法性：NaN/inf、越界、(0,0) 都不要。

    家 API 的 location 字段形状不可控（"null"、"0.0,0.0"、超界值都见过），
    不合格的宁可整条跳过——一个坏坐标进了候选表，证据图的图钉会直接飞出地图。
    (0,0) 几内亚湾是"没取到"的占位值，不是真实拍摄点。
    """
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return False
    return not (lat == 0.0 and lon == 0.0)


def _rank(items: list[dict], query: str) -> list[dict]:
    for it in items:
        it["_score"] = round(
            _affinity(it.get("name", ""), query) * 10
            + _level_rank(it.get("level", ""))
            + _admin_bonus(it.get("name", ""), query)
            - _penalty(it.get("name", ""), query), 3)
    items.sort(key=lambda x: x["_score"], reverse=True)
    return items


# ------------------------------------------------------------ 高德
def amap(query: str, key: str, session=None, timeout: int = 8) -> list[dict]:
    """高德 place/text + geocode/geo。两路都查再合起来排序。"""
    if not query.strip() or not key.strip():
        return []
    s = session or requests
    out: list[dict] = []

    try:
        r = s.get(AMAP_POI, params={"key": key, "keywords": query, "offset": 10,
                                    "page": 1, "extensions": "base"}, timeout=timeout)
        d = r.json()
        if str(d.get("status")) != "1":
            code = str(d.get("infocode") or "")
            raise MapError(f"高德 POI: {d.get('info')} ({code})",
                           fatal=code in _AMAP_FATAL, busy=code in _AMAP_BUSY)
        for p in d.get("pois") or []:
            loc = _txt(p.get("location"))
            if "," not in loc:
                continue
            try:
                lon, lat = (float(x) for x in loc.split(",")[:2])
            except ValueError:
                continue
            if not _valid_coord(lat, lon):
                continue
            out.append(_mk(p.get("name") or query, lat, lon, "兴趣点",
                           province=_txt(p.get("pname")), city=_txt(p.get("cityname")),
                           district=_txt(p.get("adname")), source="amap",
                           address=_txt(p.get("address"))))
    except MapError:
        raise
    except Exception:
        pass

    try:
        r = s.get(AMAP_GEO, params={"key": key, "address": query, "output": "json"}, timeout=timeout)
        d = r.json()
        if str(d.get("status")) != "1":
            code = str(d.get("infocode") or "")
            raise MapError(f"高德 geocode: {d.get('info')} ({code})",
                           fatal=code in _AMAP_FATAL, busy=code in _AMAP_BUSY)
        for g in (d.get("geocodes") or [])[:3]:
            loc = _txt(g.get("location"))
            if "," not in loc:
                continue
            try:
                lon, lat = (float(x) for x in loc.split(",")[:2])
            except ValueError:
                continue
            if not _valid_coord(lat, lon):
                continue
            addr = _txt(g.get("formatted_address"))
            out.append(_mk(addr or query, lat, lon, _txt(g.get("level")) or "未知",
                           province=_txt(g.get("province")), city=_txt(g.get("city")),
                           district=_txt(g.get("district")), source="amap", address=addr))
    except MapError as exc:
        if not out:
            raise
        # POI 已经有结果了，geocode 挂了不影响
        del exc
    except Exception:
        pass

    return _rank(out, query)[:5]


# ------------------------------------------------------------ 百度
def baidu(query: str, key: str, session=None, timeout: int = 8) -> list[dict]:
    """百度 place/v2/search + geocoding/v3。

    百度的 geocoding 会返回 confidence / comprehension 两个 0~100 的分：
    "景枫中心" 那次 comprehension=0，结果在浙江——理解不了查询还硬给答案。
    comprehension < 30 的直接丢掉。
    """
    if not query.strip() or not key.strip():
        return []
    s = session or requests
    out: list[dict] = []

    try:
        r = s.get(BAIDU_POI, params={"query": query, "region": "全国", "output": "json",
                                     "ak": key, "scope": "1", "page_size": 10}, timeout=timeout)
        d = r.json()
        st = d.get("status")
        if st != 0:
            raise MapError(f"百度 POI: {d.get('message')} ({st})",
                           fatal=st in _BAIDU_FATAL, busy=st in _BAIDU_BUSY)
        for it in d.get("results") or []:
            loc = it.get("location") or {}
            try:
                lat, lon = float(loc["lat"]), float(loc["lng"])
            except Exception:
                continue
            if not _valid_coord(lat, lon):
                continue
            out.append(_mk(it.get("name") or query, lat, lon, "兴趣点",
                           province=_txt(it.get("province")), city=_txt(it.get("city")),
                           district=_txt(it.get("area")), source="baidu",
                           address=_txt(it.get("address"))))
    except MapError:
        raise
    except Exception:
        pass

    try:
        r = s.get(BAIDU_GEO, params={"address": query, "output": "json", "ak": key}, timeout=timeout)
        d = r.json()
        st = d.get("status")
        if st != 0:
            raise MapError(f"百度 geocode: {d.get('message')} ({st})",
                           fatal=st in _BAIDU_FATAL, busy=st in _BAIDU_BUSY)
        res = d.get("result") or {}
        loc = res.get("location") or {}
        comp = int(res.get("comprehension") or 0)
        if loc and comp >= 30:
            try:
                lat, lon = float(loc["lat"]), float(loc["lng"])
            except Exception:
                lat, lon = float("nan"), float("nan")
            if _valid_coord(lat, lon):
                out.append(_mk(query, lat, lon, _txt(res.get("level")) or "未知", source="baidu"))
    except MapError as exc:
        if not out:
            raise
        del exc
    except Exception:
        pass

    return _rank(out, query)[:5]


PROVIDERS = {"amap": amap, "baidu": baidu}


# ------------------------------------------------------------ 逆地理编码（坐标 → 详细地址）
def _addr(*, country: str = "", province: str = "", city: str = "", district: str = "",
          township: str = "", street: str = "", number: str = "", poi: str = "",
          business: str = "", formatted: str = "", source: str = "",
          near: list | None = None) -> dict:
    """把不同家的字段拼成同一条地址链。

    `chain` 是逐级列出来的（国家→省→市→区→街道→门牌），UI 和报告都用它，
    因为"中国陕西省西安市雁塔区大雁塔街道慈恩路1号"这种整串再想切回去就难了。

    直辖市的坑：高德/百度给北京的 `province="北京市"`、`city=[]`，
    不去重的话会拼出"中国 北京市 北京市 东城区"。
    """
    if city and province and city == province:
        city = ""
    if not city and province.endswith("市"):
        # 省名本身就是市名（北京/上海/天津/重庆），别再补一个"市"级
        city = ""
    lane = f"{street}{number}".strip()
    chain = [x for x in (country, province, city, district, township, lane) if x]
    # 相邻重复（"西安市 西安市"）只留一个
    dedup: list[str] = []
    for x in chain:
        if not dedup or dedup[-1] != x:
            dedup.append(x)
    return {
        "country": country, "province": province, "city": city,
        "district": district, "township": township,
        "street": street, "number": number, "lane": lane,
        "poi": poi, "business": business,
        "chain": dedup,
        "text": " ".join(dedup),
        "formatted": formatted or "".join(dedup),
        "near": [n for n in (near or []) if n][:5],
        "source": source,
    }


def regeo_amap(lat: float, lon: float, key: str, session=None, timeout: int = 8) -> dict | None:
    """高德逆地理编码。extensions=all 才带 building（"大雁塔"）和周边 POI。

    入参是 WGS-84：高德吃 GCJ-02，不转的话门牌会差到隔壁街。
    """
    if not str(key or "").strip():
        return None
    s = session or requests
    glat, glon = wgs84_to_gcj02(float(lat), float(lon))
    r = s.get(AMAP_REGEO, params={"key": key, "location": f"{glon:.6f},{glat:.6f}",
                                  "extensions": "all", "radius": 800}, timeout=timeout)
    d = r.json()
    if str(d.get("status")) != "1":
        code = str(d.get("infocode") or "")
        raise MapError(f"高德 regeo: {d.get('info')} ({code})",
                       fatal=code in _AMAP_FATAL, busy=code in _AMAP_BUSY)
    rc = d.get("regeocode") or {}
    ac = rc.get("addressComponent") or {}
    sn = ac.get("streetNumber") or {}
    bd = ac.get("building") or {}
    areas = ac.get("businessAreas") or []
    pois = [p.get("name") for p in (rc.get("pois") or []) if p.get("name")]
    return _addr(
        country=_txt(ac.get("country")), province=_txt(ac.get("province")),
        city=_txt(ac.get("city")), district=_txt(ac.get("district")),
        township=_txt(ac.get("township")),
        street=_txt(sn.get("street")), number=_txt(sn.get("number")),
        poi=_txt(bd.get("name")),
        # businessAreas 的形状不受控（[{"name":…}]、[[…]]、[str] 都可能），
        # areas[0] 不是 dict 就别拿商圈名，别为一个备注字段把整条地址带崩
        business=_txt(areas[0].get("name")) if areas and isinstance(areas[0], dict) else "",
        formatted=_txt(rc.get("formatted_address")), source="amap", near=pois,
    )


def regeo_baidu(lat: float, lon: float, key: str, session=None, timeout: int = 8) -> dict | None:
    """百度逆地理编码。coordtype=wgs84ll 让它自己换算，不用我们转 BD-09。"""
    if not str(key or "").strip():
        return None
    s = session or requests
    r = s.get(BAIDU_REGEO, params={"ak": key, "output": "json", "coordtype": "wgs84ll",
                                   "location": f"{float(lat):.6f},{float(lon):.6f}"},
              timeout=timeout)
    d = r.json()
    st = d.get("status")
    if st != 0:
        raise MapError(f"百度 regeo: {d.get('message')} ({st})",
                       fatal=st in _BAIDU_FATAL, busy=st in _BAIDU_BUSY)
    res = d.get("result") or {}
    ac = res.get("addressComponent") or {}
    return _addr(
        country=_txt(ac.get("country")), province=_txt(ac.get("province")),
        city=_txt(ac.get("city")), district=_txt(ac.get("district")),
        township=_txt(ac.get("town")),
        street=_txt(ac.get("street")), number=_txt(ac.get("street_number")),
        formatted=_txt(res.get("formatted_address")), source="baidu",
    )


REGEO = {"amap": regeo_amap, "baidu": regeo_baidu}
