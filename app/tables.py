"""离线查表：车牌→省市、区号→城市、国际区号→国家、行驶方向。

数据来自 geo-sleuth（MIT）整理的维基/公开表，打包在 assets/ 下。
所有查表都刻意保守：宁可漏，不可错——误判一个省份会把整条推理带偏。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path


def asset_dir() -> Path:
    """兼容源码运行与 PyInstaller 打包（--add-data assets）。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        p = Path(base) / "assets"
        if p.exists():
            return p
    return Path(__file__).resolve().parent.parent / "assets"


class Tables:
    def __init__(self) -> None:
        a = asset_dir()
        self.plates = self._load(a / "regions" / "cn" / "plates.json")
        self.area_codes = self._load(a / "regions" / "cn" / "area_codes.json")
        self.calling_codes = self._load(a / "data" / "calling_codes.json")
        self.driving = self._load(a / "data" / "driving_side.json")
        self.country_names = self._load(a / "data" / "country_names.json")

    @staticmethod
    def _load(p: Path) -> dict:
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return {}

    @staticmethod
    def _rows(v) -> list[dict]:
        """把资产 JSON 的值归一成 dict 列表。

        资产文件的值形状不受控（单条 dict、字符串、夹杂坏行都出现过），
        以前直接 rows[0].get(...) 一变形状就是 KeyError/AttributeError，
        冒到查表外面把整轮线索收集带崩。归一后坏行直接丢：查表宁可漏。
        """
        if isinstance(v, dict):
            return [v]
        if isinstance(v, list):
            return [x for x in v if isinstance(x, dict)]
        return []

    # ---------------------------------------------------------- 车牌
    # 强：汉字+字母+数字（京A12345）；中：汉字+字母（京A）；弱：孤立汉字（京）
    _PLATE_STRONG = re.compile(r"([\u4e00-\u9fff])\s?([A-Z])\s?[·\-]?\s?([0-9][0-9A-Z]{3,6})")
    _PLATE_MID = re.compile(r"([\u4e00-\u9fff])([A-Z])(?![0-9A-Z])")

    def plate_lookup(self, text: str) -> list[dict]:
        """抓中国车牌线索。只认"省份简称+发牌字母"，并标注证据强度。"""
        entries = (self.plates or {}).get("entries", {})
        if not entries or not text:
            return []
        hits: list[dict] = []
        used: set[str] = set()

        def rec(han: str, letter: str | None, strength: str) -> None:
            key = han + (letter or "")
            if key in used:
                return
            # 同省已经有强/中证据时，孤立汉字不再重复计入
            if strength == "weak" and han in {u[:1] for u in used}:
                return
            rows = self._rows(entries.get(key) or entries.get(han))
            if not rows:
                return
            used.add(key)
            hits.append(
                {
                    "plate": key,
                    "admin1": rows[0].get("admin1", ""),
                    # 表里带城市（admin2，例如 川A → 成都市），这是本项目最值钱的那一级线索
                    "admin2": rows[0].get("admin2", ""),
                    "note": rows[0].get("note", ""),
                    "strength": strength,
                    "confidence": {"strong": 0.92, "mid": 0.72, "weak": 0.35}[strength],
                }
            )

        for m in self._PLATE_STRONG.finditer(text):
            rec(m.group(1), m.group(2), "strong")
        for m in self._PLATE_MID.finditer(text):
            rec(m.group(1), m.group(2), "mid")
        # 孤立汉字只在整段很短时才算线索，避免把普通句子里的"京""沪"当车牌
        stripped = re.sub(r"[\s\W_]+", "", text)
        if len(stripped) <= 12:
            for m in re.finditer(r"[\u4e00-\u9fff]", text):
                rec(m.group(0), None, "weak")
        return hits[:5]

    # ---------------------------------------------------------- 区号
    def area_code_lookup(self, text: str) -> list[dict]:
        """中国大陆固话区号：必须是独立数字段、且以 0 开头。

        不做全串滑动——否则车牌、国际号码、门牌号都会误命中
        （比如 "+81-3-1234" 会被读成 0813 泸州）。
        """
        entries = (self.area_codes or {}).get("entries", {})
        if not entries or not text:
            return []
        for seg in re.split(r"[^\d]+", text):
            if not seg or not seg.startswith("0"):
                continue
            for length in (4, 3):
                cand = seg[:length]
                if len(cand) < length:
                    continue
                rows = self._rows(entries.get(cand))
                if rows:
                    return [
                        {
                            "area_code": cand,
                            "admin1": rows[0].get("admin1", ""),
                            "note": rows[0].get("note", ""),
                        }
                    ]
        return []

    # ---------------------------------------------------------- 国际区号
    def calling_code_lookup(self, text: str) -> list[dict]:
        """国际区号只在号码开头，做前缀匹配；绝不做子串匹配（否则 +1/+61 会误命中 86138）。"""
        data = {k: v for k, v in (self.calling_codes or {}).items() if k != "_meta"}
        if not data or not text:
            return []

        def emit(code: str) -> dict | None:
            rows = self._rows(data.get(code))
            row = rows[0] if rows else {}
            if not row:
                return None
            country = row.get("country", "")
            if code.replace("-", "") == "1":  # 表里 "1" 只挂了 Canada，北美编号计划无法再细分
                country = "United States / Canada (NANP)"
            return {
                "calling_code": "+" + code,  # 复合码保留连字符：+7-840 比 +7840 好认
                "country": country,
                "utc": row.get("utc", ""),
            }

        out, seen = [], set()

        def push(code: str) -> None:
            if code in seen:
                return
            row = emit(code)
            if row:
                seen.add(code)
                out.append(row)

        # 1) 显式 "+NN"。表里存在 "7-840"/"1-684"/"358-18" 这类复合键，
        #    必须按 前缀-后续 组合去匹配，纯数字永远撞不上。
        for m in re.finditer(r"\+\s?([\d][\d\s\-]{0,12})", text):
            digits = re.sub(r"\D", "", m.group(1))
            if not digits:
                continue
            total = len(digits) + len(re.sub(r"\D", "", text[m.end() :]))
            compound = []
            for a in (1, 2, 3):
                for b in (1, 2, 3):
                    if len(digits) >= a + b:
                        key = f"{digits[:a]}-{digits[a : a + b]}"
                        if key in data:
                            compound.append((a + b, key))
            compound.sort(key=lambda x: -x[0])  # 总位数长的更具体，先试
            plain = [(L, digits[:L]) for L in range(min(4, len(digits)), 0, -1)]
            for _, code in compound + plain:
                if code not in data:  # 第一个候选未必在表里，得继续往下试
                    continue
                if code.split("-")[0] == "1" and total < 10:
                    continue  # 单个 +1 不足以判断，要求号码够长
                push(code)
                break
        if out:
            return out[:4]
        # 2) 没有 "+"：只在明显是电话号码的上下文里才试前缀，且要求号码够长。
        #    否则 "苏E5S678" 里的 5678 会被读成 +56 智利。
        digits = re.sub(r"\D", "", text)
        if len(digits) < 8 or not re.search(r"(?i)(tel|phone|call|mob|fax|热线|电话|手机|联系|客服|☎)", text):
            return []
        for length in range(min(3, len(digits)), 1, -1):
            code = digits[:length]
            if code in data:
                row = emit(code)
                if row:
                    out.append(row)
                    break
        return out[:4]

    # ---------------------------------------------------------- 疑似地名
    # 相似图的页面标题往往直接写着"故宫太和殿""成都宽窄巷子"，
    # 那七个字比两轮推理都硬。这里只做**宽召回**：宁可多给几条让模型自己筛，
    # 也不做子串猜测（中文没有词边界，猜错了会把整条链路带偏）。
    _ADMIN = re.compile(r"([\u4e00-\u9fff]{2,4})(省|市|区|县|镇|乡|旗|盟|州)")
    _ROAD = re.compile(r"([\u4e00-\u9fff]{2,6})(大道|大街|街|路|胡同|巷子|巷)")
    # 地标后缀必须带"园/阁/楼/亭/陵/祠/庙"——"颐和园""佛香阁""知春亭"这类
    # 名字在标题里出现时，含金量比路名还高，光靠"景区/公园"会整批漏掉
    _POI = re.compile(
        r"([\u4e00-\u9fff]{2,6})(景区|公园|广场|古镇|古城|遗址|博物馆|寺|塔|宫|殿|门|桥|湖|岛|湾|海滩|园|阁|楼|亭|陵|祠|庙)"
    )

    # 这些"××市/××区"其实是普通名词，不是地名
    _PLACE_STOP = {
        "城市", "都市", "超市", "市场", "夜市", "菜市", "小区", "社区", "城区", "市区",
        "郊区", "山区", "林区", "矿区", "景区", "学区", "片区", "辖区", "地区", "县城",
        "省城", "地级", "县级", "乡镇", "村镇", "省市", "区县", "本市", "外市", "全市",
        "中心", "大厦", "公司", "酒店", "饭店", "医院", "学校", "大学",
        "花园", "校园", "家园", "乐园", "菜园", "果园", "园林", "田园", "庄园", "游园",
        "大楼", "高楼", "主楼", "副楼", "茶楼", "酒楼", "影楼", "楼盘",
        "办公楼", "教学楼", "宿舍楼", "住宅楼", "居民楼", "科技园", "工业园",
    }
    _PLACE_BAD_CHARS = set(
        "这那个该本全各每哪买卖逛去到在于从的了是有也都就还又很最更把被让给与或们我你他她它"
        # 电商标题里的字："…门票/刷身份证入园/包邮" 会被 "园/门" 后缀误命中
        "证票刷购券卡费折送邮"
    )

    def place_lookup(self, text: str, limit: int = 8) -> list[dict]:
        """从任意文本里抽疑似地名。全部标 inferred：正则不认识上下文，只能当提示。"""
        if not text:
            return []
        found: list[dict] = []
        seen: set[str] = set()
        # 长词优先，避免短词把长词的后半截吃掉（"超市" vs "大超市"）
        stops = sorted(self._PLACE_STOP, key=len, reverse=True)

        def tail(s: str) -> str:
            """剥掉专名里夹带的行政段。

            正则贪到 "市玄武区中山" + "路"，剥到最后一个行政后缀之后
            才是真正的路名 "中山路"。注意只能剥 group(1)，剥完整名会把
            后缀本身也削掉（"青羊区" → 空）。
            """
            idx = max((s.rfind(k) for k in "省市区县镇乡街"), default=-1)
            return s[idx + 1 :] if idx >= 0 else s

        def add(name: str, kind: str, conf: float) -> None:
            # 中文没有词边界，正则贪出来的专名常带上前一个字：
            # "成都宽窄巷子" 里会掏出 "都宽窄巷子"（含虚词"都"）。
            # 逐字剥掉可疑的开头再试，比直接丢弃更能救回真地名。
            s = name.strip()
            while len(s) >= 3 and any(ch in self._PLACE_BAD_CHARS for ch in s):
                s = s[1:]
            if not (3 <= len(s) <= 10) or s in seen:
                return
            if any(s.endswith(w) for w in stops):
                return
            seen.add(s)
            found.append({"name": s, "kind": kind, "confidence": conf})

        for rx, kind, conf in ((self._ADMIN, "admin", 0.55), (self._ROAD, "road", 0.5), (self._POI, "poi", 0.45)):
            for m in rx.finditer(text):
                add(tail(m.group(1)) + m.group(2), kind, conf)
        # 去掉互相包含的重复：留短的那个。"北京颐和园" 是 "颐和园" 的变体，
        # 短名更干净，长的那个还会把相邻的字一起吞进来（"乐寿堂佛香阁"）
        found = [
            p
            for p in found
            if not any(len(q["name"]) < len(p["name"]) and q["name"] in p["name"] for q in found)
        ]
        # 行政级别优先：城市名比一条路名更能收窄范围
        order = {"admin": 0, "road": 1, "poi": 2}
        found.sort(key=lambda x: order.get(x["kind"], 9))
        return found[:limit]

    # ---------------------------------------------------------- 行驶方向
    def driving_side(self, country: str) -> dict:
        data = {k: v for k, v in (self.driving or {}).items() if k != "_meta"}
        if not country:
            return {}
        low = country.strip().lower()

        def row(name: str) -> dict:
            r = data[name]
            return {"country": name, "side": r.get("side", ""), "switched": r.get("switched", "")}

        # 先精确匹配；再做子串匹配并取最短的键——
        # 否则 "Guinea" 会先撞上字典更靠前的 "Equatorial Guinea"。
        for name in data:
            if name.lower() == low:
                return row(name)
        hits = [name for name in data if low in name.lower()]
        if not hits:
            return {}
        return row(min(hits, key=len))


_TABLES: Tables | None = None


def tables() -> Tables:
    global _TABLES
    if _TABLES is None:
        _TABLES = Tables()
    return _TABLES
