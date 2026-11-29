"""配置读写：API key、模型、可选视觉模型。存放在 %APPDATA%\\GeoLocator\\config.json。"""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path


def _writable(p: Path) -> bool:
    try:
        p.mkdir(parents=True, exist_ok=True)
        probe = p / ".write_test"
        probe.write_text("x", encoding="utf-8")
        if probe.read_text(encoding="utf-8") != "x":
            return False
        try:
            probe.unlink()
        except Exception:
            # 杀软实时扫描常把"刚写完就删"的文件短暂锁住；写入本身成功了
            # 就是可写，删不掉不算失败——否则整个目录被误判，配置一路退到
            # 临时目录，用户会看到"Key 凭空消失"。
            pass
        return True
    except Exception:
        return False


def _readable_config(p: Path) -> bool:
    """该目录里是否已有一份可正常解析的 config.json（不论当前是否可写）。

    关键场景：%APPDATA%\\GeoLocator 在域环境/杀软下可能**只读**（读得到却写不进）。
    纯按可写性选目录会把它跳过、回退到一个没有配置的位置，于是永远读不到
    welcomed=true、永远弹欢迎向导、"Key 凭空消失"。先认「已有且可读」能根治。"""
    try:
        t = (p / "config.json").read_text(encoding="utf-8-sig")
        json.loads(t)
        return True
    except Exception:
        return False


def app_root() -> Path:
    """程序所在目录：打包后是 exe 所在目录，源码运行时是项目根。"""
    import sys

    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def config_dir() -> Path:
    """配置目录，逐级回退。

    0) 环境变量 GEO_CONFIG_DIR（测试/多开用，明确指定就不许再猜）
    1) 候选顺序：exe 旁 data/（便携模式）> %APPDATA%\\GeoLocator >
       %LOCALAPPDATA%\\GeoLocator > ~/.geolocator > 临时目录/GeoLocator

    **先认「已有且可读」的配置**（不论该目录当前是否可写），再用第一个可写位置。
    否则 %APPDATA% 在域/杀软环境下若是只读，会被整段跳过、回退到没有配置的目录，
    导致 welcomed 永远 False、每次启动都弹向导、Key 像凭空消失。
    """
    forced = (os.environ.get("GEO_CONFIG_DIR") or "").strip()
    if forced:
        # 契约："明确指定就不许再猜"。目录不可写也要照用——读路径照常，
        # 保存时 save() 会明确报错，而不是偷偷写到用户的真实配置目录里去。
        return Path(forced)

    # 便携目录（exe 旁 data/）：只在里面「已有配置」时才算候选，绝不作为
    # 全新安装的落点——否则配置会落进 dist/，重新打包时被整个删掉（升级丢 Key）。
    portable = app_root() / "data"
    cands = []
    if os.environ.get("APPDATA"):
        cands.append(Path(os.environ["APPDATA"]) / "GeoLocator")
    if os.environ.get("LOCALAPPDATA"):
        cands.append(Path(os.environ["LOCALAPPDATA"]) / "GeoLocator")
    cands.append(Path(os.path.expanduser("~")) / ".geolocator")
    try:
        import tempfile

        cands.append(Path(tempfile.gettempdir()) / "GeoLocator")
    except Exception:
        # TEMP 被设成非法路径（例如 Git Bash 的 /tmp）时 gettempdir 会抛，
        # 不能因为这个把整个程序带崩
        pass
    # 所有候选（含便携目录），用于「已有配置」判定
    all_cands = [portable, *cands]

    # 1) 已有【且可读可写】的配置：能读能存，最佳落点
    for c in all_cands:
        if (c / "config.json").exists() and _readable_config(c) and _writable(c):
            return c
    # 2) 已有但只读可读的配置：保底，先保证不弹向导、Key 不丢；
    #    保存时再回退到可写位置（见 save），下次启动就会落到第 1 类
    for c in all_cands:
        if (c / "config.json").exists() and _readable_config(c):
            return c
    # 3) 全新安装：选第一个可写位置（排除便携目录，避免落进会被打包删除的 dist/）
    for c in cands:
        if _writable(c):
            return c
    raise RuntimeError("找不到可写的配置目录")


_CONFIG_PATH: Path | None = None


def config_path() -> Path:
    """配置文件路径。惰性求值：模块导入时不去建目录、写探针文件，
    否则 --version 这种只读操作也会在 import 阶段碰磁盘，找不到可写目录还会直接崩。"""
    global _CONFIG_PATH
    if _CONFIG_PATH is None:
        _CONFIG_PATH = config_dir() / "config.json"
    return _CONFIG_PATH


def writable_data_dir() -> Path:
    """一个**确实能写**的数据目录。

    配置目录可能是只读的（域环境 / 杀软把 %APPDATA%\\GeoLocator 设成只读）：
    那种情况下配置还能读（Key 不丢），但运行记录、瓦片必须换个地方写。
    """
    order: list[Path] = []
    if os.environ.get("LOCALAPPDATA"):
        order.append(Path(os.environ["LOCALAPPDATA"]) / "GeoLocator")
    order.append(Path(os.path.expanduser("~")) / ".geolocator")
    order.append(app_root() / "data")
    try:
        import tempfile

        order.append(Path(tempfile.gettempdir()) / "GeoLocator")
    except Exception:
        pass
    for c in order:
        if _writable(c):
            return c
    return app_root() / "data"


def runs_root() -> Path:
    """运行记录根目录（每次运行一个子目录，瓦片缓存在它旁边）。

    不能直接写 `config_dir() / "runs"`：配置目录存在但只读时（`config_dir()`
    第 2 档特意保留了这种目录，为的是不弹向导、Key 不丢），建 runs 目录会
    OSError，整个流程第一次运行就挂。打包后的自检就是这么失败过一次。
    """
    cands: list[Path] = []
    try:
        cands.append(config_dir() / "runs")
    except Exception:
        pass
    cands.append(writable_data_dir() / "runs")
    for d in cands:
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / f".write_test_{os.getpid()}"
            probe.write_text("x", encoding="utf-8")
            try:
                probe.unlink()
            except OSError:
                # 杀软实时扫描锁住刚写的探针不算"目录不可写"，口径同 _writable
                pass
            return d
        except Exception:
            continue
    raise RuntimeError("找不到可写的运行记录目录")



@dataclass
class VisionConfig:
    """可选的**专用**视觉端点（通义千问 VL / GLM-4V / GPT-4o 等任意 OpenAI 兼容端点）。

    留空也没关系：DeepSeek 端点上会自动用支持识图的 `deepseek-flash` 读图。
    这里配了就用这里的，一般只在想换更强的视觉模型时才需要填。"""

    enabled: bool = False
    base_url: str = ""
    api_key: str = ""
    model: str = ""


@dataclass
class Config:
    # 文本/推理主模型：DeepSeek（deepseek-flash 同时支持图片输入）
    base_url: str = "https://api.deepseek.com"
    api_key: str = ""
    model: str = "deepseek-flash"
    temperature: float = 0.2
    timeout: int = 120
    # 取证开关
    enable_reverse_search: bool = True
    enable_ocr: bool = True
    # 读字通道：auto=先模型、不支持再本地；model=只用模型；local=只用本地 RapidOCR
    ocr_engine: str = "auto"
    reverse_engine: str = "baidu"  # baidu / bing / sogou / so360 / both / all / none
    # 火力全开：无视上面选的引擎，四家识图全跑（百度 → 搜狗 → 360 → 必应）
    reverse_all_out: bool = False
    # 反查图用的浏览器
    chrome_path: str = ""
    vision: VisionConfig = field(default_factory=VisionConfig)
    # 地理编码（可选）。中文 POI 上比 OSM 准得多：photon 连"景枫中心"都查不到。
    # 留空则跳过，只用 OSM photon。
    amap_key: str = ""
    baidu_key: str = ""
    # 网络：留空走系统环境变量；填了就给所有 requests（LLM / 瓦片 / 地理编码）用。
    # 有些网络下 arcgisonline / photon 会被拦，只能靠代理绕。
    proxy: str = ""
    # 额外的根证书（.pem/.crt，或一个装着一堆 .pem 的目录）。
    # 只在「HTTPS 被中间人接管」时才需要：杀软/网关自签的那张根证书不在 certifi 里。
    # 留空也仍然会合并 Windows 证书库，所以大多数情况不用填。
    ca_bundle: str = ""
    # 界面
    last_dir: str = ""
    # 历史：最多保留多少次运行（每次约 1~3MB：原图缩略 + 证据图 + 瓦片）
    keep_runs: int = 20
    # 启动时自动清理旧运行目录。默认关：删别人的历史必须是显式选择
    auto_clean: bool = False
    # 首次使用向导是否已看过
    welcomed: bool = False

    @property
    def geo_providers(self) -> list[str]:
        out = []
        if (self.amap_key or "").strip():
            out.append("高德")
        if (self.baidu_key or "").strip():
            out.append("百度")
        return out or ["OSM"]

    @property
    def ready(self) -> bool:
        # 这里必须自己兜住 None：属性被外部赋成 None 时（老配置、外部脚本），
        # 少一个括号就是每次启动都 AttributeError
        return bool((self.api_key or "").strip()
                    and (self.base_url or "").strip()
                    and (self.model or "").strip())

    @property
    def proxies(self) -> dict | None:
        """给 requests 用的 proxies 参数。空串 → None（走环境变量/直连）。"""
        p = (self.proxy or "").strip()
        if not p:
            return None
        if "://" not in p:
            p = "http://" + p          # 用户往往只填 127.0.0.1:7890
        return {"http": p, "https": p}


_SCALARS = {"str": str, "int": int, "float": float, "bool": bool}


def _kind(name: str):
    """字段的标量类型；不是普通标量字段（vision / 只读属性 / 未知键）就给 None。

    `from __future__ import annotations` 让 __dataclass_fields__[k].type 变成字符串，
    所以这里按名字映射，而不是直接拿 type 去 isinstance。
    """
    f = Config.__dataclass_fields__.get(name)
    if f is None:                       # 未知键，以及 proxies / ready / geo_providers
        return None                     # 这类只读 property——写进去只会 AttributeError
    t = f.type if isinstance(f.type, str) else getattr(f.type, "__name__", "")
    return _SCALARS.get(t)


def _coerce(kind, value, default):
    """按字段类型把 JSON 里的值收干净；收不动就用默认值。

    手改 config.json 太常见了（用户照着设置页的字段名抄），一个 null 或 "abc"
    不该让整个程序起不来。
    """
    if value is None:
        return default
    try:
        if kind is bool:
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)):
                return bool(value)
            if isinstance(value, str):
                t = value.strip().lower()
                if t in ("1", "true", "yes", "on", "是", "开"):
                    return True
                if t in ("0", "false", "no", "off", "否", "关", ""):
                    return False
            return default
        if kind is int:
            if isinstance(value, bool):
                return default
            if isinstance(value, int):
                return value
            if isinstance(value, float):
                return int(value) if value.is_integer() else default
            if isinstance(value, str):
                t = value.strip()
                if t.lstrip("+-").isdigit():
                    return int(t)
            return default
        if kind is float:
            if isinstance(value, bool):
                return default
            if isinstance(value, (int, float)):
                return float(value)
            if isinstance(value, str):
                try:
                    return float(value.strip())
                except ValueError:
                    return default
            return default
        if kind is str:
            # 数字当字符串用是合理的（"12345" 之类的 id），None / dict 不是
            if isinstance(value, str):
                return value
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return str(value)
            return default
    except Exception:
        return default
    return default


def _clean_vision(v) -> VisionConfig:
    out = VisionConfig()
    if not isinstance(v, dict):
        return out
    for k in ("enabled", "base_url", "api_key", "model"):
        if k in v:
            setattr(out, k, _coerce(bool if k == "enabled" else str, v[k], getattr(out, k)))
    return out


def load() -> Config:
    path = config_path()
    if path.exists():
        try:
            # utf-8-sig：容忍别家工具写出来的 BOM（PowerShell 的 UTF8 就带），否则
            # json.loads 会炸、整个配置被当损坏丢弃，用户会觉得"Key 又没了"
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            # 坏配置先留副本再继续：文件里可能有 Key，下一次 save() 会覆盖它，
            # 不备份就真没了。备份失败也不影响启动。
            raw = {}
            try:
                (path.parent / (path.name + ".bak")).write_bytes(path.read_bytes())
            except OSError:
                pass
    else:
        # 一次性迁移：老版本把配置存在 exe 旁边的 data/，打包升级时那个目录会被
        # 整个删掉。新位置还没有配置时，从旧位置抢救一份（Key 都在里面）。
        # GEO_CONFIG_DIR 是测试/多开的显式隔离，不许偷偷去读真实配置。
        raw = {}
        if not os.environ.get("GEO_CONFIG_DIR"):
            legacy = app_root() / "data" / "config.json"
            if legacy != path:
                try:
                    raw = json.loads(legacy.read_text(encoding="utf-8-sig"))
                except Exception:
                    raw = {}
    # 文件内容可能是 null / 数组 / 字符串——pop 之前必须先确认是对象
    if not isinstance(raw, dict):
        raw = {}
    else:
        raw = dict(raw)
    vision = raw.pop("vision", None)
    cfg = Config()
    for k, v in raw.items():
        kind = _kind(k)
        if kind is None:
            continue
        setattr(cfg, k, _coerce(kind, v, getattr(cfg, k)))
    cfg.vision = _clean_vision(vision)
    # 数值兜底。keep_runs 语义统一为：0 = 不限制，1~500 = 保留最近 N 次；
    # 负数夹回 0（不限制），null/写坏由 _coerce 回落默认 20。超时不能是 0。
    cfg.timeout = max(5, min(int(cfg.timeout or 120), 600))
    cfg.keep_runs = max(0, min(int(cfg.keep_runs or 0), 500))
    cfg.temperature = max(0.0, min(float(cfg.temperature or 0.0), 2.0))
    # 读字通道只认这三个值，写坏了就当默认
    if str(getattr(cfg, "ocr_engine", "") or "").strip().lower() not in ("auto", "model", "local"):
        cfg.ocr_engine = "auto"
    else:
        cfg.ocr_engine = str(cfg.ocr_engine).strip().lower()
    # 反搜引擎同理：老配置里可能只有 baidu/none，写坏了按「百度优先」处理
    _rev = str(getattr(cfg, "reverse_engine", "") or "").strip().lower()
    cfg.reverse_engine = (_rev if _rev in ("baidu", "bing", "sogou", "so360", "both", "all", "none")
                          else "baidu")
    cfg.reverse_all_out = bool(getattr(cfg, "reverse_all_out", False))
    # 允许用环境变量覆盖，方便命令行/CI
    if os.environ.get("DEEPSEEK_API_KEY"):
        cfg.api_key = os.environ["DEEPSEEK_API_KEY"]
    if os.environ.get("GEO_LLM_BASE_URL"):
        cfg.base_url = os.environ["GEO_LLM_BASE_URL"]
    if os.environ.get("GEO_LLM_MODEL"):
        cfg.model = os.environ["GEO_LLM_MODEL"]
    return cfg


def _atomic_write(path: Path, data: str) -> None:
    """临时文件 + os.replace 原子替换。

    直接 write_text 是截断式写入：写一半断电/被杀软打断会留下半截 JSON，
    下次 load() 把整个配置当损坏清空，再来一次 save() 就把 Key 全冲掉了。
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(data, encoding="utf-8")
    os.replace(tmp, path)


def save(cfg: Config) -> None:
    global _CONFIG_PATH
    data = json.dumps(asdict(cfg), ensure_ascii=False, indent=2)
    try:
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(path, data)
    except OSError:
        if (os.environ.get("GEO_CONFIG_DIR") or "").strip():
            # 显式隔离目录写不进去就明确报错：偷偷落回真实配置目录，
            # 测试会污染用户配置、多开两实例会互相覆盖——那正是"不许再猜"的含义。
            raise
        # 首选目录不可写（域/杀软环境真实存在，本机 %APPDATA%\\GeoLocator 即只读）时，
        # 依次回退到更稳的持久位置：优先 %LOCALAPPDATA%（不在 dist 内、重打包不会丢），
        # 再 ~/.geolocator，最后才落 exe 旁 data/。避免「升级丢 Key」。
        alts = []
        if os.environ.get("LOCALAPPDATA"):
            alts.append(Path(os.environ["LOCALAPPDATA"]) / "GeoLocator")
        alts.append(Path(os.path.expanduser("~")) / ".geolocator")
        alts.append(app_root() / "data")
        saved = False
        for alt in alts:
            try:
                alt.mkdir(parents=True, exist_ok=True)
                _atomic_write(alt / "config.json", data)
                _CONFIG_PATH = alt / "config.json"  # 本进程内后续读写一致
                saved = True
                break
            except OSError:
                continue
        if not saved:
            raise


def detect_chrome() -> str:
    """找一个可用的 Chrome：配置 > Chrome for Testing > 系统安装。"""
    cands = []
    local = os.environ.get("LOCALAPPDATA", "")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pfx86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    if local:
        cands.append(Path(local) / "Google" / "Chrome" / "Application" / "chrome.exe")
    cands += [
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pfx86) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    cands += [
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pfx86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    for c in cands:
        if c.exists():
            return str(c)
    return ""
