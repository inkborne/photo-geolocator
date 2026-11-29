"""从画面文字里抠坐标：相机水印（小米 / 徕卡 / 华为 / 运动相机）常把拍摄点直接印在图上。

模型能读出来，但那是"转述"，会错、会漏、也会因为 JSON 断了整轮作废。
这里是确定性的：正则命中就是命中，1 毫秒出结果，不花一次模型调用。

只认**带纬度/经度标记**的写法（N/S/E/W、北纬/南纬/东经/西经、°），
避免把 "3072"、"1/62"、"ISO 50" 这类水印字段当成坐标。
"""
from __future__ import annotations

import re

# 数字主体：度 + 可选分 + 可选秒（同时认 度/分/秒 三个汉字）
_DEG = r"(\d{1,3}(?:\.\d+)?)"
_MIN = r"(?:[\s°º度]*(\d{1,2}(?:\.\d+)?)\s*['′’分])"
_SEC = r"(?:[\s'′’分]*(\d{1,2}(?:\.\d+)?)\s*[\"″”秒])"
_HEMI = "NSEWnsew"
_CN = {"北纬": "N", "南纬": "S", "东经": "E", "西经": "W"}
_SIGNS = "°º'′’\"″”分秒"

# 写法一：数字在前，标记在后 —— "40°13'50\"N"、"118.3022°E"（相机水印的主流写法）
# 结尾字母必须**紧贴**（中间不能有空格），否则 "40°13'50\" E 118°18'8\"" 里的 E
# 会被前一个坐标吞掉，变成"纬 40 经 118"的错位组合。
_POST = re.compile(rf"{_DEG}\s*[°º度]\s*{_MIN}?\s*{_SEC}?([{_HEMI}])?")
# 写法二：标记在前 —— "N 40°13'50\""、"北纬 40.2306"、"东经116度23分"
_PRE = re.compile(
    rf"(北纬|南纬|东经|西经|[{_HEMI}])\s*[:：]?\s*{_DEG}\s*[°º度]?\s*{_MIN}?\s*{_SEC}?"
)


def _to_dec(deg: str, minute: str | None, sec: str | None) -> float:
    v = float(deg)
    if minute:
        v += float(minute) / 60.0
    if sec:
        v += float(sec) / 3600.0
    return v


def _axis(label: str) -> str:
    if label in _CN:
        return _CN[label]
    up = label.upper()
    return up if up in ("N", "S", "E", "W") else ""


def from_text(text: str) -> dict | None:
    """返回 {"lat","lon","raw"}；找不到就 None。

    宁可漏，不可错：必须凑齐一纬一经，且数值在合法范围内。
    """
    if not text:
        return None
    found: list[dict] = []
    taken: list[tuple[int, int]] = []

    def free(a: int, b: int) -> bool:
        return all(b <= x or a >= y for x, y in taken)

    def take(m, axis: str, deg: str, minute: str | None, sec: str | None) -> None:
        found.append({"axis": axis, "v": _to_dec(deg, minute, sec),
                      "raw": m.group(0).strip(), "pos": m.start()})
        taken.append(m.span())

    # 先扫"数字在前"：它带显式结尾字母，不会被前面的字母抢走
    for m in _POST.finditer(text):
        if free(*m.span()):
            take(m, (m.group(4) or "").upper(), m.group(1), m.group(2), m.group(3))

    for m in _PRE.finditer(text):
        if not free(*m.span()):
            continue
        label = m.group(1)
        # 单个字母 n/s/e/w 太容易撞上正文（"ISO 50"、"E 5"），
        # 除非真的带了度/分/秒符号，否则不认；中文"北纬/东经"就够独特了。
        if label not in _CN and not any(c in m.group(0) for c in _SIGNS):
            continue
        take(m, _axis(label), m.group(2), m.group(3), m.group(4))

    found.sort(key=lambda f: f["pos"])
    if len(found) < 2:
        return None

    # 先按显式标记分轴（就地改符号，保持对象身份，下面还要按身份排除）
    lat = next((f for f in found if f["axis"] in ("N", "S")), None)
    lon = next((f for f in found if f["axis"] in ("E", "W")), None)
    if lat is not None and lat["axis"] == "S":
        lat["v"] = -lat["v"]
    if lon is not None and lon["axis"] == "W":
        lon["v"] = -lon["v"]

    if not (lat and lon):
        # 没有标记的就靠数值判：>90 只能是经度；剩下的按"先纬后经"取
        rest = [f for f in found if f is not lat and f is not lon]
        big = [f for f in rest if abs(f["v"]) > 90]
        small = [f for f in rest if abs(f["v"]) <= 90]
        if not lon and big:
            lon = big[0]
        if not lat and small:
            lat = small[0]
        if not (lat and lon) and len(small) >= 2:
            small.sort(key=lambda f: f["pos"])
            lat, lon = small[0], small[1]

    if not (lat and lon):
        return None
    if not (-90 <= lat["v"] <= 90 and -180 <= lon["v"] <= 180):
        return None
    if abs(lat["v"]) < 1e-6 and abs(lon["v"]) < 1e-6:  # 0,0 是水印没刷出来的典型值
        return None
    return {"lat": round(lat["v"], 6), "lon": round(lon["v"], 6),
            "raw": f"{lat['raw']} {lon['raw']}".strip()}


def fmt(lat: float, lon: float) -> str:
    """给日志/报告看的一行坐标。"""
    return f"{lat:.5f}, {lon:.5f}"
