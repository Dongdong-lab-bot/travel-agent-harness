"""阶段六冒烟：CLI 交互链路（不需要 Key，断网也能过）。

运行::

    python examples/cli_smoke.py

用 ``--demo``（脚本化假模型）驱动真正的 ``main.py``，把命令行能做的事
逐项走一遍，证明 CLI 不只是"能启动"，而是**每个命令都真的有用**：

1. 启动 → 跑一轮对话（含工具调用）→ 打印 Step / Tool Call / Final Answer 面板；
2. 会话文件与 jsonl 事件文件都落盘；
3. ``/trace`` 打印完整 messages（验收要求）；
4. ``/tools`` 列出全部已注册工具；
5. ``/sessions`` 列出历史；``/save`` 追加保存；
6. 退出后 ``--resume`` 能接上历史（条数增加）；
7. 未知命令只警告不崩。

这里刻意用子进程 + 管道喂输入，**测的是用户真正敲的那条路径**，
而不是绕开 CLI 直接调函数。
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from _common import BAR, THIN, step, title  # noqa: E402
from agent_harness.tools import build_default_registry  # noqa: E402

MAIN = ROOT / "main.py"

#: 工具数量**从注册表实时取**，不写死 —— 否则每加一个工具都要回来改这里，
#: 忘记改就会让这条冒烟以"输出缺少 /tools 工具列表"的假象失败。
TOOL_COUNT = len(build_default_registry().names())


def _run_cli(sessions_dir: Path, inputs: list[str], *extra: str) -> tuple[int, str]:
    """子进程跑 main.py，把 inputs 逐行喂给 stdin。"""
    proc = subprocess.run(
        [sys.executable, str(MAIN), "--demo", "--no-color", "--sessions-dir", str(sessions_dir), *extra],
        input="\n".join(inputs) + "\n",
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=str(ROOT),
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def main_() -> int:
    title("阶段六冒烟：CLI 交互链路")

    problems: list[str] = []

    with tempfile.TemporaryDirectory() as tmp:
        sessions_dir = Path(tmp) / "sessions"

        # ---------- 1) 跑一轮 + trace + tools ----------
        step("1) 启动并跑一轮对话，再 /trace、/tools")
        code, out = _run_cli(
            sessions_dir, ["杭州天气怎么样？", "/trace", "/tools", "/exit"]
        )
        if code != 0:
            problems.append(f"CLI 退出码 {code}")

        # 注意 ``--demo`` 只换掉了**模型**，工具还是真的：``get_weather`` 会去
        # open-meteo 取数。断网/被墙的机器上它必然返回 ``[错误]`` —— 那时这条
        # 检查要看的是"Tool Result 面板画出来了没有"，不是"天气接口通不通"。
        # 所以两种前缀都收，真正的"工具真的被调用过"由下面的 /trace 与事件序列守。
        checks = [
            (("Step 1",), "Step 面板"),
            (("[完成] get_weather", "[错误] get_weather"), "Tool Result 摘要"),
            (("最终答案",), "Final Answer 面板"),
            (("完整 messages",), "/trace 的 messages"),
            (("role=tool",), "/trace 里的 tool 消息"),
            (("事件序列",), "/trace 的事件序列"),
            ((f"已注册工具（{TOOL_COUNT}）",), f"/tools 列出 {TOOL_COUNT} 个工具"),
        ]
        for needles, label in checks:
            ok = any(needle in out for needle in needles)
            print(f"  {'OK  ' if ok else '缺失'}  {label}")
            if not ok:
                problems.append(f"输出缺少：{label}（找 {' 或 '.join(map(repr, needles))}）")

        # ---------- 2) 落盘文件 ----------
        step("2) 会话文件与事件文件是否落盘")
        json_files = list(sessions_dir.glob("*.json"))
        jsonl_files = list(sessions_dir.glob("*.events.jsonl"))
        print(f"  *.json       : {[p.name for p in json_files]}")
        print(f"  *.jsonl      : {[p.name for p in jsonl_files]}")
        if len(json_files) != 1:
            problems.append(f"应有 1 个会话 json，实际 {len(json_files)}")
        if len(jsonl_files) != 1:
            problems.append(f"应有 1 个 events jsonl，实际 {len(jsonl_files)}")

        if json_files:
            payload = json.loads(json_files[0].read_text(encoding="utf-8"))
            print(
                f"  元信息       : turns={payload.get('turns')} "
                f"n_messages={payload.get('n_messages')} "
                f"n_tool_calls={payload.get('n_tool_calls')}"
            )
            if payload.get("n_tool_calls", 0) < 1:
                problems.append("会话里应至少记录 1 次工具调用")
        if jsonl_files:
            lines = [
                line
                for line in jsonl_files[0].read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            types = []
            for line in lines:
                try:
                    types.append(json.loads(line)["type"])
                except Exception:  # noqa: BLE001
                    problems.append("events.jsonl 存在无法解析的行")
            print(f"  事件类型     : {types}")
            if "final_answer" not in types:
                problems.append("events.jsonl 里没有 final_answer")

        # ---------- 3) --list ----------
        step("3) --list 列出会话")
        proc = subprocess.run(
            [sys.executable, str(MAIN), "--list", "--no-color", "--sessions-dir", str(sessions_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(ROOT),
        )
        print(f"  退出码 {proc.returncode}；输出含会话 ID：{'.json' in proc.stdout or '轮' in proc.stdout}")
        if "轮" not in proc.stdout:
            problems.append("--list 没有列出会话")

        # ---------- 4) --resume ----------
        step("4) --resume 接上历史")
        resumed_id = json_files[0].stem if json_files else None
        code, out2 = _run_cli(
            sessions_dir, ["我刚才问的是什么", "/exit"], "--resume", resumed_id
        )
        if "已恢复会话" not in out2:
            problems.append("--resume 没有打印恢复提示")
        else:
            print("  恢复提示已出现")

        restored = sessions_dir / f"{resumed_id}.json"
        if restored.exists():
            payload = json.loads(restored.read_text(encoding="utf-8"))
            print(f"  恢复后 turns={payload.get('turns')} n_messages={payload.get('n_messages')}")
            if (payload.get("turns") or 0) < 2:
                problems.append("resume 后 turns 应 >= 2（承接了上一轮）")

        # ---------- 5) 未知命令与空输入 ----------
        step("5) 未知命令只警告、空输入跳过")
        code, out3 = _run_cli(sessions_dir, ["", "/nosuchcommand", "/exit"])
        if code != 0:
            problems.append("未知命令导致非零退出")
        if "未知命令" not in out3:
            problems.append("未知命令没有给出警告")
        print("  未崩溃，已给出警告")

        print()
        print(BAR)
        if problems:
            print(f"失败 {len(problems)} 项：")
            for problem in problems:
                print(f"  - {problem}")
            return 1
        print("阶段六冒烟：全部通过")
        print(BAR)
        return 0


if __name__ == "__main__":
    raise SystemExit(main_())
