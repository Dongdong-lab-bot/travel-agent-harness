"""鉴权测试（契约 M7）。

守四条底线：
1. 不登录就 401；
2. 密码错和账号不存在返回**同一个**错误（不做账号探测）；
3. 退出后旧 Cookie 立刻失效；
4. A 拿不到 B 的任何资源（404，不是 403）。
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import auth, db, store
from app.config import AppConfig
from app.runs import manager

PASSWORD = "lotsof8chars"


@pytest.fixture
def cfg(tmp_path):
    cfg = replace(AppConfig(), db_path=tmp_path / "auth.db", dev_auto_login=False)
    db.init_db(cfg)
    yield cfg
    manager._runs.clear()
    db.reset_connections()


@pytest.fixture
def client(cfg, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    from app.api import create_app

    with TestClient(create_app(cfg)) as c:
        yield c


def _register(client, email="a@x.com", password=PASSWORD, nickname="小A"):
    return client.post(
        "/api/auth/register",
        json={"email": email, "password": password, "nickname": nickname},
    )


# --------------------------------------------------------------------------- #
# 注册
# --------------------------------------------------------------------------- #


def test_register_sets_cookie_and_returns_user(client):
    res = _register(client)
    assert res.status_code == 200
    body = res.json()
    assert body["user"]["email"] == "a@x.com"
    assert auth.COOKIE_NAME in res.cookies

    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == "a@x.com"


def test_register_rejects_duplicate_email(client):
    _register(client)
    again = _register(client, nickname="另一个人")
    assert again.status_code == 409
    assert again.json()["error"] == "email_taken"


def test_register_rejects_weak_password(client):
    res = _register(client, password="123")
    assert res.status_code == 400
    assert res.json()["error"] == "weak_password"


def test_register_rejects_bad_email(client):
    res = _register(client, email="not-an-email")
    assert res.status_code == 400
    assert res.json()["error"] == "bad_email"


def test_register_normalizes_email_case(client):
    _register(client, email="MiXeD@X.com")
    res = client.post(
        "/api/auth/login", json={"email": "mixed@x.com", "password": PASSWORD}
    )
    assert res.status_code == 200


# --------------------------------------------------------------------------- #
# 登录 / 退出
# --------------------------------------------------------------------------- #


def test_login_with_wrong_password_and_unknown_email_look_the_same(client):
    _register(client)
    wrong = client.post("/api/auth/login", json={"email": "a@x.com", "password": "nope1234"})
    missing = client.post("/api/auth/login", json={"email": "ghost@x.com", "password": "nope1234"})
    assert wrong.status_code == missing.status_code == 401
    assert wrong.json()["error"] == missing.json()["error"]


def test_login_succeeds_with_correct_password(client):
    _register(client)
    client.post("/api/auth/logout")
    res = client.post("/api/auth/login", json={"email": "a@x.com", "password": PASSWORD})
    assert res.status_code == 200
    assert client.get("/api/auth/me").status_code == 200


def test_logout_kills_the_old_cookie(client):
    res = _register(client)
    token = res.cookies.get(auth.COOKIE_NAME)
    assert token

    client.post("/api/auth/logout")
    # 模拟"旧 Cookie 还留在别的标签页/设备上"（用 header 显式带上，避免依赖 cookie jar）
    stale = client.get(
        "/api/auth/me", headers={"cookie": f"{auth.COOKIE_NAME}={token}"}
    )
    assert stale.status_code == 401


def test_requests_without_cookie_are_401(client):
    assert client.get("/api/conversations").status_code == 401
    assert client.get("/api/state").status_code == 401
    assert client.get("/api/home").status_code == 401
    # 折线代理也不能匿名用：它烧的是我们自己的地图配额
    assert (
        client.get("/api/route_path?mode=driving&from=30.65,104.06&to=30.64,104.08").status_code
        == 401
    )
    # 地名解析同理（还是同一个地图配额）
    assert client.get("/api/city_center?name=%E6%B7%B1%E5%9C%B3").status_code == 401
    # 公交几何一样烧配额
    assert (
        client.get("/api/transit_path?from=30.65,104.06&to=30.64,104.08").status_code == 401
    )
    # 跨城要打 12306，是最贵的一条，更不能匿名
    assert (
        client.get("/api/intercity?from=22.54,113.97&to=39.92,116.40&mode=rail").status_code
        == 401
    )


# --------------------------------------------------------------------------- #
# 隔离
# --------------------------------------------------------------------------- #


def test_user_cannot_read_another_users_conversation(client):
    _register(client, email="a@x.com", nickname="A")
    conv = client.post("/api/conversations", json={"title": "A 的行程"}).json()

    client.post("/api/auth/logout")
    _register(client, email="b@x.com", nickname="B")

    assert client.get(f"/api/conversations/{conv['id']}").status_code == 404
    assert client.patch(
        f"/api/conversations/{conv['id']}", json={"title": "偷改"}
    ).status_code == 404
    assert client.delete(f"/api/conversations/{conv['id']}").status_code == 404
    assert client.get("/api/conversations").json()["items"] == []


def test_new_user_can_save_profile(client):
    """注册出来的用户还没有 profiles 行 —— 第一次保存不能静默失败。"""
    _register(client)
    res = client.patch("/api/me/profile", json={"home_city": "成都"})
    assert res.status_code == 200
    assert client.get("/api/me/profile").json()["home_city"] == "成都"


# --------------------------------------------------------------------------- #
# 底层
# --------------------------------------------------------------------------- #


def test_password_hash_is_not_reversible(cfg):
    hashed = auth.hash_password(PASSWORD)
    assert PASSWORD not in hashed
    assert auth.verify_password(PASSWORD, hashed)
    assert not auth.verify_password(PASSWORD + "x", hashed)


def test_expired_session_is_rejected(cfg):
    user, token = auth.register("c@x.com", PASSWORD, "")
    with db.tx() as conn:
        conn.execute(
            "UPDATE auth_sessions SET expires_at = 0 WHERE user_id = ?", (user["id"],)
        )
    assert auth.resolve(token) is None


def test_resolve_rejects_disabled_user(cfg):
    user, token = auth.register("d@x.com", PASSWORD, "")
    with db.tx() as conn:
        conn.execute("UPDATE users SET status = 'disabled' WHERE id = ?", (user["id"],))
    assert auth.resolve(token) is None


def test_logout_everywhere_clears_all_sessions(cfg):
    user, first = auth.register("e@x.com", PASSWORD, "")
    second = auth.create_session(user["id"])
    assert auth.resolve(first) and auth.resolve(second)
    assert auth.logout_everywhere(user["id"]) == 2
    assert auth.resolve(first) is None
