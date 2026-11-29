"""把文件从资源管理器拖进窗口（Windows 原生 WM_DROPFILES）。

为什么不装 tkinterdnd2：那是个带二进制 tkdnd 扩展的包，打包成 exe 还要额外的
hook 把 .dll 收进去。而 Windows 本身就支持拖放，只要给窗口注册 DragAcceptFiles
并处理 WM_DROPFILES 消息即可——用 ctypes 就能做，零依赖、零打包风险。

**关键约束 1**：WM_DROPFILES 是在 Tk 的消息循环里同步进到我们的窗口过程的。
如果在回调里直接调 tkinter（哪怕只是 widget.after），等于在 Tcl 求值过程中
重入 Tcl，实测会让进程以 "PyEval_RestoreThread: the function must be called
with the GIL held" 直接崩溃。所以这里只往队列里塞路径，真正的分发交给
after() 定时器——它跑在正常的事件循环上下文里。

**关键约束 2**：Tk 的窗口是两层——winfo_id() 给的是 TkChild（客户区，鼠标真正
落在它上面），它的父窗口是 TkTopLevel（带标题栏的外框）。资源管理器拖放时
shell 按"鼠标下最深的带 WS_EX_ACCEPTFILES 的窗口"投递，所以两层都要注册并
子类化，否则换个落点就收不到。

**关键约束 3**：所有 Win32 函数必须写 argtypes。不写的话 ctypes 会把 Python
int 按 c_int 传，64 位下 HWND 被截断，DragAcceptFiles 就静默注册到了错的窗口。
"""
from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

WM_DROPFILES = 0x0233
WM_COPYGLOBALDATA = 0x0049
GWLP_WNDPROC = -4
GWL_EXSTYLE = -20
WS_EX_ACCEPTFILES = 0x00000010
MSGFLT_ALLOW = 1

# 保留引用：ctypes 回调一旦被 GC，Tk 的消息循环下一次进来就是野指针，直接崩进程
_keep_alive: list = []
# 已经子类化过的窗口。重复 SetWindowLong 会把自己的过程存成"上一个"，形成无限递归。
_installed: dict = {}

_api_cache: dict | None = None


def _api() -> dict | None:
    """一次性取好函数原型。argtypes 必须逐个写，见文件头约束 3。"""
    global _api_cache
    if _api_cache is not None:
        return _api_cache
    if not sys.platform.startswith("win"):
        return None

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)

    WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM)

    set_long = getattr(user32, "SetWindowLongPtrW", None) or user32.SetWindowLongW
    set_long.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
    set_long.restype = ctypes.c_void_p

    get_parent = user32.GetParent
    get_parent.argtypes = [wintypes.HWND]
    get_parent.restype = wintypes.HWND

    get_style = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
    get_style.argtypes = [wintypes.HWND, ctypes.c_int]
    get_style.restype = ctypes.c_ssize_t

    accept = shell32.DragAcceptFiles
    accept.argtypes = [wintypes.HWND, wintypes.BOOL]
    accept.restype = None

    query = shell32.DragQueryFileW
    query.argtypes = [wintypes.HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    query.restype = wintypes.UINT

    finish = shell32.DragFinish
    finish.argtypes = [wintypes.HANDLE]
    finish.restype = None

    call_prev = user32.CallWindowProcW
    call_prev.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                          wintypes.WPARAM, wintypes.LPARAM]
    call_prev.restype = ctypes.c_ssize_t

    defproc = user32.DefWindowProcW
    defproc.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    defproc.restype = ctypes.c_ssize_t

    # Win7+ 才有：程序如果以管理员身份运行，默认收不到低权限进程（资源管理器）的
    # 拖放消息，必须显式放行 WM_DROPFILES / WM_COPYGLOBALDATA。
    try:
        filter_ex = user32.ChangeWindowMessageFilterEx
        filter_ex.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.DWORD,
                              ctypes.c_void_p]
        filter_ex.restype = wintypes.BOOL
    except AttributeError:
        filter_ex = None

    _api_cache = {
        "WNDPROC": WNDPROC,
        "set_long": set_long,
        "get_parent": get_parent,
        "get_style": get_style,
        "accept": accept,
        "query": query,
        "finish": finish,
        "call_prev": call_prev,
        "defproc": defproc,
        "filter_ex": filter_ex,
    }
    return _api_cache


def accepts_drop(hwnd: int) -> bool:
    """窗口是否带 WS_EX_ACCEPTFILES（自检用）。"""
    api = _api()
    if api is None or not hwnd:
        return False
    try:
        ex = api["get_style"](wintypes.HWND(hwnd), GWL_EXSTYLE)
        return bool(ex & WS_EX_ACCEPTFILES)
    except Exception:
        return False


def enable_file_drop(widget, on_files, logger=None) -> bool:
    """让 `widget`（Tk / Toplevel）接受文件拖放；收到时回调 on_files([路径...])。

    返回是否至少有一个窗口挂上了。失败不抛异常：拖拽只是锦上添花，不能挡住启动。
    """
    api = _api()
    if api is None:
        return False

    def note(msg: str) -> None:
        if logger is None:
            return
        try:
            logger(f"拖拽：{msg}", "warn")
        except Exception:
            pass

    try:
        child = int(widget.winfo_id())
    except Exception:
        return False
    if not child:
        return False

    pending: list[list[str]] = []
    state: dict = {"parent": 0}

    def take(wparam) -> None:
        """只在窗口过程里调用：解析 hDrop 并立刻 DragFinish，绝不碰 tkinter。"""
        paths: list[str] = []
        handle = wintypes.HANDLE(wparam)
        try:
            count = int(api["query"](handle, 0xFFFFFFFF, None, 0))
            for i in range(min(max(count, 0), 16)):
                need = int(api["query"](handle, i, None, 0))
                if need <= 0:
                    continue
                buf = ctypes.create_unicode_buffer(need + 1)
                api["query"](handle, i, buf, need + 1)
                if buf.value:
                    paths.append(buf.value)
        except Exception:
            paths = []
        finally:
            try:
                api["finish"](handle)
            except Exception:
                pass
        if paths:
            pending.append(paths)

    def install(hwnd: int) -> bool:
        if not hwnd:
            return False
        # 样式 + 消息过滤（重复调用无害，窗口重建后也能靠它补救）
        try:
            api["accept"](wintypes.HWND(hwnd), True)
        except Exception:
            pass
        if api["filter_ex"] is not None:
            for msg in (WM_DROPFILES, WM_COPYGLOBALDATA):
                try:
                    api["filter_ex"](wintypes.HWND(hwnd), msg, MSGFLT_ALLOW, None)
                except Exception:
                    pass
        if hwnd in _installed:
            return True

        holder: list = [None]

        def proc(h, msg, wparam, lparam):
            if msg == WM_DROPFILES:
                try:
                    take(wparam)
                except Exception:
                    pass
                return 0
            # 其它消息一律原样交还 Tk。这里绝不能吞：吞错了窗口就不响应鼠标键盘了。
            try:
                back = holder[0]
                if back:
                    return api["call_prev"](back, h, msg, wparam, lparam)
                return api["defproc"](h, msg, wparam, lparam)
            except Exception:
                return 0

        cb = api["WNDPROC"](proc)
        ctypes.set_last_error(0)
        old = api["set_long"](wintypes.HWND(hwnd), GWLP_WNDPROC,
                              ctypes.cast(cb, ctypes.c_void_p))
        if not old:
            note(f"子类化窗口 0x{hwnd:X} 失败（错误码 {ctypes.get_last_error()}）")
            return False
        holder[0] = old
        _installed[hwnd] = cb
        _keep_alive.append((cb, holder))
        return True

    ok = False
    for h in (child,):
        try:
            ok = install(h) or ok
        except Exception as exc:
            note(f"安装到 0x{h:X} 时异常：{exc}")

    if not ok:
        return False

    def rescan() -> None:
        """窗口刚建时 winfo_id 只是个 1×1 的孤儿 TkChild，TkTopLevel 要等 map 后
        才出现（GetParent 当时返回 0）。所以每次 tick 都重新确认一次父窗口，
        变了就补注册——这是"拖不动"的真正原因。"""
        try:
            if not widget.winfo_exists() or not widget.winfo_viewable():
                return
        except Exception:
            return
        try:
            c = int(widget.winfo_id())
            p = int(api["get_parent"](wintypes.HWND(c)) or 0)
        except Exception:
            return
        if not c:
            return
        if p and p != state["parent"]:
            state["parent"] = p
            try:
                install(p)
            except Exception:
                pass
        # 样式位有可能被 Tk 在 map 时重写，每次确认一下（幂等，开销就是两次 API）
        if not accepts_drop(c):
            try:
                install(c)      # 已子类化则只重设样式；上次没装成也在这里补救
            except Exception:
                pass

    def tick() -> None:
        """在主线程的正常上下文里分发，避免 Tcl 重入。"""
        try:
            if not widget.winfo_exists():   # 窗口已经关了，别再重排自己
                return
        except Exception:
            return
        rescan()
        while pending:
            batch = pending.pop(0)
            try:
                on_files(batch)
            except Exception:
                pass
        try:
            job[0] = widget.after(200, tick)
        except Exception:
            pass

    job: list = [None]
    try:
        rescan()                            # 窗口已经 map 的话这里就能补上父窗口
        job[0] = widget.after(200, tick)
    except Exception:
        return False

    def _stop(e=None) -> None:
        # 不取消的话，窗口销毁后 Tk 会去执行一个已经不存在的命令，
        # 控制台每次都会刷一行 "invalid command name ...tick"
        if e is not None and getattr(e, "widget", None) is not widget:
            return
        if job[0]:
            try:
                widget.after_cancel(job[0])
            except Exception:
                pass
            job[0] = None
        # 窗口没了就把 hwnd 记录清掉，避免系统复用同一句柄时误判为"已安装"；
        # _keep_alive 里的 WNDPROC 引用也要一起摘掉——只增不减的话，
        # 反复重建窗口（换主题/全屏切换）会把回调和闭包越攒越多
        for h in (child, state.get("parent") or 0):
            cb = _installed.pop(h, None)
            if cb is not None:
                for item in list(_keep_alive):
                    if item[0] is cb:
                        _keep_alive.remove(item)

    try:
        widget.bind("<Destroy>", _stop, add="+")
    except Exception:
        pass

    return True
