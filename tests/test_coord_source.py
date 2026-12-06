"""回归：模型自己给了坐标、却和候选表对不上时，报告不能说"本次没有坐标"。

现场：结论里 lat/lon 明明有值（模型推断的），说明末尾却写「本次没有坐标：
候选地名没能解析成经纬度」。同一屏里自相矛盾，用户不知道该信哪个。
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

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="geo_coord_", dir=_TMP_ROOT))
    img = tmp / "plain.jpg"
    Image.new("RGB", (64, 48), (180, 180, 180)).save(img)

    imaging.exif_report = lambda p: {"has_exif": False, "size": [64, 48], "gps": None}
    pipeline._evidence_map = lambda *a, **k: None
    geoctx.reverse = lambda *a, **k: None

    n = {"i": 0}

    def fake(self, system, user, max_tokens=2000, temperature=None, cancel=None):
        n["i"] += 1
        if n["i"] == 1:
            return {"clues": [], "country": {"name": "China", "confidence": 0.4},
                    "candidates": [], "missing": []}
        return {
            "final": {"name": "某条商业街", "lat": "30.12345", "lon": "120.12345",
                      "level": "street", "confidence": 0.4},
            "alternatives": [], "confidence": {"country": 0.4},
            "explanation": "只有模糊的建筑风格线索，给一个大概的街区。",
            "evidence_chain": [], "next_steps": [],
        }

    llm.LLM.chat_json = fake

    cfg = Config()
    cfg.api_key = "mock-key"
    cfg.enable_reverse_search = False
    cfg.enable_ocr = False

    rep = pipeline.run(img, cfg, tmp / "runs")
    doc = rep.get("final") or {}
    final = doc.get("final") or {}
    expl = str(doc.get("explanation") or "")

    print("[1] 坐标留着，来源写明是模型推断")
    check("坐标没丢", final.get("lat") is not None and final.get("lon") is not None,
          f"{final.get('lat')}, {final.get('lon')}")
    check("字符串坐标已转成数字", isinstance(final.get("lat"), float), type(final.get("lat")).__name__)
    check("来源标为模型推断", "模型推断" in str(final.get("coord_source") or ""),
          final.get("coord_source"))

    print("[2] 说明不能自相矛盾")
    check("没有“本次没有坐标”", "没有坐标" not in expl, expl[:120])

    print("OK" if not FAILS else f"FAILED: {FAILS}")
    import shutil

    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
