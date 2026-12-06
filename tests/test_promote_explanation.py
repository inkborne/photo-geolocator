"""回归：把结论从「市」细化到「具体地点」后，说明文字不能还写着"主答案定为该市"。

现场（青岛海军博物馆那张）：`_prefer_specific` 把结论从「青岛市」换成了
「中国人民解放军海军博物馆（青岛）」，但模型原文仍写着
「…故主答案定为青岛市」「…因此将海军博物馆列为备选而非主答案」
「…具体点位无法确认」。标题与正文互相打脸。
"""
import os
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_TMP_ROOT = _ROOT / "data" / "_tmp"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ["GEO_CONFIG_DIR"] = tempfile.mkdtemp(prefix="geo_cfg_", dir=_TMP_ROOT)
sys.path.insert(0, str(_ROOT))

from PIL import Image  # noqa: E402

from app import geoctx, imaging, llm, pipeline  # noqa: E402
from app.config import Config  # noqa: E402

FAILS: list[str] = []

STALE_TEXT = (
    "画面建筑语言（红星浮雕、方尖碑、对称展馆）明确指向中国革命纪念/军事博物馆类场所。"
    "来源标题中「海军博物馆」出现 4 次且均与「青岛」同现，故主答案定为青岛市。"
    "但卫星图回验未能在该坐标附近找到对应地物，说明具体到该馆仍存疑，"
    "因此将海军博物馆列为备选而非主答案。"
    "综合看，照片很可能拍摄于青岛某处纪念性广场，但具体点位无法确认。"
)


def check(name: str, cond: bool, extra="") -> None:
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="geo_promote_", dir=_TMP_ROOT))
    img = tmp / "plain.jpg"
    Image.new("RGB", (64, 48), (170, 170, 170)).save(img)

    imaging.exif_report = lambda p: {"has_exif": False, "size": [64, 48], "gps": None}
    pipeline._evidence_map = lambda *a, **k: None
    geoctx.reverse = lambda *a, **k: None
    geoctx.alive = lambda: True
    # 只让「海军博物馆」查得到坐标，且落在青岛范围内
    def geo(name, hints, session):
        if "海军博物馆" in name:
            return ([{"name": name, "lat": 36.0546, "lon": 120.3227, "provider": "amap",
                      "level": "building", "city": "青岛市", "state": "山东省"}], name)
        return ([], name)
    geoctx.geocode_best = geo

    n = {"i": 0}

    def fake(self, system, user, max_tokens=2000, temperature=None, cancel=None):
        n["i"] += 1
        if n["i"] == 1:
            return {"clues": [], "country": {"name": "中国", "confidence": 0.9},
                    "candidates": [{"name": "中国人民解放军海军博物馆", "level": "building",
                                    "confidence": 0.55, "reason": "标题里写了"}],
                    "missing": []}
        return {
            "final": {"name": "青岛市", "lat": 36.0667, "lon": 120.3775,
                      "level": "city", "confidence": 0.5},
            "alternatives": [], "confidence": {"country": 0.9},
            "explanation": STALE_TEXT,
            "evidence_chain": [], "next_steps": [],
        }

    llm.LLM.chat_json = fake
    # 卫星回验直接给个"不吻合"，免得真去抓瓦片
    pipeline.verify.verify = lambda *a, **k: {"items": [], "best": None}
    pipeline.verify.summary = lambda *a, **k: ""

    cfg = Config()
    cfg.api_key = "mock-key"
    cfg.enable_reverse_search = False
    cfg.enable_ocr = False

    rep = pipeline.run(img, cfg, tmp / "runs")
    doc = rep.get("final") or {}
    final = doc.get("final") or {}
    expl = str(doc.get("explanation") or "")

    print("[1] 结论确实被细化到具体地点")
    check("name 换成了博物馆", "海军博物馆" in str(final.get("name")), final.get("name"))
    check("level 变成 building", final.get("level") == "building", final.get("level"))
    check("记下 promoted_from", "青岛市" in str((rep.get("promoted_from") or {}).get("name")),
          rep.get("promoted_from"))

    print("[2] 说明不再自相矛盾")
    check("开头点明是细化来的", expl.startswith("（结论由"), expl[:40])
    for bad in ("主答案", "备选", "而非", "无法确认"):
        check(f"没有「{bad}」", bad not in expl, expl[:200])
    check("有价值的原句还在", "红星浮雕" in expl, expl[:120])

    print("[3] 空说明也能处理")
    check("_scrub_stale_claims('') 不炸", pipeline._scrub_stale_claims("") == "")
    check("全是废话时返回空", pipeline._scrub_stale_claims("主答案定为某市。") == "")

    print("[4] 「只报到城市级」这类让步句也要清掉（第二次实测才暴露的写法）")
    tail = ("建筑形制与来源平台一致指向中国大陆。"
            "卫星回验对候选仅 0.3 分，未能在影像上找到对应广场，"
            "因此不能把结论钉到具体建筑，只报到城市级。")
    kept = pipeline._scrub_stale_claims(tail)
    check("删掉让步句", "只报到" not in kept and "城市级" not in kept, kept)
    check("观察性描述保留", "建筑形制" in kept, kept)

    print("OK" if not FAILS else f"FAILED: {FAILS}")
    import shutil

    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
