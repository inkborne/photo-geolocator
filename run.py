"""GeoLocator 入口。

用法：
  GeoLocator.exe                          打开图形界面
  GeoLocator.exe --selftest <图片> [--no-rev]   不开界面，跑一次完整流程并把报告写进 <配置目录>/selftest.txt
  GeoLocator.exe --version
"""
from __future__ import annotations

import sys
import traceback

_LOG_FILE = None
_LOG_TRIED = False


def _log_path():
    """崩溃/运行日志路径。取不到可写目录时返回 None（绝不因此再抛异常）。"""
    global _LOG_FILE, _LOG_TRIED
    if _LOG_FILE is None and not _LOG_TRIED:
        _LOG_TRIED = True
        try:
            from app import config

            _LOG_FILE = config.config_dir() / "GeoLocator.log"
        except Exception:
            _LOG_FILE = None
    return _LOG_FILE


def _append_log(text: str) -> None:
    p = _log_path()
    if not p:
        return
    try:
        from datetime import datetime

        if p.exists() and p.stat().st_size > 2_000_000:
            p.replace(p.with_suffix(".log.1"))
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"\n[{datetime.now().isoformat(timespec='seconds')}] {text}\n")
    except Exception:
        pass


class _Tee:
    """无控制台时 stdout/stderr 是 None，很多库直接崩；
    换成这个：既能安全接收写入，又把内容落到日志文件，方便事后排障。"""

    def __init__(self, echo) -> None:
        self._echo = echo

    def write(self, s):
        if self._echo is not None:
            try:
                self._echo.write(s)
            except Exception:
                pass
        if s and s.strip():
            _append_log(s.rstrip())
        return len(s or "")

    def flush(self):
        if self._echo is not None:
            try:
                self._echo.flush()
            except Exception:
                pass

    def isatty(self):
        return False

    def fileno(self):
        raise OSError("no fileno")


def _fix_stdio() -> bool:
    """返回调用前是否已有可用的 stdout。"""
    had = sys.stdout is not None
    for name in ("stdout", "stderr"):
        cur = getattr(sys, name, None)
        if cur is not None:
            # 中文 Windows 的默认编码是 GBK，混着 UTF-8 控制台会乱码；
            # 统一按 UTF-8 输出，控制台代码页在 _attach_console 里跟着改
            try:
                cur.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
        setattr(sys, name, _Tee(cur if cur is not None else None))
    return had


def _attach_console() -> None:
    """GUI 版 exe（console=False）在 cmd 里跑 --selftest 时默认没有输出。
    借用父进程的控制台，让命令行用法可读、可排障；双击启动时 AttachConsole 失败，静默跳过。"""
    if not getattr(sys, "frozen", False):
        return
    try:
        import ctypes

        if not ctypes.windll.kernel32.AttachConsole(-1):
            return
        # 控制台默认是 GBK(936)，直接写 UTF-8 会变乱码；临时切到 65001，退出时还原
        old_cp = ctypes.windll.kernel32.GetConsoleOutputCP()
        if old_cp and old_cp != 65001:
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
            try:
                import atexit

                atexit.register(ctypes.windll.kernel32.SetConsoleOutputCP, old_cp)
            except Exception:
                pass
        con = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        # 同时回显到控制台、并继续留档到日志文件
        sys.stdout = _Tee(con)
        sys.stderr = _Tee(con)
    except Exception:
        pass


_NO_MODAL = False   # CLI 自检模式：崩溃只出 stderr，不弹模态框卡自动化脚本


def _show_error(title: str, body: str) -> None:
    """尽量弹一个原生对话框；tkinter 起不来就退化成写日志。"""
    try:
        import tkinter as tk
        from tkinter import messagebox

        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(title, body)
        root.destroy()
    except Exception:
        pass


def _install_crash_handlers() -> None:
    def hook(exc_type, exc, tb):
        txt = "".join(traceback.format_exception(exc_type, exc, tb))
        _append_log("未捕获异常:\n" + txt)
        # CLI（--selftest）下必须把 traceback 打到 stderr：控制台才是用户的眼睛，
        # 而且自动化脚本不能被一个模态框卡住。
        try:
            traceback.print_exception(exc_type, exc, tb)
        except Exception:
            pass
        if _NO_MODAL:
            return
        p = _log_path()
        _show_error(
            "GeoLocator 出错了",
            f"{exc_type.__name__}: {exc}\n\n"
            + (f"详细信息已写入：\n{p}" if p else "（日志目录不可写）"),
        )

    sys.excepthook = hook

    # 工作线程里的异常默认只打到 stderr；无控制台时等于静默消失
    try:
        import threading

        def thook(args):
            if args.exc_type is SystemExit:
                return
            txt = "".join(traceback.format_exception(args.exc_type, args.exc_value, args.exc_traceback))
            _append_log("线程未捕获异常:\n" + txt)
            try:
                traceback.print_exception(args.exc_type, args.exc_value, args.exc_traceback)
            except Exception:
                pass

        threading.excepthook = thook
    except Exception:
        pass


def _selftest(argv: list[str]) -> int:
    """打包后自检：验证 OCR / 查表 / 反向搜图 / LLM 配置 / 瓦片是否真的能用。"""
    global _NO_MODAL
    _NO_MODAL = True
    from pathlib import Path

    from app import config, netsafe, ocrvision, pipeline

    args = [a for a in argv if not a.startswith("--")]
    img = Path(args[0]) if args else None
    if not img or not img.exists():
        msg = "用法: GeoLocator.exe --selftest <图片路径> [--no-rev]"
        print(msg)
        _append_log(msg)
        return 2

    cfg = config.load()
    cfg.enable_reverse_search = "--no-rev" not in argv
    cfg.chrome_path = cfg.chrome_path or config.detect_chrome()

    lines: list[str] = []

    def log(msg, level="info"):
        line = f"[{level}] {msg}"
        print(line)
        lines.append(line)

    log(f"配置目录: {config.config_dir()}")
    log(f"API Key: {'已配置' if cfg.ready else '未配置（只做本地取证）'}")
    log(f"Chrome: {cfg.chrome_path or '未找到'}")
    _net = netsafe.apply(cfg)
    if _net.get("ok"):
        log(f"证书库: {_net.get('certs', 0)} 张根证书（certifi + Windows）"
            f"{'，另加了自定义根证书' if (cfg.ca_bundle or '').strip() else ''}")
    else:
        log(f"证书库: 合并失败（{_net.get('error') or '未知'}），只能用 Python 自带 CA")
    _base, _key, _pic = ocrvision.endpoint(cfg)
    if _pic:
        src = "专用视觉模型" if cfg.vision.enabled else "DeepSeek 多模态"
        log(f"读图模型: {_pic}（{src}，用于读字与卫星回验）")
    else:
        log("读图模型: 未配置（读字回退本地 RapidOCR，卫星回验跳过）")

    rep = pipeline.run(
        img,
        cfg,
        config.runs_root(),
        on_log=log,
        on_progress=lambda p, s="": None,
    )

    import json

    f = (rep.get("final") or {}).get("final") or {}
    summary = {
        "exif": rep["evidence"].get("exif", {}).get("has_exif"),
        "ocr_lines": len(rep["evidence"].get("ocr", [])),
        "reverse": (rep["evidence"].get("reverse") or {}).get("status"),
        "similar": (rep["evidence"].get("reverse") or {}).get("similar_count", 0),
        "lookups": rep["evidence"].get("lookups"),
        "final": f,
        "evidence_map": rep.get("evidence_map"),
        "errors": rep.get("errors", []),
    }
    lines.append("\n===== 摘要 =====")
    lines.append(json.dumps(summary, ensure_ascii=False, indent=2))
    out = config.config_dir() / "selftest.txt"
    try:
        out.write_text("\n".join(lines), encoding="utf-8")
    except OSError:
        # 配置目录可能是只读的（域/杀软）：报告落到 writable_data_dir()。
        # 全程都跑完了，不该在最后一步把报告丢了还崩掉。
        out = config.writable_data_dir() / "selftest.txt"
        out.write_text("\n".join(lines), encoding="utf-8")
    _append_log(f"自检结束，报告：{out}")
    print(f"\n报告: {out}")
    print(f"运行目录: {rep.get('work_dir')}")
    return 0 if not rep.get("errors") else 1


def main() -> None:
    had_stdout = _fix_stdio()
    _install_crash_handlers()
    argv = sys.argv[1:]
    # 只有在完全没有 stdout（双击启动的 GUI 版）时才去借父进程控制台；
    # 已经有管道/重定向时再 AttachConsole 反而会把输出抢走，命令行就看不到结果了
    if not had_stdout and ("--version" in argv or "--selftest" in argv):
        _attach_console()
    if "--version" in argv:
        from app import __version__

        print(f"GeoLocator {__version__}")
        return
    if "--selftest" in argv:
        raise SystemExit(_selftest([a for a in argv if a != "--selftest"]))

    from app.ui import main as ui_main

    # 把图片拖到 exe 图标上时，Windows 会把路径作为第一个参数传进来
    target = ""
    if "--open" in argv:
        i = argv.index("--open")
        target = argv[i + 1] if i + 1 < len(argv) else ""
    elif argv and not argv[0].startswith("--"):
        target = argv[0]

    from pathlib import Path

    if target and Path(target.strip('"')).is_file():
        ui_main(target.strip('"'))
        return

    ui_main()


if __name__ == "__main__":
    main()
