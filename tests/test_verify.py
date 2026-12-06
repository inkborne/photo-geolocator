"""卫星回验回归：评分回填、无模型跳过、模型失败降级，三条路径都不能把主流程带崩。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests

from app import imaging, verify
from app.config import Config

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "tiles"
WORK = ROOT / "tmp_verify_test"
PHOTO = Path.home() / "Desktop" / "919654380c25fbacb6fc08dd25016a93.jpg"
# 桌面那张图是当初手边正好有的样图；换台机器就没有了。
# 回验只要求"一张能打开的图"，用仓库自带的 fixtures 顶上，测试不再依赖个人桌面。
if not PHOTO.exists():
    for _p in (ROOT / "data" / "fixtures" / "sign_night.jpg",
               ROOT / "data" / "fixtures" / "street_sign.jpg",
               ROOT / "data" / "fixtures" / "gugong.jpg",
               ROOT / "data" / "fixtures" / "navy.png"):
        if _p.exists():
            PHOTO = _p
            break

CANDS = [
    {"name": "北京市东城区", "lat": 39.9173, "lon": 116.3908},
    {"name": "成都市武侯区", "lat": 30.6468, "lon": 103.9802},
]


class FakeLLM:
    """假读图模型：只关心它收到了什么、返回什么。

    verify 现在跟"读字"共用端点（专用视觉模型 > deepseek-flash），
    所以替身也要带一份 cfg 和 read_images。
    """

    def __init__(self, payload, usable=True):
        self.payload = payload
        self.got = []
        self.cfg = Config()
        self.cfg.base_url = "https://api.deepseek.com"
        self.cfg.api_key = "sk-test" if usable else ""

    def read_images(self, blobs, instruction, endpoint=None, max_tokens=2000, thinking=None,
                    cancel=None):
        self.got.append({"size": len(blobs[0]), "endpoint": endpoint, "thinking": thinking})
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def _log(m, l="info"):
    print(f"  [{l}] {m}")


def run_case(label, llm, expect):
    print(f"\n--- {label} ---")
    cands = [dict(c) for c in CANDS]
    work = WORK / label
    photo = imaging.open_image(PHOTO)
    s = requests.Session()
    s.headers["User-Agent"] = "GeoLocator/1.0"
    res = verify.verify(cands, photo, work, CACHE, s, llm, _log, limit=2)
    ok = True
    for k, v in expect.items():
        got = res.get(k)
        good = v(got) if callable(v) else got == v
        if not good:
            ok = False
            print(f"  ✗ {k}: 期望 {v} 实际 {got!r}")
    print(f"  结果 {'OK' if ok else 'FAIL'} | enabled={res.get('enabled')} skipped={res.get('skipped')!r}")
    return ok, res, cands


def main():
    if not PHOTO.exists():
        raise SystemExit(f"测试图不存在：{PHOTO}")

    all_ok = True

    # 1) 没有可用的读图端点：干净跳过，不能报错
    no_vision = FakeLLM({}, usable=False)
    ok, res, _ = run_case("跳过", no_vision, {"enabled": False, "items": lambda v: v == []})
    all_ok &= ok

    # 2) 正常评分：A 高分 B 低分，cands 要被写回 sat_score
    payload = {
        "comparisons": [
            {"id": "A", "score": 0.85, "match": "宫殿中轴对称、大片琉璃瓦屋顶", "mismatch": "视角差异较大"},
            {"id": "B", "score": 0.15, "match": "都是城市建成区", "mismatch": "路网为棋盘格，与照片的园林环境矛盾"},
        ],
        "verdict": "A 明显更吻合",
    }
    ok, res, cands = run_case(
        "评分",
        FakeLLM(payload),
        {"enabled": True, "best": "北京市东城区", "verdict": "A 明显更吻合"},
    )
    all_ok &= ok
    scores = {c["name"]: c.get("sat_score") for c in cands}
    print("  sat_score:", scores)
    if scores.get("北京市东城区") != 0.85 or scores.get("成都市武侯区") != 0.15:
        all_ok = False
        print("  ✗ sat_score 没正确写回候选")
    if res.get("sheet") and not Path(res["sheet"]).exists():
        all_ok = False
        print("  ✗ 对比图路径不存在")

    # 3) 视觉模型抛异常：降级为跳过，不抛出去
    ok, res, _ = run_case("异常", FakeLLM(RuntimeError("模拟 500")), {"enabled": False})
    all_ok &= ok
    if "模型调用失败" not in (res.get("skipped") or ""):
        all_ok = False
        print("  ✗ 异常没有落进 skipped")

    # 4) 模型返回垃圾（没有 comparisons）：也要降级
    ok, res, _ = run_case("垃圾", FakeLLM({"foo": "bar"}), {"enabled": False})
    all_ok &= ok

    # 5) 候选全无坐标：跳过
    print("\n--- 无坐标 ---")
    res = verify.verify([{"name": "x", "lat": None, "lon": None}], imaging.open_image(PHOTO),
                        WORK / "nocoord", CACHE, requests.Session(), FakeLLM(payload), _log)
    if res.get("enabled") or not res.get("skipped"):
        all_ok = False
        print("  ✗ 无坐标候选应跳过")
    else:
        print(f"  结果 OK | skipped={res['skipped']!r}")

    # 6) 模型自认"没得比"却给高分：必须压回 0.5，否则错误候选会被顶上去
    payload_no_basis = {
        "comparisons": [
            {"id": "A", "score": 0.90,
             "match": "都是城市",
             "mismatch": "照片为地面近景，无法直接看到卫星图中的道路走向和周边建筑细节。"},
            {"id": "B", "score": 0.30,
             "match": "都是建成区",
             "mismatch": "路网形态与照片背景不符"},
        ],
        "verdict": "A 更吻合",
    }
    ok, res, cands = run_case("无从比对", FakeLLM(payload_no_basis), {"enabled": True})
    all_ok &= ok
    scores = {c["name"]: c.get("sat_score") for c in cands}
    print("  sat_score:", scores)
    if scores.get("北京市东城区") != 0.5:
        all_ok = False
        print(f"  ✗ 自述无从比对却给了 {scores.get('北京市东城区')}，应压到 0.5")
    if res.get("best"):
        all_ok = False
        print(f"  ✗ 无从比对时不该选出最佳候选，却选了 {res['best']}")

    # 7) 全部候选都"没得比"：不能让日志断言"结论可信度要往下调"——
    #    按终判规则第 7 条，近景/室内照片的卫星图不算否定证据，说成"存疑"会误导用户
    print("\n--- 全部不可比 ---")
    payload_all_nb = {
        "comparisons": [
            {"id": "A", "score": 0.90, "match": "都是城市",
             "mismatch": "照片为地面近景仰视，无法直接看到卫星图中的院落轮廓。"},
            {"id": "B", "score": 0.85, "match": "都是建成区",
             "mismatch": "室内特写，卫星图上没有可比参照。"},
        ],
        "verdict": "无法比对",
    }
    seen: list[tuple[str, str]] = []
    res = verify.verify([dict(c) for c in CANDS], imaging.open_image(PHOTO), WORK / "allnb",
                        CACHE, requests.Session(), FakeLLM(payload_all_nb),
                        lambda m, l="info": seen.append((l, m)), limit=2)
    msgs = [m for _, m in seen]
    if not all(it.get("no_basis") for it in res.get("items") or []):
        all_ok = False
        print(f"  ✗ 全部不可比时 no_basis 没标全: {res.get('items')}")
    if any("要往下调" in m for m in msgs):
        all_ok = False
        print("  ✗ 全部不可比却断言「结论可信度要往下调」")
    if not any("不可比" in m for m in msgs):
        all_ok = False
        print("  ✗ 没说明这是「卫星图不可比」")
    print("  结果 OK" if all_ok else "  结果 FAIL")
    print("  日志:", msgs[-1] if msgs else "(空)")

    # 8) 候选全是行政区级：z16 卫星图上就是一片随机街区，比了也是噪声，
    #    应该干净跳过而不是给个 0.1 去压结论
    print("\n--- 只有行政区级 ---")
    admin = [
        {"name": "北京市东城区", "lat": 39.9173, "lon": 116.3908, "level": "district"},
        {"name": "成都市", "lat": 30.6468, "lon": 103.9802, "level": "city"},
        {"name": "中国", "lat": 35.0, "lon": 105.0, "level": "country"},
    ]
    res = verify.verify([dict(c) for c in admin], imaging.open_image(PHOTO), WORK / "admin",
                        CACHE, requests.Session(), FakeLLM(payload), _log, limit=3)
    if res.get("enabled") or "行政区" not in (res.get("skipped") or ""):
        all_ok = False
        print(f"  ✗ 行政区级候选应跳过，实际 enabled={res.get('enabled')} skipped={res.get('skipped')!r}")
    else:
        print(f"  结果 OK | skipped={res['skipped']!r}")

    print("\n结果:", "OK" if all_ok else "FAIL")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
