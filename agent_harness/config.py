"""配置层：把 ``.env`` / 环境变量读成一个不可变的 ``Config`` 对象。

缺 Key 时不静默、不崩溃，而是抛出带**可直接复制的命令**的 ``ConfigError``。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Callable, Optional

from dotenv import load_dotenv

__all__ = ["Config", "ConfigError", "DEFAULT_BASE_URL", "DEFAULT_MODEL"]

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-v4-flash"

_MISSING_KEY_HINT = """\
未检测到 DEEPSEEK_API_KEY。

请在项目根目录执行：
    copy .env.example .env

然后把 .env 里的 DEEPSEEK_API_KEY= 填成你的真实 Key。
（.env 已被 .gitignore 忽略，不会进版本库。）"""


class ConfigError(Exception):
    """配置缺失或非法。"""


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None:
        return default
    raw = raw.strip()
    return raw if raw else default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw.strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class Config:
    """全局配置。所有阈值集中在这里，代码里不再出现魔法数字。"""

    api_key: str
    base_url: str = DEFAULT_BASE_URL
    model: str = DEFAULT_MODEL
    thinking: str = "disabled"
    #: 最多几轮 ``LLM -> Tool -> LLM``。
    #:
    #: 12 不是拍的：一个真实的"带老人杭州三日游"需求，模型要逐个查 6~7 个景点的
    #: 门票与优惠政策（``poi_info``），再算预算、找住宿、算两段路程、排行程，
    #: 一轮里还常并行调 2~3 个工具 —— 实测稳定落在 12~16 次调用、6~8 轮。
    #: 原来的 8 轮**刚好卡在边界上**：同样的提示词，某次多调一个景点就触发强制收尾
    #: （验收里表现为"这条用例偶发失败"，很难定性）。
    #:
    #: 调高**不会**让真死循环更贵 —— 打转由 ``max_repeats`` 先拦下（同一工具 + 同一参数
    #: 重复调用两次就命中），``max_steps`` 只是最后一层预算。
    #:
    #: 2026-12-30 调到 16：整段规划现在默认要给「前往两套 + 游览两套」方案（跨城
    #: ``plan_intercity`` 两次、游览链多段 ``plan_route``），加上行程、住宿、预算，
    #: 12 轮实测两次都被强制收尾（预算/游览路线来不及出）。
    #:
    #: 2026-12-30 再调到 20：多城市（两个目的地城市）整段规划要出每城的
    #: 「前往两套 + 游览两套」，再加住宿、行程、预算，16 轮不够用。
    max_steps: int = 20
    max_repeats: int = 2
    temperature: float = 0.7
    max_tokens: int = 4096
    tavily_api_key: str = ""
    #: 博查 Web Search Key（可选）。留空 = 搜索回落链自动跳过它，绝不因它缺失而中断启动。
    bocha_api_key: str = ""
    #: 腾讯位置服务 Key（可选）。留空 = 不启用地图能力，绝不因它缺失而中断启动。
    tencent_map_key: str = ""

    @property
    def thinking_disabled(self) -> bool:
        return self.thinking != "enabled"

    def chat_url(self) -> str:
        """兼容 base_url 带 / 不带 ``/v1`` 两种写法。"""
        return f"{self.base_url.rstrip('/')}/chat/completions"

    @classmethod
    def from_env(
        cls,
        env_file: str = ".env",
        *,
        load_dotenv_fn: Optional[Callable[..., bool]] = None,
    ) -> "Config":
        """读取配置。

        ``load_dotenv_fn`` 可注入，便于测试时替换掉 dotenv、不污染进程环境。
        ``override=False`` 保证真实环境变量优先于 ``.env`` 文件。
        """
        loader = load_dotenv_fn or load_dotenv
        try:
            loader(dotenv_path=env_file, override=False)
        except Exception:
            # .env 不存在或不可读时继续走环境变量，不因它中断启动
            pass

        api_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
        if not api_key:
            raise ConfigError(_MISSING_KEY_HINT)

        return cls(
            api_key=api_key,
            base_url=_env_str("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL),
            model=_env_str("DEEPSEEK_MODEL", DEFAULT_MODEL),
            thinking=_env_str("DEEPSEEK_THINKING", "disabled"),
            max_steps=_env_int("AGENT_MAX_STEPS", 20),
            max_repeats=_env_int("AGENT_MAX_REPEATS", 2),
            temperature=_env_float("AGENT_TEMPERATURE", 0.7),
            max_tokens=_env_int("AGENT_MAX_TOKENS", 4096),
            tavily_api_key=_env_str("TAVILY_API_KEY", ""),
            bocha_api_key=_env_str("BOCHA_API_KEY", ""),
            tencent_map_key=_env_str("TENCENT_MAP_KEY", ""),
        )
