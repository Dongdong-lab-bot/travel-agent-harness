"""离线标定感知哈希阈值（aHash / dHash）。

为什么要标定：``6/64`` 这类数字是经验值，照抄别人场景会出错。阈值定得太松，
同一张图换个站点还是重复出现；定得太紧，同一景点不同机位会被判成"看过"，
用户就变成了"这地方永远只有一张图"。

这个脚本做两件事（都只读）：

1. **看负样本分布**：把目录里的图两两算距离，给出分位数，并算出"阈值取 X 时
   有多少比例的**不同图**会被误判成同一张"。这部分不需要人工标注，跑一遍就有答案。
2. **看正样本分布**（可选）：``--pairs a.jpg b.jpg`` 指定"人工确认是同一张"的
   组合，脚本单独统计它们的距离 —— 正样本必须落在阈值**之内**才算没漏。

一条实践建议：负样本的分位数是下限，正样本的最大值是上限，阈值取在两者之间。
只跑负样本时，宁可把阈值取小一点（漏判只是多给一张，误杀是新图永远出不来）。

用法：
    python scripts/calibrate_phash.py                      # 默认扫 webapp/assets/spots
    python scripts/calibrate_phash.py --dir D:/pics --limit 200
    python scripts/calibrate_phash.py --pairs a.jpg b.jpg  # 指定一对正样本
"""

from __future__ import annotations

import argparse
import itertools
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_harness import photo_gate  # noqa: E402
from agent_harness.tools import _images  # noqa: E402

SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif"}


def _collect(folder: Path, limit: int) -> list[Path]:
    files = [p for p in sorted(folder.iterdir()) if p.suffix.lower() in SUFFIXES]
    return files[: max(2, limit)]


def _percentile(values: list[int], ratio: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(ratio * (len(ordered) - 1)))))
    return float(ordered[index])


def _report(title: str, values: list[int]) -> None:
    if not values:
        print(f"{title}: 没有样本")
        return
    print(
        f"{title}: n={len(values)} 最小={min(values)} "
        f"中位={statistics.median(values):.0f} "
        f"p95={_percentile(values, 0.95):.0f} 最大={max(values)}"
    )


def _false_positive_rate(pairs: list[tuple[int, int]], ahash_max: int, dhash_max: int) -> float:
    if not pairs:
        return 0.0
    hits = sum(1 for a, d in pairs if a <= ahash_max and d <= dhash_max)
    return hits / len(pairs) * 100


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="感知哈希阈值标定（只读）")
    parser.add_argument(
        "--dir",
        default=str(_images.ASSET_DIR),
        help="图片目录（默认取 _images.ASSET_DIR，即 webapp/assets/spots）",
    )
    parser.add_argument("--limit", type=int, default=120, help="最多取多少张")
    parser.add_argument(
        "--pairs",
        nargs="*",
        default=[],
        help="人工确认为同一张的图片，按 a b c d 成对给出",
    )
    args = parser.parse_args(argv)

    folder = Path(args.dir)
    if not folder.is_dir():
        print(f"目录不存在：{folder}")
        return 2

    files = _collect(folder, args.limit)
    if len(files) < 2:
        print(f"{folder} 里的图片不足两张，没法两两比较")
        return 2

    prints: dict[str, dict[str, str]] = {}
    for path in files:
        fp = _images.fingerprint(path)
        if fp:
            prints[str(path)] = fp
    if len(prints) < 2:
        print("算不出指纹（Pillow 没装？图都读不到？）")
        return 2

    keys = list(prints)
    negative: list[tuple[int, int]] = []
    for left, right in itertools.combinations(keys, 2):
        a = _images.hamming(prints[left]["ahash"], prints[right]["ahash"])
        d = _images.hamming(prints[left]["dhash"], prints[right]["dhash"])
        negative.append((a, d))

    print(f"目录：{folder}（{len(keys)} 张，{len(negative)} 对）")
    _report("不同图 aHash 距离", [a for a, _ in negative])
    _report("不同图 dHash 距离", [d for _, d in negative])

    print("\n阈值 → 不同图被误判成同一张的比例：")
    for threshold in (4, 6, 8, 10, 12):
        rate = _false_positive_rate(negative, threshold, threshold)
        print(f"  aHash/dHash ≤ {threshold:>2}: 误杀 {rate:5.2f}%")

    positives: list[tuple[int, int]] = []
    if args.pairs:
        if len(args.pairs) % 2:
            print("--pairs 要成对给（a b c d）")
            return 2
        for left, right in zip(args.pairs[0::2], args.pairs[1::2]):
            fp_a = _images.fingerprint(Path(left))
            fp_b = _images.fingerprint(Path(right))
            if not fp_a or not fp_b:
                print(f"跳过（读不到）：{left} / {right}")
                continue
            positives.append(
                (
                    _images.hamming(fp_a["ahash"], fp_b["ahash"]),
                    _images.hamming(fp_a["dhash"], fp_b["dhash"]),
                )
            )
        _report("\n同一张图 aHash 距离", [a for a, _ in positives])
        _report("同一张图 dHash 距离", [d for _, d in positives])
        if positives:
            print(
                f"正样本最差一对：aHash={max(a for a, _ in positives)} "
                f"dHash={max(d for _, d in positives)}"
            )

    print(
        f"\n当前代码阈值：AHASH_MAX={photo_gate.AHASH_MAX} "
        f"DHASH_MAX={photo_gate.DHASH_MAX}"
    )
    print("调整依据：阈值得大于正样本的最大距离（否则漏判），同时尽量小于负样本的低分位。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
