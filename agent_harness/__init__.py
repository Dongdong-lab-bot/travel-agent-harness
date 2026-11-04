"""旅游 LLM Agent Harness —— 从零手写的最小 Agent 运行时。

不依赖 LangChain 等任何 Agent 框架：请求自己拼、响应自己解析、
工具自己执行、消息记录本自己维护。

典型用法::

    from agent_harness import AgentHarness, Config, LLMClient
    from agent_harness.tools import build_default_registry

    config = Config.from_env()
    harness = AgentHarness(LLMClient(config), build_default_registry(), config)
    print(harness.run("杭州三天带老人怎么玩？"))

注意：``FakeLLM`` 刻意**不**放进出厂出口，避免生产代码误用；
需要时显式 ``from agent_harness.fake_llm import FakeLLM``。
"""

from agent_harness.config import Config, ConfigError
from agent_harness.events import Event, EventBus, TraceLogger
from agent_harness.harness import AgentHarness
from agent_harness.llm_client import LLMClient, LLMError
from agent_harness.models import LLMResponse, Message, ToolCall, ToolResult
from agent_harness.prompts import VACATION_SYSTEM_PROMPT
from agent_harness.registry import ToolRegistry, ToolSpec, tool
from agent_harness.session import SessionError, SessionStore, new_session_id

__all__ = [
    "AgentHarness",
    "Config",
    "ConfigError",
    "Event",
    "EventBus",
    "LLMClient",
    "LLMError",
    "LLMResponse",
    "Message",
    "SessionError",
    "SessionStore",
    "ToolCall",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "TraceLogger",
    "VACATION_SYSTEM_PROMPT",
    "new_session_id",
    "tool",
]

__version__ = "0.1.0"
