"""生成 PWA 图标（PNG），**纯标准库**。

为什么不引 Pillow：图标是**一次性产物**，生成好就进仓库，运行时不碰它。
为一个静态资源装一个图像库，把「零新增依赖」这条弄丢了，不划算。
PSD 也没有 —— 直接算像素：一个定位针（圆 + 三角），3 倍超采样抗锯齿，
剩下的只是 ``zlib`` + 几行 PNG 分块。

产出的三个尺寸各有分工：

| 文件 | 用途 |
|---|---|
| ``icon-192.png`` | Android 主屏（Chrome 安装提示的最小尺寸） |
| ``icon-512.png`` | 启动画面 / 安装对话框 / maskable |
| ``icon-180.png`` | iOS 的 ``apple-touch-icon``（Safari 只认这个尺寸附近） |

**满版底色 + 图形收在安全区**：Android 的 maskable 图标会被裁成圆形 / 圆角方形，
图形若铺到边上就会被切掉。所以底色铺满整张画布，针缩在中间 80% 内。

用法::

    %PY% scripts/make_icons.py

改完重新生成即可，不需要手改 PNG。
"""

from __future__ import annotations

import struct
import sys
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"

#: 品牌底色（与页面 ``--accent`` 同一个蓝）
BG = (9, 105, 218)
FG = (255, 255, 255)

#: 超采样倍数：边缘靠它抗锯齿，3 倍已经看不出锯齿
SS = 3

#: 尺寸 -> 文件名
SIZES = {
    192: "icon-192.png",
    512: "icon-512.png",
    180: "icon-180.png",
}


# ----------------------------------------------------------------------
# 图形（归一化坐标，0~1）
# ----------------------------------------------------------------------


def _inside_pin(u: float, v: float) -> bool:
    """定位针：半径 0.17 的圆（圆心 0.5,0.42）+ 向下的三角形。"""
    dx, dy = u - 0.5, v - 0.42
    if dx * dx + dy * dy <= 0.17 * 0.17:
        return True
    # 三角形：(0.385,0.50) (0.615,0.50) (0.5,0.74)
    if 0.50 <= v <= 0.74:
        half = 0.115 * (0.74 - v) / (0.74 - 0.50)
        return abs(u - 0.5) <= half
    return False


def _inside_hole(u: float, v: float) -> bool:
    """针头中间的洞（挖成底色）。"""
    dx, dy = u - 0.5, v - 0.42
    return dx * dx + dy * dy <= 0.062 * 0.062


def _color_at(u: float, v: float) -> tuple[int, int, int]:
    if _inside_pin(u, v) and not _inside_hole(u, v):
        return FG
    return BG


# ----------------------------------------------------------------------
# PNG
# ----------------------------------------------------------------------


def _chunk(tag: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + tag
        + data
        + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    )


def write_png(path: Path, size: int) -> None:
    rows: list[bytes] = []
    step = 1.0 / (size * SS)
    # 先把每个超采样点的颜色算好，再按 SS x SS 求平均
    for y in range(size):
        row = bytearray()
        for x in range(size):
            r = g = b = 0
            for sy in range(SS):
                v = (y * SS + sy + 0.5) / (size * SS)
                for sx in range(SS):
                    u = (x * SS + sx + 0.5) / (size * SS)
                    c = _color_at(u, v)
                    r += c[0]
                    g += c[1]
                    b += c[2]
            n = SS * SS
            row += bytes((r // n, g // n, b // n, 255))
        rows.append(bytes(row))

    raw = b"".join(b"\x00" + row for row in rows)  # 每行滤波类型 0
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
        + _chunk(b"IDAT", zlib.compress(raw, 9))
        + _chunk(b"IEND", b"")
    )
    path.write_bytes(png)
    print(f"  {path.name:16s} {size}x{size}  {len(png):,} 字节")


def main() -> int:
    print(f"生成 PWA 图标（{SS}x 超采样）：")
    for size, name in sorted(SIZES.items()):
        write_png(WEB_DIR / name, size)
    print("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
