"""CLI 渲染层与入口的离线测试。

不联网、不需要 Key：用 ``FakeLLM`` 扮演模型，注入列表收集输出。

覆盖三件事：
1. 渲染层：每种事件都能渲染成人看得懂的文本，且**没有 rich 也不崩**；
2. 命令解析：``/help`` / ``/tools`` / ``/trace`` / ``/sessions`` / ``/save`` /
   ``/reset`` / ``/exit`` 的语义正确，未知命令只警告不退出；
3. 入口：跑一轮后 messages 与落盘文件都对，``--resume`` 能接上历史。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import main as main_module
from agent_harness.cli import Renderer, console_safe, make_renderer, pretty_json
from agent_harness.config import Config
from agent_harness.events import Event
from agent_harness.fake_llm import FakeLLM
from agent_harness.models import Message, ToolCall
from agent_harness.session import SessionStore
from main import TravelCLI, main, parse_args


# ======================================================================
# 夹具
# ======================================================================


class Collector:
    """把 ``print`` 换成收集器，便于断言输出（不依赖 capsys 的编码行为）。"""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def __call__(self, text: str = "") -> None:
        self.lines.append(str(text))

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@pytest.fixture
def collector() -> Collector:
    return Collector()


@pytest.fixture
def plain_renderer(collector: Collector) -> Renderer:
    """纯文本渲染器（不依赖 rich 的排版，断言更稳）。"""
    return make_renderer(out=collector, plain=True, width=80)


@pytest.fixture
def cli(tmp_path: Path, plain_renderer: Renderer) -> TravelCLI:
    llm = FakeLLM().push_tool("calculator", {"expression": "1+1"}).push_final("等于 2")
    return TravelCLI(
        Config(api_key="test-key"),
        renderer=plain_renderer,
        store=SessionStore(tmp_path / "sessions"),
        llm=llm,
    )


# ======================================================================
# 渲染层：基础工具
# ======================================================================


def test_pretty_json_compacts_valid_json():
    assert pretty_json('{"a": 1, "b": "杭州"}') == '{"a": 1, "b": "杭州"}'


def test_pretty_json_passes_invalid_through():
    assert "不是 JSON" in pretty_json("不是 JSON")


def test_pretty_json_truncates_long_arguments():
    raw = json.dumps({"query": "x" * 500}, ensure_ascii=False)
    out = pretty_json(raw)
    assert len(out) <= 200
    assert out.endswith("…")


def test_pretty_json_empty_object():
    assert pretty_json("{}") == "{}"


# ======================================================================
# 渲染层：事件
# ======================================================================


def test_render_step_start(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(Event(type="step_start", step=3))
    assert "Step 3" in collector.text


def test_render_llm_response_with_usage(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(
        Event(
            type="llm_response",
            step=1,
            payload={
                "n_tool_calls": 2,
                "finish_reason": "tool_calls",
                "usage": {"total_tokens": 123},
            },
        )
    )
    text = collector.text
    assert "2 个工具调用" in text
    assert "finish_reason=tool_calls" in text
    assert "tokens=123" in text


def test_render_tool_result_ok(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(
        Event(
            type="tool_result",
            step=1,
            payload={
                "name": "get_weather",
                "content": '{"forecast": [1, 2, 3]}',
                "is_error": False,
                "elapsed_ms": 842,
            },
        )
    )
    text = collector.text
    assert "[完成] get_weather" in text
    assert "842 ms" in text
    assert "字符" in text


def test_render_tool_result_error_marks_error(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(
        Event(
            type="tool_result",
            step=1,
            payload={
                "name": "fetch",
                "content": '{"error": "BlockedByAntiBot"}',
                "is_error": True,
                "elapsed_ms": 12,
            },
        )
    )
    assert "[错误] fetch" in collector.text


def test_render_tool_result_truncates_long_content(
    plain_renderer: Renderer, collector: Collector
):
    long_content = "\n".join(f"第 {i} 行内容" for i in range(50))
    plain_renderer.render(
        Event(
            type="tool_result",
            step=1,
            payload={"name": "fetch", "content": long_content, "is_error": False},
        )
    )
    text = collector.text
    assert "还有 44 行，已省略" in text, "超长工具结果必须截断，否则冲走关键信息"
    assert "第 49 行内容" not in text


def test_render_final_answer(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(
        Event(type="final_answer", step=2, payload={"content": "杭州三日游方案", "forced": False})
    )
    assert "最终答案" in collector.text
    assert "杭州三日游方案" in collector.text


def test_render_forced_final_answer_is_marked(
    plain_renderer: Renderer, collector: Collector
):
    plain_renderer.render(
        Event(type="final_answer", step=8, payload={"content": "受限于步数", "forced": True})
    )
    assert "强制收尾" in collector.text


def test_render_loop_detected(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(
        Event(
            type="loop_detected",
            step=3,
            payload={"name": "search", "count": 3},
        )
    )
    text = collector.text
    assert "死循环" in text
    assert "search" in text


def test_render_max_steps_reached(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(Event(type="max_steps_reached", step=8))
    assert "max_steps=8" in collector.text


def test_render_error_event(plain_renderer: Renderer, collector: Collector):
    plain_renderer.render(Event(type="error", step=1, payload={"message": "网络断了"}))
    assert "网络断了" in collector.text


def test_render_unknown_event_is_ignored(plain_renderer: Renderer, collector: Collector):
    """前向兼容：将来新增事件类型时，老渲染器不应崩。"""
    plain_renderer.render(Event(type="brand_new_event", step=1))
    assert collector.text == ""


def test_renderer_falls_back_when_rich_missing(monkeypatch, collector: Collector):
    """rich 不可用时应自动降级为纯文本，而不是抛 ImportError。"""
    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "rich" or name.startswith("rich."):
            raise ImportError("模拟 rich 未安装")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    renderer = Renderer(out=collector)
    assert renderer.plain is True
    renderer.render(Event(type="final_answer", step=1, payload={"content": "ok"}))
    assert "ok" in collector.text


# ======================================================================
# 渲染层：/trace 与格式化
# ======================================================================


def test_format_message_shows_tool_calls():
    message = Message.assistant(
        None, [ToolCall(id="call_1", name="search", arguments='{"query": "杭州"}')]
    )
    text = Renderer.format_message(2, message)
    assert "role=assistant" in text
    assert "content: null" in text
    assert "call_1" in text
    assert "search" in text


def test_format_message_shows_tool_call_id():
    text = Renderer.format_message(3, Message.tool("call_1", '{"ok": true}'))
    assert "tool_call_id: call_1" in text


def test_trace_prints_all_messages_and_events(cli: TravelCLI, plain_renderer: Renderer, collector: Collector):
    cli.ask("1+1 等于几")
    plain_renderer.trace(cli.harness.messages, cli.harness.events)
    text = collector.text
    assert "完整 messages" in text
    for role in ("system", "user", "assistant", "tool"):
        assert f"role={role}" in text
    assert "事件序列" in text
    assert "final_answer" in text


def test_dump_messages_is_api_format(cli: TravelCLI):
    cli.ask("1+1")
    data = json.loads(cli.renderer.dump_messages(cli.harness.messages))
    assert data[0]["role"] == "system"
    assistant = next(m for m in data if m.get("tool_calls"))
    assert isinstance(assistant["tool_calls"][0]["function"]["arguments"], str)


# ======================================================================
# 命令处理
# ======================================================================


def test_command_help(cli: TravelCLI, collector: Collector):
    assert cli.handle_command("/help") is True
    assert "/trace" in collector.text and "/exit" in collector.text


def test_command_tools_lists_all(cli: TravelCLI, collector: Collector):
    cli.handle_command("/tools")
    # 数量从注册表实时取，不写死 —— 否则每加一个工具这条就要改一次
    from agent_harness.tools import build_default_registry

    expected = len(build_default_registry().names())
    assert f"已注册工具（{expected}）" in collector.text
    assert "search" in collector.text
    assert "search_train" in collector.text
    assert "flight_deals" in collector.text


def test_command_exit_returns_false(cli: TravelCLI):
    assert cli.handle_command("/exit") is False
    assert cli.handle_command("/quit") is False


def test_command_unknown_warns_but_continues(cli: TravelCLI, collector: Collector):
    assert cli.handle_command("/nope") is True
    assert "未知命令" in collector.text


def test_command_is_case_insensitive(cli: TravelCLI, collector: Collector):
    assert cli.handle_command("/TRACE") is True
    assert "完整 messages" in collector.text


def test_command_sessions_empty(cli: TravelCLI, collector: Collector):
    cli.handle_command("/sessions")
    assert "还没有任何会话记录" in collector.text


def test_command_save_writes_file(cli: TravelCLI, collector: Collector):
    cli.ask("1+1")
    cli.handle_command("/save")
    assert cli.store.exists(cli.session_id)
    assert "已保存到" in collector.text


def test_command_save_with_explicit_id(cli: TravelCLI):
    cli.handle_command("/save my-custom-id")
    assert cli.store.exists("my-custom-id")


def test_command_reset_clears_history_and_new_id(cli: TravelCLI):
    cli.ask("1+1")
    old_id = cli.session_id
    assert len(cli.harness.messages) == 5

    cli.handle_command("/reset")

    assert len(cli.harness.messages) == 1
    assert cli.harness.messages[0].role == "system"
    assert cli.session_id != old_id, "reset 应另起一个新的会话文件"
    assert cli.turns == 0


def test_command_resume_without_arg_lists_then_restores(
    cli: TravelCLI, collector: Collector
):
    """文档里让用户在对话中敲 /resume，所以它必须真的存在（否则答辩翻车）。"""
    cli.ask("1+1")
    cli.handle_command("/reset")  # 切到一个空会话

    assert cli.handle_command("/resume") is True
    text = collector.text
    assert "可恢复的会话" in text
    assert "已恢复会话" in text
    assert len(cli.harness.messages) == 5, "应恢复出重置前的那 5 条"


def test_command_resume_with_explicit_id(cli: TravelCLI, collector: Collector):
    cli.handle_command("/save my-history")
    cli.handle_command("/reset")

    cli.handle_command("/resume my-history")
    assert cli.session_id == "my-history"
    assert "已恢复会话 my-history" in collector.text


def test_command_resume_unknown_id_warns(cli: TravelCLI, collector: Collector):
    assert cli.handle_command("/resume 没有这个会话") is True
    assert "找不到会话" in collector.text


def test_command_resume_saves_current_before_switching(cli: TravelCLI):
    """空会话上 /resume 不该把当前内容弄丢（save_current=True）。"""
    cli.ask("1+1")
    first_id = cli.session_id
    cli.handle_command("/reset")
    second_id = cli.session_id

    cli.handle_command("/resume")  # 恢复最近一次 → 应是 second_id（刚保存过）

    assert cli.store.exists(first_id), "切换前落盘过，first_id 必须还在"
    assert cli.store.exists(second_id)


# ======================================================================
# ask / repl 集成
# ======================================================================


def test_ask_runs_and_persists(cli: TravelCLI):
    answer = cli.ask("1+1 等于几")
    assert answer == "等于 2"
    assert cli.turns == 1
    assert cli.store.exists(cli.session_id)

    meta, messages = cli.store.load(cli.session_id)
    assert meta.turns == 1
    assert [m.role for m in messages] == ["system", "user", "assistant", "tool", "assistant"]


def test_ask_handles_llm_error(cli: TravelCLI, collector: Collector):
    from agent_harness import LLMError

    class BoomLLM:
        def chat(self, *args, **kwargs):
            raise LLMError("模拟网络故障")

    cli.harness.llm = BoomLLM()
    answer = cli.ask("会失败")
    assert answer == ""
    assert "模型调用失败" in collector.text
    assert cli.turns == 0, "失败的一轮不该计入 turns"


def _feed(monkeypatch, lines: list[str]) -> None:
    """把一串输入喂给 REPL；喂完后模拟 EOF（等价于 Ctrl-Z / 关闭输入）。"""
    queue = list(lines)

    def fake_input(*_args):
        if not queue:
            raise EOFError
        return queue.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)


def test_repl_exits_on_eof(cli: TravelCLI, monkeypatch, collector: Collector):
    _feed(monkeypatch, ["1+1", ""])
    code = cli.repl()
    assert code == 0
    assert cli.store.exists(cli.session_id)
    assert "会话已保存" in collector.text


def test_repl_skips_blank_lines(cli: TravelCLI, monkeypatch, collector: Collector):
    _feed(monkeypatch, ["", "   ", "/tools"])
    assert cli.repl() == 0
    assert "已注册工具" in collector.text


def test_repl_handles_keyboard_interrupt(cli: TravelCLI, monkeypatch, collector: Collector):
    def raise_interrupt(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", raise_interrupt)
    assert cli.repl() == 0
    assert cli.store.exists(cli.session_id), "Ctrl-C 退出前必须落盘"


def test_repl_handles_commands_then_exit(cli: TravelCLI, monkeypatch, collector: Collector):
    _feed(monkeypatch, ["/help", "/tools"])
    assert cli.repl() == 0
    text = collector.text
    assert "/trace" in text  # help 打过
    assert "已注册工具" in text


# ======================================================================
# 参数解析与 main()
# ======================================================================


def test_parse_args_defaults():
    args = parse_args([])
    assert args.resume is None
    assert args.list is False
    assert args.no_color is False


def test_parse_args_resume_without_id_uses_latest():
    args = parse_args(["--resume"])
    assert args.resume == "__latest__"


def test_parse_args_resume_with_id():
    args = parse_args(["--resume", "abc123"])
    assert args.resume == "abc123"


def test_main_list_empty(tmp_path: Path, capsys):
    code = main(["--list", "--sessions-dir", str(tmp_path / "none"), "--no-color"])
    assert code == 0
    assert "还没有任何会话记录" in capsys.readouterr().out


def test_main_missing_key_prints_guidance(tmp_path: Path, capsys, monkeypatch):
    """缺 Key 时不崩栈，而是打印可复制的解决办法。"""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.setattr(
        main_module.Config, "from_env", classmethod(lambda cls, *a, **k: (_ for _ in ()).throw(main_module.ConfigError("未检测到 DEEPSEEK_API_KEY。\n    copy .env.example .env")))
    )
    code = main(["--sessions-dir", str(tmp_path / "s"), "--no-color"])
    assert code == 2
    assert "copy .env.example .env" in capsys.readouterr().out


def test_main_resume_after_ask(tmp_path: Path, monkeypatch, collector: Collector):
    """完整走一遍：跑一轮 → 落盘 → --resume → 新实例能接上历史。"""
    sessions_dir = tmp_path / "sessions"

    first = TravelCLI(
        Config(api_key="k"),
        renderer=make_renderer(out=collector, plain=True),
        store=SessionStore(sessions_dir),
        llm=FakeLLM().push_final("第一轮回答"),
    )
    first.ask("第一个问题")
    saved_id = first.session_id

    second = TravelCLI(
        Config(api_key="k"),
        renderer=make_renderer(out=collector, plain=True),
        store=SessionStore(sessions_dir),
        llm=FakeLLM().push_final("第二轮回答"),
    )
    second.resume(saved_id)
    assert second.session_id == saved_id
    assert len(second.harness.messages) == 3
    assert second.turns == 1, "恢复后轮数应延续"

    second.ask("第二个问题")
    assert len(second.harness.messages) == 5


# ----------------------------------------------------------------------
# 显示安全：cp936 编不出的字符必须在打印前翻译掉
# ----------------------------------------------------------------------


def test_console_safe_maps_halfwidth_yen_to_fullwidth():
    """实测踩到的坑：真实端到端答案里有 24 个半角货币符号（U+00A5）、0 个全角，中文 cmd 全变 ?。

    12306 返回的是半角、模型写金额也几乎总写半角，所以这不能靠"写代码时注意"，
    必须在打印前翻译。
    """
    assert console_safe("\u4e8c\u7b49\u5ea7 \u00a5598", encoding="cp936") == "\u4e8c\u7b49\u5ea7 \uffe5598"


def test_console_safe_maps_common_marks():
    assert console_safe("\u2705 ok \u274c no", encoding="cp936") == "[OK] ok [NO] no"


def test_console_safe_leaves_encodable_text_untouched():
    text = "\u5317\u4eac\u5357 06:30 \uffe5598"
    assert console_safe(text, encoding="cp936") == text


def test_console_safe_catches_characters_not_in_the_map():
    """表里没列的字符也要兜住 —— 逐字符检查是真正的兜底，不是摆设。"""
    out = console_safe("hello \U0001f389", encoding="cp936")
    assert out.startswith("hello ")
    assert "\U0001f389" not in out
    out.encode("cp936")  # 不抛异常即通过


def test_console_safe_under_utf8_keeps_everything():
    """UTF-8 终端（网页/测试环境）不该被改动 —— 翻译只针对编不出的编码。"""
    text = "\u00a5 598"
    assert console_safe(text, encoding="utf-8") == text


def test_renderer_write_is_console_safe(monkeypatch):
    """渲染层是**收口点**：模型吐出的半角货币符号（U+00A5）必须在打屏前变成全角。"""
    monkeypatch.setattr("sys.stdout", type("S", (), {"encoding": "cp936"})())
    collected: list[str] = []
    renderer = Renderer(out=collected.append, plain=True)
    renderer.write("\u4e8c\u7b49\u5ea7 \u00a5598")
    assert collected == ["\u4e8c\u7b49\u5ea7 \uffe5598"]


def test_renderer_final_answer_panel_is_console_safe(monkeypatch):
    monkeypatch.setattr("sys.stdout", type("S", (), {"encoding": "cp936"})())
    collected: list[str] = []
    renderer = Renderer(out=collected.append, plain=True)
    renderer.render(
        Event(type="final_answer", step=1, payload={"content": "\u4e00\u5171 \u00a51200"})
    )
    assert "\u00a51200" not in "\n".join(collected)
    assert "\uffe51200" in "\n".join(collected)
