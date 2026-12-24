"""LLM 客户端：请求体组装、重试策略、响应解析。

全部使用**注入的假 session**，因此不联网、不等待、不消耗额度。
"""

from __future__ import annotations

import json

import pytest
import requests

from agent_harness.config import Config
from agent_harness.llm_client import LLMClient, LLMError
from agent_harness.models import Message


class FakeResponse:
    def __init__(self, status_code: int = 200, payload=None, text: str = ""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or (json.dumps(payload, ensure_ascii=False) if payload else "")
        self.headers: dict[str, str] = {}

    def json(self):
        if self._payload is None:
            raise ValueError("response is not valid JSON")
        return self._payload


class FakeSession:
    """记录每次请求；脚本耗尽后重复最后一个响应。"""

    def __init__(self, script):
        self.script = list(script)
        self.requests: list[dict] = []

    def post(self, url, headers=None, data=None, timeout=None):
        self.requests.append(
            {
                "url": url,
                "headers": headers or {},
                "json": json.loads(data.decode("utf-8")),
                "timeout": timeout,
            }
        )
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def _ok(content: str = "你好") -> FakeResponse:
    return FakeResponse(
        200,
        {
            "choices": [
                {"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        },
    )


def _client(script, config: Config | None = None, max_retries: int = 3):
    cfg = config or Config(api_key="k")
    session = FakeSession(script)
    client = LLMClient(
        cfg, session=session, sleep=lambda _seconds: None, max_retries=max_retries
    )
    return client, session


# ----------------------------------------------------------------------
# 请求体组装
# ----------------------------------------------------------------------


def test_web_stop_closes_inflight_request_without_retry(monkeypatch):
    import asyncio
    import threading
    import httpx
    from agent_harness import cancellation

    stop = threading.Event()
    closed = []

    async def delayed(self, url, **kwargs):
        stop.set()
        try:
            await asyncio.sleep(5)
        finally:
            closed.append(True)

    monkeypatch.setattr(httpx.AsyncClient, "post", delayed)
    token = cancellation.signal.set(stop)
    try:
        with pytest.raises(cancellation.RunCancelled):
            LLMClient(Config(api_key="test")).chat([])
        assert closed == [True]
    finally:
        cancellation.signal.reset(token)


def test_body_has_thinking_disabled():
    client, session = _client([_ok()])
    client.chat([Message.user("hi")])
    assert session.requests[0]["json"]["thinking"] == {"type": "disabled"}


def test_body_never_contains_reasoning_effort():
    client, session = _client([_ok()])
    client.chat([Message.user("hi")], reasoning_effort="high")
    assert "reasoning_effort" not in session.requests[0]["json"]


def test_body_includes_tools_and_tool_choice_when_present():
    client, session = _client([_ok()])
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    client.chat([Message.user("hi")], tools=tools, tool_choice="auto")

    body = session.requests[0]["json"]
    assert body["tools"] == tools
    assert body["tool_choice"] == "auto"


def test_body_omits_tool_choice_and_tools_when_absent():
    client, session = _client([_ok()])
    client.chat([Message.user("hi")])

    body = session.requests[0]["json"]
    assert "tools" not in body
    assert "tool_choice" not in body


def test_body_tool_choice_none_is_sent_with_tools():
    """强制收尾走 tools + tool_choice='none'。"""
    client, session = _client([_ok()])
    tools = [{"type": "function", "function": {"name": "f", "parameters": {}}}]
    client.chat([Message.user("hi")], tools=tools, tool_choice="none")
    assert session.requests[0]["json"]["tool_choice"] == "none"


def test_body_messages_are_serialized():
    client, session = _client([_ok()])
    client.chat([Message.system("sys"), Message.user("hi")])

    messages = session.requests[0]["json"]["messages"]
    assert messages[0] == {"role": "system", "content": "sys"}
    assert messages[1] == {"role": "user", "content": "hi"}


def test_body_stream_is_false_and_model_from_config():
    client, session = _client([_ok()], config=Config(api_key="k", model="deepseek-v4-pro"))
    client.chat([Message.user("hi")])
    body = session.requests[0]["json"]
    assert body["stream"] is False
    assert body["model"] == "deepseek-v4-pro"


def test_request_url_and_auth_header():
    client, session = _client([_ok()], config=Config(api_key="sk-abc"))
    client.chat([Message.user("hi")])

    assert session.requests[0]["url"] == "https://api.deepseek.com/chat/completions"
    assert session.requests[0]["headers"]["Authorization"] == "Bearer sk-abc"


def test_stream_true_is_rejected():
    client, _ = _client([_ok()])
    with pytest.raises(LLMError):
        client.chat([Message.user("hi")], stream=True)


# ----------------------------------------------------------------------
# 响应解析
# ----------------------------------------------------------------------


def test_parse_tool_calls_keeps_arguments_as_string():
    payload = {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "search", "arguments": '{"query":"a"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ]
    }
    client, _ = _client([FakeResponse(200, payload)])
    resp = client.chat([Message.user("hi")])

    assert resp.has_tool_calls
    assert resp.tool_calls[0].arguments == '{"query":"a"}'
    assert isinstance(resp.tool_calls[0].arguments, str)


def test_finish_reason_length_sets_warning():
    payload = {"choices": [{"message": {"content": "x"}, "finish_reason": "length"}]}
    client, _ = _client([FakeResponse(200, payload)])
    assert client.chat([Message.user("hi")]).warning


def test_ping_sends_no_tools():
    client, session = _client([_ok("我是旅游助手")])
    resp = client.ping()
    assert resp.content == "我是旅游助手"
    assert "tools" not in session.requests[0]["json"]


# ----------------------------------------------------------------------
# 重试策略
# ----------------------------------------------------------------------


def test_retry_on_429_then_success():
    client, session = _client([FakeResponse(429, text="rate limited"), _ok("好了")])
    resp = client.chat([Message.user("hi")])

    assert resp.content == "好了"
    assert len(session.requests) == 2, "429 应重试一次后成功"


def test_retry_on_500_then_success():
    client, session = _client([FakeResponse(500, text="boom"), _ok("好了")])
    assert client.chat([Message.user("hi")]).content == "好了"
    assert len(session.requests) == 2


def test_no_retry_on_400():
    client, session = _client([FakeResponse(400, text="bad request")])
    with pytest.raises(LLMError) as exc:
        client.chat([Message.user("hi")])

    assert exc.value.status == 400
    assert len(session.requests) == 1, "确定性错误不能重试"


def test_no_retry_on_401():
    client, session = _client([FakeResponse(401, text="unauthorized")])
    with pytest.raises(LLMError):
        client.chat([Message.user("hi")])
    assert len(session.requests) == 1


def test_timeout_retries_then_raises():
    client, session = _client(
        [requests.Timeout("t"), requests.Timeout("t")], max_retries=1
    )
    with pytest.raises(LLMError):
        client.chat([Message.user("hi")])
    assert len(session.requests) == 2, "max_retries=1 表示最多请求 2 次"


def test_connection_error_is_retried():
    client, session = _client(
        [requests.ConnectionError("net"), _ok("恢复了")], max_retries=2
    )
    assert client.chat([Message.user("hi")]).content == "恢复了"
    assert len(session.requests) == 2


def test_invalid_json_body_raises_llm_error():
    client, _ = _client([FakeResponse(200, payload=None, text="not json")])
    with pytest.raises(LLMError):
        client.chat([Message.user("hi")])


def test_retry_after_header_is_respected():
    """带 Retry-After 时不应走指数退避（用记录到的 sleep 时长验证）。"""
    sleeps: list[float] = []
    session = FakeSession([FakeResponse(429, text="slow down"), _ok()])
    response_429 = session.script[0]
    response_429.headers = {"Retry-After": "2"}

    client = LLMClient(
        Config(api_key="k"),
        session=session,
        sleep=sleeps.append,
        max_retries=2,
    )
    client.chat([Message.user("hi")])

    assert sleeps == [2.0]
