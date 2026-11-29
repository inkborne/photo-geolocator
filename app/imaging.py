"""图片取证：EXIF（含 GPS）、尺寸、边缘裁切放大、拼图、证据地图。"""
from __future__ import annotations

import math
import os
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

try:  # HEIC 支持
    import pillow_heif

    pillow_heif.register_heif_opener()
except Exception:  # pragma: no cover
    pass


# ---------------------------------------------------------------- EXIF
def _exif_str(v) -> str:
    """EXIF 字符串解码。厂商乱写编码是常态，不能一律按 utf-8 硬解：

    - 带 BOM（FF FE / FE FF）的是 UTF-16，按 utf-16 解；
    - 无 BOM 但 \\x00 密集（每 3 字节至少 1 个）多半也是 UTF-16（ASCII 字的
      高位字节全是 00），按 utf-16 解——以前按 utf-8 解出来是一串方块；
    - 其余按 utf-8 宽松解。
    解完清掉 NUL（尼康尤其爱在结尾挂 \\x00）。
    """
    if isinstance(v, bytes):
        if v[:2] in (b"\xff\xfe", b"\xfe\xff"):
            v = v.decode("utf-16", "ignore")
        elif len(v) >= 2 and b"\x00" in v and v.count(b"\x00") >= len(v) / 3:
            v = v.decode("utf-16", "ignore")
        else:
            v = v.decode("utf-8", "ignore")
    return str(v).replace("\x00", "").strip()


def _ratio(v) -> float | None:
    try:
        if isinstance(v, tuple) and len(v) == 2:
            num, den = v
            return float(num) / float(den) if den else None
        return float(v)
    except Exception:
        return None


def _gps_decimal(coord, ref) -> float | None:
    try:
        if not coord or len(coord) < 3:
            return None
        d, m, s = (_ratio(x) or 0.0 for x in coord[:3])
        val = d + m / 60.0 + s / 3600.0
        if isinstance(ref, bytes):
            ref = ref.decode("ascii", "ignore")
        if str(ref).upper().startswith("S") or str(ref).upper().startswith("W"):
            val = -val
        return round(val, 7)
    except Exception:
        # GPS 字段形状不可控（三元组缺位、元素是怪对象）：坏了这一项就没值，
        # 不能让 TypeError 打断整段 EXIF 收集
        return None


def _fmt_fnum(v) -> str:
    f = _ratio(v)
    if not f or f <= 0:
        return ""
    return f"f/{f:.1f}".rstrip("0").rstrip(".") if f < 10 else f"f/{f:.0f}"


def _fmt_shutter(v) -> str:
    """1/120s 比 0.0083s 好读——快门速度的行业写法就是倒数。"""
    s = _ratio(v)
    if not s or s <= 0:
        return ""
    if s >= 1:
        return f"{s:.1f}s".replace(".0s", "s")
    return f"1/{round(1 / s)}s"


def _fmt_mm(v, tag: str = "等效") -> str:
    mm = _ratio(v)
    if not mm or mm <= 0:
        return ""
    val = f"{mm:.0f}" if abs(mm - round(mm)) < 0.3 else f"{mm:.1f}"
    return f"{val}mm{('（' + tag + '）') if tag else ''}"


def exif_headline(ex: dict) -> tuple[str, str]:
    """取证摘要里的两行字：机型 / 拍摄参数。

    规则单独放这里，是为了能脱离 Tk 直接测：以前这段写在界面里，
    只有「有」两个字——机型没读到就什么都不说，等于白显示。
    """
    if not ex or not ex.get("has_exif"):
        return "无（转发图 / 截图）", "—"
    cam = str(ex.get("camera") or ex.get("model") or ex.get("make") or "").strip()
    cam_txt = (cam or "有 EXIF（无机型字段）") + ("  · GPS" if ex.get("gps") else "")
    shot = str(ex.get("shot") or "").strip()
    lens = str(ex.get("lens") or "").strip()
    if lens:
        # "RF35mm F1.8 MACRO IS STM" 这种全名会把一行挤成三行，只留型号
        brief = lens if len(lens) <= 22 else lens.split()[0]
        if brief and len(brief) <= 22:
            shot = (shot + " · " + brief) if shot else brief
    when = str(ex.get("shoot_time") or "").strip()
    marks = [str(m) for m in (ex.get("markers") or []) if m]
    fallback = ("—（只有" + "、".join(marks[:4]) + "）") if marks else "—"
    detail = shot or (f"拍摄于 {when}" if when else fallback)
    return cam_txt, detail


def exif_report(path: Path) -> dict:
    """返回相机/时间/GPS 等元数据。没有任何 EXIF 也是常见情况（转发图、截图）。"""
    out: dict = {"has_exif": False}
    try:
        with Image.open(path) as im:
            ex = im.getexif()
            w, h = im.size
            # 手机竖拍靠 EXIF Orientation 旋转，原始像素尺寸和实际显示是横竖颠倒的
            if ex and ex.get(0x0112) in (5, 6, 7, 8):
                w, h = h, w
            out["size"] = [w, h]
            out["format"] = im.format
            if not ex:
                return out
            out["has_exif"] = True
            try:
                gps_ifd = ex.get_ifd(0x8825) or {}
            except Exception:
                # GPS IFD 里一个怪值不该把整段 EXIF 收集打断
                gps_ifd = {}
            tags = {
                "make": 0x010F,
                "model": 0x0110,
                "software": 0x0131,
                "datetime": 0x0132,
                "datetime_original": 0x9003,
                "lens": 0xA434,
                "focal_length": 0x920A,
            }
            for name, tag in tags.items():
                v = ex.get(tag)
                if v:
                    # 厂商字符串什么编码都可能（UTF-16 当 utf-8 解出来是方块、
                    # 结尾挂 \x00），统一走 _exif_str 收口
                    out[name] = _exif_str(v)

            # 光圈/快门/ISO 这些在 Exif 子 IFD（0x8769）里，主 IFD 常常取不到——
            # 只读主 IFD 就会出现「有 EXIF 但什么都不显示」这种尴尬。
            try:
                sub = ex.get_ifd(0x8769) or {}
            except Exception:
                sub = {}

            def pick(tag):
                v = ex.get(tag)
                if v in (None, "", b"") and sub:
                    v = sub.get(tag)
                return v

            iso = pick(0x8827)
            if isinstance(iso, (tuple, list)):
                iso = iso[0] if iso else None
            if iso:
                try:
                    out["iso"] = int(iso)
                except Exception:
                    pass
            ap = _fmt_fnum(pick(0x829D))
            if ap:
                out["aperture"] = ap
            sh = _fmt_shutter(pick(0x829A))
            if sh:
                out["exposure"] = sh
            f35 = _ratio(pick(0xA405))
            if f35 and f35 > 0:
                out["focal_35mm"] = round(f35)
            lens = pick(0xA434)
            if lens:
                out["lens"] = _exif_str(lens)

            # 一行说清「什么机器、什么参数」。器材本身就是地域线索：
            # 日本版机型后缀、国产 ROM 的相机 App 都会写进 Make/Model/Software。
            make = str(out.get("make") or "").strip()
            model = str(out.get("model") or "").strip()
            if model and make and make.lower().split()[0] not in model.lower():
                camera = f"{make} {model}"
            else:
                camera = model or make
            if camera:
                out["camera"] = camera
            focal = _fmt_mm(pick(0x920A), "")
            f35v = out.get("focal_35mm")
            if focal and f35v:
                focal = f"{focal}（等效{f35v}mm）"
            elif f35v:
                focal = f"{f35v}mm 等效"
            shot = [p for p in (out.get("aperture"), out.get("exposure"),
                                f"ISO {out['iso']}" if out.get("iso") else None,
                                focal) if p]
            if shot:
                out["shot"] = " · ".join(shot)

            # EXIF 的时间是 "2026:09:10 23:40:18"（日期用冒号），直接显示很别扭
            for key in ("datetime_original", "datetime"):
                raw = str(out.get(key) or "")
                if len(raw) >= 19 and raw[4] == ":" and raw[7] == ":":
                    out[key] = raw[:4] + "-" + raw[5:7] + "-" + raw[8:]
            if out.get("datetime_original") or out.get("datetime"):
                out["shoot_time"] = str(out.get("datetime_original") or out.get("datetime"))

            # GPS 收集放在标记列表之前：marks 里的 "GPS" 标记读的是 out["gps"]，
            # 先算 marks 再解析 GPS 的话这个标记永远列不出来。
            # 整块套小 try：某个怪值不该把前面收集好的机型/参数全扔掉。
            if gps_ifd:
                try:
                    lat = _gps_decimal(gps_ifd.get(2), gps_ifd.get(1))
                    lon = _gps_decimal(gps_ifd.get(4), gps_ifd.get(3))
                    if (lat is not None and lon is not None and not (lat == 0 and lon == 0)
                            and math.isfinite(lat) and math.isfinite(lon)
                            and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                        out["gps"] = {"lat": lat, "lon": lon}
                    alt = _ratio(gps_ifd.get(6))
                    if alt is not None and math.isfinite(alt):
                        out["altitude_m"] = round(alt, 1)
                    direction = _ratio(gps_ifd.get(17))
                    if direction is not None and math.isfinite(direction):
                        out["heading_deg"] = round(direction, 1)
                except Exception:
                    pass

            # 有些图（社交软件二次保存、安卓机抹机型）只剩方向/色彩空间这类标记：
            # 「有」两个字对定位毫无帮助，至少让用户知道里面到底有什么。
            marks = []
            if ex.get(0x0112):
                marks.append("方向")
            if ex.get(0xA001):
                marks.append("色彩空间")
            if out.get("software"):
                marks.append("软件")
            if out.get("shoot_time"):
                marks.append("拍摄时间")
            if out.get("lens"):
                marks.append("镜头")
            if out.get("gps"):
                marks.append("GPS")
            if marks:
                out["markers"] = marks
    except Exception as exc:
        out["error"] = str(exc)
    return out


# ---------------------------------------------------------------- 裁切
def open_image(path: Path) -> Image.Image:
    with Image.open(path) as im:  # 用 with 关句柄，否则 Windows 上这张图一直被占用
        im = ImageOps.exif_transpose(im)
        return im.convert("RGB")


def edge_crops(im: Image.Image, out_dir: Path, zoom: int = 3,
               max_side: int = 2400, max_pixels: int = 6_000_000) -> list[dict]:
    """四边 + 四角放大裁切：招牌、路牌、车牌常常只在边缘的一小块。

    放大倍数受尺寸上限约束：4000×3000 的手机图，top 裁片本来就有 4000 px 宽，
    再 ×3 就是 12000 px、给 OCR 纯属浪费内存和时间。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    w, h = im.size
    if max(w, h) <= 0:
        # 0×0 图后面全是按宽高做除法/裁切，直接给空结果
        return []
    regions = {
        "top": (0, 0, w, int(h * 0.22)),
        "bottom": (0, int(h * 0.78), w, h),
        "left": (0, 0, int(w * 0.22), h),
        "right": (int(w * 0.78), 0, w, h),
        "corner_tl": (0, 0, int(w * 0.35), int(h * 0.35)),
        "corner_tr": (int(w * 0.65), 0, w, int(h * 0.35)),
        "corner_bl": (0, int(h * 0.65), int(w * 0.35), h),
        "corner_br": (int(w * 0.65), int(h * 0.65), w, h),
    }
    out = []
    for name, box in regions.items():
        x0, y0, x1, y1 = box
        x0 = max(0, min(x0, w - 8))
        y0 = max(0, min(y0, h - 8))
        x1 = min(w, max(x1, x0 + 8))
        y1 = min(h, max(y1, y0 + 8))
        crop = im.crop((x0, y0, x1, y1))
        scale = max(1.0, min(float(zoom), max_side / max(crop.size)))
        if crop.width * crop.height * scale * scale > max_pixels:
            scale = (max_pixels / (crop.width * crop.height)) ** 0.5
        if scale != 1.0:
            crop = crop.resize((max(1, int(crop.width * scale)), max(1, int(crop.height * scale))), Image.LANCZOS)
        p = out_dir / f"{name}.jpg"
        crop.save(p, quality=92)
        out.append({"name": name, "path": str(p), "box": [x0, y0, x1, y1], "scale": round(scale, 2)})
    return out


def ocr_variants(im: Image.Image) -> list[tuple[str, Image.Image, float]]:
    """给 OCR 的两种预处理：原图（小图先放大）与灰度锐化。小字靠这些才读得出。

    第三个返回值是放大倍数：OCR 给出的 box 在放大图上，
    要还原成原图坐标（判断"这行字在画面顶部还是铺满全图"）必须除回去。
    """
    w, h = im.size
    if max(w, h) <= 0:
        # 0×0 图下面要拿 max(w, h) 当除数，直接给空结果
        return []
    scale = 1.0
    if max(w, h) < 1600:
        scale = min(2.0, 1600 / max(w, h))
    base = im.resize((int(w * scale), int(h * scale)), Image.LANCZOS) if scale > 1.01 else im
    gray = ImageOps.grayscale(base)
    sharp = gray.filter(ImageFilter.UnsharpMask(radius=2, percent=160, threshold=3))
    return [("orig", base, scale), ("gray", sharp, scale)]


def thumbnail(im: Image.Image, size: int = 320) -> Image.Image:
    t = im.copy()
    t.thumbnail((size, size), Image.LANCZOS)
    return t


def _cjk_font(size: int):
    """中文字体：arial 没有汉字，画出来全是方框。"""
    for name in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def text_placement(box, size) -> str:
    """把 OCR 框换算成"这行字在画面里扮演什么角色"。

    路牌、店招、水印、票据的定位价值差着数量级，而 OCR 本身只给文字和坐标。
    有了这个标签，模型才知道「顶部一条细长横排」比「铺满全图的大字」更可信。
    """
    try:
        W, H = float(size[0]), float(size[1])
        x0, y0, x1, y1 = (float(v) for v in box)
    except Exception:
        return ""
    if W <= 0 or H <= 0:
        return ""
    nx0, nx1 = min(x0, x1) / W, max(x0, x1) / W
    ny0, ny1 = min(y0, y1) / H, max(y0, y1) / H
    w, h = nx1 - nx0, ny1 - ny0
    cx, cy = (nx0 + nx1) / 2, (ny0 + ny1) / 2
    # 先判细长横条：路牌、门头最有价值，且它的高度必定极小，不会被下面的水印规则吃掉
    if w > 0.30 and h < 0.07:
        return "横排长条"
    # 再判水印：覆盖大半画面。这类多半是转发水印/台标，不是实景内容
    if w > 0.5 and h > 0.35:
        return "全图水印"
    if cy < 0.22:
        return "顶部"
    if cy > 0.78:
        return "底部"
    if cx < 0.22:
        return "左侧"
    if cx > 0.78:
        return "右侧"
    return "中部"


def text_zoom(im: Image.Image, box, pad: float = 2.2, scale: int = 3,
              max_side: int = 1400) -> tuple[Image.Image, tuple[int, int, int]] | None:
    """围绕一个已检出的文字框裁上下文并放大，供二次识别。

    整图 OCR 时，远处招牌上的汉字往往只有 20px 高，识别器只能吐出 "GFENG"
    这种碎片；把这块放大 4 倍再读，同一个位置就能读出完整的"景枫中心"。
    上下文要比框本身宽得多（pad 按框宽/框高的倍数扩），否则会切断相邻的字——
    "景枫中心" 里的"枫"就常常卡在框边缘外。
    """
    try:
        x0, y0, x1, y1 = (float(v) for v in box)
    except Exception:
        return None
    if x1 <= x0 or y1 <= y0:
        return None
    w, h = x1 - x0, y1 - y0
    W, H = im.size
    cx0 = max(0, int(x0 - w * pad))
    cy0 = max(0, int(y0 - h * pad * 1.6))
    cx1 = min(W, int(x1 + w * pad))
    cy1 = min(H, int(y1 + h * pad * 1.6))
    if cx1 - cx0 < 24 or cy1 - cy0 < 12:
        return None
    # 裁得太宽会把无关的大字一起放大，识别反而更乱；限个上限
    cw, ch = cx1 - cx0, cy1 - cy0
    sc = min(scale, max_side / max(cw, ch))
    if sc <= 1.2:
        return None
    sub = im.crop((cx0, cy0, cx1, cy1)).resize((int(cw * sc), int(ch * sc)), Image.LANCZOS)
    return sub, (cx0, cy0, sc)


def satellite_patch(lat: float, lon: float, out_path: Path, cache_dir: Path, session,
                    zoom: int = 16, tiles: int = 1) -> Path | None:
    """一块没有标记的纯净卫星图。

    和 evidence_map 的区别：这里不画十字和误差圈——回验时任何人为标记
    都会干扰视觉模型对"地形到底像不像"的判断。
    """
    gx, gy = _ll2px(zoom, lat, lon)
    # 瓦片号夹进 [0, 2**z-1]：贴着 180° 经线/极区的点会算出边界外的瓦片号
    n_tiles = 2 ** zoom
    cx = max(0, min(int(gx // 256), n_tiles - 1))
    cy = max(0, min(int(gy // 256), n_tiles - 1))
    span = tiles * 2 + 1
    sheet = Image.new("RGB", (span * 256, span * 256), (18, 18, 18))
    got = 0
    for dy in range(-tiles, tiles + 1):
        for dx in range(-tiles, tiles + 1):
            t = _esri_tile(cx + dx, cy + dy, zoom, cache_dir, session)
            if t:
                sheet.paste(t, ((dx + tiles) * 256, (dy + tiles) * 256))
                got += 1
    if got == 0:
        return None
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=88)
    return out_path


def compare_sheet(photo: Image.Image, items: list[dict], out_path: Path,
                  tile: int = 340, bar: int = 34) -> Path | None:
    """原图与候选卫星图并排成一张对比图，交视觉模型看。

    items: [{"label": "候选A 北京东城", "image": Image}]。
    第一格固定是参考照片，后面按候选顺序排——顺序必须在 prompt 里能对上号。
    """
    items = [it for it in items if it.get("image") is not None]
    cols = 1 + len(items)
    sheet = Image.new("RGB", (cols * tile, tile + bar), (255, 255, 255))
    draw = ImageDraw.Draw(sheet)
    font = _cjk_font(17)

    def paste(im: Image.Image, idx: int, label: str) -> None:
        x0 = idx * tile
        img = im.copy()
        img.thumbnail((tile - 10, tile - 10), Image.LANCZOS)
        sheet.paste(img, (x0 + (tile - img.width) // 2, (tile - img.height) // 2))
        draw.rectangle([x0, 0, x0 + tile - 1, bar - 1], fill=(24, 24, 24))
        draw.text((x0 + 8, 7), label[:24], fill="white", font=font)

    paste(photo, 0, "参考照片（待定位）")
    for i, it in enumerate(items, start=1):
        paste(it["image"], i, str(it.get("label", f"候选{i}")))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=90)
    return out_path


# ---------------------------------------------------------------- 拼图
def contact_sheet(items: list[dict], out_path: Path, cols: int = 5, tile: int = 300) -> Path | None:
    """把相似图缩略图拼成带编号的拼图，方便人眼扫一遍。没有可用图时返回 None。"""
    items = [it for it in items if it.get("image") is not None]
    if not items:
        return None
    rows = math.ceil(len(items) / cols)
    sheet = Image.new("RGB", (cols * tile, rows * (tile + 20)), "white")
    draw = ImageDraw.Draw(sheet)
    # 站点名是中文（"百度"…），arial 没有汉字，画出来全是豆腐块
    font = _cjk_font(16)
    for i, it in enumerate(items):
        r, c = divmod(i, cols)
        img = it["image"].copy()
        img.thumbnail((tile - 8, tile - 8), Image.LANCZOS)
        x = c * tile + (tile - img.width) // 2
        y = r * (tile + 20) + 2
        sheet.paste(img, (x, y))
        draw.text((c * tile + 6, r * (tile + 20) + tile + 1), f"#{i} {it.get('site','')}"[:28], fill="black", font=font)
    sheet.save(out_path, quality=90)
    return out_path


# ---------------------------------------------------------------- 证据地图
def _esri_tile(x: int, y: int, z: int, cache_dir: Path, session) -> Image.Image | None:
    cache_dir.mkdir(parents=True, exist_ok=True)
    p = cache_dir / f"e_{z}_{x}_{y}.jpg"
    if p.exists() and p.stat().st_size > 1000:
        try:
            # 用 with 关句柄：缓存命中的瓦片每次运行都会读一次，
            # 不关的话 Windows 上 data\tiles 一直被占用，句柄也越攒越多
            with Image.open(p) as im:
                return im.convert("RGB")
        except Exception:
            pass
    url = f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
    # 重试 1 次：瞬断/超时和"真没有这张图"在 HTTP 上分不开，一次要拼 25 张瓦片，
    # 单张抖一下整张证据图就缺一块。
    for i in range(2):
        try:
            r = session.get(url, timeout=25)
            if r.status_code == 200 and len(r.content) > 1000:
                # 先写临时文件再原子替换：直接写缓存被中断会留下半张瓦片，
                # 下次 st_size>1000 的检查放行后就当成好图用了。
                tmp = p.with_name(p.name + ".tmp")
                tmp.write_bytes(r.content)
                os.replace(tmp, p)
                # 用 with 关句柄：缓存命中的瓦片每次运行都会读一次，
                # 不关的话 Windows 上 data\tiles 一直被占用，句柄也越攒越多
                with Image.open(p) as im:
                    return im.convert("RGB")
        except Exception:
            pass
        if i == 0:
            time.sleep(0.5)
    return None


def _ll2px(z: int, lat: float, lon: float) -> tuple[float, float]:
    n = 2 ** z
    # 经度也要 clamp：lon=180 原样算出 x=n*256，瓦片号直接越出 [0, n-1]
    lon = max(-180.0, min(180.0, float(lon)))
    x = (lon + 180.0) / 360.0 * n * 256
    lat_r = math.radians(max(min(lat, 85.0), -85.0))
    y = (1 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2 * n * 256
    return x, y


def zoom_for_radius(lat: float, radius_m: int | None, sheet_px: int = 768, fill: float = 0.40) -> int:
    """按误差半径挑缩放级别，让误差圈直径约占证据图宽度的 2*fill。

    旧逻辑写死 z13：国家级 900 km 的圈直接盖满整张图，什么细节都看不到；
    反过来街道级又该用 z16/17。这里按半径反推。
    """
    if not radius_m:
        return 16
    mpp = radius_m / max(1.0, sheet_px * fill)  # 目标：每像素代表的米数
    lat_c = max(min(lat, 85.0), -85.0)
    z = math.log2(156543.03392 * math.cos(math.radians(lat_c)) / mpp)
    return max(3, min(17, int(round(z))))


def evidence_map(lat: float, lon: float, out_path: Path, cache_dir: Path, session,
                 zoom: int = 16, tiles: int = 2, radius_m: int | None = None,
                 cancel=None) -> Path | None:
    """抓 esri 卫星瓦片拼一张图，画十字标记和误差圈。

    cancel 是"是否已取消"的可调用对象（也接受 threading.Event）：最多 25 张瓦片、
    每张 25 秒超时，不给中断的话点「停止」要等好几分钟才反应。
    """
    def stop() -> bool:
        try:
            if cancel is None:
                return False
            if hasattr(cancel, "is_set"):
                return bool(cancel.is_set())
            return bool(cancel())
        except Exception:
            return False

    gx, gy = _ll2px(zoom, lat, lon)
    # 瓦片号夹进 [0, 2**z-1]：贴着 180° 经线/极区的点会算出边界外的瓦片号
    n_tiles = 2 ** zoom
    cx = max(0, min(int(gx // 256), n_tiles - 1))
    cy = max(0, min(int(gy // 256), n_tiles - 1))
    span = tiles * 2 + 1
    sheet = Image.new("RGB", (span * 256, span * 256), (20, 20, 20))
    got = 0
    for dy in range(-tiles, tiles + 1):
        for dx in range(-tiles, tiles + 1):
            if stop():
                return None
            t = _esri_tile(cx + dx, cy + dy, zoom, cache_dir, session)
            if t:
                sheet.paste(t, ((dx + tiles) * 256, (dy + tiles) * 256))
                got += 1
    if got == 0:
        return None
    draw = ImageDraw.Draw(sheet)
    px = gx - (cx - tiles) * 256
    py = gy - (cy - tiles) * 256
    color = (255, 40, 40)
    draw.line([(px - 22, py), (px + 22, py)], fill=color, width=3)
    draw.line([(px, py - 22), (px, py + 22)], fill=color, width=3)
    draw.ellipse([px - 8, py - 8, px + 8, py + 8], outline=(255, 255, 0), width=2)
    if radius_m:
        # 1 px ≈ 156543.03 * cos(lat) / 2^z 米
        mpp = 156543.03392 * math.cos(math.radians(lat)) / (2 ** zoom)
        r = max(4, radius_m / mpp)
        draw.ellipse([px - r, py - r, px + r, py + r], outline=(0, 255, 120), width=3)
    # 标签文字统一走 _cjk_font：arial 没有汉字，中文标注会画成豆腐块
    font = _cjk_font(20)
    label = f"{lat:.5f}, {lon:.5f}  z{zoom}"
    draw.rectangle([6, 6, 6 + 11 * len(label), 32], fill=(0, 0, 0))
    draw.text((10, 9), label, fill="white", font=font)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out_path, quality=88)
    return out_path
