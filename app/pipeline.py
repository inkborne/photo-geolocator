"""定位流水线：本地取证 → DeepSeek 推理 → 查表校验 → 地理编码 → 卫星证据图 → 终判。"""
from __future__ import annotations

import copy
import json
import re
import traceback
from datetime import datetime
from pathlib import Path

import requests

from . import conclusion, coords, geoctx, imaging, netsafe, ocr, ocrvision, revsearch, verify
from .config import Config, detect_chrome
from .llm import LLM, LLMCancelled, LLMError
from .report import _as_dict, _as_list, _num
from .tables import tables

# —— 结论组装逻辑已拆到 app/conclusion.py（排名/改判/粗化/兜底）；
# 以下别名保持 pipeline.X 旧入口可用：外部测试（test_ranked/test_coarse 等）
# 直接从 pipeline 导入这些名字，也有一部分直接调 pipeline._apply_coarse。
_apply_coarse = conclusion._apply_coarse
_province_point = conclusion._province_point
_prefer_specific = conclusion._prefer_specific
_scrub_stale_claims = conclusion._scrub_stale_claims
_merge_places = conclusion._merge_places
_is_certain = conclusion._is_certain
_support = conclusion._support
_tag_only = conclusion._tag_only
_explain_llm_failure = conclusion._explain_llm_failure
_local_only_fallback = conclusion._local_only_fallback
_LV = conclusion._LV
_ADMIN_LV = conclusion._ADMIN_LV
_LV_CN = conclusion._LV_CN
_prov_name = conclusion._prov_name
_area_of = conclusion._area_of
_guess_region = conclusion._guess_region
_guess_area = conclusion._guess_area
_scene_corpus = conclusion._scene_corpus
_scene_guess = conclusion._scene_guess
_scene_text = conclusion._scene_text


SYSTEM_CLUES = """你是照片地理定位（geolocation）分析专家。用户会给你一张照片的机器取证结果，但你自己看不到图片。
你的任务：只从这些文字证据里榨出地理线索，并给出候选地点。

证据可能包括：
- EXIF：相机型号、拍摄时间、GPS 坐标（有 GPS 就是直接答案）
- OCR 文本：招牌、路牌、门牌、车牌、菜单、票据、广告——这是最强线索
- 反向搜图：相似图的来源网站、页面标题、引擎给的语义标签
- 图片尺寸与来源

硬规则：
1. 只用证据里出现的东西，绝不编造。证据没有就写进 missing。
2. status=read 表示图上真的读到了这串字；inferred 表示你的推断。
3. 最强的线索依次是：GPS > 车牌（省份简称+发牌字母）> 固定电话区号 > 地名文字 > 语言/文字系统 > 品牌与网址 > 车辆/植被/建筑风格。
4. 相似图来源站是中文本地生活平台（美篇、抖音、小红书、大众点评、汽车之家）→ 内容大概率在中国；标题里出现的地名要单独抓出来。
5. 只给一个候选时说明理由；没把握就给多个并说明区分它们的下一步。
6. confidence 用 0~1，务必保守：仅凭一条弱线索不要超过 0.4。
7. 招牌/楼体字上的**专有名称**（商场、写字楼、酒店、连锁店，如「景枫中心」）是最强地标线索：
   候选 name 原样用它，level 报 building，并另给一条上级行政区候选。
   有车牌时不要把招牌候选丢掉——两个都要列，让终判去权衡。
8. OCR 里夹着拉丁字母碎片（GFENG、CENTER、THLON）时，多半是中文招牌的英文副标题，
   可以据此还原中文全名（GFENG + 中心 + 建筑外观 → 金枫中心 / 景枫中心），
   但必须在 reason 里写明这是推断，status 用 inferred。
9. 反搜证据分三档，权重差得很远：「引擎语义标签」只是分类器的一句猜测（1 票）；
   「图片来源标题」是各相似图出处页的标题（一条一票，独立）；「相关商品」是标签的广告回声（0 票）。
   候选必须覆盖「来源标题」里反复出现的地名；只由标签支持的候选要标出来并降低 confidence。
   标签与来源标题指向不同地方时，**两个方向都要给候选**，让终判去权衡，不要提前并成一条。

只输出 JSON，结构：
{
  "language": {"primary": "", "script": "", "evidence": ""},
  "clues": [{"text": "", "kind": "plate|area_code|calling_code|sign|brand|language|terrain|vegetation|architecture|vehicle|other", "status": "read|inferred", "confidence": 0.0, "reason": ""}],
  "country": {"name": "", "alpha2": "", "confidence": 0.0, "reason": ""},
  "candidates": [{"name": "", "country": "", "level": "country|region|city|district|street|building", "reason": "", "confidence": 0.0}],
  "missing": ["还缺什么信息"]
}"""

SYSTEM_JUDGE = """你是定位结果裁判。你会收到：
- 第一轮从证据里抽出的线索
- 离线查表结果（车牌→省市、区号→城市、国际区号→国家、行驶方向、疑似地名）
- 候选地点以及它们的地理编码坐标
- 卫星图回验（如果做了）：每个候选与照片在卫星影像上的吻合分数

请给出最终判断。

规则：
1. 结论的证据范围不能超过证据强度。只有城市级证据就报 city，不要硬报 street/building。
2. 主答案给一个。**不确定时**把 2~4 个其他可能放进 alternatives，按可信度从高到低排，
   每个都写 confidence / level：宁可给用户几个可点的候选，也不要假装只存在一个答案。
   **有把握时 alternatives 留空**——多余的可能性只是噪音。
3. **lat/lon 只在"结论就是这个候选"时才填**：把那一项的坐标原样抄进 final。
   结论只到国家/省（level 是 country 或 region）时 **lat/lon 一律填 null**——
   挑一个离结论十万八千里的候选坐标凑数，会让界面显示一条根本没有依据的门牌号。
4. final.level 只能取 country|region|city|district|street|building。
5. explanation 用中文，3~6 句，讲清楚凭什么这么判断、哪条证据最关键。
6. 绝不编造"我在地图上量过""街景匹配成功"这类未发生的验证。
7. **卫星图回验是唯一做过实地比对的一环**：分数 ≥0.7 的候选要明显加权，被指出明确矛盾（地形/水体/路网对不上）的候选应当排除或大幅降权；
   若回验显示"无可比地理背景"（室内、特写、夜景），则忽略它，不要当作否定证据。
   只有在回验确实执行过时才能引用它，不得虚构回验结论。
8. 候选里的 geocode_note 说明**这个坐标是怎么来的**：写着"高德 兴趣点""百度 门牌号"，
   表示该名字在当地确实存在、坐标误差几十米；写着"OSM city"只表示大致范围。
   注意这只说明"地名存在"，不等于"照片拍的就是这里"——两者要分开判断。
9. **反搜证据分三档，别把它们当同一回事**：
   - 「引擎语义标签」（"图中可能是X"）= 分类器的 1 票猜测，对地标类经常猜错，票数最低；
   - 「图片来源标题」= 每张相似图各自出处页的标题，一条一票、彼此独立，**多源一致就是强证据**；
   - 「相关商品」= 百度拿上面的标签去搜的广告，是标签的回声。它是**伪独立证据**，永远不能拿来印证标签。
   标签与标题冲突时以标题为准；同一地方在 ≥2 条不同来源标题里出现，权重明显高于标签。
10. 候选里 `tag_only: true` 表示它**只有识图标签撑腰、来源标题零票**（`title_support: 0`）。
    这类候选不得作为主答案——除非所有候选都是 tag_only。它更适合放进 alternatives 并写明存疑。
11. **定不到城市时，给"最粗但有用"的答案**，不要交白卷：
    - name 写「广东省（城市未定）」这种形式（省也只是推测就写「中国（省份未定）」），
      不要写成「中国（城市无法确定）」这类半截话，更不要在 name 里塞村/镇/街道名。
    - 省一级有倾向时，另外给 `region_guess`：最可能的省（或"华南""长三角"这种大区）+ 依据。
      纯猜也要给，并老实写低分——用户要的是"大概在哪"，不是"不知道"。
    - **explanation 结尾必须加一句场景推测**：画面像什么场所（学校/校园、厂房仓库、
      物流园、开发区、工地、商场、住宅小区、公园、车站、海边渔村…），
      并说明"这类场所全国都有，所以只能定到省"。
      来源标题里的 #学校的天空 / 某个大学名 / 厂区字样都算场景证据，别只盯着画面元素。
12. `region_guess` 与 `scene` 也在 JSON 里给出（见下面结构），没有就留空字符串。

只输出 JSON，结构：
{
  "final": {"name": "", "lat": null, "lon": null, "level": "city", "confidence": 0.0},
  "alternatives": [{"name": "", "lat": null, "lon": null, "level": "city", "confidence": 0.0, "reason": ""}],
  "region_guess": {"name": "", "confidence": 0.0, "reason": ""},
  "scene": {"name": "", "reason": ""},
  "confidence": {"country": 0.0, "region": 0.0, "city": 0.0, "street": 0.0},
  "explanation": "",
  "evidence_chain": [""],
  "next_steps": [""]
}"""

VISION_PROMPT = """这是一张待定位的照片。请像地理侦探一样观察并只输出 JSON：
{
  "text_in_image": ["图上真实可见的文字，原样照抄"],
  "language": {"primary": "", "script": ""},
  "country_guess": {"name": "", "confidence": 0.0, "reason": ""},
  "region_guess": {"name": "", "confidence": 0.0, "reason": ""},
  "clues": [{"text": "", "kind": "plate|sign|brand|architecture|vegetation|terrain|vehicle|road|other", "status": "read|inferred", "reason": ""}],
  "reasoning": ""
}"""

# 进度条上显示的引擎名（配置里存的是机器可读的 baidu / bing / both）
_ENGINE_LABEL = {"baidu": "百度", "bing": "必应", "sogou": "搜狗", "so360": "360",
                 "both": "百度 + 必应", "all": "全部识图"}


def _now_dir(root: Path) -> Path:
    """每次运行一个独立目录。带上毫秒，避免同一秒内两次运行互相覆盖 report.json。

    必须 resolve 成绝对路径：这个目录会被拿去当 Playwright 的临时目录，
    Chrome 的 crashpad 子进程工作目录和父进程不一致，相对路径会让浏览器直接启动失败。
    """
    d = root.resolve() / datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
    d.mkdir(parents=True, exist_ok=True)
    return d


def _canceller(cancel):
    """把「Event / 可调用对象 / bool」统一成「是否已取消」。

    这里必须容忍 threading.Event：它恒为真、且不可调用。
    旧写法 `bool(cancel and cancel())` 直接抛 TypeError，界面路径每次运行都崩。
    """
    if cancel is None:
        return lambda: False
    if hasattr(cancel, "is_set"):  # threading.Event
        return cancel.is_set
    if callable(cancel):
        return lambda: bool(cancel())
    return lambda: bool(cancel)


def _evidence_map(report: dict, f: dict, session, work: Path, runs_root: Path,
                  log, prog, cancelled) -> None:
    """给结论拍一张卫星图（带十字与误差圈）。失败了不影响结论。"""
    lat, lon = f.get("lat"), f.get("lon")
    if lat is None or lon is None or cancelled():
        return
    prog(94, "抓卫星证据图")
    try:
        radius = geoctx.error_radius(f.get("level", "city"))
        zoom = imaging.zoom_for_radius(float(lat), radius)
        p = imaging.evidence_map(
            float(lat),
            float(lon),
            work / "evidence_map.jpg",
            runs_root.parent / "tiles",  # 跨运行共用的瓦片缓存，不是每次新建
            session,
            zoom=zoom,
            tiles=2 if zoom >= 15 else 1,
            radius_m=radius,
            cancel=cancelled,
        )
        if p:
            report["evidence_map"] = str(p)
            log(f"证据图：{p.name}", "ok")
    except Exception as exc:
        report["errors"].append(f"证据图: {exc}")
        log(f"证据图生成失败：{exc}", "warn")


def run(image_path: Path, cfg: Config, runs_root: Path, on_log=None, on_progress=None, cancel=None) -> dict:
    log = on_log or (lambda m, l="info": None)
    prog = on_progress or (lambda p, stage="": None)
    cancelled = _canceller(cancel)

    # 统一转绝对路径：Playwright 传文件、Chrome 的临时目录都吃绝对路径
    image_path = Path(image_path).resolve()
    runs_root = Path(runs_root).resolve()
    work: Path | None = None
    session = requests.Session()
    report: dict = {
        "image": str(image_path),
        "work_dir": "",
        "started": datetime.now().isoformat(timespec="seconds"),
        "evidence": {},
        "llm": {},
        "final": None,
        "errors": [],
    }

    # setup 也必须在 try 里：这些步骤任何一步抛错（比如 runs 目录建不出来、
    # 证书库合并炸了），都要走与流程失败一致的"落盘 + 返回报告"路径，
    # 而不是把异常直接甩给界面、留下一个空的运行目录。
    try:
        # 证书：必须在第一个网络请求之前合并好。
        # 杀软「网页防护」、公司网关、代理的 HTTPS 解密都会现签一张自签证书，
        # 它的根证书只装在 Windows 证书库；requests 默认只信 certifi，
        # 于是 LLM / 搜狗 / 瓦片一起报 self-signed certificate，一屏刷 12 条。
        net = netsafe.apply(cfg)
        tls_blocked = False          # 已经确认「证书被拦截」：后面所有联网步骤都不必再试
        if net.get("ok") and net.get("source") == "merged":
            log(f"证书库：certifi + Windows 根证书（{net.get('certs', 0)} 张）已合并")
        elif net.get("error"):
            log(f"证书库合并失败：{net['error']}（不影响直连，仅在拦截网络下才需要）", "warn")

        work = _now_dir(runs_root)
        report["work_dir"] = str(work)
        session.headers["User-Agent"] = "GeoLocator/1.0"
        # 代理：瓦片、地理编码、反搜缩略图全走同一个 Session，设一次就够了
        if getattr(cfg, "proxies", None):
            session.proxies = cfg.proxies
        # 地理编码用哪几家由配置决定。没配 key 的那家根本不会进候选列表，
        # 行为跟只有 OSM 时完全一致。
        geoctx.set_keys(cfg.amap_key, cfg.baidu_key)
        report["geo_providers"] = list(cfg.geo_providers)
        if cfg.geo_providers != ["OSM"]:
            log("地理编码：" + " → ".join(cfg.geo_providers + ["OSM"]))
        llm = LLM(cfg, log)
        # 只要端点上有能看图的模型（DeepSeek 的 deepseek-flash 或专用视觉模型），
        # 这次运行就按"有视觉"处理：读字和卫星回验都靠它。
        _pic = ocrvision.endpoint(cfg)
        report["mode"] = "vision" if all(_pic) else "text"
        # ---------------- 1. 基础取证 ----------------
        prog(5, "读取图片与 EXIF")
        im = imaging.open_image(image_path)
        exif = imaging.exif_report(image_path)
        report["evidence"]["exif"] = exif
        _cam = " · ".join(x for x in (exif.get("camera"), exif.get("shot")) if x)
        log(f"图片 {im.width}×{im.height}，EXIF "
            + (f"有：{_cam}" if exif.get("has_exif") and _cam
               else ("有" if exif.get("has_exif") else "无")))

        # GPS 是答案级证据：有就直接算
        gps = exif.get("gps")
        if gps:
            # 直接定案。以前这里只打一行日志，然后照样跑反搜 + 两轮大模型（40~120 秒），
            # 最坏的情况是模型保守地只报"中国"，坐标又被 9.52 的粗结论逻辑抹掉，
            # 于是最强的那条证据（0.98 的 GPS）反而从结论里消失了。
            log(f"EXIF 内含 GPS：{gps['lat']}, {gps['lon']} —— 直接定案，"
                f"跳过反向搜图与两轮大模型", "ok")
            prog(90, "照片自带 GPS，直接定案")
            glat, glon = float(gps["lat"]), float(gps["lon"])
            f = {
                "name": "EXIF GPS",
                "lat": glat, "lon": glon,
                "level": "building",
                "confidence": 0.98,
                "coord_source": "照片 EXIF GPS",
            }
            report["final"] = {
                "final": f,
                "explanation": ("照片 EXIF 里直接带着拍摄坐标，这就是拍摄点，不需要推断。"
                                "（有 GPS 时不再跑反向搜图和两轮大模型，结论不会被猜得更差。）"),
                "confidence": {"country": 1.0, "region": 1.0, "city": 1.0, "street": 1.0},
                "evidence_chain": ["EXIF GPS → 拍摄坐标"],
                "next_steps": [],
            }
            report["ranked"] = [{
                "name": "EXIF GPS", "lat": glat, "lon": glon, "level": "building",
                "confidence": 0.98, "reason": "照片 EXIF 内含拍摄坐标",
                "origin": "exif", "sat": None,
            }]
            report["ranked_certain"] = True
            # 这一次没调用模型，界面上的"模型看图/文本推理"徽章不该亮
            report["mode"] = "exif"
            # 坐标已经有了，顺手把它反查成一条地址链——这是唯一还值得打的接口
            _attach_address(report, session, log, cancelled)
            _evidence_map(report, f, session, work, runs_root, log, prog, cancelled)
            prog(100, "完成")
            report["finished"] = datetime.now().isoformat(timespec="seconds")
            _save(work, report)
            return report

        if cancelled():
            raise RuntimeError("已取消")

        # ---------------- 2. 边缘裁切 ----------------
        prog(12, "裁切边缘细节")
        crops = imaging.edge_crops(im, work / "crops")
        report["evidence"]["crops"] = [c["path"] for c in crops]
        log(f"生成 {len(crops)} 张边缘放大图")

        # ---------------- 3. 文字识别：模型优先，本地兜底 ----------------
        # 「模型读字」是默认通道：DeepSeek 的 deepseek-flash 能直接看图，
        # 远景店招它能写出"景枫中心"，而 RapidOCR 只能吐 "GFENG" 这种碎片。
        # 模型不接受图片（换成了纯文本模型 / 端点不支持多模态）才回退本地。
        ocr_lines: list[dict] = []
        if cfg.enable_ocr:
            mode = str(getattr(cfg, "ocr_engine", "auto") or "auto").strip().lower()
            if mode not in ("auto", "model", "local"):
                mode = "auto"
            model_read = None
            if mode != "local":
                prog(18, "模型读图上的文字")
                try:
                    model_read = ocrvision.read_text(im, cfg, logger=log, cancel=cancelled)
                except LLMCancelled:
                    raise RuntimeError("已取消")
                except ocrvision.NotSupported as exc:
                    report["evidence"]["ocr_fallback"] = str(exc)
                    log(f"模型读字不可用，改用本地 OCR：{exc}", "warn")
                except Exception as exc:
                    report["errors"].append(f"模型读字: {exc}")
                    if netsafe.is_tls_error(exc):
                        tls_blocked = True
                        log(netsafe.explain(exc), "warn")
                        log(netsafe.capture_report("api.deepseek.com"), "warn")
                    else:
                        log(f"模型读字失败，改用本地 OCR：{exc}", "warn")

            # 场景描述跟"有没有读到字"是两件事：图上没字时模型照样能看出
            # 建筑形制、植被、地形，这些对定位的价值比一行店招还高。
            if model_read and model_read.scene:
                report["llm"]["vision_scene"] = model_read.scene
            if model_read and model_read.lines:
                ocr_lines = model_read.lines
                report["evidence"]["ocr_engine"] = "model"
                report["evidence"]["ocr_model"] = model_read.model
                report["mode"] = "vision"
                log(f"文字识别：{model_read.model} 读到 {len(ocr_lines)} 行（模型通道）", "ok")
            elif mode == "model":
                report["evidence"]["ocr_engine"] = "model"
                report["evidence"]["ocr_note"] = "设为只用模型，本次没读到文字"
                log("设为只用模型，本地 OCR 不参与；本次没读到文字", "warn")
            else:
                report["evidence"]["ocr_engine"] = "local"
                prog(22, "本地 OCR 识别文字")
                try:
                    for name, variant, sc in imaging.ocr_variants(im):
                        lines = ocr.read_image(variant)
                        for ln in lines:
                            ln["pass"] = name
                            ln["box"] = _scale_box(ln.get("box"), 1.0 / sc if sc else 1.0)
                        ocr_lines += lines
                        log(f"OCR[{name}] 读到 {len(lines)} 行")
                    # 边缘裁图再补一轮（小字只有在放大图上才认得出）
                    for c in crops[:6]:
                        try:
                            from PIL import Image

                            s = c.get("scale", 1.0) or 1.0
                            ox, oy = c["box"][0], c["box"][1]
                            with Image.open(c["path"]) as sub:
                                for ln in ocr.read_image(sub):
                                    ln["pass"] = "crop_" + c["name"]
                                    # 裁图坐标 → 原图坐标：先除回放大倍数，再加回裁切偏移
                                    ln["box"] = _scale_box(ln.get("box"), 1.0 / s, ox, oy)
                                    ocr_lines.append(ln)
                        except Exception:
                            pass
                    # 中期招牌二次放大：整图 OCR 对远处店招只能吐出 "GFENG" 这种碎片，
                    # 围绕那些框裁一块上下文放大 4 倍再读，才能补出"景枫中心"这样的全名。
                    targets = [ln for ln in ocr_lines if _needs_zoom(ln)][:4]
                    for tgt in targets:
                        z = imaging.text_zoom(im, tgt.get("box"))
                        if not z:
                            continue
                        sub, (ox, oy, sc) = z
                        try:
                            more = ocr.read_image(sub)
                        except Exception:
                            continue
                        for ln in more:
                            ln["pass"] = "zoom"
                            ln["box"] = _scale_box(ln.get("box"), 1.0 / sc, ox, oy)
                        ocr_lines += more
                        if more:
                            log(f"OCR[zoom:{str(tgt['text'])[:8]}] 补读 {len(more)} 行")
                except Exception as exc:
                    report["errors"].append(f"OCR: {exc}")
                    log(f"OCR 失败：{exc}", "warn")
        else:
            report["evidence"]["ocr_engine"] = "off"
        # 去重
        seen, uniq = set(), []
        for ln in ocr_lines:
            key = ln["text"].strip()
            if key and key not in seen:
                seen.add(key)
                uniq.append(ln)
        report["evidence"]["ocr"] = uniq[:120]
        log(f"OCR 去重后 {len(uniq)} 行")

        if cancelled():
            raise RuntimeError("已取消")

        # ---------------- 4. 反向搜图 ----------------
        rev = None
        engine = str(getattr(cfg, "reverse_engine", "baidu") or "baidu").strip().lower()
        if getattr(cfg, "reverse_all_out", False):
            engine = "all"       # 火力全开：设置里选的引擎让位，四家全上
        if tls_blocked and cfg.enable_reverse_search and engine != "none":
            # 证书拦的是「整条 HTTPS」，不是某一家。四家挨个试一遍＝再白等 2 分钟，
            # 而且四条报错说的是同一件事。
            report["tls_blocked"] = True
            log("HTTPS 已被拦截，四家识图一定也连不上，本次跳过反搜（只做本地取证）", "warn")
        if cfg.enable_reverse_search and engine != "none" and not tls_blocked:
            # 本地 OCR 模式下，前面没有走过模型，没人替我们发现证书被拦——
            # 花 2 秒握一次手，换掉的是「四家各等 90 秒、最后一条结论都没有」。
            _verdict, _why = netsafe.probe("graph.baidu.com")
            if _verdict == "tls":
                tls_blocked = True
                report["tls_blocked"] = True
                log("识图域名握手失败：" + netsafe.explain(_why), "warn")
                log(netsafe.capture_report("graph.baidu.com"), "warn")
                log("四家识图一定同样连不上，本次跳过反搜（只做本地取证）", "warn")
            elif _verdict == "down":
                log(f"识图域名连接不通（{_why.splitlines()[0][:80]}），仍按设置尝试，可能全部超时", "warn")
        if cfg.enable_reverse_search and engine != "none" and not tls_blocked:
            prog(35, f"反向搜图（{_ENGINE_LABEL.get(engine, '百度')}）")
            try:
                # 没在设置里指定浏览器就自己找：打包后开箱即用，别指望用户先点「设置」
                browser = cfg.chrome_path or detect_chrome()
                rev = revsearch.reverse_search(
                    image_path,
                    work / "rev",
                    engine=engine,
                    chrome_path=browser,
                    logger=log,
                    proxy=getattr(cfg, "proxy", "") or "",
                    cancel=cancelled,
                )
                report["evidence"]["reverse"] = {
                    "status": rev.get("status"),
                    "engine": rev.get("engine", ""),
                    "engines": rev.get("engines", []),
                    "attempts": rev.get("attempts", []),
                    "fallback_from": rev.get("fallback_from", ""),
                    "tags": rev.get("tags", []),
                    "sites": sorted({s["site"] for s in rev.get("similar", []) if s.get("site")}),
                    "similar_count": len(rev.get("similar", [])),
                    # 标题和结果页正文以前全被扔掉，只留了个"24 张"——
                    # 而"故宫太和殿"这七个字比两轮推理都硬
                    "titles": [s["title"] for s in rev.get("similar", []) if s.get("title")][:16],
                    # 结果页的三块要分开存：来源标题是独立票，语义标签只是 1 句猜测，
                    # 商品区是标签的回声（不能参与互证），混成一个字符串会得出相反结论
                    "sources": rev.get("sources", [])[:16],
                    "products": rev.get("products", [])[:8],
                    "page_excerpt": (rev.get("page_excerpt") or "")[:4000],
                    "screenshot": rev.get("screenshot", ""),
                    "error": rev.get("error", ""),
                }
                if rev.get("similar"):
                    from collections import Counter

                    tally = Counter(s["site"] for s in rev.get("similar", []) if s.get("site"))
                    src = "/".join(_ENGINE_LABEL.get(e, e) for e in rev.get("engines") or [])
                    log(f"{src or '反搜'} 相似图 {len(rev['similar'])} 张，来源："
                        + "、".join(f"{k}×{v}" for k, v in tally.most_common(6)))
                # 没成的那一家要说清楚为什么，否则「百度被验证码拦了」和
                # 「必应国内没有上传入口」在报告里长得一模一样，用户无从下手
                for att in rev.get("attempts") or []:
                    if att.get("status") != "ok":
                        log(f"{_ENGINE_LABEL.get(att.get('engine'), att.get('engine'))} 没成功"
                            f"（{att.get('status')}）：{att.get('error') or '无更多信息'}", "warn")
                # 四家全挂在证书上时，那四行讲的是同一件事：说一次「怎么办」就够了。
                # att["error"] 是 _err_text 压缩过的中文文案，不含 _TLS_MARKS 的英文词，
                # 判定必须优先走引擎按原始异常写下的 tls_blocked 字段。
                if any((att.get("tls_blocked") or netsafe.is_tls_error(att.get("error") or ""))
                       for att in rev.get("attempts") or []):
                    report["tls_blocked"] = True
                    log(netsafe.GUIDE, "warn")
                # 拼图
                if rev.get("_thumbs"):
                    sheet = imaging.contact_sheet(rev["_thumbs"], work / "rev" / "similar_sheet.jpg")
                    if sheet is not None:
                        report["evidence"]["similar_sheet"] = str(sheet)
                        log(f"相似图拼图：{sheet.name}")
            except Exception as exc:
                report["errors"].append(f"反向搜图: {exc}")
                log(f"反向搜图失败：{exc}", "warn")

        if cancelled():
            raise RuntimeError("已取消")

        # ---------------- 5. 视觉模型（可选） ----------------
        # 读字那一步已经顺带描述了场景，这里不再把同一张图发第二遍；
        # 只有用户另外配了专用视觉模型、而读字没走它时，才补一次结构化观察。
        vision_obs = report["llm"].get("vision_scene") or None
        if llm.vision_enabled and not vision_obs:
            prog(45, "视觉模型读图")
            try:
                keep = [image_path] + [Path(c["path"]) for c in crops[:3]]
                vision_obs = llm.describe_images(keep, VISION_PROMPT, cancel=cancelled)
                report["llm"]["vision"] = vision_obs
                log("视觉模型已读图", "ok")
            except LLMCancelled:
                raise RuntimeError("已取消")
            except Exception as exc:
                report["errors"].append(f"视觉模型: {exc}")
                log(f"视觉模型失败，退回纯文本：{exc}", "warn")
        elif vision_obs:
            log("场景描述已随模型读字一并拿到，跳过第二次读图")

        # ---------------- 6. 本地查表（不依赖 LLM，离线也能给出硬线索） ----------------
        prog(52, "离线查表")
        local_text = " ".join(ln["text"] for ln in uniq)
        if vision_obs:
            local_text += " " + json.dumps(vision_obs, ensure_ascii=False)
        title_text = _title_text(report)
        lookups = _compute_lookups(local_text, title_text)
        report["evidence"]["lookups"] = lookups
        _log_lookups(log, lookups)

        # ---------------- 7. DeepSeek 第一轮 ----------------
        evidence_text = _evidence_text(report, vision_obs)
        (work / "evidence.txt").write_text(evidence_text, encoding="utf-8")

        if not cfg.ready:
            log("没有配置 API Key，只输出本地取证结果", "warn")
            report["final"] = _local_only_fallback(report, session, im, reason=None)
            _attach_address(report, session, log, cancelled)
            prog(100, "完成（仅本地取证）")
            _save(work, report)
            return report

        prog(58, "DeepSeek 分析线索")
        try:
            raw1 = llm.chat_json(SYSTEM_CLUES, evidence_text, max_tokens=3000, cancel=cancelled)
            round1 = _as_dict(raw1)
            if not round1:
                raise LLMError(f"第一轮返回的不是对象：{str(raw1)[:200]}")
            report["llm"]["round1"] = round1
            log(f"抽出 {len(_as_list(round1.get('clues')))} 条线索、{len(_as_list(round1.get('candidates')))} 个候选", "ok")
        except LLMCancelled:
            raise RuntimeError("已取消")
        except Exception as exc:  # 含 LLMError 与任何解析/结构异常，一律降级到本地结论
            report["errors"].append(f"LLM 第一轮: {exc}")
            log(f"DeepSeek 调用失败：{exc}", "error")
            report["final"] = _local_only_fallback(report, session, im, reason=str(exc))
            _attach_address(report, session, log, cancelled)
            prog(100, "完成（LLM 失败）")
            _save(work, report)
            return report

        if cancelled():
            raise RuntimeError("已取消")

        # ---------------- 8. 查表复核（并入 LLM 线索文本） ----------------
        prog(68, "查表复核")
        clue_texts = " ".join(str(_as_dict(c).get("text", "")) for c in _as_list(round1.get("clues")))
        merged_text = local_text + " " + clue_texts
        lookups = _compute_lookups(merged_text, title_text)
        # text_coords 只认第 6 步那份——那是从画面文字（OCR / 模型读图）里抽出来的。
        # 这一轮的文本里混着模型自己写的线索，模型要是顺口来一句"北纬 40 东经 118"，
        # 就会被当成相机水印坐标、挂上 0.9 的置信度去覆盖真正的结论。
        prev_tc = (report["evidence"].get("lookups") or {}).get("text_coords")
        if prev_tc:
            lookups["text_coords"] = prev_tc
        # 模型的 country.name 可能是 {"zh": "中国"}、数字或 null——先转 str 再查表，
        # 不收口就是 AttributeError 直接冒到外层，整轮以"流程异常"收场而不是降级。
        country_name = str(_as_dict(round1.get("country")).get("name") or "")
        lookups["driving_side"] = tables().driving_side(country_name)
        report["evidence"]["lookups"] = lookups
        _log_lookups(log, lookups)

        # ---------------- 8. 地理编码 ----------------
        prog(78, "候选地点转坐标")
        cands = []
        geo_down = False
        # 反搜标题里抽出的短地名，往往比模型连写的候选名更好查
        place_hints = [p["name"] for p in (lookups.get("places") or [])][:5]
        for c in _as_list(round1.get("candidates"))[:6]:
            c = _as_dict(c)
            name = str(c.get("name", "")).strip()
            if not name:
                continue
            hits, used = geoctx.geocode_best(name, place_hints, session)
            hit = hits[0] if hits else None
            src = {"amap": "高德", "baidu": "百度", "photon": "OSM"}.get(hit.get("provider", ""), "") if hit else ""
            rev_ev = report["evidence"].get("reverse") or {}
            cands.append(
                {
                    "name": name,
                    "level": c.get("level", "city"),
                    "reason": c.get("reason", ""),
                    "confidence": c.get("confidence", 0.0),
                    "lat": hit["lat"] if hit else None,
                    "lon": hit["lon"] if hit else None,
                    "geocode_name": (f"{hit.get('name')} / {hit.get('state', '')} / {hit.get('city', '')} / {hit.get('country', '')}".strip(" /") if hit else ""),
                    "geocode_via": used if hit and used != name else "",
                    "geocode_from": hit.get("provider", "") if hit else "",
                    "geocode_note": (f"{src} {hit.get('level') or hit.get('osm_type') or ''}".strip() if hit else ""),
                    # 独立来源标题的支持票数，以及"只有语义标签撑腰"的死亡flag
                    "title_support": _support(name, rev_ev),
                    "tag_only": _tag_only(name, rev_ev),
                }
            )
            if hit:
                via = f"（按「{used}」查到）" if used and used != name else ""
                log(f"地理编码 {name} → {hit['lat']:.5f}, {hit['lon']:.5f}{via}" + (f" [{src}]" if src else ""))
                if cands[-1]["tag_only"]:
                    log(f"「{name}」只有识图标签支持，来源标题零票，已标记待核", "warn")
            elif not geoctx.alive() and not geo_down:
                geo_down = True
                log("地理编码服务全部连不上，这一轮给不出坐标", "warn")
            else:
                log(f"地理编码失败：{name}", "warn")
        # （带 GPS 的照片早在第 1 步就直接定案返回了，能走到这里的必然没有 GPS；
        # 旧版这里还有一段"GPS 直接压过一切"的插入逻辑，已是不可达代码，已删。）
        report["llm"]["candidates"] = cands

        if cancelled():
            raise RuntimeError("已取消")

        # ---------------- 8.5 候选回验（整条链路里唯一会回头验证的一步） ----------------
        ver = {"enabled": False, "skipped": "没有候选"}
        if cands:
            prog(84, "卫星图回验")
            try:
                ver = verify.verify(
                    cands,
                    im,
                    work,
                    runs_root.parent / "tiles",
                    session,
                    llm,
                    log,
                    cancel=cancelled,
                    limit=3,
                )
            except Exception as exc:  # 回验只是加分项，绝不能拖垮主流程
                ver = {"enabled": False, "skipped": f"回验异常：{exc}"}
                report["errors"].append(f"卫星回验: {exc}")
            if ver.get("skipped"):
                log(f"跳过卫星回验：{ver['skipped']}", "warn")
        report["verify"] = ver
        if cancelled():
            raise RuntimeError("已取消")

        # ---------------- 9. DeepSeek 第二轮（终判） ----------------
        prog(88, "DeepSeek 终判")
        judge_input = json.dumps(
            {
                "线索": _as_list(round1.get("clues")),
                "语言": _as_dict(round1.get("language")),
                "国家判断": _as_dict(round1.get("country")),
                "查表校验": lookups,
                "候选与坐标": cands,
                "卫星图回验": verify.summary(ver),
                "还缺的信息": _as_list(round1.get("missing")),
            },
            ensure_ascii=False,
            indent=1,
        )
        try:
            final = llm.chat_json(SYSTEM_JUDGE, judge_input, max_tokens=2600, cancel=cancelled)
            if not isinstance(final, dict):
                raise LLMError("终判返回的不是对象")
            # round2 要留"模型原话"：9.5x 会在 final 上原地改写（coord_source /
            # promoted_from / 删句），不拷贝的话报告里的模型输出就被事后篡改了。
            report["llm"]["round2"] = copy.deepcopy(final)
        except LLMCancelled:
            raise RuntimeError("已取消")
        except Exception as exc:
            report["errors"].append(f"LLM 第二轮: {exc}")
            log(f"终判失败，用第一轮结果：{exc}", "warn")
            best = cands[0] if cands else {"name": "", "lat": None, "lon": None, "level": "country", "confidence": 0.2}
            final = {"final": dict(best), "explanation": "（终判调用失败，展示第一轮候选）"}

        report["final"] = final

        # ---------------- 9.5 坐标回填（LLM 经常只给地名不给坐标） ----------------
        tc_ev = (report["evidence"].get("lookups") or {}).get("text_coords")
        f = final.get("final")
        if not isinstance(f, dict):  # 模型可能给 "final": null
            f = {}
            final["final"] = f
        # 模型把坐标写成字符串（"39.9"）是常事。下面要拿它做减法、算 haversine，
        # 不在这里收口，收尾阶段就 TypeError，前面算好的 OCR / 反搜 / 查表全部作废。
        for _k in ("lat", "lon"):
            if f.get(_k) is not None:
                f[_k] = _num(f.get(_k))
        if f.get("lat") is None or f.get("lon") is None:
            name = str(f.get("name") or "")
            hit = None
            # 先按名字找最贴近的候选；名字对得上但省市明确对不上的也要拒。
            for c in cands:
                if c.get("lat") is None:
                    continue
                cn = str(c.get("name") or "")
                if cn and name and (cn in name or name in cn) and not _admin_conflict(name, c):
                    hit = c
                    break
            # 再退到"第一个和结论像同一个地方的有坐标候选"——但如果结论只到国家/省，
            # 这一步必须跳过。现场：结论「中国（城市无法确定）」，却把被回验否掉的
            # 「中国大陆南极村」的坐标塞进 final，界面于是显示「徐闻县角尾乡沙土村」——
            # 一个连模型自己都说"该坐标不代表拍摄地"的门牌号。
            # 另一现场：结论「青岛市」（模型漏写 level），旧兜底无条件取第一个有坐标
            # 候选，把「徐闻县角尾乡沙土村」的坐标塞进来——所以兜底也必须过 _same_place，
            # 对不上宁可不回填。
            if hit is None and str(f.get("level") or "") not in ("country", "region"):
                hit = next((c for c in cands
                            if c.get("lat") is not None and _same_place(name, c)), None)
                if hit is None and cands:
                    log(f"结论「{name}」和所有候选都对不上同一个地方，不回填坐标（宁缺毋错）", "warn")
            if hit is None and str(f.get("level") or "") in ("country", "region"):
                log("结论只到省级，不给具体坐标（候选坐标属于另一处地方）", "info")
            if hit:
                f["lat"], f["lon"] = hit["lat"], hit["lon"]
                src = {"amap": "高德", "baidu": "百度", "photon": "OSM"}.get(hit.get("geocode_from", ""), "")
                f["coord_source"] = (
                    f"地理编码自候选「{hit.get('name')}」"
                    + (f"（{hit.get('geocode_name')}）" if hit.get("geocode_name") else "")
                    + (f" [{src}]" if src else "")
                )
        else:
            # 模型自己抄了候选坐标。标出来源，不然报告里看不出这个点是怎么来的。
            hit = next((c for c in cands if c.get("lat") is not None
                        and abs(c["lat"] - f["lat"]) < 1e-5 and abs(c["lon"] - f["lon"]) < 1e-5), None)
            if hit:
                src = {"amap": "高德", "baidu": "百度", "photon": "OSM"}.get(hit.get("geocode_from", ""), "")
                f["coord_source"] = f"取自候选「{hit.get('name')}」" + (f" [{src}]" if src else "")
            elif tc_ev and geoctx.haversine_m(float(f["lat"]), float(f["lon"]),
                                              tc_ev["lat"], tc_ev["lon"]) < 200:
                # 模型把水印上的坐标抄下来了：报告里得能看出这个点不是它"推"出来的
                f["coord_source"] = f"图上印着「{tc_ev.get('raw')}」"
            else:
                # 模型自己给了坐标，却跟候选表、GPS、水印坐标都对不上——那就是它"推"出来的。
                # 以前这里写的是"所有候选都没有坐标，无法出坐标"，可界面上明明显示着经纬度，
                # 说明和结论自相矛盾；来源也得让用户看得见。
                f["coord_source"] = "模型推断（与候选地名对不上，仅供参照）"
                log(f"坐标来自模型推断（不在候选表里）：{f['lat']:.5f}, {f['lon']:.5f}", "warn")

        # ---------------- 9.52 只到国家/省时，改成"在哪个省"这种粗答案 ----------------
        _apply_coarse(report, final, f, log, session)

        # ---------------- 9.55 结论太粗就换更具体的点 ----------------
        # 模型守规矩时会保守地只报"南京市"，可这个工具的用处就是指出照片具体在哪。
        prom = _prefer_specific(f, cands)
        if prom:
            old = {
                "name": f.get("name"), "lat": f.get("lat"), "lon": f.get("lon"),
                "level": f.get("level"), "confidence": f.get("confidence"),
                "reason": "原先的行政区级结论（范围太粗，只作参考）",
            }
            log(f"首选只到{_LV_CN.get(str(f.get('level')), '行政区')}级（{f.get('name')}），"
                f"改用同一范围内的具体地点「{prom['name']}」"
                f"（{float(prom.get('confidence') or 0) * 100:.0f}%）")
            f.update({
                "name": prom["name"], "lat": prom["lat"], "lon": prom["lon"],
                "level": prom["level"], "confidence": prom["confidence"],
                "coord_source": f"取自候选「{prom['name']}」" + (
                    f"（{prom['geocode_note']}）" if prom.get("geocode_note") else ""),
                "promoted_from": f"{old['name']}（{_LV_CN.get(str(old['level']), '行政区')}级）",
            })
            # 原来那条正是被选中的那个，留两份会让报告自相矛盾
            keep = [a for a in (final.get("alternatives") or [])
                    if not (isinstance(a, dict) and re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "",
                                                           str(a.get("name") or "")) ==
                            re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", str(prom["name"])))]
            final["alternatives"] = [old] + keep
            # 说明必须放在最前面：模型原话里常有一句"结论只到城市级"，
            # 追加在末尾会出现"标题写着景枫中心、正文说只到南京"的自相矛盾。
            head_note = (f"（结论由{_LV_CN.get(str(old['level']) or '', '行政区')}级的「{old['name']}」"
                         f"细化为「{prom['name']}」——市名对定位没有帮助，"
                         f"同一范围内已有更具体的点。）\n\n")
            # 光在前面加一句还不够：模型不会知道自己被改判了，正文里往往正写着
            # "因此将海军博物馆列为备选而非主答案""具体点位无法确认"——留着就是打自己的脸。
            # 这些**关于旧结论**的断言在细化后一律作废，直接删句。
            final["explanation"] = head_note + _scrub_stale_claims(final.get("explanation"))
            report["promoted_from"] = old

        # ---------------- 9.58 水印坐标交叉校验 ----------------
        if tc_ev:
            _apply_text_coords(f, final, tc_ev, log)

        # ---------------- 9.6 多答案排序（可信度从高到低，最多 5 个） ----------------
        report["ranked"] = _merge_places(final, cands, ver)
        report["ranked_certain"] = _is_certain(report["ranked"])
        if report["ranked_certain"]:
            report["ranked"] = report["ranked"][:1]     # 有把握就只报一个，别用备选干扰
        if len(report["ranked"]) > 1:
            log("候选排序：" + " > ".join(
                f"{r['name']}({r['confidence'] * 100:.0f}%)" for r in report["ranked"]))

        # ---------------- 9.7 详细地址（坐标 → 国家/省/市/区/街道/门牌） ----------------
        # 经纬度对人不直观，"大雁塔"三个字也太粗；把坐标反查成一条完整地址链，
        # 结论旁边就能直接读到"中国 陕西省 西安市 雁塔区 大雁塔街道 慈恩路1号"。
        if cancelled():
            raise RuntimeError("已取消")
        _attach_address(report, session, log, cancelled)

        # ---------------- 10. 证据地图 ----------------
        _evidence_map(report, f, session, work, runs_root, log, prog, cancelled)

        prog(100, "完成")
        report["finished"] = datetime.now().isoformat(timespec="seconds")
        _save(work, report)
        return report

    except Exception as exc:
        if str(exc) == "已取消":
            log("已取消", "warn")
            report["cancelled"] = True
        else:
            log(f"流程异常：{exc}", "error")
            report["errors"].append(traceback.format_exc())
        if work is not None:      # setup 阶段就挂了的话没有运行目录可落盘
            _save(work, report)
        return report
    finally:
        session.close()






def _admin_conflict(q_name: str, c: dict) -> bool:
    """结论与候选的省市行政区明确对不上：两边都抠得出行政区、交集却为空。

    成都的「人民南路」和南京的「人民南路」字面完全一样，光比名字分不开。
    """
    qk = geoctx._admin_keys(str(q_name or ""))
    ck = geoctx._admin_keys(f"{c.get('name') or ''} {c.get('geocode_name') or ''}")
    return bool(qk and ck and not (qk & ck))


def _same_place(q_name: str, c: dict) -> bool:
    """坐标回填前的最后一道闸：候选和结论得"像同一个地方"。

    名字归一后互相包含（"青岛市" ↔ "青岛站"），或省市行政区键有交集，才算同一个地方；
    行政区明确冲突、或两头都什么都抠不出来的，一律拒绝——宁可不给坐标，不错给坐标。
    这是 9.52「结论 A 城、地址 B 村」事故的收尾闸。
    """
    if _admin_conflict(q_name, c):
        return False
    q = geoctx._norm(str(q_name or ""))
    cn = geoctx._norm(str(c.get("name") or ""))
    if not q or not cn:
        return False
    qs, cs = geoctx._stem(q), geoctx._stem(cn)
    if (qs and (qs in cs or cs in qs)) or (q in cn or cn in q):
        return True
    qk = geoctx._admin_keys(str(q_name or ""))
    ck = geoctx._admin_keys(f"{c.get('name') or ''} {c.get('geocode_name') or ''}")
    return bool(qk and ck and bool(qk & ck))


def _scale_box(box, k: float, dx: float = 0.0, dy: float = 0.0) -> list | None:
    """把 OCR 框从"处理后的图"换算回原图坐标。

    OCR 在放大图/裁切图上跑，box 是那个坐标系里的值。不换算回来，
    "这行字在画面顶部还是铺满全图"就没法判断。
    """
    if not box or len(box) != 4:
        return None
    try:
        x0, y0, x1, y1 = (float(v) for v in box)
    except Exception:
        return None
    return [x0 * k + dx, y0 * k + dy, x1 * k + dx, y1 * k + dy]


def _needs_zoom(ln: dict) -> bool:
    """判断一行 OCR 结果值不值得放大重读。

    典型症状：远处的招牌只吐出一串拉丁碎片（GFENG / THLON / MI）。
    这些几乎都是"中文招牌 + 英文副标题"的楼体字，放大后常能补出中文全名。
    """
    t = str(ln.get("text") or "").strip()
    if len(t) < 2:
        return False
    latin = all(ch.isascii() and (ch.isalnum() or ch in " ·.-'&") for ch in t)
    if latin:
        # 三字母以上才算"招牌的英文副标题"；"MI" 这种两字母多半是品牌 logo
        return 3 <= len(t) <= 12
    # 只剩两个字的中文行，常是被切断的招牌（"…中心"、"…大厦"）
    return len(t) == 2 and float(ln.get("conf") or 0) < 0.9


def _title_text(report: dict) -> str:
    """反搜结果里"人写的"那部分文字：相似图标题、图片来源区标题。

    这些是自然语言描述（"故宫太和殿 - 马蜂窝"），比 OCR 碎片干净得多，
    抽地名要优先在它们身上做。

    **不收语义标签，也不收相关商品**：标签是分类器的一句猜测，商品是标签的回声。
    把商品标题算进"疑似地名"里，会凭空抽出一个跟照片无关的地名（现场案例：
    标签猜"百色起义纪念碑"，商品区就冒出"天坛公园+中国国家博物馆手机智能讲解"，
    抽表结果里凭空多出两个北京地名）。
    """
    rev = (report.get("evidence") or {}).get("reverse") or {}
    parts = list(rev.get("titles") or [])
    parts += [str(s.get("title", "")) for s in (rev.get("sources") or []) if isinstance(s, dict)]
    return "\n".join(str(p) for p in parts if p)




def _evidence_text(report: dict, vision_obs: dict | None) -> str:
    ev = report["evidence"]
    lines = ["# 照片取证结果", ""]
    ex = ev.get("exif", {})
    lines.append("## EXIF")
    if ex.get("size"):
        lines.append(f"- 尺寸: {ex['size'][0]}×{ex['size'][1]}")
    if ex.get("has_exif"):
        for k in ("camera", "shot", "make", "model", "datetime", "datetime_original",
                  "software", "lens", "focal_length"):
            if ex.get(k):
                lines.append(f"- {k}: {ex[k]}")
        if ex.get("gps"):
            lines.append(f"- GPS: {ex['gps']['lat']}, {ex['gps']['lon']}")
        if ex.get("altitude_m") is not None:
            lines.append(f"- 海拔: {ex['altitude_m']} m")
        if ex.get("heading_deg") is not None:
            lines.append(f"- 朝向: {ex['heading_deg']}°")
    else:
        lines.append("- 无 EXIF（转发图/截图/被抹除）")
    lines.append("")

    # 离线查表是本地唯一的确定性证据，必须让第一轮也看到（以前只算不给）
    lk = ev.get("lookups") or {}
    if lk.get("text_coords"):
        tc = lk["text_coords"]
        lines.append("## 图上直接印着的坐标（最高优先级）")
        lines.append(f"- 「{tc.get('raw')}」→ 北纬 {tc['lat']}, 东经 {tc['lon']}")
        lines.append("（相机水印写进画面的拍摄点，等同于拍照时的位置；"
                     "与 EXIF GPS 冲突时以 EXIF 为准）")
        lines.append("")
    if lk.get("plates") or lk.get("area_codes") or lk.get("calling_codes") or lk.get("places"):
        lines.append("## 离线查表（确定性高，优先采信）")
        for p in lk.get("plates") or []:
            where = p.get("admin1", "")
            if p.get("admin2"):
                where += f"/{p['admin2']}"
            note = f"（{p['note']}）" if p.get("note") else ""
            lines.append(f"- 车牌 {p.get('plate')} → {where}，强度 {p.get('strength')}{note}")
        for a in lk.get("area_codes") or []:
            lines.append(f"- 固话区号 {a.get('area_code')} → {a.get('admin1', '')}")
        for c in lk.get("calling_codes") or []:
            lines.append(f"- 国际区号 {c.get('calling_code')} → {c.get('country', '')}")
        if lk.get("places"):
            lines.append(
                "- 疑似地名（正则从标题/正文里抽的，可能误命中，需自行判断）: "
                + "、".join(f"{p['name']}({p['kind']})" for p in lk["places"])
            )
        lines.append("")

    if vision_obs:
        scene_only = (report.get("llm") or {}).get("vision_scene")
        src = "随读字一并给出" if scene_only and vision_obs is scene_only else "视觉模型"
        lines.append(f"## 画面观察（{src}，可信度较高）")
        lines.append(json.dumps(vision_obs, ensure_ascii=False, indent=1))
        lines.append("")

    if ev.get("ocr_engine") == "model":
        lines.append(f"## 图上文字（{ev.get('ocr_model') or '多模态模型'} 直接读图抄下来的）")
    else:
        lines.append("## OCR 文字（图上读到的）")
    ocr_lines = ev.get("ocr", [])
    if ocr_lines:
        lines.append("（@后是这行字在画面里的位置：横排长条≈路牌/门头，最可信；"
                     "全图水印≈转发水印，不是实景内容；顶部/底部/左侧/右侧=画幅边缘的小字）")
        size = ex.get("size") or [0, 0]
        for ln in ocr_lines[:100]:
            # 位置标签让模型能区分"路牌上的一行字"和"整张图压上去的水印"
            where = imaging.text_placement(ln.get("box"), size) if ln.get("box") else ""
            tag = f"@{where}" if where else ""
            lines.append(f"- [{ln.get('conf', 0):.2f}|{ln.get('pass','')}{tag}] {ln['text']}")
    else:
        lines.append("- 没有读到文字")
    lines.append("")

    rev = ev.get("reverse") or {}
    if rev:
        sources = [s for s in (rev.get("sources") or []) if isinstance(s, dict)]
        engs = [_ENGINE_LABEL.get(e, str(e)) for e in (rev.get("engines") or [])]
        title = "反搜（" + ("/".join(engs) if engs else "百度识图") + "）"
        if rev.get("fallback_from"):
            title += f" —— 由{_ENGINE_LABEL.get(rev['fallback_from'], rev['fallback_from'])}退回"
        lines.append(f"## {title}")
        lines.append(f"- 状态: {rev.get('status')}")
        for att in rev.get("attempts") or []:
            if att.get("status") != "ok":
                lines.append(f"- {_ENGINE_LABEL.get(att.get('engine'), att.get('engine'))}"
                             f" 未成功（{att.get('status')}）: {att.get('error') or '无更多信息'}")
        if rev.get("tags"):
            lines.append("- 引擎语义标签（**只算 1 票**：这是分类器的一句猜测「图中可能是…」，"
                         f"对地标类经常猜错）: {'; '.join(rev['tags'][:6])}")
        if rev.get("similar_count"):
            lines.append(f"- 相似图数量: {rev['similar_count']}")
            if rev.get("sites"):
                lines.append(f"- 来源站点: {', '.join(rev['sites'][:15])}")
        if sources or rev.get("titles"):
            lines.append("- 图片来源标题（**每张相似图各自出处页的标题，一条一票，彼此独立**）:")
            for s in sources[:12]:
                site = f" —— {s['site']}" if s.get("site") else ""
                lines.append(f"  · {s['title']}{site}")
            for t in [x for x in (rev.get("titles") or []) if x][:8]:
                if not any(t in s.get("title", "") for s in sources):
                    lines.append(f"  · {t}")
            votes = _source_votes(sources or [{"title": t} for t in rev.get("titles") or []])
            if votes:
                lines.append("- 标题里的地名票数: " + "、".join(f"{k}×{v}" for k, v in votes))
        if rev.get("products"):
            lines.append(f"- 已排除：相关商品 {len(rev['products'])} 条。这些是百度拿上面的"
                         "语义标签去搜来的广告结果，属于标签的回声，**不是独立证据，不得用于互证**。")
        if rev.get("error"):
            lines.append(f"- 错误: {rev.get('error')}")
        lines.append("")
    return "\n".join(lines)


# 抽出来的名字光秃秃只剩这半边时，说明正则把头一个字丢了，这种"票"没有区分力
_BARE_SUFFIX = {"博物馆", "纪念馆", "纪念碑", "公园", "广场", "大街", "车站", "机场", "古镇", "古城"}


def _source_votes(sources: list[dict], top: int = 6) -> list[tuple[str, int]]:
    """数一数来源标题里哪些地名重复出现。

    同一地标被 3 个不同站点各自的标题写出来，跟"一个分类器猜了一次"完全不是一回事。
    把票数直接摆到证据里，比让模型自己去数一遍可靠。

    不能直接 Counter：正则没有词边界，同一个地标在不同标题里被切成长短不一的形态——
    "海军博物馆" / "之海军博物馆" / "民解放军海军博物馆" 是同一个地方。
    先按"短名被长名包含"归并到短名，再计数，否则票永远散成 1。
    """
    tb = tables()
    names: list[str] = []
    for s in sources:
        names += [p["name"] for p in tb.place_lookup(str(s.get("title", "")))]
    counts: dict[str, int] = {}
    for n in names:
        key = n
        for m in names:
            if len(m) < len(key) and m in key:
                key = m
        if key in _BARE_SUFFIX:
            continue
        counts[key] = counts.get(key, 0) + 1
    return sorted(((k, v) for k, v in counts.items() if v >= 2), key=lambda x: -x[1])[:top]


def _compute_lookups(text: str, title_text: str = "") -> dict:
    """离线查表：车牌 / 固话区号 / 国际区号 / 疑似地名。"""
    tb = tables()
    # 地名优先在"人写的标题"上抽，那比 OCR 碎片干净；不够再拿全文补
    places = tb.place_lookup(title_text) if title_text else []
    have = {p["name"] for p in places}
    if len(places) < 3:
        places += [p for p in tb.place_lookup(text) if p["name"] not in have]
    return {
        "plates": tb.plate_lookup(text),
        "area_codes": tb.area_code_lookup(text),
        "calling_codes": tb.calling_code_lookup(text),
        "places": places[:10],
        # 相机水印常把拍摄坐标直接印在图上，正则就能读出来，不必等模型
        "text_coords": coords.from_text(text),
    }


def _log_lookups(log, lookups: dict) -> None:
    tc = lookups.get("text_coords")
    if tc:
        log(f"图上印着坐标「{tc.get('raw')}」→ {coords.fmt(tc['lat'], tc['lon'])}", "ok")
    if lookups.get("plates"):
        def _where(p):
            return (p.get("admin1", "") + (f"/{p['admin2']}" if p.get("admin2") else ""))
        log("车牌命中：" + "、".join(f"{p['plate']}→{_where(p)}({p['strength']})" for p in lookups["plates"]), "ok")
    if lookups.get("area_codes"):
        log("区号命中：" + "、".join(f"{a['area_code']}→{a['admin1']}" for a in lookups["area_codes"]), "ok")
    if lookups.get("calling_codes"):
        log("国际区号：" + "、".join(f"{c['calling_code']}→{c['country']}" for c in lookups["calling_codes"]), "ok")
    if lookups.get("places"):
        log("疑似地名：" + "、".join(p["name"] for p in lookups["places"][:8]))


def _apply_text_coords(f: dict, final: dict, tc: dict, log) -> bool:
    """画面上印着的坐标 vs 模型结论：差得远就以水印为准。

    相机水印是"照片自己写下来的位置"，比模型推出来的可靠得多；
    但只为一两百米的差别去覆盖模型的细粒度结论没有意义，所以设 10km 门槛。
    """
    if not tc:
        return False
    have = f.get("lat") is not None and f.get("lon") is not None
    gap = None
    if have:
        try:
            gap = geoctx.haversine_m(float(f["lat"]), float(f["lon"]), tc["lat"], tc["lon"])
        except (TypeError, ValueError):
            have = False
    if have and gap is not None and gap <= 10000:
        return False

    if have:
        log(f"结论「{f.get('name')}」离画面印的坐标 {gap / 1000:.0f} km，改以水印为准", "warn")
        # 模型可能返回 "alternatives": null，setdefault 拿到的仍是 None，一个 .insert 就崩
        alts = final.get("alternatives")
        if not isinstance(alts, list):
            alts = []
            final["alternatives"] = alts
        alts.insert(0, {
            "name": f.get("name"), "lat": f.get("lat"), "lon": f.get("lon"),
            "level": f.get("level"), "confidence": f.get("confidence"),
            "reason": "模型给出的结论（与水印坐标相差过远，仅作参考）",
        })
    else:
        log(f"模型没给坐标，但画面印着 {coords.fmt(tc['lat'], tc['lon'])}", "ok")
    # 行政区名依然成立（坐标从县城挪到了 10km 外的景区，还是迁西县），
    # 但如果是"某栋楼/某条街"这种点级结论，挪了坐标名字就不对了，只能退成"水印坐标"
    keep_name = (str(f.get("name") or "").strip()
                 if str(f.get("level")) in ("country", "region", "city", "district") else "")
    f.update({
        "name": keep_name or "画面水印坐标",
        "level": f.get("level") if keep_name else "building",
        "lat": tc["lat"], "lon": tc["lon"],
        "confidence": max(0.85, _num(f.get("confidence"), 0.0) or 0.0),
        "coord_source": f"图上印着「{tc.get('raw')}」",
    })
    final["explanation"] = (
        f"（坐标取自画面上印着的「{tc.get('raw')}」——相机水印写的就是拍摄点。）\n\n"
        + str(final.get("explanation") or "").strip())
    return True


def _attach_address(report: dict, session, log, cancelled=None) -> None:
    """给结论和每个备选配一条完整地址链（国家→省→市→区→街道→门牌→建筑名）。

    经纬度只有机器看得懂，地名又太粗，所以坐标定下来之后再反查一次地址。
    取不到不算错误：没配高德/百度 Key 时走 OSM，OSM 也断就干脆不显示。
    """
    doc = report.get("final") or {}
    final = doc.get("final") if isinstance(doc, dict) else None
    targets: list[dict] = []
    if isinstance(final, dict) and final.get("lat") is not None and final.get("lon") is not None:
        targets.append(final)
    for it in report.get("ranked") or []:
        if not isinstance(it, dict):
            continue
        if it.get("lat") is not None and it.get("lon") is not None:
            targets.append(it)
    if not targets:
        return

    memo: dict[tuple, dict | None] = {}
    for t in targets[:6]:            # 结论 + 最多 5 个备选，别为了地址多打十几次接口
        if cancelled and cancelled():
            return
        if t.get("coarse"):
            # 粗结论的坐标只是省中心示意点：拿它去反查会得到"某某区某某路"，
            # 那正是用户要我们别说的话。地址在 9.52 里按省名拼好了。
            continue
        try:
            k = (round(float(t["lat"]), 4), round(float(t["lon"]), 4))
        except (TypeError, ValueError):
            continue
        if k not in memo:
            try:
                memo[k] = geoctx.reverse(float(t["lat"]), float(t["lon"]), session)
            except Exception as exc:
                memo[k] = None
                report["errors"].append(f"逆地理编码: {exc}")
        t["address"] = memo[k]

    a = targets[0].get("address") or {}
    if not a:
        log("详细地址：没查到（地图接口不可用，只留经纬度）", "warn")
        return
    line = " ".join(a.get("chain") or [])
    src = {"amap": "高德", "baidu": "百度", "photon": "OSM"}.get(a.get("source", ""), a.get("source", ""))
    if a.get("coarse"):
        # 粗结论的地址是按省名拼的，不是反查来的，别写"某某反查"
        src = ""
        log(f"大致范围：{line}（只到{'省' if a.get('province') else '国别'}）", "ok")
    else:
        src = f"（{src}反查）" if src else ""
        log(f"详细地址：{line}{src}", "ok")
    if a.get("source") == "photon":
        # OSM 数据里门牌覆盖率很低，说清楚"为什么只有到街道"，
        # 不然用户会以为程序漏查了。
        log("详细地址来自 OSM（没有门牌号）；设置里填一个高德 Key 能细到门牌与建筑名", "info")
    report["address"] = a
    chain = doc.setdefault("evidence_chain", [])
    if isinstance(chain, list):
        item = (f"大致范围（只到省级，不是门牌）：{line}" if a.get("coarse")
                else f"详细地址{src}：{line}")
        if item not in chain:
            chain.insert(0, item)




def _save(work: Path, report: dict) -> None:
    clean = json.loads(json.dumps(report, ensure_ascii=False, default=str))
    (work / "report.json").write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
