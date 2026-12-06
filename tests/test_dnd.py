"""拖拽进窗口：真的构造一个 WM_DROPFILES 消息投进去，验证整条链路。

手工模拟 Explorer 的拖放：在全局内存里拼一个 DROPFILES 结构（宽字符、双 NUL 结尾），
PostMessage 给窗口。能收到路径就说明窗口过程挂对了、消息没被吞。
"""
from __future__ import annotations

import ctypes
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import tkinter as tk  # noqa: E402

from app import dnd  # noqa: E402

WM_DROPFILES = 0x0233
GHND = 0x0042
k32 = ctypes.WinDLL("kernel32", use_last_error=True)
u32 = ctypes.WinDLL("user32", use_last_error=True)
u32.GetParent.restype = wintypes.HWND
u32.GetParent.argtypes = [wintypes.HWND]


class DROPFILES(ctypes.Structure):
    _fields_ = [("pFiles", wintypes.DWORD), ("pt", wintypes.POINT),
                ("fNC", wintypes.BOOL), ("fWide", wintypes.BOOL)]


def make_hdrop(paths: list[str]):
    payload = ("".join(p + "\0" for p in paths) + "\0").encode("utf-16-le")
    head = DROPFILES()
    head.pFiles = ctypes.sizeof(DROPFILES)
    head.fWide = True
    size = ctypes.sizeof(DROPFILES) + len(payload)
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    h = k32.GlobalAlloc(GHND, size)
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    ptr = k32.GlobalLock(h)
    ctypes.memmove(ptr, ctypes.byref(head), ctypes.sizeof(DROPFILES))
    ctypes.memmove(ptr + ctypes.sizeof(DROPFILES), payload, len(payload))
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock(h)
    return h


def main() -> int:
    ok = True
    got: list[list[str]] = []
    root = tk.Tk()
    root.geometry("320x200")
    root.update()
    if not dnd.enable_file_drop(root, lambda p: got.append(p)):
        print("  ✗ 没能挂上拖拽（非 Windows 或 API 失败）")
        root.destroy()
        return 1
    print("  ok   拖拽已挂上")

    # 窗口 map 后 Tk 才创建 TkTopLevel。父窗口也必须是可投放的，否则拖到某些落点
    # （标题栏下方的边框区、控件之间的空隙）时 shell 找不到目标，表现就是"拖不动"。
    end = time.time() + 2
    parent = 0
    while time.time() < end:
        root.update()
        parent = int(u32.GetParent(wintypes.HWND(root.winfo_id())) or 0)
        if parent and dnd.accepts_drop(parent):
            break
        time.sleep(0.03)
    if parent and dnd.accepts_drop(parent):
        print(f"  ok   父窗口 0x{parent:X} 也接受拖放")
    else:
        ok = False
        print(f"  ✗ 父窗口没注册可投放（parent=0x{parent:X}）")
    if not dnd.accepts_drop(root.winfo_id()):
        ok = False
        print("  ✗ 客户区窗口丢了 WS_EX_ACCEPTFILES")

    sample = [r"C:\tmp\a.jpg", r"C:\tmp\b.png"]
    h = make_hdrop(sample)
    u32.PostMessageW(wintypes.HWND(root.winfo_id()), WM_DROPFILES,
                     wintypes.WPARAM(h), wintypes.LPARAM(0))

    end = time.time() + 3
    while time.time() < end and not got:
        root.update()
        time.sleep(0.03)

    if got and got[0] == sample:
        print(f"  ok   收到路径：{got[0]}")
    else:
        ok = False
        print(f"  ✗ 没收到拖放路径（got={got}）")

    # 挂上之后窗口本身要还能正常响应（消息没被吞）
    root.update()
    root.after(120, root.destroy)
    root.mainloop()
    print("  ok   窗口正常关闭")

    # --- 第二段：接到真实主窗口上，拖进来的图要真的被选中
    os.environ["GEO_CONFIG_DIR"] = str(ROOT / "tmp_cfg_dnd")
    from app.ui import App

    fixture = None
    for p in (ROOT / "data/fixtures/street_sign.jpg", ROOT / "data/fixtures/gugong.jpg"):
        if p.exists():
            fixture = p
            break
    if fixture is None:
        print("  (跳过主窗口集成：没有测试图)")
    else:
        app = App()
        app.update()
        if not app._drop_ready:
            ok = False
            print("  ✗ 主窗口没挂上拖拽")
        h2 = make_hdrop([str(fixture)])
        u32.PostMessageW(wintypes.HWND(app.winfo_id()), WM_DROPFILES,
                         wintypes.WPARAM(h2), wintypes.LPARAM(0))
        end = time.time() + 5
        while time.time() < end and app.image_path != fixture:
            app.update()
            time.sleep(0.05)
        if app.image_path == fixture:
            print(f"  ok   拖进主窗口即选中：{app.image_path.name}")
        else:
            ok = False
            print(f"  ✗ 主窗口没接受拖放（image_path={app.image_path}）")
        app.destroy()

    print("\n结果:", "OK" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
