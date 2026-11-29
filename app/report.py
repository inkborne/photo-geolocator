"""报告数据契约与读写收口——pipeline（写端）与 ui（读端）的单一事实来源。

report.json 是流水线和界面之间的跨模块契约：它来自模型输出、老版本程序、
手改的 JSON，类型天然不可信。这里的三层分工：

  1. TypedDict  —— 契约的形状文档（供类型检查与阅读，运行时就是普通 dict）；
  2. 写端收口   —— `_num/_as_dict/_as_list`：pipeline 在算坐标、比距离之前把
                   模型给的字符串/垃圾值收成安全类型；
  3. 读端收口   —— `normalize_report`：ui 在显示之前把整份报告一次性归一，
                   转不动就给安全默认值，显示层只管显示。

历史上写端收口在 pipeline.py、读端收口在 ui.py，两边各写一套 `_as_dict`——
C2/B3 那类"契约靠约定"的缺陷正源于此。现在读写共用本模块，改契约只改一处。
"""
from __future__ import annotations

from typing import TypedDict


# ---------------------------------------------------------------- 契约形状
# total=False：老报告缺字段是常态，读端必须能容忍缺字段（收口函数负责兜底）。


class AddressDict(TypedDict, total=False):
    """坐标反查出的详细地址链（geoctx.reverse 的产物）。"""

    country: str
    province: str
    city: str
    district: str
    township: str
    street: str
    number: str
    lane: str
    poi: str
    business: str
    chain: list[str]
    text: str
    formatted: str
    near: list[str]
    source: str          # amap / baidu / photon / conclusion
    coarse: bool         # True = 省名拼的示意地址，不是反查来的


class PlaceDict(TypedDict, total=False):
    """候选/结论的一个"地点"（final.final 与 ranked[] 的行共用此形状）。"""

    name: str
    lat: float | None
    lon: float | None
    level: str           # country/region/city/district/street/building
    confidence: float    # 0~1
    reason: str
    origin: str          # 首选 / 备选 / 候选
    coord_source: str
    address: AddressDict
    sat: float | None    # 卫星回验分
    support: int         # 独立来源标题票数
    fallback: bool       # 只有识图标签撑腰（来源标题零票）
    coarse: str          # province/area/country —— 粗化降级的标记


class FinalDict(TypedDict, total=False):
    """终判（report["final"]）。"""

    final: PlaceDict
    alternatives: list[PlaceDict]
    confidence: dict[str, float]
    explanation: str
    evidence_chain: list[str]
    next_steps: list[str]
    scene: dict
    degraded: str        # no_key / llm_failed


class VerifyItemDict(TypedDict, total=False):
    """卫星回验的一个候选打分。"""

    id: str
    name: str
    score: float         # 0~1
    comment: str
    mismatch: str
    lat: float | None
    lon: float | None
    no_basis: bool


class ReportDict(TypedDict, total=False):
    """report.json 顶层。"""

    image: str
    work_dir: str
    started: str
    finished: str
    mode: str            # exif / vision / text
    final: FinalDict
    ranked: list[PlaceDict]
    ranked_certain: bool
    address: AddressDict
    evidence: dict
    llm: dict
    verify: dict
    evidence_map: str
    geo_providers: list[str]
    errors: list[str]
    cancelled: bool
    tls_blocked: bool
    promoted_from: PlaceDict
    coarse: dict


# ================================================================ 写端收口
# pipeline 在做减法、算距离之前用；模型给的坐标可能是 "39.9"、None、"unknown"。


def _as_dict(v) -> dict:
    """模型输出不可全信：一律按类型收口，避免 .get 打在 str/list 上。"""
    return v if isinstance(v, dict) else {}


def _as_list(v) -> list:
    return v if isinstance(v, list) else []


def _num(v, default=None):
    """把模型/候选给的坐标收成 float。

    模型经常把经纬度写成 "39.9" 这种字符串，偶尔还会给 None、""、"unknown"。
    下游要拿它做减法、算距离，一律先过这一层：转不动就当没有（NaN / inf 同理）。
    """
    if v is None or isinstance(v, bool):
        return default
    try:
        out = float(v)
    except (TypeError, ValueError):
        return default
    if out != out or out in (float("inf"), float("-inf")):  # NaN / inf
        return default
    return out


# ================================================================ 读端收口
# ui 在显示前一次性归一整份报告；实现在这里，读写两端从此共用一套。

def _fnum(v):
    """把坐标之类的值收成 float；收不动返回 None。

    历史报告里的 lat/lon 可能是字符串（手改、老版本、别的脚本写的），
    直接 f"{lat:.5f}" 会 TypeError，整页结果就崩在最后一步。
    """
    try:
        if isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------- 报告字段收口（B3）
# 显示代码遍布裸下标和算术（it['score'] * 100、conf >= 0.6、ranked[0]['lon']），
# 报告又是磁盘上的 JSON（老版本 / 手改 / 别的脚本都写得出来），类型不可信。
# 写端的 _num/_as_dict/_as_list 就在本模块上半部分——读写两端共用同一套收口思路，
# 进 _finish 前一次性收口，转不动就给安全默认值，显示层只管显示。



def _as_str_list(v):
    """收成字符串列表；单个字符串算一条（别拆成逐字），坏类型当空。"""
    if isinstance(v, str):
        return [v] if v.strip() else []
    return [str(x) for x in _as_list(v)]


def _conf01(v):
    """把置信度收成 0~1 的 float；字符串数字、百分制都要认。

    历史报告里 confidence 有三种写法：0.85、"0.85"、85（百分制）。
    裸拿去 `conf >= 0.6`（str 直接 TypeError）或 `conf * 100`（8500%）都会坏。
    规则：>1 且 ≤100 视为百分制除以 100；其余超范围视为坏值（None）。
    """
    n = _fnum(v)
    if n is None:
        return None
    if 1.0 < n <= 100.0:
        n = n / 100.0
    if not 0.0 <= n <= 1.0:
        return None
    return n


def _norm_addr(place: dict) -> None:
    """地址块收口：chain/near 混进数字，" ".join 就是 TypeError。"""
    if "address" not in place:
        return
    a = _as_dict(place.get("address"))
    a["chain"] = _as_str_list(a.get("chain"))
    a["text"] = str(a.get("text") or "")
    a["poi"] = str(a.get("poi") or "")
    a["near"] = _as_str_list(a.get("near"))
    a["source"] = str(a.get("source") or "")
    a["coarse"] = bool(a.get("coarse"))
    place["address"] = a


def _norm_report(rep):
    """进 _finish 前把整份报告的字段类型一次性收口，返回收口后的报告（原地改）。

    为什么整份收而不是修显示点：崩溃源是"字段没扫全"，今天补了 verify.items，
    明天手改的报告又能在 explanation 上崩一次。在唯一入口收口，显示代码就
    永远拿到类型正确的数据。置信度统一 0~1 浮点（>1 且 ≤100 视为百分制）。
    """
    rep = rep if isinstance(rep, dict) else {}
    rep["cancelled"] = bool(rep.get("cancelled"))
    for key in ("work_dir", "image", "evidence_map", "mode"):
        # mode 参与 dict.get 查表：非字符串（dict/list）会以 unhashable 直接 TypeError
        rep[key] = str(rep.get(key) or "")

    # --- 结论
    fin = _as_dict(rep.get("final"))
    rep["final"] = fin
    place = _as_dict(fin.get("final"))
    fin["final"] = place
    place["name"] = str(place.get("name") or "")
    place["level"] = str(place.get("level") or "")
    place["lat"] = _fnum(place.get("lat"))
    place["lon"] = _fnum(place.get("lon"))
    # 缺失保持 None（界面显示"—"），只有真给了值才归一，别把"没说"变成"0%"
    place["confidence"] = _conf01(place.get("confidence"))
    # coarse 参与 {"province": …}.get(coarse) 查表：非字符串会 TypeError
    if place.get("coarse") and not isinstance(place.get("coarse"), str):
        place["coarse"] = "province"
    _norm_addr(place)

    conf_all = _as_dict(fin.get("confidence"))
    fin["confidence"] = {str(k): c for k, v in conf_all.items()
                         if (c := _conf01(v)) is not None}
    fin["explanation"] = str(fin.get("explanation") or "")
    fin["evidence_chain"] = _as_str_list(fin.get("evidence_chain"))
    fin["next_steps"] = _as_str_list(fin.get("next_steps"))

    # --- 候选排行（AltRow 要拿 confidence 做比较、sat 做乘法）
    ranked = []
    for r in _as_list(rep.get("ranked")):
        r = _as_dict(r)
        if not r:
            continue
        r["name"] = str(r.get("name") or "")
        r["level"] = str(r.get("level") or "")
        r["lat"] = _fnum(r.get("lat"))
        r["lon"] = _fnum(r.get("lon"))
        c = _conf01(r.get("confidence"))
        r["confidence"] = 0.0 if c is None else c
        r["reason"] = str(r.get("reason") or "")
        r["origin"] = str(r.get("origin") or "")
        r["sat"] = _conf01(r.get("sat"))
        sup = r.get("support")
        r["support"] = sup if isinstance(sup, int) and not isinstance(sup, bool) else None
        r["fallback"] = bool(r.get("fallback"))
        _norm_addr(r)
        ranked.append(r)
    rep["ranked"] = ranked

    # --- 卫星回验（显示代码直接下标 it['id']/it['name']/it['score']）
    ver = _as_dict(rep.get("verify"))
    rep["verify"] = ver
    ver["enabled"] = bool(ver.get("enabled"))
    ver["sheet"] = str(ver.get("sheet") or "")
    ver["verdict"] = str(ver.get("verdict") or "")
    items = []
    for it in _as_list(ver.get("items")):
        it = _as_dict(it)
        if not it:
            continue
        it["id"] = str(it.get("id") if it.get("id") is not None else "").strip() or str(len(items) + 1)
        it["name"] = str(it.get("name") or "")
        s = _conf01(it.get("score"))
        it["score"] = 0.0 if s is None else s
        it["lat"] = _fnum(it.get("lat"))
        it["lon"] = _fnum(it.get("lon"))
        it["mismatch"] = str(it.get("mismatch") or "")
        items.append(it)
    ver["items"] = items

    # --- 证据 / 反搜 / LLM / 错误
    ev = _as_dict(rep.get("evidence"))
    rep["evidence"] = ev
    ev["ocr"] = _as_list(ev.get("ocr"))
    rev = _as_dict(ev.get("reverse"))
    ev["reverse"] = rev
    rev["similar"] = _as_list(rev.get("similar"))
    sc = rev.get("similar_count")
    rev["similar_count"] = sc if isinstance(sc, int) and not isinstance(sc, bool) else None

    llm = _as_dict(rep.get("llm"))
    rep["llm"] = llm
    r1 = _as_dict(llm.get("round1"))
    llm["round1"] = r1
    r1["clues"] = _as_list(r1.get("clues"))
    r1["candidates"] = _as_list(r1.get("candidates"))

    rep["errors"] = _as_str_list(rep.get("errors"))
    return rep
