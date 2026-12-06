"""端到端测试：无 API Key 时也应完成本地取证并产出报告。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config, pipeline
from app.config import Config


ROOT = Path(__file__).resolve().parent.parent


def main():
    default_img = ROOT / "data" / "fixtures" / "street_sign.jpg"
    # 位置参数才是图片路径，--no-rev 这类开关不能被当成路径
    positional = [a for a in sys.argv[1:] if not a.startswith("--")]
    img = Path(positional[0]) if positional else default_img
    if not img.exists():
        raise SystemExit(f"图片不存在：{img}")
    cfg = Config()
    cfg.api_key = ""  # 强制本地取证模式
    cfg.enable_reverse_search = "--no-rev" not in sys.argv
    cfg.chrome_path = config.detect_chrome()
    print("chrome:", cfg.chrome_path or "(未找到)")

    rep = pipeline.run(
        img,
        cfg,
        ROOT / "data" / "runs",
        on_log=lambda m, l="info": print(f"[{l}] {m}"),
        on_progress=lambda p, s="": print(f"  ..{p}% {s}"),
    )

    print("\n===== 摘要 =====")
    print("work_dir:", rep.get("work_dir"))
    ev = rep.get("evidence", {})
    print("exif:", ev.get("exif", {}).get("has_exif"), ev.get("exif", {}).get("size"))
    print("ocr 行数:", len(ev.get("ocr", [])))
    print("ocr 前 5 行:", [l["text"] for l in ev.get("ocr", [])[:5]])
    rev = ev.get("reverse") or {}
    print("反搜状态:", rev.get("status"), "| 相似图:", rev.get("similar_count"), "| 站点:", (rev.get("sites") or [])[:6])
    print("相似图标题:", (rev.get("titles") or [])[:3])
    lk = ev.get("lookups") or {}
    print("查表:", lk)
    print("疑似地名:", [p["name"] for p in (lk.get("places") or [])])
    ver = rep.get("verify") or {}
    print("卫星回验:", "已执行" if ver.get("enabled") else f"未执行（{ver.get('skipped')}）")
    print("final:", json.dumps((rep.get("final") or {}).get("final"), ensure_ascii=False))
    print("errors:", rep.get("errors")[:2])

    # 端到端不能只"跑完就绿"：报告落盘、结论存在、EXIF 摘要在——这三条是底线。
    bad = []
    work_dir = rep.get("work_dir")
    if not work_dir or not (Path(work_dir) / "report.json").exists():
        bad.append("report.json 没落盘")
    if not (rep.get("final") or {}).get("final"):
        bad.append("final 结论为空")
    if not (rep.get("evidence") or {}).get("exif"):
        bad.append("证据里没有 EXIF 摘要")
    if bad:
        print("\nFAIL:", bad)
        raise SystemExit(1)
    print("\nOK")


if __name__ == "__main__":
    main()
