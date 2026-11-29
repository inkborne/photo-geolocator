"""候选回验：把候选点位的卫星图抓下来，和照片并排摆给视觉模型看。

这是整条流水线里唯一会"回头看"的一步。

前面所有环节都在往前推：取证 → 抽线索 → 猜候选 → 地理编码。猜完就结束了，
从来没人验证过"这个城市到底长不长得像照片里的地方"。

人类定位照片的核心动作恰恰是回验：猜是某地，然后调出那里的卫星图，
比对山脊走向、河道弯曲、路网是棋盘还是放射状。视角不同（地面 vs 正俯视），
但地形、水系、路网拓扑、植被密度这些特征跨视角是稳定的。

拿不到视觉模型时这一步干净跳过，不影响主流程。
"""
from __future__ import annotations

from pathlib import Path

from . import imaging, ocrvision
from .llm import LLMCancelled

# 行政区级的"候选"是辖区中心点，z16 的卫星图上就是一片随便的街区，
# 拿它跟照片比只会得到 0.1 这种噪声分，还会被写成"路网矛盾"去压结论。
_ADMIN_LV = {"country", "region", "city", "district"}

VERIFY_PROMPT = """你在做卫星图比对。第一格是待定位的地面照片，后面几格是候选地点的卫星影像（垂直俯视）。

视角不同：照片是从地面拍的，卫星图是从天上拍的。不要因为"对不上"就轻易否定，
也不要因为"看着差不多"就给高分。只比较那些**跨视角仍然稳定**的特征：

- 地形：平地 / 丘陵 / 山地；山脊走向、坡度陡缓
- 水体：有没有河、湖、海；岸线是直是弯，跨越方向
- 路网：棋盘格 / 放射状 / 沿山绕；主干道走向、交叉口形状
- 植被：茂密林地 / 草地 / 农田 / 荒漠 / 城市行道树
- 建成区：密集中心区 / 稀疏郊区 / 村落 / 完全无人区
- 特殊地物：机场跑道、港口码头、大型厂区、体育场、水库大坝

评分 score 取 0~1：
- 0.8~1.0：多个稳定特征明确吻合
- 0.5~0.7：不矛盾，但证据不足
- 0.2~0.4：某个特征对不上（比如照片是山区，候选是平原）
- 0~0.2：明显矛盾

硬规则：
1. 必须写 match（吻合在哪）和 mismatch（矛盾在哪），各一句，不许空着。
2. 照片如果是室内、人物特写、纯夜景、纯天空，或画面除了建筑立面就是地面近景——
   没有任何跨视角可比的地理背景，score 必须**正好 0.5**，并在 mismatch 里写明"无可比地理背景"。
   这种情况给 0.8 以上是错误答案：它会把一个完全不对的候选顶成结论。
   同一批候选全都无从比对时，全体都给 0.5，不要靠"看起来更像"去分高下。
3. 绝不编造"街景匹配成功""我量过距离"这类没发生过的判断。

只输出 JSON：
{
  "comparisons": [{"id": "A", "score": 0.0, "match": "", "mismatch": ""}],
  "verdict": "一句话总结哪个最像、为什么"
}"""

ID_LETTERS = "ABCDEF"

# 模型写进 mismatch 的这些话，等于自认"没有可比的地理背景"。
# 提示词里要求这种情况给 0.5，但 flash 经常一边写"无法比对"一边给 0.9，
# 所以代码里再兜一层：自认无从比对就不许给出及格以上的分数。
_NO_BASIS = (
    "无地理背景", "没有地理背景", "无可比", "无法比对", "无法直接比对", "无法直接看到",
    "无法看到", "缺乏地形", "没有地形", "室内", "特写", "纯天空", "没有室外", "无室外",
)


def _num(v, default=0.0) -> float:
    try:
        f = float(v)
    except Exception:
        return default
    return max(0.0, min(1.0, f))


def _clamp_no_basis(score: float, mismatch: str) -> tuple[float, bool]:
    """自认"没得比"就别给离谱的高分。

    实测 deepseek-flash 会在 mismatch 里写"照片为地面近景，无法直接看到卫星图…"，
    同时给 0.90——这种分数一旦进入终判，会把完全不对的候选顶成答案。

    只在 0.8 以上才动手：0.6 分本身已经带着"我没什么把握"的意思，
    再往下压会把真正对的候选也压成 0.5，反而分不出高下。
    """
    low = str(mismatch or "")
    if score >= 0.8 and any(k in low for k in _NO_BASIS):
        return 0.5, True
    return score, False


def verify(cands: list[dict], photo, work: Path, cache_dir: Path, session,
           llm, log, cancel=None, limit: int = 3, zoom: int = 16) -> dict:
    """对前 limit 个有坐标的候选跑卫星回验。

    cands 会被就地写入 sat_score / sat_note（UI 与报告都用这两个字段）。
    返回 dict：enabled / skipped / items / best / verdict / sheet
    """
    stopped = cancel or (lambda: False)
    out: dict = {"enabled": False, "skipped": "", "items": [], "best": "", "verdict": "", "sheet": ""}

    # 读图端点跟"读字"共用：配了专用视觉模型就用它，否则用 DeepSeek 的 deepseek-flash。
    # 以前这里只认 cfg.vision，用户没配视觉模型就永远跳过回验——白白丢掉唯一的质量兜底。
    cfg = getattr(llm, "cfg", None)
    if cfg is None:
        out["skipped"] = "当前模型客户端不支持读图，跳过卫星回验"
        return out
    base, key, model = ocrvision.endpoint(cfg)
    if not (base and key and model):
        out["skipped"] = "没有可用的图片模型，跳过卫星回验"
        return out

    located = [c for c in cands if c.get("lat") is not None and c.get("lon") is not None]
    # limit 夹到字母表大小：ID_LETTERS 只有 6 个字母，调用方给大 limit 不该越界
    try:
        limit = max(1, min(int(limit), len(ID_LETTERS)))
    except Exception:
        limit = 3
    picked = [c for c in located if str(c.get("level") or "") not in _ADMIN_LV][:limit]
    if not picked and located:
        out["skipped"] = "候选都只到行政区级，卫星图上看不出区别，跳过回验"
        return out
    if not picked:
        out["skipped"] = "没有带坐标的候选，无法回验"
        return out

    # ---- 1. 抓候选点的纯净卫星图 ----
    tiles: list[dict] = []
    for i, c in enumerate(picked):
        if stopped():
            out["skipped"] = "已取消"
            return out
        letter = ID_LETTERS[i % len(ID_LETTERS)]   # 防御：i 永远不该越过字母表
        try:
            p = imaging.satellite_patch(
                float(c["lat"]), float(c["lon"]),
                work / "verify" / f"{letter}.jpg",
                cache_dir, session, zoom=zoom, tiles=1,
            )
        except Exception as exc:
            log(f"候选 {letter} 卫星图抓取失败：{exc}", "warn")
            p = None
        if p is None:
            log(f"候选 {letter} 没有可用瓦片，跳过", "warn")
            continue
        tiles.append({"id": letter, "cand": c, "path": p})

    if not tiles:
        out["skipped"] = "所有候选都没抓到卫星瓦片（可能无网络）"
        return out

    # ---- 2. 拼对比图：原图 + 各候选 ----
    items = []
    for t in tiles:
        try:
            img = imaging.open_image(t["path"])
        except Exception:
            continue
        items.append({"label": f"候选{t['id']} {t['cand'].get('name', '')}", "image": img})
    if not items:
        out["skipped"] = "对比图素材不可用"
        return out

    try:
        sheet = imaging.compare_sheet(photo, items, work / "verify" / "compare.jpg")
    except Exception as exc:
        out["skipped"] = f"对比图生成失败：{exc}"
        return out
    out["enabled"] = True
    out["sheet"] = str(sheet) if sheet else ""

    # ---- 3. 交视觉模型 ----
    if stopped():
        out["skipped"] = "已取消"
        return out
    log(f"卫星回验：{len(items)} 个候选，交模型比对（{model}）…")
    try:
        data = llm.read_images([Path(sheet).read_bytes()], VERIFY_PROMPT,
                               endpoint=(base, key, model), max_tokens=1600,
                               thinking="disabled", cancel=stopped)
    except LLMCancelled:
        out["enabled"] = False
        out["skipped"] = "已取消"
        return out
    except Exception as exc:
        out["enabled"] = False
        out["skipped"] = f"模型调用失败：{exc}"
        log(out["skipped"], "warn")
        return out

    comps = data.get("comparisons") if isinstance(data, dict) else None
    if not isinstance(comps, list):
        out["enabled"] = False
        out["skipped"] = "视觉模型没有返回 comparisons 数组"
        log(out["skipped"], "warn")
        return out

    by_id = {t["id"]: t for t in tiles}
    for row in comps:
        if not isinstance(row, dict):
            continue
        t = by_id.get(str(row.get("id", "")).strip().upper())
        if t is None:
            continue
        score = _num(row.get("score"), 0.5)
        match = str(row.get("match", "")).strip()
        mismatch = str(row.get("mismatch", "")).strip()
        score, clamped = _clamp_no_basis(score, mismatch)
        if clamped:
            log(f"候选{t['id']} 自述「无从比对」却给了 {row.get('score')}，按下调到 0.50", "warn")
            mismatch = (mismatch.rstrip("。；;，, ") + "；" if mismatch else "") + "（自述无可比地理背景，分数已下调）"
        c = t["cand"]
        c["sat_score"] = round(score, 2)
        c["sat_note"] = "；".join(x for x in (f"吻合: {match}" if match else "", f"矛盾: {mismatch}" if mismatch else "") if x)
        out["items"].append(
            {
                "id": t["id"],
                "name": c.get("name", ""),
                "lat": c.get("lat"),
                "lon": c.get("lon"),
                "score": round(score, 2),
                "match": match,
                "mismatch": mismatch,
                # 低分是"照片近景/室内，卫星图没法比"还是"卫星图看着不对"，
                # 下游要能分清：前者按终判规则不算否定证据
                "no_basis": bool(clamped),
                "map": str(t["path"]),
            }
        )
        log(f"候选{t['id']} {c.get('name', '')} 卫星吻合度 {score:.2f}" + (f"（{mismatch}）" if mismatch else ""),
            "ok" if score >= 0.6 else "info")

    out["verdict"] = str(data.get("verdict", "")).strip()
    scored = [it for it in out["items"] if it["score"] >= 0.55]
    if scored:
        best = max(scored, key=lambda it: it["score"])
        out["best"] = best["name"]
        log(f"卫星回验：最吻合的是「{best['name']}」（{best['score']:.2f}）", "ok")
    elif out["items"]:
        # 分数低有两种原因，别混成一句话：照片是近景/室内时卫星图根本没法比，
        # 按终判规则这不算否定证据；只有确实"看着不对"才该压结论的可信度。
        if all(it.get("no_basis") for it in out["items"]):
            log("卫星回验：照片是近景/室内，卫星图不可比，本次不作为否定证据", "info")
        else:
            log("卫星回验：没有候选达到 0.55，全部存疑——结论可信度要往下调", "warn")
    return out


def summary(ver: dict) -> dict:
    """给第二轮终判看的精简版：只留分数和矛盾点，别把整张图塞进 prompt。"""
    if not ver.get("enabled"):
        return {"状态": ver.get("skipped") or "未执行"}
    return {
        "成员": [
            {"候选": it["name"], "分数": it["score"], "吻合": it["match"], "矛盾": it["mismatch"],
             **({"不可比": True} if it.get("no_basis") else {})}
            for it in ver.get("items", [])
        ],
        "最吻合": ver.get("best") or "（无）",
        "结论": ver.get("verdict", ""),
    }
