"""配置层：读取、默认值、缺 Key 的可读报错、URL 归一。"""

from __future__ import annotations

import pytest

from agent_harness.config import Config, ConfigError

_ALL_ENV = (
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_BASE_URL",
    "DEEPSEEK_MODEL",
    "DEEPSEEK_THINKING",
    "AGENT_MAX_STEPS",
    "AGENT_MAX_REPEATS",
    "AGENT_TEMPERATURE",
    "AGENT_MAX_TOKENS",
    "TAVILY_API_KEY",
    "BOCHA_API_KEY",
    "TENCENT_MAP_KEY",
)


def _noop_loader(**_kwargs) -> bool:
    """替换 dotenv，避免测试读取到开发者本地的 .env。"""
    return False


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ALL_ENV:
        monkeypatch.delenv(name, raising=False)
    yield


def test_from_env_reads_all(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("AGENT_MAX_STEPS", "5")
    monkeypatch.setenv("AGENT_TEMPERATURE", "0.3")

    config = Config.from_env(load_dotenv_fn=_noop_loader)

    assert config.api_key == "sk-test"
    assert config.model == "deepseek-v4-pro"
    assert config.max_steps == 5
    assert isinstance(config.max_steps, int)
    assert config.temperature == pytest.approx(0.3)


def test_defaults_when_env_absent(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")

    config = Config.from_env(load_dotenv_fn=_noop_loader)

    assert config.base_url == "https://api.deepseek.com"
    assert config.model == "deepseek-v4-flash"
    assert config.thinking == "disabled"
    assert config.thinking_disabled is True
    assert config.max_steps == 12
    assert config.max_repeats == 2
    assert config.max_tokens == 4096
    assert config.temperature == pytest.approx(0.7)


def test_missing_api_key_raises_with_guide():
    with pytest.raises(ConfigError) as exc:
        Config.from_env(load_dotenv_fn=_noop_loader)

    text = str(exc.value)
    assert "DEEPSEEK_API_KEY" in text
    assert ".env.example" in text, "报错必须给出可直接复制的命令"
    assert ".gitignore" in text, "报错应安抚用户 Key 不会入库"


def test_blank_api_key_treated_as_missing(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "   ")
    with pytest.raises(ConfigError):
        Config.from_env(load_dotenv_fn=_noop_loader)


def test_invalid_int_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("AGENT_MAX_STEPS", "abc")
    assert Config.from_env(load_dotenv_fn=_noop_loader).max_steps == 12


def test_invalid_float_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv("AGENT_TEMPERATURE", "hot")
    assert Config.from_env(load_dotenv_fn=_noop_loader).temperature == pytest.approx(0.7)


@pytest.mark.parametrize(
    "base_url,expected",
    [
        ("https://api.deepseek.com", "https://api.deepseek.com/chat/completions"),
        ("https://api.deepseek.com/", "https://api.deepseek.com/chat/completions"),
        ("https://api.deepseek.com/v1", "https://api.deepseek.com/v1/chat/completions"),
    ],
)
def test_chat_url_normalizes_v1(base_url, expected):
    assert Config(api_key="k", base_url=base_url).chat_url() == expected


def test_thinking_enabled_detected():
    assert Config(api_key="k", thinking="enabled").thinking_disabled is False


def test_config_is_frozen():
    config = Config(api_key="k")
    with pytest.raises(Exception):
        config.max_steps = 99  # type: ignore[misc]


@pytest.mark.parametrize(
    "env_name,field",
    [
        ("BOCHA_API_KEY", "bocha_api_key"),
        ("TENCENT_MAP_KEY", "tencent_map_key"),
    ],
)
def test_optional_keys_default_to_empty(monkeypatch, env_name, field):
    """可选 Key 不配**不能报错**：否则只想跑 CLI 的人会因为没配地图/搜索而启动不了。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")

    assert getattr(Config.from_env(load_dotenv_fn=_noop_loader), field) == ""


@pytest.mark.parametrize(
    "env_name,field,value",
    [
        ("BOCHA_API_KEY", "bocha_api_key", "sk-bocha-abcdef123456"),
        ("TENCENT_MAP_KEY", "tencent_map_key", "OB4BZ-D4W3U-ABCD-EFGH-IJKL"),
    ],
)
def test_optional_keys_are_read_and_stripped(monkeypatch, env_name, field, value):
    """粘贴 Key 时带上的首尾空白必须被吃掉，否则拼进请求头会 401。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test")
    monkeypatch.setenv(env_name, f"  {value}  ")

    assert getattr(Config.from_env(load_dotenv_fn=_noop_loader), field) == value
