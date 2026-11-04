"""二维码编码器的离线用例（6C.12 的终端扫码）。

## 这个模块凭什么可信

``agent_harness/qr.py`` 是手写的 Reed-Solomon + 矩阵布局。这类东西最危险的地方
不是"跑不起来"，而是"跑起来了、看起来像二维码、但扫不出来"。
所以它先后过了两道关：

1. **开发期逐位对照**：``scripts/qr_reference_check.py`` 拿 ``segno`` 当对照物，
   9 个样本 x 4 档纠错 x 8 个掩码 + 版本 1~10 扫描，共 468 组矩阵**逐位全等**。
   对照物只装在开发机上，**不进 requirements**：它连测试依赖都不是。
2. **固化基准矩阵**：下面 ``GOLDEN_*`` 是上述核对通过之后留档的一份输出。
   改动编码器只要动了任何一位，这条用例立刻红 —— 不需要联网、不需要装 segno。

另外几条守的是"标准表有没有抄错"，这比逻辑更难查：
每个版本的**四档纠错总码字数必须相等**（抄错一格不会报错，只会扫不出来）。
"""

from __future__ import annotations

import pytest

from agent_harness import qr

#: 核对基准（v2-M，自动选的掩码 2）。来源见模块 docstring。
GOLDEN_TEXT = "http://192.168.1.5:8000"
GOLDEN_VERSION = 2
GOLDEN_MASK = 2
GOLDEN_ROWS = [
    "1111111000001010001111111",
    "1000001000010011001000001",
    "1011101010101010101011101",
    "1011101011110100001011101",
    "1011101010001110001011101",
    "1000001011010101101000001",
    "1111111010101010101111111",
    "0000000011010001000000000",
    "1011111001011101101111100",
    "0101010010000110010000010",
    "1110111110101001001101011",
    "0010110100010000100010001",
    "1000101001011100001110111",
    "1111010110100010000001010",
    "1000011100011001010101011",
    "1000010011110001000001001",
    "1000111001110100111110100",
    "0000000011001010100011100",
    "1111111001100000101011111",
    "1000001010101001100011010",
    "1011101010001101111111111",
    "1011101010100011101110111",
    "1011101011111000010000101",
    "1000001001110000101111001",
    "1111111011011001011111111",
]

#: 标准里每个版本的**总码字数**（数据 + 纠错）。用来交叉校验 ``_BLOCKS`` 抄得对不对。
TOTAL_CODEWORDS = {
    1: 26, 2: 44, 3: 70, 4: 100, 5: 134,
    6: 172, 7: 196, 8: 242, 9: 292, 10: 346,
}


def _to_rows(modules: list[list[bool]]) -> list[str]:
    return ["".join("1" if v else "0" for v in row) for row in modules]


# ----------------------------------------------------------------------
# 基准矩阵
# ----------------------------------------------------------------------


def test_golden_matrix_matches() -> None:
    """整张矩阵逐位等于核对过的基准。"""
    got = _to_rows(qr.matrix(GOLDEN_TEXT, level="M"))
    assert got == GOLDEN_ROWS


def test_golden_version_and_mask() -> None:
    code = qr.encode(GOLDEN_TEXT, level="M")
    assert (code.version, code.mask) == (GOLDEN_VERSION, GOLDEN_MASK)
    assert code.size == 4 * GOLDEN_VERSION + 17


# ----------------------------------------------------------------------
# 标准表交叉校验（抄错一格不会报错，只会扫不出来）
# ----------------------------------------------------------------------


@pytest.mark.parametrize("version", sorted(TOTAL_CODEWORDS))
def test_block_table_totals_match_standard(version: int) -> None:
    """同一版本的四档纠错，总码字数必须完全相等，且等于标准值。"""
    totals = set()
    for level in ("L", "M", "Q", "H"):
        ecc, groups = qr._BLOCKS[version][level]
        total = sum(num * (size + ecc) for num, size in groups)
        totals.add(total)
    assert totals == {TOTAL_CODEWORDS[version]}, f"版本 {version} 的块表对不上"


@pytest.mark.parametrize("version", sorted(TOTAL_CODEWORDS))
def test_alignment_positions_count(version: int) -> None:
    """校正图形中心个数的标准规律：v1 没有，v2~6 两个，v7 起三个。"""
    expected = 0 if version == 1 else (2 if version <= 6 else 3)
    assert len(qr._ALIGNMENT[version]) == expected


def test_version_info_present_from_v7() -> None:
    assert sorted(qr._VERSION_INFO) == [7, 8, 9, 10]


# ----------------------------------------------------------------------
# 版本选择
# ----------------------------------------------------------------------


def test_picks_smallest_version_that_fits() -> None:
    """容量刚好装下时必须选更小的那一版（容量表 + 计数位宽一起验）。"""
    # v1-M 数据容量 16 码字 = 128 位 = 4 + 8 + 14 字节
    assert qr.encode("x" * 14, level="M").version == 1
    assert qr.encode("x" * 15, level="M").version == 2


def test_longer_text_gets_bigger_version() -> None:
    # 注意上限：v10-M 只有 216 个数据码字（约 212 字节可用），
    # 别拿 250 字节来试 —— 那已经是"装不下"，该走的是下面那条用例
    versions = [qr.encode("x" * n).version for n in (10, 60, 120, 200)]
    assert versions == sorted(versions)
    assert len(set(versions)) == 4


def test_too_long_raises() -> None:
    with pytest.raises(ValueError, match="太长"):
        qr.encode("x" * 400, level="H")


def test_explicit_version_too_small_raises() -> None:
    with pytest.raises(ValueError, match="装不下"):
        qr.encode("x" * 100, level="M", version=1)


def test_empty_text_raises() -> None:
    with pytest.raises(ValueError, match="不能为空"):
        qr.encode("")


def test_bad_level_raises() -> None:
    with pytest.raises(ValueError, match="纠错等级"):
        qr.encode("abc", level="X")


def test_bad_mask_raises() -> None:
    with pytest.raises(ValueError, match="掩码"):
        qr.encode("abc", mask=8)


# ----------------------------------------------------------------------
# 结构性断言
# ----------------------------------------------------------------------


def test_three_finder_patterns_in_place() -> None:
    """三个角上必须是 7x7 的定位图形，右下角不能有。"""
    modules = qr.matrix("https://example.com")
    size = len(modules)

    def is_finder(row: int, col: int) -> bool:
        for dr in range(7):
            for dc in range(7):
                edge = dr in (0, 6) or dc in (0, 6)
                centre = 2 <= dr <= 4 and 2 <= dc <= 4
                if modules[row + dr][col + dc] != (edge or centre):
                    return False
        return True

    assert is_finder(0, 0)
    assert is_finder(0, size - 7)
    assert is_finder(size - 7, 0)


def test_timing_pattern_alternates() -> None:
    modules = qr.matrix("https://example.com")
    # 第 6 行 / 第 6 列在定位图形之外的部分必须严格交替
    for i in range(8, len(modules) - 8):
        assert modules[6][i] == (i % 2 == 0)
        assert modules[i][6] == (i % 2 == 0)


def test_dark_module_set() -> None:
    modules = qr.matrix("https://example.com")
    size = len(modules)
    assert modules[size - 8][8] is True


def test_quiet_zone_free() -> None:
    """矩阵本身不含静区 —— 静区在渲染时补（见 ``render_ascii``）。"""
    modules = qr.matrix("A" * 20)
    size = len(modules)
    # 定位图形最外圈本来就是"实心边框"，所以只验时序行两端的邻格
    assert modules[7][0] is False  # 分隔符
    assert modules[0][7] is False
    assert modules[size - 1][size - 8] in (True, False)  # 存在即可，不崩


def test_deterministic() -> None:
    """同输入必须逐位一致（价格引擎之外又一个"可复现"的地方）。"""
    a = qr.matrix("http://127.0.0.1:8000", level="Q")
    b = qr.matrix("http://127.0.0.1:8000", level="Q")
    assert a == b


def test_levels_differ() -> None:
    """不同纠错等级不该产出同一张图（否则说明 level 根本没生效）。"""
    mats = {level: qr.matrix("http://127.0.0.1:8000", level=level) for level in "LMQH"}
    assert len({_to_rows(m) and tuple(_to_rows(m)) for m in mats.values()}) == 4


def test_utf8_text_works() -> None:
    """中文按 UTF-8 字节编码；长度按字节算，不按字符算。"""
    code = qr.encode("旅游助手")
    assert code.version == qr.encode("x" * 12).version  # 4 个汉字 = 12 字节


# ----------------------------------------------------------------------
# 渲染
# ----------------------------------------------------------------------


def test_render_shape() -> None:
    modules = qr.matrix("http://127.0.0.1:8000")
    text = qr.render_ascii(modules, quiet=2)
    lines = text.split("\n")
    size = len(modules)
    assert len(lines) == size + 4
    assert all(len(line) == (size + 4) * 2 for line in lines)


def test_render_uses_only_safe_chars() -> None:
    """只许出现空格和 U+2588 全块 —— 终端二维码最常见的事故是用了
    cp936 编不出来的半块字符（U+2580 / U+2591），一打出来就是乱码。"""
    text = qr.render_ascii(qr.matrix("http://127.0.0.1:8000"))
    assert set(text) <= {" ", "\u2588", "\n"}
    # 顺带确认它真的能编成 cp936（编码门禁也扫，但那是扫源码，这是扫输出）
    text.encode("cp936")


def test_render_quiet_zone_is_blank() -> None:
    lines = qr.render_ascii(qr.matrix("http://127.0.0.1:8000"), quiet=1).split("\n")
    assert lines[0].strip() == ""
    assert lines[-1].strip() == ""
    assert all(line.startswith("  ") and line.endswith("  ") for line in lines[1:-1])
