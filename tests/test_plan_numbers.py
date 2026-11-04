"""守 ``docs/项目计划表.md`` 里的进度数字。

**为什么需要这个文件**：那张表上的数字一直是手改的。改了十几轮之后，表头写着
「共 134 个可勾子项、已完成 120」，而实际编号子项只有 125 条 —— 差出来的 9 条
是 PPT 的 M1~M7 那套，**两套口径被混在一起数了**。

数字一旦不可信，进度条就只是装饰。所以：

- 口径写进 ``scripts/count_progress.py``（唯一来源）；
- 这个文件拿它的结果去比对表头与进度条，对不上就红。

以后要加子项，改完计划表跑一遍 ``%PY% scripts\\count_progress.py --check``，
把输出抄进表头 —— 或者直接让这里告诉你差多少。
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
PLAN = ROOT / "docs" / "项目计划表.md"


def _load_counter():
    """按路径加载 scripts/count_progress.py（scripts 不是包，不能直接 import）。"""
    path = ROOT / "scripts" / "count_progress.py"
    spec = importlib.util.spec_from_file_location("count_progress", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def counter():
    return _load_counter()


@pytest.fixture(scope="module")
def plan_text() -> str:
    return PLAN.read_text(encoding="utf-8")


def test_header_numbers_match_actual(counter, plan_text):
    """表头「共 N 个 / 已完成 M 个」必须等于实统计。"""
    by_stage, everything = counter.collect(plan_text)
    total = len(everything)
    done = sum(1 for ok, _ in everything if ok)

    m = re.search(r"共\s*\*\*(\d+)\*\*\s*个可勾子项，已完成\s*\*\*(\d+)\*\*", plan_text)
    assert m, "表头里找不到「共 **N** 个可勾子项，已完成 **M** 个」这句"
    assert (int(m.group(1)), int(m.group(2))) == (total, done), (
        f"表头写 {m.group(2)}/{m.group(1)}，实统计 {done}/{total}（跑 scripts/count_progress.py 看明细）"
    )


def test_stage_table_numbers_match_actual(counter, plan_text):
    """阶段总览表里每一行的「x / y」都要与实统计一致。"""
    by_stage, _ = counter.collect(plan_text)
    rows = re.findall(r"^\| (\d) \| \*\*(.+?)\*\* \|.+?\| (\d+) / (\d+) \|", plan_text, re.M)
    assert len(rows) == 7, f"阶段表应有 7 行，实际 {len(rows)}"
    for stage, name, done_s, total_s in rows:
        items = by_stage[int(stage)]
        expect_done = sum(1 for ok, _ in items if ok)
        assert (int(done_s), int(total_s)) == (expect_done, len(items)), (
            f"阶段 {stage}（{name}）表里写 {done_s}/{total_s}，实统计 {expect_done}/{len(items)}"
        )


def test_progress_bar_numbers_match_actual(counter, plan_text):
    """七阶段进度条那一行（形如 10/11  10/10  ...）也要一致。

    这是全篇第一眼看到的东西，最容易改漏。
    """
    by_stage, _ = counter.collect(plan_text)
    bar = None
    for line in plan_text.split("\n"):
        found = re.findall(r"(\d+)/(\d+)", line)
        if len(found) == 7:
            bar = found
            break
    assert bar, "找不到七阶段进度条那一行（应有 7 组 x/y）"
    for idx, (done_s, total_s) in enumerate(bar, start=1):
        items = by_stage[idx]
        expect_done = sum(1 for ok, _ in items if ok)
        assert (int(done_s), int(total_s)) == (expect_done, len(items)), (
            f"进度条第 {idx} 格写 {done_s}/{total_s}，实统计 {expect_done}/{len(items)}"
        )


def test_milestone_rows_are_not_counted(counter, plan_text):
    """M1~M7 那套不能进「七阶段子项」的统计口径。

    这就是当初差出 9 条的原因：两套清单被混着数了。
    """
    _by_stage, everything = counter.collect(plan_text)
    numbers = [desc.split("  ")[0] for _, desc in everything]
    assert not [n for n in numbers if n.startswith("M")], f"统计里混进了 Milestone：{numbers}"


def test_count_is_nonzero(counter, plan_text):
    """兜底：正则写坏了会让所有计数变成 0，而 0 条也能"通过"上面几条同义反复。"""
    _by_stage, everything = counter.collect(plan_text)
    assert len(everything) > 100, f"只统计到 {len(everything)} 条，正则大概失效了"
