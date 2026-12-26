"""跨轮缓存公开资料和门店身份。只存证据，不存用户、行程或报价。"""
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def _access(kind, identity, value=None, ttl=0):
    path = os.getenv("TRAVEL_CACHE_PATH", "data/travel_cache.db")
    if not path:
        return None
    key = json.dumps(identity, ensure_ascii=False, sort_keys=True)
    now = int(time.time())
    try:
        if value is None and not Path(path).is_file():
            return None
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=.25)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS evidence (
                kind TEXT, identity TEXT, body TEXT, expires INTEGER,
                PRIMARY KEY(kind,identity))""")
            if value is None:
                row = db.execute("SELECT body FROM evidence WHERE kind=? AND identity=? AND expires>?",
                                 (kind, key, now)).fetchone()
                if row:
                    data = json.loads(row[0])
                    return data if isinstance(data, dict) else None
            else:
                db.execute("CREATE INDEX IF NOT EXISTS expiry ON evidence(expires)")
                db.execute("DELETE FROM evidence WHERE expires<=?", (now,))
                db.execute("INSERT OR REPLACE INTO evidence VALUES (?,?,?,?)",
                           (kind, key, json.dumps(value, ensure_ascii=False), now + ttl))
                if db.execute("SELECT count(*) FROM evidence").fetchone()[0] > 10000:
                    db.execute("""DELETE FROM evidence WHERE rowid IN
                        (SELECT rowid FROM evidence ORDER BY expires LIMIT 500)""")
    except (sqlite3.Error, OSError, ValueError, TypeError):
        # 只读文件系统、锁竞争和损坏的记录都退回在线查询。
        return None


def get(kind, identity):
    return _access(kind, identity)


def put(kind, identity, value, ttl):
    _access(kind, identity, value, ttl)
