"""本机体检：跑全部测试，把结果写进 体检输出.txt。

用法（在项目根目录）：
    .venv\\Scripts\\python.exe run_checks.py
    .venv\\Scripts\\python.exe run_checks.py --llm     # 额外用真实 Key 量一次请求耗时
或直接双击 体检.bat。

不修改任何代码，只在项目根留下 体检输出.txt。
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
TESTS = sorted(p.name for p in ROOT.glob("test_*.py"))
# tests/ 子目录的用例也要进体检：漏掉它就等于给"全绿"开后门
TESTS += sorted(f"tests/{p.name}" for p in (ROOT / "tests").glob("test_*.py"))
TIMEOUT = 420


def env_report() -> list[str]:
    lines = [f"python: {sys.version.split()[0]}  ({sys.executable})"]
    try:
        import tkinter

        lines.append(f"tkinter: OK ({tkinter.TkVersion})")
    except Exception as exc:
        lines.append(f"tkinter: 不可用 — {exc}")
    for mod in ("rapidocr_onnxruntime", "PIL", "requests", "playwright"):
        try:
            m = __import__(mod)
            lines.append(f"{mod}: {getattr(m, '__version__', 'OK')}")
        except Exception as exc:
            lines.append(f"{mod}: 不可用 — {exc}")
    return lines


def run_one(name: str) -> tuple[int, float, str]:
    t0 = time.time()
    try:
        p = subprocess.run(
            [sys.executable, "-X", "utf8", name],
            cwd=str(ROOT), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=TIMEOUT,
        )
        out = (p.stdout or "") + (("\n[stderr]\n" + p.stderr) if p.stderr else "")
        return p.returncode, time.time() - t0, out
    except subprocess.TimeoutExpired:
        return 124, time.time() - t0, f"超时（>{TIMEOUT}s）"


def llm_probe(out: list[str]) -> None:
    """用配置里的真实 Key 量一次最小请求。只报耗时和状态，不打印 Key。"""
    out.append("\n===== LLM 实测 =====")
    try:
        from app import config as cfgmod
        from app import llm

        cfg = cfgmod.load()   # 用真实配置里的 Key；空 Config() 只会永远"未配置 Key，跳过"
        if not cfg.ready:
            out.append("未配置 Key，跳过")
            return
        client = llm.LLM(cfg, logger=lambda m, l="info": out.append(f"  [{l}] {m}"))
        t0 = time.time()
        try:
            got = client.chat_json(
                '只输出 JSON：{"ok": true}',
                "回复一个 ok 字段即可。",
                max_tokens=2000,
            )
            out.append(f"chat_json 成功，耗时 {time.time() - t0:.1f}s，返回 {str(got)[:120]}")
        except Exception as exc:
            out.append(f"chat_json 失败，耗时 {time.time() - t0:.1f}s — {type(exc).__name__}: {exc}")
        out.append(f"（配置 timeout={cfg.timeout}s，model={cfg.model}）")
    except Exception as exc:
        out.append(f"探测本身出错：{exc}")


def main() -> int:
    out: list[str] = []
    out.append("GeoLocator 本机体检")
    out.append(time.strftime("%Y-%m-%d %H:%M:%S"))
    out.append("\n===== 环境 =====")
    out.extend(env_report())

    out.append(f"\n===== 测试（共 {len(TESTS)} 个）=====")
    failed = []
    for name in TESTS:
        rc, sec, text = run_one(name)
        mark = "PASS" if rc == 0 else "FAIL"
        out.append(f"\n[{mark}] {name}  rc={rc}  {sec:.1f}s")
        tail = [ln for ln in text.strip().splitlines() if ln.strip()][-25:]
        out.extend("  " + ln for ln in tail)
        if rc != 0:
            failed.append(name)

    out.append("\n===== 汇总 =====")
    out.append(f"通过 {len(TESTS) - len(failed)} / {len(TESTS)}")
    if failed:
        out.append("失败：" + "、".join(failed))

    if "--llm" in sys.argv:
        llm_probe(out)

    report = ROOT / "体检输出.txt"
    report.write_text("\n".join(out), encoding="utf-8")
    print("\n".join(out[-40:]))
    print(f"\n完整结果已写入：{report}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
