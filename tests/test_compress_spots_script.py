"""存量景点图压缩脚本（scripts/compress_spots.py）。

重点是 PNG → JPEG 改名时，数据库里的旧地址（产物 payload 与消息正文里的
markdown 图）必须同步换掉，否则历史会话会变成裂图。
"""

from __future__ import annotations

import io
import sqlite3

from PIL import Image

from scripts import compress_spots


def _noisy_png(path) -> int:
    img = Image.effect_noise((1400, 1000), 60).convert("RGBA")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    path.write_bytes(raw)
    return len(raw)


def test_compress_dir_renames_and_rewrites_db_refs(tmp_path):
    spots = tmp_path / "spots"
    spots.mkdir()
    png = spots / "abc.png"
    before = _noisy_png(png)
    assert before > 150 * 1024

    db_path = tmp_path / "app.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        "CREATE TABLE artifacts (id TEXT, payload_json TEXT);"
        "CREATE TABLE messages (id TEXT, content TEXT, meta_json TEXT);"
    )
    conn.execute(
        "INSERT INTO artifacts VALUES ('a1', ?)",
        ('{"photos":[{"url":"/assets/spots/abc.png"}]}',),
    )
    conn.execute(
        "INSERT INTO messages VALUES ('m1', ?, '{}')",
        ("看图 ![x](/assets/spots/abc.png)",),
    )
    conn.commit()
    conn.close()

    res = compress_spots.compress_dir(spots, db_path)

    assert res["done"] >= 1 and res["renamed"] == 1
    assert not png.exists()
    jpg = spots / "abc.jpg"
    assert jpg.exists() and jpg.stat().st_size < before

    conn = sqlite3.connect(str(db_path))
    art = conn.execute("SELECT payload_json FROM artifacts").fetchone()[0]
    msg = conn.execute("SELECT content FROM messages").fetchone()[0]
    conn.close()
    assert "/assets/spots/abc.jpg" in art and ".png" not in art
    assert "/assets/spots/abc.jpg" in msg and ".png" not in msg


def test_dry_run_changes_nothing(tmp_path):
    spots = tmp_path / "spots"
    spots.mkdir()
    png = spots / "abc.png"
    before = _noisy_png(png)
    res = compress_spots.compress_dir(spots, None, dry_run=True)
    assert res["done"] >= 1
    assert png.exists() and png.stat().st_size == before
    assert not (spots / "abc.jpg").exists()
