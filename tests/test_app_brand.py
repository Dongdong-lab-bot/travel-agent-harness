"""品牌 logo 的接口行为。

守两件事：

1. **用户放的文件优先于兜底图**。顺序写错的话，你放了 ``logo.png`` 却还是显示
   兜底那张，页面看着"没生效"，实际是候选顺序的问题。
2. **不鉴权**。登录页也要显示 logo，加 ``user_id`` 依赖会让未登录用户拿到 401，
   页面上就是一张破图。
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import db
from app.config import AppConfig
from app.runs import manager


@pytest.fixture
def brand_env(tmp_path, monkeypatch):
    """把 ``webapp_dir`` 指到临时目录，避免测试往真实的 ``webapp/brand`` 里写文件。"""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    web = tmp_path / "webapp"
    (web / "brand").mkdir(parents=True)
    (web / "index.html").write_text("<!doctype html><title>t</title>", encoding="utf-8")

    def make(dev_auto_login: bool = True) -> TestClient:
        cfg = replace(
            AppConfig(),
            db_path=tmp_path / "brand.db",
            dev_auto_login=dev_auto_login,
            webapp_dir=web,
        )
        db.init_db(cfg)
        from app.api import create_app

        return TestClient(create_app(cfg))

    started: list[TestClient] = []

    def factory(dev_auto_login: bool = True) -> TestClient:
        client = make(dev_auto_login)
        client.__enter__()
        started.append(client)
        return client

    yield factory, web / "brand"

    for client in started:
        client.__exit__(None, None, None)
    manager._runs.clear()
    db.reset_connections()


def test_empty_brand_dir_returns_none(brand_env):
    """一张图都没有时返回 null，前端保留原来的圆点，不出现破图。"""
    client = brand_env[0]()
    body = client.get("/api/brand").json()
    assert body == {"logo": None, "custom": False}


def test_default_logo_is_marked_as_not_custom(brand_env):
    """兜底图存在但 ``custom=False``：前端将来可以据此决定要不要显示"换 logo"入口。"""
    client, brand_dir = brand_env[0](), brand_env[1]
    (brand_dir / "logo-default.svg").write_text("<svg/>", encoding="utf-8")

    body = client.get("/api/brand").json()
    assert body["logo"] == "/brand/logo-default.svg"
    assert body["custom"] is False


def test_user_png_wins_over_default(brand_env):
    """放了自己的 png，就必须用它 —— 这是最容易写反的一处。"""
    client, brand_dir = brand_env[0](), brand_env[1]
    (brand_dir / "logo-default.svg").write_text("<svg/>", encoding="utf-8")
    (brand_dir / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    body = client.get("/api/brand").json()
    assert body["logo"] == "/brand/logo.png"
    assert body["custom"] is True


def test_logo_file_is_actually_served(brand_env):
    """接口给的地址要真能取到图 —— 否则前端拿到正确 URL 也是一张破图。"""
    client, brand_dir = brand_env[0](), brand_env[1]
    (brand_dir / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    res = client.get("/brand/logo.png")
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("image/png")


def test_brand_api_works_without_login(brand_env):
    """登录页也要显示 logo。带鉴权依赖的话这里会是 401。"""
    client = brand_env[0](dev_auto_login=False)
    res = client.get("/api/brand")
    assert res.status_code == 200
    # 顺手确认：这个实例确实处在"要登录"的状态
    assert client.get("/api/state").status_code == 401


def test_real_project_has_fallback_logo():
    """仓库里那张兜底图别被误删 —— 删了之后新克隆的仓库首页就只剩圆点。"""
    from app.config import ROOT

    assert (ROOT / "webapp" / "brand" / "logo-default.svg").is_file()
