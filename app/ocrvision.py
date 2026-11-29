"""用多模态模型读图上的文字（默认通道），本地 RapidOCR 只作兜底。

DeepSeek 的 `deepseek-flash` 原生支持图片输入，读中文招牌比本地 OCR 完整得多
——RapidOCR 对远景店招常常只能吐出 "GFENG" 这种碎片，模型能直接写出"景枫中心"。
本模块负责三件事：

1. **选端点**：显式配置的视觉模型 > DeepSeek 端点上的 `deepseek-flash` > 主模型。
   这样只要填了 DeepSeek 的 Key，开箱就有模型读字，不需要用户另外配视觉模型。
2. **发图**：压到长边 1600 再转 JPEG（一张约 300 KB），既够认招牌又不至于烧 token。
3. **解析**：模型给的是归一化坐标，换算成和 `ocr.read_image` 同构的
   [{text, conf, box, pass}]，下游（位置标签、证据图、地名抽取）不用改。

模型不接受图片时抛 `NotSupported`，由流水线回退本地 OCR——这是"默认用模型、
模型不行再用软件"的落点。
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field

from PIL import Image

from .config import Config
from .llm import LLM, LLMError

DEEPSEEK_FLASH = "deepseek-flash"
MAX_SIDE = 1600
JPEG_QUALITY = 88

# 一次请求里既要抄字，也要顺带看一眼场景：模型已经看过这张图了，
# 再为"场景描述"单独发一遍纯属浪费。
TEXT_PROMPT = """这是一张待定位的照片。请只输出 JSON，做两件事：

一、把图上**真实可见**的文字逐条照抄。
   - 一条文字一个条目，按从上到下、从左到右排列；
   - 只抄真的看见的，看不清就别写，**绝对不要猜**；
   - box 是这条文字在画面里的位置，用归一化坐标 [x0, y0, x1, y1]，取值 0~1，原点左上角；
   - conf 是你对这条抄写的把握，0~1；
   - kind 取 sign(招牌) / road(路牌) / shop(店招) / plate(车牌) / watermark(水印) /
     screen(屏幕) / other。

二、描述画面本身（只写看见的，不推测是哪里）：
   - language：画面文字的主要语言；
   - country_guess：仅凭画面能猜到的国家/地区，没有把握就给空串和 0；
   - architecture：建筑风格、体量、材质；
   - vegetation：植被（树种、落叶与否、季节感）；
   - terrain：地形与水体（山地/平原/海岸/江河）；
   - vehicles：车辆、船舶、车牌（车牌照抄可见字符）；
   - notes：其它有助于定位的细节（路牌样式、护栏、路灯、店铺类型等）。

输出格式：
{
  "lines": [
    {"text": "景枫中心", "conf": 0.92, "box": [0.41, 0.30, 0.59, 0.36], "kind": "sign"}
  ],
  "scene": {
    "language": "中文",
    "country_guess": {"name": "", "confidence": 0.0},
    "architecture": "",
    "vegetation": "",
    "terrain": "",
    "vehicles": "",
    "notes": ""
  }
}"""

# 这些词出现在错误信息里，说明"模型不肯吃图片"，而不是网络/限流/额度问题
_UNSUPPORTED_HINTS = (
    "not support",
    "unsupported",
    "does not support",
    "doesn't support",
    "invalid content",
    "image_url",
    "image input",
    "multimodal",
    "modality",
    "vision",
    "model not found",
    "no such model",
    "unknown model",
    "invalid model",
)


class NotSupported(RuntimeError):
    """当前模型不接受图片输入，调用方应回退本地 OCR。"""


@dataclass
class ReadResult:
    lines: list[dict] = field(default_factory=list)
    scene: dict = field(default_factory=dict)
    model: str = ""
    note: str = ""


def endpoint(cfg: Config) -> tuple[str, str, str]:
    """决定用哪个模型读图。

    顺序：显式视觉模型 > DeepSeek 的 deepseek-flash > 主模型。
    中间那档是关键：用户填的都是 DeepSeek Key，主模型可能是纯文本的 deepseek-pro，
    读字这一步自动换 flash 就行，不必再让用户配第二个端点。
    """
    v = cfg.vision
    if v.enabled and v.base_url.strip() and v.api_key.strip() and v.model.strip():
        return v.base_url.strip(), v.api_key.strip(), v.model.strip()
    base = (cfg.base_url or "").strip()
    if not base or not (cfg.api_key or "").strip():
        return base, "", ""
    if "deepseek" in base.lower():
        return base, cfg.api_key, DEEPSEEK_FLASH
    return base, cfg.api_key, (cfg.model or "").strip()


def _looks_unsupported(msg: str) -> bool:
    low = (msg or "").lower()
    return any(h in low for h in _UNSUPPORTED_HINTS)


def _brief(msg: str, limit: int = 140) -> str:
    msg = " ".join(str(msg).split())
    return msg if len(msg) <= limit else msg[:limit] + "…"


def _shrink(im: Image.Image) -> tuple[bytes, tuple[int, int]]:
    """压到长边 1600 的 JPEG。原图 4000px 直接发，既慢又容易撞请求体上限。

    返回压缩后的尺寸：模型给的是**这张图**的像素坐标，不记下来就没法换算回原图。
    """
    w, h = im.size
    scale = min(1.0, MAX_SIDE / float(max(w, h) or 1))
    if scale < 1.0:
        im = im.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    im.convert("RGB").save(buf, format="JPEG", quality=JPEG_QUALITY, optimize=True)
    return buf.getvalue(), im.size


def _box(raw, w: int, h: int, sent: tuple[int, int] | None = None) -> list[int] | None:
    """归一化/百分比/像素三种写法都收，统一换算成**原图**像素框。

    `sent` 是实际发给模型的图像尺寸。模型说"这个字在 [680,222,940,290]"，
    指的是它看到的那张 1600px 图；原图 4000px 时不折算就会全部挤到左上一角。
    """
    try:
        x0, y0, x1, y1 = (float(v) for v in raw)
    except Exception:
        return None
    m = max(abs(x0), abs(y0), abs(x1), abs(y1))
    if m <= 0:
        return None
    if m <= 1.5:  # 归一化
        kx, ky = w, h
    elif m <= 100.0:  # 百分比
        kx, ky = w / 100.0, h / 100.0
    else:  # 已经是像素（按发送尺寸折算回原图）
        sw, sh = sent or (w, h)
        kx, ky = w / float(sw or w), h / float(sh or h)
    x0, x1 = sorted((x0 * kx, x1 * kx))
    y0, y1 = sorted((y0 * ky, y1 * ky))
    x0, x1 = max(0.0, min(w, x0)), max(0.0, min(w, x1))
    y0, y1 = max(0.0, min(h, y0)), max(0.0, min(h, y1))
    if x1 - x0 < 1 or y1 - y0 < 1:
        return None
    return [round(x0), round(y0), round(x1), round(y1)]


def _parse(doc: dict, size: tuple[int, int], sent: tuple[int, int] | None = None) -> list[dict]:
    w, h = int(size[0]), int(size[1])
    rows = doc.get("lines")
    if isinstance(rows, dict):
        rows = [rows]
    if not isinstance(rows, list):
        rows = []
    # 兼容沿用旧 VISION_PROMPT 的模型：它把文字放在 text_in_image 里，没有框
    if not rows and isinstance(doc.get("text_in_image"), list):
        rows = [{"text": t} for t in doc["text_in_image"]]
    out: list[dict] = []
    for it in rows:
        if isinstance(it, str):
            it = {"text": it}
        if not isinstance(it, dict):
            continue
        text = str(it.get("text") or it.get("value") or "").strip()
        if not text:
            continue
        conf = it.get("conf", it.get("confidence", 0.85))
        try:
            conf = float(conf)
        except Exception:
            conf = 0.85
        if conf > 1.0:  # 有的模型给 0~100
            conf /= 100.0
        out.append(
            {
                "text": text,
                "conf": round(max(0.0, min(1.0, conf)), 3),
                "box": _box(it.get("box") or it.get("bbox"), w, h, sent),
                "kind": str(it.get("kind") or ""),
                "pass": "model",
            }
        )
    return out


def read_text(im: Image.Image, cfg: Config, logger=None, cancel=None) -> ReadResult:
    """让模型读一遍图上的文字。模型不支持图片时抛 NotSupported。"""
    base, key, model = endpoint(cfg)
    if not (base and key and model):
        raise NotSupported("没配置可用的图片端点（Key / Base URL / 模型不完整）")

    blob, sent = _shrink(im)
    log = logger or (lambda m, l="info": None)
    client = LLM(cfg, logger)
    try:
        doc = client.read_images([blob], TEXT_PROMPT,
                                 endpoint=(base, key, model), max_tokens=3000,
                                 thinking="disabled", cancel=cancel)
    except LLMError as exc:
        msg = str(exc)
        if _looks_unsupported(msg):
            raise NotSupported(f"{model} 不接受图片输入（{_brief(msg)}）") from exc
        raise

    lines = _parse(doc, im.size, sent)
    scene = doc.get("scene") if isinstance(doc.get("scene"), dict) else {}
    log(f"模型读字：{model} 返回 {len(lines)} 行、场景字段 {len(scene)} 个", "debug")
    return ReadResult(lines=lines, scene=scene, model=model)
