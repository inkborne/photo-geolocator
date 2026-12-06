"""回归：坐标回填必须"像同一个地方"，宁缺毋错。

现场（9.52 事故的残留入口）：结论「青岛市」（模型漏写 level、没给坐标），
旧兜底直接取第一个有坐标的候选——「徐闻县角尾乡沙土村」（广东）——
反查出的门牌号挂在"青岛市"下，地图钉飞到 1500 公里外。
修好后：异地候选拒回填；同范围候选（青岛站）选择性回填。
"""
import os
import shutil
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_TMP_ROOT = _ROOT / "data" / "_tmp"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
os.environ["GEO_CONFIG_DIR"] = tempfile.mkdtemp(prefix="geo_cfg_", dir=_TMP_ROOT)
sys.path.insert(0, str(_ROOT))

from PIL import Image  # noqa: E402

from app import geoctx, imaging, llm, pipeline, verify  # noqa: E402
from app.config import Config  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def _hit(lat, lon, state, city):
    return {"name": "x", "lat": lat, "lon": lon, "state": state, "city": city,
            "country": "中国", "osm_type": "", "provider": "amap", "level": "building"}


def _fake_geo(name, hints=(), session=None):
    if "徐闻" in name:
        return [_hit(20.25, 109.95, "广东省", "湛江市")], name
    if "青岛站" in name:
        return [_hit(36.06, 120.32, "山东省", "青岛市")], name
    return [], name


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="geo_backfill_", dir=_TMP_ROOT))
    img = tmp / "plain.jpg"
    Image.new("RGB", (64, 48), (180, 180, 180)).save(img)

    imaging.exif_report = lambda p: {"has_exif": False, "size": [64, 48], "gps": None}
    pipeline._evidence_map = lambda *a, **k: None
    geoctx.reverse = lambda *a, **k: None
    geoctx.geocode_best = _fake_geo
    verify.run = lambda *a, **k: {"enabled": False, "skipped": "测试跳过", "items": [],
                                  "best": "", "verdict": "", "sheet": ""}

    print("[1] 单元：同范围判定")
    check("省市冲突要拒",
          pipeline._admin_conflict("成都市武侯区人民南路四段",
                                   {"name": "人民南路", "geocode_name": "人民南路 / 江苏省 / 南京市 / 中国"}),
          "成都 vs 南京不算冲突？")
    check("同市不同名要收",
          pipeline._same_place("青岛市", {"name": "青岛站", "geocode_name": "青岛站 / 山东省 / 青岛市 / 中国"}))
    check("跨省异名要拒",
          not pipeline._same_place("青岛市", {"name": "徐闻县角尾乡沙土村",
                                              "geocode_name": "沙土村 / 广东省 / 湛江市 / 中国"}))

    def run_once(cands, final):
        n = {"i": 0}

        def fake(self, system, user, max_tokens=2000, temperature=None, cancel=None):
            n["i"] += 1
            if n["i"] == 1:
                return {"clues": [], "country": {"name": "China", "confidence": 0.4},
                        "candidates": cands, "missing": []}
            return {"final": final, "alternatives": [], "confidence": {"country": 0.4},
                    "explanation": "测试", "evidence_chain": [], "next_steps": []}

        llm.LLM.chat_json = fake
        cfg = Config()
        cfg.api_key = "mock-key"
        cfg.enable_reverse_search = False
        cfg.enable_ocr = False
        return pipeline.run(img, cfg, tmp / "runs")

    print("[2] 异地候选不回填（旧 bug 的现场）")
    rep = run_once([{"name": "徐闻县角尾乡沙土村", "level": "village", "confidence": 0.5}],
                   {"name": "青岛市", "lat": None, "lon": None, "confidence": 0.6})
    final = (rep.get("final") or {}).get("final") or {}
    check("坐标没被异地候选塞进来", final.get("lat") is None and final.get("lon") is None,
          f"{final.get('lat')}, {final.get('lon')}")
    check("coord_source 不是地理编码回填", "地理编码自候选" not in str(final.get("coord_source") or ""),
          final.get("coord_source"))

    print("[3] 同范围候选选择性回填")
    rep = run_once([{"name": "徐闻县角尾乡沙土村", "level": "village", "confidence": 0.5},
                    {"name": "青岛站", "level": "building", "confidence": 0.5}],
                   {"name": "青岛市", "lat": None, "lon": None, "confidence": 0.6})
    final = (rep.get("final") or {}).get("final") or {}
    check("回填的是青岛站不是徐闻", abs((final.get("lat") or 0) - 36.06) < 1e-6
          and abs((final.get("lon") or 0) - 120.32) < 1e-6,
          f"{final.get('lat')}, {final.get('lon')}")
    check("来源写明取自哪个候选", "青岛站" in str(final.get("coord_source") or ""),
          final.get("coord_source"))

    print("OK" if not FAILS else f"FAILED: {FAILS}")
    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
