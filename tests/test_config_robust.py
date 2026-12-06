"""回归：手改 config.json 不能把程序弄得起不来。

现场三种写法都会在**启动**阶段直接崩（不是运行到一半才炸）：
  {"proxies": {...}}      → property 'proxies' has no setter
  文件内容是 null         → 'NoneType' object has no attribute 'pop'
  {"api_key": null}       → 每次运行都在 ready 里 'NoneType' has no attribute 'strip'

用户恰恰最爱照抄设置页上的字段名（proxies / ready / geo_providers 都是只读属性）。
"""
import json
import os
import sys
import tempfile
from pathlib import Path

# 临时目录必须落在项目内的 data/_tmp 下并事后删掉。
# 这台机器上 tempfile.gettempdir() 会退化成"当前目录"（系统 TEMP 被判不可写），
# 直接 mkdtemp() 会把一堆 geo_cfg_* 丢在项目根上。
_TMP_ROOT = Path(__file__).resolve().parent.parent / "data" / "_tmp"
_TMP_ROOT.mkdir(parents=True, exist_ok=True)
_CFG_DIR = Path(tempfile.mkdtemp(prefix="geo_cfg_", dir=_TMP_ROOT))
os.environ["GEO_CONFIG_DIR"] = str(_CFG_DIR)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import config  # noqa: E402

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def write(content) -> None:
    p = _CFG_DIR / "config.json"
    p.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")


def main() -> int:
    print("[1] 只读属性名不能当字段写进去")
    for bad, want_ready in (
        ({"proxies": {"http": "1.2.3.4:8080"}}, False),
        ({"ready": True}, False),
        ({"geo_providers": ["高德"]}, False),
        ({"proxies": None, "ready": None, "geo_providers": None, "api_key": "sk-a"}, True),
    ):
        write(bad)
        try:
            cfg = config.load()
            ok = cfg.ready is want_ready
        except Exception as exc:
            ok = False
            cfg = None
            print("     崩溃：", type(exc).__name__, exc)
        check(f"{list(bad)} 能加载（ready={want_ready}）", ok)
        if cfg is not None:
            check("  geo_providers 是列表", isinstance(cfg.geo_providers, list), cfg.geo_providers)

    print("[2] 文件本身不是对象")
    for raw in ("null", "[]", '"x"', ""):
        write(raw)
        try:
            cfg = config.load()
            ok = cfg.ready is False
        except Exception as exc:
            ok = False
            print("     崩溃：", type(exc).__name__, exc)
        check(f"内容 {raw!r} 回落到默认配置", ok)

    print("[3] null / 类型写错的字段按默认值处理")
    write({"api_key": None, "model": None, "base_url": None, "amap_key": None,
           "timeout": "abc", "keep_runs": None, "temperature": "9", "welcomed": "true"})
    cfg = config.load()
    check("api_key 回落为空串", cfg.api_key == "", repr(cfg.api_key))
    check("model 回落为默认", cfg.model == "deepseek-flash", cfg.model)
    check("ready 不抛异常且为 False", cfg.ready is False)
    check("geo_providers 不抛异常", cfg.geo_providers == ["OSM"], cfg.geo_providers)
    check("timeout 非法值回落 120", cfg.timeout == 120, cfg.timeout)
    check("keep_runs 回落 20", cfg.keep_runs == 20, cfg.keep_runs)
    check("temperature 夹到 0~2", cfg.temperature == 2.0, cfg.temperature)
    check("字符串 true 认成 True", cfg.welcomed is True, cfg.welcomed)

    print("[4] 数值越界要夹住")
    write({"timeout": 99999, "keep_runs": -3, "temperature": -1})
    cfg = config.load()
    check("timeout 上限 600", cfg.timeout == 600, cfg.timeout)
    check("keep_runs 不为负", cfg.keep_runs == 0, cfg.keep_runs)
    check("temperature 不为负", cfg.temperature == 0.0, cfg.temperature)

    print("[5] 正常配置照常读出来（别把好配置改坏）")
    write({"api_key": "sk-good", "model": "deepseek-pro", "timeout": 45, "keep_runs": 7,
           "vision": {"enabled": True, "model": "qwen-vl-max", "base_url": "https://x/v1"}})
    cfg = config.load()
    check("api_key", cfg.api_key == "sk-good", cfg.api_key)
    check("model", cfg.model == "deepseek-pro", cfg.model)
    check("timeout", cfg.timeout == 45, cfg.timeout)
    check("keep_runs", cfg.keep_runs == 7, cfg.keep_runs)
    check("vision.enabled", cfg.vision.enabled is True, cfg.vision.enabled)
    check("vision.model", cfg.vision.model == "qwen-vl-max", cfg.vision.model)

    print("[6] 配置目录存在但写不进去时，运行目录要自己换个地方")
    # 现场：打包后的 exe 在只读的 %APPDATA%\GeoLocator 上跑 --selftest，
    # 建 runs 目录抛 OSError，整个流程第一次运行就退 1，用户看不到原因。
    blocker = _CFG_DIR / "blocker"
    blocker.write_text("x", encoding="utf-8")     # 拿一个文件占住目录位置
    _orig = config.config_dir
    config.config_dir = lambda: blocker
    try:
        r = config.runs_root()
    finally:
        config.config_dir = _orig
    check("没有落在写不进去的位置", r != blocker / "runs", r)
    check("退到的目录确实能写", r.exists() and os.access(r, os.W_OK), r)

    print("[7] 历史报告里的坐标是字符串时，界面不该崩")
    try:
        from app.ui import _fnum
    except Exception as exc:      # 没有 tkinter 的机器跳过这一段
        print(f"  跳过（ui 不可用：{exc}）")
    else:
        check('_fnum("39.9042") 能转', _fnum("39.9042") == 39.9042, _fnum("39.9042"))
        check("_fnum(None) → None", _fnum(None) is None, _fnum(None))
        check('_fnum("abc") → None', _fnum("abc") is None, _fnum("abc"))
        check("_fnum(True) → None", _fnum(True) is None, _fnum(True))

    print("OK" if not FAILS else f"FAILED: {FAILS}")
    import shutil

    shutil.rmtree(_CFG_DIR, ignore_errors=True)
    return 0 if not FAILS else 1


if __name__ == "__main__":
    raise SystemExit(main())
