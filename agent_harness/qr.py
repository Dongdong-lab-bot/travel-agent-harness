"""纯标准库二维码编码器（byte 模式，版本 1~10）。

## 为什么自己写

手机端入口（阶段十五 6C.12）要在终端里打一个二维码，让人扫一下就打开页面。
加一个二维码库会打破本项目的既有约束 —— 整个网页服务只用标准库
``http.server`` + ``json``，**不加第三方依赖**（README 里这条是卖点）。

所以这里只实现真正用到的那一小部分：

- **byte 模式**（UTF-8 编码后的字节，URL 里只有 ASCII，但中文也能放）；
- **版本 1~10**（覆盖 1 ~ 254 字节，`http://192.168.1.100:8000` 这种 26 字符的
  地址落在版本 2 附近，留足了余量）；
- **四档纠错**（默认 M，约 15% 冗余 —— 终端里截图、反光都够用）；
- **自动选掩码**（按标准的四条罚分规则挑最好的那个）。

## 怎么证明它是对的

``scripts/qr_reference_check.py`` 用 ``segno`` 逐模块对照，**几百组参数全等**
才算通过。对照物只用于开发期核对：不进运行依赖，也不进测试依赖 ——
跑测试的机器上没有 segno 时，测试读的是核对通过后固化的基准矩阵。

## 用法

>>> from agent_harness import qr
>>> print(qr.render_ascii(qr.matrix("http://192.168.1.5:8000")))
"""

from __future__ import annotations

from typing import Optional

# ----------------------------------------------------------------------
# 标准表：版本 -> 每块纠错码字数、各块的 (块数, 每块数据码字数)
#
# 一个版本的总码字数 = sum(块数 * (每块数据码字数 + 每块纠错码字数))，
# 这张表里每个版本四档纠错相加都相等 —— 这是最容易记错的地方，
# 所以 tests/test_qr.py 里有一条断言专门校验它。
# ----------------------------------------------------------------------

_BLOCKS: dict[int, dict[str, tuple[int, list[tuple[int, int]]]]] = {
    1: {
        "L": (7, [(1, 19)]),
        "M": (10, [(1, 16)]),
        "Q": (13, [(1, 13)]),
        "H": (17, [(1, 9)]),
    },
    2: {
        "L": (10, [(1, 34)]),
        "M": (16, [(1, 28)]),
        "Q": (22, [(1, 22)]),
        "H": (28, [(1, 16)]),
    },
    3: {
        "L": (15, [(1, 55)]),
        "M": (26, [(1, 44)]),
        "Q": (18, [(2, 17)]),
        "H": (22, [(2, 13)]),
    },
    4: {
        "L": (20, [(1, 80)]),
        "M": (18, [(2, 32)]),
        "Q": (26, [(2, 24)]),
        "H": (16, [(4, 9)]),
    },
    5: {
        "L": (26, [(1, 108)]),
        "M": (24, [(2, 43)]),
        "Q": (18, [(2, 15), (2, 16)]),
        "H": (22, [(2, 11), (2, 12)]),
    },
    6: {
        "L": (18, [(2, 68)]),
        "M": (16, [(4, 27)]),
        "Q": (24, [(4, 19)]),
        "H": (28, [(4, 15)]),
    },
    7: {
        "L": (20, [(2, 78)]),
        "M": (18, [(4, 31)]),
        "Q": (18, [(2, 14), (4, 15)]),
        "H": (26, [(4, 13), (1, 14)]),
    },
    8: {
        "L": (24, [(2, 97)]),
        "M": (22, [(2, 38), (2, 39)]),
        "Q": (22, [(4, 18), (2, 19)]),
        "H": (26, [(4, 14), (2, 15)]),
    },
    9: {
        "L": (30, [(2, 116)]),
        "M": (22, [(3, 36), (2, 37)]),
        "Q": (20, [(4, 16), (4, 17)]),
        "H": (24, [(4, 12), (4, 13)]),
    },
    10: {
        "L": (18, [(2, 68), (2, 69)]),
        "M": (26, [(4, 43), (1, 44)]),
        "Q": (24, [(6, 19), (2, 20)]),
        "H": (28, [(6, 15), (2, 16)]),
    },
}

#: 纠错等级在格式信息里的两位编码（注意**不是**按 L/M/Q/H 顺序）
_LEVEL_BITS = {"L": 0b01, "M": 0b00, "Q": 0b11, "H": 0b10}

#: 校正图形中心坐标（版本 1 没有校正图形）
_ALIGNMENT: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

#: 版本信息（版本 >= 7 才有，18 位 BCH）
_VERSION_INFO = {
    7: 0x07C94,
    8: 0x085BC,
    9: 0x09A99,
    10: 0x0A4D3,
}

MAX_VERSION = 10


# ----------------------------------------------------------------------
# GF(256) 与 Reed-Solomon
# ----------------------------------------------------------------------


def _gf_mul(x: int, y: int) -> int:
    """GF(2^8) 乘法，不可约多项式 0x11D。"""
    z = 0
    for i in range(7, -1, -1):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
        z &= 0xFF
    return z


def _rs_generator(degree: int) -> list[int]:
    """生成多项式 ``(x - a^0)(x - a^1)...(x - a^(degree-1))``，最高次在前。"""
    poly = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(poly) + 1)
        for i, coeff in enumerate(poly):
            nxt[i] ^= coeff
            nxt[i + 1] ^= _gf_mul(coeff, root)
        poly = nxt
        root = _gf_mul(root, 2)
    return poly


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    """数据码字除以生成多项式的余式 —— 就是该块的纠错码字。"""
    gen = _rs_generator(degree)
    buf = list(data) + [0] * degree
    for i in range(len(data)):
        factor = buf[i]
        if factor:
            for j, g in enumerate(gen):
                buf[i + j] ^= _gf_mul(g, factor)
    return buf[len(data):]


# ----------------------------------------------------------------------
# 码字
# ----------------------------------------------------------------------


def _data_capacity(version: int, level: str) -> int:
    _ecc, groups = _BLOCKS[version][level]
    return sum(num * size for num, size in groups)


def _pick_version(nbytes: int, level: str) -> int:
    for version in range(1, MAX_VERSION + 1):
        count_bits = 8 if version <= 9 else 16
        # 4 位模式指示 + 字符计数 + 数据
        if 4 + count_bits + nbytes * 8 <= _data_capacity(version, level) * 8:
            return version
    raise ValueError(
        f"内容太长：{nbytes} 字节超出本实现支持的上限（版本 {MAX_VERSION}）。"
    )


def _make_codewords(text: str, version: int, level: str) -> list[int]:
    """把文本编成完整的码字序列（数据 + 纠错，已交织）。"""
    raw = text.encode("utf-8")
    capacity_bits = _data_capacity(version, level) * 8
    count_bits = 8 if version <= 9 else 16

    bits: list[int] = []

    def push(value: int, width: int) -> None:
        for i in range(width - 1, -1, -1):
            bits.append((value >> i) & 1)

    push(0b0100, 4)  # byte 模式
    push(len(raw), count_bits)
    for byte in raw:
        push(byte, 8)

    if len(bits) > capacity_bits:  # pragma: no cover - 选版本时已拦
        raise ValueError("内容超出该版本容量。")

    # 结束符：最多 4 个 0，不足就有几个补几个
    bits.extend([0] * min(4, capacity_bits - len(bits)))
    # 补齐到字节边界
    while len(bits) % 8:
        bits.append(0)

    codewords = [
        int("".join(str(b) for b in bits[i:i + 8]), 2)
        for i in range(0, len(bits), 8)
    ]
    # 交替填充字节，直到填满容量
    pad = (0xEC, 0x11)
    index = 0
    while len(codewords) < _data_capacity(version, level):
        codewords.append(pad[index % 2])
        index += 1

    # 分块 + 每块算纠错 + 交织
    ecc_len, groups = _BLOCKS[version][level]
    data_blocks: list[list[int]] = []
    pos = 0
    for num, size in groups:
        for _ in range(num):
            data_blocks.append(codewords[pos:pos + size])
            pos += size

    ecc_blocks = [_rs_remainder(block, ecc_len) for block in data_blocks]

    interleaved: list[int] = []
    for i in range(max(len(b) for b in data_blocks)):
        for block in data_blocks:
            if i < len(block):
                interleaved.append(block[i])
    for i in range(ecc_len):
        for block in ecc_blocks:
            interleaved.append(block[i])
    return interleaved


# ----------------------------------------------------------------------
# 矩阵
# ----------------------------------------------------------------------


class QRCode:
    """编码结果：模块矩阵 + 选中的版本 / 纠错等级 / 掩码。"""

    def __init__(self, version: int, level: str, modules: list[list[bool]], mask: int) -> None:
        self.version = version
        self.level = level
        self.modules = modules
        self.mask = mask

    @property
    def size(self) -> int:
        return len(self.modules)

    def __str__(self) -> str:  # pragma: no cover - 方便调试
        return render_ascii(self.modules)

    def __repr__(self) -> str:
        return f"QRCode(version={self.version}, level={self.level!r}, mask={self.mask})"


def _place_finder(modules: list[list[bool]], reserved: list[list[bool]], row: int, col: int) -> None:
    """定位图形（7x7，含中间 3x3 实心）+ 周围一圈分隔符。"""
    size = len(modules)
    for dr in range(-1, 8):
        for dc in range(-1, 8):
            r, c = row + dr, col + dc
            if not (0 <= r < size and 0 <= c < size):
                continue
            reserved[r][c] = True
            in_core = 0 <= dr <= 6 and 0 <= dc <= 6
            if not in_core:
                modules[r][c] = False  # 分隔符
                continue
            edge = dr in (0, 6) or dc in (0, 6)
            centre = 2 <= dr <= 4 and 2 <= dc <= 4
            modules[r][c] = edge or centre


def _place_alignment(modules: list[list[bool]], reserved: list[list[bool]], version: int) -> None:
    centres = _ALIGNMENT[version]
    size = len(modules)
    for row in centres:
        for col in centres:
            # 与定位图形重叠的位置跳过
            if (row, col) in ((6, 6), (6, size - 7), (size - 7, 6)):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    r, c = row + dr, col + dc
                    reserved[r][c] = True
                    modules[r][c] = max(abs(dr), abs(dc)) != 1


def _place_timing(modules: list[list[bool]], reserved: list[list[bool]]) -> None:
    size = len(modules)
    for i in range(size):
        for r, c in ((6, i), (i, 6)):
            if reserved[r][c]:
                continue
            reserved[r][c] = True
            modules[r][c] = i % 2 == 0


def _place_format(modules: list[list[bool]], level: str, mask: int) -> None:
    size = len(modules)
    data = (_LEVEL_BITS[level] << 3) | mask
    rem = data << 10
    for shift in range(14, 9, -1):
        if rem >> shift:  # pragma: no branch
            rem ^= 0x537 << (shift - 10)
    bits = ((data << 10) | rem) ^ 0x5412

    for i in range(15):
        bit = bool((bits >> i) & 1)
        # 第一份：围绕左上定位图形
        if i < 6:
            modules[i][8] = bit
        elif i < 8:
            modules[i + 1][8] = bit
        else:
            modules[size - 15 + i][8] = bit
        # 第二份：分到右上与左下
        if i < 8:
            modules[8][size - i - 1] = bit
        elif i < 9:
            modules[8][15 - i] = bit
        else:
            modules[8][15 - i - 1] = bit

    modules[size - 8][8] = True  # 恒暗模块


def _place_version(modules: list[list[bool]], reserved: list[list[bool]], version: int) -> None:
    if version < 7:
        return
    size = len(modules)
    info = _VERSION_INFO[version]
    for i in range(18):
        bit = bool((info >> i) & 1)
        r, c = size - 11 + i % 3, i // 3
        modules[r][c] = bit
        reserved[r][c] = True
        modules[c][size - 11 + i % 3] = bit
        reserved[c][size - 11 + i % 3] = True


def _place_data(
    modules: list[list[bool]], reserved: list[list[bool]], codewords: list[int]
) -> None:
    size = len(modules)
    total_bits = len(codewords) * 8
    index = 0

    col = size - 1
    upward = True
    while col > 0:
        if col == 6:  # 第 6 列是竖直时序图形，整列跳过
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for c in (col, col - 1):
                if reserved[row][c]:
                    continue
                bit = False
                if index < total_bits:
                    bit = bool((codewords[index >> 3] >> (7 - (index & 7))) & 1)
                index += 1
                modules[row][c] = bit
        upward = not upward
        col -= 2


_MASKS = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: (r // 2 + c // 3) % 2 == 0,
    lambda r, c: (r * c) % 2 + (r * c) % 3 == 0,
    lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
    lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0,
)


def _apply_mask(
    modules: list[list[bool]], reserved: list[list[bool]], mask: int
) -> list[list[bool]]:
    fn = _MASKS[mask]
    size = len(modules)
    out = [row[:] for row in modules]
    for r in range(size):
        for c in range(size):
            if not reserved[r][c] and fn(r, c):
                out[r][c] = not out[r][c]
    return out


def _penalty(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0

    # 规则 1：同色连续 5 格起罚
    for line in list(modules) + [list(col) for col in zip(*modules)]:
        run = 1
        for i in range(1, size):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2

    # 规则 2：2x2 同色块
    for r in range(size - 1):
        for c in range(size - 1):
            if (
                modules[r][c]
                == modules[r][c + 1]
                == modules[r + 1][c]
                == modules[r + 1][c + 1]
            ):
                score += 3

    # 规则 3：像定位图形的 1011101 0000 / 0000 1011101
    pattern_a = [True, False, True, True, True, False, True, False, False, False, False]
    pattern_b = pattern_a[::-1]
    for line in list(modules) + [list(col) for col in zip(*modules)]:
        for i in range(size - 10):
            window = line[i:i + 11]
            if window == pattern_a or window == pattern_b:
                score += 40

    # 规则 4：黑格占比偏离 50%
    dark = sum(sum(1 for v in row if v) for row in modules)
    total = size * size
    percent = dark * 100 // total
    prev = (percent // 5) * 5
    score += min(abs(prev - 50) // 5, abs(prev + 5 - 50) // 5) * 10
    return score


def encode(
    text: str,
    *,
    level: str = "M",
    version: Optional[int] = None,
    mask: Optional[int] = None,
) -> QRCode:
    """把文本编码成二维码。

    ``version=None`` 自动选最小的够用的版本；``mask=None`` 按罚分自动挑掩码。
    两个参数都允许指定，是为了能把"编码"和"挑掩码"分开验证 ——
    对照脚本强制成同一个掩码，差异才只可能来自编码本身。
    """
    level = level.upper()
    if level not in _LEVEL_BITS:
        raise ValueError(f"纠错等级只能是 L / M / Q / H，收到 {level!r}。")
    if not text:
        raise ValueError("内容不能为空。")

    nbytes = len(text.encode("utf-8"))
    if version is None:
        version = _pick_version(nbytes, level)
    if version not in _BLOCKS:
        raise ValueError(f"版本只支持 1~{MAX_VERSION}，收到 {version!r}。")
    count_bits = 8 if version <= 9 else 16
    if 4 + count_bits + nbytes * 8 > _data_capacity(version, level) * 8:
        raise ValueError(f"版本 {version}-{level} 装不下 {nbytes} 字节。")

    size = version * 4 + 17
    modules = [[False] * size for _ in range(size)]
    reserved = [[False] * size for _ in range(size)]

    _place_finder(modules, reserved, 0, 0)
    _place_finder(modules, reserved, 0, size - 7)
    _place_finder(modules, reserved, size - 7, 0)
    _place_alignment(modules, reserved, version)
    _place_timing(modules, reserved)

    # 先把格式信息与版本信息占位（真正内容按掩码重算）
    for i in range(15):
        if i < 6:
            reserved[i][8] = True
        elif i < 8:
            reserved[i + 1][8] = True
        else:
            reserved[size - 15 + i][8] = True
        if i < 8:
            reserved[8][size - i - 1] = True
        elif i < 9:
            reserved[8][15 - i] = True
        else:
            reserved[8][15 - i - 1] = True
    reserved[size - 8][8] = True
    _place_version(modules, reserved, version)

    codewords = _make_codewords(text, version, level)
    _place_data(modules, reserved, codewords)

    # 每个掩码都试一遍，挑罚分最低的
    if mask is not None:
        if not 0 <= mask <= 7:
            raise ValueError(f"掩码只能是 0~7，收到 {mask!r}。")
        chosen = _apply_mask(modules, reserved, mask)
        _place_format(chosen, level, mask)
        return QRCode(version, level, chosen, mask)

    best: Optional[list[list[bool]]] = None
    best_mask = 0
    best_score: Optional[int] = None
    for mask in range(8):
        candidate = _apply_mask(modules, reserved, mask)
        _place_format(candidate, level, mask)
        score = _penalty(candidate)
        if best_score is None or score < best_score:
            best, best_mask, best_score = candidate, mask, score
    assert best is not None
    return QRCode(version, level, best, best_mask)


def matrix(
    text: str,
    *,
    level: str = "M",
    version: Optional[int] = None,
    mask: Optional[int] = None,
) -> list[list[bool]]:
    """只要矩阵的便捷入口。"""
    return encode(text, level=level, version=version, mask=mask).modules


def render_ascii(modules: list[list[bool]], *, quiet: int = 2) -> str:
    """渲染成终端可显示的文本。

    每个模块占**两个字符宽**：终端字符大约 1:2（宽:高），两字符宽正好把
    模块还原成正方形，手机相机才认得出来。不用 U+2580（上半块）这类
    半块字符 —— 它在 cp936 下编不出来（编码门禁会红），U+2588 才是安全的。
    """
    size = len(modules)
    width = (size + quiet * 2) * 2
    lines: list[str] = []
    blank = " " * width
    for _ in range(quiet):
        lines.append(blank)
    for row in modules:
        line = " " * (quiet * 2)
        line += "".join("\u2588\u2588" if v else "  " for v in row)
        line += " " * (quiet * 2)
        lines.append(line)
    for _ in range(quiet):
        lines.append(blank)
    return "\n".join(lines)
