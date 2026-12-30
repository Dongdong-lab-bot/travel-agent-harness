"""HTTP API（FastAPI）。

分工：``api.py`` 只管"取参数、判权限、拼响应"，业务都在 ``store`` / ``runs``。

三条约定（对应契约第 4 节）：
1. 除认证类接口外全部要登录；开发期由 ``DEV_AUTO_LOGIN`` 直接视为 demo 用户（D-5）；
2. 他人的资源一律 404，不返回 403（403 会泄露"这个 id 存在"）；
3. 错误统一 ``{"error": 机器码, "message": 中文}``。
"""

from __future__ import annotations

import asyncio
import logging
import ipaddress
import json
import mimetypes
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    StreamingResponse,
)
from pydantic import BaseModel, Field

from app import auth
from app import home as app_home
from app import intercity as app_intercity
from app import mapview
from app import project as app_project
from app import store
from app.config import AppConfig, ROOT
from app.runs import Busy, manager
from agent_harness import photo_refs as photo_refs_guard

# 几何旁路要接到工具层：``plan_route`` 把"这次响应里的折线"交给我们落库，
# 返回值只带一个 ``geometry_key``（见 ``map.plan_route``）。**只依赖这一个模块**，
# 不把整个 harness 拉进来。
from agent_harness.tools import map as tool_map

__all__ = ["create_app"]

#: 聚合接口 ``/opening`` 里"最新一批路线"最多带几条、图片产物最多带几条。
#: 必须与前端 ``tabs.js`` 的 ``MAX_ROUTE_ARTS`` / 图片上限（12）一致 ——
#: 前端拿到 pre-fetched 数据后不再截断，服务端多给或少给都会和旧路径不一致。
_OPENING_MAX_ROUTE_ARTS = 12
_OPENING_MAX_PHOTOS = 12

#: FastAPI/Starlette 的同步依赖（鉴权）与静态文件读取都跑在 AnyIO 默认线程池里，
#: 默认 40 个线程。线上容器 pids_limit=256（浏览器一开就占掉几十上百个线程）时，
#: 并发一高线程池就把额度吃光，连静态 js 都 500（2026-12-21 实测
#: ``RuntimeError: can't start new thread``）。压到 12：请求排队等线程，
#: 而不是把容器线程额度顶满。
_THREADPOOL_TOKENS = 12


def _sanitize_history_for_display(messages: list[dict[str, Any]]) -> None:
    """旧消息展示兜底：删掉历史 assistant 正文里指向不存在本地图的 markdown。

    2026-12-17 修复前写入数据库的假图链不会有对应文件；这里只在**读取展示**时
    清理，不改库里的原文。新消息已由 harness / runs 在落库前拦住，本函数幂等。
    """
    for item in messages:
        if item.get("role") != "assistant":
            continue
        content = item.get("content")
        if not isinstance(content, str):
            continue
        cleaned, removed = photo_refs_guard.strip_invalid_local_photos(content)
        if removed:
            item["content"] = cleaned


def _settle_orphan_running(messages: list[dict[str, Any]], running: bool) -> None:
    """展示层兜底：内存里没有在跑的 run，却还标着 ``running`` 的消息按中断展示。

    正常情况启动时 ``store.close_stale_running_messages`` 已把上次进程留下的孤儿
    收成 error；这里再兜一层（收尾写库失败等极端情况），只改本次响应的副本、
    不写库，免得前端看到 ``status='running'`` 却永远等不到 ``message_done``
    —— 页面就一直是「正在想一想」的转圈（2026-12-21 线上事故遗留）。
    """
    if running:
        return
    for item in messages:
        if item.get("role") == "assistant" and item.get("status") == "running":
            item["status"] = "error"


# --------------------------------------------------------------------------- #
# 入参模型
# --------------------------------------------------------------------------- #


class CreateConversation(BaseModel):
    title: str = ""
    city: str | None = None


class RegisterBody(BaseModel):
    email: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=1, max_length=200)
    nickname: str = Field("", max_length=40)


class LoginBody(BaseModel):
    email: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=1, max_length=200)


class AskLocation(BaseModel):
    """用户点「更新当前位置」时随消息带上来的浏览器定位（GCJ-02）。

    是可选的：不点按钮就不带，后端完全按旧行为处理。坐标范围在模型层校验，
    越界直接 422 —— 别让一条脏数据流到逆地理和提示词里。
    """

    lat: float = Field(ge=-90.0, le=90.0)
    lng: float = Field(ge=-180.0, le=180.0)
    #: 定位精度（米）。0 表示前端不知道；浏览器给的半径，只用来让模型说"大约"。
    accuracy: float = Field(0.0, ge=0.0, le=100000.0)


class AskBody(BaseModel):
    text: str = Field(min_length=1, max_length=4000)
    #: 可选：本轮附带的当前位置。拼进发给模型的那句话，同时更新画像的「当前位置」。
    location: AskLocation | None = None


class RenameBody(BaseModel):
    title: str = Field(min_length=1, max_length=60)


class ReplanBody(BaseModel):
    """老路线卡片的「重新规划」（P9 第二步）。

    地点名是主料（卡片上写的就是地名），``origin_point`` / ``destination_point``
    是兜底：会话与画像都不知道城市时，按地名做地理编码会被腾讯以
    "缺少城市名称"（status=348）拒掉，而坐标不需要城市。
    """

    origin: str = Field(min_length=1, max_length=80)
    destination: str = Field(min_length=1, max_length=80)
    mode: str = Field("transit", max_length=20)
    origin_point: str = Field("", max_length=40)
    destination_point: str = Field("", max_length=40)


class ProfilePatch(BaseModel):
    home_city: str | None = Field(default=None, max_length=40)
    home_place: str | None = Field(default=None, max_length=120)
    home_kind: Literal["", "home", "school", "work", "other"] | None = None
    home_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    home_lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    current_place: str | None = Field(default=None, max_length=120)
    current_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    current_lng: float | None = Field(default=None, ge=-180.0, le=180.0)
    current_updated_at: float | None = None
    me_tip_dismissed: bool | None = None
    wake_habit: str | None = None
    transport_pref: str | None = None
    budget_level: str | None = None
    companions: dict | None = None
    diet: str | None = None


class MemoryBody(BaseModel):
    key: str = Field(min_length=1, max_length=40)
    value: str = Field(min_length=1, max_length=200)


class PlanBody(BaseModel):
    """表单直出规划（契约 4.5）：参数拼成一句话交给同一个 Agent，不另写算法。"""

    city: str = Field(min_length=1, max_length=40)
    days: int = Field(2, ge=1, le=15)
    people: int = Field(2, ge=1, le=30)
    budget_level: str | None = None
    transport: str | None = None
    must_go: list[str] = Field(default_factory=list)


# --------------------------------------------------------------------------- #
# 应用
# --------------------------------------------------------------------------- #


def _client_ip(request: Request) -> str:
    """取客户端公网 IP；**内网/本机地址返回空串**。

    空串是有意义的信号，不是失败：腾讯的 IP 定位在不带 ``ip`` 参数时按
    "请求来源 IP"定位。本机开发（浏览器与后端同机）拿到的是 ``127.0.0.1``，
    传过去只会得到"未知"；空着反而能拿到本机出口地址 —— 校园网、家用 NAT
    后面的真实公网 IP。

    部署在反向代理后面时，取 ``X-Forwarded-For`` 的第一段（最靠近客户端的那一跳）。
    只接受能解析成公网地址的值，其余（``unknown``、内网段）一并归为空串。
    """
    raw = ""
    forwarded = request.headers.get("x-forwarded-for") or ""
    if forwarded:
        raw = forwarded.split(",")[0].strip()
    if not raw:
        raw = (request.client.host if request.client else "") or ""

    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return ""
    # 用 ``is_global`` 而不是逐个 ``is_private`` 判：它一次性覆盖回环、内网、
    # 链路本地、保留段，以及运营商级 NAT（100.64/10）—— 这些地址传给腾讯
    # 都只会得到"未知"，不如空着让它按出口 IP 定位。
    if not ip.is_global:
        return ""
    return str(ip)


def _store_route_geometry(
    *, key: str, kind: str, mode: str, origin: str, destination: str, payload: Any
) -> bool:
    """``plan_route`` 的几何旁路：原样落库。

    返回 ``False`` 时工具侧就不给 ``geometry_key``，前端退回"按起终点现取"——
    也就是回退到 2026-12-07 之前的行为，功能不缺，只是可能不同源。
    所以这里**绝不能抛**：存不下几何是缓存问题，不是算路线失败。
    """
    try:
        return store.geometry_put(
            key,
            kind=kind,
            mode=mode,
            origin=origin,
            destination=destination,
            payload=payload,
        )
    except Exception:  # noqa: BLE001 —— 见 docstring
        return False


async def _reap_zombies_forever() -> None:
    """容器里 PID 1 是 Python：收掉没人 wait 的僵尸进程。

    Playwright 的 node 驱动 / chrome-headless、入口脚本拉起的 Xvfb 退出后，
    若父进程已不在，会被 reparent 到 PID 1；Python 默认不会给它们收尸，
    于是以 ``Z`` 状态永久占着容器 pids_limit 名额（2026-12-21 线上 31 个
    僵尸 + 16 个泄漏的 node 驱动把 256 顶满）。只在 PID 1 时启用，
    本地开发/测试进程不参与，免得抢收 subprocess 的退出状态。
    """
    if os.name != "posix" or os.getpid() != 1:
        return
    while True:
        try:
            while True:
                pid, _status = os.waitpid(-1, os.WNOHANG)
                if pid == 0:
                    break
        except ChildProcessError:
            pass  # 当前没有可收的子进程
        except Exception:  # noqa: BLE001 —— 收尸失败不能拖垮服务
            pass
        await asyncio.sleep(30)


def create_app(config: AppConfig | None = None) -> FastAPI:
    cfg = config or AppConfig.from_env(ROOT / ".env")

    # ``--reload`` 的 factory 模式跑在**子进程**里，那里没人调过 ``init_db``，
    # 不在这里兜住的话所有 ``/api/*`` 都会 500（而首页还是 200，很容易误判成
    # "只是后端某处写坏了"）。已初始化过时它就是一次无副作用的 no-op。
    from app import db as _db

    _db.ensure_init(cfg)

    # 几何持久层接上：取过的折线落库，历史路线回看零请求、零配额。
    # 放在这里而不是 mapview 顶层 import —— mapview 保持纯展示、单测不建库。
    mapview.bind_geometry(store.geometry_get, store.geometry_put)

    # 产物自带的几何：``plan_route`` 落库、返回值只带键，前端按键取。
    # 这是"卡片与地图同源"的唯一保证 —— 明细和折线来自同一次上游响应。
    tool_map.bind_geometry_sink(_store_route_geometry)

    # 启动时清一次"过期且没人用"的几何（P9）。**只在启动跑**：它对画图没有
    # 任何帮助，放进请求路径只会为了一次删除去抢写锁。
    # 被产物引用的一律豁免 —— 那是历史路线地图的唯一副本。
    try:
        store.geometry_sweep()
    except Exception:  # noqa: BLE001 —— 清理失败不能拦住服务启动
        pass

    # 上次进程留下的「正在跑」占位消息：线程没起来（2026-12-21 线程耗尽）或进程被
    # 重启/容器重建时，收尾代码没机会执行，这些空消息就永远停在 running，前端打开
    # 会话会一直画「正在想一想」转圈。启动这一刻内存里没有任何 run，残留的全是孤儿。
    try:
        store.close_stale_running_messages()
    except Exception:  # noqa: BLE001 —— 清理失败不能拦住服务启动（展示层还会兜底）
        pass

    manager.configure(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # 工作线程要把事件推回事件循环，必须先把 loop 记下来
        manager.set_loop(asyncio.get_running_loop())
        # 收紧 AnyIO 默认线程池（见 _THREADPOOL_TOKENS 注释）。RunVar 按事件循环
        # 共享，在 lifespan 里改一次就对所有请求任务生效。
        try:
            import anyio.to_thread

            anyio.to_thread.current_default_thread_limiter().total_tokens = (
                _THREADPOOL_TOKENS
            )
        except Exception:  # noqa: BLE001 —— 老版本 anyio 没有这接口也不能拦住启动
            pass
        # 收僵尸进程（只在容器 PID 1 生效；见 _reap_zombies_forever）
        reaper = asyncio.create_task(_reap_zombies_forever())
        try:
            yield
        finally:
            reaper.cancel()

    app = FastAPI(
        title="旅小游",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        lifespan=lifespan,
    )
    app.state.config = cfg

    # ---- 依赖 ----

    def current_user(request: Request) -> dict[str, Any]:
        """先看 Cookie，再退回开发期的 demo 用户（契约 D-5）。

        **有 Cookie 但已失效就 401**，不静默退回 demo —— 否则"退出登录"在开发
        模式下看起来完全没效果（用户以为自己退出了，一问还是 demo 的历史）。
        """
        token = request.cookies.get(auth.COOKIE_NAME, "")
        if token:
            user = auth.resolve(token)
            if user:
                return user
            raise HTTPException(status_code=401, detail="unauthorized")
        if cfg.dev_auto_login:
            return {
                "id": cfg.demo_user_id,
                "nickname": cfg.demo_user_nick,
                "email": cfg.demo_user_email,
            }
        raise HTTPException(status_code=401, detail="unauthorized")

    def user_id(user: dict = Depends(current_user)) -> str:
        return str(user["id"])

    # ---- 认证 ----

    def _set_cookie(response: Response, token: str) -> None:
        """HttpOnly + SameSite=Lax：SSE（EventSource）能自动带上，JS 读不到。

        ``secure`` 在本地 http 下必须关掉，否则浏览器直接不存这条 Cookie。
        """
        response.set_cookie(
            auth.COOKIE_NAME,
            token,
            max_age=auth.SESSION_TTL,
            httponly=True,
            samesite="lax",
            secure=cfg.cookie_secure,  # 本机 http 必须 False，否则浏览器不存
            path="/",
        )

    @app.exception_handler(auth.AuthError)
    async def _auth_error_handler(_request: Request, exc: auth.AuthError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": exc.code, "message": exc.message},
        )

    @app.post("/api/auth/register")
    async def register(body: RegisterBody, request: Request, response: Response) -> dict[str, Any]:
        user, token = auth.register(
            body.email, body.password, body.nickname or ""
        )
        _set_cookie(response, token)
        return {"ok": True, "user": user}

    @app.post("/api/auth/login")
    async def login(body: LoginBody, request: Request, response: Response) -> dict[str, Any]:
        user, token = auth.login(body.email, body.password)
        _set_cookie(response, token)
        return {"ok": True, "user": user}

    @app.post("/api/auth/logout")
    async def logout(request: Request, response: Response) -> dict[str, Any]:
        token = request.cookies.get(auth.COOKIE_NAME, "")
        removed = auth.logout(token)
        response.delete_cookie(auth.COOKIE_NAME, path="/")
        return {"ok": True, "removed": removed}

    @app.get("/api/auth/me")
    async def me(user: dict = Depends(current_user)) -> dict[str, Any]:
        return {"user": user}

    # ---- 通用 ----

    @app.exception_handler(Busy)
    async def _busy_handler(_request: Request, exc: Busy) -> JSONResponse:
        message = (
            "系统正忙：现在同时在回答的问题有点多，稍等几秒再发呀"
            if getattr(exc, "reason", "") == "system"
            else "这一条还在回复中，稍等一下呀"
        )
        return JSONResponse(
            status_code=409,
            content={"error": "busy", "message": message},
        )

    @app.exception_handler(RuntimeError)
    async def _runtime_error_handler(
        _request: Request, exc: RuntimeError
    ) -> JSONResponse:
        """线程数到顶（``can't start new thread``）时给 503 人话，而不是裸 500。

        2026-12-21 线上：多人同时访问 + 浏览器渲染把容器 pids_limit 顶满，
        FastAPI 线程池、静态文件读取、起 run 线程全都抛这个 RuntimeError，
        前端只显示"请求失败 500"。这类过载是可恢复的，回 503 + 提示让用户
        过几秒重试；其余 RuntimeError 保持原样（重新抛出仍走 500）。
        """
        if "can't start new thread" in str(exc):
            return JSONResponse(
                status_code=503,
                content={
                    "error": "busy",
                    "message": "当前访问的人有点多，服务器忙不过来，请过几秒再试一次",
                },
            )
        raise exc

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "ready": manager.ready, "dev_auto_login": cfg.dev_auto_login}

    @app.get("/api/state")
    async def state(user: dict = Depends(current_user)) -> dict[str, Any]:
        """前端启动时要知道的元信息：模型名、工具表、地图 AK。"""
        from agent_harness.config import Config as AgentConfig
        from agent_harness.tools import build_default_registry
        from agent_harness.tools import fetch_js

        agent_config = AgentConfig.from_env(str(ROOT / ".env"))
        registry = build_default_registry()
        # 地图定位全失败时要落回"所在城市"，前端得知道用户在哪个城市
        try:
            home_city = str((store.get_profile(str(user["id"])) or {}).get("home_city") or "")
        except Exception:  # noqa: BLE001
            home_city = ""
        return {
            "user": user,
            "model": agent_config.model,
            "home_city": home_city,
            # 前端据此隐藏"退出登录"：开发模式下没有 Cookie，退出等于没退
            "dev_auto_login": cfg.dev_auto_login,
            # 地图底图用的**浏览器端** AK（Referer 白名单保护）。
            # 服务端 AK 永远不从任何接口出去 —— see app/mapview.py。
            "map_key": mapview.browser_key(),
            "browser_search": _safe_bool(fetch_js.chromium_available),
            "tools": [
                {"name": spec.name, "description": (spec.description or "")[:160]}
                for spec in registry.specs()
            ],
        }

    # ---- 首页 ----

    @app.get("/api/home")
    async def home(
        city: str | None = Query(None, max_length=40),
        user: dict = Depends(current_user),
    ) -> dict[str, Any]:
        """首页数据（契约 4.5）。按 ``city`` → 画像 ``home_city`` → 默认城市取。

        缓存键用 ``(city, nickname)``：推荐内容只跟城市有关，把 ``user_id``
        拼进去会让每个用户都 miss 一次，命中率永远上不去。
        """
        try:
            profile = store.get_profile(str(user["id"]))
        except Exception:  # noqa: BLE001
            profile = {}
        resolved = (city or profile.get("home_city") or "").strip()
        nickname = str(user.get("nickname") or "")

        def build() -> dict[str, Any]:
            return app_home.build_payload(
                city=resolved or None,
                home_city=profile.get("home_city"),
                nickname=nickname,
            )

        payload = app_home.cached_payload(f"home:{resolved}:{nickname}", build)
        return {**payload, "cache": app_home.stats()}

    # ---- 品牌资源 ----

    @app.get("/api/brand")
    async def brand() -> dict[str, Any]:
        """左上角 logo 的实际地址。

        两个刻意的选择：

        * **不鉴权**。登录页也要显示 logo，那时候还没有 Cookie，加 ``user_id``
          依赖会让未登录用户看到破图。
        * **不把文件名写死在前端**。你在 ``webapp/brand/`` 下放 ``logo.png`` /
          ``logo.svg`` / ``logo.webp`` / ``logo.jpg`` 任意一种都能被认出来，
          换图只需覆盖文件、刷新页面，不用改 HTML 也不用重启服务（每次请求都
          现扫一遍目录，只有 6 次 ``is_file``，比加缓存省事）。
        """
        for name in BRAND_CANDIDATES:
            if (cfg.webapp_dir / "brand" / name).is_file():
                return {"logo": f"/brand/{name}", "custom": name != BRAND_FALLBACK}
        return {"logo": None, "custom": False}

    # ---- 地图 ----

    @app.get("/api/route_path")
    async def route_path(
        mode: str = Query("driving", max_length=16),
        origin: str = Query(..., alias="from", max_length=64),
        destination: str = Query(..., alias="to", max_length=64),
        conv: str = Query("", max_length=64),
        _uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """一段路线的折线几何（地图画线用，**不进模型上下文**）。

        ``from`` / ``to`` 一律 **``纬度,经度``**，与 ``plan_route`` 的入参一致；
        返回的 ``points`` 是 ``{"lat","lng"}`` 对象数组（GCJ-02），前端**直接用**
        上图 —— 2026-11-25 底图换成腾讯 GL 之后全链路都是 GCJ-02，
        原先那句"转 BD-09 后上图"已经不成立。

        为什么不用 ``async def`` 直接调：``_geo.route_path`` 是同步 HTTP，
        放到事件循环里会卡住整站的 SSE。``to_thread`` 是最小改动。

        ``conv`` 只用于记归属（删会话时一并清几何），不影响取数：几何仍然是
        全站共享的一份。前端不传也完全正常工作。
        """
        start = mapview.parse_latlng(origin)
        end = mapview.parse_latlng(destination)
        if start is None or end is None:
            raise HTTPException(status_code=400, detail="bad_coords")

        return await asyncio.to_thread(
            mapview.route_path, mode, mapview.fmt(*start), mapview.fmt(*end), conv=conv
        )

    @app.get("/api/transit_path")
    async def transit_path(
        origin: str = Query(..., alias="from", max_length=64),
        destination: str = Query(..., alias="to", max_length=64),
        conv: str = Query("", max_length=64),
        _uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """公交方案的**逐段几何**（步行 / 公交 / 地铁 / 高铁各一段一条线）。

        与 ``/api/route_path`` 的分工：那个返回一串点（一种交通方式一条线），
        这个返回 ``legs``（一段行程里的多种交通方式）。前端拿到后按 ``kind``
        和 ``vehicle`` 分别上色，换乘点打点。

        失败同样是"这一段退回直线示意"，不整块报错 —— 公交本来就没有
        百分之百的几何（长距离步行段接口只给起终点）。
        """
        start = mapview.parse_latlng(origin)
        end = mapview.parse_latlng(destination)
        if start is None or end is None:
            raise HTTPException(status_code=400, detail="bad_coords")

        return await asyncio.to_thread(
            mapview.transit_path, mapview.fmt(*start), mapview.fmt(*end), conv=conv
        )

    @app.get("/api/geometry")
    async def geometry(
        key: str = Query(..., max_length=160),
        conv: str = Query("", max_length=64),
        _uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """产物自带的那份折线（``plan_route`` 落库，key 在产物里）。

        与 ``/api/transit_path`` 的分工：那个**现取**（会烧配额、内容随时间变），
        这个只读库里那一份 —— 也就是"排这条路的那一刻，图上长什么样"。
        卡片明细和这里的几何来自同一次上游响应，所以两者必然一致。

        读不到就返回 ``ok=False`` + ``reason="missing"``，让前端退回现取；
        **不要 404** —— 前端要的是一个能分支的结果，不是一个异常。
        """
        raw = str(key or "").strip()
        # 只认自家两种键：``transit|...`` / ``path|...``。别的值没有意义，
        # 也顺手挡掉"拿这个接口当任意 KV 读"的用法。
        if not raw.startswith(("transit|", "path|")) or len(raw) > 160:
            raise HTTPException(status_code=400, detail="bad_key")

        payload = await asyncio.to_thread(store.geometry_get, raw, conv=conv)
        if payload is None:
            return {
                "ok": False,
                "reason": "missing",
                "error": "这条路线没有随产物保存几何，需要重新取一次。",
            }
        return payload

    @app.get("/api/intercity")
    async def intercity(
        origin: str = Query(..., alias="from", max_length=64),
        destination: str = Query(..., alias="to", max_length=64),
        mode: str = Query("rail", max_length=16),
        date: str = Query("", max_length=16),
        train: str = Query("", max_length=24),
        depart_after: str = Query("", max_length=8),
        seat: str = Query("", max_length=16),
        city: str = Query("", max_length=4),
        _uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """跨城段展开成**门到门三段**：市内接驳 + 城际直线 + 市内接驳。

        与 ``/api/transit_path`` 的分工：那个只走地图厂商的公交库，跨城时它要么
        给不出方案、要么把城际铁路画成市内地铁。这里换成 12306 的真实车站
        与时刻（高铁）或机场位置（航班），中间那段**只连直线** ——
        铁路/航路的走向没有可靠数据源。

        返回的 ``legs`` 与公交同形，前端按 ``kind`` / ``vehicle`` 分别上色；
        ``option`` / ``timing`` 给抽屉里的卡片用（车次、须几点出发）。

        ``train`` / ``depart_after`` 由产物里的 ``option`` 传入，保证地图上的
        车次、上下车站与模型正文一致（中转衔接不出现"还没到就发车"的错班次）。
        """
        start = mapview.parse_latlng(origin)
        end = mapview.parse_latlng(destination)
        if start is None or end is None:
            raise HTTPException(status_code=400, detail="bad_coords")

        extras: dict[str, Any] = {}
        if train:
            extras["train"] = train
        if depart_after:
            extras["depart_after"] = depart_after
        if seat:
            extras["seat_type"] = seat
        if str(city or "").strip().lower() in ("1", "true", "yes", "y", "city"):
            extras["allow_city_transfer"] = True
        return await asyncio.to_thread(
            app_intercity.intercity_path,
            mapview.fmt(*start),
            mapview.fmt(*end),
            mode,
            date,
            **extras,
        )

    @app.get("/api/ip_location")
    async def ip_location(request: Request, _uid: str = Depends(user_id)) -> dict[str, Any]:
        """IP -> 所在城市（含城市中心坐标）。

        **给"浏览器定位不可用"兜底用的**：网页定位依赖 Google/Mozilla 的定位
        服务，国内网络常常整条不通（实测两台浏览器都超时，错误码 3），而这条
        走服务端出口，稳定得多 —— 代价是只有城市级精度。

        失败一律返回 ``ok=False``（含"内网 IP、无法定位"），前端据此保持原视野，
        **不弹报错**：定位不到是常态，不是故障。
        """
        return await asyncio.to_thread(mapview.ip_point, _client_ip(request))

    @app.get("/api/city_center")
    async def city_center(
        name: str = Query(..., min_length=1, max_length=40),
        _uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """城市名 -> 城市中心坐标（定位全失败时地图落回哪座城市用）。

        与折线同一条分工：走服务端 AK、结果缓存、失败只返回 ``ok=False``，
        前端拿到失败就保持默认视野，不做任何报错弹窗。
        """
        return await asyncio.to_thread(mapview.city_point, name)

    @app.get("/api/reverse_geocode")
    async def reverse_geocode(
        lat: float = Query(..., ge=-90.0, le=90.0),
        lng: float = Query(..., ge=-180.0, le=180.0),
        _uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """坐标 -> 地址（逆地理）。给"在地图上手动指定我的位置"用。

        **这是目前唯一能把位置落到街道/楼一级的路**：桌面浏览器的精确定位
        依赖 Google / Mozilla 的 Wi-Fi 指纹库，境内整条不通；IP 只到城市。
        让用户自己在地图上指一下，再用这条把坐标翻译成人话，用户才能核对。

        走 ``geocoder`` 池（6000/日），**不碰** ``place`` 那个 200/日 的池子。
        失败返回 ``ok=False``，前端保持"已选定这个点"的兜底文案，不弹报错。
        """
        return await asyncio.to_thread(mapview.reverse_point, lat, lng)

    @app.post("/api/plan", status_code=202)
    async def plan(body: PlanBody, uid: str = Depends(user_id)) -> dict[str, Any]:
        """表单直出规划：把表单拼成一句自然语言，交给同一个 Agent（契约 4.5）。

        不在这里排行程 —— 两套算法必然分叉，``plan_itinerary`` 才是唯一出口。
        """
        bits = [f"帮我排一个{body.city}{body.days}天的行程", f"{body.people}个人"]
        if body.budget_level:
            bits.append(f"预算档位 {body.budget_level}")
        if body.transport:
            bits.append(f"交通偏好 {body.transport}")
        if body.must_go:
            bits.append("想去的地方：" + "、".join(body.must_go[:10]))
        text = "，".join(bits) + "。"

        conv = store.create_conversation(
            uid, title=store.title_from_text(text), city=body.city
        )
        result = manager.start(uid, conv["id"], text)
        return {"ok": True, "conversation_id": conv["id"], **result}

    # ---- 会话 ----

    @app.get("/api/conversations")
    async def list_conversations(
        limit: int = Query(20, ge=1, le=100),
        cursor: float | None = None,
        uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        items = store.list_conversations(uid, limit=limit, cursor=cursor)
        return {
            "items": items,
            "next_cursor": items[-1]["updated_at"] if len(items) == limit else None,
        }

    @app.post("/api/conversations")
    async def create_conversation(
        body: CreateConversation, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        return store.create_conversation(
            uid, title=body.title.strip() or "新对话", city=body.city
        )

    @app.get("/api/conversations/search")
    async def search_conversations(
        q: str = Query("", max_length=60),
        limit: int = Query(20, ge=1, le=50),
        uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """**必须注册在 `/{conversation_id}` 之前**。

        FastAPI 按注册顺序匹配，``/api/conversations/search`` 会被
        ``/{conversation_id}`` 先吃掉（把 "search" 当成会话 id），表现为搜什么
        都 404。这类"字面量路由压在参数路由下面"的坑在 4.2 表里是隐性的，
        这里显式挪到最前。
        """
        return {"items": store.search_messages(uid, q, limit=limit), "query": q}

    @app.get("/api/conversations/{conversation_id}")
    async def get_conversation(
        conversation_id: str,
        before_seq: int | None = None,
        limit: int = Query(30, ge=1, le=200),
        uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        conv = store.get_conversation(uid, conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="not_found")
        messages = store.list_messages(
            uid, conversation_id, before_seq=before_seq, limit=limit
        )
        messages.reverse()  # 库是倒序取的，返回给前端统一正序
        _sanitize_history_for_display(messages)
        conv["messages"] = messages
        conv["running"] = manager.busy(conversation_id)
        _settle_orphan_running(messages, conv["running"])
        return conv

    @app.get("/api/conversations/{conversation_id}/opening")
    async def get_conversation_opening(
        conversation_id: str,
        limit: int = Query(30, ge=1, le=200),
        uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        """打开会话所需的一切，**一次请求**返回。

        以前前端点开一个会话要串 6~7 轮 GET（会话详情 → 图片列表/版本表 →
        图片产物 → 产物列表 → 最新各产物 → 路线列表 → 路线产物）。每轮至少
        一个 RTT，在跨境/弱网线路上就是"点开要等好几秒"，而且 photos 产物
        被聊天区与右侧面板各拉了一遍。这里按同一份数据一次组装：

        - ``conversation``：同 ``GET /api/conversations/{id}``（含 messages、running）；
        - ``route_versions``：同 ``/route_versions`` 的 items；
        - ``itinerary_versions``：同 ``/itinerary_versions`` 的 items；
        - ``stay_versions``：同 ``/stay_versions`` 的 items；
        - ``budget_versions``：同 ``/budget_versions`` 的 items；
        - ``artifacts.list``：元数据列表（右侧"有内容"的小圆点用）；
        - ``artifacts.latest``：非 route/photos/lodging 的各 kind 最新一条完整产物；
        - ``artifacts.photos``：最多 12 条 photos 完整产物（聊天区图带 + 相册共用）；
        - ``artifacts.routes``：最新一批路线完整产物（按消息分组、按调用顺序）；
        - ``artifacts.trains``：与路线同一条回复里的查车次产物（同轮可能查了多次）；
        - ``artifacts.lodgings``：最新一批附近住宿表格产物（同轮可能含搜索+报价两条）。

        旧接口一个都不删：切换版本、重新规划、发完消息后的刷新仍走它们。
        """
        conv = store.get_conversation(uid, conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="not_found")
        messages = store.list_messages(uid, conversation_id, limit=limit)
        messages.reverse()  # 库是倒序取的，返回给前端统一正序
        _sanitize_history_for_display(messages)
        conv["messages"] = messages
        conv["running"] = manager.busy(conversation_id)
        _settle_orphan_running(messages, conv["running"])

        versions = store.list_route_versions(uid, conversation_id)
        plan_versions = store.list_itinerary_versions(uid, conversation_id)
        stay_vers = store.list_stay_versions(uid, conversation_id)
        budget_vers = store.list_budget_versions(uid, conversation_id)

        items = store.list_artifacts(uid, conversation_id)
        # 每种只取最新一条的完整内容：一堆历史行程全拉下来既慢又没用
        latest_meta: dict[str, dict[str, Any]] = {}
        for a in items:
            kind = a.get("kind")
            if kind and kind not in ("route", "photos", "lodging") and kind not in latest_meta:
                latest_meta[kind] = a

        photo_meta = store.list_artifacts(uid, conversation_id, kind="photos")[
            :_OPENING_MAX_PHOTOS
        ]

        # 路线单独按 kind 查（默认 limit=50 所有 kind 共用，图多了会把路线挤出去）
        route_meta = store.list_artifacts(uid, conversation_id, kind="route")
        routes_meta: list[dict[str, Any]] = []
        route_mid = ""
        if route_meta:
            route_mid = route_meta[0].get("message_id") or ""
            group = [a for a in route_meta if (a.get("message_id") or "") == route_mid]
            # 列表是 created_at DESC；取最后 N 条（=最早的那几段）再反转成调用顺序
            routes_meta = group[-_OPENING_MAX_ROUTE_ARTS:][::-1]

        # 与路线同一条回复里的车次产物。模型有时只调 search_train 查车次、
        # 用 plan_route 排两端市内段，没有调 plan_intercity 落跨城路线 ——
        # 前端据这份车次把已经出现在地图上的两个高铁站连起来（默认第一班）。
        trains_meta: list[dict[str, Any]] = []
        if route_mid:
            train_meta = store.list_artifacts(uid, conversation_id, kind="trains")
            group = [a for a in train_meta if (a.get("message_id") or "") == route_mid]
            trains_meta = group[-4:][::-1]

        # 附近住宿表格同样单独按 kind 查：最新一版（同一消息）的搜索 + 报价产物
        lodging_meta = store.list_artifacts(uid, conversation_id, kind="lodging")
        lodgings_meta: list[dict[str, Any]] = []
        if lodging_meta:
            mid = lodging_meta[0].get("message_id") or ""
            group = [a for a in lodging_meta if (a.get("message_id") or "") == mid]
            lodgings_meta = group[-_OPENING_MAX_ROUTE_ARTS:][::-1]

        latest_plan_id = plan_versions[-1]["artifact_id"] if plan_versions else ""
        latest_budget_id = budget_vers[-1]["artifact_id"] if budget_vers else ""
        wanted = (
            [a["id"] for a in latest_meta.values()]
            + [a["id"] for a in photo_meta]
            + [a["id"] for a in routes_meta]
            + [a["id"] for a in trains_meta]
            + [a["id"] for a in lodgings_meta]
            + ([latest_plan_id] if latest_plan_id else [])
            + ([latest_budget_id] if latest_budget_id else [])
        )
        full = store.get_artifacts_many(uid, wanted)
        latest_payload = {
            kind: full[a["id"]]
            for kind, a in latest_meta.items()
            if a["id"] in full
        }
        # 行程同样按块单独查：默认列表 50 条所有 kind 共用，图一多会把最新行程挤出
        if latest_plan_id and latest_plan_id in full:
            latest_payload["itinerary"] = full[latest_plan_id]
        # 预算同理：顺带图一多时用版本表最后一条兜底，保证预算页有最新一版
        if latest_budget_id and latest_budget_id in full:
            latest_payload["budget"] = full[latest_budget_id]

        return {
            "conversation": conv,
            "route_versions": versions,
            "itinerary_versions": plan_versions,
            "stay_versions": stay_vers,
            "budget_versions": budget_vers,
            "artifacts": {
                "list": items,
                "latest": latest_payload,
                "photos": [full[a["id"]] for a in photo_meta if a["id"] in full],
                "routes": [full[a["id"]] for a in routes_meta if a["id"] in full],
                "trains": [full[a["id"]] for a in trains_meta if a["id"] in full],
                "lodgings": [full[a["id"]] for a in lodgings_meta if a["id"] in full],
            },
        }

    @app.patch("/api/conversations/{conversation_id}")
    async def rename_conversation(
        conversation_id: str, body: RenameBody, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        if not store.rename_conversation(uid, conversation_id, body.title):
            raise HTTPException(status_code=404, detail="not_found")
        return {"ok": True}

    @app.delete("/api/conversations/{conversation_id}")
    async def delete_conversation(
        conversation_id: str, hard: bool = False, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        if not store.delete_conversation(uid, conversation_id, hard=hard):
            raise HTTPException(status_code=404, detail="not_found")
        manager.drop_harness(conversation_id)
        return {"ok": True}

    # ---- 发消息 / 事件流 ----

    @app.post("/api/conversations/{conversation_id}/messages", status_code=202)
    async def ask(
        conversation_id: str, body: AskBody, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        conv = store.get_conversation(uid, conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="not_found")

        text = body.text.strip()
        if not text:
            raise HTTPException(status_code=400, detail="empty_text")

        # 第一句用户输入当标题（侧栏要显示），已改过名的不动
        if conv["title"] in ("新对话", "", None):
            store.rename_conversation(uid, conversation_id, store.title_from_text(text))

        # 「更新当前位置」：把坐标翻成能读的地名再交给模型。逆地理走 geocoder 池
        # （6000/日，按 4 位小数缓存），失败就不带地名 —— 坐标本身仍然有用。
        location = None
        if body.location is not None:
            lat, lng = body.location.lat, body.location.lng
            try:
                rev = await asyncio.to_thread(mapview.reverse_point, lat, lng)
            except Exception:  # noqa: BLE001 —— 逆地理失败不能挡住对话
                rev = {}
            label = ""
            if isinstance(rev, dict) and rev.get("ok"):
                label = str(rev.get("label") or rev.get("address") or "").strip()
                if not label:
                    label = "".join(
                        str(rev.get(k) or "").strip() for k in ("province", "city", "district")
                    )
            location = {
                "lat": lat,
                "lng": lng,
                "accuracy": body.location.accuracy,
                "label": label,
            }
            # 「更新当前位置」随消息带上来的定位，同时记到用户画像的「当前位置」：
            # 下次进「我的」能看到；画像每轮会带上它，用户不必每次都点按钮。
            # 写失败不能挡对话，所以单独吞掉异常。
            try:
                store.update_profile(
                    uid,
                    {
                        "current_place": (label or f"{lat:.5f}, {lng:.5f}")[:120],
                        "current_lat": float(lat),
                        "current_lng": float(lng),
                        "current_updated_at": time.time(),
                    },
                )
            except Exception:  # noqa: BLE001
                pass

        result = manager.start(uid, conversation_id, text, location=location)
        return {"ok": True, **result}

    @app.post("/api/conversations/{conversation_id}/stop")
    async def stop(conversation_id: str, run_id: str | None = None,
                   uid: str = Depends(user_id)) -> dict[str, Any]:
        if not store.get_conversation(uid, conversation_id):
            raise HTTPException(status_code=404, detail="not_found")
        return {"ok": manager.stop(uid, conversation_id, run_id)}

    @app.get("/api/conversations/{conversation_id}/stream")
    async def stream(
        conversation_id: str,
        request: Request,
        last_event_id: int = Query(0, ge=0),
        replay: bool = Query(True),
        uid: str = Depends(user_id),
    ) -> StreamingResponse:
        """SSE。``Last-Event-ID`` 优先于 query 参数（EventSource 自动带前者）。

        ``replay=0`` 表示**不回放历史**：前端打开一个早已跑完的老会话时用这个，
        否则每打开一次都要把几十轮的事件全传一遍（几万行 JSON，白等）。
        只有在会话还在跑、需要补齐当前进度时才回放。
        """
        if not store.get_conversation(uid, conversation_id):
            raise HTTPException(status_code=404, detail="not_found")

        header_last = request.headers.get("last-event-id")
        if header_last and header_last.isdigit():
            last_event_id = int(header_last)

        # **先订阅再回放**：反过来的话，回放与订阅之间产生的事件会永久丢失
        # （表现为"进度条卡在某一步"）。去重靠 seen。
        queue = manager.subscribe(conversation_id)

        async def gen() -> AsyncIterator[bytes]:
            seen = last_event_id
            try:
                if replay:
                    for event in store.list_events_after(uid, conversation_id, after_id=seen):
                        seen = max(seen, int(event["id"]))
                        yield _sse(event)
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=15.0)
                    except asyncio.TimeoutError:
                        yield b": ping\n\n"
                        continue
                    item_id = int(item.get("id") or 0)
                    if item_id and item_id <= seen:
                        continue
                    if item_id:
                        seen = item_id
                    yield _sse(item)
            finally:
                manager.unsubscribe(conversation_id, queue)

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ---- 产物 ----

    @app.get("/api/conversations/{conversation_id}/artifacts")
    async def list_artifacts(
        conversation_id: str,
        kind: str | None = None,
        uid: str = Depends(user_id),
    ) -> dict[str, Any]:
        if not store.get_conversation(uid, conversation_id):
            raise HTTPException(status_code=404, detail="not_found")
        return {"items": store.list_artifacts(uid, conversation_id, kind=kind)}

    @app.get("/api/conversations/{conversation_id}/route_versions")
    async def route_versions(
        conversation_id: str, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        """这条会话的路线版本：一次规划 = 一版，按发生顺序从 1 编号。

        只给元数据（``message_id`` / ``no`` / ``seg_count`` / ``is_point`` /
        ``point_count`` / ``at``）。``point_count`` 是这一版标了几处位置（单点
        ``mode=point`` 记 1，多点 ``mode=points`` 记 ``points`` 长度，路线记 0）。
        具体那一版的路线仍然走 ``/artifacts?kind=route``，前端按 ``message_id``
        筛 —— 版本内容本来就是 append-only 的产物，这里不需要再存一份。
        """
        if not store.get_conversation(uid, conversation_id):
            raise HTTPException(status_code=404, detail="not_found")
        items = store.list_route_versions(uid, conversation_id)
        return {"items": items, "total": len(items)}

    @app.get("/api/conversations/{conversation_id}/stay_versions")
    async def stay_versions(
        conversation_id: str, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        """这条会话的附近住宿表格版本：一次提问 = 一版，按发生顺序从 1 编号。

        只给元数据（``message_id`` / ``no`` / ``count`` / ``at``）；具体那一版的
        表格走 ``/artifacts?kind=lodging``，前端按 ``message_id`` 筛。
        """
        if not store.get_conversation(uid, conversation_id):
            raise HTTPException(status_code=404, detail="not_found")
        items = store.list_stay_versions(uid, conversation_id)
        return {"items": items, "total": len(items)}

    @app.get("/api/conversations/{conversation_id}/itinerary_versions")
    async def itinerary_versions(
        conversation_id: str, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        """这条会话排过几版行程：一次重新规划 = 一版，按发生顺序从 1 编号。

        只给元数据（``message_id`` / ``artifact_id`` / ``no`` / ``days`` / ``at``）。
        具体那一版走 ``GET /api/artifacts/{artifact_id}`` —— 行程正文按需单条取。
        """
        if not store.get_conversation(uid, conversation_id):
            raise HTTPException(status_code=404, detail="not_found")
        items = store.list_itinerary_versions(uid, conversation_id)
        return {"items": items, "total": len(items)}

    @app.get("/api/conversations/{conversation_id}/budget_versions")
    async def budget_versions(
        conversation_id: str, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        """这条会话算过几版预算：一条助手回复 = 一版，按发生顺序从 1 编号。

        只给元数据（``message_id`` / ``artifact_id`` / ``no`` / ``total`` / ``at``）。
        具体那一版走 ``GET /api/artifacts/{artifact_id}`` —— 预算正文按需单条取。
        """
        if not store.get_conversation(uid, conversation_id):
            raise HTTPException(status_code=404, detail="not_found")
        items = store.list_budget_versions(uid, conversation_id)
        return {"items": items, "total": len(items)}

    @app.get("/api/artifacts/{artifact_id}")
    async def get_artifact(artifact_id: str, uid: str = Depends(user_id)) -> dict[str, Any]:
        item = store.get_artifact(uid, artifact_id)
        if not item:
            raise HTTPException(status_code=404, detail="not_found")
        return item

    @app.post("/api/conversations/{conversation_id}/replan")
    async def replan(
        conversation_id: str, body: ReplanBody, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        """按当前路况重新规划一段路线，**直接产出新一版**（P9 第二步）。

        为什么单开一个接口、而不是让用户再发一句话：这里要的是"把这张旧卡片
        换成同源的新版"，不需要模型参与 —— 多走一轮 LLM 只会多等十几秒、
        多一条"好的，我来帮你查"的废话，而且模型有可能压根不调 ``plan_route``。

        产物仍然挂在一条 assistant 消息上：版本表（``route_versions``）是按
        ``message_id`` 分组的，没有消息就没有"第 N 版"。这条消息的正文是
        **陈述既定事实**，不是模型的回答。
        """
        conv = store.get_conversation(uid, conversation_id)
        if not conv:
            raise HTTPException(status_code=404, detail="not_found")
        if manager.busy(conversation_id):
            raise HTTPException(status_code=409, detail="busy")

        origin = body.origin.strip()
        destination = body.destination.strip()
        mode = (body.mode or "transit").strip() or "transit"

        # 城市：会话的 → 画像的常用城市 → 空。**空城市不能按地名查** ——
        # 腾讯的地理编码会直接以 status=348「缺少城市名称」拒绝（实测），
        # 所以这时改用卡片上的坐标（解析成"可读地名"照样能画、能算）。
        city = str(conv.get("city") or "").strip()
        if not city:
            try:
                city = str((store.get_profile(uid) or {}).get("home_city") or "").strip()
            except Exception:  # noqa: BLE001 —— 画像读不到不影响重排
                city = ""
        origin_arg, destination_arg = origin, destination
        if not city:
            origin_arg = body.origin_point.strip() or origin
            destination_arg = body.destination_point.strip() or destination

        # 工具是同步的（requests + 配额），放线程里跑，别堵事件循环。
        text = await asyncio.to_thread(
            tool_map.plan_route, origin_arg, destination_arg, mode, city
        )
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError, TypeError):
            raise HTTPException(status_code=502, detail="replan_failed")
        if not isinstance(payload, dict) or payload.get("error"):
            # 工具的错误 JSON 里带着人话（"no map API key configured" 之类），
            # 原样转述比"重新规划失败"有用得多。
            reason = str(payload.get("error") or "") if isinstance(payload, dict) else ""
            detail = f"replan_failed: {reason}" if reason else "replan_failed"
            raise HTTPException(status_code=502, detail=detail)

        art = app_project.artifact_from_tool("plan_route", text)
        if not art:
            raise HTTPException(status_code=502, detail="replan_failed")

        mode_cn = {"transit": "公交", "driving": "驾车", "walking": "步行"}.get(mode, mode)
        head = f"已按当前路况重新规划：{origin} → {destination}（{mode_cn}）"
        facts: list[str] = []
        distance = art["payload"].get("distance_meters")
        duration = art["payload"].get("duration_minutes")
        if distance:
            facts.append(f"{distance / 1000:.1f} 公里")
        if duration:
            facts.append(f"约 {int(duration)} 分钟")
        message = store.append_message(
            conversation_id,
            "assistant",
            head + ("，" + "，".join(facts) if facts else "") + "。",
            status="done",
            meta={"replan": True, "mode": mode},
        )
        saved = store.add_artifact(
            conversation_id,
            message["id"],
            "route",
            art["payload"],
            title=art.get("title") or "",
        )
        return {
            "ok": True,
            "message_id": message["id"],
            "artifact_id": saved["id"],
            # 前端据此判断"这一版是不是真的同源"（落库失败时仍会没有键）
            "has_geometry": bool(
                isinstance(art["payload"], dict) and art["payload"].get("geometry_key")
            ),
        }

    @app.get("/api/messages/{message_id}/citations")
    async def message_citations(
        message_id: str, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        if not store.get_message(uid, message_id):
            raise HTTPException(status_code=404, detail="not_found")
        return {"items": store.list_citations(message_id)}

    # ---- 画像 / 记忆 ----

    @app.get("/api/me/profile")
    async def get_profile(uid: str = Depends(user_id)) -> dict[str, Any]:
        return store.get_profile(uid)

    @app.patch("/api/me/profile")
    async def patch_profile(
        body: ProfilePatch, uid: str = Depends(user_id)
    ) -> dict[str, Any]:
        patch = {k: v for k, v in body.model_dump().items() if v is not None}
        return store.update_profile(uid, patch)

    @app.get("/api/me/memories")
    async def list_memories(uid: str = Depends(user_id)) -> dict[str, Any]:
        return {"items": store.list_memories(uid)}

    @app.post("/api/me/memories")
    async def add_memory(body: MemoryBody, uid: str = Depends(user_id)) -> dict[str, Any]:
        return store.add_memory(uid, body.key, body.value, source="user")

    @app.delete("/api/me/memories")
    async def clear_memories(uid: str = Depends(user_id)) -> dict[str, Any]:
        """一键清空。**必须注册在 ``/{memory_id}`` 之前**，否则 "全部" 会被
        当成一个 id 去删（和搜索路由同一个坑）。"""
        return {"ok": True, "deleted": store.clear_memories(uid)}

    @app.delete("/api/me/memories/{memory_id}")
    async def delete_memory(memory_id: str, uid: str = Depends(user_id)) -> dict[str, Any]:
        if not store.delete_memory(uid, memory_id):
            raise HTTPException(status_code=404, detail="not_found")
        return {"ok": True}

    # ---- 静态资源 ----

    # 景点配图由 ``_images.localize()`` 落在 ``webapp/assets/spots/``，这里同源发出去。
    #
    # **必须先 mkdir 再 mount**：目录不存在时 StaticFiles 会直接抛错，而"刚克隆
    # 下来、一张图都没下过"是常态 —— 不能因为还没图就让整个服务起不来。
    # 也不能像旧代码那样 ``if exists: mount``：启动时不存在就永远不挂载，
    # 之后下载的图全是 404。
    assets = cfg.webapp_dir / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    from fastapi.staticfiles import StaticFiles

    class _AssetsStaticFiles(StaticFiles):
        """``/assets`` 下的文件（景点图等）：给浏览器长缓存。

        文件名是源地址的哈希（稳定不变），第二次看同一张图不该再回源 ——
        在 400ms RTT 的线路上这就是"图片第二次秒出"和"每次都等一秒"的区别。
        ETag/Last-Modified 仍由父类带上，万一文件被换了也能条件请求命中。
        """

        async def get_response(self, path: str, scope: Any) -> Response:
            resp = await super().get_response(path, scope)
            if resp.status_code in (200, 304):
                resp.headers.setdefault("Cache-Control", _ASSETS_CACHE_CONTROL)
            return resp

    app.mount("/assets", _AssetsStaticFiles(directory=str(assets)), name="assets")

    @app.get("/{full_path:path}")
    async def spa(full_path: str, request: Request) -> Response:
        """History API 单页：能命中静态文件就发文件，否则发 shell。

        **缓存这条线踩过两次坑，所以做了三层**：

        1. 静态文件 ``Cache-Control: no-cache``：``no-cache`` 不是"不缓存"，
           而是"用之前回来验一次"，命中回 304。
        2. ``index.html`` 走 ``HTMLResponse`` 而不是 ``FileResponse``：后者会带
           ``ETag``，浏览器发条件请求、命中 304，于是**页面外壳一直是旧的**，
           而旧外壳引用的又是不带版本号的 ``style.css`` / ``tabs.js`` ——
           整套前端就被固定在某个历史版本上，改多少都没用。``HTMLResponse``
           没有 ETag，每次都是 200 的新内容。
        3. ``index.html`` 里的 ``?v=__VER__`` 在发出前换成前端文件的
           **最新 mtime**：文件一改 URL 就变，浏览器不可能复用旧内容。

        第四层（2026-12-15）：**带当前版本号的 js/css 允许永久缓存**
        （``immutable``）。URL 本身随文件变，浏览器下次连验证都不用发；
        不带 ``?v=`` 或带旧版本号的请求仍回 ``no-cache`` —— 旧外壳引用的旧
        地址必须能拿到当前文件内容，不能被"永久缓存"固化。

        ``/brand/*`` 保持 ``no-cache``：用户会直接覆盖 logo 文件，刷新就得换图。
        """
        webapp = cfg.webapp_dir.resolve()
        ver = _asset_version(webapp)
        if full_path:
            target = (webapp / full_path).resolve()
            if target.is_file() and str(target).startswith(str(webapp)):
                headers = _NO_CACHE
                if (
                    target.suffix.lower() in _FRONTEND_SUFFIXES
                    and request.query_params.get("v") == ver
                ):
                    headers = _IMMUTABLE
                return FileResponse(
                    target, media_type=_media_type(target), headers=headers
                )
        index = webapp / "index.html"
        if not index.exists():
            raise HTTPException(status_code=503, detail="webapp_not_built")
        html = index.read_text(encoding="utf-8")
        return HTMLResponse(html.replace("__VER__", ver), headers=_NO_CACHE)

    return app


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #


def _sse(item: dict[str, Any]) -> bytes:
    """SSE 一帧。带 ``id`` 才能断线续传（浏览器重连会带 Last-Event-ID）。"""
    body = json.dumps(item, ensure_ascii=False)
    prefix = f"id: {item['id']}\n" if item.get("id") else ""
    return f"{prefix}data: {body}\n\n".encode("utf-8")


#: 找 logo 的顺序。用户放的文件必须排在**兜底图前面**，否则你放了 ``logo.png``
#: 也永远显示兜底那张，还以为"我的图没生效"。
BRAND_CANDIDATES: tuple[str, ...] = (
    "logo.png",
    "logo.svg",
    "logo.webp",
    "logo.jpg",
    "logo.jpeg",
    "logo-default.svg",
)
BRAND_FALLBACK = "logo-default.svg"


#: 显式 MIME 表。**不能只靠 ``mimetypes``**，它在 Windows 上会照着注册表给出
#: 各种离谱答案：``.webp`` 认不出来（→ ``application/octet-stream``，图不渲染），
#: ``.js`` 被映射成 ``text/plain``（→ 浏览器在 nosniff 下拒绝执行，整页白屏）。
#: 前端资源与景点图都走这张表，``guess_type`` 只做兜底。
_ASSET_TYPES: dict[str, str] = {
    ".js": "application/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".svg": "image/svg+xml",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
}


#: 前端静态文件的缓存策略。``no-cache`` = "用之前回来验一次"（304 很便宜），
#: 而不是"不缓存"。前端没有构建步骤、文件名不带内容哈希，一旦允许浏览器
#: 启发式复用，改完代码刷新看不到效果 —— 见 ``spa`` 的 docstring。
_NO_CACHE = {"Cache-Control": "no-cache"}

#: 带**当前**版本号的 js/css：URL 随文件内容变（``index.html`` 里的 ?v= 是
#: 最新 mtime），可以放心让浏览器一年内不再回来验证。旧版本号/无版本号仍走
#: ``_NO_CACHE``，避免旧外壳把旧地址固化。
_IMMUTABLE = {"Cache-Control": "public, max-age=31536000, immutable"}

#: ``/assets`` 下的文件（景点图）：文件名是源地址哈希，内容稳定，缓存 30 天。
_ASSETS_CACHE_CONTROL = "public, max-age=2592000"

#: 前端源码后缀。``index.html`` 里给它们挂 ``?v=__VER__``，发出前换成下面算的
#: 版本号 —— 只要其中任一文件被改过，URL 就变了，浏览器只能重新下载。
_FRONTEND_SUFFIXES = (".css", ".js")


def _asset_version(webapp: Path) -> str:
    """前端文件的"版本号"：取 ``webapp/`` 下一层 css/js 的最新 mtime。

    不用内容哈希（没有构建步骤，懒得算），mtime 秒级精度足够——改文件必然
    刷新 mtime。目录读不到就退化成 ``0``，页面照常能开。
    """
    newest = 0
    try:
        for item in webapp.iterdir():
            if item.is_file() and item.suffix.lower() in _FRONTEND_SUFFIXES:
                newest = max(newest, int(item.stat().st_mtime))
    except OSError:
        newest = 0
    return str(newest)


def _media_type(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix in _ASSET_TYPES:
        return _ASSET_TYPES[suffix]
    guessed = mimetypes.guess_type(str(path))[0]
    if guessed:
        return guessed
    return "application/octet-stream"


def _safe_bool(fn: Any) -> bool:
    try:
        return bool(fn())
    except Exception:  # noqa: BLE001
        return False
