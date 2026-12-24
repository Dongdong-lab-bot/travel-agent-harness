"""LLM 客户端：手写 HTTP 调用 OpenAI 兼容的 ``/chat/completions``。

**刻意不使用 openai SDK** —— 题目要求"从零实现 Agent Harness"，
请求体拼装与响应解析必须自己来。

几个关键点（都来自实际踩过的坑）：

1. **恒定注入** ``thinking={"type": "disabled"}``。DeepSeek V4 默认开启思考模式，
   而一旦开启且请求里带了 ``tools``，每一轮的 ``reasoning_content`` 都必须原样
   回传，否则接口直接 400。关闭后更稳、更省，且 ``temperature`` 才生效。
2. **绝不注入** ``reasoning_effort``（契约未要求，且会干扰 thinking 语义）。
3. ``tool_choice`` 只在**带 tools** 时才发送 —— 无 tools 却给 tool_choice
   在部分兼容服务器上会 400。
4. **重试白名单**：只重试 429 / 5xx / 超时 / 连接错误；
   400 / 401 / 403 这类确定性错误立即抛出，避免浪费额度、掩盖真实问题。
5. ``session`` 与 ``sleep`` 均可注入，因此**离线测试不需要网络、也不会真的等待**。
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from typing import Any, Callable, Iterable, Optional

import requests

from agent_harness import cancellation
from agent_harness.config import Config
from agent_harness.models import LLMResponse, Message

__all__ = ["LLMClient", "LLMError"]

#: 可重试的 HTTP 状态码
RETRYABLE_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})

_MAX_BACKOFF_SECONDS = 8.0


class LLMError(Exception):
    """LLM 调用失败：要么是不可恢复错误，要么重试已耗尽。"""

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status = status
        self.body = body


class LLMClient:
    """手写 HTTP 客户端。接口只暴露 ``chat()`` 与 ``ping()``。"""

    def __init__(
        self,
        config: Config,
        *,
        session: Optional[Any] = None,
        timeout: float = 60.0,
        max_retries: int = 3,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.config = config
        self.session = session if session is not None else requests.Session()
        self._custom_session = session is not None
        self.timeout = timeout
        self.max_retries = max_retries
        self._sleep = sleep

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------

    def chat(
        self,
        messages: "Iterable[Message | dict]",
        *,
        tools: Optional[list[dict]] = None,
        tool_choice: Optional[str] = "auto",
        stream: bool = False,
        **overrides: Any,
    ) -> LLMResponse:
        """一次对话调用。返回归一化后的 :class:`LLMResponse`。"""
        if stream:
            raise LLMError(
                "工具阶段必须使用非流式请求；流式会把 tool_calls 的 id/name "
                "拆成多个 delta 分片，拼装极易出错。"
            )
        body = self._build_body(messages, tools, tool_choice, overrides)
        data = self._post_with_retry(body)
        return LLMResponse.from_api(data)

    def ping(self, text: str = "你好，请用一句话自我介绍。") -> LLMResponse:
        """最小探针：不带工具的一次调用。

        用于验证 Key、网络、模型名三者是否都正确（对应 Milestone M1）。
        """
        return self.chat([Message.user(text)])

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------

    def _build_body(
        self,
        messages: "Iterable[Message | dict]",
        tools: Optional[list[dict]],
        tool_choice: Optional[str],
        overrides: dict,
    ) -> dict:
        body: dict = {
            "model": self.config.model,
            "messages": [
                m.to_dict() if isinstance(m, Message) else m for m in messages
            ],
            "temperature": self.config.temperature,
            "max_tokens": self.config.max_tokens,
            "stream": False,
            "thinking": {"type": self.config.thinking},
        }
        # tool_choice 只在带 tools 时才有意义
        if tools:
            body["tools"] = tools
            if tool_choice is not None:
                body["tool_choice"] = tool_choice

        body.update(overrides)
        # 兜底：任何情况下都不允许出现这个键
        body.pop("reasoning_effort", None)
        return body

    async def _web_post(self, url, headers, payload):
        """Web 工作线程内可取消的非流式请求。关闭本轮连接，不影响其他会话。"""
        import httpx

        async with httpx.AsyncClient(timeout=self.timeout) as client:
            task = asyncio.create_task(client.post(url, headers=headers, content=payload))
            try:
                while not task.done():
                    cancellation.checkpoint()
                    await asyncio.wait([task], timeout=0.1)
                return task.result()
            except httpx.TransportError as exc:
                raise requests.ConnectionError(str(exc)) from exc
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    def _retry_wait(self, seconds: float) -> None:
        stop = cancellation.signal.get()
        if stop is None:
            self._sleep(seconds)
        elif stop.wait(seconds):
            raise cancellation.RunCancelled()

    def _post_with_retry(self, body: dict) -> dict:
        url = self.config.chat_url()
        headers = {
            "Authorization": f"Bearer {self.config.api_key}",
            "Content-Type": "application/json",
        }
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

        last_error: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            cancellation.checkpoint()
            try:
                if cancellation.signal.get() is not None and not self._custom_session:
                    response = asyncio.run(self._web_post(url, headers, payload))
                else:
                    response = self.session.post(
                        url, headers=headers, data=payload, timeout=self.timeout
                    )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                self._retry_wait(self._backoff(attempt, None))
                continue

            if response.status_code == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise LLMError(
                        f"响应不是合法 JSON：{exc}",
                        status=200,
                        body=str(getattr(response, "text", ""))[:500],
                    ) from exc

            if response.status_code in RETRYABLE_STATUS and attempt < self.max_retries:
                self._retry_wait(
                    self._backoff(attempt, response.headers.get("Retry-After"))
                )
                continue

            raise LLMError(
                f"LLM 请求失败：HTTP {response.status_code}",
                status=response.status_code,
                body=str(getattr(response, "text", ""))[:1000],
            )

        raise LLMError(f"LLM 请求重试 {self.max_retries} 次后仍失败：{last_error}")

    @staticmethod
    def _backoff(attempt: int, retry_after: Optional[str]) -> float:
        """指数退避 + 抖动；服务端给了 Retry-After 就优先听它的。"""
        if retry_after:
            try:
                return min(float(retry_after), _MAX_BACKOFF_SECONDS)
            except (TypeError, ValueError):
                pass
        delay = 0.5 * (2 ** attempt) + random.uniform(0, 0.25)
        return min(delay, _MAX_BACKOFF_SECONDS)
