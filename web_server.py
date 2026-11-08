"""旅游 LLM Agent Harness —— 网页演示服务。

设计说明（为什么这么做）：

核心链路 ``LLM -> Tool -> LLM`` 早就跑通了，而且**渲染层是可替换的** ——
``agent_harness/cli.py`` 只消费 ``Event``，不认识工具与模型。本文件做的就是
"再换一种展示风格"：把同一批 ``Event`` 用 SSE（Server-Sent Events）推给浏览器，
前端照着事件类型画时间线。

因此：

- **不改任何核心代码**（harness / tools / session / events 一行未动）。
- **零新增依赖** —— 只用 Python 标准库 ``http.server`` + ``json``。
- 只支持**单会话**（最小可用版刻意不做多用户）；刷新页面即重来。

## 页面由四个文件组成（6C.4 ~ 6C.11）

| 文件 | 职责 |
|---|---|
| ``web/index.html`` | 结构 + 响应式样式（窄屏三 tab，宽屏三栏） |
| ``web/app.js`` | 对话、事件流、SSE 重连、tab 切换、PWA 注册 |
| ``web/cards.js`` | 把 tool_result 画成行程 / 酒店 / 交通卡片 |
| ``web/map.js`` | 百度 GL JS（BMapGL）懒加载 + 打点 + 真实路线 + 三种降级 |

PWA 另加三个静态件（6C.12）：``web/manifest.webmanifest``、``web/sw.js``、
``web/icon-192.png`` / ``icon-512.png`` / ``icon-180.png``（图标由
``scripts/make_icons.py`` 纯标准库生成，不进运行时依赖）。

为前端新增的后端能力只有两个，都**不属于核心工具**（``plan_itinerary`` 保持
纯本地，否则"可离线断言"这条性质就没了，见 docs/架构方案.md D-7）：

| 接口 | 解决什么 | 为什么不放进工具 |
|---|---|---|
| ``POST /api/geocode`` | 行程里的地名批量解析成 GCJ-02 坐标 | 坐标只用于画点，模型不需要 |
| ``GET /api/route`` | 两个人的某一段路线的**折线几何** | 一条折线一两百个点，进模型上下文就是几万 token 噪音 |

两个都是**只读、幂等、失败也缓存** —— 页面刷新会重放，不能每次都打地图接口。

启动::

    python web_server.py               # 真模型（读 .env 里的 Key）
    python web_server.py --demo        # 假模型，不需要 Key，立刻能看效果
    python web_server.py --open        # 服务就绪后自动打开浏览器（启动器用的就是这个）
    python web_server.py --port 8000   # 换端口（默认 8000）
    python web_server.py --lan         # 绑 0.0.0.0，手机可访问，终端打二维码
    python web_server.py --lan --no-qr # 同上，但不出二维码（终端不支持方块字符时）

访问 http://127.0.0.1:8000

## PWA（6C.12）

页面是**可安装的**：``web/manifest.webmanifest`` + ``web/sw.js`` + 三个图标。
装到主屏后可以离线打开（service worker 预缓存了页面骨架）。

**有一件事必须说清楚**：浏览器只允许在**安全上下文**里注册 service worker ——
``https``、``localhost``、``127.0.0.1`` 算，``http://192.168.x.x`` **不算**。
所以手机通过局域网 IP 访问时：页面、卡片、地图全都正常，但**没有离线能力**，
Chrome 也不会弹"安装应用"。这不是我们的 bug，是浏览器的硬规定
（详见 docs/如何运行.md §2.8 与 docs/里程碑对照.md）。

``--lan`` 会把服务暴露到局域网，**这等于把浏览器端那把百度 AK 交给了同网段的任何设备**
（``/api/state`` 运行时下发的、**只能是** ``BAIDU_MAP_JS_AK``；服务端那把永不下发）。
所以真要用之前，去控制台给浏览器端 AK 配 Referer 白名单；商用要改成后端代理签名。
"""

from __future__ import annotations

import json
import queue
import socket
import sys
import threading
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_harness import (  # noqa: E402
    AgentHarness,
    Config,
    ConfigError,
    EventBus,
    LLMClient,
    LLMError,
    SessionStore,
    new_session_id,
)
from agent_harness.fake_llm import FakeLLM  # noqa: E402
from agent_harness.tools import _baidu, _geo  # noqa: E402
from agent_harness.tools import build_default_registry  # noqa: E402

WEB_DIR = ROOT / "web"
INDEX_HTML = WEB_DIR / "index.html"

#: 单个浏览器连接的推送队列上限；满了就丢最旧的，避免内存无限增长
_QUEUE_MAX = 512

#: 静态资源白名单（按后缀给 Content-Type）。**只服务这几种**，
#: 不做通用文件服务器 —— 少一个能读任意路径的入口就少一类事故。
def _is_latlng(text: str) -> bool:
    """``"纬度,经度"`` 是否合法。

    只做范围校验，**不猜顺序** —— "看着像经度就当经度"这种聪明会把
    ``from=104.06,30.65`` 静默纠正成"对的"，于是错误被永久掩盖。
    ``(0, 0)`` 也判非法：那是几内亚湾，几乎一定是参数没传进来。
    """
    try:
        lat_text, lng_text = str(text).split(",")
        lat = float(lat_text)
        lng = float(lng_text)
    except (AttributeError, TypeError, ValueError):
        return False
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return False
    return not (lat == 0.0 and lng == 0.0)


_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    # PWA 清单必须用这个 type，Chrome 认它；用 application/json 也能解析，
    # 但规范里的媒体类型是 application/manifest+json，别赌浏览器宽容。
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".png": "image/png",
    # 景点配图（FR-51）落在 web/assets/spots/。**少了这几行，图就是 404** ——
    # resolve_static() 的第二道闸是"后缀必须在白名单里"，.jpg 不在就等于
    # "文件明明在磁盘上，服务却不发"。`.avif` / `.webp` 也要有：百科图床带
    # f_auto，同一个 URL 可能回 webp 或 avif。
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".gif": "image/gif",
}

#: 一次最多解析多少个地名。``place/v1/search`` 个人开发者日额度只有 200 次
#: （见 docs/数据来源策略.md），一次行程排 9 个点就吃掉 4.5% —— 必须设上限，
#: 而且前端会先用工具结果里已有的坐标，只为"确实没有坐标的点"发起请求。
MAX_GEOCODE_PLACES = 12

#: 折线缓存最多留多少段。一次行程十几段，256 条足够覆盖多次刷新；
#: 不设上限的话，长时间开着页面会一直涨（每段几十个点的 JSON 也不小）。
MAX_PATH_CACHE = 256

#: ``/api/route`` 认的模式。**公交不在里面**：``directionlite/v1/transit`` 的
#: ``steps`` 结构与驾车不同，折线要另外解析一层 —— 见 ``_baidu.PATH_MODES``。
ROUTE_PATH_MODES: tuple[str, ...] = ("driving", "walking", "riding")

#: 演示模式下对外显示的"模型名"。
#:
#: 不沿用 ``config.model`` 的理由：徽章上并排写着 ``deepseek-v4-flash`` 和
#: 「演示模式（假模型）」，第一眼读起来是"我在用 deepseek，只是走了演示" ——
#: 实际上一个模型都没调用，回复全来自固定脚本。
#: **把真模型名摆在假模型旁边，等于没说清。** 所以演示模式换一个不会引起误解的标签。
DEMO_MODEL_LABEL = "FakeLLM（脚本回放）"


class AgentSession:
    """一个进程内的 Agent 会话，把事件分发给所有打开的页面。

    **关键点：事件分发必须线程安全。**
    ``harness.run()`` 在后台线程里跑，而 SSE 推送在另一个线程；两边通过
    一个队列列表交接，加锁保护。订阅者抛异常不能让 Agent 崩掉 ——
    这与 ``EventBus`` 的既有约定一致。
    """

    def __init__(self, config: Config, *, demo: bool = False) -> None:
        self.config = config
        self.demo = demo
        self.registry = build_default_registry()
        self.bus = EventBus()
        self.bus.subscribe(self._on_event)

        self._lock = threading.Lock()
        self._queues: list[queue.Queue] = []
        self._busy = False
        self.session_id = new_session_id()
        self.store = SessionStore("sessions")

        # 地名 -> 坐标的进程内缓存。**失败也缓存**：腾讯 POI 的日额度很少
        # （个人开发者 place/v1/search 只有 200 次），一个查不到的地名如果
        # 每次刷新页面都重试，很快就把额度磨光。
        self._geo_cache: dict[tuple[str, str], dict] = {}
        self._geo_lock = threading.Lock()

        # 路线折线的进程内缓存。键是 ``(mode, from, to)`` —— 带 mode，
        # 否则同一对坐标的驾车折线会被当成步行返回（两者形状一样，肉眼未必看得出）。
        self._path_cache: dict[tuple[str, str, str], dict] = {}
        self._path_lock = threading.Lock()

        self.llm = self._make_llm() if demo else LLMClient(config)
        self.harness = AgentHarness(self.llm, self.registry, config, bus=self.bus)

    # ------------------------------------------------------------------
    # 造模型
    # ------------------------------------------------------------------

    def _make_llm(self) -> FakeLLM:
        """演示脚本：调几个真实工具，再给答案 —— 走完整条 LLM->Tool->LLM。

        刻意让首日 ``arrive_time=11:30``、末日 ``depart_time=14:00``：这样首日上午
        与末日午后会被 ``plan_itinerary`` **整段撤掉**，页面上能直接看到
        "排不了 + 原因"长什么样。演示要演的是边界情况，不是最顺的那条路。

        酒店报价只在配了地图 Key 时才排进脚本：没 Key 时那个工具必然返回错误，
        把它塞进脚本只会在事件流里留一条红色的失败记录，对新用户不友好。
        """
        today = date.today()
        checkin = (today + timedelta(days=3)).isoformat()
        checkout = (today + timedelta(days=6)).isoformat()

        llm = (
            FakeLLM()
            .push_tool("get_weather", {"location": "成都", "days": 3})
            .push_tool(
                "plan_itinerary",
                {
                    "destination": "成都",
                    "days": 3,
                    "interests": ["自然", "美食"],
                    "must_see": [
                        "宽窄巷子",
                        "成都大熊猫繁育研究基地",
                        "武侯祠",
                        "锦里",
                        "春熙路",
                        "人民公园",
                    ],
                    "arrive_time": "11:30",
                    "depart_time": "14:00",
                },
            )
            .push_tool(
                "estimate_budget",
                {"destination": "成都", "days": 3, "travelers": 2},
            )
        )

        if _geo.has_any_key():
            llm = llm.push_tool(
                "search_hotels",
                {
                    "city": "成都",
                    "area": "宽窄巷子",
                    "checkin": checkin,
                    "checkout": checkout,
                    "guests": 2,
                    "rooms": 1,
                },
            )

        return llm.push_final(
            "成都未来三天多云转晴，适合出行。"
            "两人三日预算约 2600 元（含住宿、餐饮、市内交通与门票），"
            "略低于你给的 3000 元上限，可以留出一点余量给火锅。\n\n"
            "行程按你 11:30 落地、最后一天 14:00 出发排：首日上午和末日午后"
            "都排不进去，已经整段撤掉（「行程」面板里能看到原因）。\n\n"
            "酒店报价是演示数据，实际房价与房态请以官方页面为准。"
        )

    def _reset_demo_script(self) -> None:
        """演示模式下每次提问都重放同一条脚本，并**清空对话历史**。

        两个坑，都踩过：

        1. 不清 ''FakeLLM'' 的队列，第二次提问就会掉进 ``fallback_final`` ——
           演示时看起来像"Agent 不调工具了"；
        2. 只清队列、不清历史，第二次提问会因为**相同工具 + 相同参数**命中
           ``Harness`` 的死循环保护（``_call_counts`` 是跨轮累积的），
           页面上会看到 ``loop_detected`` 然后直接收尾 —— 演示脚本越"标准"，
           第二次演示就越容易撞上。

        演示的脚本是固定的，历史累积没有任何价值，所以这里连同 ``harness``
        一起重置；真实模型模式下**不动历史**（多轮上下文是它的核心能力）。
        """
        if self.demo:
            self.harness.reset()
            self.llm = self._make_llm()
            self.harness.llm = self.llm

    # ------------------------------------------------------------------
    # 事件分发
    # ------------------------------------------------------------------

    def _on_event(self, event) -> None:
        """EventBus 订阅者：把事件塞进每个打开的页面队列。"""
        line = event.to_json()
        with self._lock:
            for q in list(self._queues):
                try:
                    q.put_nowait(line)
                except queue.Full:
                    try:
                        q.get_nowait()  # 丢最旧的
                        q.put_nowait(line)
                    except queue.Empty:
                        pass

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=_QUEUE_MAX)
        with self._lock:
            self._queues.append(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            if q in self._queues:
                self._queues.remove(q)

    # ------------------------------------------------------------------
    # 跑一轮
    # ------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        return self._busy

    def ask(self, text: str) -> str:
        """同步跑一轮（调用方负责放到后台线程里，否则会阻塞 HTTP 响应）。"""
        self._busy = True
        try:
            self._reset_demo_script()  # 演示模式：每次重放脚本
            answer = self.harness.run(text)
        except LLMError as exc:
            answer = f"[模型调用失败] {exc}"
            self._on_event(
                _make_error_event(f"模型调用失败：{exc}。请检查网络与 .env。")
            )
        except Exception as exc:  # noqa: BLE001
            answer = f"[内部错误] {type(exc).__name__}: {exc}"
            self._on_event(_make_error_event(f"{type(exc).__name__}: {exc}"))
        finally:
            self._busy = False
        return answer

    def reset(self) -> None:
        self.harness.reset()
        self.session_id = new_session_id()

    # ------------------------------------------------------------------
    # 供页面初始加载的状态
    # ------------------------------------------------------------------

    def state(self) -> dict:
        return {
            "model": DEMO_MODEL_LABEL if self.demo else self.config.model,
            "session_id": self.session_id,
            "demo": self.demo,
            "tools": [
                {"name": spec.name, "description": spec.description}
                for spec in self.registry.specs()
            ],
            # 这里**只能**是百度**浏览器端** AK：底图换成了百度 JS API GL（BMapGL），
            # 它要的是浏览器端 AK。服务端 AK（BAIDU_MAP_AK）绝对不能下发 ——
            # 那把绑的是 IP 白名单，泄露出去等于把配额送给任何打开页面的人；
            # 而且它调不动 JS API（会报 203 APP 类型错误）。
            #
            # 浏览器端 AK 交给前端本来就是它的正常用法，但这个服务默认只绑
            # 127.0.0.1。一旦用 --lan 开放到局域网，同网段的任何设备都能拿到它 ——
            # 所以要去控制台把它 Referer 白名单配成 * 或本机地址
            # （见 docs/如何运行.md §2.9）。
            "map_key": _baidu.get_js_key(),
        }

    # ------------------------------------------------------------------
    # 一段路线的折线（只给地图画线用）
    # ------------------------------------------------------------------

    def route_path(self, mode: str, origin: str, destination: str) -> dict:
        """``GET /api/route`` 的业务实现：返回某一段的真实路径点。

        ## 失败也缓存

        ``_geo_cache`` 的同一套理由：一个 Key 配错、或某对坐标百度算不出路线时，
        页面每刷新一次就打一遍，既磨配额又慢。缓存的是**结论**（含失败），
        不是"这次能不能成功"。

        ## 为什么不进模型上下文

        这个方法与 ``plan_route`` **互相独立**：``plan_route`` 给模型「距离 + 耗时」，
        这里给前端「几何」。折线一条一两百个点，塞进工具结果就是几万 token 的噪音，
        而模型根本不看坐标。
        """
        mode = str(mode or "").strip() or "driving"
        cache_key = (mode, origin, destination)
        with self._path_lock:
            hit = self._path_cache.get(cache_key)
            if hit is not None:
                result = dict(hit)
                result["cached"] = True
                return result

        result = self._fetch_route_path(mode, origin, destination)
        with self._path_lock:
            if len(self._path_cache) >= MAX_PATH_CACHE:
                # 先进先出就够：这里不是热路径，没必要做 LRU 计数器
                self._path_cache.pop(next(iter(self._path_cache)))
            self._path_cache[cache_key] = dict(result)
        result["cached"] = False
        return result

    def _fetch_route_path(self, mode: str, origin: str, destination: str) -> dict:
        """真正发请求的那一步（**唯一**联网的地方，测试直接换掉它）。

        失败一律返回 ``ok=False`` + 机器可读的 ``reason``，让前端能分支：
        ``no_key`` / ``quota_exhausted`` / ``config_error`` / ``network_error`` /
        ``no_geometry`` / ``unsupported``。全部失败都只是"这段退回直线"，
        **不整块报错** —— 地图能画多少画多少。
        """
        if mode not in ROUTE_PATH_MODES:
            return {
                "ok": False,
                "reason": "unsupported",
                "error": f"折线暂不支持 {mode}（公交只给距离与耗时）",
            }
        if not _geo.path_available():
            # **不能用 has_any_key()**：腾讯/高德没有折线能力，只配它们时
            # "地图可用"成立但"画真实路线"不成立，混成一个闸会把"没配百度"
            # 误报成 network_error —— 用户会去查网络。
            return {
                "ok": False,
                "reason": "no_key",
                "error": (
                    "折线只有百度地图提供（BAIDU_MAP_AK），当前没有可用的折线源；"
                    "地图仍会显示点与示意连线。"
                ),
            }

        payload, request_error = _geo.route_path(mode, origin, destination)
        if request_error:
            return {
                "ok": False,
                "reason": "network_error",
                "error": f"路线请求失败（{request_error}）",
            }
        if payload is None:
            return {
                "ok": False,
                "reason": "unexpected_response",
                "error": "路线接口没有返回内容。",
            }

        message, hint = _geo.check_status(payload)
        if message:
            return {
                "ok": False,
                "reason": _geo.outcome_of(payload) or "unexpected_response",
                "error": message,
                "hint": hint,
            }

        points = (payload.get("result") or {}).get("path") or []
        if not isinstance(points, list) or len(points) < 2:
            return {
                "ok": False,
                "reason": "no_geometry",
                "error": "这一段接口成功但没有路径点（可能两地之间没有可驾车/步行的路）。",
            }
        return {
            "ok": True,
            "mode": mode,
            "source": _geo.source_name(payload),
            "points": points,
        }

    # ------------------------------------------------------------------
    # 地名 -> 坐标（只给地图打点用）
    # ------------------------------------------------------------------

    def geocode_places(self, city: str, places: list[str]) -> dict:
        """把行程里的地名批量解析成 GCJ-02 坐标。

        为什么放在 web 层而不是加进 ``plan_itinerary``：那个工具是**纯本地纯函数**，
        一条"不联网"的断言守着它，加进网络调用就等于把可离线验证的性质弄丢了
        （架构 D-7 / 契约 6.8）。坐标只是为了"画在地图上"，属于表现层职责。

        每个地名先查 ``place/v1/search``（景点名用 POI 搜索比地理编码准），
        没命中再退到 ``geocoder``。两条都失败就如实告诉前端"这个点没有坐标" ——
        地图少一个点没关系，编一个坐标会把人指到错误的地方。
        """
        city = str(city or "").strip()
        if not city:
            return {"ok": False, "error": "缺少城市名，无法解析坐标。", "points": []}

        wanted: list[str] = []
        for raw in places or []:
            name = str(raw or "").strip()
            if name and name not in wanted:
                wanted.append(name)
        if not wanted:
            return {"ok": True, "points": []}

        truncated = len(wanted) > MAX_GEOCODE_PLACES
        wanted = wanted[:MAX_GEOCODE_PLACES]

        points: list[dict] = []
        for name in wanted:
            points.append(self._resolve_one(city, name))

        result: dict[str, Any] = {
            "ok": True,
            "city": city,
            "points": points,
            "truncated": truncated,
        }
        if truncated:
            result["hint"] = (
                f"一次最多解析 {MAX_GEOCODE_PLACES} 个地名（配额保护），"
                "其余请缩小范围后再试。"
            )
        return result

    def _resolve_one(self, city: str, name: str) -> dict:
        cache_key = (city, name)
        with self._geo_lock:
            hit = self._geo_cache.get(cache_key)
            if hit is not None:
                return dict(hit)

        resolved = self._lookup_coords(city, name)
        with self._geo_lock:
            self._geo_cache[cache_key] = resolved
        return dict(resolved)

    def _lookup_coords(self, city: str, name: str) -> dict:
        """真正发请求的那一步（**唯一**联网的地方，测试直接换掉它）。

        ## 为什么先地理编码、后 POI 搜索（顺序是配额决定的）

        腾讯的额度**按接口分池**：``geocoder/v1`` 6000 次/日，而
        ``place/v1/search`` 个人开发者只有 **200 次/日**。原来这里先打 POI
        搜索（"景点名用 POI 更准"），于是一次三日游排 9 个点就吃掉 4.5%，
        刷新几次页面、跑两遍验收就见底 —— 用户实测过"测试时配额很快就用完了"
        （2026-10-18）。

        现在反过来：**先用 6000 池的地理编码**（带上城市前缀，足够消歧），
        POI 只做兜底。代价是景点名的匹配精度略降（同城内偏差对"地图打点"
        无影响），换来的是日常使用几乎不碰那 200 次的池子。

        POI 自己还有第二道闸：``_baidu._call`` 里额度类错误（4/301/302）熔断后
        当天不再重试。

        ## 走门面（2026-10-19 改为百度单源）

        这两步都走门面 ``_geo``（当前 ``PROVIDERS = ("baidu",)``）。缓存
        ``self._geo_cache`` 与源无关 —— 百度接口用 ``ret_coordtype=gcj02``
        返回的就是 GCJ-02，与内部口径一致，缓存不会被坐标系污染。
        """
        if not _geo.has_any_key():
            return {
                "name": name,
                "error": (
                    "未配置任何地图 Key（BAIDU_MAP_AK / TENCENT_MAP_KEY / AMAP_KEY），"
                    "地图无法取坐标。"
                ),
            }

        # 第一优先：正地理编码。地址串拼上城市，否则"人民公园"会被解析到别的城市。
        payload, request_error = _geo.geocode(f"{city}{name}")
        if request_error is None and payload:
            message, _hint = _geo.check_status(payload)
            if not message:
                location = ((payload or {}).get("result") or {}).get("location") or {}
                point = _point_from_poi(name, {"location": location})
                if point:
                    return point

        # 兜底：POI 搜索。地名太泛、或编码没命中时用（200/日 的池子，只在这时碰）。
        payload, request_error = _geo.poi_search(name, f"region({city},0)", page_size=1)
        if request_error:
            return {"name": name, "error": f"坐标解析失败（{request_error}）"}
        message, _hint = _geo.check_status(payload)
        if message:
            return {"name": name, "error": f"坐标解析失败（{message}）"}
        items = (payload.get("data") or [])
        if isinstance(items, list) and items:
            point = _point_from_poi(name, items[0])
            if point:
                return point
        return {"name": name, "error": "没有匹配到该地点"}


def _point_from_poi(name: str, item: Any) -> Optional[dict]:
    """从 POI 条目里取 ``{"name","lat","lng"}``；没有坐标返回 ``None``。

    前端地图只认 ``lat`` / ``lng`` 两个数，坐标格式在这里就归一好 ——
    别指望浏览器去猜 ``"30.6,104.0"`` 和 ``{"lat":..,"lng":..}`` 哪个是哪个
    （项目里这两种形态**都真实存在**：``find_stay`` 给对象、``search_hotels``
    给字符串，见契约 6.5 / 6.7）。
    """
    if not isinstance(item, dict):
        return None
    location = item.get("location")
    lat = lng = None
    if isinstance(location, dict):
        lat, lng = location.get("lat"), location.get("lng")
    elif isinstance(location, str) and "," in location:
        left, _, right = location.partition(",")
        lat, lng = left.strip(), right.strip()
    try:
        lat_f, lng_f = float(lat), float(lng)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat_f <= 90 and -180 <= lng_f <= 180):
        return None
    return {"name": name, "lat": round(lat_f, 6), "lng": round(lng_f, 6)}


def resolve_static(rel: str) -> Optional[Path]:
    """把请求路径映射到 ``web/`` 下的真实文件；不合法返回 ``None``。

    **两道闸，缺一不可**：

    1. 后缀白名单（``_CONTENT_TYPES``）—— 这个服务只需要会发 html / js / css；
    2. ``resolve()`` 之后再判是否仍在 ``web/`` 里 —— ``web/../../.env``
       resolve 完落在 ``web/`` 外面。

    单独靠第 1 道不够：``sessions/*.json`` 的后缀在白名单里，不判前缀就等于
    把用户的对话记录公开了。单独靠第 2 道也不够：同目录下就躺着 ``.env``
    （里面有两把 Key）。**两道一起才成立**。

    做成纯函数是为了能脱离 HTTP 单独断言 —— 走真实请求时，``.env`` / ``.py``
    会先被后缀白名单挡掉，路径检查那一行其实**从来没被覆盖到**（踩过）。
    """
    if not rel:
        return None
    try:
        base = WEB_DIR.resolve()
        target = (base / rel).resolve()
    except (OSError, ValueError):
        return None
    if _CONTENT_TYPES.get(target.suffix.lower()) is None:
        return None
    if not target.is_relative_to(base) or not target.is_file():
        return None
    return target


def _make_error_event(message: str):
    """构造一个 error 事件（复用 events.Event，保证格式统一）。"""
    from agent_harness.events import Event

    return Event(type="error", step=0, payload={"message": message})


# ======================================================================
# 局域网（6C.12）：IP、二维码
# ======================================================================


def local_ip() -> str:
    """取本机在局域网里的 IP；取不到返回空串。

    ``connect`` 到公网地址用的是 UDP —— **不会真的发包**，只是让内核
    选一条出口路由，从而告诉我们"本机在那个网段里的地址是哪个"。
    这比 ``gethostbyname(gethostname())`` 可靠：后者在多网卡（虚拟网卡、
    WSL、Docker）的机器上经常返回一个手机根本连不上的地址，甚至 127.0.0.1。
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("8.8.8.8", 80))
            address = sock.getsockname()[0]
            if address and not address.startswith("127."):
                return address
    except OSError:
        pass
    try:
        address = socket.gethostbyname(socket.gethostname())
        return "" if address.startswith("127.") else address
    except OSError:
        return ""


def qr_block(url: str) -> str:
    """把地址渲染成终端二维码；出错就返回空串（**绝不因为装饰而启动失败**）。"""
    try:
        from agent_harness import qr

        return qr.render_ascii(qr.matrix(url))
    except Exception:  # noqa: BLE001
        return ""


# ======================================================================
# HTTP 层
# ======================================================================


class Handler(BaseHTTPRequestHandler):
    session: AgentSession  # 由 serve() 注入

    # 别把访问日志刷到终端，演示时太吵；真要调试可改这里
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass

    def handle_one_request(self) -> None:
        """吞掉"浏览器关页面"这类正常断连。

        SSE 是长连接，用户切个 tab、刷新一下、按 Ctrl-C，服务端都会拿到
        ``ConnectionResetError`` / ``ConnectionAbortedError``。``BaseHTTPRequestHandler``
        默认会把它们当**未处理异常**打到 stderr，一次演示能刷出一屏 traceback ——
        看起来像服务坏了，其实只是页面关了。
        """
        try:
            super().handle_one_request()
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError):
            self.close_connection = True

    # ------------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        path = unquote(self.path.split("?", 1)[0])
        if path == "/api/state":
            self._send_json(self.session.state())
        elif path == "/api/events":
            self._send_sse()
        elif path == "/api/route":
            self._handle_route()
        elif path in ("/", "/index.html"):
            self._send_static("index.html")
        else:
            # 其余一律当静态资源处理（白名单后缀 + 目录穿越防护）
            self._send_static(path.lstrip("/"))

    # ------------------------------------------------------------------
    def do_POST(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/ask":
            self._handle_ask()
        elif path == "/api/geocode":
            self._handle_geocode()
        elif path == "/api/reset":
            self.session.reset()
            self._send_json({"ok": True})
        else:
            self.send_error(404, "Not Found")

    # ------------------------------------------------------------------
    def _handle_ask(self) -> None:
        if self.session.busy:
            self._send_json({"ok": False, "error": "上一条还在处理中，请稍候。"}, 409)
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            self._send_json({"ok": False, "error": "请求体不是合法 JSON。"}, 400)
            return

        text = str(payload.get("text") or "").strip()
        if not text:
            self._send_json({"ok": False, "error": "问题不能为空。"}, 400)
            return

        # 立刻返回，让浏览器靠 SSE 收后续事件；真正的 run 放到后台线程
        self._send_json({"ok": True, "accepted": True})

        def worker() -> None:
            self.session.ask(text)

        threading.Thread(target=worker, daemon=True).start()

    def _handle_geocode(self) -> None:
        """POST /api/geocode  {"city": "...", "places": ["宽窄巷子", ...]}

        只读、幂等、无副作用 —— 页面刷新重放行程卡片时可以放心再调一次
        （命中进程内缓存，不会再打腾讯）。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            payload = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            self._send_json({"ok": False, "error": "请求体不是合法 JSON。", "points": []}, 400)
            return

        if not isinstance(payload, dict):
            self._send_json({"ok": False, "error": "请求体应为对象。", "points": []}, 400)
            return

        city = str(payload.get("city") or "").strip()
        places = payload.get("places")
        if not isinstance(places, list):
            places = []

        self._send_json(self.session.geocode_places(city, places))

    def _handle_route(self) -> None:
        """GET /api/route?mode=driving&from=30.65,104.06&to=30.66,104.07

        ``from`` / ``to`` 一律 **``纬度,经度``**，与 ``plan_route`` 的入参一致。
        而地图接口返回的折线是 **``经度,纬度``**（在 ``_baidu.parse_path`` 里换掉）。
        一进一出顺序相反是这条链上最容易犯的错，所以这里**只认一种写法**，
        并且靠范围校验兜住最常见的搞反（把 104 当纬度会立刻被 ``>90`` 拦下）。
        """
        query = parse_qs(urlparse(self.path).query)
        mode = (query.get("mode") or ["driving"])[0]
        start = (query.get("from") or [""])[0]
        end = (query.get("to") or [""])[0]

        if not _is_latlng(start) or not _is_latlng(end):
            self._send_json(
                {
                    "ok": False,
                    "reason": "bad_request",
                    "error": "from / to 需要「纬度,经度」，例如 from=30.65,104.06&to=30.66,104.07",
                },
                400,
            )
            return
        self._send_json(self.session.route_path(mode, start, end))

    # ------------------------------------------------------------------
    def _send_static(self, rel: str) -> None:
        """发送 ``web/`` 下的静态资源（路径校验在 ``resolve_static`` 里）。"""
        target = resolve_static(rel)
        if target is None:
            self.send_error(404, "Not Found")
            return
        content_type = _CONTENT_TYPES[target.suffix.lower()]
        try:
            body = target.read_bytes()
        except OSError:
            self.send_error(404, "Not Found")
            return

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_sse(self) -> None:
        """SSE 长连接：把事件逐条推给浏览器。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        q = self.session.subscribe()
        try:
            # 先送一个注释行，告诉浏览器"连上了"
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while True:
                try:
                    line = q.get(timeout=15.0)
                except queue.Empty:
                    self.wfile.write(b": keepalive\n\n")  # 心跳，防中间层掐断
                    self.wfile.flush()
                    continue
                data = f"data: {line}\n\n".encode("utf-8")
                self.wfile.write(data)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # 页面关了，正常
        finally:
            self.session.unsubscribe(q)


# ======================================================================
# 启动
# ======================================================================


def build_session(*, demo: bool) -> AgentSession:
    if demo:
        return AgentSession(Config(api_key="demo-key"), demo=True)
    config = Config.from_env(str(ROOT / ".env"))
    return AgentSession(config, demo=False)


class DemoServer(ThreadingHTTPServer):
    """Windows 上必须关掉 ``SO_REUSEADDR`` 的"抢占"语义。

    Python 的 ``HTTPServer`` 默认 ``allow_reuse_address = 1``。在 Unix 上这只让
    TIME_WAIT 的端口能立刻重用；**在 Windows 上它等于允许两个进程同时绑同一个
    端口**，而且请求大概率落到**先启动**的那个。

    后果非常隐蔽：改完代码再双击启动器，新进程正常起来了、也不报错，但页面上的
    每个请求仍然由那个还活着的旧进程处理 —— 看起来就是"我明明改了却没生效"。
    2026-11-02 踩过一次：8000 上有 15:17 与 16:00 两个实例，公交线路的新解析
    明明写好了，回答却仍然是旧版"接口没有返回线路"。

    所以 Windows 下改成"第二个直接启动失败"，把隐性错乱变成一句明确报错。
    """

    allow_reuse_address = not sys.platform.startswith("win")


def serve(
    port: int,
    *,
    demo: bool,
    open_browser: bool = False,
    host: str = "127.0.0.1",
    show_qr: bool = True,
) -> int:
    try:
        session = build_session(demo=demo)
    except ConfigError as exc:
        print(str(exc))
        return 2

    Handler.session = session
    # 默认只绑回环：**局域网可达是一个显式的选择，不是默认值**。
    # 这台机器上躺着两把 Key（大模型 + 百度浏览器端 AK），默认开放等于默默交出去。
    lan = host not in ("127.0.0.1", "localhost")
    # ThreadingHTTPServer 的构造函数里就已经 bind + activate —— 也就是说这一行之后
    # 端口真的在监听了。浏览器必须**在这之后**才打开，否则会先看到一个"无法连接"。
    try:
        httpd = DemoServer((host, port), Handler)
    except OSError as exc:
        # Windows 上不再允许抢占（见 DemoServer），所以这里会真的报出来。
        # 与其让用户对着一个"看起来正常、其实是旧代码"的页面发愣，不如直接停下说清楚。
        print(f"[启动失败] 端口 {port} 已被占用，无法启动新实例：{exc}")
        print("  多半是上一次双击的窗口还开着 —— 那个进程用的是它启动时的旧代码。")
        print("  关掉它再双击本文件即可；或换个端口：")
        print(f'    "{sys.executable}" web_server.py --port {port + 1} --open')
        return 3
    # 绑 0.0.0.0 时回环照样通；绑某一块具体网卡（--host 192.168.1.5）时，
    # 127.0.0.1 **连不上** —— 那种情况下地址必须显示成绑定的那个，否则 --open 会打开一个死链。
    wildcard = host in ("0.0.0.0", "", "::")
    url = f"http://127.0.0.1:{port}" if (wildcard or not lan) else f"http://{host}:{port}"
    mode = "假模型（--demo，不需要 Key）" if demo else "真实模型"
    print("=" * 60)
    print("旅游 LLM Agent Harness —— 网页演示")
    print("=" * 60)
    print(f"地址   : {url}")
    if demo:
        print(f"模型   : {DEMO_MODEL_LABEL}（{mode}）")
    else:
        print(f"模型   : {session.config.model}（{mode}）")
    print(f"工具   : {len(session.registry.names())} 个")
    print(f"装配   : {('局域网' if lan else '仅本机')}（{host}:{port}）")

    if lan:
        # 绑具体网卡时，那块网卡的地址就是 url，不必再解析一遍
        address = host if not wildcard else local_ip()
        lan_url = url if not wildcard else (f"http://{address}:{port}" if address else "")
        if lan_url and lan_url != url:
            print(f"局域网 : {lan_url}")  # 与"地址"同一行时不重复打
        elif not lan_url:
            print("局域网 : 没取到本机 IP（可能没连网络）。手机请手动输入本机地址。")
        if lan_url and show_qr:
            block = qr_block(lan_url)
            if block:
                print("\n手机扫码打开（同一 Wi-Fi）：\n")
                print(block)
                print()
        print(
            "注意   : 已开放到局域网 —— 同网段的设备都能拿到浏览器端那把百度 AK。\n"
            "         去百度控制台给它配 Referer 白名单再用（docs/如何运行.md §2.8/§2.9）。"
        )

    print("停止   : Ctrl-C")
    print("=" * 60)
    # 立刻刷出去。终端里本来就是行缓冲，但被重定向到文件时是块缓冲 ——
    # 那样"手机扫码"那一段会卡到进程结束才出现，等于没打。
    sys.stdout.flush()

    if open_browser:
        # 失败也不影响服务本身（比如无图形界面的环境）。
        try:
            import webbrowser

            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        httpd.server_close()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    demo = "--demo" in argv
    port = 8000
    if "--port" in argv:
        try:
            port = int(argv[argv.index("--port") + 1])
        except (IndexError, ValueError):
            print("--port 后面要跟一个端口号，例如 --port 8080")
            return 2

    host = "0.0.0.0" if "--lan" in argv else "127.0.0.1"
    if "--host" in argv:
        try:
            host = argv[argv.index("--host") + 1]
        except IndexError:
            print("--host 后面要跟一个绑定地址，例如 --host 0.0.0.0")
            return 2

    return serve(
        port,
        demo=demo,
        open_browser="--open" in argv,
        host=host,
        show_qr="--no-qr" not in argv,
    )


if __name__ == "__main__":
    raise SystemExit(main())
