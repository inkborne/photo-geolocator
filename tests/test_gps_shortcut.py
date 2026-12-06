"""回归：照片自带 EXIF GPS 时，结论必须就是 GPS。

现场两个毛病：
1) 有 GPS 只打一行日志，然后照样跑反搜 + 两轮大模型（40~120 秒），用户白等；
2) 模型保守地只报"中国"时，_apply_coarse 会把结论改成"中国（省份未定）"，
   坐标被清空——最强的证据（0.98 的 GPS）反而从结论里消失。

本测试全离线：EXIF 与证据图都换成本地桩，同时断言大模型一次都没被调用。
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


def _stub_offline(tmp: Path) -> dict:
    """把会走网络、会耗时的三处换掉，并统计大模型调用次数。"""
    calls = {"llm": 0}

    def boom(*a, **k):
        calls["llm"] += 1
        raise AssertionError("有 EXIF GPS 时不该再调用大模型")

    imaging.exif_report = lambda p: {
        "has_exif": True, "size": [80, 60], "gps": {"lat": 39.9042, "lon": 116.4074},
    }
    pipeline._evidence_map = lambda *a, **k: None
    geoctx.reverse = lambda *a, **k: None
    llm.LLM.chat_json = boom
    return calls


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="geo_gps_", dir=_TMP_ROOT))
    img = tmp / "gps.jpg"
    Image.new("RGB", (80, 60), (200, 200, 200)).save(img)
    calls = _stub_offline(tmp)

    cfg = Config()
    cfg.api_key = "mock-key"
    cfg.enable_reverse_search = False      # 有 GPS 时也不用反搜，这里直接关掉省事
    cfg.enable_ocr = False

    rep = pipeline.run(img, cfg, tmp / "runs")
    final = (rep.get("final") or {}).get("final") or {}

    print("[1] 结论就是 GPS，没有被模型改差")
    check("名字是 EXIF GPS", final.get("name") == "EXIF GPS", final.get("name"))
    check("纬度保留", abs(float(final.get("lat") or 0) - 39.9042) < 1e-6, final.get("lat"))
    check("经度保留", abs(float(final.get("lon") or 0) - 116.4074) < 1e-6, final.get("lon"))
    check("来源写明 EXIF GPS", final.get("coord_source") == "照片 EXIF GPS", final.get("coord_source"))
    check("不是粗结论", not final.get("coarse"), final.get("coarse"))

    print("[2] 没有白跑大模型 / 没有报错")
    check("大模型调用 0 次", calls["llm"] == 0, f"{calls['llm']} 次")
    check("errors 为空", not rep.get("errors"), str(rep.get("errors"))[:200])
    check("候选列表有结论", bool(rep.get("ranked")), str(rep.get("ranked"))[:120])
    check("报告落盘", (Path(rep["work_dir"]) / "report.json").exists())

    print("[3] _apply_coarse 也要挡住：有 GPS 就不许降级成“中国（省份未定）”")
    report = {"evidence": {"exif": {"gps": {"lat": 39.9, "lon": 116.4}}}}
    f = {"name": "中国", "level": "country", "lat": None, "lon": None}
    doc = {"final": f, "explanation": ""}
    out = pipeline._apply_coarse(report, doc, f, lambda m, l="info": None)
    check("不改成粗结论", out is None, out)
    check("名字没被动", f.get("name") == "中国", f.get("name"))
    check("没写 coarse 标记", not f.get("coarse"), f.get("coarse"))

    print("OK" if not FAILS else f"FAILED: {FAILS}")
    import shutil

    shutil.rmtree(tmp, ignore_errors=True)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
