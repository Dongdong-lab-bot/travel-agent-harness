"""静态资源缓存策略（2026-12-15）。

背景：线上到香港线路 RTT ~400ms 且丢包，每次刷新还要为 7 个 js/css 逐一向
后端验证、景点图也没有长缓存，点开一个页面就要耗好几轮 RTT。策略是：

- 带**当前**版本号的 js/css（``index.html`` 里的 ``?v=__VER__``）→ 一年 immutable；
- 不带 ``?v=`` 或带**旧**版本号 → 仍 ``no-cache``（旧外壳引用的旧地址不能被固化）；
- ``index.html`` 外壳 → 每次 200 新内容（它里面才有新的 ?v=）；
- ``/assets/*``（景点图）→ 30 天长缓存；
- ``/brand/*``（用户会覆盖文件换 logo）→ 保持 ``no-cache``。
"""

from __future__ import annotations

import os
import re
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from app import db
from app.config import AppConfig
from app.runs import manager


@pytest.fixture
def web_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    web = tmp_path / "webapp"
    (web / "brand").mkdir(parents=True)
    (web / "assets" / "spots").mkdir(parents=True)
    (web / "index.html").write_text(
        '<!doctype html><link rel="stylesheet" href="/style.css?v=__VER__">'
        '<script src="/tabs.js?v=__VER__"></script>',
        encoding="utf-8",
    )
    (web / "tabs.js").write_text("// tabs", encoding="utf-8")
    (web / "style.css").write_text("/* css */", encoding="utf-8")
    (web / "brand" / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
    (web / "assets" / "spots" / "abc.jpg").write_bytes(b"\xff\xd8\xff\xe0fake")

    cfg = replace(
        AppConfig(),
        db_path=tmp_path / "cache.db",
        dev_auto_login=True,
        webapp_dir=web,
    )
    db.init_db(cfg)
    from app.api import create_app

    with TestClient(create_app(cfg)) as client:
        yield client, web

    manager._runs.clear()
    db.reset_connections()


def _version(client) -> str:
    html = client.get("/").text
    m = re.search(r"/tabs\.js\?v=(\d+)", html)
    assert m, "外壳里必须带版本号"
    return m.group(1)


def test_current_version_is_immutable(web_env):
    client, _ = web_env
    ver = _version(client)
    for path in (f"/tabs.js?v={ver}", f"/style.css?v={ver}"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert "immutable" in resp.headers["cache-control"], path
        assert "max-age=31536000" in resp.headers["cache-control"], path


def test_unversioned_or_stale_url_is_still_revalidated(web_env):
    """旧外壳引用旧地址时必须能拿到当前内容，不能被 immutable 固化。"""
    client, _ = web_env
    for path in ("/tabs.js", "/tabs.js?v=1", "/style.css?v=999"):
        resp = client.get(path)
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == "no-cache", path


def test_shell_is_never_cached(web_env):
    client, _ = web_env
    resp = client.get("/")
    assert resp.headers["cache-control"] == "no-cache"
    assert "__VER__" not in resp.text


def test_assets_get_long_cache(web_env):
    client, _ = web_env
    resp = client.get("/assets/spots/abc.jpg")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "public, max-age=2592000"


def test_brand_logo_stays_revalidated(web_env):
    """logo 是用户覆盖文件换的，不能给长缓存。"""
    client, _ = web_env
    resp = client.get("/brand/logo.png")
    assert resp.status_code == 200
    assert resp.headers["cache-control"] == "no-cache"


def test_editing_a_frontend_file_changes_the_version(web_env):
    """改了 js/css，mtime 变 → 外壳里的 ?v= 变 → 旧缓存自然失效。"""
    client, web = web_env
    v1 = _version(client)
    future = int(os.stat(web / "style.css").st_mtime) + 10
    os.utime(web / "style.css", (future, future))

    v2 = _version(client)
    assert v2 != v1
    # 旧版本号的 URL 立刻退回 no-cache（不会再被浏览器当作 immutable）
    stale = client.get(f"/style.css?v={v1}")
    assert stale.headers["cache-control"] == "no-cache"
    fresh = client.get(f"/style.css?v={v2}")
    assert "immutable" in fresh.headers["cache-control"]
