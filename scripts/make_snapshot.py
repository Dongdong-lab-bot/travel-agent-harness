"""生成验收结果快照（写入 docs/验收结果快照.txt）。

用途：答辩现场不必现跑（联网验收要几分钟、还受网络波动影响），
直接把这份快照当硬证据展示。**但它必须是真实跑出来的** ——
所以本脚本会实际执行 pytest 与 run_milestones.py，把输出原样收集。

用法::

    python scripts/make_snapshot.py            # 离线部分（快，约 30 秒）
    python scripts/make_snapshot.py --web      # 额外跑联网验收（约 4 分钟）
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON = sys.executable
OUT = ROOT / "docs" / "验收结果快照.txt"

BAR = "=" * 72
THIN = "-" * 72


def run(cmd: list[str], *, extra_env: dict[str, str] | None = None) -> tuple[int, str]:
    import os

    env = dict(os.environ)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(
        cmd,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def section(title: str) -> str:
    return f"\n{BAR}\n{title}\n{BAR}\n"


def _count_test_functions(path: Path) -> int:
    """数一个测试文件里 ``def test_*`` 的个数。

    刻意不解析 pytest 的输出去数 —— 那种格式会随版本变。
    直接读源码的 AST，稳定且不需要真的执行测试。
    """
    import ast

    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, OSError):
        return 0
    return sum(
        1
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith("test_")
    )


def main() -> int:
    want_web = "--web" in sys.argv
    lines: list[str] = []

    lines.append("旅游 LLM Agent Harness —— 验收结果快照")
    lines.append(f"生成时间 : {time.strftime('%Y-%m-%d %H:%M:%S')}")
    lines.append(f"解释器   : {PYTHON}")
    version = sys.version.split()[0]
    lines.append(f"Python   : {version}")
    lines.append("")
    lines.append("说明：以下输出均由本脚本实际执行得到，未经修改。")
    lines.append("命令：python scripts/make_snapshot.py" + (" --web" if want_web else ""))

    # ---------- 1. 离线测试 ----------
    lines.append(section("一、离线测试套件（不需要 Key / 不需要网络）"))
    # 注意三个坑：
    #   1) pytest.ini 里已有 addopts = -q，再叠一个 -q 会把结论行也压掉，
    #      所以这里显式清空 addopts，只留一个 -q；
    #   2) 默认 basetemp 落在系统 Temp（pytest-of-<user>/garbage-*），
    #      收尾清理时一次删几十个文件会触发沙箱批量删除确认，让退出码变非 0
    #      （测试其实全绿）。所以指到项目内的 .pytest_tmp；
    #   3) 但目录已存在时 pytest 会先清空它 —— 同样撞上批量删除确认
    #      （表现为 fixture setup 阶段 SystemExit）。所以目录名每次全新。
    import os

    tmp_dir = ROOT / ".pytest_tmp" / f"run_{os.getpid()}_{int(time.time())}"
    code, out = run(
        [
            PYTHON,
            "-m",
            "pytest",
            "tests",
            "-o",
            "addopts=",
            "-q",
            "--basetemp",
            str(tmp_dir),
        ]
    )
    summary = [
        ln.strip()
        for ln in out.splitlines()
        if ("passed" in ln or "failed" in ln or "error" in ln.lower())
        and "=" not in ln
    ]
    lines.extend(summary[-2:] if summary else ["（未能解析 pytest 结论行）"])
    if code != 0:
        # 只在真的非 0 时才打印尾部原始输出，方便定位。
        tail = [ln for ln in out.splitlines() if ln.strip()][-5:]
        if tail:
            lines.append("（pytest 退出码非 0，尾部输出如下）")
            lines.extend("  " + ln for ln in tail)
    lines.append("")
    lines.append("各文件用例数（源码中 def test_* 的个数）：")
    total = 0
    for test_file in sorted((ROOT / "tests").glob("test_*.py")):
        count = _count_test_functions(test_file)
        total += count
        lines.append(f"  {test_file.name:<28} {count}")
    lines.append(f"  {'合计（源码函数数）':<20} {total}")
    lines.append("（pytest 实际用例数见上；参数化会让实际数略大于函数数）")

    # ---------- 2. 一键验收 ----------
    # 编号跟随 run_milestones.py 的 OFFLINE_CHECKS / WEB_CHECKS，避免这里写死后又不同步。
    title = "二、一键验收" + ("（离线 E1~E3 + 联网 W1~W11）" if want_web else "（离线）")
    lines.append(section(title))
    cmd = [PYTHON, "run_milestones.py"]
    if want_web:
        cmd.append("--web")
    code, out = run(cmd)
    lines.append(out.strip())
    lines.append("")
    lines.append(f"退出码：{code}（0 = 全部通过）")

    OUT.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(lines) + "\n"
    OUT.write_text(text, encoding="utf-8")
    # 数**物理行**，不是 lines 的元素数：有些元素（如 subprocess 整块输出）自带换行，
    # 用 len(lines) 会漏报一半以上（曾显示"共 42 行"而文件实际 104 行）。
    print(f"已写入：{OUT}")
    print(f"共 {len(text.splitlines())} 行；退出码 {code}")
    return 0 if code == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
