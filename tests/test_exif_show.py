"""EXIF 有话就说：别只显示「有」。

现场：一张 4096×3072 的图，取证摘要里「相机信息」只写了「有」——它有 EXIF，
但没有 Make/Model 字段，旧代码取不到机型就退化成「有」，等于什么都没说；
而同一张图的 EXIF 里其实还有光圈/快门/ISO/焦距。

这里钉住：相机字段在哪一层（主 IFD 还是 Exif 子 IFD）都能读到、参数能拼成
一行、时间被规范成 2026-09-10 23:40:18、没机型时也要说清「有什么没读到什么」。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image

from app import imaging

FAILS = []
TMP = Path(__file__).resolve().parent.parent / "data" / "_exif_test"


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def make_full() -> Path:
    """模拟手机/单反：机型在主 IFD，光圈快门 ISO 在 Exif 子 IFD。"""
    TMP.mkdir(parents=True, exist_ok=True)
    p = TMP / "full.jpg"
    im = Image.new("RGB", (64, 48), "white")
    ex = im.getexif()
    ex[0x010F] = "Canon"                      # Make
    ex[0x0110] = "Canon EOS R5"               # Model
    ex[0x0132] = "2026:09:10 23:40:18"
    ex[0x8769] = {                            # Exif 子 IFD
        0x829D: 1.8,                          # FNumber
        0x829A: 1 / 120,                      # ExposureTime
        0x8827: 100,                          # ISO
        0x920A: 35.0,                         # FocalLength
        0xA405: 35,                           # FocalLengthIn35mm
        0xA434: "RF35mm F1.8 MACRO IS STM",   # LensModel
    }
    im.save(p, exif=ex.tobytes())
    return p


def make_bare() -> Path:
    """只有方向和时间的 EXIF（截图/转发常见）。"""
    TMP.mkdir(parents=True, exist_ok=True)
    p = TMP / "bare.jpg"
    im = Image.new("RGB", (40, 30), "white")
    ex = im.getexif()
    ex[0x0112] = 1
    ex[0x0132] = "2026:01:02 03:04:05"
    im.save(p, exif=ex.tobytes())
    return p


def make_plain() -> Path:
    p = TMP / "plain.jpg"
    Image.new("RGB", (20, 20), "white").save(p)
    return p


def main() -> int:
    print("1) 机型 + 参数")
    ex = imaging.exif_report(make_full())
    check("认得出机型", ex.get("camera") == "Canon EOS R5", str(ex.get("camera")))
    check("光圈读到了", ex.get("aperture") == "f/1.8", str(ex.get("aperture")))
    check("快门按倒数写", ex.get("exposure") == "1/120s", str(ex.get("exposure")))
    check("ISO 读到了", ex.get("iso") == 100, str(ex.get("iso")))
    check("等效焦距读到了", ex.get("focal_35mm") == 35, str(ex.get("focal_35mm")))
    check("镜头名读到了", "RF35" in str(ex.get("lens")), str(ex.get("lens")))
    shot = ex.get("shot") or ""
    for piece in ("f/1.8", "1/120s", "ISO 100", "35mm"):
        check(f"参数行含 {piece}", piece in shot, shot)
    check("时间被规范成横线", ex.get("shoot_time") == "2026-09-10 23:40:18",
          str(ex.get("shoot_time")))
    check("不再残留 \\x00", "\x00" not in str(ex.get("datetime")), repr(ex.get("datetime")))

    cam_txt, detail = imaging.exif_headline(ex)
    check("摘要第一行是机型", cam_txt.startswith("Canon EOS R5"), cam_txt)
    check("摘要第二行是参数", "f/1.8" in detail, detail)
    check("镜头名并进第二行", "RF35" in detail, detail)

    print("2) 只有时间/方向的 EXIF")
    ex2 = imaging.exif_report(make_bare())
    check("仍算有 EXIF", ex2.get("has_exif") is True)
    cam2, det2 = imaging.exif_headline(ex2)
    check("没机型也要说清楚", "无机型" in cam2, cam2)
    check("有拍摄时间就显示时间", det2 == "拍摄于 2026-01-02 03:04:05", det2)

    print("3) 没有 EXIF")
    ex3 = imaging.exif_report(make_plain())
    check("判为无 EXIF", ex3.get("has_exif") is False)
    cam3, det3 = imaging.exif_headline(ex3)
    check("写明是转发图/截图", "转发图" in cam3, cam3)
    check("参数留破折号", det3 == "—", det3)
    check("空 dict 也不炸", imaging.exif_headline({})[0].startswith("无"))

    print("4) 只剩垃圾标记时也要说清有什么")
    p = TMP / "marks.jpg"
    im = Image.new("RGB", (30, 20), "white")
    exm = im.getexif()
    exm[0x0112] = 1          # 方向
    exm[0xA001] = 1          # 色彩空间
    im.save(p, exif=exm.tobytes())
    exm_r = imaging.exif_report(p)
    check("标记列表读出来了", exm_r.get("markers") == ["方向", "色彩空间"],
          str(exm_r.get("markers")))
    _c, _d = imaging.exif_headline(exm_r)
    check("说明里点名有什么", "只有" in _d and "方向" in _d, _d)

    print("5) GPS 标记")
    exg = dict(ex)
    exg["gps"] = {"lat": 31.9, "lon": 118.8}
    check("有 GPS 会标出来", "GPS" in imaging.exif_headline(exg)[0])

    for f in TMP.glob("*"):
        f.unlink()
    try:
        TMP.rmdir()
    except Exception:
        pass

    print()
    if FAILS:
        print(f"FAILED: {len(FAILS)}")
        for f in FAILS:
            print("  -", f)
        return 1
    print("全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
