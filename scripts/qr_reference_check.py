"""用 ``segno`` 逐模块对照自研二维码编码器（**开发期核对，不是运行时依赖**）。

为什么需要它：``agent_harness/qr.py`` 是手写的 Reed-Solomon + 矩阵布局，
"看起来像二维码"和"真的是二维码"之间差着一个字节。这个脚本把两边的
矩阵逐位比对 —— 先固定掩码比编码，再放开掩码比"挑掩码"这一步。

对照物 ``segno`` 只装在这台开发机上，**不进 requirements，也不进测试**：
`tests/test_qr.py` 用的是核对通过之后固化下来的基准矩阵。

用法::

    %PY% scripts/qr_reference_check.py

退出码：0 全部一致 / 1 有不一致 / 2 没装 segno
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_harness import qr  # noqa: E402

SKIP_EXIT = 2

CASES = [
    "http://127.0.0.1:8000",
    "http://192.168.1.5:8000",
    "http://192.168.100.231:8080/?from=qr",
    "A",
    "hello",
    "旅游 Agent 演示页面",
    "x" * 60,
    "x" * 100,
    "0123456789" * 5,
]


def _patch_segno_padding() -> None:
    """修掉对照物的一处非标准行为，否则比的是"两边的 padding 谁更标准"。

    ``segno`` 的 ``write_padding_bits`` 写的是 ``[0] * (8 - length % 8)`` ——
    当数据刚好落在字节边界（``length % 8 == 0``）时会**多补 8 个 0**，
    平白吃掉一个码字位置（本该直接开始 0xEC 填充码字）。
    解码器不看填充内容，所以扫得出来，但不符合 ISO 18004 §7.4.10
    （"不齐才补到边界"）。

    byte 模式的数据长度恒为 ``16 + 8n`` 位 —— **永远落在边界上**，
    所以不修这一处，我们所有用例都会被这个 quirk 判成"不一致"。
    这个坑花了一轮才定因：先用标准附录 I 的样例（numeric 模式，45 位不齐）
    确认过 segno 那儿是对的，再把差异缩小到"刚好对齐"这一种情况。
    """
    import segno.consts as consts
    import segno.encoder as sencoder

    def fixed(buff, version, length):
        if version not in (consts.VERSION_M1, consts.VERSION_M3):
            buff.extend([0] * ((-length) % 8))

    sencoder.write_padding_bits = fixed


def _segno_matrix(text: str, version: int, level: str, mask: int):
    """拿对照矩阵。**必须锁死 byte 模式**：

    segno 会自动挑最省的模式（"A" 走 alphanumeric、纯数字走 numeric），
    而本实现只做 byte 模式。不锁模式的话，"看起来全不一致"其实是
    **两种编码方式都各自正确** —— 我一开始就被这条绊了一下：
    "A" 读回来是 0x20 0x09 0x40，正是 alphanumeric 的位流。
    """
    import segno

    qr_code = segno.make(
        text,
        version=version,
        error=level.lower(),
        mask=mask,
        mode="byte",
        boost_error=False,
        micro=False,
    )
    return [[bool(v) for v in row] for row in qr_code.matrix]


def _diff(mine: list[list[bool]], ref: list[list[bool]]) -> list[str]:
    if len(mine) != len(ref):
        return [f"尺寸不同：{len(mine)} vs {len(ref)}"]
    out = []
    for r in range(len(mine)):
        for c in range(len(ref[r])):
            if bool(mine[r][c]) != bool(ref[r][c]):
                out.append(f"({r},{c}) 我={int(mine[r][c])} 对照={int(ref[r][c])}")
    return out


def main() -> int:
    try:
        import segno  # noqa: F401
    except ImportError:
        print("没装 segno，跳过对照。安装：")
        print("  pip install segno -i https://mirrors.aliyun.com/pypi/simple/")
        return SKIP_EXIT

    checked = 0
    failures: list[str] = []

    _patch_segno_padding()

    # 第一轮：固定版本 + 固定掩码，逐位比编码结果
    for text in CASES:
        nbytes = len(text.encode("utf-8"))
        for level in ("L", "M", "Q", "H"):
            try:
                version = qr.encode(text, level=level).version
            except ValueError:
                continue
            for mask in range(8):
                mine = qr.matrix(text, level=level, version=version, mask=mask)
                ref = _segno_matrix(text, version, level, mask)
                checked += 1
                problems = _diff(mine, ref)
                if problems:
                    label = f"{text[:20]!r} v{version}-{level} mask={mask}"
                    failures.append(f"{label}: {problems[:5]}")

    # 第二轮：放开掩码，比"自动挑掩码"的结果
    auto = 0
    for text in CASES:
        for level in ("L", "M", "Q", "H"):
            try:
                mine_qr = qr.encode(text, level=level)
            except ValueError:
                continue
            ref = _segno_matrix(text, mine_qr.version, level, mine_qr.mask)
            auto += 1
            problems = _diff(mine_qr.modules, ref)
            if problems:
                failures.append(
                    f"自动掩码 {text[:20]!r} v{mine_qr.version}-{level} "
                    f"mask={mine_qr.mask}: {problems[:5]}"
                )

    # 第三轮：强制版本 1~10，把版本信息区（v7+）与更多校正图形也覆盖到
    # （前两轮只覆盖"自动选出来的那个版本"，v7~v10 一条都碰不到）
    sweep = 0
    for level in ("L", "M", "Q", "H"):
        min_version = qr.encode("travel-agent-demo", level=level).version
        for version in range(min_version, qr.MAX_VERSION + 1):
            for mask in (0, 3, 5, 7):
                mine = qr.matrix(
                    "travel-agent-demo", level=level, version=version, mask=mask
                )
                ref = _segno_matrix("travel-agent-demo", version, level, mask)
                sweep += 1
                problems = _diff(mine, ref)
                if problems:
                    failures.append(
                        f"版本扫描 v{version}-{level} mask={mask}: {problems[:5]}"
                    )

    print(
        f"逐位对照 {checked} 组 + 自动掩码 {auto} 组"
        f" + 版本扫描 {sweep} 组（{len(CASES)} 个样本 x 4 档纠错）"
    )
    if failures:
        print(f"不一致 {len(failures)} 组：")
        for line in failures[:10]:
            print("  -", line)
        return 1
    print("[OK] 全部一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
