"""模型读字通道的测试：解析、端点选择、不支持图片时的回退。全程离线。

关键行为（用户要求）：**默认先用模型读图，模型不支持再用本地 OCR。**
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image

from app import ocrvision, pipeline
from app.config import Config, VisionConfig
from app.llm import LLM, LLMError

ROOT = Path(__file__).resolve().parent.parent
TMP = ROOT / "tmp_ocrvision"
ok = True


def check(cond, msg):
    global ok
    if not cond:
        ok = False
        print(f"  ✗ {msg}")


def test_box():
    # 归一化
    check(ocrvision._box([0.25, 0.5, 0.75, 0.9], 400, 300) == [100, 150, 300, 270], "归一化坐标换算错")
    # 百分比
    check(ocrvision._box([25, 50, 75, 90], 400, 300) == [100, 150, 300, 270], "百分比坐标换算错")
    # 已经是像素
    check(ocrvision._box([100, 150, 300, 270], 400, 300) == [100, 150, 300, 270], "像素坐标被二次缩放")
    # 反着给的框也要能纠正
    check(ocrvision._box([0.75, 0.9, 0.25, 0.5], 400, 300) == [100, 150, 300, 270], "颠倒的框没纠正")
    # 垃圾输入
    check(ocrvision._box(None, 400, 300) is None, "None 应返回 None")
    check(ocrvision._box([0, 0, 0, 0], 400, 300) is None, "零面积框应丢弃")
    check(ocrvision._box(["a", 1, 2, 3], 400, 300) is None, "非数字框应丢弃")


def test_parse():
    doc = {
        "lines": [
            {"text": "景枫中心", "conf": 0.92, "box": [0.4, 0.3, 0.6, 0.36], "kind": "sign"},
            {"text": "   ", "conf": 1},
            {"text": "QINGFENG", "conf": 88, "box": [40, 60, 60, 70]},
            "KINGMO",
        ],
        "scene": {"language": "中文", "terrain": "平原"},
    }
    lines = ocrvision._parse(doc, (1000, 800))
    check(len(lines) == 3, f"应解析出 3 行（空行丢弃），得到 {len(lines)}")
    check(lines[0]["text"] == "景枫中心", "文字没取到")
    check(lines[0]["box"] == [400, 240, 600, 288], f"归一化框换算错: {lines[0]['box']}")
    check(lines[0]["pass"] == "model", "pass 标记应为 model")
    check(lines[1]["conf"] == 0.88, f"百分比置信度没归一: {lines[1]['conf']}")
    check(lines[2]["text"] == "KINGMO", "纯字符串行应兼容")

    # 老版 VISION_PROMPT 只给 text_in_image、没有框
    lines2 = ocrvision._parse({"text_in_image": ["青岛", "海军博物馆"]}, (100, 100))
    check([x["text"] for x in lines2] == ["青岛", "海军博物馆"], "text_in_image 兼容失败")
    check(all(x["box"] is None for x in lines2), "没有框时应给 None 而不是瞎猜")


def test_endpoint():
    cfg = Config()
    cfg.api_key = "sk-test"
    cfg.base_url = "https://api.deepseek.com"
    cfg.model = "deepseek-pro"
    got = ocrvision.endpoint(cfg)
    check(got == ("https://api.deepseek.com", "sk-test", "deepseek-flash"),
          f"DeepSeek 端点应自动换 flash 读图，实际 {got}")

    cfg.vision = VisionConfig(enabled=True, base_url="https://x/v1", api_key="vk", model="qwen-vl-max")
    check(ocrvision.endpoint(cfg)[2] == "qwen-vl-max", "显式视觉模型应优先")

    bare = Config()
    check(ocrvision.endpoint(bare)[1] == "", "没 Key 时不该给出端点")

    other = Config()
    other.api_key = "k"
    other.base_url = "https://api.moonshot.cn/v1"
    other.model = "moonshot-v1-8k"
    check(ocrvision.endpoint(other)[2] == "moonshot-v1-8k", "非 DeepSeek 端点应用主模型")


def test_read_text():
    cfg = Config()
    cfg.api_key = "sk-test"
    im = Image.new("RGB", (900, 600), (40, 40, 40))
    seen = {}

    def fake_read_images(self, blobs, instruction, endpoint=None, max_tokens=2000, thinking=None,
                         cancel=None):
        seen["endpoint"] = endpoint
        seen["thinking"] = thinking
        seen["blobs"] = blobs
        seen["prompt"] = instruction
        return {"lines": [{"text": "景枫中心", "conf": 0.9, "box": [0.3, 0.2, 0.7, 0.3]}],
                "scene": {"language": "中文"}}

    real = LLM.read_images
    LLM.read_images = fake_read_images
    try:
        res = ocrvision.read_text(im, cfg)
        check(res.model == "deepseek-flash", f"读字模型不对: {res.model}")
        check(res.lines and res.lines[0]["text"] == "景枫中心", "读字结果丢了解析")
        check(res.scene.get("language") == "中文", "场景描述没带回来")
        check(seen["endpoint"][2] == "deepseek-flash", "请求没走 flash")
        check(seen["blobs"] and len(seen["blobs"][0]) < 900 * 600 * 3, "图片没有被压缩")
        check(seen.get("thinking") == "disabled", f"读字应关掉思考模式，实际 {seen.get('thinking')}")

        # 模型不认图片 → NotSupported（流水线据此回退本地）
        def boom(self, blobs, instruction, endpoint=None, max_tokens=2000, thinking=None,
                 cancel=None):
            raise LLMError('HTTP 400：{"error":{"message":"unknown variant `image_url`, expected `text`"}}')

        LLM.read_images = boom
        try:
            ocrvision.read_text(im, cfg)
            check(False, "不支持图片时应抛 NotSupported")
        except ocrvision.NotSupported:
            pass

        # 限流之类的普通错误不能被误判成"不支持"
        def rate(self, blobs, instruction, endpoint=None, max_tokens=2000, thinking=None,
                 cancel=None):
            raise LLMError("HTTP 429：限流")

        LLM.read_images = rate
        try:
            ocrvision.read_text(im, cfg)
            check(False, "普通错误应原样抛出")
        except ocrvision.NotSupported:
            check(False, "429 被误判成不支持图片")
        except LLMError:
            pass
    finally:
        LLM.read_images = real


def _fake_chat(self, system, user, max_tokens=2000, temperature=None, cancel=None):
    if "候选" in system or "clues" in system:
        return {"clues": [], "country": {"name": "中国", "confidence": 0.9},
                "candidates": [], "missing": []}
    return {"final": {"name": "", "lat": None, "lon": None, "level": "city", "confidence": 0.3},
            "alternatives": [], "confidence": {}, "explanation": "测试", "evidence_chain": [],
            "next_steps": []}


def _run_once(cfg: Config) -> dict:
    img = TMP / "plain.png"
    if not img.exists():
        TMP.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (640, 480), (30, 60, 90)).save(img)
    return pipeline.run(img, cfg, TMP / "runs", on_log=lambda m, l="info": None,
                        on_progress=lambda p, s="": None)


def test_pipeline_fallback():
    real_chat = LLM.chat_json
    LLM.chat_json = _fake_chat
    try:
        cfg = Config()
        cfg.api_key = "sk-test"
        cfg.enable_reverse_search = False

        # 1) 模型读字成功 → 不再跑本地 OCR
        real_read = ocrvision.read_text
        real_ocr = pipeline.ocr.read_image
        local_calls = {"n": 0}

        def local_read(im, min_conf=0.5):
            local_calls["n"] += 1
            return [{"text": "本地读到的一行", "conf": 0.9, "box": [10, 10, 200, 40]}]

        def model_read(im, cfg_, logger=None, cancel=None):
            return ocrvision.ReadResult(
                lines=[{"text": "景枫中心", "conf": 0.95, "box": [100, 100, 400, 160], "pass": "model"}],
                scene={"language": "中文"}, model="deepseek-flash")

        pipeline.ocr.read_image = local_read
        ocrvision.read_text = model_read
        rep = _run_once(cfg)
        check(rep["evidence"].get("ocr_engine") == "model", f"应记 model，实际 {rep['evidence'].get('ocr_engine')}")
        check(rep["evidence"].get("ocr_model") == "deepseek-flash", "没记下用的是哪个模型")
        check(local_calls["n"] == 0, "模型读字成功后不该再跑本地 OCR")
        check([x["text"] for x in rep["evidence"]["ocr"]] == ["景枫中心"], "模型读到的字没进证据")
        check(rep["llm"].get("vision_scene"), "场景描述没存进报告")
        # mock 签名与生产签名一旦不匹配，TypeError 会被 pipeline 吞掉走降级，
        # 上面的检查照样全绿——这里钉死"两轮推理真的走到了"。
        check(rep["llm"].get("round1"), "两轮 LLM 必须真的走到（round1 为空说明 mock 签名又不匹配了）")
        check(not [e for e in rep.get("errors") or [] if "LLM" in e],
              f"推理链不该有 LLM 报错：{[e for e in rep.get('errors') or [] if 'LLM' in e]}")

        # 2) 模型不支持图片 → 回退本地，并把原因写进报告
        def unsupported(im, cfg_, logger=None, cancel=None):
            raise ocrvision.NotSupported("deepseek-pro 不接受图片输入")

        ocrvision.read_text = unsupported
        local_calls["n"] = 0
        rep2 = _run_once(cfg)
        check(rep2["evidence"].get("ocr_engine") == "local", "不支持时应回退 local")
        check(local_calls["n"] > 0, "回退后没有跑本地 OCR")
        check("不接受图片" in str(rep2["evidence"].get("ocr_fallback")), "回退原因没记录")
        check(any(x["text"] == "本地读到的一行" for x in rep2["evidence"]["ocr"]), "本地结果没进证据")

        # 3) 只用模型：失败就认，不偷偷跑本地
        cfg3 = Config()
        cfg3.api_key = "sk-test"
        cfg3.enable_reverse_search = False
        cfg3.ocr_engine = "model"
        local_calls["n"] = 0
        rep3 = _run_once(cfg3)
        check(local_calls["n"] == 0, "设为只用模型时不该跑本地 OCR")
        check(rep3["evidence"]["ocr"] == [], "只用模型且失败时不该有文字")

        ocrvision.read_text = real_read
        pipeline.ocr.read_image = real_ocr
    finally:
        LLM.chat_json = real_chat


def main() -> int:
    try:
        test_box()
        test_parse()
        test_endpoint()
        test_read_text()
        test_pipeline_fallback()
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
    print("OK" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
