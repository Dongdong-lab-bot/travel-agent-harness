"""统计 ``docs/项目计划表.md`` 的子项进度。

**为什么要有这个脚本**：这张表上的数字一直靠手改。改了十几轮之后，表头写着
「共 134 个可勾子项、已完成 120」，而实际编号子项只有 125 条、已勾 112 ——
**数字一旦不可信，进度条就只是装饰**。所以把口径写进代码，每次改完计划表跑一下，
以它的输出为准；``tests/test_plan_numbers.py`` 还会拿它去比对表头，对不上就红。

口径（三条，写死在这里就别再凭感觉数）：

1. **只数带编号的子项**，形如 ``- [x] **6C.13** ...`` 或 ``- [x] **7.8** ...``。
2. **不数 M1~M7 / Deliverable / 终止条件 / 核心链路** —— 那是 PPT 的 Milestone 清单，
   另有自己的口径，混进来会让"阶段进度"失去意义。
3. **不数「纪律」清单**（`- [ ] 每次改代码 -> ...` 那几条）—— 那是每次都要做的事，
   不是一次性的交付项。

用法::

    %PY% scripts\\count_progress.py             # 各阶段 + 合计
    %PY% scripts\\count_progress.py --missing   # 另外列出未勾的项
    %PY% scripts\\count_progress.py --check     # 与表头声明比对，不一致退出码 1
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "docs" / "项目计划表.md"

#: 形如 "- [x] **6C.13** 真机实测：..."（允许前导空白，防止缩进子项漏统计）
SUBTASK = re.compile(r"^\s*[-*] \[([ x])\] \*\*(\d+)([A-Z]?)\.([\d.]+)\*\*(.*)$", re.M)

#: 表头那一行：「七阶段共 **125** 个可勾子项，已完成 **112** 个（约 90%）」
HEADER = re.compile(r"共\s*\*\*(\d+)\*\*\s*个可勾子项，已完成\s*\*\*(\d+)\*\*")

STAGE_NAMES = {
    1: "定需求与范围",
    2: "定架构与目录",
    3: "定数据契约",
    4: "先跑通最小骨架",
    5: "核心循环 + 基础工具",
    6: "做个性化与工程化",
    7: "验收与交付",
}


def collect(text: str) -> tuple[dict[int, list[tuple[bool, str]]], list[tuple[bool, str]]]:
    """返回 (按阶段分组的子项, 所有子项)。每项是 (是否已勾, 编号+描述)。"""
    by_stage: dict[int, list[tuple[bool, str]]] = {}
    everything: list[tuple[bool, str]] = []
    for mark, num, letter, rest, tail in SUBTASK.findall(text):
        item = (mark == "x", f"{num}{letter}.{rest}  {tail.strip()}")
        by_stage.setdefault(int(num), []).append(item)
        everything.append(item)
    return by_stage, everything


def _is_optional(desc: str) -> bool:
    return "可选" in desc


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    text = PLAN.read_text(encoding="utf-8")
    by_stage, everything = collect(text)

    total = len(everything)
    done = sum(1 for ok, _ in everything if ok)

    print("=" * 62)
    print("项目计划表 · 子项进度")
    print("=" * 62)
    for stage in sorted(by_stage):
        items = by_stage[stage]
        n = len(items)
        d = sum(1 for ok, _ in items if ok)
        bar_len = 12
        filled = round(bar_len * d / n) if n else 0
        bar = "#" * filled + "." * (bar_len - filled)
        name = STAGE_NAMES.get(stage, "")
        print(f"阶段 {stage}  {name:<16} {d:>3}/{n:<3} [{bar}]")
    pct = (100.0 * done / total) if total else 0.0
    print("-" * 62)
    print(f"合计                        {done:>3}/{total:<3}  {pct:.1f}%")

    missing = [(ok, d) for ok, d in everything if not ok]
    optional = [m for m in missing if _is_optional(m[1])]
    required = [m for m in missing if not _is_optional(m[1])]
    print(f"未勾 {len(missing)} 条：必做 {len(required)} / 可选未排期 {len(optional)}")

    if "--missing" in argv:
        print("\n未勾清单：")
        for tag, items in (("必做", required), ("可选", optional)):
            if not items:
                continue
            print(f"  [{tag}]")
            for _, desc in items:
                print(f"    - {desc[:78]}")

    if "--check" in argv:
        m = HEADER.search(text)
        if not m:
            print("\n[失败] 表头里找不到「共 **N** 个可勾子项，已完成 **M** 个」，无法比对。")
            return 1
        claimed_total, claimed_done = int(m.group(1)), int(m.group(2))
        if (claimed_total, claimed_done) == (total, done):
            print(f"\n[OK] 表头与实统计一致：{done}/{total}")
            return 0
        print(
            f"\n[失败] 表头写的是 {claimed_done}/{claimed_total}，"
            f"实统计是 {done}/{total}（差 {claimed_done - done:+d} / {claimed_total - total:+d}）"
        )
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
