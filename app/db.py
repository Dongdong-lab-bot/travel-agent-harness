"""SQLite 连接与建库。

**为什么每线程一个连接**：``sqlite3.Connection`` 默认不允许跨线程使用。我们的写法里
API 跑在事件循环的主线程，Agent 的 run 跑在工作线程（它要阻塞几十秒，不能占主线程）。
把 ``check_same_thread=False`` 打开共享一个连接，就需要自己加锁把并发写串起来 ——
那等于把 SQLite 的 WAL 优势扔掉。每线程一个连接最省事，也最不容易出隐蔽 bug。

**为什么用 WAL**：读不阻塞写。SSE 连接在不停地读 ``events``，同时 run 在写 ——
rollback journal 模式下这两件事会互相等，表现为"对话时页面卡住"。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from app.config import AppConfig

__all__ = [
    "init_db",
    "ensure_init",
    "get_conn",
    "tx",
    "reset_connections",
    "SCHEMA_PATH",
]

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"

_local = threading.local()
_db_path: Path | None = None
_init_lock = threading.Lock()


def _configure(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    # 外键**每个连接**都要开（这是连接级开关，不是库级）
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")


#: 建表之后补的列：``(表, 列, 类型与默认值)``。
#:
#: ``CREATE TABLE IF NOT EXISTS`` 对**已存在**的表什么都不做，所以老库不会
#: 自动长出后来新增的列 —— 紧接着那条 ``CREATE INDEX ...(新列)`` 会直接报
#: "no such column"。``app/schema.sql`` 第 3 行要求"新增字段必须配迁移"，
#: 这张清单就是迁移：**先补列，再跑 schema**。
_COLUMNS = (
    ("route_geometry", "conversation_id", "TEXT NOT NULL DEFAULT ''"),
    ("profiles", "home_kind", "TEXT"),
    ("profiles", "home_lat", "REAL"),
    ("profiles", "home_lng", "REAL"),
    ("profiles", "current_place", "TEXT"),
    ("profiles", "current_lat", "REAL"),
    ("profiles", "current_lng", "REAL"),
    ("profiles", "current_updated_at", "REAL"),
    ("profiles", "me_tip_dismissed", "INTEGER NOT NULL DEFAULT 0"),
)


def _migrate(conn: sqlite3.Connection) -> None:
    """把 ``_COLUMNS`` 里缺的列加到已有表上（幂等，新库直接跳过）。"""
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    for table, column, ddl in _COLUMNS:
        if table not in tables:
            continue  # 新库：交给 schema.sql 的 CREATE TABLE
        cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")


def init_db(config: AppConfig) -> Path:
    """建库 + 播种，幂等。返回库路径。"""
    global _db_path

    path = Path(config.db_path)
    with _init_lock:
        path.parent.mkdir(parents=True, exist_ok=True)
        _db_path = path

        conn = sqlite3.connect(path)
        try:
            _configure(conn)
            # 补列必须在 executescript 之前：schema 里的 CREATE INDEX 引用了新列
            _migrate(conn)
            conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
            _seed_demo(conn, config)
            conn.commit()
        finally:
            conn.close()

        # 已存在的线程连接指向旧库时要丢掉，否则测试里换库不生效
        reset_connections()
    return path


def ensure_init(config: AppConfig) -> Path:
    """惰性建库：只在"还没指向任何库"时做一次。

    **为什么需要它**：``uvicorn --reload`` 不是原地重载，而是**另起一个子进程**
    去 import ``app.api:create_app``。那是全新的解释器，模块级的 ``_db_path``
    还是 ``None`` —— 主进程里 ``main()`` 调过 ``init_db`` 一点用都没有，子进程
    里每个请求都抛「数据库尚未初始化」。（2026-11-26 实测：``--reload`` 下所有
    ``/api/*`` 全 500，页面能开但一条会话也建不出来。）

    已经初始化过就**什么都不做**：测试常常先 ``init_db(临时库)`` 再
    ``create_app()``，这里要是无条件重建，会把测试用的库顶掉。
    """
    if _db_path is not None:
        return _db_path
    return init_db(config)


def _seed_demo(conn: sqlite3.Connection, config: AppConfig) -> None:
    """开发期固定用户（契约 D-5）。已存在就不动 —— 昵称可能被用户改过。"""
    import time

    now = time.time()
    conn.execute(
        "INSERT OR IGNORE INTO users (id, email, nickname, created_at) VALUES (?,?,?,?)",
        (config.demo_user_id, config.demo_user_email, config.demo_user_nick, now),
    )
    conn.execute(
        "INSERT OR IGNORE INTO profiles (user_id, updated_at) VALUES (?,?)",
        (config.demo_user_id, now),
    )


def get_conn() -> sqlite3.Connection:
    conn: sqlite3.Connection | None = getattr(_local, "conn", None)
    if conn is None:
        if _db_path is None:
            raise RuntimeError("数据库尚未初始化：先调用 init_db()")
        conn = sqlite3.connect(_db_path, timeout=10)
        _configure(conn)
        _local.conn = conn
    return conn


@contextmanager
def tx() -> Iterator[sqlite3.Connection]:
    """写事务。异常回滚，正常提交。

    读操作不要用它 —— 多开一次 BEGIN 只会增加锁竞争。
    """
    conn = get_conn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def reset_connections() -> None:
    """关掉当前线程的连接（测试换库、或进程优雅退出时用）。"""
    conn: sqlite3.Connection | None = getattr(_local, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except sqlite3.Error:
            pass
        _local.conn = None
