"""降级说明必须说真话：填了 Key 但被拒，不能再写"未配置 Key"。

背景：用户填了 Key，跑完却看到「未配置大模型 API Key」——
真实原因是 401（那把 Key 是地图 Key，被 DeepSeek 拒了）。
旧代码在 LLM 调用失败时复用"没配 Key"的兜底文案，把故障藏了起来。
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from PIL import Image

from app import config as cfgmod
from app import llm as llmmod
from app import pipeline

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


def _report(**ev):
    base = {"evidence": {"exif": {}, "lookups": {}}, "errors": [], "llm": {}}
    base["evidence"].update(ev)
    return base


def test_classify():
    print("[1] 报错分类")
    head, steps = pipeline._explain_llm_failure("API Key 无效（401）。到设置里检查 Key 和 Base URL。")
    check("401 判定为 Key 被拒", "401" in head and "拒绝" in head, head)
    check("401 提示 sk- 开头", any("sk-" in s for s in steps), str(steps))
    check("401 提示别贴地图 Key", any("高德" in s for s in steps), str(steps))

    head, steps = pipeline._explain_llm_failure("HTTPSConnectionPool: SSLError CERTIFICATE_VERIFY_FAILED")
    check("SSL 判定为证书/代理", "SSL" in head or "证书" in head, head)

    head, _ = pipeline._explain_llm_failure("账户余额不足（402）。")
    check("402 判定为余额", "402" in head, head)

    head, _ = pipeline._explain_llm_failure("请求超时")
    check("超时单独归类", "超时" in head, head)

    head, _ = pipeline._explain_llm_failure("")
    check("空错误也有兜底标题", bool(head), head)


def test_fallback_text():
    print("[2] 兜底文案分两种")
    lk = {"lookups": {"plates": [{"plate": "苏A", "strength": "strong", "admin1": "江苏省", "admin2": "南京市"}]}}

    no_key = pipeline._local_only_fallback(_report(**lk), None, None, reason=None)
    check("真没 Key：still 说未配置", "未配置" in no_key["explanation"], no_key["explanation"])
    check("真没 Key：degraded=no_key", no_key.get("degraded") == "no_key", no_key.get("degraded"))

    bad = pipeline._local_only_fallback(_report(**lk), None, None,
                                       reason="API Key 无效（401）。到设置里检查 Key 和 Base URL。")
    check("有 Key 被拒：不再说未配置", "未配置" not in bad["explanation"], bad["explanation"])
    check("有 Key 被拒：说清是 Key 被拒", "401" in bad["explanation"] and "拒绝" in bad["explanation"],
          bad["explanation"])
    check("有 Key 被拒：明说 Key 已填", "Key 是填了的" in bad["explanation"], bad["explanation"])
    check("有 Key 被拒：degraded=llm_failed", bad.get("degraded") == "llm_failed", bad.get("degraded"))
    check("有 Key 被拒：下一步指向设置/测试连接",
          any("设置" in s or "测试连接" in s for s in bad["next_steps"]), str(bad["next_steps"]))
    check("本地线索照样保留", any("苏A" in c for c in bad["evidence_chain"]), str(bad["evidence_chain"]))

    ssl = pipeline._local_only_fallback(_report(), None, None, reason="SSL: CERTIFICATE_VERIFY_FAILED")
    check("SSL 降级：提示代理", any("代理" in s for s in ssl["next_steps"]), str(ssl["next_steps"]))


def test_gps_shortcut():
    print("[3] 有 GPS 时不受 Key 影响")
    rep = _report(exif={"gps": {"lat": 36.05, "lon": 120.32}})
    out = pipeline._local_only_fallback(rep, None, None, reason="API Key 无效（401）")
    check("GPS 直接给坐标", out["final"]["lat"] == 36.05 and "GPS" in out["final"]["name"], str(out["final"]))


def test_pipeline_path():
    print("[4] 流水线：LLM 401 → 报告说明忠于原因")
    tmp = Path(tempfile.mkdtemp())
    img = tmp / "t.jpg"
    Image.new("RGB", (640, 480), (120, 130, 140)).save(img)

    cfg = cfgmod.Config()
    cfg.api_key = "fake-non-sk-key-for-test"   # 有 Key，但不是 DeepSeek 的
    cfg.model = "deepseek-flash"
    cfg.enable_ocr = False
    cfg.enable_reverse_search = False
    cfg.ocr_engine = "local"

    def boom(self, *a, **kw):
        raise llmmod.LLMError("API Key 无效（401）。到设置里检查 Key 和 Base URL。")

    orig = llmmod.LLM.chat_json
    llmmod.LLM.chat_json = boom
    try:
        rep = pipeline.run(img, cfg, tmp / "runs")
    finally:
        llmmod.LLM.chat_json = orig

    expl = (rep["final"] or {}).get("explanation", "")
    check("流水线说明不再写未配置", "未配置" not in expl, expl)
    check("流水线说明写 401", "401" in expl, expl)
    check("错误列表留了现场", any("401" in e for e in rep["errors"]), str(rep["errors"]))


if __name__ == "__main__":
    test_classify()
    test_fallback_text()
    test_gps_shortcut()
    test_pipeline_path()
    print()
    if FAILS:
        print(f"{len(FAILS)} 项失败：{FAILS}")
        sys.exit(1)
    print("全绿")
