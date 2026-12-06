"""点「停止」要真的把还在跑的模型请求停掉。

以前 requests.post 一次性阻塞到响应收完，取消只在步骤之间检查：
用户按了停止，界面还要干等几十秒（回验读图更容易撞上），看着像卡死。

这里起一个"慢慢吐字节"的本地 HTTP 服务，模拟服务端边想边输出。
"""
from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Config  # noqa: E402
from app.llm import LLM, LLMCancelled, LLMError  # noqa: E402

ok = True


def check(cond, msg):
    global ok
    if not cond:
        ok = False
        print(f"  ✗ {msg}")
    else:
        print(f"  ok   {msg}")


CHUNKS = 40          # 共 40 块
GAP = 0.15           # 每块间隔 → 完整读完约 6 秒


class Slow(BaseHTTPRequestHandler):
    """先回 200，然后每 0.15s 吐一小段 JSON，模拟流式输出。"""

    def do_POST(self):  # noqa: N802 - 基类命名
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        body = json.dumps({"choices": [{"message": {"content": '{"final": {}}'},
                                        "finish_reason": "stop"}]}).encode()
        # 拆成小块慢慢发，前面再加一层"思考中"的填充
        filler = b'{"pad": "' + b"x" * (len(body) + 10) + b'", '
        try:
            for i in range(CHUNKS):
                self.wfile.write(filler if i == 0 else b"x" * 32)
                self.wfile.flush()
                time.sleep(GAP)
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # 客户端取消后断开，正常现象（Windows 的 abort 会报 10053）
            pass

    def log_message(self, *a):        # 别往 stdout 刷请求日志
        pass


class Always500(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(500)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def serve(handler):
    srv = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def client(port: int) -> LLM:
    cfg = Config()
    cfg.api_key = "sk-test"
    cfg.base_url = f"http://127.0.0.1:{port}"
    cfg.model = "test-model"
    cfg.timeout = 30
    return LLM(cfg)


def main() -> int:
    # --- 1. 流式响应中途取消：必须在 2 秒内抛 LLMCancelled（完整读完要 6 秒）
    srv = serve(Slow)
    flag = threading.Event()
    threading.Timer(0.8, flag.set).start()
    t0 = time.time()
    err = None
    try:
        client(srv.server_port).chat_json("sys", "user", max_tokens=100,
                                          cancel=flag.is_set)
    except LLMCancelled:
        err = "cancelled"
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
    dt = time.time() - t0
    check(err == "cancelled", f"流式中途取消抛 LLMCancelled（实际 {err}）")
    check(dt < 2.0, f"取消及时返回（{dt:.2f}s，不取消约需 {CHUNKS * GAP:.1f}s）")
    srv.shutdown()

    # --- 2. 已经取消：连请求都不该发
    srv2 = serve(Slow)
    t0 = time.time()
    try:
        client(srv2.server_port).chat_json("sys", "user", max_tokens=100,
                                           cancel=lambda: True)
        got = "no-raise"
    except LLMCancelled:
        got = "cancelled"
    check(got == "cancelled", "传入已取消标志时立刻抛 LLMCancelled")
    check(time.time() - t0 < 0.5, f"没有先发请求再取消（{(time.time() - t0):.2f}s）")
    srv2.shutdown()

    # --- 3. 服务端 500 的重试等待里取消：不能傻等 2/5/8 秒
    srv3 = serve(Always500)
    flag3 = threading.Event()
    threading.Timer(0.5, flag3.set).start()
    t0 = time.time()
    try:
        client(srv3.server_port).chat_json("sys", "user", max_tokens=100, cancel=flag3.is_set)
        got3 = "no-raise"
    except LLMCancelled:
        got3 = "cancelled"
    except LLMError as exc:
        got3 = f"LLMError: {exc}"
    check(got3 == "cancelled", f"重试等待中取消也生效（实际 {got3}）")
    check(time.time() - t0 < 3.0, f"重试间隔没有拖住取消（{time.time() - t0:.2f}s）")
    srv3.shutdown()

    print("\n结果:", "OK" if ok else "失败")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
