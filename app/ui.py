"""图形界面：上传图片 -> 一键定位 -> 看结论 / 证据 / 日志。

界面全部自绘（Canvas 圆角卡片 + 胶囊按钮），不依赖 ttk 主题，
在深色模式下也不会出现白色控件割裂感。
"""
from __future__ import annotations

import json
import os
import queue
import re
import sys
import threading
import time
from pathlib import Path
import tkinter as tk
from tkinter import BOTH, END, LEFT, RIGHT, X, Y, filedialog, messagebox
from tkinter import font as tkfont

from PIL import Image, ImageDraw, ImageGrab, ImageTk

from . import config as cfgmod
from . import dnd, geoctx, imaging, netsafe, ocrvision, pipeline

APP_TITLE = "GeoLocator — 照片定位"
PIC_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif", ".bmp", ".tif", ".tiff"}

# ---------------------------------------------------------------- 主题
BG = "#0A0C10"
SURFACE = "#12161D"
SURFACE_2 = "#181D26"
SURFACE_3 = "#202836"
BORDER = "#212936"
BORDER_2 = "#2E3747"
TEXT = "#E9EDF5"
TEXT_2 = "#8D99AD"
TEXT_3 = "#5A6579"
ACCENT = "#3F86FF"
ACCENT_HI = "#7AB0FF"
ACCENT_DIM = "#152741"
OK = "#2FD07A"
WARN = "#F0A63C"
ERR = "#FF5C6C"
VIOLET = "#8B5CF6"

FONTS: dict = {"_fam": "Microsoft YaHei UI"}


def setup_fonts(scale: float) -> None:
    """按 DPI 缩放建立字体表。声明 DPI 感知后 Tk 不会自动放大字号，必须自己乘。"""
    fam = FONTS["_fam"]
    try:
        fams = set(tkfont.families())
        for f in ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "Arial"):
            if f in fams:
                fam = f
                break
    except Exception:
        pass
    mono = "Consolas"
    try:
        if "Consolas" not in set(tkfont.families()):
            mono = "Courier New"
    except Exception:
        mono = "Courier New"

    def sz(pt: float) -> int:
        return max(7, round(pt * scale))

    FONTS.update(
        {
            "_fam": fam,
            "_mono": mono,
            "display": (fam, sz(21), "bold"),
            "title": (fam, sz(13), "bold"),
            "h1": (fam, sz(17), "bold"),
            "h2": (fam, sz(11), "bold"),
            "body": (fam, sz(9.5)),
            "body_b": (fam, sz(9.5), "bold"),
            "small": (fam, sz(8.5)),
            "tiny": (fam, sz(7.8)),
            "mono": (mono, sz(9.5)),
            "mono_s": (mono, sz(8.5)),
        }
    )


# ---------------------------------------------------------------- 绘图工具
def rr_pts(x1, y1, x2, y2, r):
    """圆角矩形的 12 个控制点，配合 create_polygon(smooth=True) 用。"""
    r = max(0.0, min(float(r), abs(x2 - x1) / 2, abs(y2 - y1) / 2))
    return [
        x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r,
        x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
        x1, y2, x1, y2 - r, x1, y1 + r, x1, y1,
    ]


def rr(cv, x1, y1, x2, y2, r, **kw):
    return cv.create_polygon(rr_pts(x1, y1, x2, y2, r), smooth=True, **kw)


# 报告字段收口（B3）的实现已合一到 app/report.py（与 pipeline 写端共用），
# 下面这行别名保住 ui._fnum 等旧入口（测试与显示层大量引用）。
from .report import (  # noqa: E402
    _as_dict,
    _as_list,
    _as_str_list,
    _conf01,
    _fnum,
    _norm_addr,
    _norm_report,
)



def _fit(text: str, font, maxw: int) -> str:
    """按像素宽度裁字，超出用省略号。候选名动辄十几个汉字，靠 len() 裁不准。"""
    try:
        f = tkfont.Font(font=font)
        if f.measure(text) <= maxw:
            return text
        for i in range(len(text) - 1, 1, -1):
            if f.measure(text[:i] + "…") <= maxw:
                return text[:i] + "…"
    except Exception:
        pass
    return text[:10] + ("…" if len(text) > 10 else "")


def _wrap(text: str, font, maxw: int) -> str:
    """按像素宽度手工折行：中文逐字断，英文/URL 整词不拆。

    Tk Label 的 wrap="word" 把一整段中文当成一个"词"，装不下就整段挪到下一行，
    于是出现 "OSM（photon）对中文 POI" 独占一行、正文全挤在下面的怪排版。
    自己量宽度反而简单：空格处可断，中文任意处可断，ASCII 串只在超出时硬断。
    """
    try:
        f = tkfont.Font(font=font)
    except Exception:
        return str(text)
    out: list[str] = []
    for para in str(text).split("\n"):
        line = ""
        for tok in re.findall(r"\s+|[0-9A-Za-z][0-9A-Za-z_\-./:%@?=&]*|.", para):
            if tok.isspace():
                if line:
                    line += " "
                continue
            if not line or f.measure(line + tok) <= maxw:
                line += tok
            else:
                out.append(line.rstrip())
                line = tok
        out.append(line.rstrip())
    return "\n".join(out)


def _scale_of(w) -> float:
    p = w
    while p is not None:
        v = getattr(p, "scale", None)
        if isinstance(v, (int, float)) and v:
            return float(v)
        p = getattr(p, "master", None)
    return 1.0


def _bg_of(w) -> str:
    p = w
    while p is not None:
        try:
            c = p.cget("bg")
            if c:
                return c
        except Exception:
            pass
        p = getattr(p, "master", None)
    return BG


def _open_rgb(path) -> Image.Image:
    """读图并**关掉文件句柄**。

    Windows 上 Image.open 不关，这次运行的目录会被一直占用（用户删不掉），
    界面每切一次候选还会再泄漏一个句柄。convert 之后是独立对象，可以安全关闭。
    """
    with Image.open(path) as im:
        return im.convert("RGB")


def _rounded(im: Image.Image, radius: int, bg: str) -> Image.Image:
    """圆角化并合成到指定底色上（不依赖 Tk 的 alpha 合成）。"""
    im = im.convert("RGB")
    if radius <= 0:
        return im
    mask = Image.new("L", im.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        [0, 0, im.size[0] - 1, im.size[1] - 1], radius=int(radius), fill=255
    )
    out = Image.new("RGB", im.size, bg)
    out.paste(im, (0, 0), mask)
    return out


def asset_path(name: str) -> Path:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        p = Path(base) / "assets" / name
        if p.exists():
            return p
    return Path(__file__).resolve().parent.parent / "assets" / name


# ---------------------------------------------------------------- 基础控件
class Btn(tk.Canvas):
    """胶囊按钮。kind: primary / solid / ghost / chip / danger。"""

    def __init__(self, master, text, command=None, kind="ghost", width=None,
                 height=36, font=None, padx=18, disabled_hint=None):
        s = _scale_of(master)
        self._s = s
        self._h = int(height * s)
        self._padx = int(padx * s)
        self._text = text
        self._kind = kind
        self._font = font or FONTS.get("body_b", ("Microsoft YaHei UI", 10, "bold"))
        if width is None:
            f = tkfont.Font(font=self._font)
            width = f.measure(text) / s + padx * 2
        # 不能叫 _w：Tkinter 用 self._w 存控件的路径名，同名会被覆盖成字符串，
        # 之后一乘一减就报 "can't multiply sequence by non-int"（ThinScroll 踩过）
        self._bw = int(width * s)
        self._owner_bg = _bg_of(master)
        super().__init__(master, width=self._bw, height=self._h, bg=self._owner_bg,
                         highlightthickness=0, bd=0, takefocus=0)
        self._cmd = command
        self._disabled_hint = disabled_hint  # 禁用态被点击时给的提示（字符串或 callable）
        self._state = "normal"
        self._hover = False
        self._pressed = False
        self._radius = self._h / 2
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Configure>", lambda e: self._draw())
        self.configure(cursor="hand2")
        self._draw()

    # --- 配色
    def _palette(self):
        k, hv, disabled = self._kind, self._hover, self._state == "disabled"
        if disabled:
            if k == "primary":
                return SURFACE_3, "", TEXT_3
            return self._owner_bg if k == "ghost" else SURFACE_2, BORDER, TEXT_3
        if k == "primary":
            return (ACCENT_HI if hv else ACCENT), "", "#FFFFFF"
        if k == "solid":
            return (SURFACE_3 if hv else SURFACE_2), (BORDER_2 if hv else BORDER), TEXT
        if k == "danger":
            return ("#2B1620" if hv else SURFACE_2), ("#5D2C39" if hv else BORDER), ERR
        if k == "chip":
            return (ACCENT_DIM if hv else self._owner_bg), (ACCENT if hv else BORDER_2), (TEXT if hv else TEXT_2)
        return (SURFACE_2 if hv else self._owner_bg), (BORDER_2 if hv else BORDER), (TEXT if hv else TEXT_2)

    def _draw(self):
        w = self.winfo_width() or self._bw
        h = self.winfo_height() or self._h
        self.delete("all")
        fill, outline, fg = self._palette()
        if outline:
            rr(self, 1, 1, w - 1, h - 1, self._radius, fill=fill, outline=outline, width=1)
        else:
            rr(self, 0, 0, w, h, self._radius, fill=fill, outline="")
        self.create_text(w / 2, h / 2 + 0.5, text=self._text, fill=fg, font=self._font)

    # --- 交互
    def _on_enter(self, _=None):
        if self._state == "normal":
            self._hover = True
            self._draw()

    def _on_leave(self, _=None):
        self._hover = False
        self._pressed = False
        self._draw()

    def _on_press(self, _=None):
        if self._state == "normal":
            self._pressed = True
            self.move("all", 0, 1)

    def _on_release(self, e=None):
        # 禁用态被点击：给个明确提示，而不是无声无息（否则用户以为按钮坏了）
        if self._state != "normal":
            hint = self._disabled_hint
            if callable(hint):
                try:
                    hint()
                except Exception:
                    pass
            elif isinstance(hint, str):
                try:
                    self.master.log(hint, "warn")
                except Exception:
                    pass
            return
        # 不在按钮内按下（或拖出后再松开）都不触发；但**不**用 e.x/e.y 边界判断——
        # 高 DPI 下 event 坐标可能是物理像素、winfo_width 是逻辑像素，两者单位不一致
        # 会让"点在按钮右半边"被误判为越界，command 永不触发（表现为点击没反应）。
        if not self._pressed:
            return
        self._pressed = False
        self._draw()
        if self._cmd:
            self._cmd()

    # --- 兼容 ttk 的用法
    def configure(self, cnf=None, **kw):
        if isinstance(cnf, dict):
            kw = {**cnf, **kw}
            cnf = None
        redraw = False
        if "state" in kw:
            self._state = kw.pop("state")
            self._hover = False
            try:
                self.configure(cursor="hand2" if self._state == "normal" else "arrow")
            except Exception:
                pass
            redraw = True
        if "text" in kw:
            self._text = kw.pop("text")
            redraw = True
        out = super().configure(cnf, **kw) if (cnf or kw) else None
        if redraw:
            self._draw()
        return out

    config = configure

    def __setitem__(self, key, value):
        self.configure({key: value})

    def cget(self, key):
        if key == "state":
            return self._state
        if key == "text":
            return self._text
        return super().cget(key)

    def set_text(self, text: str) -> None:
        self.configure(text=text)


class Chip(tk.Canvas):
    """小标签：层级、置信度、尺寸等。"""

    def __init__(self, master, text="", fg=TEXT_2, fill=SURFACE_2, border="",
                 font=None, padx=10, height=22):
        s = _scale_of(master)
        self._s = s
        self._font = font or FONTS.get("tiny", ("Microsoft YaHei UI", 8))
        self._padx = int(padx * s)
        self._h = int(height * s)
        self._text = text
        self._fg, self._fill, self._border = fg, fill, border
        w = self._measure(text)
        super().__init__(master, width=w, height=self._h, bg=_bg_of(master),
                         highlightthickness=0, bd=0)
        self.bind("<Configure>", lambda e: self._draw())
        self._draw()

    def _measure(self, text: str) -> int:
        f = tkfont.Font(font=self._font)
        return max(self._h, f.measure(text) + 2 * self._padx)

    def _draw(self):
        w = self.winfo_width() or self._measure(self._text)
        h = self.winfo_height() or self._h
        self.delete("all")
        if not self._text:
            return
        if self._border:
            rr(self, 1, 1, w - 1, h - 1, h / 2, fill=self._fill, outline=self._border, width=1)
        else:
            rr(self, 0, 0, w, h, h / 2, fill=self._fill, outline="")
        self.create_text(w / 2, h / 2 + 0.5, text=self._text, fill=self._fg, font=self._font)

    def set(self, text=None, fg=None, fill=None, border=None):
        if text is not None:
            self._text = text
            self.configure(width=self._measure(text) if text else 1)
        if fg is not None:
            self._fg = fg
        if fill is not None:
            self._fill = fill
        if border is not None:
            self._border = border
        self._draw()


class AltRow(tk.Frame):
    """候选列表的一行：序号 + 地名 + 置信度 + 一条细进度条。

    整行可点——点了就把这个候选的坐标画到旁边的卫星图上。
    之所以要有这个列表：定位本来就有"同一个地标在几个城市都有同名物"这类情况，
    只丢一个答案出去，用户没法知道程序到底有多不确定。
    """

    RANKS = "①②③④⑤"

    def __init__(self, master, index: int, item: dict, on_pick, active: bool = False):
        s = _scale_of(master)
        self._s = s
        self.index = index
        self.item = item
        self.on_pick = on_pick
        self._active = active
        bg = SURFACE_2 if active else SURFACE
        super().__init__(master, bg=bg, cursor="hand2")
        self._bg = bg
        self.columnconfigure(1, weight=1)

        self.lbl_rank = tk.Label(self, text=self.RANKS[index] if index < 5 else f"{index+1}.",
                                 font=FONTS["tiny"], fg=(ACCENT_HI if active else TEXT_3),
                                 bg=bg, anchor="w")
        self.lbl_rank.grid(row=0, column=0, sticky="w")
        self._full_name = str(item.get("name", ""))
        self.lbl_name = tk.Label(self, text=_fit(self._full_name, FONTS["body_b"],
                                                 int(260 * s)),
                                 font=FONTS["body_b"], fg=(TEXT if active else TEXT_2),
                                 bg=bg, anchor="w")
        self.lbl_name.grid(row=0, column=1, sticky="ew")
        # 面板宽度是自适应的（详情页从 1:3 变 2:5），按创建时的像素裁字会白白切掉后半截。
        # 记住全名，每次宽度变化重新裁一次。
        self._fit_w = 0
        self.lbl_name.bind("<Configure>", self._refit)
        # 收口后再比较：手改报告里 confidence 是 "0.62"/62 时裸比较直接 TypeError（B3）
        conf = _conf01(item.get("confidence")) or 0.0
        good = conf >= 0.6
        col = 2
        # "只有识图标签撑腰、来源标题零票"的候选要自己认出来，不然用户会以为它跟别的同级别
        self.lbl_tag = None
        if item.get("fallback"):
            self.lbl_tag = tk.Label(self, text="仅标签", font=FONTS["tiny"], fg=WARN, bg=bg)
            self.lbl_tag.grid(row=0, column=col, sticky="e", padx=(int(5 * s), 0))
            col += 1
        self.lbl_pct = tk.Label(self, text=f"{conf * 100:.0f}%", font=FONTS["mono_s"],
                                fg=(OK if good else TEXT_3), bg=bg, anchor="e")
        self.lbl_pct.grid(row=0, column=col, sticky="e", padx=(int(6 * s), 0))

        self.bar = tk.Canvas(self, height=max(2, int(3 * s)), bg=bg,
                             highlightthickness=0, bd=0)
        self.bar.grid(row=1, column=0, columnspan=col + 1, sticky="ew",
                      pady=(int(3 * s), int(3 * s)))
        self._conf = conf
        self._good = good
        self.bar.bind("<Configure>", lambda e: self._draw_bar())

        clickable = [self, self.lbl_rank, self.lbl_name, self.lbl_pct, self.bar]
        if self.lbl_tag is not None:
            clickable.append(self.lbl_tag)
        for w in clickable:
            w.bind("<Button-1>", lambda e, r=self: self.on_pick(r))
            w.bind("<Enter>", lambda e, r=self: r._hover(True))
            w.bind("<Leave>", lambda e, r=self: r._hover(False))

    def _refit(self, e=None) -> None:
        """宽度变了就重新裁字；同一个宽度只算一次，拖动窗口时不至于狂算字体度量。"""
        w = self.lbl_name.winfo_width()
        if w <= 1 or abs(w - self._fit_w) < 4:
            return
        self._fit_w = w
        txt = _fit(self._full_name, FONTS["body_b"], max(16, w - 4))
        if txt != self.lbl_name.cget("text"):
            self.lbl_name.configure(text=txt)

    def _draw_bar(self) -> None:
        w = self.bar.winfo_width()
        h = self.bar.winfo_height() or 3
        self.bar.delete("all")
        if w <= 1:
            return
        self.bar.create_rectangle(0, 0, w, h, fill=SURFACE_3, outline="")
        if self._active:
            fill = OK if self._good else ACCENT
        else:
            fill = "#2C3A52"
        self.bar.create_rectangle(0, 0, max(2, int(w * self._conf)), h, fill=fill, outline="")

    def set_active(self, on: bool) -> None:
        self._active = on
        self._bg = SURFACE_2 if on else SURFACE
        self.configure(bg=self._bg)
        for w in self._paintable():
            w.configure(bg=self._bg)
        self.lbl_rank.configure(fg=(ACCENT_HI if on else TEXT_3))
        self.lbl_name.configure(fg=(TEXT if on else TEXT_2))
        self._draw_bar()

    def _paintable(self) -> list:
        ws = [self.lbl_rank, self.lbl_name, self.lbl_pct, self.bar]
        if self.lbl_tag is not None:
            ws.append(self.lbl_tag)
        return ws

    def _hover(self, on: bool) -> None:
        if self._active:
            return
        # 子控件不会跟着父 Frame 的底色变，得一个个刷，否则鼠标划过只剩一块斑
        c = SURFACE_2 if on else SURFACE
        self.configure(bg=c)
        for w in self._paintable():
            w.configure(bg=c)


class Tabs(tk.Canvas):
    """分段切换控件，替代 Notebook。"""

    def __init__(self, master, items, on_change=None, height=34, font=None):
        s = _scale_of(master)
        self._s = s
        self._items = list(items)
        self._on_change = on_change
        self._font = font or FONTS.get("body", ("Microsoft YaHei UI", 9))
        self._h = int(height * s)
        f = tkfont.Font(font=self._font)
        seg = max(f.measure(t) for t in self._items) + int(34 * s)
        self._seg = seg
        self._idx = 0
        super().__init__(master, width=seg * len(self._items), height=self._h,
                         bg=_bg_of(master), highlightthickness=0, bd=0)
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._click)
        self.configure(cursor="hand2")
        self._draw()

    def _draw(self):
        w = self.winfo_width() or (self._seg * len(self._items))
        h = self.winfo_height() or self._h
        self.delete("all")
        self._segs = w / len(self._items)
        rr(self, 1, 1, w - 1, h - 1, h / 2, fill=SURFACE, outline=BORDER, width=1)
        x0 = self._idx * self._segs
        pad = 3 * self._s
        rr(self, x0 + pad, pad, x0 + self._segs - pad, h - pad, (h - 2 * pad) / 2,
           fill="#1D2A3F", outline="")
        for i, t in enumerate(self._items):
            cx = self._segs * (i + 0.5)
            self.create_text(cx, h / 2 + 0.5, text=t, font=self._font,
                             fill=(TEXT if i == self._idx else TEXT_3))

    def _click(self, e):
        i = int(e.x // max(1.0, self.winfo_width() / len(self._items)))
        i = max(0, min(len(self._items) - 1, i))
        self.select(i)

    def select(self, i: int):
        if i == self._idx:
            return
        self._idx = i
        self._draw()
        if self._on_change:
            self._on_change(i)

    @property
    def index(self) -> int:
        return self._idx


class Progress(tk.Canvas):
    def __init__(self, master, width=210, height=6):
        s = _scale_of(master)
        self._h = max(3, int(height * s))
        super().__init__(master, width=int(width * s), height=self._h,
                         bg=_bg_of(master), highlightthickness=0, bd=0)
        self._v = 0.0
        self.bind("<Configure>", lambda e: self._draw())

    def set_value(self, v):
        try:
            v = max(0.0, min(100.0, float(v)))
        except Exception:
            return
        if abs(v - self._v) < 0.01:
            return
        self._v = v
        self._draw()

    def _draw(self):
        w = self.winfo_width() or 2
        h = self.winfo_height() or self._h
        self.delete("all")
        rr(self, 0, 0, w, h, h / 2, fill=SURFACE_2, outline="")
        if self._v <= 0:
            return
        fw = max(h, w * self._v / 100.0)
        rr(self, 0, 0, fw, h, h / 2, fill=ACCENT, outline="")
        r = h / 2
        self.create_oval(fw - 2 * r, 0, fw, h, fill=ACCENT_HI, outline="")

    def __setitem__(self, key, value):
        if key == "value":
            self.set_value(value)
        else:
            super().__setitem__(key, value)

    def __getitem__(self, key):
        return self._v if key == "value" else super().__getitem__(key)


class Card(tk.Canvas):
    """圆角卡片容器：Canvas 画背景，内部 Frame 放内容。"""

    def __init__(self, master, fill=SURFACE, outline=BORDER, radius=16,
                 padx=16, pady=14, height=None, bg=None):
        s = _scale_of(master)
        self._radius = int(radius * s)
        self._pad = (int(padx * s), int(pady * s))
        self._fill, self._outline = fill, outline
        bg = bg or _bg_of(master)
        super().__init__(master, bg=bg, highlightthickness=0, bd=0,
                         height=(int(height * s) if height else 1))
        self.body = tk.Frame(self, bg=fill)
        self._win = self.create_window(self._pad[0], self._pad[1], window=self.body, anchor="nw")
        self._size = (0, 0)
        self.bind("<Configure>", self._on_cfg)

    def _on_cfg(self, e):
        if (e.width, e.height) == self._size:
            return
        self._size = (e.width, e.height)
        self.delete("bg")
        rr(self, 0.5, 0.5, e.width - 0.5, e.height - 0.5, self._radius,
           fill=self._fill, outline=self._outline, width=1, tags="bg")
        self.tag_lower("bg")
        pw, ph = self._pad
        self.coords(self._win, pw, ph)
        self.itemconfigure(self._win, width=max(1, e.width - 2 * pw),
                           height=max(1, e.height - 2 * ph))


class ThinScroll(tk.Canvas):
    """自绘细滚动条。Windows 上 tk.Scrollbar 走原生绘制，颜色参数基本无效，
    在深色界面里会突兀地留一条浅灰条，所以自己画。"""

    def __init__(self, master, target, width=6):
        s = _scale_of(master)
        self._barw = max(4, int(width * s))
        super().__init__(master, width=self._barw, bg=SURFACE, highlightthickness=0, bd=0)
        self.target = target
        self._first, self._last = 0.0, 1.0
        self._drag = None
        target.configure(yscrollcommand=self._on_scroll)
        self.bind("<Configure>", lambda e: self._draw())
        self.bind("<Button-1>", self._click)
        self.bind("<B1-Motion>", self._motion)
        self.bind("<ButtonRelease-1>", lambda e: setattr(self, "_drag", None))
        self.bind("<MouseWheel>", self._wheel)
        self.bind("<Enter>", lambda e: self._draw(hover=True))
        self.bind("<Leave>", lambda e: self._draw(hover=False))

    def _on_scroll(self, first, last):
        self._first, self._last = float(first), float(last)
        self._draw()

    def _track(self):
        h = max(1, self.winfo_height())
        t, b = self._first * h, self._last * h
        if self._last - self._first >= 0.999:
            return None
        if b - t < self._barw * 2.2:  # 太短时给个可抓的最小高度
            mid = (t + b) / 2
            t, b = mid - self._barw * 1.1, mid + self._barw * 1.1
        return max(0, t), min(h, b)

    def _draw(self, hover=False):
        w, h = self.winfo_width(), self.winfo_height()
        self.delete("all")
        if h <= 4:
            return
        seg = self._track()
        if not seg:
            return
        t, b = seg
        rr(self, 1, t, w - 1, b, (w - 2) / 2,
           fill=("#46536B" if hover or self._drag else BORDER_2), outline="")

    def _click(self, e):
        seg = self._track()
        if not seg:
            return
        t, b = seg
        if t <= e.y <= b:
            self._drag = e.y - t
        else:
            self.target.yview_scroll(-1 if e.y < t else 1, "pages")

    def _motion(self, e):
        if self._drag is None:
            return
        h = max(1, self.winfo_height())
        self.target.yview_moveto(max(0.0, min(1.0, (e.y - self._drag) / h)))

    def _wheel(self, e):
        self.target.yview_scroll(-1 if e.delta > 0 else 1, "units")


def _vscroll(parent, target) -> "ThinScroll":
    return ThinScroll(parent, target)


def work_area():
    """屏幕可用区域（已排除任务栏）。拿不到就退回 Tk 的整屏尺寸。"""
    try:
        import ctypes

        class _RECT(ctypes.Structure):
            _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                        ("right", ctypes.c_long), ("bottom", ctypes.c_long)]

        r = _RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            return r.right - r.left, r.bottom - r.top, r.left, r.top
    except Exception:
        pass
    return 0, 0, 0, 0


class ImagePanel(tk.Canvas):
    """圆角图片面板，空状态显示引导。"""

    EMPTY_MAP = ("定位完成后显示卫星证据图", "圆圈 = 模型给出的误差范围")

    def __init__(self, master, radius=12, on_click=None, empty=("点击选择照片", "支持 JPG · PNG · HEIC · WEBP"),
                 dashed=True, show_icon=True, dotted=False):
        super().__init__(master, bg=SURFACE, highlightthickness=0, bd=0)
        self._radius = int(radius * _scale_of(master))
        self._src: Image.Image | None = None
        self._photo = None
        self._empty = empty
        self._dashed = dashed
        self._show_icon = show_icon
        self._dotted = dotted
        self.on_click = on_click
        self.bind("<Configure>", lambda e: self._redraw())
        if on_click:
            self.configure(cursor="hand2")
            self.bind("<Button-1>", lambda e: self.on_click())

    def set_image(self, im: Image.Image | None):
        self._src = im
        self._redraw()

    def set_empty(self, text: tuple[str, str]) -> None:
        """换掉空状态的两行提示（跑完之后空着和"还没跑"不是一回事）。"""
        self._empty = text
        if self._src is None:
            self._redraw()

    def _redraw(self):
        w = max(self.winfo_width(), 20)
        h = max(self.winfo_height(), 20)
        self.delete("all")
        if self._src is None:
            rr(self, 1, 1, w - 1, h - 1, self._radius, fill=SURFACE_2, outline=BORDER, width=1)
            if self._dashed:
                pad = min(w, h) * 0.09
                pts = rr_pts(pad, pad, w - pad, h - pad, self._radius)
                self.create_line(pts + pts[:2], smooth=True, dash=(4, 6), fill=BORDER_2, width=1)
            s = _scale_of(self)
            if self._show_icon:
                cy = h / 2 - 26 * s
                r = 19 * s
                self.create_oval(w / 2 - r, cy - r, w / 2 + r, cy + r, outline=BORDER_2, width=1)
                self.create_text(w / 2, cy - 1, text="+", fill=TEXT_3, font=FONTS.get("h1"))
                self.create_text(w / 2, cy + r + 22 * s, text=self._empty[0], fill=TEXT_2,
                                 font=FONTS.get("small"))
                if self._empty[1]:
                    self.create_text(w / 2, cy + r + 42 * s, text=self._empty[1], fill=TEXT_3,
                                     font=FONTS.get("tiny"))
            else:
                self.create_text(w / 2, h / 2 - 9 * s, text=self._empty[0], fill=TEXT_3,
                                 font=FONTS.get("small"))
                if self._empty[1]:
                    self.create_text(w / 2, h / 2 + 12 * s, text=self._empty[1], fill=TEXT_3,
                                     font=FONTS.get("tiny"))
            return
        im = self._src.copy()
        im.thumbnail((w, h), Image.LANCZOS)
        if self._dotted:
            # 图片没铺满时露出一圈点阵画布，比纯色留白更像"地图台面"
            rr(self, 0, 0, w, h, self._radius, fill=SURFACE_2, outline="")
            step = max(14, int(22 * _scale_of(self)))
            for y in range(step, int(h), step):
                self.create_line(0, y, w, y, fill="#161C26", dash=(1, 4))
            for x in range(step, int(w), step):
                self.create_line(x, 0, x, h, fill="#161C26", dash=(1, 4))
        im = _rounded(im, self._radius, SURFACE_2 if self._dotted else SURFACE)
        self._photo = ImageTk.PhotoImage(im)
        self.create_image(w / 2, h / 2, image=self._photo)


# ---------------------------------------------------------------- 主窗口
class App(tk.Tk):
    def __init__(self) -> None:
        # GEO_SCALE 只用于调试：把缩放系数强行钉死，方便在源码环境复现打包后的表现
        scale = float(os.environ.get("GEO_SCALE") or 0) or enable_dpi_awareness()
        super().__init__()
        self.configure(bg=BG)
        self.scale = scale
        setup_fonts(scale)

        self.title(APP_TITLE)
        W, H = 1232, 812
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        aw, ah, ax, ay = work_area()
        if aw and ah:
            sw, sh = aw, ah
        # 不能超出屏幕可用区域，否则标题栏被顶到屏幕外、底部按钮点不到
        w = min(int(W * scale), int(sw * 0.96))
        h = min(int(H * scale), int(sh * 0.94))
        x = ax + max(0, (sw - w) // 2)
        y = ay + max(0, (sh - h) // 2 - int(10 * scale))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.minsize(min(int(1080 * scale), int(sw * 0.9)), min(int(720 * scale), int(sh * 0.8)))

        self.cfg = cfgmod.load()
        # 证书要在任何请求之前准备好：杀软/网关做 HTTPS 解密时，根证书只在
        # Windows 证书库里，requests 默认不认，会报 self-signed certificate。
        try:
            netsafe.apply(self.cfg)
        except Exception:
            pass
        # 启动诊断：把真实生效的配置路径、关键字段、各候选目录可用性写到 exe 旁
        # （源码运行时写到 cwd）。便于一锤定音地定位「为什么又弹向导 / Key 没了」。
        try:
            import tempfile as _tf
            _d = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path.cwd()
            _cands = []
            for c in [cfgmod.app_root() / "data",
                      Path(os.environ["APPDATA"]) / "GeoLocator" if os.environ.get("APPDATA") else None,
                      Path(os.environ["LOCALAPPDATA"]) / "GeoLocator" if os.environ.get("LOCALAPPDATA") else None,
                      Path(os.path.expanduser("~")) / ".geolocator",
                      Path(_tf.gettempdir()) / "GeoLocator"]:
                if c is None:
                    continue
                _cands.append(f"{c} | has_cfg={(c / 'config.json').exists()} "
                              f"readable={cfgmod._readable_config(c)} writable={cfgmod._writable(c)}")
            (_d / "geo_startup.log").write_text(
                f"config_path={cfgmod.config_path()}\n"
                f"welcomed={self.cfg.welcomed} api_key_len={len(self.cfg.api_key)} "
                f"amap_len={len(self.cfg.amap_key)} baidu_len={len(self.cfg.baidu_key)}\n"
                + "\n".join(_cands) + "\n",
                encoding="utf-8")
        except Exception:
            pass
        self.image_path: Path | None = None
        self.preview_photo = None
        self.evidence_photo = None
        self._src_image: Image.Image | None = None
        self.report: dict | None = None
        self.worker: threading.Thread | None = None
        self.q: queue.Queue = queue.Queue()
        self.cancel_flag = threading.Event()
        self._log_lines: list[str] = []
        self._logo_img = None
        # 候选列表 / 卫星图切图的状态。放这儿一次性建好：以前分散在 start() 和
        # _show_ranked() 里懒建，任何一处在建之前被回调读到就得靠 getattr 兜底。
        self._ranked: list[dict] = []
        self._active_rank = 0
        self._active_coord = None
        self._map_cache: dict[int, str] = {}
        self._map_pending: set[int] = set()
        self._map_busy = False
        self._run_seq = 0
        self.report_callback_exception = self._on_callback_error

        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._pump_job = self.after(120, self._pump)
        self.after(90, lambda: _dark_titlebar(self))
        # 拖拽 + 粘贴：这两条路以前都没有，而"把图拖进来"是这类工具最自然的起手式
        self._drop_ready = dnd.enable_file_drop(self, self._on_drop, logger=self.log)
        if not self._drop_ready:
            self.log("拖拽没挂上（可继续用「选图」或 Ctrl+V 粘贴）。", "warn")
        for seq in ("<Control-v>", "<Control-V>", "<<Paste>>"):
            try:
                self.bind(seq, self._paste_image)
            except Exception:
                pass
        self.after(260, self._maybe_cleanup_runs)
        if not self.cfg.ready:
            self.log("还没配置 API Key。点右上角「设置」填入 DeepSeek Key 后开始。", "warn")
        self.after(420, self._maybe_welcome)

    # ------------------------------------------------------------ 尺寸
    def px(self, v) -> int:
        return int(round(v * self.scale))

    # ------------------------------------------------------------ 布局
    def _build(self) -> None:
        self._header()

        foot = tk.Frame(self, bg=BG, height=self.px(50))
        foot.pack(side="bottom", fill=X)
        foot.pack_propagate(False)
        self._footer(foot)

        body = tk.Frame(self, bg=BG)
        body.pack(fill=BOTH, expand=True, padx=self.px(18), pady=(0, self.px(6)))
        body.columnconfigure(0, weight=0, minsize=self.px(372))
        body.columnconfigure(1, weight=1)
        body.rowconfigure(0, weight=1)

        self._left(body)
        self._right(body)

    def _header(self) -> None:
        head = tk.Frame(self, bg=BG, height=self.px(74))
        head.pack(fill=X)
        head.pack_propagate(False)

        logo = tk.Label(head, bg=BG, bd=0)
        try:
            p = asset_path("logo.png")
            if p.exists():
                with Image.open(p) as _im:
                    im = _im.convert("RGBA")
                size = self.px(36)
                im = im.resize((size, size), Image.LANCZOS)
                self._logo_img = ImageTk.PhotoImage(im)
                logo.configure(image=self._logo_img)
        except Exception:
            pass
        logo.pack(side=LEFT, padx=(self.px(22), self.px(12)))

        tbox = tk.Frame(head, bg=BG)
        tbox.pack(side=LEFT)
        tk.Label(tbox, text="GeoLocator", font=FONTS["title"], fg=TEXT, bg=BG).pack(anchor="w")
        tk.Label(tbox, text="照片地理定位 · 本地取证 + 模型推理", font=FONTS["tiny"],
                 fg=TEXT_3, bg=BG).pack(anchor="w", pady=(self.px(2), 0))

        by = self.px(19)
        self.btn_settings = Btn(head, "设置", self.open_settings, kind="ghost")
        self.btn_settings.pack(side=RIGHT, padx=(0, self.px(22)), pady=by)
        self.btn_history = Btn(head, "历史", self.open_history, kind="ghost")
        self.btn_history.pack(side=RIGHT, padx=(0, self.px(8)), pady=by)
        self.btn_stop = Btn(head, "停止", self.stop, kind="ghost", height=36)
        self.btn_stop.pack(side=RIGHT, padx=(0, self.px(8)), pady=by)
        self.btn_stop.configure(state="disabled")
        self.btn_start = Btn(head, "开始定位", self.start, kind="primary")
        self.btn_start.pack(side=RIGHT, padx=(0, self.px(8)), pady=by)
        self.btn_pick = Btn(head, "选择图片", self.pick, kind="solid")
        self.btn_pick.pack(side=RIGHT, padx=(0, self.px(8)), pady=by)

    def _left(self, body) -> None:
        col = tk.Frame(body, bg=BG)
        col.grid(row=0, column=0, sticky="nsew", padx=(0, self.px(14)))
        col.columnconfigure(0, weight=1)
        col.rowconfigure(0, weight=1)

        card = Card(col, radius=16, padx=14, pady=14)
        card.grid(row=0, column=0, sticky="nsew")
        b = card.body
        b.columnconfigure(0, weight=1)
        b.rowconfigure(1, weight=1)

        hdr = tk.Frame(b, bg=SURFACE)
        hdr.grid(row=0, column=0, sticky="ew")
        tk.Label(hdr, text="照片预览", font=FONTS["h2"], fg=TEXT, bg=SURFACE).pack(side=LEFT)
        self.chip_size = Chip(hdr, "", fg=TEXT_3, fill=SURFACE_2)
        self.chip_size.pack(side=RIGHT)

        self.preview = ImagePanel(b, radius=12, on_click=self.pick,
                                  empty=("点击选择照片（也可拖进来 / Ctrl+V）",
                                         "JPG · PNG · HEIC · WEBP · BMP · TIFF"))
        self.preview.grid(row=1, column=0, sticky="nsew", pady=(self.px(12), 0))

        # 取证摘要：让左栏不至于空一大片，也让关键数字一眼可见。
        # 高度按「7 行 + 拍摄参数可能换行」留：原来 248 只够 6 行，
        # 加了「拍摄参数」那行后坐标/线索会被卡片裁掉。
        info = Card(col, radius=16, padx=16, pady=12, height=300)
        info.grid(row=1, column=0, sticky="ew", pady=(self.px(12), 0))
        ib = info.body
        ib.columnconfigure(1, weight=1)
        tk.Label(ib, text="取证摘要", font=FONTS["h2"], fg=TEXT, bg=SURFACE).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, self.px(8)))
        self.info = {}
        for i, key in enumerate(("文件", "尺寸", "相机信息", "拍摄参数",
                                 "OCR 文字", "线索 / 候选", "坐标"), start=1):
            tk.Label(ib, text=key, font=FONTS["tiny"], fg=TEXT_3, bg=SURFACE, anchor="w",
                     width=8).grid(row=i, column=0, sticky="w", pady=self.px(2))
            v = tk.Label(ib, text="—", font=FONTS["small"], fg=TEXT_2, bg=SURFACE, anchor="w",
                         justify="left", wraplength=self.px(214))
            v.grid(row=i, column=1, sticky="w", pady=self.px(2))
            self.info[key] = v
        # 兼容旧调用点
        self.file_label = self.info["文件"]

    def _set_info(self, key: str, value: str) -> None:
        lbl = self.info.get(key)
        if lbl is not None:
            lbl.configure(text=value)

    # ------------------------------------------------------------ 详细地址
    def _set_addr(self, it: dict | None) -> None:
        """把结论（或某个候选）的地址挂到坐标下面。

        地址链是"国家 省 市 区 街道 门牌"，比"大雁塔"三个字有用得多：
        真要靠它找过去，缺一级都不行。取不到就留一个破折号，不编。
        """
        a = it.get("address") if isinstance(it, dict) else None
        txt = ""
        coarse = bool(isinstance(a, dict) and a.get("coarse"))
        if isinstance(a, dict):
            txt = " ".join(a.get("chain") or []) or str(a.get("text") or "")
            poi = str(a.get("poi") or "")
            near = a.get("near") or []
            if coarse:
                # 只到省级时别假装自己是门牌号：加"大致范围"，并且是灰的
                txt = f"大致范围：{txt}" if txt else ""
            elif poi and poi not in txt:
                txt = f"{txt}（{poi}）"
            elif not poi and near and a.get("source") != "photon":
                # 高德没给建筑名时，最近的 POI 往往正是那栋楼/那个景点。
                # photon 的 name 常常是"兜率"这种殿名，宁可不说。
                txt = f"{txt} · 附近 {near[0]}"
        self._addr_full = txt
        self.lbl_addr.configure(fg=(TEXT_3 if coarse else (TEXT_2 if txt else TEXT_3)))
        if txt:
            self._refit_addr()
        else:
            self.lbl_addr.configure(text="—")

    def _refit_addr(self, e=None) -> None:
        full = getattr(self, "_addr_full", "")
        w = self.lbl_addr.winfo_width()
        if not full or w <= 1:
            return
        txt = _fit(full, FONTS["small"], max(40, w - 2))
        if txt != self.lbl_addr.cget("text"):
            self.lbl_addr.configure(text=txt)

    def _copy_addr(self) -> None:
        full = getattr(self, "_addr_full", "")
        if not full:
            return
        self.clipboard_clear()
        self.clipboard_append(full)
        self.log(f"已复制地址：{full}", "ok")

    def _right(self, body) -> None:
        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)

        top = tk.Frame(right, bg=BG)
        top.grid(row=0, column=0, sticky="ew")
        self.tabs = Tabs(top, ["定位结论", "证据明细", "运行日志"], on_change=self._switch)
        self.tabs.pack(side=LEFT)
        self.lbl_badge = Chip(top, "", fg=TEXT_3, fill=SURFACE)
        self.lbl_badge.pack(side=RIGHT, padx=(0, self.px(2)))

        stack = tk.Frame(right, bg=BG)
        stack.grid(row=1, column=0, sticky="nsew", pady=(self.px(12), 0))
        stack.rowconfigure(0, weight=1)
        stack.columnconfigure(0, weight=1)

        self.p_result = tk.Frame(stack, bg=BG)
        self.p_evid = tk.Frame(stack, bg=BG)
        self.p_log = tk.Frame(stack, bg=BG)
        for p in (self.p_result, self.p_evid, self.p_log):
            p.grid(row=0, column=0, sticky="nsew")

        self._page_result(self.p_result)
        self._page_evidence(self.p_evid)
        self._page_log(self.p_log)
        self.p_result.tkraise()

    def _page_result(self, p) -> None:
        p.columnconfigure(0, weight=1)
        p.rowconfigure(2, weight=3)
        p.rowconfigure(3, weight=2)

        # --- 结论文卡片
        card = Card(p, radius=16, padx=18, pady=13, height=150)
        card.grid(row=0, column=0, sticky="ew")
        b = card.body
        b.columnconfigure(0, weight=1)
        b.rowconfigure(3, weight=1)

        top = tk.Frame(b, bg=SURFACE)
        top.grid(row=0, column=0, sticky="ew")
        self.lbl_name = tk.Label(top, text="等待定位…", font=FONTS["h1"], fg=TEXT_2,
                                 bg=SURFACE, anchor="w")
        self.lbl_name.pack(side=LEFT)
        self.lbl_conclusion = self.lbl_name  # 兼容旧调用名
        self.chip_level = Chip(top, "待定位", fg=TEXT_3, fill=SURFACE_2)
        self.chip_level.pack(side=RIGHT)

        self.lbl_coord = tk.Label(b, text="—", font=FONTS["mono"], fg=TEXT_3, bg=SURFACE, anchor="w")
        self.lbl_coord.grid(row=1, column=0, sticky="w", pady=(self.px(6), 0))

        # 详细地址：坐标只有机器看得懂，地名又太粗，这一行才是"人怎么找过去"
        self._addr_full = ""
        self.lbl_addr = tk.Label(b, text="", font=FONTS["small"], fg=TEXT_2, bg=SURFACE,
                                 anchor="w", cursor="hand2")
        # ew：地址比"待定位"长得多，只给 w 时标签按内容自然宽，会被裁掉的短版锁死宽度
        self.lbl_addr.grid(row=2, column=0, sticky="ew", pady=(self.px(4), 0))
        self.lbl_addr.bind("<Configure>", self._refit_addr)
        self.lbl_addr.bind("<Button-1>", lambda e: self._copy_addr())

        self.conf_row = tk.Frame(b, bg=SURFACE)
        self.conf_row.grid(row=3, column=0, sticky="sw", pady=(self.px(8), 0))

        # --- 地图链接
        lrow = tk.Frame(p, bg=BG)
        lrow.grid(row=1, column=0, sticky="ew", pady=(self.px(12), 0))
        self.link_buttons: list[Btn] = []
        for name, wd in (("OSM", 62), ("高德", 62), ("Google", 76), ("Esri 卫星", 88)):
            btn = Btn(lrow, name, lambda n=name: self.open_map(n), kind="chip",
                      width=wd, height=30, padx=10,
                      disabled_hint=lambda: self.log(
                          "这几个按钮要等定位出坐标后才会点亮；当前结论没有精确坐标，无法复制地图链接。"
                          "先选一张照片跑完定位，或换一张能定位到具体地点的照片。", "warn"))
            btn.pack(side=LEFT, padx=(0, self.px(8)))
            btn.configure(state="disabled")
            self.link_buttons.append(btn)
        # 「复制链接」：一键复制推荐地图（高德，国内可正常打开）的链接
        copy_btn = Btn(lrow, "复制链接", lambda: self.open_map("高德"), kind="chip",
                       width=72, height=30, padx=10)
        copy_btn.pack(side=LEFT, padx=(self.px(6), 0))
        copy_btn.configure(state="disabled")
        self.link_buttons.append(copy_btn)

        # --- 证据地图 + 候选列表（并排）
        self.row_map = tk.Frame(p, bg=BG)
        self.row_map.grid(row=2, column=0, sticky="nsew", pady=(self.px(12), 0))
        self.row_map.columnconfigure(0, weight=3)
        self.row_map.rowconfigure(0, weight=1)

        mcard = Card(self.row_map, radius=16, padx=12, pady=12, height=220)
        mcard.grid(row=0, column=0, sticky="nsew")
        mb = mcard.body
        mb.columnconfigure(0, weight=1)
        mb.rowconfigure(1, weight=1)
        mh = tk.Frame(mb, bg=SURFACE)
        mh.grid(row=0, column=0, sticky="ew", pady=(0, self.px(10)))
        tk.Label(mh, text="证据地图", font=FONTS["h2"], fg=TEXT, bg=SURFACE).pack(side=LEFT)
        self.chip_geo = Chip(mh, "卫星影像", fg=TEXT_3, fill=SURFACE_2)
        self.chip_geo.pack(side=RIGHT)
        # 回验做完才能切换查看对比图，没做就根本不显示这个按钮
        self._verify_view = False
        self.btn_verify = Btn(mh, "看回验", lambda: self._toggle_verify(), kind="chip",
                              width=64, height=24, padx=9)
        self.ev_canvas = ImagePanel(mb, radius=10, dashed=False, show_icon=False,
                                    dotted=True, on_click=self.open_evidence,
                                    empty=("定位完成后显示卫星证据图", "圆圈 = 模型给出的误差范围"))
        self.ev_canvas.grid(row=1, column=0, sticky="nsew")

        # --- 候选（默认隐藏：只有一个答案时不占地方）
        self.alt_card = Card(self.row_map, radius=16, padx=14, pady=12, height=220)
        self.alt_card.grid(row=0, column=1, sticky="nsew", padx=(self.px(12), 0))
        ab = self.alt_card.body
        ab.columnconfigure(0, weight=1)
        ab.rowconfigure(1, weight=1)
        ah = tk.Frame(ab, bg=SURFACE)
        ah.grid(row=0, column=0, sticky="ew", pady=(0, self.px(8)))
        tk.Label(ah, text="候选排行", font=FONTS["h2"], fg=TEXT, bg=SURFACE).pack(side=LEFT)
        self.chip_alt = Chip(ah, "", fg=TEXT_3, fill=SURFACE_2)
        self.chip_alt.pack(side=RIGHT)
        # 一个个点着看卫星图太慢，四个候选并排一次看完更接近人脑的做法
        self.btn_compare = Btn(ah, "并排对比", self.open_compare, kind="chip",
                               width=72, height=24, padx=9)
        self.alt_list = tk.Frame(ab, bg=SURFACE)
        self.alt_list.grid(row=1, column=0, sticky="nsew")
        # 选中项的理由：行里只有名字和分数，为什么排这个位置得单独说一句
        self.lbl_alt_note = tk.Label(ab, text="", font=FONTS["tiny"], fg=TEXT_3, bg=SURFACE,
                                     anchor="nw", justify="left", wraplength=280)
        self.lbl_alt_note.grid(row=2, column=0, sticky="ew", pady=(self.px(6), 0))
        ab.bind("<Configure>", lambda e: self.lbl_alt_note.configure(
            wraplength=max(120, e.width - 6)))
        self.alt_rows: list[AltRow] = []
        self.alt_card.grid_remove()
        self.row_map.columnconfigure(1, weight=0)

        # --- 说明
        ecard = Card(p, radius=16, padx=14, pady=10, height=150)
        ecard.grid(row=3, column=0, sticky="nsew", pady=(self.px(12), 0))
        eb = ecard.body
        eb.columnconfigure(0, weight=1)
        eb.rowconfigure(1, weight=1)
        ehead = tk.Frame(eb, bg=SURFACE)
        ehead.grid(row=0, column=0, sticky="ew", pady=(0, self.px(6)))
        tk.Label(ehead, text="推理说明", font=FONTS["h2"], fg=TEXT, bg=SURFACE).pack(side=LEFT)
        tk.Label(ehead, text="", font=FONTS["tiny"], fg=TEXT_3, bg=SURFACE).pack(side=RIGHT)

        wrap = tk.Frame(eb, bg=SURFACE)
        wrap.grid(row=1, column=0, sticky="nsew")
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        # wrap="char"：说明是中文长句，中间没有空格。用 word 换行时整段 CJK 会被当成
        # 一个"超长单词"，前面的 "4 条" 这种半截 token 就被顶到单独一行，看着像漏字。
        self.txt_expl = tk.Text(wrap, height=2, wrap="char", font=FONTS["small"], relief="flat",
                                bg=SURFACE, fg=TEXT_2, insertbackground=TEXT,
                                selectbackground=ACCENT_DIM, borderwidth=0, highlightthickness=0,
                                padx=0, pady=0, spacing2=2)
        self.txt_expl.grid(row=0, column=0, sticky="nsew")
        sb3 = _vscroll(wrap, self.txt_expl)
        sb3.grid(row=0, column=1, sticky="ns")
        self.txt_expl.insert("1.0", "定位完成后，这里会给出判断依据、证据链和进一步验证的建议。")
        self.txt_expl.configure(state="disabled")

    def _page_evidence(self, p) -> None:
        card = Card(p, radius=16, padx=6, pady=6)
        card.pack(fill=BOTH, expand=True)
        b = card.body
        b.columnconfigure(0, weight=1)
        b.rowconfigure(0, weight=1)
        self.txt_ev = tk.Text(b, wrap="word", font=FONTS["mono_s"], relief="flat", bg=SURFACE,
                              fg=TEXT_2, insertbackground=TEXT, selectbackground=ACCENT_DIM,
                              borderwidth=0, highlightthickness=0, padx=10, pady=8)
        sb = _vscroll(b, self.txt_ev)
        self.txt_ev.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

    def _page_log(self, p) -> None:
        card = Card(p, radius=16, padx=6, pady=6)
        card.pack(fill=BOTH, expand=True)
        b = card.body
        b.columnconfigure(0, weight=1)
        b.rowconfigure(0, weight=1)
        self.txt_log = tk.Text(b, wrap="word", font=FONTS["mono_s"], relief="flat", bg=SURFACE,
                               fg="#B8C2D4", insertbackground=TEXT, selectbackground=ACCENT_DIM,
                               borderwidth=0, highlightthickness=0, padx=12, pady=10,
                               spacing1=1, spacing3=2)
        sb = _vscroll(b, self.txt_log)
        self.txt_log.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")
        self.txt_log.tag_configure("info", foreground="#B8C2D4")
        self.txt_log.tag_configure("warn", foreground=WARN)
        self.txt_log.tag_configure("error", foreground=ERR)
        self.txt_log.tag_configure("ok", foreground=OK)

    def _footer(self, foot) -> None:
        self.lbl_stage = tk.Label(foot, text="就绪", font=FONTS["tiny"], fg=TEXT_3, bg=BG, anchor="w")
        self.lbl_stage.pack(side=LEFT, padx=(self.px(22), 0))

        self.pbar = Progress(foot, width=220, height=5)
        self.pbar.pack(side=RIGHT, padx=(0, self.px(10)), pady=self.px(22))
        self.lbl_pct = tk.Label(foot, text="", font=FONTS["mono_s"], fg=TEXT_3, bg=BG, width=5,
                                anchor="e")
        self.lbl_pct.pack(side=RIGHT, padx=(0, self.px(22)))

    def _switch(self, i: int) -> None:
        {0: self.p_result, 1: self.p_evid, 2: self.p_log}[i].tkraise()

    # ------------------------------------------------------------ 生命周期
    def destroy(self) -> None:
        try:
            if getattr(self, "_pump_job", None):
                self.after_cancel(self._pump_job)
                self._pump_job = None
        except Exception:
            pass
        super().destroy()

    def _on_close(self) -> None:
        if self.worker and self.worker.is_alive():
            if not messagebox.askyesno("还在定位", "定位还没跑完，现在退出会中断。确定退出吗？"):
                return
            self.cancel_flag.set()
        self.destroy()

    # ------------------------------------------------------------ 消息
    def log(self, msg: str, level: str = "info") -> None:
        self.q.put(("log", (msg, level)))

    def _do_log(self, msg: str, level: str) -> None:
        clean = "".join(ch for ch in str(msg) if ch == "\n" or ch == "\t" or ord(ch) >= 32)
        self.txt_log.insert(END, clean + "\n", level)
        self.txt_log.see(END)

    def _on_callback_error(self, exc_type, exc, tb) -> None:
        import traceback

        txt = "".join(traceback.format_exception(exc_type, exc, tb))
        try:
            self._do_log(f"界面内部错误：{exc_type.__name__}: {exc}", "error")
            self.lbl_stage.configure(text="出错了")
        except Exception:
            pass
        try:
            from datetime import datetime

            with (cfgmod.config_dir() / "GeoLocator.log").open("a", encoding="utf-8") as fh:
                fh.write(f"\n[{datetime.now().isoformat(timespec='seconds')}] 界面回调异常:\n{txt}\n")
        except Exception:
            pass

    # ------------------------------------------------------------ 选图
    def pick(self) -> None:
        # 运行中换图等于流水线跑到一半换了输入文件；和拖拽/粘贴两条入口一样先挡（B6）
        if self.worker and self.worker.is_alive():
            self.log("正在定位中，先停下再换图", "warn")
            return
        p = filedialog.askopenfilename(
            title="选择要定位的照片",
            initialdir=self.cfg.last_dir or str(Path.home()),
            filetypes=[("图片", "*.jpg *.jpeg *.png *.webp *.heic *.heif *.bmp *.tif *.tiff"),
                       ("全部", "*.*")],
        )
        if not p:
            return
        self._use_image(Path(p))

    def _use_image(self, path: Path, remember: bool = True) -> None:
        """选图 / 拖拽 / 粘贴三条入口共用。"""
        try:
            if not path.exists():
                self.log(f"文件不存在：{path}", "warn")
                return
            if path.suffix.lower() not in PIC_EXT:
                self.log(f"不是支持的图片格式：{path.suffix}", "warn")
                return
        except Exception:
            return
        # 扩展名对但内容坏的图会在预览加载时才炸：不回滚的话文件名显示着新图、
        # 画布还是旧图，下一次「开始定位」还会拿坏文件去跑（B7）
        prev_path, prev_name = self.image_path, self.file_label.cget("text")
        self.image_path = path
        if remember:
            self.cfg.last_dir = str(path.parent)
            cfgmod.save(self.cfg)
        self.file_label.configure(text=path.name)
        if not self._load_preview():
            self.image_path = prev_path
            self.file_label.configure(text=prev_name)
            self.log(f"图片打不开，已还原上一张：{path.name}", "warn")
            return
        self.log(f"已选择：{path}")

    def _on_drop(self, paths: list[str]) -> None:
        if self.worker and self.worker.is_alive():
            self.log("正在定位中，先停下再换图", "warn")
            return
        for raw in paths:
            p = Path(str(raw))
            if p.suffix.lower() in PIC_EXT:
                self._use_image(p)
                return
        self.log("拖进来的不是图片文件", "warn")

    def _paste_image(self, _=None) -> None:
        """Ctrl+V：从剪贴板拿图片。

        截图工具复制的是位图（没有文件路径），得先落盘才能进流水线；
        从资源管理器"复制文件"时拿到的是路径列表，直接用。
        """
        if self.worker and self.worker.is_alive():
            return
        try:
            data = ImageGrab.grabclipboard()
        except Exception as exc:
            self.log(f"读剪贴板失败：{exc}", "warn")
            return
        if data is None:
            self.log("剪贴板里没有图片", "warn")
            return
        if isinstance(data, list):
            for raw in data:
                p = Path(str(raw))
                if p.suffix.lower() in PIC_EXT and p.exists():
                    self._use_image(p)
                    return
            self.log("剪贴板里是文件，但没有图片", "warn")
            return
        try:
            # 配置目录可能整体只读（域环境/杀软把 %APPDATA% 设成只读），
            # 粘贴写死 config_dir() 时会永远失败——落去确实能写的数据目录（B7）
            out = cfgmod.writable_data_dir() / "pasted"
            out.mkdir(parents=True, exist_ok=True)
            from datetime import datetime

            p = out / f"paste_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            data.convert("RGB").save(p)
            self._use_image(p, remember=False)
        except Exception as exc:
            self.log(f"粘贴的图片保存失败：{exc}", "warn")

    @staticmethod
    def _runs_stat() -> tuple[int, int]:
        """(次数, 字节数)。算大小是为了让"该不该清"有个具体数字，而不是只报次数。

        只数带 report.json 的运行目录——跟「历史」窗口列出来的口径一致。
        以前这里数的是所有子目录，提示会说"已 27 次"，点开历史却只有 20 条。
        """
        root = cfgmod.runs_root()
        if not root.exists():
            return 0, 0
        n = 0
        size = 0
        for d in root.iterdir():
            if not d.is_dir() or not (d / "report.json").exists():
                continue
            n += 1
            for f in d.rglob("*"):
                try:
                    if f.is_file():
                        size += f.stat().st_size
                except Exception:
                    continue
        return n, size

    @staticmethod
    def _clean_old_runs(keep: int) -> int:
        """删掉最旧的运行目录，只留最近 keep 次。返回删除条数。"""
        import shutil

        root = cfgmod.runs_root()
        if not root.exists():
            return 0
        # 只按「有报告」的目录排序/保留，和 _runs_stat、历史列表同一口径，
        # 否则会出现"提示 27 条、删完还剩 7 个空目录"的错位
        dirs = sorted([d for d in root.iterdir()
                       if d.is_dir() and (d / "report.json").exists()],
                      key=lambda d: d.stat().st_mtime, reverse=True)
        dropped = 0
        for d in dirs[keep:]:
            try:
                shutil.rmtree(d, ignore_errors=True)
                dropped += 1
            except Exception:
                continue
        return dropped

    def _maybe_cleanup_runs(self) -> None:
        """历史目录只增不减的问题：默认**只提示不删**。

        启动时静默删别人的历史是很危险的——用户可能正想回去看上周那次结果，
        而"腾空间"这件事并不急在这一秒。所以默认只在超过阈值时提醒一句，
        真正的删除交给「历史」窗口里那一下点击（或设置里显式开启自动清理）。
        """
        try:
            # 0 = 永不自动清理（设置页写明的语义）；or 0 别把 0 又顶成 20
            keep = int(getattr(self.cfg, "keep_runs", 20) or 0)
        except Exception:
            keep = 20
        if keep <= 0:
            return
        try:
            n, size = self._runs_stat()
            mb = size / (1024 * 1024)
            if n <= keep:
                return
            if bool(getattr(self.cfg, "auto_clean", False)):
                dropped = self._clean_old_runs(keep)
                if dropped:
                    self.log(f"已自动清理 {dropped} 次旧运行记录（保留最近 {keep} 次）", "warn")
                return
            self.log(f"历史记录已 {n} 次 / {mb:.0f}MB。点右上角「历史」可以查看或一键清理，"
                     f"只保留最近 {keep} 次。", "warn")
        except Exception:
            pass

    def _maybe_welcome(self) -> None:
        if getattr(self.cfg, "welcomed", False):
            return
        if self.report is not None or (self.worker and self.worker.is_alive()):
            return
        # 自动化测试里不弹模态窗（会挡住脚本对界面的直接操作）
        if Path(str(sys.argv[0] or "")).name.lower().startswith("test_"):
            return
        WelcomeDialog(self)

    def _load_preview(self) -> bool:
        """加载预览并回填取证摘要；打不开返回 False，调用方据此回滚选图状态（B7）。"""
        if not self.image_path:
            return False
        try:
            im = imaging.open_image(self.image_path)
            self._src_image = im
            self.preview.set_image(im)
            self.chip_size.set(f"{im.width}×{im.height}", fg=TEXT_2)
            self.file_label.configure(text=self.image_path.name, fg=TEXT_2)
            self._set_info("尺寸", f"{im.width} × {im.height}")
            try:
                ex = imaging.exif_report(self.image_path)
            except Exception:
                ex = {}
            cam_txt, detail = imaging.exif_headline(ex)
            self._set_info("相机信息", cam_txt)
            self._set_info("拍摄参数", detail)
            return True
        except Exception as exc:
            messagebox.showerror("打不开图片", str(exc))
            return False

    # ------------------------------------------------------------ 运行
    def stop(self) -> None:
        self.cancel_flag.set()
        self.lbl_stage.configure(text="正在停止…")
        self.log("正在停止…", "warn")

    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            return
        if not self.image_path:
            messagebox.showinfo("先选图片", "请先选择一张照片。")
            return
        if not self.cfg.ready:
            if not messagebox.askyesno("没有 API Key", "还没配置 DeepSeek API Key。\n现在只做本地取证，不给定位结论。要继续吗？"):
                self.open_settings()
                return
        elif not self.cfg.api_key.startswith("sk-") and messagebox.askyesno(
            # 填了但不是 DeepSeek 的 Key（最常见：把百度/高德地图的 Key 贴进来），
            # 跑完只会得到 401，不如开跑前就说清楚
            "这把 Key 可能不对",
            f"API Key 不以 sk- 开头（{len(self.cfg.api_key)} 个字符），"
            "DeepSeek 的 Key 一律以 sk- 开头。\n"
            "现在跑大概率会得到 401，只能给出本地取证结果。\n\n要去设置里改吗？",
        ):
            self.open_settings()
            return
        self.cancel_flag.clear()
        self.report = None
        # 每次运行发一个序号：上一轮还在飞的取瓦片 / done 任务回来时靠它认出来，
        # 过期的整条丢掉，别画到新画布上、别覆盖新状态（B2）
        self._run_seq = getattr(self, "_run_seq", 0) + 1
        # 清掉上一轮的候选行 / 地图缓存：不然运行中还能点旧候选、把旧图切回来（B6）
        self._show_ranked({}, {})
        self.pbar["value"] = 0
        self.lbl_pct.configure(text="")
        self.lbl_stage.configure(text="准备中…")
        self.lbl_badge.set("")
        self.btn_start.configure(state="disabled")
        self.btn_pick.configure(state="disabled")
        self.btn_settings.configure(state="disabled")
        # 运行中开历史 = _finish 覆盖整页 + 让任务停不掉，入口直接禁用（B2）
        self.btn_history.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.txt_log.delete("1.0", END)
        self.txt_ev.delete("1.0", END)
        self._set_expl("")
        self.lbl_name.configure(text="正在定位…", fg=TEXT_2)
        self.lbl_coord.configure(text="—", fg=TEXT_3)
        self._set_addr(None)
        self.chip_level.set("分析中", fg=ACCENT, fill=ACCENT_DIM)
        for w in self.conf_row.winfo_children():
            w.destroy()
        self.ev_canvas.set_empty(ImagePanel.EMPTY_MAP)
        self.ev_canvas.set_image(None)
        for b in self.link_buttons:
            b.configure(state="disabled")
        for k in ("OCR 文字", "线索 / 候选"):
            self._set_info(k, "—")

        # runs_root() 找不到可写目录会抛 RuntimeError（只读介质/杀软锁目录）：
        # 按钮已经切到运行态了，这里必须 _enable() 回滚，否则界面永久卡在"准备中"（B6）
        try:
            runs_root = cfgmod.runs_root()
            runs_root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self.log(f"运行记录目录不可用，无法开始：{exc}", "error")
            self.lbl_stage.configure(text="启动失败")
            self._enable()
            return
        img = self.image_path
        seq = self._run_seq   # done/crash 回来时认得出是哪一轮的（B2）

        def work():
            try:
                rep = pipeline.run(
                    img,
                    self.cfg,
                    runs_root,
                    on_log=lambda m, l="info": self.log(m, l),
                    on_progress=lambda p, s="": self.q.put(("prog", (p, s))),
                    cancel=self.cancel_flag.is_set,
                )
                self.q.put(("done", (seq, rep)))
            except Exception as exc:
                import traceback

                self.q.put(("crash", (seq, f"{exc}\n{traceback.format_exc()}")))

        self.worker = threading.Thread(target=work, daemon=True)
        self.worker.start()

    def _pump(self) -> None:
        """轮询后台消息。

        每条消息独立兜底：一条处理坏了（老报告字段怪、控件状态异常）只记
        日志、继续下一条——绝不能把整个轮询链带停，否则日志/进度/done 全部
        冻结、按钮停在禁用态，只能杀进程（B1）。after(120) 重排挪进 finally，
        任何路径（含 TclError）都保证轮询续上。
        """
        try:
            while True:
                try:
                    kind, payload = self.q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_msg(kind, payload)
                except tk.TclError:
                    # 窗口/控件已经没了（正在销毁）：剩下的消息也不必处理了。
                    # finally 仍会重排；真销毁时 after 自己抛 TclError，被吃掉即可
                    break
                except Exception as exc:
                    try:
                        self._do_log(f"界面消息处理失败（{kind}）：{exc}", "error")
                    except Exception:
                        pass
        finally:
            try:
                self._pump_job = self.after(120, self._pump)
            except tk.TclError:
                pass

    def _handle_msg(self, kind, payload) -> None:
        if kind == "log":
            self._do_log(*payload)
        elif kind == "prog":
            p, s = payload
            self.pbar["value"] = p
            self.lbl_pct.configure(text=f"{int(p)}%")
            if s:
                self.lbl_stage.configure(text=s)
        elif kind == "done":
            seq, rep = payload
            # done 也带运行序号：上一轮的完成消息会把新一轮的界面整页覆盖掉
            # （用户中途换图重跑、或载入了历史之后才姗姗来迟），对不上就丢（B2）
            if seq != getattr(self, "_run_seq", 0):
                return
            self._finish(rep)
        elif kind == "crash":
            seq, txt = payload
            if seq != getattr(self, "_run_seq", 0):
                return
            self._do_log("内部错误：\n" + txt, "error")
            self.lbl_stage.configure(text="出错了")
            self._enable()
        elif kind == "map":
            self._map_busy = False
            seq, rank, path = payload
            # 上一轮运行的取图任务：开跑时序号会 +1，对不上就整条丢掉。
            # 连 pending 都不能清——里面可能是新一轮同一候选的在途请求，
            # 清了会让同一候选被重复发请求、两张图写同一个文件（B7）
            if seq != getattr(self, "_run_seq", 0):
                return
            pending = getattr(self, "_map_pending", None)
            if isinstance(pending, set):
                pending.discard(rank)
            if path:
                # 上一轮运行的图别画到这一轮上：两轮的证据图同名但内容不同。
                # report 为空说明这一轮还在跑（没有任何候选图能合法回来），一律丢。
                work_dir = (self.report or {}).get("work_dir")
                if not work_dir or Path(path).parent != Path(work_dir):
                    return
            if rank != getattr(self, "_active_rank", 0):
                # 用户已经切到别的候选：这张过期的图不画。但不能就这么算了——
                # 刚才那次点击可能被"正在取图"挡掉过，这里把当前候选的图补上。
                active = getattr(self, "_active_rank", 0)
                ranked = getattr(self, "_ranked", [])
                if 0 <= active < len(ranked):
                    self._load_map(active, ranked[active])
                return
            if path and Path(path).exists():
                self._map_cache[rank] = path
                try:
                    self.ev_canvas.set_image(_open_rgb(path))
                    self.chip_geo.set(f"卫星影像 · 候选{rank + 1}", fg=TEXT_2)
                except Exception:
                    self.chip_geo.set("卫星影像", fg=TEXT_3)
            else:
                self.chip_geo.set("没取到瓦片", fg=WARN)

    def _enable(self) -> None:
        self.btn_start.configure(state="normal")
        self.btn_pick.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.btn_settings.configure(state="normal")
        self.btn_history.configure(state="normal")   # 与 start() 的禁用配对（B2）

    def _set_expl(self, text: str) -> None:
        self.txt_expl.configure(state="normal")
        self.txt_expl.delete("1.0", END)
        self.txt_expl.insert("1.0", text)
        self.txt_expl.configure(state="disabled")

    @staticmethod
    def _conf_band(v) -> tuple[str, str, str]:
        """置信度 → (档位, 前景色, 底色)。

        只给"95%"会让人当成"95% 的概率就是这里"，而模型的实际含义要弱得多。
        配一个高/中/低的词，再把颜色分三档，误读会少很多。
        """
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return ("—", TEXT_3, SURFACE_2)
        if v >= 0.8:
            return ("高", OK, "#0E2C1F")
        if v >= 0.55:
            return ("中", WARN, "#2E2412")
        return ("低", TEXT_2, SURFACE_2)

    def _finish(self, rep: dict, from_history: bool = False) -> None:
        # 先把整份报告收口（B3）：后面遍布裸下标 / 乘法 / 比较，字段类型一不对
        # 就在最后一步崩——旧版本、手改的 report.json 都从历史入口喂得进来
        rep = _norm_report(rep)
        self.report = rep
        if from_history:
            # 从历史里点进来：把原图也接回去，用户可以就着这张图直接重跑
            img = rep.get("image")
            try:
                if img and Path(str(img)).exists():
                    self.image_path = Path(str(img))
                    self.file_label.configure(text=self.image_path.name)
                    self._load_preview()
            except Exception:
                pass
        self._enable()
        final = (rep.get("final") or {}).get("final") or {}
        coarse = bool(final.get("coarse"))    # 只到省/大区的粗结论，显示方式不一样
        level_map = {"country": "国家", "region": "地区", "city": "城市", "district": "区县",
                     "street": "街道", "building": "建筑"}

        if rep.get("cancelled"):
            self.lbl_name.configure(text="已停止", fg=TEXT_2)
            self.lbl_coord.configure(text="没有产出结论，重跑一次即可", fg=TEXT_3)
            self._set_addr(None)
            self.chip_level.set("已停止", fg=TEXT_3, fill=SURFACE_2)
            self.lbl_stage.configure(text="已停止")
            self.log(f"报告已保存：{rep.get('work_dir')}", "ok")
        else:
            name = final.get("name") or "未定"
            level = level_map.get(final.get("level", ""), final.get("level", "") or "未知层级")
            conf = final.get("confidence")
            band, band_fg, band_bg = self._conf_band(conf)
            conf_txt = f"{band} {conf * 100:.0f}%" if band != "—" else "—"
            self.lbl_name.configure(text=name, fg=TEXT)
            if coarse:
                # 层级名要跟着说人话：这里的意思是"只知道在哪个省/大区"
                level = {"province": "省级", "area": "大区"}.get(final.get("coarse"), "国别")
                # 粗结论的 40% 跟"某栋楼 40%"不是一个意思，别让它显示成一个可信度
                self.chip_level.set(f"{level} · 大致范围", fg=ACCENT, fill=ACCENT_DIM)
            else:
                self.chip_level.set(f"{level} · {conf_txt}", fg=band_fg, fill=band_bg)
            self.lbl_stage.configure(text="完成")
            self.pbar["value"] = 100
            self.lbl_pct.configure(text="100%")

        lat, lon = _fnum(final.get("lat")), _fnum(final.get("lon"))
        if lat is not None and lon is not None:
            if coarse:
                # 省中心只是示意点，用高亮色会让人以为是拍摄点
                self.lbl_coord.configure(
                    text=f"{geoctx.fmt_coord(lat, lon)} · 省级中心，仅示意", fg=TEXT_3)
            else:
                self.lbl_coord.configure(text=geoctx.fmt_coord(lat, lon), fg=ACCENT_HI)
            self._set_info("坐标", f"{lat:.5f}, {lon:.5f}" + ("（省级中心）" if coarse else ""))
            self._set_addr(final)
            if not rep.get("cancelled"):
                # 粗结论（省/大区中心）也允许打开外部地图看大致位置，
                # 不强制禁用——之前禁用会让用户觉得"按钮点不动"。
                for b in self.link_buttons:
                    b.configure(state="normal")
            mode_txt = {"text": "文本推理", "vision": "模型看图"}.get(rep.get("mode", ""), "")
            # 反搜结果里存的是 similar_count（张数），不是 similar 列表——
            # 读错键的时候这个徽章一直是空的，看起来像"反搜没跑"
            rev_ev = (rep.get("evidence") or {}).get("reverse") or {}
            n_sim = rev_ev.get("similar_count") or len(rev_ev.get("similar") or [])
            n_ver = len((rep.get("verify") or {}).get("items") or [])
            # 退到别家才有结果时要说一声，否则"相似图 12 张"看不出换过引擎
            eng_raw = str(rev_ev.get("engine") or "")
            if "+" in eng_raw:
                eng_tag = f"（{eng_raw.count('+') + 1} 家）"
            else:
                eng_tag = {"bing": "（必应）", "sogou": "（搜狗）", "so360": "（360）"}.get(eng_raw, "")
            bits = [
                x
                for x in (
                    mode_txt,
                    f"相似图 {n_sim} 张{eng_tag}" if n_sim else "",
                    f"回验 {n_ver} 候选" if n_ver else "",
                )
                if x
            ]
            self.lbl_badge.set(" · ".join(bits) if bits else "")
        elif not rep.get("cancelled"):
            if coarse:
                self.lbl_coord.configure(text="坐标未定（没能收窄到具体地点）", fg=TEXT_3)
                self._set_addr(final)      # 有省名就把"大致范围"挂上
            else:
                self.lbl_coord.configure(text="没有可用坐标", fg=TEXT_3)
                self._set_addr(None)
            self._set_info("坐标", "—")

        # 各级置信度
        for w in self.conf_row.winfo_children():
            w.destroy()
        conf_all = (rep.get("final") or {}).get("confidence") or {}
        if isinstance(conf_all, dict):
            for k, v in conf_all.items():
                if not isinstance(v, (int, float)) or isinstance(v, bool):
                    continue
                band, band_fg, band_bg = self._conf_band(v)
                Chip(
                    self.conf_row,
                    f"{level_map.get(k, k)} {v * 100:.0f}%",
                    fg=band_fg,
                    fill=band_bg,
                ).pack(side=LEFT, padx=(0, self.px(6)))

        # 说明 + 证据链
        expl = (rep.get("final") or {}).get("explanation", "")
        chain = (rep.get("final") or {}).get("evidence_chain") or []
        nxt = (rep.get("final") or {}).get("next_steps") or []
        parts = [expl] if expl else []
        if chain:
            parts.append("证据链\n" + "\n".join(f"· {c}" for c in chain))
        if nxt:
            parts.append("进一步验证\n" + "\n".join(f"· {c}" for c in nxt))
        # 卫星回验：这是唯一做过实地比对的一环，结论的可信度主要看它
        ver = rep.get("verify") or {}
        if ver.get("enabled") and ver.get("items"):
            vrows = []
            for it in ver["items"]:
                row = f"· {it['id']}. {it['name']} — 吻合度 {it['score'] * 100:.0f}%"
                if it.get("mismatch"):
                    row += f"（{it['mismatch']}）"
                vrows.append(row)
            if ver.get("verdict"):
                vrows.append(f"· 结论：{ver['verdict']}")
            parts.append("卫星回验\n" + "\n".join(vrows))
        self._set_expl("\n\n".join(parts) or "（模型没有给出说明）")

        # 回验对比图的入口按钮
        if ver.get("enabled") and ver.get("sheet") and Path(ver["sheet"]).exists():
            self._verify_view = False
            if not self.btn_verify.winfo_ismapped():
                self.btn_verify.pack(side=RIGHT, padx=(0, self.px(8)))
        else:
            self._verify_view = False
            self.btn_verify.pack_forget()

        # 证据地图
        ev = rep.get("evidence_map")
        if ev and Path(ev).exists():
            try:
                self.ev_canvas.set_image(_open_rgb(ev))
                self.chip_geo.set("卫星影像", fg=TEXT_2)
            except Exception:
                self.ev_canvas.set_image(None)
        else:
            if coarse and not rep.get("cancelled"):
                # 只到省/大区时没有可信的点，画哪都是误导
                self.ev_canvas.set_empty(("这次没有可信的坐标，画不出证据图",
                                          "只知道大致在哪个省/大区，指不到具体位置"))
            else:
                self.ev_canvas.set_empty(ImagePanel.EMPTY_MAP)
            self.ev_canvas.set_image(None)

        # 候选列表：只有两个以上才出现（一个答案时不占地方）
        self._show_ranked(rep, final)

        self.txt_ev.delete("1.0", END)
        self.txt_ev.insert("1.0", json.dumps(rep, ensure_ascii=False, indent=2, default=str))

        ev = rep.get("evidence") or {}
        ocr_n = len(ev.get("ocr") or [])
        self._set_info("OCR 文字", f"{ocr_n} 行" if ocr_n else "无文字 / 未启用")
        r1 = (rep.get("llm") or {}).get("round1") or {}
        clues = r1.get("clues") or []
        cands = r1.get("candidates") or []
        if clues or cands:
            self._set_info("线索 / 候选", f"{len(clues)} 条 / {len(cands)} 个")
        if rep.get("errors"):
            # 只报"有 N 条错误"等于没说；把第一条真正的原因抬到日志里
            self.log(f"{rep['errors'][0]}（共 {len(rep['errors'])} 条，其余见证据明细）", "error")
        if from_history:
            self.log(f"已载入历史记录：{rep.get('work_dir')}", "ok")
        elif not rep.get("cancelled"):
            self.log(f"报告已保存：{rep.get('work_dir')}", "ok")

    # ------------------------------------------------------------ 候选列表
    LEVELS = {"country": "国家", "region": "地区", "city": "城市", "district": "区县",
              "street": "街道", "building": "建筑"}

    def _show_ranked(self, rep: dict, final: dict) -> None:
        """画出候选列表；只有一个候选就收起整块。"""
        # 省/市/区县只代表"大致范围"，跟具体地点并排会显得"市"比"某栋楼"更可信
        ADMIN = {"country", "region", "city", "district"}
        ranked = [r for r in (rep.get("ranked") or [])
                  if r.get("lat") is not None and str(r.get("level")) not in ADMIN]
        if not ranked and final.get("name") and final.get("lat") is not None \
                and str(final.get("level")) not in ADMIN:
            ranked = [{
                "name": final.get("name", ""), "lat": final.get("lat"), "lon": final.get("lon"),
                "level": final.get("level", ""), "confidence": final.get("confidence") or 0.0,
                "reason": "", "origin": "首选", "sat": None,
            }]
        self._ranked = ranked
        self._active_rank = 0
        self._active_coord = (ranked[0]["lat"], ranked[0]["lon"]) if ranked else None
        self._map_cache = {}
        # 正在取图的候选（同一候选不重复发请求；但换候选必须能立刻发新的）
        self._map_pending = set()
        self._map_busy = False

        for w in self.alt_list.winfo_children():
            w.destroy()
        self.alt_rows = []
        if len(ranked) < 2:
            self.alt_card.grid_remove()
            self.row_map.columnconfigure(1, weight=0)
            try:
                self.btn_compare.pack_forget()
            except Exception:
                pass
            return

        self.alt_card.grid()
        self.row_map.columnconfigure(1, weight=2)
        self.chip_alt.set(f"{len(ranked)} 个")
        if not self.btn_compare.winfo_ismapped():
            self.btn_compare.pack(side=RIGHT, padx=(0, self.px(6)))
        for i, it in enumerate(ranked[:5]):
            row = AltRow(self.alt_list, i, it, self._pick_ranked, active=(i == 0))
            row.pack(fill=X, pady=(0, self.px(5)))
            self.alt_rows.append(row)
        self.lbl_alt_note.configure(text=self._note_text(ranked[0]))
        if rep.get("ranked_certain") is False:
            self.log(f"列出 {len(ranked)} 个候选：把握不足以只给一个，都摆出来让你判断", "info")

    def _pick_ranked(self, row) -> None:
        if getattr(self, "_active_rank", 0) == row.index:
            # 再点一次当作"重试取图"：上一次可能因为别的候选还在取图而被丢掉
            if row.index and row.index not in (getattr(self, "_map_cache", {}) or {}):
                self._load_map(row.index, row.item)
            return
        self._active_rank = row.index
        for r in self.alt_rows:
            r.set_active(r is row)
        self._show_place(row.item)
        self._load_map(row.index, row.item)

    def _note_text(self, it: dict) -> str:
        """一行候选的"凭什么"。卫星回验做过就带上分数，没做就不提，别编。"""
        bits = []
        if isinstance(it.get("support"), int) and it["support"] > 0:
            bits.append(f"{it['support']} 条来源标题支持")
        if it.get("fallback"):
            bits.append("只有识图标签支持，来源标题零票")
        if isinstance(it.get("sat"), (int, float)):
            bits.append(f"卫星回验 {it['sat'] * 100:.0f}%")
        reason = str(it.get("reason") or "").strip()
        if reason:
            bits.append(reason)
        if not bits:
            bits.append("模型没有写理由")
        # 别在中文之间夹空格：Tk 的 Label 是词级折行，遇到空格会先把前半句顶成一行，
        # "理由：4 条来源…" 就被拆成"理由：4"+"条来源…"，看着像漏字。
        txt = "理由：" + "，".join(bits)
        return re.sub(r"\s+(?=[\u4e00-\u9fff])|(?<=[\u4e00-\u9fff])\s+", "", txt)

    def _show_place(self, it: dict) -> None:
        conf = it.get("confidence") or 0.0
        lv = self.LEVELS.get(it.get("level", ""), it.get("level") or "未知")
        band, band_fg, band_bg = self._conf_band(conf)
        self.lbl_name.configure(text=it.get("name") or "未定", fg=TEXT)
        self.chip_level.set(f"{lv} · {band} {conf * 100:.0f}%" if band != "—" else lv,
                            fg=band_fg, fill=band_bg)
        self.lbl_alt_note.configure(text=self._note_text(it))
        lat, lon = _fnum(it.get("lat")), _fnum(it.get("lon"))
        if lat is None or lon is None:
            self.lbl_coord.configure(text="这个候选没有坐标", fg=TEXT_3)
            self._set_addr(None)
            return
        self._active_coord = (lat, lon)
        self.lbl_coord.configure(text=geoctx.fmt_coord(lat, lon), fg=ACCENT_HI)
        self._set_info("坐标", f"{lat:.5f}, {lon:.5f}")
        self._set_addr(it)
        for b in self.link_buttons:
            b.configure(state="normal")
        if it.get("reason"):
            self.lbl_stage.configure(text=f"候选 {self._active_rank + 1}：{it['reason']}"[:60])

    def _load_map(self, rank: int, it: dict) -> None:
        """把卫星图切到这个候选。瓦片有缓存，第二次点基本是瞬时的。"""
        if rank == 0:                       # 首选的图流水线已经画好了
            ev = (self.report or {}).get("evidence_map")
            if ev and Path(ev).exists():
                try:
                    self.ev_canvas.set_image(_open_rgb(ev))
                    self.chip_geo.set("卫星影像", fg=TEXT_2)
                    return
                except Exception:
                    pass
        path = getattr(self, "_map_cache", {}).get(rank)
        if path and Path(path).exists():
            self.ev_canvas.set_image(_open_rgb(path))
            self.chip_geo.set(f"卫星影像 · 候选{rank + 1}", fg=TEXT_2)
            return
        # 不能因为"别的候选还在取图"就整段跳过：那样用户切到候选 3 时，候选 2 的图
        # 回来会被判为过期丢掉，而 3 的请求根本没发出去——地图就永远停在旧图上。
        # 改成按候选登记"正在取"：同一候选不重复发，换候选立刻发新的。
        pending = getattr(self, "_map_pending", None)
        if not isinstance(pending, set):
            pending = set()
            self._map_pending = pending
        if rank in pending:
            return
        lat, lon = it.get("lat"), it.get("lon")
        if lat is None or lon is None:
            return
        work = (self.report or {}).get("work_dir")
        if not work:
            return
        pending.add(rank)
        self._map_busy = True
        self.chip_geo.set("取瓦片…", fg=TEXT_3)
        rad = geoctx.error_radius(it.get("level", "city"))
        out = Path(work) / f"evidence_map_c{rank + 1}.jpg"
        tiles = cfgmod.config_dir() / "tiles"
        seq = getattr(self, "_run_seq", 0)   # 回来时要认得出这是哪一轮的图

        def job() -> None:
            try:
                import requests

                s = requests.Session()
                s.headers["User-Agent"] = "GeoLocator/ui"
                # 瓦片请求也要走配置代理（和 pipeline / CompareDialog 一致）：
                # 需代理的网络里不设就是"没取到瓦片"且无提示（B5）
                if getattr(self.cfg, "proxies", None):
                    s.proxies = self.cfg.proxies
                zoom = imaging.zoom_for_radius(float(lat), rad)
                p = imaging.evidence_map(float(lat), float(lon), out, tiles, s, zoom=zoom,
                                         tiles=2 if zoom >= 15 else 1, radius_m=rad)
                self.q.put(("map", (seq, rank, str(p) if p else "")))
            except Exception:
                self.q.put(("map", (seq, rank, "")))

        threading.Thread(target=job, daemon=True).start()

    def _toggle_verify(self) -> None:
        """在「卫星证据图」和「回验对比图」之间切换。"""
        rep = self.report or {}
        ver = rep.get("verify") or {}
        sheet = ver.get("sheet")
        if not sheet or not Path(sheet).exists():
            return
        self._verify_view = not self._verify_view
        try:
            if self._verify_view:
                self.ev_canvas.set_image(_open_rgb(sheet))
                self.chip_geo.set("回验对比", fg=TEXT_2)
                self.btn_verify.set_text("看卫星图")
            else:
                ev = rep.get("evidence_map")
                self.ev_canvas.set_image(_open_rgb(ev) if ev and Path(ev).exists() else None)
                self.chip_geo.set("卫星影像", fg=TEXT_2)
                self.btn_verify.set_text("看回验")
        except Exception as exc:
            self.log(f"切换回验视图失败：{exc}", "warn")

    def open_evidence(self) -> None:
        # 打开的是屏幕上正显示的那张（可能是候选 2/3 的卫星图，也可能是回验对比图）
        rank = getattr(self, "_active_rank", 0)
        cand = (getattr(self, "_map_cache", {}) or {}).get(rank)
        path = cand if cand and Path(cand).exists() else (self.report or {}).get("evidence_map")
        if path and Path(path).exists():
            try:
                os.startfile(path)  # noqa: S606 - 打开本地图片，路径由程序自己生成
            except Exception as exc:
                # 关联程序被删/无关联时 startfile 会抛，别让异常打进回调兜底（B7）
                messagebox.showerror("打不开", str(exc), parent=self)

    def open_map(self, which: str) -> None:
        # 地图按钮 = 复制该地图源的链接到剪贴板（用户环境打不开浏览器，干脆改成复制，最稳）。
        # 用户在候选列表里点过别的，就以当前查看的那个为准，否则链接会和屏幕上的地名对不上。
        coord = getattr(self, "_active_coord", None)
        if coord:
            lat, lon = coord
        else:
            final = ((self.report or {}).get("final") or {}).get("final") or {}
            lat, lon = final.get("lat"), final.get("lon")
        if lat is None or lon is None:
            self.log("还没有可用坐标，无法复制地图链接", "warn")
            return
        try:
            lat_f, lon_f = float(lat), float(lon)
        except (TypeError, ValueError) as exc:
            self.log(f"坐标数据异常，无法复制地图链接：{exc}", "warn")
            return
        try:
            url = geoctx.map_links(lat_f, lon_f)[which]
        except KeyError:
            self.log(f"未知的地图源：{which}", "warn")
            return
        # 剪贴板必须在主线程操作（Tk 非线程安全），这里本来就是主线程事件回调里调用的
        try:
            self.clipboard_clear()
            self.clipboard_append(url)
            copied = True
        except Exception as exc:  # noqa: BLE001
            copied = False
            self.log(f"复制到剪贴板失败：{exc}", "warn")
        if copied:
            self._toast("已复制到粘贴板", f"「{which}」地图链接")
            self.log(f"已复制「{which}」地图链接到剪贴板：{url}", "ok")
            if which in ("Google", "OSM"):
                self.log("提示：Google / OSM 在部分网络（如中国大陆）可能被拦，"
                         "打不开时优先用「高德」或「Esri 卫星」。", "info")
        else:
            # 复制也失败：弹窗里直接给链接文本，用户手动复制
            self._toast("复制失败，请手动复制", f"「{which}」：{url}")
            self.log(f"复制失败，请手动复制：{url}", "warn")

    def _toast(self, title: str, detail: str = "") -> None:
        """轻量提示弹窗：显示后 5 秒自动关闭（用户要求：点完出弹窗说已复制到粘贴板）。"""
        # 先关掉上一次的，避免连点堆一堆弹窗
        try:
            if getattr(self, "_toast_win", None) and self._toast_win.winfo_exists():
                self._toast_win.destroy()
        except Exception:
            pass
        top = tk.Toplevel(self)
        top.overrideredirect(True)
        top.attributes("-topmost", True)
        top.configure(bg=SURFACE, highlightthickness=1, highlightbackground="#2A3340")
        pad = self.px(14)
        inner = tk.Frame(top, bg=SURFACE, padx=pad, pady=pad)
        inner.pack()
        tk.Label(inner, text="✓ " + title, font=FONTS["body_b"], fg="#39D98A", bg=SURFACE).pack(anchor="w")
        if detail:
            tk.Label(inner, text=detail, font=FONTS["tiny"], fg=TEXT_2, bg=SURFACE,
                     wraplength=self.px(300), justify="left").pack(anchor="w", pady=(self.px(4), 0))
        # 定位到主窗口底部居中上方
        self.update_idletasks()
        w = top.winfo_reqwidth()
        h = top.winfo_reqheight()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - w) // 2)
        y = self.winfo_rooty() + self.winfo_height() - h - self.px(36)
        top.geometry(f"+{x}+{y}")
        self._toast_win = top
        top.after(5000, lambda: self._safe_destroy(top))

    @staticmethod
    def _safe_destroy(top) -> None:
        try:
            if top.winfo_exists():
                top.destroy()
        except Exception:
            pass

    def open_settings(self) -> None:
        SettingsDialog(self)

    def open_history(self) -> None:
        HistoryDialog(self)

    def open_compare(self) -> None:
        ranked = getattr(self, "_ranked", [])
        rep = self.report or {}
        if len(ranked) < 2 or not rep.get("image"):
            self.log("候选不足两个，没法并排对比", "warn")
            return
        CompareDialog(self, ranked[:4], Path(str(rep["image"])),
                      Path(str(rep.get("work_dir") or cfgmod.runs_root())))


# ---------------------------------------------------------------- 历史
class HistoryDialog(tk.Toplevel):
    """最近几次运行：缩略图 + 地名 + 时间，点一条就把那次的结论重新载进主界面。

    以前跑完只有一句"报告已保存：某个时间戳目录"，想找上一次的结果只能去翻文件系统。
    """

    def __init__(self, master: "App") -> None:
        super().__init__(master, bg=BG)
        self.app = master
        self.scale = getattr(master, "scale", 1.0)
        self.title("历史记录")
        self.transient(master)
        self.grab_set()
        aw, ah, ax, ay = work_area()
        if not aw or not ah:
            aw, ah, ax, ay = (master.winfo_screenwidth(), master.winfo_screenheight(), 0, 0)
        w, h = min(self.px(640), int(aw * 0.9)), min(self.px(600), int(ah * 0.9))
        self.geometry(f"{w}x{h}+{ax + (aw - w) // 2}+{ay + (ah - h) // 2}")
        self.after(60, lambda: _dark_titlebar(self))

        head = tk.Frame(self, bg=BG)
        head.pack(fill=X, padx=self.px(22), pady=(self.px(18), self.px(10)))
        tk.Label(head, text="历史记录", font=FONTS["h1"], fg=TEXT, bg=BG).pack(side=LEFT)
        self.lbl_count = tk.Label(head, text="", font=FONTS["tiny"], fg=TEXT_3, bg=BG)
        self.lbl_count.pack(side=RIGHT)

        # 底部按钮区先 pack(side=bottom)：后注册的组件在空间不足时先被牺牲
        btns = tk.Frame(self, bg=BG)
        btns.pack(side="bottom", fill=X, padx=self.px(22), pady=self.px(16))
        Btn(btns, "打开记录目录", self._open_dir, kind="ghost", height=34).pack(side=LEFT)
        Btn(btns, "清理旧记录", self._prune, kind="ghost", height=34).pack(
            side=LEFT, padx=(self.px(8), 0))
        Btn(btns, "清空历史", self._clear, kind="ghost", height=34).pack(
            side=LEFT, padx=(self.px(8), 0))
        Btn(btns, "关闭", self.destroy, kind="primary", height=34).pack(side=RIGHT)

        wrap = tk.Frame(self, bg=SURFACE)
        wrap.pack(fill=BOTH, expand=True, padx=self.px(22))
        wrap.columnconfigure(0, weight=1)
        wrap.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(wrap, bg=SURFACE, highlightthickness=0, bd=0)
        self.inner = tk.Frame(self.canvas, bg=SURFACE)
        vs = tk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vs.set)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vs.grid(row=0, column=1, sticky="ns")
        win = self.canvas.create_window((0, 0), window=self.inner, anchor="nw")
        self.inner.bind("<Configure>",
                        lambda e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>",
                         lambda e: self.canvas.itemconfigure(win, width=e.width))
        # 绑在窗口自己身上而不是 bind_all：窗口关掉后全局绑定还在，
        # 下一次滚轮就会去调一个已经销毁的 canvas，控制台刷 TclError。
        self.bind("<MouseWheel>", self._wheel)

        self._thumbs: list = []
        self._load()

    def px(self, v) -> int:
        return int(round(v * self.scale))

    def _wheel(self, e) -> None:
        try:
            self.canvas.yview_scroll(int(-e.delta / 120), "units")
        except Exception:
            pass

    def _runs(self) -> list[Path]:
        root = cfgmod.runs_root()
        if not root.exists():
            return []
        out = []
        for d in root.iterdir():
            if d.is_dir() and (d / "report.json").exists():
                try:
                    out.append((d.stat().st_mtime, d))
                except Exception:
                    continue
        return [d for _, d in sorted(out, reverse=True, key=lambda x: x[0])]

    def _load(self) -> None:
        for kid in self.inner.winfo_children():
            kid.destroy()
        self._thumbs = []
        runs = self._runs()
        self.lbl_count.configure(text=f"{len(runs)} 次" if runs else "")
        if not runs:
            tk.Label(self.inner, text="还没有运行记录。定位一次之后再来看。",
                     font=FONTS["small"], fg=TEXT_3, bg=SURFACE).pack(pady=self.px(40))
            return
        for d in runs[:60]:
            try:
                rep = json.loads((d / "report.json").read_text(encoding="utf-8"))
            except Exception:
                continue
            final = (rep.get("final") or {}).get("final") or {}
            name = str(final.get("name") or "未定")
            conf = final.get("confidence")
            band = self.app._conf_band(conf)[0] if hasattr(self.app, "_conf_band") else ""
            when = str(rep.get("started") or "")[:16].replace("T", " ")
            img = rep.get("evidence_map") or rep.get("image") or ""
            row = tk.Frame(self.inner, bg=SURFACE, cursor="hand2")
            row.pack(fill=X, padx=self.px(10), pady=self.px(5))
            # 缩略图先占住固定大小的框：Label 在没图片时 width 的单位是"字符"，
            # 直接写像素值会让整行被撑成一条横幅
            tbox = tk.Frame(row, bg=SURFACE_2, width=self.px(88), height=self.px(66))
            tbox.pack(side=LEFT, padx=(0, self.px(10)))
            tbox.pack_propagate(False)
            thumb = tk.Label(tbox, bg=SURFACE_2)
            thumb.pack(fill=BOTH, expand=True)
            try:
                p = Path(str(img))
                if p.exists():
                    with Image.open(p) as im:
                        t = im.convert("RGB")
                        t.thumbnail((self.px(88), self.px(66)), Image.LANCZOS)
                        ph = ImageTk.PhotoImage(t)
                    self._thumbs.append(ph)
                    thumb.configure(image=ph, width=t.width, height=t.height)
            except Exception:
                pass
            info = tk.Frame(row, bg=SURFACE)
            info.pack(side=LEFT, fill=X, expand=True)
            l1 = tk.Label(info, text=f"{name}  {band}", font=FONTS["small"], fg=TEXT, bg=SURFACE,
                          anchor="w")
            l1.pack(fill=X)
            l2 = tk.Label(info, text=f"{when} · {d.name}", font=FONTS["tiny"], fg=TEXT_3,
                          bg=SURFACE, anchor="w")
            l2.pack(fill=X)
            # 整行（含文字）都要能点：只绑容器的话，点在字上没反应，很像坏了
            for w in (row, thumb, info, l1, l2):
                w.bind("<Button-1>", lambda e, dd=d: self._open(dd))

    def _busy(self) -> bool:
        """定位还在跑。运行中动历史 = 载入会砸掉运行状态、清理会删掉正在写的目录。"""
        w = getattr(self.app, "worker", None)
        return bool(w and w.is_alive())

    def _open(self, d: Path) -> None:
        # 运行中载入历史：_finish 会把整页覆盖掉、任务从此停不掉（B2）
        if self._busy():
            messagebox.showinfo("正在定位", "定位还在跑，等它结束（或点「停止」）再看历史。",
                                parent=self)
            return
        try:
            rep = json.loads((d / "report.json").read_text(encoding="utf-8"))
        except Exception as exc:
            messagebox.showerror("打不开", str(exc), parent=self)
            return
        # 载入历史也算换了一代上下文：序号 +1，上一轮在飞的 done/map 全部作废，
        # 不许再覆盖这份刚载入的报告（B2）
        self.app._run_seq = getattr(self.app, "_run_seq", 0) + 1
        self.app._finish(rep, from_history=True)
        self.destroy()

    def _open_dir(self) -> None:
        try:
            p = cfgmod.runs_root()
            p.mkdir(parents=True, exist_ok=True)
            os.startfile(str(p))  # noqa: S606
        except Exception as exc:
            # 与 SettingsDialog._open_runs_dir 同一套收口（B7）
            messagebox.showerror("打不开", str(exc), parent=self)

    def _prune(self) -> None:
        """只保留最近 keep_runs 次。删之前把条数和体积说清楚。"""
        # 运行中清理可能删掉正在写入的运行目录（B2）
        if self._busy():
            messagebox.showinfo("正在定位", "定位还在跑，等它结束再清理历史。", parent=self)
            return
        runs = self._runs()
        try:
            keep = int(getattr(self.app.cfg, "keep_runs", 20) or 0)
        except Exception:
            keep = 20
        if keep <= 0:
            # 0 = 永不自动清理：显式点「清理」也无从删起，说清楚而不是默默删 0 条
            messagebox.showinfo("无需清理", "「历史保留次数」当前是 0 = 永不清理，没有可删的旧记录。\n"
                                          "想按次数清理，先把设置里的保留次数改成具体数字。",
                                parent=self)
            return
        keep = max(1, keep)
        if len(runs) <= keep:
            messagebox.showinfo("无需清理", f"现在只有 {len(runs)} 次记录，"
                                         f"不超过保留上限 {keep} 次。", parent=self)
            return
        n, size = self.app._runs_stat()
        drop = len(runs) - keep
        if not messagebox.askyesno(
            "清理旧记录",
            f"共 {n} 次记录，约 {size / (1024 * 1024):.0f}MB。\n"
            f"将删除最旧的 {drop} 次，保留最近 {keep} 次。\n\n"
            "删掉的是报告、证据图和原图副本，不可恢复。继续？",
            parent=self,
        ):
            return
        dropped = self.app._clean_old_runs(keep)
        self.app.log(f"已清理 {dropped} 次旧记录，保留最近 {keep} 次", "warn")
        self._load()

    def _clear(self) -> None:
        # 运行中清空会把正在写入的运行目录一起删掉（B2）
        if self._busy():
            messagebox.showinfo("正在定位", "定位还在跑，等它结束再清空历史。", parent=self)
            return
        runs = self._runs()
        if not runs:
            return
        if not messagebox.askyesno("清空历史", f"删除全部 {len(runs)} 次运行记录？\n"
                                             "报告和证据图都会被删掉，不可恢复。", parent=self):
            return
        import shutil

        for d in runs:
            shutil.rmtree(d, ignore_errors=True)
        self.app.log(f"已清空 {len(runs)} 次历史记录", "warn")
        self._load()


# ---------------------------------------------------------------- 并排对比
class CompareDialog(tk.Toplevel):
    """把原图和候选点的卫星图摆在一起。图在后台抓，窗口先出来，别让人干等。"""

    def __init__(self, master: "App", cands: list[dict], photo_path: Path,
                 work_dir: Path) -> None:
        super().__init__(master, bg=BG)
        self.app = master
        self.scale = getattr(master, "scale", 1.0)
        self.title("候选并排对比")
        self.transient(master)
        aw, ah, ax, ay = work_area()
        if not aw or not ah:
            aw, ah, ax, ay = (master.winfo_screenwidth(), master.winfo_screenheight(), 0, 0)
        w, h = min(self.px(980), int(aw * 0.94)), min(self.px(560), int(ah * 0.92))
        self.geometry(f"{w}x{h}+{ax + (aw - w) // 2}+{ay + (ah - h) // 2}")
        self.after(60, lambda: _dark_titlebar(self))

        self.lbl = tk.Label(self, text="正在抓候选点的卫星图…", font=FONTS["small"],
                            fg=TEXT_2, bg=BG, anchor="w")
        self.lbl.pack(fill=X, padx=self.px(20), pady=(self.px(14), self.px(8)))
        self.canvas = tk.Canvas(self, bg=SURFACE, highlightthickness=0, bd=0)
        self.canvas.pack(fill=BOTH, expand=True, padx=self.px(20))
        Btn(self, "关闭", self.destroy, kind="ghost", height=32).pack(
            anchor="e", padx=self.px(20), pady=self.px(14))
        self._photo_img = None
        self._sheet_path: Path | None = None
        self._result: list = []          # 后台线程只往这里塞结果，界面由主线程轮询更新
        self.canvas.bind("<Configure>", lambda e: self._paint())

        threading.Thread(target=self._build, args=(cands, photo_path, work_dir),
                         daemon=True).start()
        self.after(120, self._poll)

    def _poll(self) -> None:
        """主线程里消费后台结果。

        后台线程**不能**直接 self.after(...)：跨线程调 Tcl 属于未定义行为，
        轻则回调丢了（窗口一直停在"正在抓"），重则进程崩。
        """
        try:
            if self._result:
                kind, val = self._result.pop(0)
                if kind == "ok":
                    self.lbl.configure(text=f"参考照片 + {val} 个候选"
                                            "（A/B/C/D 与候选排行同一顺序）", fg=TEXT_2)
                    self._paint()
                else:
                    self.lbl.configure(text=str(val), fg=WARN)
            if self.winfo_exists():
                self.after(120, self._poll)
        except tk.TclError:
            return

    def px(self, v) -> int:
        return int(round(v * self.scale))

    def _build(self, cands: list[dict], photo_path: Path, work_dir: Path) -> None:
        session = None
        opened: list = []          # 打开的 PIL 图，finally 里统一 close（B7）
        try:
            import requests

            from . import imaging as im_mod

            photo = im_mod.open_image(photo_path)
            opened.append(photo)
            session = requests.Session()
            session.headers["User-Agent"] = "GeoLocator/ui"
            if getattr(self.app.cfg, "proxies", None):
                session.proxies = self.app.cfg.proxies
            tiles = cfgmod.config_dir() / "tiles"
            items = []
            for i, c in enumerate(cands):
                # 窗口关了就别再抓图：白费流量，抓完也没人看（B7）。
                # winfo_exists 在非主线程调用属灰色地带，但只读不写、代价极低，
                # 失败一律当作"窗口没了"直接收工
                try:
                    if not self.winfo_exists():
                        return
                except Exception:
                    return
                lat, lon = c.get("lat"), c.get("lon")
                if lat is None or lon is None:
                    continue
                try:
                    p = im_mod.satellite_patch(float(lat), float(lon),
                                               work_dir / "compare" / f"c{i}.jpg",
                                               tiles, session, zoom=16, tiles=1)
                except Exception:
                    p = None
                if not p:
                    continue
                img = im_mod.open_image(p)
                opened.append(img)
                items.append({"label": f"{chr(65 + i)}. {c.get('name', '')}",
                              "image": img})
            if not items:
                self._result.append(("err", "一个候选的卫星图都没抓到（可能没网）。"))
                return
            out = work_dir / "compare" / "user_compare.jpg"
            sheet = im_mod.compare_sheet(photo, items, out)
            self._sheet_path = Path(sheet) if sheet else None
            if self._sheet_path:
                self._result.append(("ok", len(items)))
            else:
                self._result.append(("err", "对比图生成失败"))
        except Exception as exc:
            self._result.append(("err", f"对比图生成失败：{exc}"))
        finally:
            # Session 持连接池、PIL 图持文件句柄，后台线程自己开的自己收（B7）
            try:
                if session is not None:
                    session.close()
            except Exception:
                pass
            for im in opened:
                try:
                    im.close()
                except Exception:
                    pass

    def _paint(self) -> None:
        if not self._sheet_path or not self._sheet_path.exists():
            return
        try:
            w = max(self.canvas.winfo_width(), 100)
            h = max(self.canvas.winfo_height(), 100)
            with Image.open(self._sheet_path) as im:
                src = im.convert("RGB")
            k = min(w / src.width, h / src.height)
            size = (max(1, int(src.width * k)), max(1, int(src.height * k)))
            img = src.resize(size, Image.LANCZOS)
            self._photo_img = ImageTk.PhotoImage(img)
            self.canvas.delete("all")
            self.canvas.create_image(w // 2, h // 2, image=self._photo_img)
        except Exception:
            pass


# ---------------------------------------------------------------- 首次使用
class WelcomeDialog(tk.Toplevel):
    """第一次打开时的说明。不填 Key 也能跑（只做本地取证），这件事必须说清楚。"""

    def __init__(self, master: "App") -> None:
        super().__init__(master, bg=BG)
        self.app = master
        self.scale = getattr(master, "scale", 1.0)
        self.title("欢迎使用 GeoLocator")
        self.transient(master)
        self.grab_set()
        aw, ah, ax, ay = work_area()
        if not aw or not ah:
            aw, ah, ax, ay = (master.winfo_screenwidth(), master.winfo_screenheight(), 0, 0)
        w = min(self.px(560), int(aw * 0.9))
        # 高度别卡得太紧：exe 与源码的字体测量有细微差别，430 在打包后刚好装不下、
        # 底部按钮区会被 pack 压扁，看起来就像"按钮太窄、文字溢出"（实测踩过）
        h = min(self.px(520), int(ah * 0.9))
        self.geometry(f"{w}x{h}+{ax + (aw - w) // 2}+{ay + (ah - h) // 2}")
        self.resizable(False, False)
        # 内容比窗口高就再加高（上限 94% 工作区），保证按钮区永远完整
        self.after(30, self._fit_height)
        self.protocol("WM_DELETE_WINDOW", self._ok)
        # 向导是模态的、盖在主窗口上；第一次用的人多半会往它身上拖，所以它也接拖放
        dnd.enable_file_drop(self, self._on_drop, logger=getattr(master, "log", None))
        self.after(60, lambda: _dark_titlebar(self))

        pad = self.px(26)
        # 底部按钮区必须最先 pack(side=bottom)：Tk 空间不足时牺牲的是后注册的
        # 组件，按钮区排在最后就整个被挤没了（实测：窗口加高了按钮照样消失）
        btns = tk.Frame(self, bg=BG)
        btns.pack(side="bottom", fill=X, padx=pad, pady=self.px(18))
        self._btns = btns
        # 按钮宽度不写死：写死 96px 时「先用起来」五个字放不下，会被裁掉
        self._btn_set = Btn(btns, "去设置", self._settings, kind="primary", height=34)
        self._btn_set.pack(side=RIGHT)
        self._btn_go = Btn(btns, "先用起来", self._ok, kind="ghost", height=34)
        self._btn_go.pack(side=RIGHT, padx=(0, self.px(8)))

        tk.Label(self, text="三步就能用", font=FONTS["h1"], fg=TEXT, bg=BG).pack(
            anchor="w", padx=pad, pady=(self.px(22), self.px(4)))
        tk.Label(self, text="照片只在本机做取证，联网部分需要你自己填 Key。",
                 font=FONTS["small"], fg=TEXT_2, bg=BG).pack(anchor="w", padx=pad)

        steps = [
            ("1", "填一个 DeepSeek Key", "platform.deepseek.com 申请，sk- 开头。不填也能跑，但只出取证结果、没有定位结论。"),
            ("2", "（建议）填高德 Key", "中文地名、楼栋、门牌主要靠它。百度 AK 可选。"),
            ("3", "选图或直接把图拖进来", "点「开始定位」，等 30~90 秒。"),
        ]
        for i, (n, title, desc) in enumerate(steps):
            row = tk.Frame(self, bg=BG)
            row.pack(fill=X, padx=pad, pady=(self.px(14) if i else self.px(18), 0))
            Chip(row, n, fg=TEXT, fill=SURFACE_3).pack(side=LEFT, anchor="n")
            box = tk.Frame(row, bg=BG)
            box.pack(side=LEFT, fill=X, expand=True, padx=(self.px(10), 0))
            tk.Label(box, text=title, font=FONTS["body"], fg=TEXT, bg=BG, anchor="w").pack(fill=X)
            tk.Label(box, text=desc, font=FONTS["tiny"], fg=TEXT_3, bg=BG, anchor="w",
                     justify="left", wraplength=self.px(430)).pack(fill=X)

        note = tk.Label(self, text="隐私：定位时照片会上传给 DeepSeek（读字/判断），"
                                   "开启反搜时还会提交给百度 / 搜狗 / 360 / 必应识图。\n敏感照片请自行评估。",
                        font=FONTS["tiny"], fg=WARN, bg=BG, anchor="w", justify="left",
                        wraplength=self.px(640))
        note.pack(fill=X, padx=pad, pady=(self.px(16), 0))

    def px(self, v) -> int:
        return int(round(v * self.scale))

    def _fit_height(self) -> None:
        """内容比窗口高就加高窗口（上限 94% 工作区），保证按钮区不被 pack 压扁。"""
        try:
            self.update_idletasks()
            aw, ah, ax, ay = work_area()
            if not aw or not ah:
                aw, ah, ax, ay = (self.winfo_screenwidth(), self.winfo_screenheight(), 0, 0)
            need = self.winfo_reqheight()
            w = self.winfo_width()
            # 高度按内容收紧：初始高度只是估计值，need 更小时别在底部留一大截死空白
            h = min(max(need + self.px(24), self.px(430)), int(ah * 0.94)) if ah else need
            self.geometry(f"{w}x{h}+{ax + (aw - w) // 2}+{ay + (ah - h) // 2}")
        except Exception:
            pass
        if os.environ.get("GEO_DEBUG"):
            self.after(400, lambda: self._dump_geom("400ms"))
            self.after(1200, lambda: self._dump_geom("1200ms"))

    def _dump_geom(self, tag: str) -> None:
        """GEO_DEBUG 用：把窗口/按钮的真实几何写到 fit_debug.log，用来判断是谁把谁压扁了。"""
        try:
            import ctypes as _ct
            try:
                _dpi = _ct.windll.user32.GetDpiForSystem()
            except Exception as _e:
                _dpi = f"ERR {_e}"
            try:
                _tkdpi = float(self.tk.call("tk", "scaling"))
            except Exception:
                _tkdpi = -1
            parts = [
                f"[{tag}] scale={self.scale} dpi={_dpi} tkscaling={round(_tkdpi, 3)}",
                f"req={self.winfo_reqheight()} win={self.winfo_width()}x{self.winfo_height()}",
                f"geom={self.geometry()}",
            ]
            for name in ("_btns", "_btn_set", "_btn_go"):
                wdg = getattr(self, name, None)
                if wdg is None:
                    parts.append(f"{name}=None")
                    continue
                try:
                    parts.append(
                        f"{name}={wdg.winfo_width()}x{wdg.winfo_height()}"
                        f"@{wdg.winfo_x()},{wdg.winfo_y()}"
                        f" mapped={wdg.winfo_ismapped()} req={wdg.winfo_reqheight()}")
                except Exception as e:
                    parts.append(f"{name}=ERR {e}")
            if getattr(sys, "frozen", False):
                log = Path(sys.executable).resolve().parent / "fit_debug.log"
            else:
                log = Path.cwd() / "fit_debug.log"
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(" ".join(parts) + "\n")
        except Exception:
            pass

    def _done(self) -> None:
        self.app.cfg.welcomed = True
        cfgmod.save(self.app.cfg)
        self.destroy()

    def _settings(self) -> None:
        self._done()
        self.app.open_settings()

    def _ok(self) -> None:
        self._done()

    def _on_drop(self, paths: list[str]) -> None:
        """向导期间把图拖进来：先关掉自己，再交给主窗口处理。"""
        self._done()
        self.app.after(0, lambda p=list(paths): self.app._on_drop(p))


# ---------------------------------------------------------------- 设置
class SettingsDialog(tk.Toplevel):
    def __init__(self, master: App) -> None:
        super().__init__(master, bg=BG)
        self.master_app = master
        self.cfg = master.cfg
        self.scale = getattr(master, "scale", 1.0)
        self.title("设置 · GeoLocator")
        w, h = self.px(700), self.px(740)
        aw, ah, ax, ay = work_area()
        if not aw or not ah:
            aw, ah, ax, ay = master.winfo_screenwidth(), master.winfo_screenheight(), 0, 0
        w = min(w, int(aw * 0.92))
        h = min(h, int(ah * 0.94))
        x = ax + max(0, (aw - w) // 2)
        y = ay + max(0, (ah - h) // 2 - self.px(8))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self.resizable(False, False)
        self.transient(master)
        self.grab_set()
        self.after(60, lambda: _dark_titlebar(self))

        head = tk.Frame(self, bg=BG)
        head.pack(fill=X, padx=self.px(24), pady=(self.px(20), self.px(14)))
        tk.Label(head, text="设置", font=FONTS["h1"], fg=TEXT, bg=BG).pack(side=LEFT)

        self.tabs = Tabs(self, ["模型", "视觉模型", "地理编码", "取证", "通用", "关于"],
                         on_change=self._switch)
        self.tabs.pack(anchor="w", padx=self.px(24))

        self.stack = tk.Frame(self, bg=BG)
        self.stack.pack(fill=BOTH, expand=True, padx=self.px(24), pady=(self.px(16), 0))
        self.stack.rowconfigure(0, weight=1)
        self.stack.columnconfigure(0, weight=1)

        self.pages = []
        for _ in range(6):
            f = tk.Frame(self.stack, bg=BG)
            f.grid(row=0, column=0, sticky="nsew")
            self.pages.append(f)

        self._page_model(self.pages[0])
        self._page_vision(self.pages[1])
        self._page_geo(self.pages[2])
        self._page_forensic(self.pages[3])
        self._page_general(self.pages[4])
        self._page_about(self.pages[5])
        self.pages[0].tkraise()

        btns = tk.Frame(self, bg=BG)
        # 先占住底部：内容一多，pack 会先满足前面的组件，把按钮挤出窗口
        btns.pack(side="bottom", fill=X, padx=self.px(24), pady=self.px(18), before=self.stack)
        Btn(btns, "保存", self.save, kind="primary", height=38).pack(side=RIGHT)
        Btn(btns, "取消", self.destroy, kind="ghost", height=38).pack(
            side=RIGHT, padx=(0, self.px(10)))

    # --- 工具
    def px(self, v):
        return int(round(v * self.scale))

    def _switch(self, i):
        self.pages[i].tkraise()

    def _entry(self, parent, var, show=""):
        """带内边距和聚焦高亮的输入框。tk.Entry 自身没有 padding，只能外面套一层。"""
        box = tk.Frame(parent, bg=SURFACE_2, highlightthickness=1,
                       highlightbackground=BORDER, highlightcolor=ACCENT)
        e = tk.Entry(box, textvariable=var, show=show, font=FONTS["body"], bg=SURFACE_2,
                     fg=TEXT, insertbackground=TEXT, relief="flat", bd=0, highlightthickness=0,
                     selectbackground=ACCENT_DIM, selectforeground=TEXT)
        e.pack(fill=X, padx=self.px(9), pady=self.px(6))
        e.bind("<FocusIn>", lambda _: box.configure(highlightbackground=ACCENT))
        e.bind("<FocusOut>", lambda _: box.configure(highlightbackground=BORDER))
        return box, e

    def _field(self, parent, row, label, var, hint="", show=""):
        tk.Label(parent, text=label, font=FONTS["small"], fg=TEXT_2, bg=BG, anchor="w").grid(
            row=row * 3, column=0, sticky="w", pady=(self.px(11) if row else 0, self.px(5)))
        box, e = self._entry(parent, var, show)
        box.grid(row=row * 3 + 1, column=0, sticky="ew")
        if hint:
            tk.Label(parent, text=hint, font=FONTS["tiny"], fg=TEXT_3, bg=BG, anchor="w").grid(
                row=row * 3 + 2, column=0, sticky="w", pady=(self.px(4), 0))
        return box, e

    def _set_enabled(self, box, entry, on: bool) -> None:
        entry.configure(state="normal" if on else "disabled",
                        disabledbackground="#141922", disabledforeground=TEXT_3)
        box.configure(highlightbackground=BORDER if on else "#1A1F29")

    def _check(self, parent, text, var, row=0):
        box_row = tk.Frame(parent, bg=BG)
        box_row.grid(row=row, column=0, sticky="w", pady=(0, self.px(8)))
        box = tk.Canvas(box_row, width=self.px(18), height=self.px(18), bg=BG, highlightthickness=0)
        box.pack(side=LEFT, padx=(0, self.px(9)))

        def draw():
            box.delete("all")
            on = bool(var.get())
            r = 5
            if on:
                rr(box, 1, 1, self.px(17), self.px(17), r, fill=ACCENT, outline="")
                box.create_line(self.px(5), self.px(9), self.px(8), self.px(12),
                                self.px(13), self.px(6), fill="#FFFFFF", width=2,
                                capstyle="round", joinstyle="round")
            else:
                rr(box, 1, 1, self.px(17), self.px(17), r, fill=SURFACE_2, outline=BORDER_2, width=1)

        def toggle(_=None):
            var.set(not var.get())
            draw()

        box.bind("<Button-1>", toggle)
        box.configure(cursor="hand2")
        lbl = tk.Label(box_row, text=text, font=FONTS["small"], fg=TEXT_2, bg=BG, anchor="w")
        lbl.pack(side=LEFT)
        lbl.bind("<Button-1>", toggle)
        lbl.configure(cursor="hand2")
        draw()
        var.trace_add("write", lambda *a: draw())

    def _segmented(self, parent, row, label, options, var, note=""):
        """一排互斥的小胶囊。Tk 原生 radiobutton 和这里的深色自绘风格不搭，自己拼一组。"""
        tk.Label(parent, text=label, font=FONTS["small"], fg=TEXT_2, bg=BG, anchor="w").grid(
            row=row, column=0, sticky="w", pady=(self.px(12), self.px(6)))
        bar = tk.Frame(parent, bg=BG)
        bar.grid(row=row + 1, column=0, sticky="w")
        pairs: list[tuple[Btn, str]] = []

        def paint() -> None:
            for btn, val in pairs:
                btn._kind = "primary" if var.get() == val else "ghost"
                btn._draw()

        def pick(val: str) -> None:
            var.set(val)
            paint()

        for val, text in options:
            btn = Btn(bar, text, kind="primary" if var.get() == val else "ghost",
                      height=30, padx=15)
            btn._cmd = lambda v=val: pick(v)  # noqa: B023 - 默认参数已固定
            btn.pack(side=LEFT, padx=(0, self.px(8)))
            pairs.append((btn, val))
        if note:
            tk.Label(parent, text=note, font=FONTS["tiny"], fg=TEXT_3, bg=BG, justify="left",
                     anchor="w", wraplength=self.px(610)).grid(
                row=row + 2, column=0, sticky="w", pady=(self.px(7), self.px(14)))
        return bar

    def _note(self, parent, text, fg=TEXT_3, row=0):
        tk.Label(parent, text=_wrap(text, FONTS["tiny"], self.px(600)), font=FONTS["tiny"],
                 fg=fg, bg=BG, justify="left", anchor="w").grid(
            row=row, column=0, sticky="w", pady=(self.px(14), 0))

    # --- 页面
    def _page_model(self, f) -> None:
        f.columnconfigure(0, weight=1)
        self.v_base = tk.StringVar(value=self.cfg.base_url)
        self.v_key = tk.StringVar(value=self.cfg.api_key)
        self.v_model = tk.StringVar(value=self.cfg.model)
        self.v_temp = tk.StringVar(value=str(self.cfg.temperature))
        self.v_timeout = tk.StringVar(value=str(self.cfg.timeout))

        def label(row, text):
            tk.Label(f, text=text, font=FONTS["small"], fg=TEXT_2, bg=BG, anchor="w").grid(
                row=row, column=0, sticky="w", pady=(self.px(11) if row else 0, self.px(5)))

        def hint(row, text, fg=TEXT_3):
            lab = tk.Label(f, text=text, font=FONTS["tiny"], fg=fg, bg=BG, anchor="w",
                           justify="left", wraplength=self.px(600))
            lab.grid(row=row, column=0, sticky="w", pady=(self.px(4), 0))
            return lab

        label(0, "Base URL")
        self._entry(f, self.v_base)[0].grid(row=1, column=0, sticky="ew")
        hint(2, "默认 https://api.deepseek.com")

        # Key 这一栏最容易填错（把地图 Key 贴进来只会得到 401），
        # 所以旁边直接给一个能立刻验证的按钮，不用等跑完一整轮才发现。
        label(3, "API Key")
        krow = tk.Frame(f, bg=BG)
        krow.grid(row=4, column=0, sticky="ew")
        krow.columnconfigure(0, weight=1)
        self._entry(krow, self.v_key, "*")[0].grid(row=0, column=0, sticky="ew")
        self.btn_llmtest = Btn(krow, "测试连接", self._test_llm, kind="ghost", height=30)
        self.btn_llmtest.grid(row=0, column=1, padx=(self.px(8), 0))
        self.lbl_llmtest = tk.Label(f, text="sk- 开头；只存在本机，不会上传", font=FONTS["tiny"],
                                    fg=TEXT_3, bg=BG, anchor="w", justify="left",
                                    wraplength=self.px(600))
        self.lbl_llmtest.grid(row=5, column=0, sticky="w", pady=(self.px(4), 0))

        label(6, "模型")
        self._entry(f, self.v_model)[0].grid(row=7, column=0, sticky="ew")
        hint(8, "deepseek-flash（快，默认，能看图） / deepseek-pro（强推理，纯文本）")

        row = tk.Frame(f, bg=BG)
        row.grid(row=9, column=0, sticky="ew", pady=(self.px(14), 0))
        row.columnconfigure(0, weight=1)
        row.columnconfigure(1, weight=1)
        for i, (lab, var) in enumerate((("temperature", self.v_temp), ("超时（秒）", self.v_timeout))):
            sub = tk.Frame(row, bg=BG)
            sub.grid(row=0, column=i, sticky="ew", padx=(0, self.px(12) if i == 0 else 0))
            sub.columnconfigure(0, weight=1)
            tk.Label(sub, text=lab, font=FONTS["small"], fg=TEXT_2, bg=BG).grid(row=0, column=0, sticky="w")
            box, _ = self._entry(sub, var)
            box.grid(row=1, column=0, sticky="ew", pady=(self.px(5), 0))
        self.v_proxy = tk.StringVar(value=getattr(self.cfg, "proxy", "") or "")
        self.v_keep = tk.StringVar(value=str(getattr(self.cfg, "keep_runs", 20) or 0))
        self._note(
            f,
            "deepseek-flash 既读图也做推理：先让它抄下招牌、路牌、车牌上的字，"
            "再连同反搜与离线查表的结果一起推断位置。\n"
            "deepseek-pro 是强推理纯文本模型：主推理用它没问题，读字与卫星回验会自动用 flash 完成。",
            fg=TEXT_3,
            row=10,
        )

    def _test_llm(self) -> None:
        """拿当前输入框里（还没保存）的值发一次最小请求，直接告诉用户 Key 收不收。"""
        import time

        import requests

        base = self.v_base.get().strip().rstrip("/")
        key = self.v_key.get().strip()
        model = self.v_model.get().strip()
        if not (base and key and model):
            self.lbl_llmtest.configure(text="Base URL / API Key / 模型三项都要填。", fg=WARN)
            return
        if not key.startswith("sk-"):
            self.lbl_llmtest.configure(
                text=f"这把 Key 不是 sk- 开头（{len(key)} 个字符），DeepSeek 的 Key 一律以 sk- 开头——"
                     "看起来贴成了别家的 Key。", fg=WARN)
            return
        self.lbl_llmtest.configure(text="正在请求…", fg=TEXT_3)
        # 界面值全部在主线程取好再进线程：StringVar.get() 也是 Tk 调用（B4）
        proxy = (self.v_proxy.get() or "").strip()
        _ca = getattr(self, "v_cacert", None)
        # 测试连接也要用同一套证书：不然「设置里点了测试」和「真正跑」结论不一致
        netsafe.apply(extra=(_ca.get() if _ca is not None else ""))
        buf: list = []           # 后台线程只往这里塞结果，界面由主线程轮询更新（B4）

        def work():
            t0 = time.time()
            try:
                p = None
                if proxy:
                    p = proxy if "://" in proxy else "http://" + proxy
                r = requests.post(
                    base + "/chat/completions",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json={"model": model, "messages": [{"role": "user", "content": "ping"}], "max_tokens": 1},
                    timeout=25,
                    proxies={"http": p, "https": p} if p else None,
                )
            except Exception as exc:
                msg = str(exc)
                if netsafe.is_tls_error(exc):
                    msg = ("证书校验失败：HTTPS 被本地拦截（杀软网页防护 / 公司网关 / 代理解密）。"
                           "已自动信任 Windows 证书库；仍不通就把拦截软件的根证书导出为 .pem，"
                           "填到「通用 → 根证书」；或清空代理后直连再试。")
                else:
                    msg = f"连不上：{msg.splitlines()[0][:120]}"
                buf.append((msg, WARN))
                return
            dt = time.time() - t0
            if r.status_code == 200:
                msg, fg = f"连接正常：{model} 已响应，{dt:.1f}s。可以关掉设置开始定位了。", OK
            elif r.status_code == 401:
                msg, fg = "Key 被拒绝（401）：核对是否完整、是否已被删除或重置。", WARN
            elif r.status_code == 402:
                msg, fg = "账户余额不足（402）。", WARN
            elif r.status_code == 404:
                msg, fg = f"模型名不对（404）：{model} 这个模型不存在。", WARN
            else:
                msg, fg = f"HTTP {r.status_code}：{r.text[:100]}", WARN
            buf.append((msg, fg))

        threading.Thread(target=work, daemon=True).start()
        self.after(120, self._poll_result, buf, self.lbl_llmtest)

    def _poll_result(self, buf: list, label) -> None:
        """主线程消费后台测试结果（CompareDialog._poll 立的规矩：后台线程不能碰 Tk）。

        链子挂在 after 上；窗口销毁后 winfo_exists / configure 抛 TclError，
        链子自然断掉，之后不会再碰任何控件（B4）。
        """
        try:
            if buf:
                msg, fg = buf.pop(0)
                label.configure(text=msg, fg=fg)
            if self.winfo_exists():
                self.after(150, self._poll_result, buf, label)
        except tk.TclError:
            pass

    def _page_vision(self, f) -> None:
        f.columnconfigure(0, weight=1)
        v = self.cfg.vision
        self.v_ven = tk.BooleanVar(value=v.enabled)
        self.v_vbase = tk.StringVar(value=v.base_url)
        self.v_vkey = tk.StringVar(value=v.api_key)
        self.v_vmodel = tk.StringVar(value=v.model)
        self._check(f, "启用专用视觉模型（留空则用 DeepSeek 的 deepseek-flash 直接读图）", self.v_ven, row=0)
        wrap = tk.Frame(f, bg=BG)
        wrap.grid(row=1, column=0, sticky="ew")
        wrap.columnconfigure(0, weight=1)
        self._vision_fields = [
            self._field(wrap, 0, "Base URL", self.v_vbase, "如 https://dashscope.aliyuncs.com/compatible-mode/v1"),
            self._field(wrap, 1, "API Key", self.v_vkey, "", show="*"),
            self._field(wrap, 2, "模型", self.v_vmodel, "如 qwen-vl-max-plus / glm-4v-plus / gpt-4o"),
        ]

        def sync(*_):
            on = bool(self.v_ven.get())
            for box, e in self._vision_fields:
                self._set_enabled(box, e, on)

        self.v_ven.trace_add("write", sync)
        sync()

        tk.Label(f, text="常见视觉模型（都是 OpenAI 兼容接口）", font=FONTS["small"], fg=TEXT_3,
                 bg=BG).grid(row=3, column=0, sticky="w", pady=(self.px(18), self.px(6)))
        for i, (name, url) in enumerate(
            (
                ("通义千问 VL", "dashscope.aliyuncs.com/compatible-mode/v1"),
                ("智谱 GLM-4V", "open.bigmodel.cn/api/paas/v4"),
                ("OpenAI GPT-4o", "api.openai.com/v1"),
            ),
            start=4,
        ):
            row = tk.Frame(f, bg=BG)
            row.grid(row=i, column=0, sticky="ew", pady=self.px(3))
            tk.Label(row, text=name, font=FONTS["tiny"], fg=TEXT_2, bg=BG, width=14,
                     anchor="w").pack(side=LEFT)
            tk.Label(row, text=url, font=FONTS["mono_s"], fg=TEXT_3, bg=BG, anchor="w").pack(side=LEFT)

    def _page_geo(self, f) -> None:
        f.columnconfigure(0, weight=1)
        self.v_amap = tk.StringVar(value=self.cfg.amap_key)
        self.v_baidu = tk.StringVar(value=self.cfg.baidu_key)
        self.v_geotest = tk.StringVar(value="景枫中心")
        self._field(f, 0, "高德 Web 服务 Key", self.v_amap,
                    "留空则不启用。控制台建 Key 时「服务平台」要选 Web 服务")
        self._field(f, 1, "百度地图 AK", self.v_baidu,
                    "留空则不启用。控制台需要勾选「地点检索」与「地理编码」")

        row = tk.Frame(f, bg=BG)
        row.grid(row=6, column=0, sticky="ew", pady=(self.px(16), 0))
        row.columnconfigure(0, weight=1)
        box, _ = self._entry(row, self.v_geotest)
        box.grid(row=0, column=0, sticky="ew")
        Btn(row, "测试", self._test_geo, kind="ghost", height=30).grid(
            row=0, column=1, padx=(self.px(8), 0))
        self.lbl_geotest = tk.Label(f, text="填一个地名，点「测试」看哪家能查到、坐标是什么。",
                                    font=FONTS["tiny"], fg=TEXT_3, bg=BG, anchor="w",
                                    justify="left", wraplength=self.px(600))
        self.lbl_geotest.grid(row=7, column=0, sticky="w", pady=(self.px(8), 0))

        self._note(
            f,
            "OSM（photon）对中文 POI 基本无能：「景枫中心」查不到，「北京颐和园佛香阁」也查不到，"
            "只能靠尾字硬凑。填上高德或百度后，这类地名能直接查到楼栋。\n"
            "高德 Key 还负责「坐标反查详细地址」：结论下面那行"
            "「中国 陕西省 西安市 雁塔区 大雁塔街道 慈恩路1号」就是它给的；"
            "不填也能查，但只能到街道级、没有门牌。\n"
            "两家都不填也能用，只是城市级以下精度会明显下降。\n"
            "返回的坐标会自动从 GCJ-02 / BD-09 转成 WGS-84，与卫星图、地图链接对齐。",
            row=8,
        )

    def _test_geo(self) -> None:
        q = self.v_geotest.get().strip()
        if not q:
            return
        amap = self.v_amap.get().strip()
        baidu = self.v_baidu.get().strip()
        if not (amap or baidu):
            self.lbl_geotest.configure(text="两家都没填 Key，只能走 OSM。", fg=WARN)
            return
        self.lbl_geotest.configure(text="正在查询…", fg=TEXT_3)
        # 界面值全部在主线程取好再进线程：StringVar.get() 也是 Tk 调用（B4）
        proxy = (self.v_proxy.get() or "").strip()
        buf: list = []           # 后台线程只往这里塞结果，界面由主线程轮询更新（B4）

        def work():
            addr = None
            sess = None
            hits: list = []
            try:
                import requests

                if proxy:
                    p = proxy if "://" in proxy else "http://" + proxy
                    sess = requests.Session()
                    sess.proxies = {"http": p, "https": p}
                # using() 在本线程上下文里换上输入框的 Key 试探：不动默认存储，
                # 和运行中的流水线天然隔离（ContextVar 按线程），不再需要
                # set_keys/还原 + 清缓存的防竞态舞蹈（B4 遗留竞态就此了结）。
                with geoctx.using(amap, baidu):
                    hits, used = geoctx.geocode_best(q, [], sess)
                    # 顺手验一次反查：地址链能不能出到街道/门牌，就看这一步
                    if hits:
                        addr = geoctx.reverse(hits[0]["lat"], hits[0]["lon"], sess)
                    geoctx._rev_cache.clear()   # 试探的缓存别留给正式流程
                if not hits:
                    buf.append((f"没查到「{q}」。检查 Key 是否开通了 Web 服务 / 地点检索权限。", WARN))
                    return
                h = hits[0]
                src = {"amap": "高德", "baidu": "百度", "photon": "OSM"}.get(h.get("provider", ""), "?")
                txt = (f"{src}：{h['name']}  {h['lat']:.5f}, {h['lon']:.5f}"
                       f"  （{h.get('level') or h.get('osm_type') or ''}）")
                if used and used != q:
                    txt += f"  按「{used}」查到"
                if addr:
                    txt += "\n详细地址：" + " ".join(addr.get("chain") or [])
                else:
                    txt += "\n详细地址：反查不可用（这家 Key 没开逆地理编码权限，或网络不通）"
                buf.append((txt, OK))
            except Exception as exc:
                buf.append((f"查询出错：{exc}", WARN))

        threading.Thread(target=work, daemon=True).start()
        self.after(120, self._poll_result, buf, self.lbl_geotest)

    def _page_forensic(self, f) -> None:
        f.columnconfigure(0, weight=1)
        self.v_ocr = tk.BooleanVar(value=self.cfg.enable_ocr)
        self.v_rev = tk.BooleanVar(value=self.cfg.enable_reverse_search)
        self.v_rev_engine = tk.StringVar(value=getattr(self.cfg, "reverse_engine", "baidu") or "baidu")
        self.v_all_out = tk.BooleanVar(value=bool(getattr(self.cfg, "reverse_all_out", False)))
        self.v_ocr_engine = tk.StringVar(value=self.cfg.ocr_engine or "auto")
        self._check(f, "读取照片里的文字（招牌、路牌、车牌）", self.v_ocr, row=0)

        self._segmented(
            f, 1, "读字方式",
            (("auto", "模型优先"), ("model", "只用模型"), ("local", "只用本地")),
            self.v_ocr_engine,
            note="默认「模型优先」：deepseek-flash 直接看图抄字，不支持图片时回退本地 RapidOCR。",
        )

        self._check(f, "启用反向搜图（需要本机有 Chrome 或 Edge）", self.v_rev, row=4)
        tk.Label(f, text="浏览器路径（留空自动探测）", font=FONTS["small"], fg=TEXT_2, bg=BG).grid(
            row=5, column=0, sticky="w", pady=(self.px(8), self.px(5)))
        row = tk.Frame(f, bg=BG)
        row.grid(row=6, column=0, sticky="ew")
        row.columnconfigure(0, weight=1)
        self.v_chrome = tk.StringVar(value=self.cfg.chrome_path or cfgmod.detect_chrome())
        box, _ = self._entry(row, self.v_chrome)
        box.grid(row=0, column=0, sticky="ew")
        Btn(row, "浏览", self._pick_chrome, kind="ghost", height=30).grid(
            row=0, column=1, padx=(self.px(8), 0))

        self._segmented(
            f, 7, "搜图引擎",
            (("baidu", "百度优先"), ("sogou", "只用搜狗"), ("so360", "只用 360"),
             ("bing", "只用必应"), ("both", "两个都跑")),
            self.v_rev_engine,
            note="「百度优先」没结果自动退必应；「两个都跑」合并两家来源。"
                 "搜狗不用开浏览器，约 3 秒；360 约 10 秒。\n"
                 "必应的上传入口在国内版已下线，要它生效需在「通用」里填代理。",
        )

        self._check(f, "火力全开：四家识图全上阵（多花 20~40 秒，换四条独立的线索）",
                    self.v_all_out, row=10)
        self._note(f, "打开后上面选的引擎不再生效：每次定位都跑百度→搜狗→360→必应。"
                      "地标类照片最吃亏的就是「只有一家说了算」，认不出来时再打开重跑。",
                   fg=TEXT_3, row=11)

    def _page_general(self, f) -> None:
        """网络与磁盘：都不影响定位算法，但缺了会让人卡在"为什么一直转圈"。"""
        f.columnconfigure(0, weight=1)
        self.v_proxy = tk.StringVar(value=getattr(self.cfg, "proxy", "") or "")
        self.v_keep = tk.StringVar(value=str(getattr(self.cfg, "keep_runs", 20) or 0))
        self._field(f, 0, "网络代理（留空 = 直连 / 跟随系统环境变量）", self.v_proxy,
                    "形如 http://127.0.0.1:7890。瓦片、地理编码、模型请求、反搜浏览器都走它")
        self._field(f, 1, "历史保留次数", self.v_keep,
                    "每次运行约占 1~3MB。0 = 永不自动清理")
        # 证书：默认已经自动合并 Windows 证书库，这里只是给「还差一张根证书」留的出口
        self.v_cacert = tk.StringVar(value=getattr(self.cfg, "ca_bundle", "") or "")
        self._field(f, 2, "根证书（可选，一般留空）", self.v_cacert,
                    "只在日志出现「HTTPS 被本地拦截（自签证书）」时才需要："
                    "把杀软 / 公司网关的根证书导出成 .pem 填这里，或填装着一堆 .pem 的目录。"
                    "不填也会自动信任 Windows 证书库里的根证书")
        self.v_autoclean = tk.BooleanVar(value=bool(getattr(self.cfg, "auto_clean", False)))
        self._check(f, "启动时自动清理超出上限的旧记录（默认关）", self.v_autoclean, row=6)

        self._note(
            f,
            "什么时候需要代理：卫星瓦片（arcgisonline）和 OSM 地理编码在部分网络下会连不上，"
            "表现是「候选全都没有坐标」或「证据图是一片空白」——这时填本机代理端口通常就能解决。\n"
            "不勾自动清理时只在日志里提示「历史占了多少」，删除动作留在「历史」窗口里手动做："
            "删掉的是报告、证据图和原图副本，不可恢复。",
            fg=TEXT_3,
            row=7,
        )
        tk.Label(f, text="隐私：定位时图片会上传给 DeepSeek（读字与判断）；"
                         "开启反向搜图时，图片还会提交给百度、搜狗、360、必应四家识图"
                         "（按所选引擎，火力全开时四家都提交）。\n"
                         "本程序不收集任何使用数据；运行记录只存在本机。",
                 font=FONTS["tiny"], fg=WARN, bg=BG, anchor="w", justify="left",
                 wraplength=self.px(600)).grid(row=8, column=0, sticky="w", pady=(self.px(16), 0))
        row = tk.Frame(f, bg=BG)
        row.grid(row=9, column=0, sticky="ew", pady=(self.px(16), 0))
        Btn(row, "打开配置目录", self._open_cfg_dir, kind="ghost", height=30).pack(side=LEFT)
        Btn(row, "打开记录目录", self._open_runs_dir, kind="ghost", height=30).pack(
            side=LEFT, padx=(self.px(8), 0))

    def _open_cfg_dir(self) -> None:
        try:
            os.startfile(str(cfgmod.config_dir()))  # noqa: S606
        except Exception as exc:
            messagebox.showerror("打不开", str(exc), parent=self)

    def _open_runs_dir(self) -> None:
        try:
            p = cfgmod.runs_root()
            p.mkdir(parents=True, exist_ok=True)
            os.startfile(str(p))  # noqa: S606
        except Exception as exc:
            messagebox.showerror("打不开", str(exc), parent=self)

    def _page_about(self, f) -> None:
        f.columnconfigure(0, weight=1)
        tk.Label(f, text="GeoLocator", font=FONTS["display"], fg=TEXT, bg=BG).grid(
            row=0, column=0, sticky="w")
        tk.Label(f, text="照片地理定位工具 · v1.0.0", font=FONTS["small"], fg=TEXT_3, bg=BG).grid(
            row=1, column=0, sticky="w", pady=(self.px(4), self.px(18)))
        lines = [
            ("定位原理", "EXIF 坐标 → OCR 文字 → 反向搜图 → 离线查表 → 大模型两轮推理 → 地理编码"),
            ("读字后端", f"模型 {ocrvision.endpoint(self.cfg)[2] or '未配置'}（读字与卫星回验都用它）"),
            ("本地引擎", "RapidOCR（ONNX，不联网，仅作兜底）"),
            ("浏览器", ("已检测到：" + Path(cfgmod.detect_chrome()).name)
             if cfgmod.detect_chrome() else "未检测到 Chrome / Edge（反搜会跳过）"),
            ("配置文件", str(cfgmod.config_path())),
            ("运行记录", str(cfgmod.runs_root())),
            ("离线数据", "中国车牌 / 电话区号 / 国际区号 / 行驶方向（来自 geo-sleuth，MIT）"),
            ("许可", "本程序 MIT；OCR 用 RapidOCR，自动化用 Playwright，瓦片来自 Esri"),
        ]
        for i, (k, v) in enumerate(lines):
            row = tk.Frame(f, bg=BG)
            row.grid(row=2 + i, column=0, sticky="ew", pady=(0, self.px(12)))
            tk.Label(row, text=k, font=FONTS["small"], fg=TEXT_3, bg=BG, width=9, anchor="w").pack(side=LEFT)
            tk.Label(row, text=v, font=FONTS["small"], fg=TEXT_2, bg=BG, anchor="w",
                     justify="left", wraplength=self.px(520)).pack(side=LEFT, fill=X, expand=True)
        self._note(f, "提示：图片可以直接拖进窗口、或用 Ctrl+V 粘贴截图；"
                      "拖到 GeoLocator.exe 图标上也能直接开始定位。", fg=TEXT_3, row=11)

    def _pick_chrome(self) -> None:
        p = filedialog.askopenfilename(title="选择 chrome.exe", filetypes=[("可执行文件", "*.exe")])
        if p:
            self.v_chrome.set(p)

    def save(self) -> None:
        c = self.cfg
        key = self.v_key.get().strip()
        amap = self.v_amap.get().strip()
        baidu = self.v_baidu.get().strip()
        # 把地图 Key 贴进 API Key 栏是最常见的 401 来源，保存时就拦一下
        if key and (not key.startswith("sk-") or key == amap or key == baidu):
            why = ("它和高德 / 百度地图的 Key 一模一样" if key in (amap, baidu) and key
                   else f"它不以 sk- 开头（共 {len(key)} 个字符）")
            if not messagebox.askyesno(
                "这把 Key 看起来不对",
                f"DeepSeek 的 API Key 一律以 sk- 开头，{why}。\n"
                "这样保存下去，运行时只会得到 401「Key 无效」。\n\n仍然保存吗？",
                parent=self,
            ):
                return
        c.base_url = self.v_base.get().strip()
        c.api_key = key
        c.model = self.v_model.get().strip()
        try:
            c.temperature = max(0.0, min(1.0, float(self.v_temp.get())))
        except Exception:
            c.temperature = 0.2
        try:
            c.timeout = max(20, int(self.v_timeout.get()))
        except Exception:
            c.timeout = 120
        c.vision.enabled = bool(self.v_ven.get())
        c.vision.base_url = self.v_vbase.get().strip()
        c.vision.api_key = self.v_vkey.get().strip()
        c.vision.model = self.v_vmodel.get().strip()
        # 勾了启用却只填了半截（少 Key / Base URL / 模型任一），等于永远用不上，
        # 还会让人以为"视觉模型开着"。三项齐全才算启用。
        vision_half = c.vision.enabled and not (
            c.vision.base_url and c.vision.api_key and c.vision.model)
        if vision_half:
            c.vision.enabled = False
        c.enable_ocr = bool(self.v_ocr.get())
        c.ocr_engine = self.v_ocr_engine.get() or "auto"
        c.enable_reverse_search = bool(self.v_rev.get())
        c.reverse_engine = self.v_rev_engine.get() or "baidu"
        c.reverse_all_out = bool(self.v_all_out.get())
        c.chrome_path = self.v_chrome.get().strip()
        c.amap_key = self.v_amap.get().strip()
        c.baidu_key = self.v_baidu.get().strip()
        c.proxy = (self.v_proxy.get() or "").strip()
        _ca = getattr(self, "v_cacert", None)
        c.ca_bundle = (_ca.get() if _ca is not None else "").strip()
        try:
            c.keep_runs = max(0, int(float(self.v_keep.get())))
        except Exception:
            c.keep_runs = 20
        c.auto_clean = bool(self.v_autoclean.get())
        cfgmod.save(c)
        try:
            netsafe.apply(c)          # 刚填的根证书立刻生效，不用重启
        except Exception:
            pass
        self.master_app.cfg = c
        geoctx.set_keys(c.amap_key, c.baidu_key)
        if vision_half:
            self.master_app.log("专用视觉模型缺 Key / Base URL / 模型，已按「未启用」保存；读字走 deepseek-flash。", "warn")
        self.master_app.log("设置已保存", "ok")
        self.destroy()


# ---------------------------------------------------------------- 系统外观
def enable_dpi_awareness() -> float:
    """声明进程 DPI 感知并返回系统缩放系数。不声明的话高分屏上整窗被位图拉伸、字发虚。

    注意：PyInstaller 的 windowed bootloader 可能已经声明过感知，此时再调
    SetProcessDpiAwareness 会失败，但进程**确实是**感知的——所以缩放系数必须
    从 GetDpiForSystem 现拿，不能因为声明失败就返回 1.0。返回错了的话字号按
    1.0 设、系统按 125% 渲染，内容比窗口高一截，底部按钮会被 pack 挤没（实测）。
    """
    dbg: list[str] = []
    try:
        import ctypes

        windll = ctypes.windll
        # 三种声明方式从新到旧挨个试：PER_MONITOR_V2 → PER_MONITOR → SYSTEM
        try:
            windll.shcore.SetProcessDpiAwareness(2)
            dbg.append("shcore(2)=ok")
        except Exception as e:
            dbg.append(f"shcore-ERR:{e}")
            try:
                # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
                r = windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
                dbg.append(f"ctx={r}")
                if not r:
                    raise OSError("SetProcessDpiAwarenessContext 返回 0")
            except Exception as e2:
                dbg.append(f"ctx-ERR:{e2}")
                try:
                    windll.user32.SetProcessDPIAware()
                    dbg.append("spi=ok")
                except Exception as e3:
                    dbg.append(f"spi-ERR:{e3}")
        dpi = None
        try:
            dpi = windll.user32.GetDpiForSystem()
            dbg.append(f"GetDpiForSystem={dpi}")
        except Exception as e:
            dbg.append(f"GetDpiForSystem-ERR:{e}")
        if not (isinstance(dpi, int) and dpi):
            try:
                dpi = windll.shcore.GetScaleFactorForDevice(0)
                dbg.append(f"GetScaleFactor={dpi}")
            except Exception as e:
                dbg.append(f"GetScaleFactor-ERR:{e}")
        if isinstance(dpi, int) and dpi:
            return max(1.0, round(dpi / 96.0, 2))
        return 1.0
    except Exception as e:
        dbg.append(f"outer-ERR:{e}")
        return 1.0
    finally:
        if os.environ.get("GEO_DEBUG"):
            try:
                if getattr(sys, "frozen", False):
                    log = Path(sys.executable).resolve().parent / "dpi_debug.log"
                else:
                    log = Path.cwd() / "dpi_debug.log"
                log.write_text("; ".join(dbg), encoding="utf-8")
            except Exception:
                pass


def _dark_titlebar(win) -> None:
    """标题栏跟随深色主题；Win11 上再套一层圆角，避免白框割裂。"""
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetParent(win.winfo_id())
        on = ctypes.c_int(1)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE（新/旧版本号不同）
            if ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attr, ctypes.byref(on), ctypes.sizeof(on)
            ) == 0:
                break
        corner = ctypes.c_int(2)  # DWMWCP_ROUND
        ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
        # 触发一次重绘，否则部分系统要等窗口变化才换色
        win.update_idletasks()
    except Exception:
        pass


def main(image_path: str | None = None) -> None:
    app = App()
    if image_path:
        p = Path(image_path)
        if p.exists():
            app.image_path = p
            app.cfg.last_dir = str(p.parent)
            app.file_label.configure(text=p.name, fg=TEXT_2)
            app._load_preview()
            app.after(400, app.start)
    app.mainloop()
