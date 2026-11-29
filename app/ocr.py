"""OCR：RapidOCR（onnxruntime，离线、无 GPU 也能跑）。"""
from __future__ import annotations

from pathlib import Path

from PIL import Image

_ENGINE = None


def engine():
    global _ENGINE
    if _ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR

        _ENGINE = RapidOCR()
    return _ENGINE


def read_image(im: Image.Image, min_conf: float = 0.5) -> list[dict]:
    """返回 [{text, conf, box}]，按置信度过滤。"""
    import numpy as np

    ocr = engine()
    result, _ = ocr(np.array(im.convert("RGB"))[:, :, ::-1])  # RGB -> BGR，RapidOCR 按 cv2 约定
    out = []
    for item in result or []:
        try:
            box, text, conf = item[0], item[1], float(item[2])
            # 点坐标解包也收进 try：识别器偶发给形状怪的 box（点不是二元组、
            # 元素是字符串），坏一条跳过就好，别让整轮 OCR 挂掉
            pts = [(float(p[0]), float(p[1])) for p in box]
        except Exception:
            continue
        if not pts or conf < min_conf or not str(text).strip():
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        out.append(
            {
                "text": str(text).strip(),
                "conf": round(conf, 3),
                "box": [round(min(xs)), round(min(ys)), round(max(xs)), round(max(ys))],
            }
        )
    return out


def read_file(path: Path, min_conf: float = 0.5) -> list[dict]:
    from .imaging import open_image

    return read_image(open_image(path), min_conf)
