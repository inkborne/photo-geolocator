"""模型偶发吐半截 JSON 时，要自动放宽预算重试，而不是整轮判"未定"。

现场：3072×4552 的湖边花海图，第一轮返回的 JSON 在第一个 clue 中途断掉，
报告直接变「未定 0%」——其实模型已经读到了水印里的 GPS 坐标。

另外钉住 _send 的取消链路（C5 回归）：stream=True、拿到响应头就登记、
取消立刻掐连接；以及 response_format 400 降级（C6）。
"""
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import llm as llmmod
from app.config import Config

FAILS = []


def check(name, cond, extra=""):
    print(("  ok   " if cond else "  FAIL ") + name + (f"  → {extra}" if extra and not cond else ""))
    if not cond:
        FAILS.append(name)


GOOD = json.dumps({"clues": [{"text": "40°13'50\"N", "kind": "other"}], "candidates": []}, ensure_ascii=False)
TRUNC = '{"language":{"primary":"中文"},"clues":[{"text":"40°13\'50\\"N","kind":"other"'   # 缺结尾


class FakeLLM(llmmod.LLM):
    """按脚本返回若干次响应，记录每次的 payload。"""

    def __init__(self, script):
        super().__init__(Config(api_key="sk-test", model="deepseek-flash"))
        self.script = list(script)
        self.calls = []

    def _post(self, url, key, payload, timeout, cancel=None):
        self.calls.append(payload)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def resp(content, finish="stop"):
    return {"choices": [{"message": {"content": content}, "finish_reason": finish}]}


def test_truncated_then_ok():
    print("[1] 第一次被截断 → 放宽预算重试")
    llm = FakeLLM([resp(TRUNC, "length"), resp(GOOD)])
    obj = llm.chat_json("sys", "user", max_tokens=3000)
    check("最终拿到对象", obj.get("clues"), obj)
    check("重试了一次（共 2 次请求）", len(llm.calls) == 2, len(llm.calls))
    check("第二次预算翻倍", llm.calls[1]["max_tokens"] == 6000, llm.calls[1]["max_tokens"])
    check("第二次关掉思考", llm.calls[1].get("thinking") == {"type": "disabled"}, llm.calls[1].get("thinking"))
    check("第一次不带 thinking 字段", "thinking" not in llm.calls[0], llm.calls[0].keys())


def test_always_broken():
    print("[2] 两次都坏 → 抛出，不能假装成功")
    llm = FakeLLM([resp(TRUNC, "length"), resp(TRUNC, "length")])
    try:
        llm.chat_json("sys", "user", max_tokens=3000)
        check("应当抛错", False)
    except llmmod.LLMError as exc:
        check("抛 LLMError", True)
        check("报错提到 JSON", "JSON" in str(exc), str(exc))
    check("只试了两次，别无限重试", len(llm.calls) == 2, len(llm.calls))


def test_empty_then_ok():
    print("[3] content 空、只有 reasoning → 仍能捞出来")
    llm = FakeLLM([{"choices": [{"message": {"content": "", "reasoning_content": GOOD}, "finish_reason": "stop"}]}])
    obj = llm.chat_json("sys", "user")
    check("从 reasoning 捞到", obj.get("clues"), obj)
    check("一次就成，不重试", len(llm.calls) == 1, len(llm.calls))

    llm2 = FakeLLM([resp("", "length"), resp(GOOD)])
    obj2 = llm2.chat_json("sys", "user", max_tokens=2000)
    check("真空内容会重试并成功", obj2.get("clues") and len(llm2.calls) == 2, len(llm2.calls))


def test_error_not_retried():
    print("[4] 401 这类错误不重试")
    llm = FakeLLM([llmmod.LLMError("API Key 无效（401）。"), resp(GOOD)])
    try:
        llm.chat_json("sys", "user")
        check("应当抛 401", False)
    except llmmod.LLMError as exc:
        check("401 直接上抛", "401" in str(exc), str(exc))
    check("没有浪费第二次请求", len(llm.calls) == 1, len(llm.calls))


def test_budget_cap():
    print("[5] 预算上限 8000")
    llm = FakeLLM([resp(TRUNC, "length"), resp(GOOD)])
    llm.chat_json("sys", "user", max_tokens=6000)
    check("封顶 8000", llm.calls[1]["max_tokens"] == 8000, llm.calls[1]["max_tokens"])


def test_no_key(  ):
    print("[6] 没 Key 直接拒")
    l = llmmod.LLM(Config(api_key=""))
    try:
        l.chat_json("s", "u")
        check("应当抛", False)
    except llmmod.LLMError as exc:
        check("提示未配置", "API Key" in str(exc), str(exc))


class FakeStreamResp:
    """假流式响应：iter_content 按块吐；block=True 时吐完吊住，模拟服务端慢慢生成。"""

    def __init__(self, status=200, chunks=(), block=False):
        self.status_code = status
        self._chunks = list(chunks)
        self._block = block
        self.closed = False

    def iter_content(self, chunk_size=1):
        for c in self._chunks:
            yield c
        if self._block:
            for _ in range(200):        # 最多 10s 兜底；close 后立刻退出
                if self.closed:
                    break
                time.sleep(0.05)
            raise IOError("连接被掐断（模拟）")

    def close(self):
        self.closed = True


def test_send_chunked_body():
    print("[7] _send：stream=True、多块拼回完整 body（C5 回归）")
    rec = {}
    resp = FakeStreamResp(chunks=(b'{"a":', b"1", b"}"))
    real_post = llmmod.requests.post

    def fake_post(url=None, headers=None, json=None, **kw):
        rec["kw"] = kw
        return resp

    llmmod.requests.post = fake_post
    try:
        l = llmmod.LLM(Config(api_key="sk-test", model="m"))
        status, body = l._send("http://t/chat/completions", {}, {"x": 1}, 5)
        check("状态码原样带回", status == 200, status)
        check("多块拼回完整 body", body == b'{"a":1}', body)
        check("请求带 stream=True（响应头一到就登记）",
              rec["kw"].get("stream") is True, rec["kw"])
        check("读完顺手 close（work 里 close 独立 try）", resp.closed is True)
    finally:
        llmmod.requests.post = real_post


def test_response_format_downgrade():
    print("[8] response_format 400 → 去掉字段降级重试一次（C6 回归）")
    calls = []

    def fake_post(url=None, headers=None, json=None, **kw):
        calls.append(json)
        if json.get("response_format"):
            return FakeStreamResp(status=400, chunks=(b'{"error":"bad param"}',))
        return FakeStreamResp(chunks=(b'{"ok":1}',))

    real_post = llmmod.requests.post
    llmmod.requests.post = fake_post
    try:
        l = llmmod.LLM(Config(api_key="sk-test", model="m"))
        payload = {"model": "m", "messages": [], "response_format": {"type": "json_object"}}
        data = l._post("http://t/chat/completions", "sk-test", payload, 30)
        check("降级后拿到结果", data == {"ok": 1}, data)
        check("共 2 次请求（降级只重试一次）", len(calls) == 2, len(calls))
        check("第一次带 response_format", "response_format" in calls[0], calls[0].keys())
        check("第二次已去掉该字段", "response_format" not in calls[1], calls[1].keys())
        check("调用方的 payload 没被改坏", "response_format" in payload)
    finally:
        llmmod.requests.post = real_post


def test_send_cancel_aborts():
    print("[9] cancel 置位 → _send 立即中断并走 abort 路径（C5 回归）")
    from app import netsafe

    resp = FakeStreamResp(chunks=(b"{",), block=True)
    real_post = llmmod.requests.post
    real_abort = netsafe.abort_response
    aborted = []

    def spy(r):
        aborted.append(r)
        real_abort(r)

    llmmod.requests.post = lambda *a, **kw: resp
    netsafe.abort_response = spy
    try:
        l = llmmod.LLM(Config(api_key="sk-test", model="m"))
        ev = threading.Event()          # 传 Event 而不是函数：一并钉住兼容性
        threading.Timer(0.3, ev.set).start()
        t0 = time.time()
        got = None
        try:
            l._send("http://t/chat/completions", {}, {}, 5, cancel=ev)
        except llmmod.LLMCancelled:
            got = "cancelled"
        dt = time.time() - t0
        check("抛 LLMCancelled", got == "cancelled", got)
        check("立即中断（不等吊住的读）", dt < 1.5, f"{dt:.2f}s")
        check("abort 路径被触发（掐连接）", aborted == [resp], str(aborted))
        for _ in range(40):             # close 由 abort 的旁路线程落下，给一点时间
            if resp.closed:
                break
            time.sleep(0.05)
        check("响应被 close", resp.closed is True)
    finally:
        llmmod.requests.post = real_post
        netsafe.abort_response = real_abort


if __name__ == "__main__":
    test_truncated_then_ok()
    test_always_broken()
    test_empty_then_ok()
    test_error_not_retried()
    test_budget_cap()
    test_no_key()
    test_send_chunked_body()
    test_response_format_downgrade()
    test_send_cancel_aborts()
    print()
    if FAILS:
        print(f"{len(FAILS)} 项失败：{FAILS}")
        sys.exit(1)
    print("全绿")
