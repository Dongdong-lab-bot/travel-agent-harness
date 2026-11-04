"""会话持久化 —— 让对话跨进程活下来。

两个文件，一个会话：

| 文件 | 内容 |
|---|---|
| ``sessions/{id}.json`` | 元信息 + 完整 messages（格式与 API 请求体**完全一致**） |
| ``sessions/{id}.events.jsonl`` | 每行一个 Event（由 ``events.TraceLogger`` 写） |

为什么 messages 要存成"和 API 一样"而不是自定义格式？因为验收要求
"能完整输出 messages 与每次 Tool Call" —— 存成 API 格式就意味着这份文件
可以**直接粘贴到任意 OpenAI 兼容工具复现**，是最强的自证清白。

反序列化时最容易踩的坑：``tool_calls``。如果只还原 content 而丢掉
tool_calls，恢复后的对话里就会出现"孤儿 tool 消息"（有 tool_call_id 却找不到
对应的 assistant 调用），下一次请求直接 400。所以这里逐字段还原。
"""

from __future__ import annotations

import json
import os
import random
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from agent_harness.models import Message, ToolCall

__all__ = ["SessionStore", "SessionError", "SessionMeta", "DEFAULT_SESSIONS_DIR"]

DEFAULT_SESSIONS_DIR = "sessions"

#: 会话文件格式版本；将来结构变了靠它做迁移
SCHEMA_VERSION = 1

_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyz"

#: 随机后缀的位数。
#:
#: **为什么是 6 而不是 4**：后缀只负责"同一秒内不撞号"，而它和秒级时间戳一起
#: 构成整个 ID 空间。实测在 4 位（36^4 ≈ 168 万）下，连续生成 200 个 ID
#: 有约 **1.2%** 的概率撞号 —— 换算成"平均每 85 次跑测就红一次"，
#: 是个典型的**偶发失败**（真实发生过：验收脚本跑着跑着 `test_session.py`
#: 报 `assert 199 == 200`）。6 位把空间放大到 **36^6 ≈ 21.8 亿**，
#: 同样 200 次采样下撞号概率降到约 **1e-5**，实际使用中不会遇到。
_SUFFIX_LEN = 6


class SessionError(Exception):
    """会话读写失败（文件缺失、内容损坏等）。"""


@dataclass
class SessionMeta:
    """``sessions/{id}.json`` 里除 messages 之外的部分。"""

    session_id: str
    created_at: float
    updated_at: float
    model: str = ""
    turns: int = 0
    n_messages: int = 0
    n_tool_calls: int = 0
    schema_version: int = SCHEMA_VERSION
    extra: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        out = {
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "model": self.model,
            "turns": self.turns,
            "n_messages": self.n_messages,
            "n_tool_calls": self.n_tool_calls,
        }
        out.update(self.extra)
        return out


def new_session_id(now: Optional[float] = None) -> str:
    """生成会话 ID：``20261013-113355-ab12xy``（时间可排序 + 随机后缀去重）。"""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    suffix = "".join(random.choice(_ALPHABET) for _ in range(_SUFFIX_LEN))
    return f"{stamp}-{suffix}"


def _message_to_dict(message: Message) -> dict:
    """直接用 ``Message.to_dict()`` —— 它就是 API 格式，不要再转一道。"""
    return message.to_dict()


def _message_from_dict(obj: dict) -> Message:
    """把存盘的 dict 还原成 ``Message``。

    注意 ``tool_calls``：``arguments`` 必须保持**原样字符串**（铁律 1），
    所以这里直接取值、绝不做 json.loads / json.dumps。
    """
    role = obj.get("role") or ""
    raw_calls = obj.get("tool_calls")
    tool_calls: Optional[list[ToolCall]] = None
    if raw_calls:
        tool_calls = []
        for item in raw_calls:
            fn = (item or {}).get("function") or {}
            args = fn.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args if args is not None else {}, ensure_ascii=False)
            tool_calls.append(
                ToolCall(
                    id=(item or {}).get("id") or "",
                    name=fn.get("name") or "",
                    arguments=args,
                    type=(item or {}).get("type") or "function",
                )
            )
    return Message(
        role=role,
        content=obj.get("content"),
        tool_calls=tool_calls,
        tool_call_id=obj.get("tool_call_id"),
    )


class SessionStore:
    """管理 ``sessions/`` 目录的读写。

    >>> store = SessionStore()
    >>> sid = store.save(harness.messages, model=config.model, turns=1)
    >>> store.load(sid)          # doctest: +SKIP
    """

    def __init__(self, root: str | os.PathLike[str] = DEFAULT_SESSIONS_DIR) -> None:
        self.root = Path(root)

    # ---------- 路径 ----------

    def path_of(self, session_id: str) -> Path:
        return self.root / f"{session_id}.json"

    def events_path_of(self, session_id: str) -> Path:
        return self.root / f"{session_id}.events.jsonl"

    # ---------- 写 ----------

    def save(
        self,
        session_id: str,
        messages: list[Message],
        *,
        model: str = "",
        turns: int = 0,
        events: Optional[list[Any]] = None,
        extra: Optional[dict] = None,
    ) -> str:
        """落盘一份会话，返回 session_id。

        ``events`` 若给了，会一并写成 ``{id}.events.jsonl``（覆盖式，用于
        "本轮结束后一次性落盘"的场景）；实时增量写盘由 ``TraceLogger`` 负责。
        """
        if not session_id:
            session_id = new_session_id()

        self.root.mkdir(parents=True, exist_ok=True)
        now = time.time()

        n_tool_calls = sum(len(m.tool_calls or []) for m in messages)
        meta = SessionMeta(
            session_id=session_id,
            created_at=now,
            updated_at=now,
            model=model,
            turns=turns,
            n_messages=len(messages),
            n_tool_calls=n_tool_calls,
            extra=dict(extra or {}),
        )

        payload = meta.to_dict()
        payload["messages"] = [_message_to_dict(m) for m in messages]

        tmp = self.path_of(session_id).with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path_of(session_id))  # 原子替换，避免半个文件

        if events is not None:
            lines = []
            for event in events:
                if hasattr(event, "to_json"):
                    lines.append(event.to_json())
                else:
                    lines.append(json.dumps(event, ensure_ascii=False))
            with open(self.events_path_of(session_id), "w", encoding="utf-8") as fh:
                for line in lines:
                    fh.write(line + "\n")

        return session_id

    # ---------- 读 ----------

    def exists(self, session_id: str) -> bool:
        return self.path_of(session_id).exists()

    def load(self, session_id: str) -> tuple[SessionMeta, list[Message]]:
        """读回 ``(元信息, messages)``；文件不存在或损坏时抛 ``SessionError``。"""
        path = self.path_of(session_id)
        if not path.exists():
            raise SessionError(
                f"找不到会话 {session_id!r}（{path}）。用 /sessions 查看已有会话。"
            )

        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (json.JSONDecodeError, ValueError) as exc:
            raise SessionError(f"会话文件损坏，无法解析：{path}（{exc}）") from exc

        if not isinstance(data, dict) or "messages" not in data:
            raise SessionError(f"会话文件结构不正确（缺少 messages）：{path}")

        messages = [_message_from_dict(m) for m in data.get("messages") or []]
        meta = SessionMeta(
            session_id=data.get("session_id") or session_id,
            created_at=float(data.get("created_at") or 0.0),
            updated_at=float(data.get("updated_at") or 0.0),
            model=data.get("model") or "",
            turns=int(data.get("turns") or 0),
            n_messages=int(data.get("n_messages") or len(messages)),
            n_tool_calls=int(data.get("n_tool_calls") or 0),
            schema_version=int(data.get("schema_version") or SCHEMA_VERSION),
        )
        return meta, messages

    def load_messages(self, session_id: str) -> list[Message]:
        """只要 messages。"""
        return self.load(session_id)[1]

    def list_sessions(self) -> list[SessionMeta]:
        """列出全部会话，按更新时间倒序（最近的排最前）。"""
        if not self.root.exists():
            return []

        out: list[SessionMeta] = []
        for path in self.root.glob("*.json"):
            try:
                meta, _ = self.load(path.stem)
            except SessionError:
                continue  # 坏文件跳过，不让它挡住列表
            out.append(meta)
        out.sort(key=lambda m: m.updated_at, reverse=True)
        return out

    def delete(self, session_id: str) -> bool:
        """删除会话的两个文件；返回是否删掉了主文件。"""
        removed = False
        for path in (self.path_of(session_id), self.events_path_of(session_id)):
            if path.exists():
                try:
                    path.unlink()
                    removed = removed or path == self.path_of(session_id)
                except OSError:
                    pass
        return removed

    def latest_id(self) -> Optional[str]:
        """最近一次更新的会话 ID；没有任何会话时返回 ``None``。"""
        sessions = self.list_sessions()
        return sessions[0].session_id if sessions else None
