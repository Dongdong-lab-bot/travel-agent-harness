"""事件投影层：把 Agent 的原始事件，压成"一条消息该带的元信息"。

**为什么要有这一层**（契约 7.3）：出处、token、耗时这些东西在事件流里是散的 ——
一条回复可能经过 5 次工具调用、3 次模型往返，而用户看到的是"一条消息"。
前端如果要自己聚合，就得在浏览器里重放整条事件流，刷新一次算一次，还容易和
后端统计对不上。所以后端在 run 结束时算一次、存进 ``messages.meta_json``，
前端只读结果。

**刻意不改工具输出格式**：19 个工具的输出都有测试锚定，为了加"出处"去动它们，
会连带十几个用例。这里用递归找 URL 的方式兼容所有现有形状；将来某个工具换了
字段名，最坏情况是"来源"面板少一条，而不是回答坏掉。
"""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import urlparse

__all__ = [
    "TOOL_KIND",
    "artifact_from_tool",
    "citations_from_tool",
    "RunAccumulator",
    "MAX_CITATIONS",
]

#: 工具 → 产物类型。前端选项卡按这个取数据。
TOOL_KIND = {
    "plan_itinerary": "itinerary",
    "plan_route": "route",
    "mark_location": "route",
    # 跨城规划也进"路线"：地图读的字段（from/to/mode）与 plan_route 一致，
    # 前端不需要为它单开一条通路。
    "plan_intercity": "route",
    "estimate_budget": "budget",
    "search_hotels": "stays",
    "find_stay": "stays",
    # 附近住宿表格：搜索结果和报价结果都进「住宿」选项卡
    "search_nearby": "lodging",
    "search_nearby_prices": "lodging",
    "flight_deals": "flights",
    "search_train": "trains",
    "spot_photos": "photos",
    "poi_info": "poi",
}

#: 一条消息最多记这么多出处。再多就不是"出处"而是"搜索结果列表"了。
MAX_CITATIONS = 20

#: **故意不含 ``origin``**：那是别人图床的地址，有防盗链、会过期，
#: 点开经常是 403。契约 6.5 明确不许把它当图源，这里也不进"来源"面板。
_URL_KEYS = ("url", "booking_url", "page", "link", "href")
_NAME_KEYS = ("title", "name", "label", "matched_name", "caption", "spot")

_OFFICIAL_HINTS = (".gov.cn", ".edu.cn", ".org.cn", ".museum", "dpm.org.cn")
_PHOTO_EXT = re.compile(r"\.(jpe?g|png|webp|gif|avif)(\?|$)", re.I)


def _kind_of(url: str, *, from_booking: bool) -> str:
    if from_booking:
        return "booking"
    host = (urlparse(url).hostname or "").lower()
    path = urlparse(url).path.lower()
    if _PHOTO_EXT.search(path):
        return "photo"
    if any(hint in host for hint in _OFFICIAL_HINTS):
        return "official"
    return "web"


def _walk(node: Any, tool: str, out: list[dict[str, Any]], depth: int) -> None:
    if depth > 6 or len(out) >= MAX_CITATIONS * 3:
        return
    if isinstance(node, dict):
        picked_key = ""
        picked_url = ""
        for key in _URL_KEYS:
            value = node.get(key)
            if isinstance(value, str) and value.startswith("http"):
                picked_key, picked_url = key, value
                break
        if picked_url:
            title = ""
            for key in _NAME_KEYS:
                value = node.get(key)
                if isinstance(value, str) and value.strip():
                    title = value.strip()[:80]
                    break
            out.append(
                {
                    "tool": tool,
                    "url": picked_url,
                    "title": title,
                    "kind": _kind_of(picked_url, from_booking=picked_key == "booking_url"),
                }
            )
        for value in node.values():
            _walk(value, tool, out, depth + 1)
    elif isinstance(node, list):
        for value in node:
            _walk(value, tool, out, depth + 1)


def citations_from_tool(tool: str, content: str) -> list[dict[str, Any]]:
    """从一条工具结果里抽可点的出处，去重、限流、保序。"""
    try:
        data = json.loads(content or "")
    except (json.JSONDecodeError, ValueError, TypeError):
        # 非 JSON（少数工具返回纯文本）—— 不猜，直接不产出出处
        return []

    raw: list[dict[str, Any]] = []
    _walk(data, tool, raw, 0)

    seen: set[str] = set()
    out: list[dict[str, Any]] = []
    for item in raw:
        url = item["url"]
        if url in seen:
            continue
        seen.add(url)
        out.append(item)
        if len(out) >= MAX_CITATIONS:
            break
    return out


def artifact_from_tool(
    tool: str, content: str, *, is_error: bool = False
) -> dict[str, Any] | None:
    """把工具结果变成一个产物。没有对应选项卡的工具返回 None。"""
    kind = TOOL_KIND.get(tool)
    if not kind or is_error:
        return None
    try:
        payload = json.loads(content or "")
    except (json.JSONDecodeError, ValueError, TypeError):
        return None
    if not isinstance(payload, (dict, list)) or not payload:
        return None
    if tool == "mark_location":
        # 单点沿用 mode="point"（历史产物同形状）；多点用 mode="points" + points 数组
        if not isinstance(payload, dict) or payload.get("error"):
            return None
        mode = payload.get("mode")
        if mode == "point":
            if not payload.get("location"):
                return None
        elif mode == "points":
            pts = payload.get("points")
            if (
                not isinstance(pts, list)
                or not pts
                or not all(
                    isinstance(item, dict) and item.get("location") for item in pts
                )
            ):
                return None
        else:
            return None

    if tool == "search_nearby":
        # 只有住宿类附近搜索才进「住宿」表格；公园/餐厅等普通附近搜索不建产物
        lodging_kw = {"住宿", "酒店", "民宿", "宾馆", "青年旅舍", "公寓"}
        if (
            not isinstance(payload, dict)
            or payload.get("keyword") not in lodging_kw
            or not isinstance(payload.get("results"), list)
            or not payload.get("results")
        ):
            return None
    if tool == "search_nearby_prices":
        if (
            not isinstance(payload, dict)
            or payload.get("error")
            or not isinstance(payload.get("results"), list)
            or (
                not payload.get("results")
                and payload.get("table_stage") != "quoted"
            )
        ):
            return None

    title = ""
    if isinstance(payload, dict):
        if kind == "lodging" and isinstance(payload.get("results"), list):
            title = ("住宿报价" if payload.get("table_stage") == "quoted" else "附近酒店")
            title += f"（{len(payload['results'])} 家）"
        for key in ("destination", "city", "area", "name", "title"):
            if title:
                break
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                title = value.strip()[:60]
                break
        if (
            not title
            and tool == "mark_location"
            and payload.get("mode") == "points"
        ):
            pts = payload.get("points") or []
            first = str((pts[0] or {}).get("name") or "").strip() if pts else ""
            title = (
                f"{first[:52]} 等{len(pts)}处" if first else f"{len(pts)} 处位置"
            )
        # 公交路线本该带 ``geometry_key``（P8：折线随产物落库，地图按键取）。
        # 没有就说明旁路没落成 —— payload 超过 1 MB、写库失败、或工具没接 sink。
        # **只写进产物，不回传模型**：模型已经读过这份 JSON，多一个字段只会
        # 让它照着念；而前端必须能区分"这次没存下"和"这是老产物"，
        # 两者要给的提示不同（见 webapp/tabs.js 的 replanNote）。
        if kind == "route" and payload.get("mode") == "transit":
            if not payload.get("geometry_key"):
                payload = dict(payload, geometry_missing=True)
    return {"kind": kind, "title": title, "payload": payload}


def _query_stats(payload: dict[str, Any]) -> dict[str, Any]:
    """只保留固定分类和计数，原始错误可能含用户输入、URL 或密钥。"""
    failed = payload.get("is_error")
    name = payload.get("name")
    if not failed and name not in ("search_nearby_prices", "poi_info"):
        return {}
    try:
        data = json.loads(payload.get("content") or "{}")
    except (ValueError, TypeError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if failed:
        error = str(data.get("error", "")).lower()
        for token, reason in (
            ("timeout", "请求超时"), ("timed out", "请求超时"), ("超时", "请求超时"),
            ("poiinfosearchfailed", "景点搜索失败"), ("poiinfonoreadablesource", "网页不可读"),
            ("unknown city", "无法识别城市"), ("人机验证", "页面要求验证"),
            ("解析失败", "页面解析失败"), ("读取酒店公开页失败", "报价页读取失败"),
            ("日期", "日期无效"), ("429", "请求受限"),
        ):
            if token in error:
                return {"reason": reason}
        return {"reason": "工具执行失败"}
    if name == "search_nearby_prices" and isinstance(data.get("results"), list):
        rows = [r for r in data["results"] if isinstance(r, dict)]
        matched = sum(bool(r.get("quote")) for r in rows)
        stats = {"candidates": len(rows), "matched": matched}
        if type(data.get("pool_count")) is int and type(data.get("pool_matched")) is int:
            stats.update(pool_count=data["pool_count"], pool_matched=data["pool_matched"])
        if not rows:
            stats["reason"] = "无符合条件的酒店"
        elif any(r.get("status") == "本次报价查询失败" for r in rows):
            stats["reason"] = "报价查询失败"
        elif matched < len(rows):
            stats["reason"] = "部分门店未核实" if matched else "未核实到本店报价"
        return stats
    if name == "poi_info" and isinstance(data.get("pages"), list):
        if data.get("missing"):
            return {"reason": "部分字段缺少证据" if data["pages"] else "未找到相关证据"}
        pages = data["pages"]
        if not any(isinstance(p, dict) and p.get("facts") for p in pages):
            return {"reason": "未提取到关键句"}
    return {}


class RunAccumulator:
    """一轮 run 的计数器。run 结束时 ``meta()`` 一次算完。

    刻意不放进 harness：harness 是"跑对话"的，不该知道"多少钱"。而且这些数
    只有在 serve 层才有意义（CLI 不看钱）。
    """

    def __init__(self, *, price_in_per_m: float = 0.0, price_out_per_m: float = 0.0) -> None:
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.thinking_ms = 0
        self.tool_ms = 0
        self.tools: list[dict[str, Any]] = []
        self.sources = 0
        self.steps = 0
        self.started_at = 0.0
        self.ended_at = 0.0
        self.error: str | None = None
        self._price_in = price_in_per_m
        self._price_out = price_out_per_m

    # ---- 事件入口 ----

    def on_event(self, event: Any, *, citations: list[dict[str, Any]] | None = None) -> None:
        etype = getattr(event, "type", "")
        payload = getattr(event, "payload", {}) or {}
        self.steps = max(self.steps, int(getattr(event, "step", 0) or 0))

        if etype == "llm_response":
            usage = payload.get("usage") or {}
            if isinstance(usage, dict):
                self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
                self.completion_tokens += int(usage.get("completion_tokens") or 0)
            # llm_ms 由 harness 记（契约 7.1）。没有就按 0 —— 不要拿事件时间戳
            # 相减来凑，那样会把排队时间算进"思考"。
            self.thinking_ms += int(payload.get("llm_ms") or 0)

        elif etype == "tool_result":
            ms = int(payload.get("elapsed_ms") or 0)
            self.tool_ms += ms
            self.tools.append(
                {
                    "name": payload.get("name") or "",
                    "ms": ms,
                    "ok": not bool(payload.get("is_error")),
                    **_query_stats(payload),
                }
            )
            # 出处由调用方抽好传进来：同一份内容只解析一次（run 里要拿它入库）。
            if citations:
                self.sources += len(citations)

        elif etype == "error":
            self.error = str(payload.get("message") or "unknown")

    # ---- 出口 ----

    def cost(self) -> dict[str, Any]:
        total = self.prompt_tokens + self.completion_tokens
        if self._price_in <= 0 and self._price_out <= 0:
            return {"currency": "CNY", "amount": 0.0, "priced": False}
        amount = (
            self.prompt_tokens / 1_000_000 * self._price_in
            + self.completion_tokens / 1_000_000 * self._price_out
        )
        return {"currency": "CNY", "amount": round(amount, 6), "priced": True}

    def meta(self, *, run_id: str, total_ms: int | None = None) -> dict[str, Any]:
        total = total_ms
        if total is None and self.started_at and self.ended_at:
            total = int((self.ended_at - self.started_at) * 1000)
        return {
            "run_id": run_id,
            "steps": self.steps,
            "thinking_ms": self.thinking_ms,
            "tool_ms": self.tool_ms,
            "total_ms": int(total or 0),
            "tokens": {
                "prompt": self.prompt_tokens,
                "completion": self.completion_tokens,
                "total": self.prompt_tokens + self.completion_tokens,
            },
            "cost_est": self.cost(),
            "tools": self.tools,
            "sources": self.sources,
            "error": self.error,
        }
