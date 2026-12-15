"""把已落盘的景点图按现行规则瘦身（2026-12-15）。

背景
----
``_images.localize()`` 现在会在新图落盘前压缩到长边 1600 / JPEG q80，
但**已经存在**的图不会被重新下载（命中缓存直接返回），所以线上那批
2026-12-15 之前存的图还是 2000~4000px 的原图（本地 62 张 26MB、最大 2.9MB），
在弱网线路上打开带图会话要等十几秒。这个脚本一次性处理存量。

做什么
------
- 扫描 ``webapp/assets/spots`` 下的 jpg / png / webp；
- 长边 > 1600 或体积 > 150KB 的按与 ``localize`` **同一套规则**重编码；
- 文件名不变时原子覆盖（库里 ``/assets/spots/<stem>.<ext>`` 引用无需改）；
- PNG/WEBP 转成 JPEG 时扩展名变了：写 ``<stem>.jpg``、删旧文件，并同步替换
  SQLite 里 ``artifacts.payload_json`` / ``messages.content`` 等处的旧地址
  （``--db`` 指向真实库；``--dry-run`` 只打印不改）。

用法
----
    python scripts/compress_spots.py                  # 默认目录 + data/app.db
    python scripts/compress_spots.py --dry-run        # 只看能省多少
    docker compose exec app python /app/scripts/compress_spots.py \\
        --dir /app/webapp/assets/spots --db /app/data/app.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_harness.tools import _images  # noqa: E402

SUFFIXES = (".jpg", ".jpeg", ".png", ".webp")


def _rewrite_db(db_path: Path, renames: dict[str, str]) -> int:
    """把数据库文本列里的旧图片地址换掉；返回改动行数。"""
    if not renames or not db_path.is_file():
        return 0
    conn = sqlite3.connect(str(db_path))
    changed = 0
    try:
        with conn:
            for old, new in renames.items():
                for sql in (
                    "UPDATE artifacts SET payload_json = replace(payload_json, ?, ?)",
                    "UPDATE messages SET content = replace(content, ?, ?)",
                    "UPDATE messages SET meta_json = replace(meta_json, ?, ?)",
                ):
                    cur = conn.execute(sql, (old, new))
                    changed += cur.rowcount or 0
    finally:
        conn.close()
    return changed


def compress_dir(folder: Path, db_path: Path | None, dry_run: bool = False) -> dict:
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in SUFFIXES)
    before = after = 0
    done = renamed = 0
    renames: dict[str, str] = {}
    for path in files:
        raw = path.read_bytes()
        before += len(raw)
        new = _images._optimize_photo(raw, path.suffix.lower())
        if new == raw:
            after += len(raw)
            continue
        new_ext = _images.sniff_ext(new)
        if not new_ext:
            after += len(raw)
            continue
        target = path.with_suffix(new_ext)
        after += len(new)
        done += 1
        if dry_run:
            print(
                f"[dry] {path.name}: {len(raw)//1024}KB -> {len(new)//1024}KB"
                + (f"  ({target.name})" if target != path else "")
            )
            continue
        tmp = target.with_suffix(target.suffix + ".part")
        tmp.write_bytes(new)
        tmp.replace(target)
        if target != path:
            path.unlink()
            renamed += 1
            renames[f"/assets/spots/{path.name}"] = f"/assets/spots/{target.name}"

    db_rows = 0
    if renames:
        if dry_run:
            print(f"[dry] DB refs to rename: {renames}")
        elif db_path is not None:
            db_rows = _rewrite_db(db_path, renames)
            print(f"DB rows rewritten: {db_rows}")

    return {
        "files": len(files),
        "done": done,
        "renamed": renamed,
        "before": before,
        "after": after,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="压缩已落盘的景点图")
    ap.add_argument("--dir", default=str(ROOT / "webapp" / "assets" / "spots"))
    ap.add_argument("--db", default=str(ROOT / "data" / "app.db"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    folder = Path(args.dir)
    if not folder.is_dir():
        print(f"找不到目录：{folder}")
        return 1
    res = compress_dir(folder, Path(args.db), dry_run=args.dry_run)
    mb = lambda n: f"{n / 1024 / 1024:.1f}MB"
    print(
        f"{res['files']} 个文件，处理 {res['done']} 个（改名 {res['renamed']}）："
        f"{mb(res['before'])} -> {mb(res['after'])}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
