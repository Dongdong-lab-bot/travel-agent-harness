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
import math
import re
from typing import Any
from urllib.parse import urlparse

__all__ = [
    "TOOL_KIND",
    "artifact_from_tool",
    "apply_budget_suggestions",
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
    # 实时酒店/航班公开页结果同样进产物：住宿页要显示推荐酒店，预算才能按
    # 第一条建议酒店更新住宿金额。
    "search_live_hotels": "stays",
    "search_live_flights": "flights",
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
    if tool in ("search_hotels", "search_live_hotels"):
        # 报错或没查到酒店不落产物：否则住宿页/预算会拿到空表
        if (
            not isinstance(payload, dict)
            or payload.get("error")
            or not isinstance(payload.get("hotels"), list)
            or not payload.get("hotels")
        ):
            return None
    if tool == "search_live_flights":
        if (
            not isinstance(payload, dict)
            or payload.get("error")
            or not isinstance(payload.get("flights"), list)
            or not payload.get("flights")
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


# ------------------------------------------------ 预算按建议酒店/班次更新

_BUDGET_LABEL = {
    "lodging": "住宿",
    "meals": "餐饮",
    "local_transit": "市内交通",
    "tickets": "门票",
    "intercity_roundtrip": "往返交通",
}


def _budget_num(value: Any) -> float | None:
    """解析正数金额：``468`` / ``"￥538.5"`` / ``"1,200"``；解析不出返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        text = (
            value.strip()
            .replace("\uffe5", "")
            .replace("\u00a5", "")
            .replace(",", "")
            .replace(" ", "")
        )
        try:
            number = float(text)
        except ValueError:
            return None
    else:
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _money_text(value: float) -> str:
    text = f"{round(float(value), 2):.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _hotel_from_artifact(
    art: dict[str, Any], rooms: int, nights: int
) -> dict[str, Any] | None:
    """从一条产物里取「第一条建议酒店」及其住宿金额。没有可用价格返回 None。"""
    payload = (art or {}).get("payload")
    if not isinstance(payload, dict):
        return None

    hotels = payload.get("hotels")
    if isinstance(hotels, list) and hotels and isinstance(hotels[0], dict):
        hotel = hotels[0]
        name = str(hotel.get("name") or hotel.get("hotel_name") or "").strip()
        nightly = _budget_num(hotel.get("price_per_night_cny"))
        if nightly is None:
            nightly = _budget_num(hotel.get("price_per_night"))
        if nightly is None:
            nightly = _budget_num(hotel.get("nightly_from"))
        if nightly is None:
            room_rows = hotel.get("rooms")
            if isinstance(room_rows, list) and room_rows and isinstance(room_rows[0], dict):
                nightly = _budget_num(room_rows[0].get("price_per_night"))
        total = _budget_num(hotel.get("total_price_cny"))
        if total is None:
            total = _budget_num(hotel.get("total_estimate"))
        if nightly is None and total is None:
            return None
        mock = bool(payload.get("is_mock")) or hotel.get("is_mock") is True
        suffix = "（演示价）" if mock else ""
        if nightly is not None:
            amount = round(nightly * rooms * nights)
            basis = (
                f"按第一条建议酒店「{name}」￥{_money_text(nightly)}/晚 × "
                f"{rooms} 间 × {nights} 晚{suffix}"
            )
            return {"name": name, "amount": amount, "basis": basis}
        src_rooms = _budget_num(payload.get("rooms")) or float(rooms)
        src_nights = _budget_num(payload.get("nights")) or float(nights)
        scale = (rooms / src_rooms) * (nights / src_nights) if src_rooms and src_nights else 1.0
        amount = round(total * scale)
        basis = f"按第一条建议酒店「{name}」全程总价 ￥{_money_text(total)}{suffix}"
        if abs(scale - 1.0) > 1e-6:
            basis += f"（折算 {rooms} 间 × {nights} 晚）"
        return {"name": name, "amount": amount, "basis": basis}

    # 附近住宿报价表：results 里优先已核验的 quote，其次同名门店参考价
    results = payload.get("results")
    if isinstance(results, list):
        for row in results:
            if not isinstance(row, dict):
                continue
            info = row.get("quote") if isinstance(row.get("quote"), dict) else None
            is_ref = info is None
            if is_ref:
                info = (
                    row.get("reference_price")
                    if isinstance(row.get("reference_price"), dict)
                    else None
                )
            if not info:
                continue
            name = str(row.get("name") or info.get("hotel_name") or "").strip()
            nightly = _budget_num(info.get("price_per_night_cny"))
            total = _budget_num(info.get("total_price_cny"))
            if nightly is not None:
                amount = round(nightly * rooms * nights)
                basis = (
                    f"按第一条建议酒店「{name}」￥{_money_text(nightly)}/晚 × "
                    f"{rooms} 间 × {nights} 晚"
                )
            elif total is not None:
                src_rooms = _budget_num(payload.get("rooms")) or float(rooms)
                src_nights = _budget_num(payload.get("nights")) or float(nights)
                scale = (rooms / src_rooms) * (nights / src_nights) if src_rooms and src_nights else 1.0
                amount = round(total * scale)
                basis = f"按第一条建议酒店「{name}」全程总价 ￥{_money_text(total)}"
            else:
                continue
            if is_ref:
                basis += "（同名门店参考价）"
            return {"name": name, "amount": amount, "basis": basis}
    return None


def _seat_price(prices: Any) -> tuple[float | None, str]:
    """从 ``search_train`` 的 ``prices``（席别 -> ￥538.5）里挑一个票价。

    优先二等座（最常被建议的席别），其次硬座/一等座/软卧/商务座，最后任一可解析项。
    """
    if not isinstance(prices, dict):
        return None, ""
    order: list[str] = []
    for key in ("二等座", "硬座", "一等座", "软卧", "商务座"):
        if key in prices:
            order.append(key)
    for key in prices:
        if key not in order:
            order.append(str(key))
    for key in order:
        price = _budget_num(prices.get(key))
        if price is not None:
            return price, key
    return None, ""


def _transport_from_artifact(
    art: dict[str, Any],
    travelers: int,
    train_prices: dict[str, tuple[float, str]] | None = None,
) -> dict[str, Any] | None:
    """从一条产物里取「第一条建议班次」及其往返票价。没有真实票价返回 None。

    ``plan_intercity`` 自己不带票价，但若同轮另调了 ``search_train(with_price=true)``，
    按车次号（直达 ``G2930`` 或中转 ``G6011/G6083``）对上它的真实票价。
    """
    payload = (art or {}).get("payload")
    if not isinstance(payload, dict):
        return None

    trains = payload.get("trains")
    if isinstance(trains, list):
        for train in trains:
            if not isinstance(train, dict):
                continue
            price, seat = _seat_price(train.get("prices"))
            if price is None:
                continue
            code = str(train.get("train_no") or train.get("code") or "").strip()
            frm = str(train.get("from_station") or "").strip()
            to = str(train.get("to_station") or "").strip()
            label = code + (f" {seat}" if seat else "")
            if frm and to:
                label += f"（{frm}→{to}）"
            amount = round(price * travelers * 2)
            basis = (
                f"按第一条建议班次「{label}」￥{_money_text(price)}/人 × "
                f"{travelers} 人 × 2（往返）"
            )
            return {"name": label, "amount": amount, "basis": basis}

    flights = payload.get("flights")
    if isinstance(flights, list):
        for flight in flights:
            if not isinstance(flight, dict):
                continue
            price = _budget_num(flight.get("price_cny"))
            if price is None:
                price = _budget_num(flight.get("price"))
            if price is None:
                continue
            code = str(
                flight.get("flight_no") or flight.get("flightNo") or flight.get("code") or ""
            ).strip()
            airline = str(flight.get("airline") or "").strip()
            label = " ".join(part for part in (code, airline) if part).strip() or "航班"
            amount = round(price * travelers * 2)
            basis = (
                f"按第一条建议班次「{label}」￥{_money_text(price)}/人 × "
                f"{travelers} 人 × 2（往返）"
            )
            return {"name": label, "amount": amount, "basis": basis}

    option = payload.get("option")
    if isinstance(option, dict) and train_prices:
        code = str(option.get("code") or "").strip()
        parts = [part.strip() for part in code.split("/") if part.strip()]
        if parts and all(part in train_prices for part in parts):
            price = sum(train_prices[part][0] for part in parts)
            seat = train_prices[parts[0]][1]
            frm = str(option.get("from_station") or "").strip()
            to = str(option.get("to_station") or "").strip()
            label = code + (f" {seat}" if seat else "")
            if frm and to:
                label += f"（{frm}→{to}）"
            amount = round(price * travelers * 2)
            basis = (
                f"按第一条建议班次「{label}」￥{_money_text(price)}/人 × "
                f"{travelers} 人 × 2（往返）"
            )
            return {"name": label, "amount": amount, "basis": basis}
    return None


def apply_budget_suggestions(
    payload: Any, artifacts: Any
) -> Any:
    """按同一轮工具结果里的第一条建议酒店/班次，更新预算的住宿与往返交通。

    预算页金额要跟聊天里推荐的东西对得上：模型可能先调 ``estimate_budget`` 再查
    酒店/车次，所以落库前统一用本轮第一条建议价重算。规则：

    - 酒店：本轮按调用顺序第一条能给出价格的建议（``search_live_hotels`` /
      ``search_nearby_prices`` / ``search_hotels`` 的第一家），住宿 =
      每晚价 × 房间数 × 晚数（只有总价时按房间/晚数折算）；
    - 交通：第一条带真实票价的班次（``search_train`` 率先有价的车次 /
      ``search_live_flights`` 的首个航班），往返交通 = 单程票价 × 人数 × 2；
    - 多个建议只取第一条；模型在 ``estimate_budget`` 里已显式传入的建议价
      （payload 已有对应 ``adjustments``）优先，不再覆盖；
    - 没有可用建议、或 payload 不是预算结构时原样返回（同一对象）。
    """
    if not isinstance(payload, dict):
        return payload
    breakdown = payload.get("breakdown")
    if not isinstance(breakdown, dict) or not breakdown:
        return payload
    arts = artifacts if isinstance(artifacts, list) else []
    travelers = int(_budget_num(payload.get("travelers")) or 1)
    days = int(_budget_num(payload.get("days")) or 1)
    nights = int(_budget_num(payload.get("nights")) or max(days - 1, 1))
    rooms = int(_budget_num(payload.get("rooms")) or max(math.ceil(travelers / 2), 1))

    existing = [dict(a) for a in (payload.get("adjustments") or []) if isinstance(a, dict)]
    done = {str(a.get("key")) for a in existing}
    new_bd = dict(breakdown)
    added: list[dict[str, Any]] = []

    if "lodging" not in done:
        for art in arts:
            if not isinstance(art, dict):
                continue
            sug = _hotel_from_artifact(art, rooms, nights)
            if not sug:
                continue
            old = round(_budget_num(new_bd.get("lodging")) or 0)
            new = int(sug["amount"])
            new_bd["lodging"] = new
            adj = {
                "key": "lodging",
                "label": _BUDGET_LABEL["lodging"],
                "from": old,
                "to": new,
                "basis": sug["basis"],
                "source": "suggestion",
            }
            existing.append(adj)
            added.append(adj)
            done.add("lodging")
            break

    if "intercity_roundtrip" not in done:
        # 先扫一遍同轮 search_train 的真实票价：plan_intercity 自己不带价，
        # 靠车次号与它对上，建议班次与预算金额才一致
        train_prices: dict[str, tuple[float, str]] = {}
        for art in arts:
            if not isinstance(art, dict):
                continue
            p = art.get("payload")
            if not isinstance(p, dict):
                continue
            rows = p.get("trains")
            if not isinstance(rows, list):
                continue
            for train in rows:
                if not isinstance(train, dict):
                    continue
                code = str(train.get("train_no") or train.get("code") or "").strip()
                if not code or code in train_prices:
                    continue
                price, seat = _seat_price(train.get("prices"))
                if price is not None:
                    train_prices[code] = (price, seat)
        # 先看「建议班次」产物（plan_intercity 的 option，才是模型真正推荐的那趟），
        # 没有再退到原始查询列表（search_train / search_live_flights 的第一条带价项）。
        # 否则同轮先查了车次列表时，会把列表里最早发车的普速车当成建议班次。
        def _is_suggested_trip(art: Any) -> bool:
            p = art.get("payload") if isinstance(art, dict) else None
            return isinstance(p, dict) and isinstance(p.get("option"), dict)

        ordered_arts = [a for a in arts if _is_suggested_trip(a)] + [
            a for a in arts if not _is_suggested_trip(a)
        ]
        for art in ordered_arts:
            sug = _transport_from_artifact(art, travelers, train_prices)
            if not sug:
                continue
            old = round(_budget_num(new_bd.get("intercity_roundtrip")) or 0)
            new = int(sug["amount"])
            new_bd["intercity_roundtrip"] = new
            adj = {
                "key": "intercity_roundtrip",
                "label": _BUDGET_LABEL["intercity_roundtrip"],
                "from": old,
                "to": new,
                "basis": sug["basis"],
                "source": "suggestion",
            }
            existing.append(adj)
            added.append(adj)
            done.add("intercity_roundtrip")
            break

    if not added:
        return payload

    total = round(sum(v for v in new_bd.values() if isinstance(v, (int, float))))
    out = dict(payload)
    out["breakdown"] = new_bd
    out["total"] = total
    out["per_person"] = round(total / travelers) if travelers > 0 else total
    out["adjustments"] = existing
    notes = list(payload.get("notes") or [])
    for adj in added:
        notes.append(
            f"{adj['label']}已按第一条建议更新：原估算 ￥{adj['from']} → ￥{adj['to']}。"
        )
    out["notes"] = notes
    return out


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
