"""登录 / 注册 / 会话 Cookie（契约 M7）。

**为什么是服务端 session 而不是 JWT**（契约 D-3 已拍板）：SSE 用的是
``EventSource``，它**不能带自定义 header**，JWT 只能塞进 query/URL —— 那会
被日志、Referer、截图一路带走。HttpOnly Cookie 由浏览器自动带上，SSE 也照带。

**库里只存哈希**：``auth_sessions.token_hash = sha256(token)``。数据库被看到
（备份、日志、误提交）时，里面没有可以直接用的凭据。
"""

from __future__ import annotations

import hashlib
import re
import secrets
from typing import Any

import bcrypt

from app import db, store

__all__ = [
    "COOKIE_NAME",
    "SESSION_TTL",
    "hash_password",
    "verify_password",
    "register",
    "login",
    "resolve",
    "logout",
    "AuthError",
]

#: Cookie 名。不用 __Host- 前缀：本地跑在 http://127.0.0.1 上，前缀要求 Secure。
COOKIE_NAME = "lx_sid"

#: 30 天。本地演示产品，别让用户三天两头重新登录。
SESSION_TTL = 30 * 24 * 3600

#: bcrypt 只看前 72 字节，更长的部分会被静默截断 —— 显式截断以免两个不同的
#: 长密码被判定为同一个。
_BCRYPT_MAX = 72

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

MIN_PASSWORD = 8


class AuthError(Exception):
    """带机器码的认证错误。``code`` 会被直接写进响应。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --------------------------------------------------------------------------- #
# 密码
# --------------------------------------------------------------------------- #


def hash_password(password: str) -> str:
    raw = (password or "").encode("utf-8")[:_BCRYPT_MAX]
    return bcrypt.hashpw(raw, bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, stored: str) -> bool:
    if not stored:
        return False
    raw = (password or "").encode("utf-8")[:_BCRYPT_MAX]
    try:
        return bcrypt.checkpw(raw, stored.encode("ascii"))
    except (ValueError, TypeError):
        # 哈希格式坏了（历史脏数据）不能把登录接口打成 500
        return False


# --------------------------------------------------------------------------- #
# 会话
# --------------------------------------------------------------------------- #


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(
    user_id: str, *, ua: str = "", ip: str = "", ttl: int = SESSION_TTL
) -> str:
    """建一条会话并返回**明文 token**（只在这一刻存在，库里只有哈希）。"""
    token = secrets.token_urlsafe(32)
    now = store._now()
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO auth_sessions (token_hash, user_id, created_at, expires_at,"
            " last_seen, ua, ip) VALUES (?,?,?,?,?,?,?)",
            (_token_hash(token), user_id, now, now + ttl, now, ua[:200], ip[:64]),
        )
    return token


def resolve(token: str) -> dict[str, Any] | None:
    """token → 用户。过期会被顺手清掉（不靠定时任务）。"""
    if not token:
        return None
    th = _token_hash(token)
    conn = db.get_conn()
    row = conn.execute(
        "SELECT s.token_hash, s.expires_at, u.id, u.email, u.nickname, u.avatar, u.status"
        " FROM auth_sessions s JOIN users u ON u.id = s.user_id"
        " WHERE s.token_hash = ?",
        (th,),
    ).fetchone()
    if not row:
        return None
    if float(row["expires_at"]) <= store._now():
        with db.tx() as tx:
            tx.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (th,))
        return None
    if row["status"] != "active":
        return None
    with db.tx() as tx:
        tx.execute("UPDATE auth_sessions SET last_seen = ? WHERE token_hash = ?",
                   (store._now(), th))
    return {
        "id": row["id"],
        "email": row["email"],
        "nickname": row["nickname"],
        "avatar": row["avatar"],
    }


def logout(token: str) -> bool:
    if not token:
        return False
    with db.tx() as conn:
        cur = conn.execute(
            "DELETE FROM auth_sessions WHERE token_hash = ?", (_token_hash(token),)
        )
    return cur.rowcount > 0


def logout_everywhere(user_id: str) -> int:
    """改密码 / 发现泄露时用：把这个人的所有会话一次清掉。"""
    with db.tx() as conn:
        cur = conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
    return cur.rowcount


# --------------------------------------------------------------------------- #
# 注册 / 登录
# --------------------------------------------------------------------------- #


def _clean_email(email: str) -> str:
    value = (email or "").strip().lower()
    if not _EMAIL_RE.match(value):
        raise AuthError("bad_email", "邮箱格式不太对，检查一下呀", 400)
    if len(value) > 120:
        raise AuthError("bad_email", "邮箱太长啦", 400)
    return value


def register(
    email: str, password: str, nickname: str = ""
) -> tuple[dict[str, Any], str]:
    """返回 ``(user, token)``。重复邮箱给 409 而不是 400 —— 前端要区分。"""
    email = _clean_email(email)
    if len(password or "") < MIN_PASSWORD:
        raise AuthError(
            "weak_password", f"密码至少 {MIN_PASSWORD} 位，别太好猜呀", 400
        )

    existing = db.get_conn().execute(
        "SELECT id FROM users WHERE email = ?", (email,)
    ).fetchone()
    if existing:
        raise AuthError("email_taken", "这个邮箱已经注册过了，直接登录吧", 409)

    now = store._now()
    uid = store.new_id("u")
    nick = (nickname or "").strip()[:40] or email.split("@")[0][:40]
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO users (id, email, password_hash, nickname, status, created_at,"
            " last_login_at) VALUES (?,?,?,?, 'active', ?, ?)",
            (uid, email, hash_password(password), nick, now, now),
        )
    user = {"id": uid, "email": email, "nickname": nick, "avatar": None}
    return user, create_session(uid)


def login(email: str, password: str) -> tuple[dict[str, Any], str]:
    """邮箱不存在与密码错**返回同一个错误**：不然就成了账号探测接口。"""
    email = (email or "").strip().lower()
    row = db.get_conn().execute(
        "SELECT id, email, nickname, avatar, password_hash, status FROM users WHERE email = ?",
        (email,),
    ).fetchone()
    if not row or not verify_password(password, row["password_hash"]):
        raise AuthError("invalid_credentials", "邮箱或密码不对呀", 401)
    if row["status"] != "active":
        raise AuthError("disabled", "这个账号被停用了，联系一下管理员", 403)

    now = store._now()
    with db.tx() as conn:
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now, row["id"]))
    user = {
        "id": row["id"],
        "email": row["email"],
        "nickname": row["nickname"],
        "avatar": row["avatar"],
    }
    return user, create_session(row["id"])
