"""run 管理：一次提问 = 一个 run。

三件事必须同时发生，且顺序不能错：

1. **事件落库**（``events`` 表）—— 页面刷新、断线重连、跨天复盘都靠它；
2. **事件广播**（内存队列 → SSE）—— 实时进度；
3. **结果归档**（``messages`` / ``artifacts`` / ``citations``）—— 前端选项卡的数据源。

**为什么 run 跑在工作线程**：``AgentHarness.run()`` 是同步阻塞的，一次真实行程
要 20~60 秒。放事件循环里会卡死所有人的 SSE。所以用线程跑，事件通过
``loop.call_soon_threadsafe`` 送回事件循环 —— 这是 asyncio 里唯一安全的跨线程入口。

**为什么 harness 要按会话缓存**：多轮上下文在 ``harness.messages`` 里。每次重新
构造就得把历史从库里读回来；更糟的是，模型会"忘记"上一轮说过什么（上下文断了）。
缓存 Map 有上限，超了丢最久未用的那个，下次用时从库恢复纯文本历史。
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from agent_harness import AgentHarness, Config as AgentConfig, EventBus, LLMClient
from agent_harness import cancellation, photo_gate, photo_refs
from agent_harness.models import Message
from agent_harness.tools import build_default_registry

from app import memory, persona, store
from app.config import AppConfig, ROOT
from app.project import (
    RunAccumulator,
    apply_budget_suggestions,
    artifact_from_tool,
    citations_from_tool,
)

__all__ = ["RunManager", "Busy", "manager"]

#: 同一个进程里保留几个会话的上下文。2 GiB 的线上容器里 50 个 harness 会把
#: 历史消息、工具对象常驻在内存里；留 4 个最热的会话足够接上话，
#: 其余会话下次用时再从库里恢复纯文本历史。
HARNESS_CACHE = 4

#: 整个进程同时最多跑几个 run。名额满了直接 409，让用户稍后再发。
#:
#: 2026-12-20 起曾是 1：当时担心「一个 run 起 Chromium 几百 MB，并发两个把 2 GiB
#: 机器拖死」，结果用户开第二个聊天就撞「系统正忙」（2026-12-21 线上）。实际上：
#:   - 浏览器渲染另有 ``fetch_js._BROWSER_SLOTS = 1`` 全局串行闸，同一时刻只会
#:     有一个 Chromium，占内存的大头已经被单独锁住；
#:   - 纯文字问答主要是等 LLM 流式返回（网络 I/O），2 核 2 GiB 同时跑 3 个很轻。
#: 所以放到 3：一个人多开、或两三个人同时问都能接住；第 4 个并发才 409。
#: 这台机器再往上加之前先看监控（内存峰值、409 次数、browser busy 次数）。
MAX_CONCURRENT_RUNS = 3

#: 单轮 run 的总时长上限（秒）。到点自动置 stop_requested，harness 在下一次
#: 模型/工具调用前检查 should_stop 并停下收尾；0 表示不限。
RUN_TIMEOUT_S = 240

#: SSE 最后一个订阅者断开后，无人看的 run 再等这么多秒就自动停止；期间用户
#: 刷新/重连会取消定时器。避免用户关了页面任务还在后台空转烧 CPU。
IDLE_STOP_GRACE_S = 60

#: 从库里恢复多少条历史（倒序取最近 N 条）。20 条 ≈ 10 轮，足够接上话。
HISTORY_LIMIT = 20

#: 单个 SSE 订阅者的队列上限。超了丢最旧的一条 —— 图表进度条丢一帧无所谓，
#: 但绝不能因为某个卡住的页面把 run 线程堵死。
QUEUE_MAX = 500

#: 正文里的本地配图。只认同源 ``/assets/spots/``：外链图既没下载也没法判重。
_IMG_RE = re.compile(r"/assets/spots/([A-Za-z0-9._%-]+)")


class Busy(Exception):
    """同一会话已有 run 在跑，或全局并发名额已满。"""

    def __init__(self, key: str = "", reason: str = "conversation") -> None:
        super().__init__(key)
        self.reason = reason


def _location_note(location: dict[str, Any] | None) -> str:
    """把前端带上来的定位翻成一句**只给模型看**的附言。

    2026-12-15 加：用户点「用当前位置」后，浏览器定位随消息 POST 上来。
    这里不直接改库里的消息，也不改界面显示 —— 位置是"此刻"的信息：
    刷新后这条消息还是用户原话，下一轮不带就自然失效，不会被当成长久记忆。
    坐标已在前端转成 GCJ-02（与腾讯地图同源），逆地址解析在 api 层做过。
    """
    if not location:
        return ""
    try:
        lat = float(location.get("lat"))
        lng = float(location.get("lng"))
    except (TypeError, ValueError):
        return ""
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
        return ""
    try:
        acc = int(round(float(location.get("accuracy") or 0)))
    except (TypeError, ValueError):
        acc = 0
    # 地名来自逆地理接口，可能夹换行或超长；压成一行并截断，别把提示词撑歪
    label = " ".join(str(location.get("label") or "").split())[:80]

    bits = [f"纬度 {lat:.5f}、经度 {lng:.5f}（GCJ-02，与腾讯地图同源）"]
    if label:
        bits.append(f"逆地址解析为「{label}」")
    if acc > 0:
        bits.append(f"定位误差约 {acc} 米")
    return (
        "\n\n[本条消息附带位置] 用户点了「更新当前位置」，把浏览器定位随这条消息带上了："
        + "；".join(bits)
        + "。用户问「我在哪 / 从我这出发 / 附近有什么 / 怎么过去」时，"
          "请把它当作他的当前位置并结合地名确认；用户另外说了出发地时，以用户说的为准。"
          "用户问某地离自己多远时，把这对「纬度,经度」传给 mark_location 的 origin，只报直线距离。"
          "不要原样念出经纬度。"
    )


def _with_location(text: str, location: dict[str, Any] | None) -> str:
    """发给模型的用户消息 = 用户原话 + 位置附言（没有位置就原样）。"""
    return text + _location_note(location)


#: 同一段行程（同起终点）短时间内重复提问的窗口（秒）。
#: 2026-12-24 实测：用户连问两次「从现在的位置到遵义」，每轮都重新查了一遍高铁、
#: 重排了一遍路线。10 分钟内同一段行程只算一次 —— 第二次直接提醒看已有结果。
REPEAT_ROUTE_WINDOW_S = 600

#: 重复提问时的固定提醒：不跑模型、不调工具，避免再查一遍车次。
REPEAT_ROUTE_REPLY = (
    "小游已经给出了哦，快去看看吧～\n\n"
    "刚才已经为同一段行程排过路线、查过车次了，右侧「路线」和地图里可以直接看。\n"
    "如果要换出发地、出发时间或者车次，再告诉小游就好。"
)

#: 判断"同一段行程"时先从用户原话里剥掉的泛化词（剩下的就是地名）。
#: 长词优先（排序后替换），避免"路线图"只被剥成"图"。
_ROUTE_NOISE = (
    "我想知道", "我想要", "我要", "我想", "我需要", "需要", "请问", "麻烦",
    "帮我", "帮忙", "小游", "可以", "能不能", "给我", "规划", "安排",
    "查询", "查一下", "查查", "查", "看看", "看一下", "一下",
    "路线图", "路线", "线路", "行程", "全程", "路程",
    "怎么走", "怎么去", "怎么到", "如何去", "怎么",
    "坐高铁", "高铁", "坐火车", "火车", "动车", "地铁", "公交", "高速", "坐",
    "我现在的位置", "现在的位置", "我现在", "当前位置", "这里", "这边",
    "出发", "从", "到", "去", "的", "了", "吧", "呀", "啊", "哈", "呢", "吗",
    "要", "请", "和", "跟",
)

#: 像在问"怎么去 / 给路线"的句子。
_ROUTE_INTENT_RE = re.compile(
    r"路线|线路|行程|全程|怎么去|怎么走|怎么到|规划|高铁|动车|火车|导航|路径|路程"
)

#: 标点与空白不参与判等（"现在的位置→遵义" / "现在的位置 到 遵义"）。
_PUNCT_RE = re.compile(r"[\s，。！？、,.!?:：;；~～…\-—“”\"'（）()]")


def _route_signature(text: str) -> str:
    """剥掉"路线/全程/帮我查一下"这类泛化词，只留地名，用来判断是否同一段行程。"""
    cleaned = _PUNCT_RE.sub("", str(text or ""))
    for word in sorted(_ROUTE_NOISE, key=len, reverse=True):
        cleaned = cleaned.replace(word, "")
    return cleaned


def _route_intent(text: str) -> bool:
    return bool(_ROUTE_INTENT_RE.search(str(text or "")))


def _same_route_text(current: str, previous: str) -> bool:
    """两句用户原话是不是在问同一段行程（同起终点）。

    只做**整句**相等，不做包含：包含会让"遵义"误命中"深圳北到遵义站"，
    把换了出发地的提问也拦成重复。句尾的"站 / 市 / 区 / 县"不算差异
    （"遵义站" = "遵义"）。
    """
    cur = _route_signature(current)
    prev = _route_signature(previous)
    if cur and prev:
        for suffix in ("站", "市", "区", "县"):
            if cur.endswith(suffix) and len(cur) > 1:
                cur = cur[:-1]
            if prev.endswith(suffix) and len(prev) > 1:
                prev = prev[:-1]
        return cur == prev
    # 很短的一句（「要路线」「全程呢」）：两边都在问行程才算同一段
    return _route_intent(current) and _route_intent(previous)


def _repeat_route_reply(user_id: str, conversation_id: str, text: str) -> str:
    """同一段行程在窗口内又问一次 → 返回固定提醒；不是重复返回空串。

    为什么在跑模型前拦：模型看到历史里已经给过路线，往往仍会再调一遍
    plan_route / plan_intercity / search_train。这里按"最近一次出了路线或车次
    的那轮提问"比对，同起终点就完全不再跑模型与工具，直接请用户看已有结果。
    """
    if not _route_intent(text):
        return ""
    now = time.time()
    arts = [
        a
        for kind in ("route", "trains")
        for a in store.list_artifacts(user_id, conversation_id, kind=kind, limit=8)
        if now - float(a.get("created_at") or 0) <= REPEAT_ROUTE_WINDOW_S
    ]
    if not arts:
        return ""
    latest = max(arts, key=lambda a: float(a.get("created_at") or 0))
    latest_mid = str(latest.get("message_id") or "")
    if not latest_mid:
        return ""
    rows = list(reversed(store.list_messages(user_id, conversation_id, limit=40)))
    previous = ""
    for row in rows:
        if row.get("id") == latest_mid:
            break
        if row.get("role") == "user":
            previous = str(row.get("content") or "")
    if not previous:
        return ""
    return REPEAT_ROUTE_REPLY if _same_route_text(text, previous) else ""


@dataclass
class Run:
    run_id: str
    conversation_id: str
    user_id: str
    assistant_message_id: str
    started_at: float = field(default_factory=time.time)
    stop_requested: bool = False
    cancelled: threading.Event = field(default_factory=threading.Event)
    finishing: bool = False
    timed_out: bool = False
    acc: RunAccumulator | None = None
    citations: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)


def _remember_shown_photos(run: "Run", answer: str) -> None:
    """把这一轮**正文里真的出现**的图记进 ``shown_photos``。

    口径只有一句：用户看到的是回答正文。工具返回过、模型漏抄，就不算看过 ——
    否则下一轮会把用户从没见过的图判成"刚给过"，那正是 2026-11-16 的事故。

    溯源字段（page/title/index）从本轮 ``photos`` 产物里取：那张表本来就有，
    不需要再抓一次页面。
    """
    files = list(dict.fromkeys(_IMG_RE.findall(answer or "")))
    if not files:
        return

    meta: dict[str, dict[str, Any]] = {}
    for art in run.artifacts:
        if str(art.get("kind") or "") != "photos":
            continue
        payload = art.get("payload") or {}
        photos = payload.get("photos") if isinstance(payload, dict) else None
        for photo in photos or []:
            if not isinstance(photo, dict):
                continue
            name = str(photo.get("url") or "").rsplit("/", 1)[-1]
            if name and name not in meta:
                meta[name] = photo

    rows: list[dict[str, Any]] = []
    for name in files:
        photo = meta.get(name) or {}
        # 落库兜底：只登记**真实存在**的本地文件，或本轮 photos 产物确实交付过的
        # 文件。模型自己编出来的文件名既不落盘、也不在任何工具产物里，绝不入表。
        if not photo and not photo_refs.local_photo_exists(name):
            continue
        fp = photo_gate.fingerprint_of({"url": f"/assets/spots/{name}"})
        rows.append(
            {
                "file": name,
                "origin": str(photo.get("origin") or ""),
                "sha1": fp.get("sha1") or "",
                "ahash": fp.get("ahash") or "",
                "dhash": fp.get("dhash") or "",
                "caption": str(photo.get("caption") or photo.get("name") or ""),
                "page": str(photo.get("page") or ""),
                "page_title": str(photo.get("page_title") or ""),
                "page_index": int(photo.get("page_index") or 0),
            }
        )
    store.add_shown_photos(
        run.user_id, run.conversation_id, run.assistant_message_id, rows
    )


class RunManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, Run] = {}
        self._harnesses: "OrderedDict[str, AgentHarness]" = OrderedDict()
        self._subscribers: dict[str, list[asyncio.Queue]] = {}
        self._idle_timers: dict[str, threading.Timer] = {}
        #: 全局并发闸：每个 run 占一个名额，worker 收尾（或线程启动失败）时释放。
        #: 用 BoundedSemaphore 而不是计数器：多释放会直接报错，便于测试抓住漏释放。
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT_RUNS)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._llm: LLMClient | None = None
        self._registry = None
        self._agent_config: AgentConfig | None = None
        self._app_config: AppConfig | None = None

    # ------------------------------------------------------------------ #
    # 生命周期
    # ------------------------------------------------------------------ #

    def configure(self, app_config: AppConfig) -> None:
        self._app_config = app_config
        self._agent_config = AgentConfig.from_env(str(ROOT / ".env"))
        self._llm = LLMClient(self._agent_config)
        self._registry = build_default_registry()

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """记住事件循环，供工作线程回推事件用。"""
        self._loop = loop

    @property
    def ready(self) -> bool:
        return self._llm is not None and self._registry is not None

    # ------------------------------------------------------------------ #
    # 启动 / 停止
    # ------------------------------------------------------------------ #

    def start(
        self,
        user_id: str,
        conversation_id: str,
        text: str,
        location: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """写两条消息、起一个线程，立刻返回。真正的答案靠 SSE 送。

        ``location``：本轮可选的位置（见 ``_location_note``）。**只拼进发给
        模型的那句话**；入库与界面仍然是用户原话，记忆抽取也只读原话。
        """
        if not self.ready:
            raise RuntimeError("RunManager 未初始化：先调用 configure()")

        with self._lock:
            if conversation_id in self._runs:
                raise Busy(conversation_id)
            if not self._slots.acquire(blocking=False):
                # 全局名额已满：不是这一条的问题，而是别的会话在跑。
                raise Busy(conversation_id, reason="system")
            try:
                # **先恢复 harness，再写库**：顺序反了的话，恢复出来的历史里会包含
                # 本轮这条 user 消息，而 ``harness.run()`` 还会再加一次 —— 同一条
                # 提问出现两遍，模型会以为用户催了一次。
                harness = self._harness_for(user_id, conversation_id)

                # 画像与记忆每轮重拼（契约 9）：/me 里刚删掉的那条，这一轮就不能再出现。
                try:
                    harness.set_persona(persona.for_user(user_id))
                except Exception:  # noqa: BLE001 —— 个性化失败不能挡住对话
                    harness.set_persona("")

                user_message = store.append_message(conversation_id, "user", text)

                # run_id 先定下来，并写进 assistant 消息的 meta：前端要靠它把
                # SSE 事件流里的"本轮进度"与"历史回放"分开。否则打开一个跑过十轮
                # 的老会话，页面会把十轮的步骤全画一遍。
                run_id = store.new_id("r")
                assistant = store.append_message(
                    conversation_id,
                    "assistant",
                    "",
                    status="running",
                    meta={"run_id": run_id},
                )

                run = Run(
                    run_id=run_id,
                    conversation_id=conversation_id,
                    user_id=user_id,
                    assistant_message_id=assistant["id"],
                    acc=RunAccumulator(
                        price_in_per_m=(self._app_config.price_in_per_m if self._app_config else 0.0),
                        price_out_per_m=(self._app_config.price_out_per_m if self._app_config else 0.0),
                    ),
                )
                run.acc.started_at = run.started_at
                self._runs[conversation_id] = run
            except BaseException:
                self._runs.pop(conversation_id, None)
                self._slots.release()
                raise

        try:
            threading.Thread(
                target=self._run_in_slot,
                args=(run, harness, _with_location(text, location), text),
                name=f"run-{run.run_id}",
                daemon=True,
            ).start()
        except BaseException as exc:
            with self._lock:
                if self._runs.get(conversation_id) is not run:
                    self._slots.release()
                    raise
                self._runs.pop(conversation_id, None)
            self._slots.release()
            # 线程没起来（典型：容器线程数到顶 `can't start new thread`）：
            # 刚写的 user + 空 running 占位已经落库，不在这里收尾的话这条
            # assistant 永远停在 running —— 用户一刷新就是永远转圈的「正在想一想」
            # （2026-12-21 线上事故遗留，见 store.close_stale_running_messages）。
            try:
                store.update_message(
                    assistant["id"],
                    content="",
                    status="error",
                    meta={
                        "run_id": run.run_id,
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                    },
                )
                store.touch_conversation(conversation_id)
            except Exception:  # noqa: BLE001 —— 收尾失败不能盖住原始异常（要报给前端 503）
                pass
            raise

        return {
            "run_id": run.run_id,
            "user_message_id": user_message["id"],
            "assistant_message_id": assistant["id"],
        }

    def _run_in_slot(
        self, run: Run, harness: AgentHarness, prompt: str, text: str
    ) -> None:
        """线程入口：无论 worker 正常/异常退出，都归还全局并发名额。"""
        try:
            token = cancellation.signal.set(run.cancelled)
            try:
                self._worker(run, harness, prompt, text)
            finally:
                cancellation.signal.reset(token)
        finally:
            self._slots.release()

    def stop(self, user_id: str, conversation_id: str, run_id: str | None = None) -> bool:
        """立即结束本轮。阻塞中的旧线程退出前仍占并发名额，不能复用它的上下文。"""
        with self._lock:
            run = self._runs.get(conversation_id)
            if (run is None or run.user_id != user_id or run.finishing
                    or (run_id is not None and run.run_id != run_id)):
                return False
            meta = {"run_id": run.run_id, "stopped_by_user": True}
            store.update_message(run.assistant_message_id, content="", status="stopped", meta=meta)
            run.stop_requested = True
            run.cancelled.set()
            self._harnesses.pop(conversation_id, None)
            self._runs.pop(conversation_id)
            idle = self._idle_timers.pop(conversation_id, None)
            if idle is not None:
                idle.cancel()
            self._broadcast(conversation_id, {
                "type": "message_done", "run_id": run.run_id,
                "message_id": run.assistant_message_id, "status": "stopped",
                "content": "", "meta": meta,
            })
            return True

    def busy(self, conversation_id: str) -> bool:
        with self._lock:
            return conversation_id in self._runs

    # ------------------------------------------------------------------ #
    # 订阅（SSE）
    # ------------------------------------------------------------------ #

    def subscribe(self, conversation_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        with self._lock:
            # 用户回来了：取消"无人观看自动停止"的倒计时。
            idle = self._idle_timers.pop(conversation_id, None)
            if idle is not None:
                idle.cancel()
            self._subscribers.setdefault(conversation_id, []).append(q)
        return q

    def unsubscribe(self, conversation_id: str, q: asyncio.Queue) -> None:
        timer: threading.Timer | None = None
        with self._lock:
            items = self._subscribers.get(conversation_id)
            if items is not None:
                try:
                    items.remove(q)
                except ValueError:
                    pass
                if not items:
                    self._subscribers.pop(conversation_id, None)
                    # 最后一个订阅者走了：给个重连窗口，到点还没人回来就停下
                    # 空转的 run，别让它在后台继续抓图/烧 CPU。
                    if conversation_id in self._runs and IDLE_STOP_GRACE_S > 0:
                        old = self._idle_timers.pop(conversation_id, None)
                        if old is not None:
                            old.cancel()
                        timer = threading.Timer(
                            IDLE_STOP_GRACE_S,
                            self._stop_if_abandoned,
                            args=(conversation_id,),
                        )
                        timer.daemon = True
                        self._idle_timers[conversation_id] = timer
        if timer is not None:
            timer.start()

    def _stop_if_abandoned(self, conversation_id: str) -> None:
        """倒计时到点：若仍无订阅者，就停止这一轮（只停自己那一个定时器）。"""
        with self._lock:
            if self._idle_timers.get(conversation_id) is not threading.current_thread():
                return
            self._idle_timers.pop(conversation_id, None)
            if self._subscribers.get(conversation_id):
                return
            run = self._runs.get(conversation_id)
            if run is not None and not run.finishing:
                run.stop_requested = True
                run.cancelled.set()

    # ------------------------------------------------------------------ #
    # 内部：跑
    # ------------------------------------------------------------------ #

    def _worker(self, run: Run, harness: AgentHarness, prompt: str, text: str) -> None:
        """``prompt`` = 发给模型的消息（可能带位置附言）；``text`` = 用户原话。"""
        bus = EventBus()
        bus.subscribe(self._make_handler(run))
        harness.bus = bus
        harness.should_stop = lambda: run.stop_requested

        started = time.perf_counter()
        answer = ""
        error = ""
        # 总时长看门狗：到点只置 stop_requested，由 harness 在下一步检查
        # should_stop 后自然收尾；线程不强行 kill（Python 也做不到）。
        watchdog: threading.Timer | None = None
        if RUN_TIMEOUT_S > 0:

            def _expire() -> None:
                run.timed_out = True
                run.stop_requested = True
                run.cancelled.set()

            watchdog = threading.Timer(RUN_TIMEOUT_S, _expire)
            watchdog.daemon = True
            watchdog.start()
        try:
            cancellation.checkpoint()
            # 同一段行程短时间内又问一遍：不跑模型、不查车次，直接提醒看已有结果。
            repeat_reply = ""
            try:
                repeat_reply = _repeat_route_reply(run.user_id, run.conversation_id, text)
            except Exception:  # noqa: BLE001 —— 查重失败就照常跑，不能挡住正常提问
                repeat_reply = ""
            if repeat_reply:
                # 照样记进对话历史，否则下一轮模型看不到这一问一答
                harness.messages.append(Message.user(prompt))
                harness.messages.append(Message.assistant(repeat_reply))
                answer = repeat_reply
            else:
                answer = harness.run(prompt)
            # 第二道兜底：harness 的生成端校验之外，写库/广播前再清一次。
            # 单测直接调或未来某条新返回路径绕过了 harness 的闸门，这里仍兜住。
            answer, _removed = photo_refs.strip_invalid_local_photos(answer)
        except cancellation.RunCancelled:
            pass
        except Exception as exc:  # noqa: BLE001 —— 绝不能让线程静默死掉
            error = f"{type(exc).__name__}: {exc}"
        finally:
            if watchdog is not None:
                watchdog.cancel()
            self._finish(run, started, answer, error, text)

    def _finish(self, run: Run, started: float, answer: str, error: str, text: str) -> None:
        # 与 stop 互斥认领收尾。旧线程无权发布产物、写记忆或移除下一轮。
        with self._lock:
            if self._runs.get(run.conversation_id) is not run:
                return
            run.finishing = True
            if run.stop_requested:
                self._harnesses.pop(run.conversation_id, None)
                run.artifacts.clear()
                run.citations.clear()
        total_ms = int((time.perf_counter() - started) * 1000)
        status = "stopped" if run.stop_requested else ("error" if error else "done")

        # 产物与出处先入库，再更新消息 —— 消息状态一旦变成 done，前端会立刻
        # 去拉产物；反过来的话会出现"消息好了但选项卡是空的"。
        # 预算落库前先按本轮第一条建议酒店/班次真实价更新金额：模型可能先调
        # estimate_budget 再查酒店/车次，顺序不定，这里统一收口。
        for art in run.artifacts:
            if art.get("kind") == "budget":
                try:
                    art["payload"] = apply_budget_suggestions(art.get("payload"), run.artifacts)
                except Exception:  # noqa: BLE001 —— 更新失败就保留原估算
                    pass
        for art in run.artifacts:
            try:
                store.add_artifact(
                    run.conversation_id,
                    run.assistant_message_id,
                    art["kind"],
                    art["payload"],
                    title=art.get("title") or "",
                )
            except Exception:  # noqa: BLE001 —— 单个产物失败不影响回答
                pass
        try:
            store.add_citations(run.assistant_message_id, run.citations)
        except Exception:  # noqa: BLE001
            pass

        meta = run.acc.meta(run_id=run.run_id, total_ms=total_ms) if run.acc else {}
        if error:
            meta["error"] = error
        if run.timed_out:
            meta["timed_out"] = True
        try:
            store.update_message(
                run.assistant_message_id,
                content=answer or "",
                status=status,
                meta=meta,
            )
            store.touch_conversation(run.conversation_id)
        except Exception:  # noqa: BLE001
            pass

        # 「这张图给用户看过」落库（**同会话**去重靠它，每个聊天独立）。
        # **必须放在正文落库之后** —— 记的是最终 answer 里真实出现的图，
        # 不是工具返回的候选。
        try:
            _remember_shown_photos(run, answer)
        except Exception:  # noqa: BLE001 —— 记不上只是少一层去重，不能砸回答
            pass

        # 偏好抽取放在回答落库之后：记记忆只是"顺手"，不能拖慢/拖垮这一轮。
        # 抽到的是 inferred，下一轮 persona 才会带上，用户可在 /me 删掉。
        try:
            if not run.stop_requested:
                memory.remember_from_turn(run.user_id, text)
        except Exception:  # noqa: BLE001
            pass

        self._broadcast(
            run.conversation_id,
            {
                "type": "message_done",
                "run_id": run.run_id,
                "message_id": run.assistant_message_id,
                "status": status,
                "content": answer or "",
                "meta": meta,
            },
        )

        with self._lock:
            self._runs.pop(run.conversation_id, None)
            idle = self._idle_timers.pop(run.conversation_id, None)
        if idle is not None:
            idle.cancel()

    def _make_handler(self, run: Run):
        def handle(event: Any) -> None:
            if run.stop_requested:
                return
            payload = getattr(event, "payload", {}) or {}
            citations: list[dict[str, Any]] = []
            artifact = None

            if getattr(event, "type", "") == "tool_result" and not payload.get("is_error"):
                tool = str(payload.get("name") or "")
                content = str(payload.get("content") or "")
                citations = citations_from_tool(tool, content)
                artifact = artifact_from_tool(tool, content)
                if artifact:
                    run.artifacts.append(artifact)
                if citations:
                    run.citations.extend(citations)

            if run.acc:
                run.acc.on_event(event, citations=citations)

            try:
                event_id = store.append_event(
                    run.conversation_id,
                    run.run_id,
                    str(getattr(event, "type", "")),
                    int(getattr(event, "step", 0) or 0),
                    payload,
                    float(getattr(event, "ts", time.time())),
                )
            except Exception:  # noqa: BLE001 —— 落库失败不能中断对话
                event_id = 0

            self._broadcast(
                run.conversation_id,
                {
                    "id": event_id,
                    "run_id": run.run_id,
                    "type": str(getattr(event, "type", "")),
                    "step": int(getattr(event, "step", 0) or 0),
                    "ts": float(getattr(event, "ts", time.time())),
                    "payload": payload,
                },
            )

        return handle

    def _broadcast(self, conversation_id: str, item: dict[str, Any]) -> None:
        with self._lock:
            queues = list(self._subscribers.get(conversation_id) or ())
        if not queues:
            return

        def put(q: asyncio.Queue) -> None:
            try:
                q.put_nowait(item)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()  # 丢最旧的，保住最新的
                    q.put_nowait(item)
                except Exception:  # noqa: BLE001
                    pass

        loop = self._loop
        for q in queues:
            # 工作线程不能直接操作 asyncio.Queue（不是线程安全的）
            if loop is not None and loop.is_running():
                loop.call_soon_threadsafe(put, q)
            else:
                put(q)

    # ------------------------------------------------------------------ #
    # 内部：harness 缓存
    # ------------------------------------------------------------------ #

    def _harness_for(self, user_id: str, conversation_id: str) -> AgentHarness:
        existing = self._harnesses.get(conversation_id)
        if existing is not None:
            self._harnesses.move_to_end(conversation_id)
            return existing

        harness = AgentHarness(self._llm, self._registry, self._agent_config)
        # 每轮从**本会话**近 7 天看过的图种入去重集合（2026-12-18 用户定的口径：
        # 「每个聊天的图片独立」）。换会话就是新的一批图，不继承旧聊天的去重状态；
        # 同一会话内（包括重启后）仍凭 conversation_id 认得哪些已贴过。
        def _valid_seed_rows() -> list[dict[str, Any]]:
            rows = store.list_shown_photos(user_id, conversation_id=conversation_id)
            # 旧版本曾把模型编造的文件名写进 shown_photos（没有对应磁盘文件）。
            # 读取旧数据时顺手滤掉这些脏种子，避免它们干扰新的去重状态。
            return [
                row
                for row in rows
                if photo_refs.local_photo_exists(str(row.get("file") or ""))
            ]

        harness.photo_seed = _valid_seed_rows
        # 恢复纯文本历史。**不带 tool_calls**：库里 messages 只存 user/assistant
        # 的最终文本，工具往返在 events 表里。硬塞半截 tool_calls 会造成
        # "有调用没结果"，下一次请求直接 400（docs/数据契约.md 的老坑）。
        rows = store.list_messages(user_id, conversation_id, limit=HISTORY_LIMIT)
        # 取消的一问一答仍在界面可见，但不能让模型在下一轮接着执行旧指令。
        skip_question = False
        history = []
        for row in rows:
            if row.get("role") == "assistant" and row.get("status") == "stopped":
                skip_question = True
                continue
            if skip_question and row.get("role") == "user":
                skip_question = False
                continue
            history.append(row)
        for row in reversed(history):
            content = (row.get("content") or "").strip()
            if not content:
                continue
            if row.get("role") == "user":
                harness.messages.append(Message.user(content))
            elif row.get("role") == "assistant":
                # 旧库里可能已经存了模型编造的 /assets/spots/ 假图链。恢复上下文
                # 前先删掉不存在的图：既不在页面历史里显示破图，也防止模型继续照抄。
                content, _missing = photo_refs.strip_invalid_local_photos(content)
                if not content.strip():
                    continue
                harness.messages.append(Message.assistant(content))

        self._harnesses[conversation_id] = harness
        while len(self._harnesses) > HARNESS_CACHE:
            self._harnesses.popitem(last=False)
        return harness

    def drop_harness(self, conversation_id: str) -> None:
        """会话被删/被改名时清掉上下文，避免下次接着旧记忆聊。"""
        with self._lock:
            self._harnesses.pop(conversation_id, None)


manager = RunManager()
