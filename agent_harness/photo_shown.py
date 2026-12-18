"""「这张图已经给用户看过」的记录 —— 按**一轮回复**算，不按进程算。

为什么不能是模块级全局（旧实现就是，2026-11-16 的 bug）
-----------------------------------------------------
旧实现把已展示的图记在 ``travel.py`` 的模块级 dict 里：进程内所有会话共用，
而且**在工具返回组装时就记账**（模型还没写正文）。于是：

- 甲会话看过深圳湾公园，乙会话（甚至新开的会话）再问，被判"刚看过"→ 返回
  0 张，模型只能说"这张图刚刚给你看过啦"，而用户什么都没看到；
- 模型漏抄那行 markdown、或本轮被停止，图也已经被记成"看过"，30 分钟内不会
  再给；
- 生产代码从不清理，只能等 TTL 过期。

正确的口径只有一句话：**只有真正出现在助手回答正文里的图，才算看过。**
工具返回的候选不算 —— 那只是"准备给你看"。

做法
----
``AgentHarness.run()`` 每轮开始时从**本会话历史里的 assistant 正文**重建"已看过"
集合（``begin``），跑完 ``end``。工具返回时只记到 ``claimed``，用于"换一张角度"
的跳过，不参与"是否重复"判断。下一轮重新从历史正文种入 —— 模型没贴的图自然
不会被记上。

会话之间是**独立**的（2026-12-18 用户定的口径：「每个聊天的图片独立」）：
新开一个聊天就重新出图，不继承旧聊天的去重状态。每个 harness 的 ``messages``
只含本会话；``begin(history, extra)`` 的 ``extra`` 接收 ``shown_photos`` 表里
**本会话**的记录（``app.store.list_shown_photos(..., conversation_id=)``），
正文负责"这一轮看得见的历史"，表负责"同会话跨重启"。两路合并成同一个集合，
判定逻辑不分情况；**不再按用户跨会话共享**。

没有 ``begin()`` 时（脚本、单测直调工具）退回模块级 fallback，语义与旧实现
一致：记了就算看过。
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Iterable

__all__ = [
    "TTL_S",
    "FALLBACK_SHOWN",
    "FALLBACK_ORIGINS",
    "FALLBACK_FPS",
    "FALLBACK_LOCK",
    "begin",
    "end",
    "is_active",
    "is_own",
    "seen",
    "mark",
    "near",
    "origin_seen",
    "tokens",
    "origins",
    "reset",
]

#: 冷却窗口。真正的边界是"这一轮之前的历史"，TTL 只防呆：把很久以前的
#: 消息也当成"看过"没有意义，而正常会话的历史本来就只有最近几十条。
TTL_S = 30 * 60

#: 种入的时间戳要"立刻算已展示"：大于同轮宽限（``_SAME_TURN_GRACE_S`` = 15s，
#: 那是给"本轮刚记的图"用的），又要在 TTL 之内。
_SEED_AGE_S = 60.0

#: 正文里的本地配图：``/assets/spots/<file>``。
_FILE_RE = re.compile(r"/assets/spots/([A-Za-z0-9._%-]+)")

#: 内容键（``k:sha1:...``）与文件键（``f:<file>``）前缀，避免两类键撞车。
K_PREFIX = "k:"
F_PREFIX = "f:"


@dataclass
class _Store:
    """一轮回复内的记录。

    ``shown`` 只来自历史正文（用户真的看过）；``claimed`` 是本轮工具返回过的图，
    只用来告诉选图层"这张刚发过、换个角度"，绝不能当成"已经展示"。
    """

    shown: dict[str, float] = field(default_factory=dict)
    origins: dict[str, float] = field(default_factory=dict)
    claimed: dict[str, float] = field(default_factory=dict)
    #: 看过那批图的感知哈希 ``[(ahash, dhash, 时间戳), ...]``。历史正文和 DB
    #: 都只能给出文件名/摘要，**这一层是唯一能认出"换站重压的同一张"的判据**。
    fps: list[tuple[str, str, float]] = field(default_factory=list)
    #: 本轮 ``mark()`` 写进来的 origin / 指纹。``origins`` 与 ``fps`` 是
    #: **"用户看过"**的判据，而本轮工具刚取回来的图并不是 —— 两者必须分开，
    #: 不能靠"15 秒宽限期"糊过去：下载 + 视觉识别一张图经常要 20 秒以上，
    #: 宽限期一过，同一条链路后段再过闸就会把**这一轮的新图**判成"用户看过"
    #: （2026-11-29：三张没出现过的校园图被标成 reused，模型于是对用户说
    #: "这三张之前给你看过"）。这一层不参与任何"看过"判断。
    own_origins: set[str] = field(default_factory=set)
    own_fps: set[tuple[str, str]] = field(default_factory=set)


_STATE: Any = None
try:  # pragma: no cover - 解释器层面一定有 contextvars，这里只是兜底
    import contextvars

    _STATE = contextvars.ContextVar("photo_shown", default=None)
except Exception:  # noqa: BLE001
    _STATE = None


#: 没有 ``begin()`` 时的退化存储。**只服务脚本与单测**；Agent 循环永远有 begin()。
#: 它们同时被 ``travel._shown_at`` / ``_shown_origins`` / ``_shown_lock`` 引用，
#: 所以既有测试直接改时间戳仍然有效。
FALLBACK_SHOWN: dict[str, float] = {}
FALLBACK_ORIGINS: dict[str, float] = {}
FALLBACK_FPS: list[tuple[str, str, float]] = []
FALLBACK_LOCK = threading.Lock()


def begin(
    history: Iterable[Any] | None = None,
    extra: Iterable[Any] | None = None,
) -> None:
    """开一轮：从历史正文种入"已看过"。

    ``history`` 是 ``[(role, content), ...]``（也接受纯字符串，按 assistant 处理）。
    只有 ``role == "assistant"`` 的正文参与种入；``role == "tool"`` 只用来建立
    ``url -> origin`` 的映射（给"换角度"用），**绝不**单独种入。

    ``extra`` 是**本会话**的那一份，来自 ``shown_photos`` 表（见 ``app/store.py``）：
    ``[{"file","origin","sha1","ahash","dhash"}, ...]``。为什么还需要它：历史正文
    只覆盖当前会话最近几十条，会话很长时可能把早期的图挤出窗口 —— 表按
    ``conversation_id`` 补齐**同一个聊天**看过的图，但不跨聊天共享。
    """
    if _STATE is None:  # pragma: no cover
        return
    now = time.time()
    files: set[str] = set()
    url_to_origin: dict[str, str] = {}
    for role, content in _iter_history(history):
        if role == "assistant":
            files.update(_FILE_RE.findall(content))
        elif role == "tool":
            url_to_origin.update(_photo_origins(content))

    stamp = now - _SEED_AGE_S
    store = _Store()
    for name in files:
        store.shown[F_PREFIX + name] = stamp
    for url, origin in url_to_origin.items():
        name = url.rsplit("/", 1)[-1]
        if name in files and origin:
            store.origins[origin] = stamp

    # 数据库里的那份（跨会话、跨重启）。时间戳同样按"刚看过"处理：
    # TTL 由查询侧（``show_at >= cutoff``）把关，这里不需要再算一遍。
    seen_fps: set[tuple[str, str]] = set()
    for row in _iter_rows(extra):
        name = str(row.get("file") or "")
        sha1 = str(row.get("sha1") or "")
        origin = str(row.get("origin") or "")
        if name:
            store.shown[F_PREFIX + name] = stamp
        if sha1:
            store.shown["sha1:" + sha1] = stamp
        if origin:
            store.origins[origin] = stamp
        ahash = str(row.get("ahash") or "")
        dhash = str(row.get("dhash") or "")
        if ahash and dhash and (ahash, dhash) not in seen_fps:
            seen_fps.add((ahash, dhash))
            store.fps.append((ahash, dhash, stamp))
    _STATE.set(store)


def end() -> None:
    """收尾。**不需要**把本轮结果提交回任何地方：下一轮会重新从历史正文种入，
    模型没贴进正文的图自然不会被记上 —— 这正是这套机制要的效果。"""
    if _STATE is None:  # pragma: no cover
        return
    _STATE.set(None)


def is_active() -> bool:
    return bool(_STATE is not None and _STATE.get() is not None)


def seen(keys: Iterable[str], min_age: float = 0.0, ttl: float = TTL_S) -> bool:
    """``keys`` 里任一在窗口内出现过就算"看过"。

    调用方一般同时传内容键（``k:<sha1>``）与文件键（``f:<file>``）：历史正文只能
    给出文件名，同一张图换了来源就是另一个文件，两边都查才不漏。
    """
    now = time.time()
    for token in keys:
        if not token:
            continue
        if is_active():
            stamp = _STATE.get().shown.get(token)  # type: ignore[union-attr]
            if stamp is None:
                continue
            if now - stamp > ttl:
                continue
            if now - stamp >= min_age:
                return True
        else:
            with FALLBACK_LOCK:
                stamp = FALLBACK_SHOWN.get(token)
                if stamp is None:
                    continue
                if now - stamp > ttl:
                    continue
                if now - stamp >= min_age:
                    return True
    return False


def mark(key: str, origin: str = "", file: str = "", fp: Any = None) -> None:
    """记下"本轮工具返回了这张图"。

    有 ``begin()`` 时只进 ``claimed`` / ``origins``，**不进** ``shown``：工具返回
    ≠ 用户看到。没有 ``begin()`` 时按旧语义直接记成已展示（脚本与单测）。

    ``fp`` 是 ``_images.fingerprint()`` 的结果（``{"sha1","ahash","dhash"}``）：
    感知哈希进 ``fps``，供同一轮内"换角度"和下一轮判重使用。
    """
    if not key and not file:
        return
    now = time.time()
    pair = _fp_pair(fp)
    if is_active():
        store = _STATE.get()  # type: ignore[assignment]
        for token in tokens(key, file):
            store.claimed[token] = now
        if origin:
            store.origins[origin] = now
            # 同时记进 own_*：``origins`` 是"看过"的判据，这一条是"本轮取回"。
            # 判定侧会跳过 own_*，宽限期再也不会把新图变成"旧图"。
            store.own_origins.add(origin)
        if pair:
            if not _has_fp(store.fps, pair):
                store.fps.append((pair[0], pair[1], now))
            store.own_fps.add(pair)
        _prune(store.claimed, now)
        _prune(store.origins, now)
        return

    with FALLBACK_LOCK:
        for token in tokens(key, file):
            FALLBACK_SHOWN[token] = now
        if origin:
            FALLBACK_ORIGINS[origin] = now
        if pair and not _has_fp(FALLBACK_FPS, pair):
            FALLBACK_FPS.append((pair[0], pair[1], now))
        _prune(FALLBACK_SHOWN, now)
        _prune(FALLBACK_ORIGINS, now)


def near(
    ahash: str,
    dhash: str,
    *,
    ahash_max: int = 6,
    dhash_max: int = 8,
    min_age: float = 0.0,
) -> tuple[bool, int]:
    """这张图和"看过的那批"像不像。返回 ``(是否同图, 最接近的距离)``。

    两个 64 位指纹**同时**要落在阈值内才算同图：aHash 对同色块敏感（夜景、大片
    天空容易被判成一张），dHash 看梯度、对同色块不敏感 —— 两个都过，误杀才少。

    阈值是经验值，不是标准。用 ``scripts/calibrate_phash.py`` 在本地图库上跑一遍
    再定：正样本（同图重压/裁边）与负样本（同景点不同机位）的距离分布会告诉你
    边界在哪。**宁可漏一次，不要把新机位判成重复** —— 漏了只是多出一张，误杀
    就是"这地方永远只有一张图"。
    """
    if not ahash or not dhash:
        return False, 64
    from agent_harness.tools._images import hamming

    pool = _STATE.get().fps if is_active() else FALLBACK_FPS  # type: ignore[union-attr]
    if not pool:
        return False, 64
    now = time.time()
    best = 64
    for old_a, old_d, stamp in list(pool):
        if now - stamp < min_age:
            # 同一轮刚记上的（含"这条链路自己在上一步记的"）：宽限期内不算重复
            continue
        da = hamming(ahash, old_a)
        dd = hamming(dhash, old_d)
        worst = max(da, dd)
        if worst < best:
            best = worst
        if da <= ahash_max and dd <= dhash_max:
            return True, worst
    return False, best


def origin_seen(origin: str, ttl: float = TTL_S, min_age: float = 0.0) -> bool:
    """这个**原图地址**在窗口内给过吗。给闸门的第 1 层用（下载前就能判）。

    ``min_age`` 与 ``seen`` 同义：放过"同一轮刚记上的"，否则模型先调 ``poi_info``
    再调 ``spot_photos`` 时，第二次调用会把自己上一秒的记录判成"已经给过"。
    """
    if not origin:
        return False
    now = time.time()
    if is_active():
        stamp = _STATE.get().origins.get(origin)  # type: ignore[union-attr]
    else:
        with FALLBACK_LOCK:
            stamp = FALLBACK_ORIGINS.get(origin)
    if stamp is None or now - stamp > ttl:
        return False
    return now - stamp >= min_age


def is_own(origin: str = "", fp: Any = None) -> bool:
    """这次"命中"是本轮工具自己取回来的，还是用户真的看过？

    **只在 ``check()`` 已经算出非空 reason 之后调用**：reason 非空说明命中了
    ``origins`` / ``fps`` / ``sha1`` / ``file``，但命中的那条可能是本轮
    ``mark()`` 刚写进去的 —— 那只是"这条链路刚把它下载回来"，用户没见过。

    为什么不能靠 ``grace`` 了事：下载 + 视觉识别一张图经常要 20 秒以上，
    宽限期一过，同一条链路后段再过闸就会把**这一轮的新图**判成"用户看过"。
    2026-11-29 的三张校园图就是这么被标成 reused 的，模型于是对用户说
    "前面三张是之前给你看过的"，而用户一次都没见过。
    """
    if not is_active():
        return False
    store = _STATE.get()  # type: ignore[assignment]
    if origin and origin in store.own_origins:
        return True
    pair = _fp_pair(fp)
    return bool(pair and pair in store.own_fps)


def origins(ttl: float = TTL_S) -> set[str]:
    """最近给过的原图地址（历史正文里真贴过的 + 本轮已返回的）。选图层用它跳过。"""
    now = time.time()
    if is_active():
        return {
            origin
            for origin, stamp in _STATE.get().origins.items()  # type: ignore[union-attr]
            if origin and now - stamp <= ttl
        }
    with FALLBACK_LOCK:
        return {
            origin
            for origin, stamp in FALLBACK_ORIGINS.items()
            if origin and now - stamp <= ttl
        }


def reset() -> None:
    """清空所有记录（测试与"新会话"用）。"""
    if _STATE is not None:
        _STATE.set(None)
    with FALLBACK_LOCK:
        FALLBACK_SHOWN.clear()
        FALLBACK_ORIGINS.clear()
        FALLBACK_FPS.clear()


def _has_fp(pool: Iterable[Any], pair: tuple[str, str]) -> bool:
    for entry in pool:
        if len(entry) >= 2 and (entry[0], entry[1]) == pair:
            return True
    return False


def _fp_pair(fp: Any) -> tuple[str, str] | None:
    if not isinstance(fp, dict):
        return None
    ahash = str(fp.get("ahash") or "")
    dhash = str(fp.get("dhash") or "")
    return (ahash, dhash) if ahash and dhash else None


def _iter_rows(rows: Iterable[Any] | None) -> Iterable[dict[str, Any]]:
    for row in rows or ():
        if isinstance(row, dict):
            yield row


# --------------------------------------------------------------------------- #
# 内部
# --------------------------------------------------------------------------- #


def tokens(key: str, file: str = "") -> list[str]:
    """内容键保持**原样**存：它可能是 ``sha1:...``、原图地址或本地地址，调用方
    （以及既有测试）就是拿同一个值去查的。只有文件名加前缀，避免两类键撞车。"""
    out: list[str] = []
    if key:
        out.append(key)
    if file:
        out.append(F_PREFIX + file)
    return out


def _iter_history(history: Iterable[Any] | None) -> Iterable[tuple[str, str]]:
    for item in history or ():
        if isinstance(item, str):
            yield "assistant", item
            continue
        try:
            role, content = item  # type: ignore[misc]
        except (TypeError, ValueError):
            continue
        yield str(role or ""), str(content or "")


def _photo_origins(content: str) -> dict[str, str]:
    """从工具结果 JSON 里取 ``url -> origin``。解析失败就当没有 —— 只是少一次跳过。"""
    try:
        data = json.loads(content or "")
    except (TypeError, ValueError):
        return {}
    out: dict[str, str] = {}
    for node in _walk(data):
        if not isinstance(node, dict):
            continue
        url = node.get("url")
        if isinstance(url, str) and url.startswith("/assets/spots/"):
            origin = node.get("origin")
            if isinstance(origin, str) and origin:
                out[url] = origin
    return out


def _walk(node: Any) -> Iterable[Any]:
    yield node
    if isinstance(node, dict):
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from _walk(value)


def _prune(store: dict[str, float], now: float) -> None:
    for token, stamp in list(store.items()):
        if now - stamp > TTL_S:
            store.pop(token, None)
