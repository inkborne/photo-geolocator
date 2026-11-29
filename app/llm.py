"""LLM 客户端：DeepSeek（OpenAI 兼容 /chat/completions），附带可选视觉模型通道。

DeepSeek 的 deepseek-pro 只接受文本，deepseek-flash 可直接看图（读字/回验走它）。
看不了图的模型也不影响主流程：图片感知有本地 CV 兜底（EXIF / OCR / 反向搜图 / 瓦片），
DeepSeek 负责把这些文字证据变成定位判断。
"""
from __future__ import annotations

import base64
import json
import re
import threading
import time
from pathlib import Path

import requests

from . import netsafe
from .config import Config


class LLMError(RuntimeError):
    pass


class LLMCancelled(RuntimeError):
    """用户点了「停止」。

    单独一类：不能让它落进 `except LLMError` / `except Exception` 被当成"这一轮
    模型调用失败"，否则取消会变成一个"仅本地取证"的结论，界面还显示完成了。
    """


def _stopped(cancel) -> bool:
    """「是否已取消」。容忍 threading.Event / 可调用对象 / None（仿 revsearch._stopped）。

    imaging 的接口文档说 cancel 接受 Event，界面也确实传 Event：
    旧写法一律 `cancel()` 会把 Event 实例当函数调，直接 TypeError。
    """
    try:
        if cancel is None:
            return False
        if hasattr(cancel, "is_set"):
            return bool(cancel.is_set())
        return bool(cancel())
    except Exception:
        return False


def _extract_json(text: str) -> dict:
    """从模型输出里抠出 JSON **对象**（容忍 markdown 围栏和前后废话）。

    返回值一定是 dict：模型偶尔会包一层数组或直接吐个字符串，
    调用方全都按 .get() 用，不约束住就会 AttributeError 把整轮跑崩。
    """
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()

    def _ok(obj):
        if isinstance(obj, dict):
            return obj
        if isinstance(obj, list):  # 形如 [ {...} ]，取第一个对象
            for it in obj:
                if isinstance(it, dict):
                    return it
        return None

    try:
        got = _ok(json.loads(text))
        if got is not None:
            return got
    except Exception:
        pass
    # 找到第一个平衡的 { }
    start = text.find("{")
    if start < 0:
        raise LLMError(f"模型没有返回 JSON 对象：{text[:300]}")
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    got = _ok(json.loads(text[start : i + 1]))
                except Exception as exc:
                    raise LLMError(f"JSON 解析失败：{exc}") from exc
                if got is not None:
                    return got
                raise LLMError(f"JSON 内容不是对象：{text[start : i + 1][:200]}")
    raise LLMError(f"JSON 不完整：{text[:300]}")


def _sniff_mime(blob: bytes) -> str:
    """按魔数认图片格式，别把 data:image/jpeg 写死（C6）。

    png/webp/gif 被硬标成 jpeg 时，部分兼容端点会直接 400 拒收，
    或者按错误格式解码读出乱码。认不出就按 jpeg 兜底（最常见）。
    """
    b = bytes(blob or b"")
    if b.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if b.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if b.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if b.startswith(b"RIFF") and b[8:12] == b"WEBP":
        return "image/webp"
    if b.startswith(b"BM"):
        return "image/bmp"
    return "image/jpeg"


class LLM:
    def __init__(self, cfg: Config, logger=None):
        self.cfg = cfg
        self.log = logger or (lambda msg, level="info": None)

    # ---------- 内部 ----------
    @staticmethod
    def _sleep(seconds: float, cancel) -> None:
        """可取消的等待：重试间隔里也要能立刻停下。"""
        end = time.time() + max(0.0, float(seconds))
        while time.time() < end:
            if _stopped(cancel):
                raise LLMCancelled("已取消")
            time.sleep(min(0.2, max(0.0, end - time.time())))

    @staticmethod
    def _read_body(r) -> bytes:
        """分块读完响应体拼成 bytes。read 超时按**块**算：慢但一直在吐的
        响应不会被误杀，而卡死的连接最多一个 read_to 就断。"""
        chunks: list[bytes] = []
        for chunk in r.iter_content(65536):
            if chunk:
                chunks.append(chunk)
        return b"".join(chunks)

    def _send(self, url: str, headers: dict, payload: dict, read_to: int, cancel=None):
        """发一次请求，返回 (status_code, body_bytes)。

        为什么要单独开线程：服务端常常**整段生成完才吐第一个字节**，期间
        socket 上一个字节都没有，主线程只能干等——按块读也救不了（读也得等）。
        所以把请求丢到后台线程，主线程每 100ms 看一眼取消标志，
        取消能做到 <0.2s 生效。

        stream=True + **拿到响应头就把响应对象登记进 held**（C5）：
        旧写法 stream=False 时 held["r"] 要等整包收完才赋值，点「停止」时
        几乎总是落空——取消只是 UI 假象，后台线程持着连接最长 read_to
        （≤300s）继续生成、照样计费。现在 cancel 时立刻掐断连接
        （netsafe.abort_response 直接 shutdown 底层 socket；不能用 close()，
        它会卡在后台读线程握着的缓冲锁上直到读完）。
        """
        box: dict = {}
        held: dict = {}

        def work() -> None:
            try:
                r = requests.post(url, headers=headers, json=payload,
                                  timeout=(10, read_to), proxies=self.cfg.proxies,
                                  stream=True)
                held["r"] = r            # 响应头一到就登记，取消才有东西可掐
                try:
                    box["status"] = r.status_code
                    box["body"] = self._read_body(r)
                finally:
                    try:
                        r.close()        # 单独 try：关失败不该盖掉真正的结果/异常
                    except Exception:
                        pass
            except BaseException as exc:  # noqa: BLE001 - 原样交回主线程判断
                box["err"] = exc

        if cancel is None:
            work()
        else:
            th = threading.Thread(target=work, name="llm-request", daemon=True)
            th.start()
            while th.is_alive():
                th.join(0.1)
                if _stopped(cancel):
                    r = held.get("r")
                    if r is not None:
                        netsafe.abort_response(r)   # 真断连接：后台线程的读立刻报错退出
                    raise LLMCancelled("已取消")
        if "err" in box:
            raise box["err"]
        return box.get("status", 0), box.get("body", b"")

    def _post(self, url: str, key: str, payload: dict, timeout: int, cancel=None) -> dict:
        headers = {
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }
        last = None
        degraded = False
        # 连接 10s，读超时按单块算：慢但一直在吐的响应不会被误杀。
        # 这里必须跟着 cfg.timeout 走——旧写法写成 min(timeout, 60)，
        # 用户在设置里把超时从 120 调到 300 都不会生效，长思考模型一律被掐断。
        read_to = max(15, min(int(timeout or 120), 300))
        for attempt in range(3):
            if _stopped(cancel):
                raise LLMCancelled("已取消")
            try:
                status, body = self._send(url, headers, payload, read_to, cancel)
            except requests.RequestException as exc:
                last = f"网络错误：{exc}"
                # 证书不被信任是**确定性**失败：重试三次只是把同一句报错抄三遍，
                # 白等 2+5 秒，还会让用户以为「再等等就好了」。直接抛，一次说清楚。
                if netsafe.is_tls_error(exc):
                    msg = netsafe.explain(exc)
                    self.log(msg, "error")
                    # 把拦截方出示的证书拽下来认一认：能自动修的已经修了，
                    # 剩下的只能靠用户确认「这是我自己的软件」后手动信任
                    try:
                        from urllib.parse import urlparse

                        _host = urlparse(url).hostname or ""
                    except Exception:
                        _host = ""
                    rep = netsafe.capture_report(_host) if _host else ""
                    if rep:
                        self.log(rep, "warn")
                    raise LLMError(msg) from exc
                self.log(f"LLM 请求失败（第 {attempt + 1} 次）：{exc}", "warn")
                self._sleep(2 + attempt * 3, cancel)
                continue
            text = body.decode("utf-8", "replace")
            if status == 401:
                raise LLMError("API Key 无效（401）。到设置里检查 Key 和 Base URL。")
            if status == 402:
                raise LLMError("账户余额不足（402）。")
            if status == 429:
                last = "限流（429）"
                self.log("触发限流，等待重试…", "warn")
                self._sleep(5 + attempt * 5, cancel)
                continue
            if status >= 500:  # 偶发 500/502/503，重试一次通常就过
                last = f"服务端错误（{status}）"
                self.log(f"服务端 {status}，重试中…", "warn")
                self._sleep(2 + attempt * 3, cancel)
                continue
            if status >= 400:
                # 部分兼容端点不认 response_format，传了直接 400：去掉这个
                # 可选字段降级重试一次，别让一个格式声明把整轮定位搞成失败（C6）
                if status == 400 and not degraded and payload.get("response_format"):
                    degraded = True
                    payload = {k: v for k, v in payload.items() if k != "response_format"}
                    last = "HTTP 400：端点不认 response_format，去掉后重试一次"
                    self.log(last, "warn")
                    continue
                raise LLMError(f"HTTP {status}：{text[:400]}")
            try:
                return json.loads(text)
            except ValueError:
                # 200 但不是 JSON：网关/代理/验证页插了 HTML
                last = f"返回内容不是 JSON：{text[:200]}"
                self.log(last, "warn")
                self._sleep(1, cancel)
                continue
        raise LLMError(last or "请求失败")

    # ---------- 文本推理 ----------
    def chat_json(self, system: str, user: str, max_tokens: int = 2000,
                  temperature: float | None = None, cancel=None) -> dict:
        """要一份 JSON 对象。输出被截断/跑偏时自动补一次更宽的预算再试。

        偶发的截断（模型那次话多，或 deepseek-flash 的思考把 max_tokens 吃掉一半）
        不该让整轮定位降级成"未定"：同样的提示词放宽预算通常一次就过。
        """
        if not self.cfg.ready:
            raise LLMError("还没配置 API Key。运行程序后点右上角「设置」填入 DeepSeek Key。")
        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        # (预算, thinking)：第二次放宽预算并关掉思考，把 token 全留给正文
        tries = [(max_tokens, None), (min(max_tokens * 2, 8000), "disabled")]
        last: LLMError | None = None
        for i, (mt, thinking) in enumerate(tries):
            payload = {
                "model": self.cfg.model,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "temperature": self.cfg.temperature if temperature is None else temperature,
                "max_tokens": mt,
                "response_format": {"type": "json_object"},
                "stream": False,
            }
            if thinking and "deepseek" in self.cfg.base_url.lower():
                payload["thinking"] = {"type": thinking}
            data = self._post(url, self.cfg.api_key, payload, self.cfg.timeout, cancel=cancel)
            try:
                choice = data["choices"][0]
                msg = choice["message"]
            except Exception as exc:
                raise LLMError(f"返回结构异常：{json.dumps(data, ensure_ascii=False)[:400]}") from exc
            finish = choice.get("finish_reason")
            content = msg.get("content") or ""
            if not content.strip():
                # deepseek-flash 默认带思考：长任务里 reasoning 会把 max_tokens 吃光，
                # content 变成空串。这时从 reasoning_content 里捞 JSON，总比直接失败强。
                content = msg.get("reasoning_content") or ""
            if not content.strip():
                last = LLMError(f"模型返回空内容（finish_reason={finish}）")
            else:
                try:
                    return _extract_json(content)
                except LLMError as exc:
                    last = exc
            if i + 1 < len(tries):
                why = "输出被 max_tokens 截断" if finish == "length" else str(last)[:60]
                self.log(f"模型这一步没能给出完整 JSON（{why}），放宽预算重试一次…", "warn")
        raise last or LLMError("模型没有返回可用的 JSON")

    # ---------- 可选视觉通道 ----------
    @property
    def vision_enabled(self) -> bool:
        v = self.cfg.vision
        return bool(v.enabled and v.base_url and v.api_key and v.model)

    def describe_images(self, paths: list[Path], instruction: str, max_tokens: int = 1500,
                        cancel=None) -> dict:
        """把图片直接发给视觉模型，让它按 instruction 输出 JSON 观察结果。"""
        if not self.vision_enabled:
            raise LLMError("未启用视觉模型")
        v = self.cfg.vision
        blobs = [Path(p).read_bytes() for p in paths]
        return self.read_images(blobs, instruction, endpoint=(v.base_url, v.api_key, v.model),
                                max_tokens=max_tokens, cancel=cancel)

    def read_images(self, blobs: list[bytes], instruction: str, endpoint=None,
                    max_tokens: int = 2000, thinking: str | None = "disabled",
                    cancel=None) -> dict:
        """通用多模态请求：把若干张图（字节）连同指令发出去，取回 JSON。

        端点是 (base_url, api_key, model)。留空则用设置里的视觉模型。
        模型不接受图片时这里会抛 LLMError（HTTP 400/404），由调用方决定怎么回退。
        thinking="disabled" 只对 DeepSeek 生效：它默认带思考，而读字这种抄写任务
        一旦开始"想"就会把 max_tokens 烧在 reasoning_content 上，content 直接空掉。
        """
        base, key, model = endpoint or (
            self.cfg.vision.base_url, self.cfg.vision.api_key, self.cfg.vision.model)
        if not (base and key and model):
            raise LLMError("没有可用的图片端点（模型 / Key / Base URL 不完整）")
        content: list[dict] = [{"type": "text", "text": instruction}]
        for blob in blobs:
            b64 = base64.b64encode(blob).decode()
            content.append({"type": "image_url",
                            "image_url": {"url": f"data:{_sniff_mime(blob)};base64,{b64}"}})
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": content}],
            "temperature": 0.1,
            "max_tokens": max_tokens,
        }
        # 别的兼容端点（qwen / glm / openai）不认这个字段，传了反而 400
        if thinking and "deepseek" in base.lower():
            payload["thinking"] = {"type": thinking}
        url = base.rstrip("/") + "/chat/completions"
        data = self._post(url, key, payload, self.cfg.timeout, cancel=cancel)
        try:
            msg = data["choices"][0]["message"]
        except Exception as exc:
            raise LLMError(f"视觉模型返回异常：{json.dumps(data, ensure_ascii=False)[:300]}") from exc
        text = msg.get("content") or msg.get("reasoning_content") or ""
        if not text.strip():
            raise LLMError("视觉模型返回空内容")
        return _extract_json(text)
