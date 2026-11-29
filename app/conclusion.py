"""结论组装：候选排名、改判细化、粗化降级、无模型兜底。

这层回答的问题是"证据摆在这，结论该怎么说"——不碰网络、不碰界面：
输入是取证/推理/回验的产物（都是 dict），输出是 report 里的 final/ranked。
从 pipeline.py 拆出的理由：它是全项目被测试盯得最紧的纯逻辑（test_ranked /
test_coarse / test_promote_explanation 直接调这些函数），也该是最好测的那块。
"""
from __future__ import annotations

import re

from . import coords, geoctx
from .report import _as_dict, _as_list, _num


_LV = {"country": 0, "region": 1, "city": 2, "district": 3, "street": 4, "building": 5}
_ADMIN_LV = {"country", "region", "city", "district"}
_LV_CN = {"country": "国家", "region": "省", "city": "市", "district": "区县"}

# 省一级的行政区名：只认带后缀的，避免把"中国"当成省
_PROV_RE = re.compile(r"^([\u4e00-\u9fff]{2,10}?(?:省|自治区))$")
_MUNI = {"北京市", "上海市", "天津市", "重庆市"}


def _prov_name(s: str) -> str:
    """从任意字符串里抠一个省级名出来，抠不到给空串。"""
    t = re.sub(r"\([^)]*\)|（[^）]*）", "", str(s or "")).strip()
    t = re.sub(r"\s+", "", t)
    if t in _MUNI:
        return t
    m = _PROV_RE.match(t)
    if m:
        return m.group(1)
    # "广东省湛江市" 这种连写的，取前一段
    m = re.match(r"^([\u4e00-\u9fff]{2,4}?省)", t)
    return m.group(1) if m else ""


def _country_of(f: dict) -> str:
    """从粗结论的名字里抠国名，抠不到给空串——**不要默认"中国"**。

    "日本""越南""巴西""澳大利亚"这些国名不带"国"字，旧写法一律回落成"中国"，
    于是境外照片只定到国别时，界面会写「中国（省份未定）」，还配一条中国的地址链。
    调用方会在"确实是中国省/大区"的场合再补上中国。
    """
    txt = str(f.get("name") or "")
    # 前面的字数是 1 不是 2：不带"国"字的国名（日本/巴西）本来就该返回空串，
    # 但"中国""美国""韩国"这种双字国名只有 1 个字加一个"国"，写 {2,10} 就一个都抠不出来，
    # 国别级结论于是连地址链都不挂。
    m = re.search(r"([\u4e00-\u9fff]{1,10}?(?:国|联邦|王国|地区))", txt)
    return m.group(1) if m else ""


# 模型常给"华东或华南""长江中下游"这种大区：比"中国"有用，比"省"含糊，单独一档
_AREA_KEYS = ("华东", "华南", "华北", "华中", "西南", "西北", "东北",
              "长三角", "珠三角", "长江中下游", "京津冀", "成渝", "东南沿海")


def _area_of(s: str) -> str:
    t = re.sub(r"\([^)]*\)|（[^）]*）", "", str(s or ""))
    hits = [k for k in _AREA_KEYS if k in t]
    if not hits:
        return ""
    # "华东或华南（长江中下游…）" → 华东或华南：只留最靠前的两个，别堆成一串
    return "或".join(list(dict.fromkeys(hits))[:2])


def _guess_region(final: dict, f: dict, report: dict) -> tuple[str, float, str]:
    """结论只到国家时，尽量挖出"最可能在哪个省"。

    顺序按可信度：模型自报的省 > name 里带的省 > 备选里的省 > 车牌/区号（离线表，最硬）。
    """
    rg = final.get("region_guess")
    if isinstance(rg, dict):
        nm = _prov_name(str(rg.get("name") or ""))
        if nm:
            try:
                conf = float(rg.get("confidence") or 0)
            except (TypeError, ValueError):
                conf = 0.0
            return nm, conf, str(rg.get("reason") or "")
    nm = _prov_name(str(f.get("name") or ""))
    if nm:
        try:
            conf = float(f.get("confidence") or 0)
        except (TypeError, ValueError):
            conf = 0.0
        return nm, conf, ""
    best, best_conf = "", 0.0
    for a in final.get("alternatives") or []:
        if not isinstance(a, dict):
            continue
        nm = _prov_name(str(a.get("name") or ""))
        try:
            conf = float(a.get("confidence") or 0)
        except (TypeError, ValueError):
            continue
        if nm and conf > best_conf:
            best, best_conf = nm, conf
    if best:
        return best, best_conf, ""
    lk = (report.get("evidence") or {}).get("lookups") or {}
    for p in lk.get("plates") or []:
        if p.get("strength") in ("strong", "mid") and _prov_name(str(p.get("admin1") or "")):
            return _prov_name(p["admin1"]), 0.5, f"车牌 {p.get('plate')} 的归属地"
    for a in lk.get("area_codes") or []:
        if _prov_name(str(a.get("admin1") or "")):
            return _prov_name(a["admin1"]), 0.45, f"固话区号 {a.get('area_code')} 的归属地"
    return "", 0.0, ""


def _guess_area(final: dict) -> str:
    """省名抠不出来时，退一步看模型有没有给大区（华东/华南/长江中下游）。"""
    rg = final.get("region_guess")
    if isinstance(rg, dict):
        a = _area_of(str(rg.get("name") or ""))
        if a:
            return a
    return _area_of(str(final.get("explanation") or ""))


# 场景推测：用户要的不是"无法确定"，而是"像什么场所"
_SCENES: list[tuple[str, tuple[str, ...]]] = [
    ("校园", ("学校", "校园", "大学", "学院", "中学", "小学", "宿舍", "操场",
             "教学楼", "校门", "学生", "毕业", "自习", "图书馆", "校服")),
    ("厂房或物流园", ("厂房", "厂区", "工厂", "仓库", "仓储", "物流", "工业园",
                  "开发区", "车间", "储罐", "钢结构", "蓝色屋顶")),
    ("在建工地", ("工地", "塔吊", "脚手架", "基坑", "施工")),
    ("商场或商业街", ("商场", "购物中心", "步行街", "门店", "商业街", "专柜")),
    ("住宅小区", ("小区", "楼盘", "住宅", "阳台", "居民楼", "社区")),
    ("公园或绿地", ("公园", "草坪", "绿地", "步道", "湿地", "湖畔", "湖边")),
    ("车站或铁路沿线", ("车站", "站台", "铁轨", "列车", "高铁", "铁路")),
    ("海边或港口", ("海边", "沙滩", "海岸", "码头", "渔船", "港湾", "港口")),
    ("山地乡野", ("山区", "山坡", "群山", "丘陵", "梯田", "农田", "村庄", "乡野")),
]


def _scene_corpus(ev: dict, expl: str) -> tuple[str, str]:
    """把"能看出场所类型"的文字聚到一起，并分开"来源标题"和其余。

    两段分开是因为权重不同：来源标题是每张相似图各自的出处，一条一票、彼此独立；
    画面元素描述只是模型的一句话。
    """
    rv = ev.get("reverse") or {}
    titles = " ".join(str(s.get("title") or "") for s in (rv.get("sources") or []))
    rest = " ".join([
        " ".join(str(o.get("text") or "") for o in (ev.get("ocr") or [])),
        " ".join(str(t) for t in (rv.get("tags") or [])),
        str((ev.get("lookups") or {}).get("places") or ""),
        expl,
    ])
    return titles, rest


def _scene_guess(ev: dict, expl: str) -> list[tuple[str, list[str]]]:
    titles, rest = _scene_corpus(ev, expl)
    out: list[tuple[int, int, str, list[str]]] = []
    for i, (label, keys) in enumerate(_SCENES):
        hits: list[str] = []
        for k in keys:
            if k in titles and k not in hits:
                hits.append(k)
        if not hits:
            for k in keys:
                if k in rest and k not in hits:
                    hits.append(k)
        if hits:
            # 标题命中权重更高：那是"图真的出现在这类帖子/地点下"，不是模型的一句观感
            score = 3 * sum(1 for k in hits if k in titles) + len(hits)
            out.append((score, -i, label, hits[:3]))
    out.sort(reverse=True)
    return [(label, hits) for _, _, label, hits in out[:2]]


def _scene_text(scenes: list[tuple[str, list[str]]], scope_cn: str) -> str:
    if not scenes:
        return ""
    head, hits = scenes[0]
    why = f"（来源标题里出现「{'」「'.join(hits)}」）" if hits else ""
    if len(scenes) > 1:
        tail = f"；也可能是{scenes[1][0]}"
    else:
        tail = ""
    return (f"场景推测：可能是{head}之类的地方{why}{tail}。"
            f"这类场所全国到处都是，光凭画面分不出{scope_cn}，所以只能给到这个范围。")


def _apply_coarse(report: dict, final: dict, f: dict, log, session=None) -> str | None:
    """结论只能定到国家/省时，改成"在哪个省"这种诚实的粗答案。

    现场：模型自认定不到城市，代码却把被回验否掉的候选坐标塞进 final，
    界面于是出现「中国（城市无法确定）」+「中国 广东省 湛江市 徐闻县 角尾乡」
    ——结论说"不知道"，地址却精确到村，自相矛盾。用户要的是：
    说清"在哪个省"，再补一句"可能是学校之类的地方"。
    """
    lv = str(f.get("level") or "")
    if lv not in ("country", "region"):
        return None
    # 照片自带 GPS 就是答案。country/region 级的结论根本不会回填坐标，
    # 光看下面的 coord_source 是拦不住的——必须直接查 EXIF 原件。
    if ((report.get("evidence") or {}).get("exif") or {}).get("gps"):
        return None
    src = str(f.get("coord_source") or "")
    if src.startswith("照片 EXIF") or "图上印着" in src:
        return None                      # 相片自己带着坐标，那才是真答案
    if (report.get("evidence", {}).get("lookups") or {}).get("text_coords"):
        return None                      # 水印同理
    if f.get("lat") is not None:
        # 省级结论配一个点，几乎一定是回填来的候选坐标：拿它反查会得到门牌号，
        # 反而比"不知道"更误导。丢掉，改用省中心（并标明仅示意）。
        f["lat"] = f["lon"] = None
        f.pop("coord_source", None)

    region, rconf, rreason = _guess_region(final, f, report)
    area = "" if region else _guess_area(final)
    # 省名/大区只可能来自中国（_prov_name 认的是省/自治区/直辖市，_area_of 认的是
    # 华东华南这类大区），这两种情况才补"中国"；境外地名抠不出国名就留空，不硬编。
    country = _country_of(f) or ("中国" if (region or area) else "")
    f["coarse"] = "province" if region else ("area" if area else "country")
    if region:
        f["region"] = region
        f["name"] = f"{region}（城市未定）"
        f["level"] = "region"
        if rconf > 0:
            f["confidence"] = max(0.2, min(0.75, rconf))
        f["address"] = {
            "country": country, "province": region,
            "chain": [country, region] if country else [region],
            "text": " ".join(x for x in (country, region) if x),
            "coarse": True, "source": "conclusion",
        }
        pt = _province_point(region, session)
        if pt:
            f["lat"], f["lon"] = pt
            f["coord_source"] = f"{region}的省级中心，仅示意（不是拍摄点）"
            log(f"结论只能到省级：{region}"
                + (f"（{rreason}）" if rreason else "") + "，地图上用省中心示意", "warn")
        else:
            log(f"结论只能到省级：{region}（省中心没查到，不画图）", "warn")
    elif area:
        # 只到大区（华东/华南）也比"中国"有用，但别假装能反查成地址
        f["area"] = area
        f["name"] = f"{area}一带（省份未定）"
        f["level"] = "region"
        if rconf > 0:
            f["confidence"] = max(0.15, min(0.6, rconf))
        f["address"] = {
            "country": country, "chain": [country, f"{area}一带"] if country else [f"{area}一带"],
            "text": " ".join(x for x in (country, f"{area}一带") if x),
            "coarse": True, "source": "conclusion",
        }
        log(f"结论只到大区：{area}一带（省份也没定下来）", "warn")
    elif country:
        f["name"] = f"{country}（省份未定）"
        f["level"] = "country"
        f["address"] = {
            "country": country, "chain": [country] if country else [],
            "text": country, "coarse": True, "source": "conclusion",
        }
        log("结论只到国别，连省份都定不下来", "warn")
    else:
        # 连国名都抠不出来（"日本""大阪府"这种不带"国"字的名字）：保留模型给的粗名字，
        # 别硬编一个"中国"出来，也别给它挂一条假的地址链。
        keep = str(f.get("name") or "").strip()
        f["name"] = keep or "（无法确定）"
        f["level"] = "country"
        f.pop("address", None)
        log("结论只到国别，连国家都定不下来", "warn")

    scenes = _scene_guess(report.get("evidence") or {}, str(final.get("explanation") or ""))
    sc = final.get("scene")
    if isinstance(sc, dict) and str(sc.get("name") or "").strip():
        # 模型爱写"工业园区 / 物流仓储区"，中文之间夹空格在说明里很难看
        nm = re.sub(r"\s*/\s*", "/", str(sc["name"]).strip())
        if not any(nm in lbl or lbl.split(" /")[0] in nm for lbl, _ in scenes):
            scenes = [(nm, [])] + scenes
            scenes = scenes[:2]
    if scenes:
        f["scene"] = scenes[0][0]
        line = _scene_text(scenes, "省份" if not region else "省内的城市")
        expl = str(final.get("explanation") or "").strip()
        # 模型自己说过就不再重复一遍
        if "场景推测" not in expl:
            final["explanation"] = (line + "\n\n" + expl).strip()
        log(f"场景推测：{scenes[0][0]}", "info")
    if region:
        report.setdefault("coarse", {})["region"] = region
    return f["coarse"]


def _province_point(region: str, session=None):
    """省级中心点。只用来让地图有个大致位置，不能当拍摄点。"""
    if not region:
        return None
    try:
        hits, _used = geoctx.geocode_best(region, [], session)
    except Exception:
        return None
    for h in hits[:3]:
        if h.get("lat") is not None and h.get("lon") is not None:
            return float(h["lat"]), float(h["lon"])
    return None


_STALE_CLAIMS = ("主答案", "备选", "而非", "无法确认", "无法确定", "只能定到", "仍存疑",
                 "只报到", "只报告到", "不能把结论", "钉到具体", "仅供参考")
# 「只/仅/不能…城市级」这类带级别的让步，改判后同样作废
_STALE_LEVEL_RE = re.compile(
    r"(只|仅|最多|不能|无法)[^。；\n]{0,8}(城市级|市级|省级|国家|区县级|街区级|建筑级)")


def _scrub_stale_claims(text) -> str:
    """删掉「主答案停在 X」「Y 只能算备选」「只报到城市级」这类改判后会打脸的句子。

    现场案例（青岛海军博物馆那张）：模型的正文写着
    「…故主答案定为青岛市」「…因此将海军博物馆列为备选而非主答案」
    「…因此不能把结论钉到具体建筑，只报到城市级」，
    而随后 `_prefer_specific` 把结论换成了海军博物馆。
    标题说博物馆、正文说「博物馆只是备选」「只到城市级」，用户只会觉得程序坏了。

    只在**确定要改判**时才调用，所以宁可粗一点：论及旧结论的断言留着就是错的。
    """
    parts = re.split(r"(?<=[。！？；\n])", str(text or ""))
    kept = [
        s for s in parts
        if not any(k in s for k in _STALE_CLAIMS) and not _STALE_LEVEL_RE.search(s)
    ]
    return "".join(kept).strip()


def _prefer_specific(f: dict, cands: list[dict]) -> dict | None:
    """模型只给到"南京市"这种行政区级时，看看能不能落到范围内的某个具体地点。

    这是用户提出的实际问题：照片里明明是"景枫中心"那栋楼，结论却停在"南京市"——
    市名对定位毫无用处，而候选里已经有 building 级的点。宁可要"建筑 45%"，
    也不要"城市 60%"。

    但只敢在同一范围内换：候选点必须落在原行政区的误差半径内，且可信度不能低于原结论
    的 6 成（0.72 的市 + 0.5 的楼算够格，0.9 的市 + 0.3 的小区就不动），
    否则就是把一个弱猜测硬顶成结论。
    """
    lv = str(f.get("level") or "")
    if lv not in _ADMIN_LV:
        return None
    if f.get("coarse"):
        # 只到省级的结论是"证据不够"，这时候把某个候选顶上来，
        # 只会又变成"结论说广东省、地址写着某村"的自相矛盾
        return None
    try:
        conf0 = float(f.get("confidence") or 0)
    except (TypeError, ValueError):
        conf0 = 0.0
    rad = geoctx.error_radius(lv) * 1.5
    best, best_conf = None, 0.0
    for c in cands:
        if c.get("lat") is None or c.get("tag_only"):
            continue
        if str(c.get("level")) not in {"street", "building"}:
            continue
        try:
            conf = float(c.get("confidence") or 0)
        except (TypeError, ValueError):
            continue
        if conf < 0.35 or conf < conf0 * 0.6:
            continue
        if f.get("lat") is not None and f.get("lon") is not None:
            if geoctx.haversine_m(f["lat"], f["lon"], c["lat"], c["lon"]) > rad:
                continue
        if conf > best_conf:
            best, best_conf = c, conf
    return best


def _merge_places(final_doc: dict, cands: list[dict], ver: dict, limit: int = 5) -> list[dict]:
    """把「模型首选 + 模型给的备选 + 第一轮候选」合成一张按可信度排的清单。

    这三处的口径本来不一样，而且同一个地点常在三处重复出现（首选往往就是某个候选，
    只是名字多了个括号注记）。去重要同时看名字和距离：
      "中国人民解放军海军博物馆" 和 "中国人民解放军海军博物馆（青岛市市南区莱阳路8号）"
      字符串不相等，坐标却完全一样。

    排序规则：**模型首选永远排第一**，其余按置信度降序，且不得高于首选
    （首选本来就是"最可能的那个"，备选压过它只会让界面自相矛盾）。
    """
    def norm(s) -> str:
        return re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(s or ""))

    sat = []
    for it in (ver.get("items") or []):
        if it.get("lat") is not None:
            sat.append(it)

    out: list[dict] = []

    def near(a: dict, lat, lon) -> bool:
        if a.get("lat") is None or lat is None:
            return False
        return geoctx.haversine_m(a["lat"], a["lon"], lat, lon) < 800

    def match_c(name) -> dict | None:
        """按名字回到候选表里找最贴近的那一条（先找有坐标的）。"""
        n = norm(name)
        if not n:
            return None
        for c in cands:
            if c.get("lat") is None:
                continue
            cn = norm(c.get("name"))
            if cn and (cn in n or n in cn):
                return c
        return None

    def locate(name, lat, lon) -> tuple:
        """模型给的备选经常只有名字没有坐标，回到候选表里按名字配一个。"""
        if lat is not None and lon is not None:
            return lat, lon
        c = match_c(name)
        if c:
            return c["lat"], c["lon"]
        return None, None

    def push(name, lat, lon, level, conf, reason, origin, fallback=False) -> None:
        name = str(name or "").strip()
        if not name:
            return
        lat, lon = _num(lat), _num(lon)   # 模型给的坐标可能是字符串/垃圾
        if lat is None or lon is None:
            return
        for o in out:
            if norm(o["name"]) == norm(name) or near(o, lat, lon):
                # 同一处：保留先到的（先到的来源优先级更高），只补上缺的说明
                if not o.get("reason") and reason:
                    o["reason"] = reason
                # tag_only 是"这条只有识图标签撑腰"的事实，只要任何一处发现过就不该丢
                if fallback:
                    o["fallback"] = True
                return
        try:
            c = float(conf)
        except (TypeError, ValueError):
            c = 0.0
        if c > 1:            # 模型偶尔给 0~100
            c = c / 100.0
        row = {
            "name": name,
            "lat": round(float(lat), 6),
            "lon": round(float(lon), 6),
            "level": str(level or "city"),
            "confidence": max(0.0, min(1.0, c)),
            "reason": str(reason or ""),
            "origin": origin,
            "sat": None,
            "fallback": fallback,
        }
        for s in sat:      # 卫星回验分数（做过才填）
            if near(row, s.get("lat"), s.get("lon")) or (s.get("name") and norm(s["name"]) == norm(name)):
                row["sat"] = s.get("score")
                if s.get("mismatch"):
                    row["mismatch"] = s["mismatch"]
                break
        out.append(row)

    f = final_doc.get("final") or {}
    # 模型常常不写 level。别一律当 city：那会被"省市区不进列表"的规则误杀，
    # 结论行被滤掉后候补还会被标成"首选"。先按名字回候选表取真实等级（同备选路径）。
    f_lv_res = f.get("level") or (match_c(f.get("name")) or {}).get("level") or "city"
    push(f.get("name"), *locate(f.get("name"), f.get("lat"), f.get("lon")), f_lv_res,
         f.get("confidence"), f.get("reason") or "模型首选", "首选")

    for a in (final_doc.get("alternatives") or []):
        if isinstance(a, dict):
            # 模型常常不写 level。别一律当 city——那会被"省市区不进列表"的规则误杀，
            # 先按名字回候选表里取它自己的等级。
            lv = a.get("level")
            if not lv:
                m = match_c(a.get("name"))
                lv = (m or {}).get("level") or "city"
            push(a.get("name"), *locate(a.get("name"), a.get("lat"), a.get("lon")),
                 lv, a.get("confidence", 0.45), a.get("reason"), "备选")

    # 第一轮候选：有坐标的才有比较价值。tag_only 的排到最后并注明。
    for c in cands:
        push(c.get("name"), c.get("lat"), c.get("lon"), c.get("level", "city"),
             c.get("confidence"), c.get("reason"), "候选", fallback=bool(c.get("tag_only")))

    if not out:
        return []
    # 省/市/区县不进候选列表：它们只是"大致范围"，跟具体地点并排列出来，
    # 就会变成"南京市 60% > 景枫中心 45%"这种一眼就不对的排序。
    f_lv = str(f_lv_res or "")
    if f_lv in _ADMIN_LV:
        return []
    out = [r for r in out if str(r.get("level")) not in _ADMIN_LV]
    if not out:
        return []
    # 把"有几条独立来源标题支持"带到每一行上：判断够不够格只报一个时要看它，
    # 光凭模型自报的 confidence 会飘（同一张图两次跑出 0.75 / 0.8，答案就会一次列一堆一次收起）。
    for row in out:
        for c in cands:
            if c.get("lat") is None:
                continue
            if norm(c.get("name")) == norm(row["name"]) or near(row, c["lat"], c["lon"]):
                if c.get("title_support") is not None:
                    row["support"] = c["title_support"]
                break
    head, rest = out[0], out[1:]
    # 不许把候补行强标成"首选"：结论行被过滤/没坐标而缺席时，ranked[0] 是候补，
    # 改了它的 origin，报告里"模型首选"就是一句谎话。
    if head.get("origin") != "首选":
        head["origin"] = str(head.get("origin") or "候选")

    # 模型给备选的置信度跟首选不是一把尺子：它常把"青岛市"写成 0.8 这种兜底分，
    # 直接摆出来就和"海军博物馆 0.75"并排，看着像两个五五开的答案。
    # 按等级粗一档就打一次折——越粗的答案越只是"大致范围"，本来就不该跟具体点位同分。
    hl = _LV.get(str(head.get("level") or ""), 2)
    head_conf = head.get("confidence") or 0.0
    for r in rest:
        lv = _LV.get(str(r.get("level") or ""), 2)
        if lv < hl:
            r["confidence"] *= 0.88 ** (hl - lv)
        # 0 既是"模型没写"又是"真零"：首选没有置信度时不许封顶，
        # 否则 min(conf, 0-0.05) 会把全部备选压成 0%，排序直接退化。
        if head_conf > 0:
            r["confidence"] = min(r["confidence"], max(0.0, head_conf - 0.05))
        r["confidence"] = round(max(0.0, min(1.0, r["confidence"])), 4)

    rest.sort(key=lambda r: (r["sat"] if isinstance(r["sat"], (int, float)) else -1,
                             r["confidence"]), reverse=True)
    return [head] + rest[: max(0, limit - 1)]


def _is_certain(ranked: list[dict]) -> bool:
    """够不够格"只报一个"。

    宁可多列：把 60% 的猜测单独摆出来，用户会以为程序很确定。
    只有首选够高、且明显甩开第二名（或者卫星回验独立佐证过），才收起备选。
    """
    if not ranked:
        return False
    if len(ranked) == 1:
        return True
    top, second = ranked[0], ranked[1]
    conf = top.get("confidence") or 0.0
    gap = conf - (second.get("confidence") or 0.0)
    # 卫星回验独立佐证过，才敢在 60% 这种分数上收口
    if isinstance(top.get("sat"), (int, float)) and top["sat"] >= 0.75 and conf >= 0.6 and gap >= 0.15:
        return True
    # 只靠自报分数不够硬：还要有多条独立来源标题指向它（≥2 票）才收成单答案
    if conf >= 0.85 and gap >= 0.25:
        return True
    return conf >= 0.8 and gap >= 0.25 and (top.get("support") or 0) >= 2


def _support(name: str, rev: dict) -> int:
    """这个名字被多少条**独立的来源标题**支持（≥3 字连续片段重合就算一条）。

    只数「图片来源」区。商品区不算，理由见 revsearch.split_zones。
    """
    n = re.sub(r"[^\u4e00-\u9fff A-Za-z0-9]", "", str(name or ""))
    if len(n) < 2:
        return 0
    texts = [str(s.get("title", "")) for s in (rev.get("sources") or []) if isinstance(s, dict)]
    texts += [str(t) for t in (rev.get("titles") or [])]
    hits = 0
    seen: set[str] = set()
    for t in texts:
        k = re.sub(r"[^\u4e00-\u9fff A-Za-z0-9]", "", t)
        if not k or k in seen:
            continue
        # 同一出处页会在 sources 和相似图标题里各出现一次，同页两张图更是两条——
        # 按归一后的标题去重，票数才是 SYSTEM_JUDGE 说的"≥2 条不同来源"。
        seen.add(k)
        for i in range(max(1, len(n) - 2)):
            if n[i:i + 3] and n[i:i + 3] in k:
                hits += 1
                break
    return hits


def _tag_only(name: str, rev: dict) -> bool:
    """候选是不是只有"引擎语义标签"一条靠山。

    这类候选最危险：它看起来名字精确、level 具体、地理编码还真能查到（百色起义纪念碑
    确实存在），整套流水线一路绿灯，错的只是"这张照片拍的是不是它"。
    来源标题一张都不支持、却和标签对得上，就标记出来，交给终判按规则排除。
    """
    if not (rev.get("tags") or []):
        return False
    if _support(name, rev) > 0:
        return False
    n = str(name or "")
    for tag in rev["tags"]:
        t = str(tag)
        # 名字与标签有 ≥2 字连续重合才算是"同一处"，否则这候选跟标签无关，
        # 不该被这条规则牵连（比如标签认出"纪念碑"，候选是"青岛"）。
        if any(n[i:i + 2] and n[i:i + 2] in t for i in range(max(1, len(n) - 1))):
            return True
    return False


def _explain_llm_failure(err: str) -> tuple[str, list[str]]:
    """把底层报错翻成"一句人话 + 该怎么修"。

    以前不管什么原因降级，说明里一律写「未配置大模型 API Key」——
    用户明明填了 Key（只是被 401 拒了、或者代理拦了 SSL），
    却被告知"没配置"，只能一头雾水地反复重填。
    """
    e = (err or "").lower()
    if "401" in e or "api key" in e or "authentication" in e or "unauthorized" in e:
        return (
            "大模型拒绝了这把 API Key（401）",
            [
                "到「设置 → 模型」核对 API Key：DeepSeek 的 Key 一律以 sk- 开头，"
                "把它填成了高德 / 百度地图的 Key 一样会 401",
                "点 Key 那一栏右边的「测试连接」，几秒内就能看出这把 Key 收不收",
                "Key 也可能已被删除或重置，去 platform.deepseek.com 重新生成一把",
            ],
        )
    if "certificate" in e or "ssl" in e:
        return (
            "连不上 api.deepseek.com（SSL 证书校验失败，通常是代理或杀软在拦）",
            [
                "临时关掉系统代理 / Clash 的「TLS 嗅探」再重跑",
                "公司网络必须走代理时，把「设置 → 模型」的 Base URL 换成代理地址",
            ],
        )
    if "402" in e or "余额" in e or "insufficient" in e or "balance" in e:
        return ("账户余额不足（402）", ["到 platform.deepseek.com 充值后重跑"])
    if "429" in e or "限流" in e:
        return ("被限流了（429），重试几次仍失败", ["等一两分钟再跑，或换一把 Key"])
    if "timeout" in e or "超时" in e or "timed out" in e:
        return (
            "请求超时，模型没在设定时间内返回",
            ["到「设置 → 模型」把超时从 120 秒调大", "网络慢时先关掉反向搜图再跑"],
        )
    if "json" in e or "不是对象" in e or "空内容" in e:
        return (
            "模型回来的内容不是合法 JSON，本轮判读作废",
            ["原样重跑一次（这类问题多数是偶发）", "仍失败就把模型换成 deepseek-flash 再试"],
        )
    lines = (err or "").strip().splitlines()
    head = lines[0][:160] if lines else ""
    return (f"大模型调用失败：{head}" if head else "大模型调用失败", ["看下方日志里的具体报错，修好后重跑"])


def _local_only_fallback(report: dict, session, im, reason: str | None = None) -> dict:
    """没有可用 LLM 时的兜底：把本地能确定的结论直接摆出来。

    reason=None 表示真的没填 Key；否则是调用了但没成功（401 / SSL / 超时…），
    两种情况的说明必须分开写，否则用户找不到问题所在。
    """
    ex = report["evidence"].get("exif", {})
    lk = report["evidence"].get("lookups") or {}
    # 流水线第 1 步会把带 GPS 的照片直接定案，正常流程到不了这里；但这是
    # 兜底函数的对外契约（test_fallback_msg 钉了「GPS 直接给坐标」）：
    # 谁拿着带 GPS 的报告来调，都要把 GPS 当答案摆出来。
    gps = ex.get("gps")
    if gps:
        return {
            "final": {"name": "EXIF GPS", "lat": gps["lat"], "lon": gps["lon"], "level": "building", "confidence": 0.98},
            "explanation": "照片 EXIF 里直接带 GPS 坐标，无需推理。",
            "confidence": {"country": 1.0, "region": 1.0, "city": 1.0, "street": 1.0},
            "evidence_chain": ["EXIF GPS → 拍摄坐标"],
            "next_steps": [],
        }

    # 水印坐标是"照片自己写下来的位置"，模型没跑通也照样能用
    tc = lk.get("text_coords")
    if tc:
        tail = "" if reason is None else "\n（大模型这一轮没跑通，但这条不依赖它。）"
        return {
            "final": {
                "name": "画面水印坐标", "lat": tc["lat"], "lon": tc["lon"],
                "level": "building", "confidence": 0.9,
                "coord_source": f"图上印着「{tc.get('raw')}」",
            },
            "explanation": f"画面上直接印着拍摄坐标「{tc.get('raw')}」，"
                           f"这基本等于拍照时的位置，不需要模型推断。" + tail,
            "confidence": {"country": 1.0, "region": 1.0, "city": 1.0, "street": 0.9},
            "evidence_chain": [f"画面文字 → 坐标 {coords.fmt(tc['lat'], tc['lon'])}"],
            "next_steps": ["拿这个点在地图上核对一下周边地标，确认不是水印抄错"],
            "degraded": "no_key" if reason is None else "llm_failed",
        }

    chain = []
    for p in lk.get("plates", []):
        if p.get("strength") in ("strong", "mid"):
            where = p.get("admin1", "") + (f"/{p['admin2']}" if p.get("admin2") else "")
            chain.append(f"车牌 {p['plate']} → {where}（离线表）")
    for a in lk.get("area_codes", []):
        chain.append(f"固话区号 {a['area_code']} → {a['admin1']}（离线表）")
    for c in lk.get("calling_codes", []):
        chain.append(f"国际区号 {c['calling_code']} → {c['country']}")
    # 没 Key 时也要把最值钱的文字线索摆出来，不能只给一张空结论
    for q in (lk.get("places") or [])[:6]:
        chain.append(f"疑似地名 {q['name']}（本地正则从画面文字/反搜标题里抽出，待核）")

    if reason is None:
        why, steps = (
            "未配置大模型 API Key，只跑了本地取证（EXIF / OCR / 反向搜图 / 离线查表）。",
            ["在「设置 → 模型」填入 DeepSeek API Key", "或填一个专用视觉模型（如通义千问 VL）"],
        )
        degraded = "no_key"
    else:
        head, steps = _explain_llm_failure(reason)
        why = (
            f"{head}，这一轮没法让模型判读，以下是本地取证能确定的部分。\n"
            "（Key 是填了的，问题出在这一次请求上，不是没配置。）"
        )
        degraded = "llm_failed"

    return {
        "final": {"name": "", "lat": None, "lon": None, "level": "country", "confidence": 0.0},
        "explanation": why + ("\n本地已拿到的硬线索见下方证据链。" if chain else ""),
        "confidence": {"country": 0.0, "region": 0.0, "city": 0.0, "street": 0.0},
        "evidence_chain": chain,
        "next_steps": steps,
        "degraded": degraded,
    }
