"""造一张带文字线索的测试图 + 用 mock LLM 验证完整推理链（不需要真实 Key）。"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "fixtures"
OUT.mkdir(parents=True, exist_ok=True)


def make_fixture() -> Path:
    p = OUT / "street_sign.jpg"
    im = Image.new("RGB", (1400, 900), (168, 172, 176))
    d = ImageDraw.Draw(im)
    try:
        f_big = ImageFont.truetype("msyh.ttc", 74)
        f_mid = ImageFont.truetype("msyh.ttc", 40)
        f_sm = ImageFont.truetype("msyh.ttc", 30)
    except Exception:
        f_big = f_mid = f_sm = ImageFont.load_default()
    # 建筑底色块
    d.rectangle([0, 0, 1400, 260], fill=(120, 132, 148))
    d.rectangle([60, 300, 1340, 780], fill=(226, 222, 214))
    # 招牌文字
    d.text((110, 340), "川味小馆", font=f_big, fill=(180, 30, 30))
    d.text((110, 450), "成都市武侯区 人民南路四段 12 号", font=f_mid, fill=(30, 30, 30))
    d.text((110, 520), "订座电话 028-8555 1234", font=f_mid, fill=(30, 30, 30))
    d.text((110, 600), "停车请走 川A·88888 专用位", font=f_sm, fill=(60, 60, 60))
    d.text((110, 660), "营业执照 统一社会信用代码 91510100MA6XXXXX", font=f_sm, fill=(90, 90, 90))
    # 路牌
    d.rectangle([940, 200, 1340, 268], fill=(20, 90, 200))
    d.text((960, 212), "人民南路四段", font=f_sm, fill="white")
    im.save(p, quality=92)
    return p


def main():
    img = make_fixture()
    print("fixture:", img)

    from app import config, llm, pipeline
    from app.config import Config

    # --- mock DeepSeek 两轮返回 ---
    calls = {"n": 0}

    def fake_chat_json(self, system, user, max_tokens=2000, temperature=None, cancel=None):
        # cancel 必须收：`pipeline` 传了 cancel=…，签名少一个参数就会 TypeError，
        # 而这个异常会被"只是加分项"的兜底吞掉——测试于是 rc=0 却什么都没验证。
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "language": {"primary": "zh", "script": "Han", "evidence": "招牌为简体中文"},
                "clues": [
                    {"text": "成都市武侯区 人民南路四段 12 号", "kind": "sign", "status": "read", "confidence": 0.95, "reason": "门牌地址直接写在招牌上"},
                    {"text": "028-8555 1234", "kind": "area_code", "status": "read", "confidence": 0.9, "reason": "028 是成都固话区号"},
                    {"text": "川A·88888", "kind": "plate", "status": "read", "confidence": 0.9, "reason": "川A 为四川成都发牌"},
                    {"text": "川味小馆", "kind": "brand", "status": "read", "confidence": 0.5, "reason": "中文餐饮招牌，指向中国大陆"},
                ],
                "country": {"name": "China", "alpha2": "CN", "confidence": 0.97, "reason": "简体中文招牌 + 川A 车牌 + 028 区号"},
                "candidates": [
                    {"name": "成都市武侯区", "country": "China", "level": "district", "reason": "地址与区号、车牌三重一致", "confidence": 0.9},
                    {"name": "成都市", "country": "China", "level": "city", "reason": "028 区号所在地", "confidence": 0.95},
                ],
                "missing": ["缺少街道级地标照片，无法确认具体路口"],
            }
        return {
            "final": {"name": "成都市武侯区 人民南路四段", "lat": None, "lon": None, "level": "district", "confidence": 0.88},
            "alternatives": [{"name": "成都市", "lat": None, "lon": None, "reason": "若地址被误读则退到市级"}],
            "confidence": {"country": 0.97, "region": 0.9, "city": 0.95, "street": 0.4},
            "explanation": "招牌同时出现「成都市武侯区 人民南路四段」门牌、028 固话区号和川A 车牌，三条独立线索互相印证，指向成都市区。",
            "evidence_chain": ["简体中文招牌 → 中国大陆", "028 区号 → 成都", "川A 车牌 → 四川成都", "门牌文字 → 武侯区"],
            "next_steps": ["用街景确认人民南路四段 12 号附近的建筑外观"],
        }

    llm.LLM.chat_json = fake_chat_json

    cfg = Config()
    cfg.api_key = "fake-non-sk-key-for-test"
    cfg.enable_reverse_search = False  # 这轮只验推理链
    cfg.ocr_engine = "local"  # 这里故意固定走本地 OCR：模型读字那条路在 test_ocrvision.py 单独验
    cfg.chrome_path = config.detect_chrome()

    rep = pipeline.run(
        img,
        cfg,
        Path(ROOT / "data" / "runs"),
        on_log=lambda m, l="info": print(f"[{l}] {m}"),
        on_progress=lambda p, s="": print(f"  ..{p}% {s}"),
    )

    print("\n===== 结果 =====")
    print("OCR:", [l["text"] for l in rep["evidence"].get("ocr", [])][:8])
    print("查表:", json.dumps(rep["evidence"].get("lookups"), ensure_ascii=False))
    print("候选:", json.dumps(rep["llm"].get("candidates"), ensure_ascii=False))
    print("final:", json.dumps((rep.get("final") or {}).get("final"), ensure_ascii=False))
    print("证据图:", rep.get("evidence_map"))
    print("errors:", rep.get("errors"))

    # 光打印不断言等于没测：mock 签名一变，final 会静默变成 None，rc 仍然是 0。
    final = (rep.get("final") or {}).get("final") or {}
    assert final.get("name"), f"终判结果为空，推理链没跑通：{rep.get('errors')}"
    assert final.get("name") == "成都市武侯区 人民南路四段", final.get("name")
    bad = [e for e in (rep.get("errors") or [])
           if isinstance(e, str) and ("unexpected keyword" in e or "TypeError" in e)]
    assert not bad, f"推理链里有签名/类型不匹配（会被兜底吞掉）：{bad[:2]}"
    assert calls["n"] >= 2, f"两轮大模型没走完：{calls['n']} 次"
    print("\nOK：两轮推理都走到了，终判 =", final.get("name"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
