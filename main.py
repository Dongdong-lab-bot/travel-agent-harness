"""旅游 LLM Agent Harness —— 交互式终端入口（REPL）。

用法::

    python main.py                       # 新建会话，开始对话
    python main.py --resume              # 恢复最近一次会话
    python main.py --resume 20261013-113355-ab12xy
    python main.py --list                # 只列出历史会话后退出
    python main.py --no-color            # 不用 rich，纯文本渲染

内建命令（在对话中直接输入）::

    /help       显示帮助
    /tools      列出已注册工具
    /trace      打印完整 messages 与事件序列（验收要求"完整输出 messages"）
    /save [id]  立即把当前会话落盘（默认沿用当前 id）
    /sessions   列出历史会话
    /resume [id]  恢复某次历史会话（不带 ID 时恢复最近一次）
    /reset      清空对话历史（保留 system prompt），并另起一个新会话文件
    /exit       退出（退出前自动落盘）

设计原则：**这个文件只做"组装 + 读输入 + 分派命令"**。
渲染在 ``agent_harness/cli.py``，事件在 ``agent_harness/events.py``，
会话落盘在 ``agent_harness/session.py``，循环逻辑在 ``agent_harness/harness.py``。
这样换一种界面（Web、GUI）时，本文件之外的部分完全不用动。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

# 允许 `python main.py` 直接运行（把项目根放进 sys.path）
ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_harness import (  # noqa: E402
    AgentHarness,
    Config,
    ConfigError,
    EventBus,
    LLMClient,
    LLMError,
    SessionError,
    SessionStore,
    TraceLogger,
    new_session_id,
)
from agent_harness.cli import Renderer, make_renderer  # noqa: E402
from agent_harness.fake_llm import FakeLLM  # noqa: E402  （仅 --demo 时使用）
from agent_harness.tools import build_default_registry  # noqa: E402

COMMANDS: list[tuple[str, str]] = [
    ("/help", "显示本帮助"),
    ("/tools", "列出已注册的工具"),
    ("/trace", "打印完整 messages 与事件序列"),
    ("/save [id]", "立即落盘当前会话"),
    ("/sessions", "列出历史会话"),
    ("/resume [id]", "恢复某次历史会话（不带 ID 时恢复最近一次）"),
    ("/reset", "清空对话历史，另起一个新会话"),
    ("/exit", "退出（自动落盘）"),
]


def _safe_console() -> None:
    """中文 cmd 用 cp936；编不出的字符替换而非崩栈。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[union-attr]
        except Exception:
            pass


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="旅游 LLM Agent Harness —— 交互式终端",
    )
    parser.add_argument(
        "--resume",
        nargs="?",
        const="__latest__",
        metavar="SESSION_ID",
        help="恢复会话；不带 ID 时恢复最近一次",
    )
    parser.add_argument("--list", action="store_true", help="列出历史会话后退出")
    parser.add_argument("--no-color", action="store_true", help="不使用 rich 渲染")
    parser.add_argument(
        "--sessions-dir",
        default="sessions",
        help="会话落盘目录（默认 sessions/）",
    )
    parser.add_argument(
        "--demo",
        action="store_true",
        help="用脚本化的假模型跑（不需要 API Key，用于演示与冒烟）",
    )
    return parser.parse_args(argv)


class TravelCLI:
    """把各层组装起来，并驱动 REPL。"""

    def __init__(
        self,
        config: Config,
        *,
        renderer: Renderer,
        store: SessionStore,
        session_id: Optional[str] = None,
        llm: Optional[object] = None,
    ) -> None:
        self.config = config
        self.renderer = renderer
        self.store = store
        self.session_id = session_id or new_session_id()
        self.turns = 0
        self._resumed = False

        self.registry = build_default_registry()
        self.bus = EventBus()
        # 渲染器订阅事件总线：Agent 每走一步，终端就跟着打一行
        self.bus.subscribe(renderer.render)
        self.tracer = TraceLogger(self.session_id, store.root)
        self.bus.subscribe(self.tracer.write)

        self.llm = llm if llm is not None else LLMClient(config)
        self.harness = AgentHarness(self.llm, self.registry, config, bus=self.bus)

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------

    def resume(self, session_id: Optional[str], *, save_current: bool = False) -> bool:
        """恢复会话：换 id、重新指向 jsonl、灌入历史 messages。

        ``save_current=True`` 时先落盘当前会话（用于对话中途 ``/resume``，
        避免切走时把当前这轮丢在内存里）。返回是否成功恢复。
        """
        target = session_id
        if target in (None, "__latest__"):
            target = self.store.latest_id()
            if target is None:
                self.renderer.warn("没有可恢复的历史会话，已新建一个。")
                return False

        if save_current and target != self.session_id:
            # 切走之前先把当前这份留住，否则这轮对话就白聊了
            self.save()

        try:
            meta, messages = self.store.load(target)
        except SessionError as exc:
            self.renderer.error(str(exc))
            return False

        self.session_id = target
        self.turns = meta.turns
        self.harness.load_messages(messages)
        self.tracer = TraceLogger(target, self.store.root)
        self.bus = EventBus([self.renderer.render, self.tracer.write])
        self.harness.bus = self.bus
        self._resumed = True
        self.renderer.info(f"已恢复会话 {target}（{meta.n_messages} 条历史消息）")
        return True

    def save(self, session_id: Optional[str] = None) -> str:
        """落盘当前会话。"""
        self.session_id = self.store.save(
            session_id or self.session_id,
            self.harness.messages,
            model=self.config.model,
            turns=self.turns,
        )
        return self.session_id

    # ------------------------------------------------------------------
    # 命令
    # ------------------------------------------------------------------

    def handle_command(self, line: str) -> bool:
        """处理以 ``/`` 开头的命令。返回 ``False`` 表示应退出。"""
        parts = line.strip().split(maxsplit=1)
        command = parts[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if command in ("/exit", "/quit", "/q"):
            return False

        if command == "/help":
            self.renderer.help_text(COMMANDS)
            return True

        if command == "/tools":
            specs = [(spec.name, spec.description) for spec in self.registry.specs()]
            self.renderer.tools_table(specs)
            return True

        if command == "/trace":
            self.renderer.trace(self.harness.messages, self.harness.events)
            return True

        if command == "/sessions":
            rows = [
                (
                    meta.session_id,
                    f"{meta.turns} 轮",
                    f"{meta.n_messages} 条 / {meta.n_tool_calls} 次工具",
                )
                for meta in self.store.list_sessions()
            ]
            self.renderer.sessions_table(rows)
            return True

        if command == "/save":
            saved = self.save(arg or None)
            self.renderer.info(f"已保存到 {self.store.path_of(saved)}")
            return True

        if command == "/resume":
            if not arg:
                self.renderer.info("可恢复的会话（用 /resume <ID> 指定）：")
                self.handle_command("/sessions")
            self.resume(arg or None, save_current=True)
            return True

        if command == "/reset":
            self.harness.reset()
            self.turns = 0
            self.session_id = new_session_id()
            self.tracer = TraceLogger(self.session_id, self.store.root)
            self.bus = EventBus([self.renderer.render, self.tracer.write])
            self.harness.bus = self.bus
            self.renderer.info(f"对话历史已清空，新会话 ID：{self.session_id}")
            return True

        self.renderer.warn(f"未知命令：{command}（输入 /help 查看可用命令）")
        return True

    # ------------------------------------------------------------------
    # 主循环
    # ------------------------------------------------------------------

    def ask(self, user_input: str) -> str:
        """跑一轮对话，落盘，返回答案。"""
        self.turns += 1
        try:
            answer = self.harness.run(user_input)
        except LLMError as exc:
            self.renderer.error(
                f"模型调用失败：{exc}。请检查网络与 .env 里的 Key / 模型名。"
            )
            self.turns -= 1
            return ""
        self.save()
        return answer

    def repl(self) -> int:
        self.renderer.banner(
            model=self.config.model,
            session_id=self.session_id,
            n_tools=len(self.registry.names()),
            resumed=self._resumed,
        )

        while True:
            try:
                line = input("\n你 > ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                self.renderer.info("收到退出信号，正在保存…")
                break

            if not line:
                continue

            if line.startswith("/"):
                if not self.handle_command(line):
                    break
                continue

            self.ask(line)

        self.save()
        self.tracer.close()
        self.renderer.info(f"会话已保存：{self.store.path_of(self.session_id)}")
        return 0


def build_cli(args: argparse.Namespace) -> TravelCLI:
    renderer = make_renderer(plain=args.no_color)
    store = SessionStore(args.sessions_dir)

    if args.demo:
        # 演示模式：不需要 Key，用脚本化的假模型跑通链路
        config = Config(api_key="demo-key")
        from agent_harness.registry import ToolRegistry  # noqa: F401

        demo_llm = (
            FakeLLM()
            .push_tool("get_weather", {"location": "杭州", "days": 3})
            .push_final("杭州未来三天以阴天为主，适合出行，早晚温差大，记得带件外套。")
        )
        return TravelCLI(
            config, renderer=renderer, store=store, llm=demo_llm
        )

    config = Config.from_env(str(ROOT / ".env"))
    return TravelCLI(config, renderer=renderer, store=store)


def main(argv: Optional[list[str]] = None) -> int:
    _safe_console()
    args = parse_args(argv)
    store = SessionStore(args.sessions_dir)

    if args.list:
        renderer = make_renderer(plain=args.no_color)
        rows = [
            (
                meta.session_id,
                f"{meta.turns} 轮",
                f"{meta.n_messages} 条 / {meta.n_tool_calls} 次工具",
            )
            for meta in store.list_sessions()
        ]
        renderer.sessions_table(rows)
        return 0

    try:
        cli = build_cli(args)
    except ConfigError as exc:
        # 缺 Key 时不崩栈：把可复制的解决办法打出来
        print(str(exc))
        return 2

    if args.resume is not None:
        cli.resume(args.resume)

    return cli.repl()


if __name__ == "__main__":
    raise SystemExit(main())
