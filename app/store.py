"""仓储层：所有 SQL 只出现在这里。

**这是安全边界的唯一入口**（契约 6.4）。对外只暴露
``list_for_user(user_id, ...)`` / ``get_for_user(user_id, id)`` 这类方法，
**不提供** ``get(id)`` 的裸接口 —— 只要 API 层拿不到裸接口，就不可能漏写
``WHERE user_id``。M7 接上真实登录后，这一层一行都不用改。
"""

from __future__ import annotations

import json
import secrets
import string
import time
from typing import Any, Iterable

from app import db
from app.text import normalize_markdown

__all__ = [
    "new_id",
    "create_conversation",
    "list_conversations",
    "get_conversation",
    "rename_conversation",
    "delete_conversation",
    "touch_conversation",
    "append_message",
    "update_message",
    "close_stale_running_messages",
    "list_messages",
    "get_message",
    "next_seq",
    "append_event",
    "list_events_after",
    "add_artifact",
    "list_artifacts",
    "get_artifact",
    "list_route_versions",
    "list_itinerary_versions",
    "list_budget_versions",
    "list_stay_versions",
    "geometry_get",
    "geometry_put",
    "geometry_stats",
    "add_shown_photos",
    "list_shown_photos",
    "add_citations",
    "list_citations",
    "get_profile",
    "update_profile",
    "list_memories",
    "add_memory",
    "delete_memory",
    "search_messages",
    "title_from_text",
]

_ALPHABET = string.ascii_lowercase + string.digits


def new_id(prefix: str) -> str:
    """``c_3f9a2b7c1d4e`` 这种。12 位 base36 够用到天荒地老。"""
    return f"{prefix}_{''.join(secrets.choice(_ALPHABET) for _ in range(12))}"


def _now() -> float:
    return time.time()


# --------------------------------------------------------------------------- #
# 对话
# --------------------------------------------------------------------------- #


def create_conversation(
    user_id: str, *, title: str = "新对话", city: str | None = None
) -> dict[str, Any]:
    cid = new_id("c")
    now = _now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO conversations (id, user_id, title, city, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (cid, user_id, title, city, now, now),
        )
    return {
        "id": cid,
        "title": title,
        "city": city,
        "archived": 0,
        "created_at": now,
        "updated_at": now,
        "message_count": 0,
    }


def list_conversations(
    user_id: str, *, limit: int = 20, cursor: float | None = None
) -> list[dict[str, Any]]:
    """按最近更新倒序。游标是上一页最后一条的 ``updated_at``。

    用游标不用 offset：一边聊一边有新消息插到最前面，offset 会重复/漏项。
    """
    sql = (
        "SELECT c.*, (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id)"
        " AS message_count FROM conversations c"
        " WHERE c.user_id = ? AND c.archived = 0"
    )
    args: list[Any] = [user_id]
    if cursor is not None:
        sql += " AND c.updated_at < ?"
        args.append(cursor)
    sql += " ORDER BY c.updated_at DESC LIMIT ?"
    args.append(int(limit))
    rows = db.get_conn().execute(sql, args).fetchall()
    return [dict(row) for row in rows]


def get_conversation(user_id: str, conversation_id: str) -> dict[str, Any] | None:
    """**带 user_id 条件**。他人的会话在这里就查不到，API 层只需处理 None。"""
    row = db.get_conn().execute(
        "SELECT * FROM conversations WHERE id = ? AND user_id = ?",
        (conversation_id, user_id),
    ).fetchone()
    return dict(row) if row else None


def rename_conversation(user_id: str, conversation_id: str, title: str) -> bool:
    with db.tx() as conn:
        cur = conn.execute(
            "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ? AND user_id = ?",
            (title.strip()[:60] or "新对话", _now(), conversation_id, user_id),
        )
    return cur.rowcount > 0


def delete_conversation(user_id: str, conversation_id: str, *, hard: bool = False) -> bool:
    """删会话。``hard=True`` 是"彻底删除"（UI 上右键 → 删除聊天）。

    级联靠外键：``messages`` / ``artifacts`` / ``citations`` / ``events`` 都带
    ``ON DELETE CASCADE``，跟着会话一起走。**``shown_photos`` 是例外** ——
    它的 ``conversation_id`` 是个裸 TEXT（见 schema.sql 那段注释：这张表的历史
    比 conversation 还早），没有外键，必须在这里手动清。

    不清的后果不是"数据没删干净"那么轻：这张表是**同会话的图片去重**依据，
    虽然聊天之间互相独立（2026-12-18），但删会话留下孤儿记录会让表无限增长，
    同名 conversation_id 复用时还会误判"刚展示过"。

    磁盘上的图片文件**不删**：文件名是 ``sha1(原图URL)[:16]``，同一张图被多个
    会话/用户共用，删文件会让别的会话裂图。

    ``route_geometry`` 也要一起清：它记了 ``conversation_id``（最后使用它的
    会话）。不清的话，删完会话库里还留着几 MB 的折线，而且再没人能认领它们。
    """
    with db.tx() as conn:
        if hard:
            conn.execute(
                "DELETE FROM shown_photos WHERE conversation_id = ? AND user_id = ?",
                (conversation_id, user_id),
            )
            # 几何没有 user_id：一段路全站只有一行，谁删到谁清（见 schema.sql）
            conn.execute(
                "DELETE FROM route_geometry WHERE conversation_id = ?",
                (conversation_id,),
            )
            cur = conn.execute(
                "DELETE FROM conversations WHERE id = ? AND user_id = ?",
                (conversation_id, user_id),
            )
        else:
            cur = conn.execute(
                "UPDATE conversations SET archived = 1, updated_at = ?"
                " WHERE id = ? AND user_id = ?",
                (_now(), conversation_id, user_id),
            )
    return cur.rowcount > 0


def touch_conversation(conversation_id: str, *, title: str | None = None) -> None:
    with db.tx() as conn:
        if title:
            conn.execute(
                "UPDATE conversations SET updated_at = ?, title = ? WHERE id = ?",
                (_now(), title[:60], conversation_id),
            )
        else:
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (_now(), conversation_id),
            )


def title_from_text(text: str) -> str:
    """第一句用户输入当标题。太长就截断 —— 侧栏一行放不下。"""
    clean = " ".join((text or "").split())
    return (clean[:18] + "…") if len(clean) > 18 else (clean or "新对话")


# --------------------------------------------------------------------------- #
# 消息
# --------------------------------------------------------------------------- #


def next_seq(conversation_id: str) -> int:
    row = db.get_conn().execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 AS n FROM messages WHERE conversation_id = ?",
        (conversation_id,),
    ).fetchone()
    return int(row["n"])


def append_message(
    conversation_id: str,
    role: str,
    content: str,
    *,
    status: str = "done",
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mid = new_id("m")
    seq = next_seq(conversation_id)
    now = _now()
    # 落库前把字面 ``<br>`` 规整成换行：content 会被导出、转发、被搜索结果读到，
    # 不能指望每个消费方都先跑一遍前端渲染（见 app/text.py 的说明）。
    if role == "assistant":
        content = normalize_markdown(content)
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO messages"
            " (id, conversation_id, seq, role, content, status, meta_json, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (mid, conversation_id, seq, role, content, status,
             json.dumps(meta or {}, ensure_ascii=False), now),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
        )
    return {
        "id": mid,
        "conversation_id": conversation_id,
        "seq": seq,
        "role": role,
        "content": content,
        "status": status,
        "meta": meta or {},
        "created_at": now,
    }


def get_message(user_id: str, message_id: str) -> dict[str, Any] | None:
    row = db.get_conn().execute(
        "SELECT m.* FROM messages m JOIN conversations c ON c.id = m.conversation_id"
        " WHERE m.id = ? AND c.user_id = ?",
        (message_id, user_id),
    ).fetchone()
    return _row_to_message(row) if row else None


def update_message(
    message_id: str,
    *,
    content: str | None = None,
    status: str | None = None,
    meta: dict[str, Any] | None = None,
) -> None:
    sets: list[str] = []
    args: list[Any] = []
    if content is not None:
        sets.append("content = ?")
        # 与 append_message 同一条口径：回答正文入库前先规整字面 ``<br>``。
        # 这个方法只被 run 收尾（写 assistant 回答）调用，不改用户消息。
        args.append(normalize_markdown(content))
    if status is not None:
        sets.append("status = ?")
        args.append(status)
    if meta is not None:
        sets.append("meta_json = ?")
        args.append(json.dumps(meta, ensure_ascii=False))
    if not sets:
        return
    args.append(message_id)
    with db.tx() as conn:
        conn.execute(f"UPDATE messages SET {', '.join(sets)} WHERE id = ?", args)


def close_stale_running_messages(reason: str = "服务重启或启动失败，这一轮回复已中断") -> int:
    """把所有仍停在 ``running`` 的 assistant 消息标记为 ``error``，返回处理条数。

    为什么需要：消息先以 ``status='running'`` 入库，等工作线程跑完再改状态。
    两种情况下收尾代码没机会执行，这条空消息就会永远 ``running``：

    1. 线程根本没起来（2026-12-21 线上 ``can't start new thread``）；
    2. 进程被杀 / 容器重建，正在跑的 run 随进程一起消失。

    之后打开会话，前端看到 ``status='running'`` 就画「正在想一想」转圈，
    但服务端内存里早已没有这个 run（SSE 不会再来 ``message_done``），
    于是永远转圈。**启动时内存里一个 run 都没有，此时残留的 running 全是孤儿**，
    统一收成 ``error``（前端显示"这次没答上来"，而不是转圈）。
    """
    with db.tx() as conn:
        rows = conn.execute(
            "SELECT id, meta_json FROM messages WHERE role = 'assistant' AND status = 'running'"
        ).fetchall()
        for row in rows:
            try:
                meta = json.loads(row["meta_json"] or "{}")
            except (TypeError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            meta["interrupted"] = True
            meta.setdefault("error", reason)
            conn.execute(
                "UPDATE messages SET status = 'error', meta_json = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), row["id"]),
            )
    return len(rows)


def list_messages(
    user_id: str, conversation_id: str, *, before_seq: int | None = None, limit: int = 30
) -> list[dict[str, Any]]:
    """**倒序取最近 N 条**，前端翻转成正序。

    为什么要倒序：长对话打开时要先看到最后一屏，正序取第一页会让人等很久才看到最新内容。
    """
    sql = (
        "SELECT m.* FROM messages m JOIN conversations c ON c.id = m.conversation_id"
        " WHERE m.conversation_id = ? AND c.user_id = ?"
    )
    args: list[Any] = [conversation_id, user_id]
    if before_seq is not None:
        sql += " AND m.seq < ?"
        args.append(int(before_seq))
    sql += " ORDER BY m.seq DESC LIMIT ?"
    args.append(int(limit))
    rows = db.get_conn().execute(sql, args).fetchall()
    return [_row_to_message(row) for row in rows]


def _row_to_message(row: Any) -> dict[str, Any]:
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except (json.JSONDecodeError, ValueError):
        meta = {}
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "seq": row["seq"],
        "role": row["role"],
        "content": row["content"],
        "status": row["status"],
        "meta": meta,
        "created_at": row["created_at"],
    }


# --------------------------------------------------------------------------- #
# 事件
# --------------------------------------------------------------------------- #


def append_event(
    conversation_id: str, run_id: str, type_: str, step: int, payload: dict, ts: float
) -> int:
    """写一条事件，返回自增 id（同时作为 SSE 的 ``id:``）。"""
    with db.tx() as conn:
        cur = conn.execute(
            "INSERT INTO events"
            " (conversation_id, run_id, type, step, payload_json, ts)"
            " VALUES (?,?,?,?,?,?)",
            (conversation_id, run_id, type_, int(step),
             json.dumps(payload, ensure_ascii=False), ts),
        )
        return int(cur.lastrowid or 0)


def list_events_after(
    user_id: str, conversation_id: str, *, after_id: int = 0, limit: int = 500
) -> list[dict[str, Any]]:
    rows = db.get_conn().execute(
        "SELECT e.* FROM events e JOIN conversations c ON c.id = e.conversation_id"
        " WHERE e.conversation_id = ? AND c.user_id = ? AND e.id > ?"
        " ORDER BY e.id ASC LIMIT ?",
        (conversation_id, user_id, int(after_id), int(limit)),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, ValueError):
            payload = {}
        out.append(
            {
                "id": row["id"],
                "run_id": row["run_id"],
                "type": row["type"],
                "step": row["step"],
                "ts": row["ts"],
                "payload": payload,
            }
        )
    return out


# --------------------------------------------------------------------------- #
# 产物 / 出处
# --------------------------------------------------------------------------- #


def add_artifact(
    conversation_id: str,
    message_id: str | None,
    kind: str,
    payload: Any,
    *,
    title: str = "",
) -> dict[str, Any]:
    aid = new_id("a")
    now = _now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO artifacts"
            " (id, conversation_id, message_id, kind, title, payload_json, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (aid, conversation_id, message_id, kind, title,
             json.dumps(payload, ensure_ascii=False), now),
        )
    return {"id": aid, "kind": kind, "title": title, "created_at": now}


def list_artifacts(
    user_id: str, conversation_id: str, *, kind: str | None = None, limit: int = 50
) -> list[dict[str, Any]]:
    sql = (
        # message_id 给前端"把产物挂回对应气泡"用（配图兜底），不暴露 payload：
        # 列表可能几十条，正文按需再单条取。
        "SELECT a.id, a.kind, a.title, a.message_id, a.created_at FROM artifacts a"
        " JOIN conversations c ON c.id = a.conversation_id"
        " WHERE a.conversation_id = ? AND c.user_id = ?"
    )
    args: list[Any] = [conversation_id, user_id]
    if kind:
        sql += " AND a.kind = ?"
        args.append(kind)
    # 同一毫秒（Windows time.time 只有 ~16ms 粒度）里连着记的两段路线 created_at
    # 会相等；按 rowid 倒序兜底，后写入的才算"更新"。否则打开会话时
    # routes 的 `slice(-N).reverse()` 会把同一条回复里的路段顺序颠倒。
    sql += " ORDER BY a.created_at DESC, a.rowid DESC LIMIT ?"
    args.append(int(limit))
    return [dict(row) for row in db.get_conn().execute(sql, args).fetchall()]


def get_artifact(user_id: str, artifact_id: str) -> dict[str, Any] | None:
    row = db.get_conn().execute(
        "SELECT a.* FROM artifacts a JOIN conversations c ON c.id = a.conversation_id"
        " WHERE a.id = ? AND c.user_id = ?",
        (artifact_id, user_id),
    ).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (json.JSONDecodeError, ValueError):
        payload = {}
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "message_id": row["message_id"],
        "kind": row["kind"],
        "title": row["title"],
        "payload": payload,
        "created_at": row["created_at"],
    }


def get_artifacts_many(
    user_id: str, artifact_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """按 id 批量取完整产物（含 payload），返回 ``{artifact_id: 产物}``。

    打开会话的聚合接口一次要取十几条产物（photos / routes / 最新各类），
    循环调 ``get_artifact`` 是 N 次查询 + N 次 JSON 解析；这里一条 ``IN (...)``
    查完。查不到、或不属于当前用户的 id 直接缺席（与单条接口一律 404 同语义）。
    """
    ids = [str(i) for i in artifact_ids if i]
    if not ids:
        return {}
    # SQLite 默认绑定变量上限 999；调用方最多几十条，仍按 400 分块兜底
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start : start + 400]
        marks = ",".join("?" * len(chunk))
        rows = db.get_conn().execute(
            "SELECT a.* FROM artifacts a JOIN conversations c ON c.id = a.conversation_id"
            f" WHERE c.user_id = ? AND a.id IN ({marks})",
            (user_id, *chunk),
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (json.JSONDecodeError, ValueError):
                payload = {}
            out[row["id"]] = {
                "id": row["id"],
                "conversation_id": row["conversation_id"],
                "message_id": row["message_id"],
                "kind": row["kind"],
                "title": row["title"],
                "payload": payload,
                "created_at": row["created_at"],
            }
    return out


def list_route_versions(user_id: str, conversation_id: str) -> list[dict[str, Any]]:
    """这条会话里"规划过几次路线"，按发生顺序从 1 编号。

    版本粒度是**消息**，不是产物：一次规划会在同一个 ``message_id`` 下落几行
    ``kind='route'``（一段一行），它们属于同一版。所以这里按 ``message_id``
    分组。单点版本没有路段，仍占一个版本号。

    只返回元数据，不带 payload —— 一版几十 KB，二十版就是几 MB，而列表只需要
    "第几版、几段、什么时候"。具体那版路线仍走 ``list_artifacts(kind='route')``。
    """
    rows = db.get_conn().execute(
        "SELECT a.message_id AS message_id,"
        " SUM(CASE WHEN json_extract(a.payload_json, '$.mode') IN ('point', 'points')"
        "          THEN 0 ELSE 1 END) AS seg_count,"
        " SUM(CASE WHEN json_extract(a.payload_json, '$.mode') = 'points'"
        "          THEN COALESCE(json_array_length(json_extract(a.payload_json, '$.points')), 0)"
        "          WHEN json_extract(a.payload_json, '$.mode') = 'point' THEN 1"
        "          ELSE 0 END) AS point_count,"
        "       MIN(m.seq) AS seq, MIN(a.created_at) AS at"
        " FROM artifacts a"
        " JOIN conversations c ON c.id = a.conversation_id"
        " LEFT JOIN messages m ON m.id = a.message_id"
        " WHERE a.conversation_id = ? AND c.user_id = ? AND a.kind = 'route'"
        # 没有消息归属的产物挂不到气泡上，也就没法"点按钮看那一版"。
        # 消息被删时外键会把它置 NULL，所以这条过滤不是多余的。
        "   AND a.message_id IS NOT NULL"
        " GROUP BY a.message_id"
        " ORDER BY seq ASC, at ASC",
        (conversation_id, user_id),
    ).fetchall()
    return [
        {
            "message_id": row["message_id"],
            "no": no,
            "seg_count": int(row["seg_count"]),
            "is_point": row["seg_count"] == 0,
            "point_count": int(row["point_count"] or 0),
            "at": row["at"],
        }
        for no, row in enumerate(rows, start=1)
    ]


def list_stay_versions(
    user_id: str, conversation_id: str
) -> list[dict[str, Any]]:
    """这条会话的「附近住宿表格」出现过几次，按发生顺序从 1 编号。

    版本粒度与路线一致：一次提问（一条 assistant 消息）= 一版。同一轮里可能先
    ``search_nearby`` 再 ``search_nearby_prices``，两条产物属于同一版。
    """
    rows = db.get_conn().execute(
        "SELECT a.message_id AS message_id,"
        "       COUNT(*) AS art_count,"
        "       MIN(m.seq) AS seq, MIN(a.created_at) AS at"
        " FROM artifacts a"
        " JOIN conversations c ON c.id = a.conversation_id"
        " LEFT JOIN messages m ON m.id = a.message_id"
        " WHERE a.conversation_id = ? AND c.user_id = ? AND a.kind = 'lodging'"
        "   AND a.message_id IS NOT NULL"
        " GROUP BY a.message_id"
        " ORDER BY seq ASC, at ASC",
        (conversation_id, user_id),
    ).fetchall()
    return [
        {
            "message_id": row["message_id"],
            "no": no,
            "count": int(row["art_count"] or 0),
            "at": row["at"],
        }
        for no, row in enumerate(rows, start=1)
    ]


def list_itinerary_versions(
    user_id: str, conversation_id: str
) -> list[dict[str, Any]]:
    """这条会话排过几次行程，按发生顺序从 1 编号。

    版本粒度同样是**消息**（一次重新规划 = 一条新的助手回复）。一条回复里
    如果调了多次 ``plan_itinerary``，只保留最后一次 —— 用户看到的最终结果是
    最后一次，前面那些中间稿不该各占一个"版本"。

    返回元数据 + 这一版最新产物的 ``artifact_id``：行程正文很小，但版本多了
    同样没必要全部随列表返回；前端切版本时按 ``artifact_id`` 单条取。
    """
    rows = db.get_conn().execute(
        "SELECT a.id AS artifact_id, a.message_id AS message_id,"
        "       a.created_at AS at, a.payload_json AS payload_json"
        " FROM artifacts a"
        " JOIN conversations c ON c.id = a.conversation_id"
        " JOIN messages m ON m.id = a.message_id"
        " WHERE a.conversation_id = ? AND c.user_id = ? AND a.kind = 'itinerary'"
        " ORDER BY m.seq ASC, a.created_at ASC, a.rowid ASC",
        (conversation_id, user_id),
    ).fetchall()
    versions: list[dict[str, Any]] = []
    index_by_msg: dict[str, int] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, ValueError):
            payload = {}
        days = payload.get("days") if isinstance(payload, dict) else None
        if not days and isinstance(payload, dict):
            days = len(payload.get("itinerary") or [])
        entry = {
            "message_id": row["message_id"],
            "artifact_id": row["artifact_id"],
            "no": len(versions) + 1,
            "days": int(days or 0),
            "at": row["at"],
        }
        mid = row["message_id"]
        if mid in index_by_msg:
            # 同一条回复里的中间稿被最后一次覆盖，编号不跳
            entry["no"] = versions[index_by_msg[mid]]["no"]
            versions[index_by_msg[mid]] = entry
        else:
            index_by_msg[mid] = len(versions)
            versions.append(entry)
    return versions


def list_budget_versions(
    user_id: str, conversation_id: str
) -> list[dict[str, Any]]:
    """这条会话算过几次预算，按发生顺序从 1 编号。

    版本粒度与行程一致：一条 assistant 回复 = 一版；同一回复里调了多次
    ``estimate_budget`` 只保留最后一次（用户看到的是最终结果）。返回元数据 +
    这一版产物的 ``artifact_id`` 与合计（预算正文很小，切版本时按 id 单条取）。
    """
    rows = db.get_conn().execute(
        "SELECT a.id AS artifact_id, a.message_id AS message_id,"
        "       a.created_at AS at, a.payload_json AS payload_json"
        " FROM artifacts a"
        " JOIN conversations c ON c.id = a.conversation_id"
        " JOIN messages m ON m.id = a.message_id"
        " WHERE a.conversation_id = ? AND c.user_id = ? AND a.kind = 'budget'"
        " ORDER BY m.seq ASC, a.created_at ASC, a.rowid ASC",
        (conversation_id, user_id),
    ).fetchall()
    versions: list[dict[str, Any]] = []
    index_by_msg: dict[str, int] = {}
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, ValueError):
            payload = {}
        total = payload.get("total") if isinstance(payload, dict) else None
        entry = {
            "message_id": row["message_id"],
            "artifact_id": row["artifact_id"],
            "no": len(versions) + 1,
            "total": int(total) if isinstance(total, (int, float)) else 0,
            "at": row["at"],
        }
        mid = row["message_id"]
        if mid in index_by_msg:
            # 同一条回复里的中间稿被最后一次覆盖，编号不跳
            entry["no"] = versions[index_by_msg[mid]]["no"]
            versions[index_by_msg[mid]] = entry
        else:
            index_by_msg[mid] = len(versions)
            versions.append(entry)
    return versions


# ------------------------------------------------ 路线几何的持久缓存

#: 单条几何最多占多少字节。公交方案连站名带拐点一般 20~80 KB；
#: 真出现几 MB 的那种，是上游返回了异常数据（一整天的轨迹之类），
#: 存进去只会把库撑大、回读还慢，宁可不存（下次重取）。
GEOMETRY_MAX_BYTES = 1024 * 1024


def geometry_get(key: str, *, conv: str = "") -> dict[str, Any] | None:
    """按几何键取回一份**成功**的折线；没有就 ``None``。

    刻意不给它加 ``user_id``：几何跟"谁在看"无关，同一段路全站共用一份。
    这也正是它能省配额的原因 —— 不是"我的缓存"，是"这条路长什么样"。

    ``conv`` 是**归属**（哪个会话在用），命中时顺手改成它。归谁不影响取数，
    只决定"删这个会话时要不要把它一起清掉"；口径是最后使用者，见 schema.sql。
    """
    row = db.get_conn().execute(
        "SELECT payload_json FROM route_geometry WHERE key = ?", (str(key),)
    ).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except (json.JSONDecodeError, ValueError):
        # 库里坏了就当没有，顺手删掉让下次重建 —— 不能让一行坏数据永久毒住这条路
        with db.tx() as conn:
            conn.execute("DELETE FROM route_geometry WHERE key = ?", (str(key),))
        return None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None

    # 命中计数只做体检用，失败不影响取数。
    # ``NULLIF(conv,'')`` 让空归属保持原值：后台/旧调用不该把归属抹掉。
    try:
        with db.tx() as conn:
            conn.execute(
                "UPDATE route_geometry SET hits = hits + 1, used_at = ?,"
                " conversation_id = COALESCE(NULLIF(?, ''), conversation_id)"
                " WHERE key = ?",
                (_now(), str(conv or ""), str(key)),
            )
    except Exception:  # noqa: BLE001 —— 统计写失败绝不能拖累画图
        pass
    return payload


def geometry_put(
    key: str,
    *,
    kind: str,
    mode: str,
    origin: str,
    destination: str,
    payload: Any,
    conversation_id: str = "",
) -> bool:
    """落一份几何。已存在就覆盖（同一段路重新取到更新的数据时以新为准）。

    返回是否真的写了 —— 调用方只用它打日志，不靠它分支。
    """
    if not isinstance(payload, dict) or not payload.get("ok"):
        return False  # 失败不落库，见 schema.sql 里那段注释
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    size = len(body.encode("utf-8"))
    if size > GEOMETRY_MAX_BYTES:
        return False
    now = _now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO route_geometry"
            " (key, kind, mode, origin, destination, payload_json, bytes,"
            "  hits, conversation_id, created_at, used_at)"
            " VALUES (?,?,?,?,?,?,?,0,?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET"
            "   payload_json = excluded.payload_json,"
            "   bytes = excluded.bytes,"
            "   conversation_id = COALESCE(NULLIF(excluded.conversation_id, ''),"
            "                              route_geometry.conversation_id),"
            "   used_at = excluded.used_at",
            (
                str(key), kind, mode, origin, destination, body, size,
                str(conversation_id or ""), now, now,
            ),
        )
    return True


def geometry_stats() -> dict[str, int]:
    """容量体检：几条、多大、被复用过几次（= 省下的上游请求数）。"""
    row = db.get_conn().execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(bytes), 0) AS b,"
        " COALESCE(SUM(hits), 0) AS h FROM route_geometry"
    ).fetchone()
    return {"rows": int(row["n"]), "bytes": int(row["b"]), "hits": int(row["h"])}


#: 几何留多久。**按"最后一次被使用"算，不按落库时间** —— 旧产物回看要的正是
#: 当年那份折线；按 ``created_at`` 过期，会把还能打开的历史会话打回"现取 +
#: 提示不同源"，比不清理更糟。
GEOMETRY_TTL_DAYS = 90

#: 无指纹旧键（P8 之前的 ``transit|transit|起|终``，共四段）只是老卡片的
#: "临时显示缓存"：它本来就和卡片不同源，留着也只是占地方。7 天没被用过就清，
#: 再打开那张老卡片会重新现取一次（行为不变，只是不再永久钉住一份旧几何）。
GEOMETRY_LEGACY_TTL_DAYS = 7


def is_legacy_geometry_key(key: str) -> bool:
    """这个键是不是 P8 之前的形状（没有方案指纹）。

    ``transit|transit|起|终`` 是四段；新的带指纹键是五段。
    **``path|mode|起|终`` 也是四段，但那是驾车/步行/骑行的正常通路**
    （这类本来就没有"产物自带几何"），不能按旧键清掉 —— 所以只看 transit。
    """
    parts = str(key).split("|")
    return len(parts) == 4 and parts[0] == "transit"


def geometry_sweep(*, now: float | None = None) -> dict[str, int]:
    """清掉"过期且没人用"的几何，返回体检数字。

    两条规则（**被产物引用的行永不删**）：

    1. ``GEOMETRY_TTL_DAYS`` 天没被用过（``used_at``；从没命中过就看
       ``created_at``）且没有产物引用 → 删；
    2. 无指纹旧键：``GEOMETRY_LEGACY_TTL_DAYS`` 天没用过就删。

    第 1 条之所以要"没人用"这个前提而不是"存得久"：一条 120 天前的路线只要
    还有产物带着它的 ``geometry_key``，它就是"那次规划的地图"的唯一副本 ——
    删了，用户回看那段历史就只能现取，卡片与折线重新错配。所以引用是豁免，
    过期只是"没人再要了"的判据。

    清理只在启动时跑一次：放进请求热路径会为了一次删除去抢写锁，而它对
    画图没有任何帮助。
    """
    stamp = _now() if now is None else float(now)

    referenced: set[str] = set()
    for row in db.get_conn().execute(
        "SELECT payload_json FROM artifacts WHERE kind = 'route'"
    ).fetchall():
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (json.JSONDecodeError, ValueError, TypeError):
            continue
        if isinstance(payload, dict):
            key = payload.get("geometry_key")
            if isinstance(key, str) and key:
                referenced.add(key)

    rows = db.get_conn().execute(
        "SELECT key, created_at, used_at FROM route_geometry"
    ).fetchall()

    stale: list[str] = []
    legacy: list[str] = []
    for row in rows:
        key = str(row["key"])
        if key in referenced:
            continue
        last = float(row["used_at"] or 0) or float(row["created_at"] or 0)
        age_days = (stamp - last) / 86400.0
        if is_legacy_geometry_key(key):
            if age_days > GEOMETRY_LEGACY_TTL_DAYS:
                legacy.append(key)
        elif age_days > GEOMETRY_TTL_DAYS:
            stale.append(key)

    doomed = stale + legacy
    if doomed:
        with db.tx() as conn:
            conn.executemany(
                "DELETE FROM route_geometry WHERE key = ?", [(k,) for k in doomed]
            )
    return {
        "rows": len(rows),
        "referenced": len(referenced),
        "deleted_stale": len(stale),
        "deleted_legacy": len(legacy),
        "kept": len(rows) - len(doomed),
    }


#: 「看过这张图」保留多久。超过就自然解封 —— 一周前看过的图不该永久封杀，
#: 但同一张市民中心在两个会话里各出现一次，用户观感上和"重复"没区别。
SHOWN_TTL_DAYS = 7

#: 一次种入最多取多少条。一次行程 5 张、一天十几轮，800 条够一个月；
#: 再多也没意义 —— 判重是"最近看过"，不是"这辈子看过"。
SHOWN_SEED_LIMIT = 800


def add_shown_photos(
    user_id: str,
    conversation_id: str,
    message_id: str | None,
    photos: Iterable[dict[str, Any]],
) -> int:
    """记下这一轮**真的贴进正文**的图。

    调用点在 ``app/runs.py`` 的 run 收尾：正文是从最终 answer 里解析出来的，
    所以"工具给了但模型漏抄"的图不会被记上 —— 那种情况下用户没看到，下一轮
    必须还能给。

    同一次调用内按 ``file``/``sha1`` 去重（同一张图可能在两个 point 下都出现），
    顺手清掉过期的行，避免表无限增长。
    """
    rows: list[tuple[Any, ...]] = []
    seen: set[str] = set()
    now = _now()
    for photo in photos:
        if not isinstance(photo, dict):
            continue
        file = str(photo.get("file") or "").strip()
        sha1 = str(photo.get("sha1") or "").strip()
        if not file and not sha1:
            continue
        token = file or sha1
        if token in seen:
            continue
        seen.add(token)
        rows.append(
            (
                new_id("p"),
                user_id,
                conversation_id or "",
                message_id,
                file,
                str(photo.get("origin") or "")[:500],
                sha1,
                str(photo.get("ahash") or ""),
                str(photo.get("dhash") or ""),
                str(photo.get("caption") or "")[:120],
                str(photo.get("page") or "")[:500],
                str(photo.get("page_title") or "")[:120],
                int(photo.get("page_index") or 0),
                now,
            )
        )
    if not rows:
        return 0
    cutoff = now - SHOWN_TTL_DAYS * 86400
    with db.tx() as conn:
        conn.execute(
            "DELETE FROM shown_photos WHERE user_id = ? AND shown_at < ?",
            (user_id, cutoff),
        )
        conn.executemany(
            "INSERT INTO shown_photos"
            " (id, user_id, conversation_id, message_id, file, origin, sha1,"
            "  ahash, dhash, caption, page, page_title, page_index, shown_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    return len(rows)


def list_shown_photos(
    user_id: str,
    *,
    days: int = SHOWN_TTL_DAYS,
    limit: int = SHOWN_SEED_LIMIT,
    conversation_id: str | None = None,
) -> list[dict[str, Any]]:
    """最近 ``days`` 天这个用户看过的图。给 harness 种入去重集合。

    ``conversation_id`` 给了就**只返回本会话**的记录 —— 2026-12-18 用户明确：
    每个聊天的图片是独立的，新开的聊天不继承旧聊天的去重状态，应当正常出图。
    不传时保持"按用户"的旧口径（仅测试 / 统计用）。

    只返回判重与溯源需要的列：正文、payload 都不在这儿，别让一次种子查询把
    几十 MB 的东西读进内存。
    """
    cutoff = _now() - max(1, int(days)) * 86400
    sql = (
        "SELECT file, origin, sha1, ahash, dhash, caption, page, page_title,"
        "       page_index, conversation_id, message_id, shown_at"
        " FROM shown_photos WHERE user_id = ? AND shown_at >= ?"
    )
    args: list[Any] = [user_id, cutoff]
    if conversation_id:
        sql += " AND conversation_id = ?"
        args.append(conversation_id)
    sql += " ORDER BY shown_at DESC LIMIT ?"
    args.append(max(1, int(limit)))
    rows = db.get_conn().execute(sql, tuple(args)).fetchall()
    return [dict(row) for row in rows]


def add_citations(message_id: str, items: Iterable[dict[str, Any]]) -> int:
    rows = [
        (message_id, it.get("tool") or "", it.get("title") or "", it.get("url") or "",
         it.get("kind") or "", _now())
        for it in items
        if it.get("url")
    ]
    if not rows:
        return 0
    with db.tx() as conn:
        conn.executemany(
            "INSERT INTO citations (message_id, tool, title, url, kind, fetched_at)"
            " VALUES (?,?,?,?,?,?)",
            rows,
        )
    return len(rows)


def list_citations(message_id: str) -> list[dict[str, Any]]:
    rows = db.get_conn().execute(
        "SELECT tool, title, url, kind FROM citations WHERE message_id = ? ORDER BY id",
        (message_id,),
    ).fetchall()
    return [dict(row) for row in rows]


# --------------------------------------------------------------------------- #
# 画像 / 记忆
# --------------------------------------------------------------------------- #


_PROFILE_FIELDS = (
    "home_city",
    "home_place",
    "home_kind",
    "home_lat",
    "home_lng",
    "current_place",
    "current_lat",
    "current_lng",
    "current_updated_at",
    "me_tip_dismissed",
    "wake_habit",
    "transport_pref",
    "budget_level",
    "companions",
    "diet",
)


def get_profile(user_id: str) -> dict[str, Any]:
    row = db.get_conn().execute(
        "SELECT * FROM profiles WHERE user_id = ?", (user_id,)
    ).fetchone()
    if not row:
        out = {field: None for field in _PROFILE_FIELDS}
        out["me_tip_dismissed"] = False
        return out
    out: dict[str, Any] = {}
    for field in _PROFILE_FIELDS:
        value = row[field]
        if field == "companions" and value:
            try:
                out[field] = json.loads(value)
                continue
            except (json.JSONDecodeError, ValueError):
                pass
        if field == "me_tip_dismissed":
            out[field] = bool(value)
            continue
        out[field] = value
    return out


def update_profile(user_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    fields = [f for f in _PROFILE_FIELDS if f in patch]
    if fields:
        sets = ", ".join(f"{f} = ?" for f in fields)
        args: list[Any] = []
        for f in fields:
            value = patch[f]
            if f == "companions" and not isinstance(value, str):
                value = json.dumps(value, ensure_ascii=False)
            args.append(value)
        args.extend([_now(), user_id])
        with db.tx() as conn:
            # **先补齐行**：注册出来的新用户还没有 profiles 记录，只 UPDATE 的话
            # 第一次保存永远静默失败（页面显示"已保存"，重进就没了）。
            conn.execute(
                "INSERT OR IGNORE INTO profiles (user_id, updated_at) VALUES (?, ?)",
                (user_id, _now()),
            )
            conn.execute(
                f"UPDATE profiles SET {sets}, updated_at = ? WHERE user_id = ?", args
            )
    return get_profile(user_id)


def list_memories(user_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    rows = db.get_conn().execute(
        "SELECT * FROM memories WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
        (user_id, int(limit)),
    ).fetchall()
    return [dict(row) for row in rows]


def add_memory(
    user_id: str, key: str, value: str, *, source: str = "user", confidence: float = 1.0
) -> dict[str, Any]:
    mid = new_id("mem")
    now = _now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO memories (id, user_id, key, value, source, confidence, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (mid, user_id, key.strip()[:40], value.strip()[:200], source,
             float(confidence), now),
        )
    return {
        "id": mid,
        "key": key,
        "value": value,
        "source": source,
        "confidence": confidence,
        "created_at": now,
    }


def delete_memory(user_id: str, memory_id: str) -> bool:
    with db.tx() as conn:
        cur = conn.execute(
            "DELETE FROM memories WHERE id = ? AND user_id = ?", (memory_id, user_id)
        )
    return cur.rowcount > 0


def clear_memories(user_id: str) -> int:
    """一键清空（契约 9「可删」）。返回删掉几条，方便前端给个反馈。"""
    with db.tx() as conn:
        cur = conn.execute("DELETE FROM memories WHERE user_id = ?", (user_id,))
    return cur.rowcount


# --------------------------------------------------------------------------- #
# 搜索
# --------------------------------------------------------------------------- #


def search_messages(
    user_id: str, query: str, *, limit: int = 20
) -> list[dict[str, Any]]:
    """全文检索。中文靠 trigram 子串匹配。

    **少于 3 个字符时 trigram 索引没有命中**（它按 3 字符切），此时退回 LIKE ——
    用户搜「西湖」只有两个字，不能因此搜不到。
    """
    q = (query or "").strip()
    if not q:
        return []

    if len(q) < 3:
        rows = db.get_conn().execute(
            "SELECT m.id, m.conversation_id, m.seq, m.content, m.role, m.created_at,"
            " c.title AS conversation_title"
            " FROM messages m JOIN conversations c ON c.id = m.conversation_id"
            " WHERE c.user_id = ? AND c.archived = 0 AND m.content LIKE ?"
            " ORDER BY m.created_at DESC LIMIT ?",
            (user_id, f"%{q}%", int(limit)),
        ).fetchall()
        return [
            {
                "message_id": row["id"],
                "conversation_id": row["conversation_id"],
                "conversation_title": row["conversation_title"],
                "seq": row["seq"],
                "role": row["role"],
                "snippet": _snippet(row["content"], q),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # FTS5 的查询串有语法（引号、NEAR、*）。用户输入一律当**短语**处理，
    # 内部双引号翻倍转义 —— 否则搜「"深圳"」会直接报 SQL 错误。
    phrase = '"' + q.replace('"', '""') + '"'
    rows = db.get_conn().execute(
        "SELECT m.id, m.conversation_id, m.seq, m.content, m.role, m.created_at,"
        " c.title AS conversation_title,"
        " snippet(messages_fts, 0, '[[', ']]', '…', 16) AS snip"
        " FROM messages_fts f"
        " JOIN messages m ON m.rowid = f.rowid"
        " JOIN conversations c ON c.id = m.conversation_id"
        " WHERE messages_fts MATCH ? AND c.user_id = ? AND c.archived = 0"
        " ORDER BY m.created_at DESC LIMIT ?",
        (phrase, user_id, int(limit)),
    ).fetchall()
    return [
        {
            "message_id": row["id"],
            "conversation_id": row["conversation_id"],
            "conversation_title": row["conversation_title"],
            "seq": row["seq"],
            "role": row["role"],
            "snippet": row["snip"] or _snippet(row["content"], q),
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def _snippet(text: str, query: str, *, width: int = 40) -> str:
    idx = (text or "").lower().find(query.lower())
    if idx < 0:
        return (text or "")[:width * 2]
    start = max(0, idx - width)
    end = min(len(text), idx + len(query) + width)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
