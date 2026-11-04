"""Milestone M1：跑通一次 OpenAI-compatible API 调用。

**需要真实 API Key。**

运行::

    python examples/m1_ping.py

通过标准：打印出模型的文本回复与 usage，无异常。

这个脚本是整套系统的最小探针：如果它失败了，说明 Key、网络或模型名有问题，
不必再往下查循环逻辑。
"""

from __future__ import annotations

from _common import BAR, THIN, fail, ok, step, title

from agent_harness import Config, ConfigError, LLMClient


def main() -> int:
    title("M1 跑通一次 API 调用")

    try:
        config = Config.from_env()
    except ConfigError as exc:
        print(exc)
        return 2

    print(f"模型      : {config.model}")
    print(f"接口地址  : {config.chat_url()}")
    print(f"思考模式  : {config.thinking}")

    step("发起请求（不带工具，只是确认通道是通的）")
    client = LLMClient(config)
    response = client.ping("用一句话说明你是谁。")

    print("模型回复：")
    print(f"  {response.content}")
    print(THIN)
    print(f"finish_reason : {response.finish_reason}")
    if response.usage:
        print(
            "usage         : prompt={prompt_tokens}  completion={completion_tokens}"
            "  total={total_tokens}".format(**response.usage)
        )

    if not response.content:
        fail("M1 未通过：没有拿到文本回复")
        return 1

    ok("M1 通过：成功跑通一次 API 调用。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
