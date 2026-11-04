"""按接口分池、按自然日失效的**额度熔断**原语（两家地图服务共用）。

## 为什么需要它

腾讯与高德都把额度**按接口分池**：同样是"今天用完了"，``place/v1/search`` 用尽
不代表 ``geocoder/v1`` 用尽。额度用尽后接口会一直报同一个错，而调用方还是会
一次次地试 —— 一次行程 12 个地名就是 12 次无效请求：慢、日志脏，还容易被误判成
"服务挂了"。

所以命中"额度用尽"之后就记一笔，**本进程内不再打同一个接口**。

## 三条设计约束（都是踩过才定的）

1. **每个 provider 各自一张表**（由调用方传入 ``table``）。绝不能共用一张 ——
   腾讯 121 若把高德一起熔断，兜底链就永远走不到，"先腾讯后高德"等于没做。
2. **只在进程内、且按自然日**：不落盘。次日 0 点会重置，用户也可能临时提额；
   一个跨进程的"永黑名单"比多试一次贵得多。
3. **``today`` 由调用点传入**，本模块内部**不读系统时间**。原因：离线用例要能
   模拟"跨天"，它 monkeypatch 的是各 provider 模块里的 ``_today``；如果这里自己
   调 ``date.today()``，那条用例不会红，而是变成"永远不恢复"或"永远恢复" ——
   两种都是**假绿**。

## 错误文案也是协议的一部分

"今天已熔断"的那句话由 ``exhausted_error()`` 统一生成，门面 ``_geo`` 靠
``is_exhausted_error()`` 认它，从而把它归类成 ``breaker_open`` 而不是网络故障。
文案改一次就够，不要在别处再拼一份。
"""

from __future__ import annotations

__all__ = [
    "EXHAUSTED_PREFIX",
    "exhausted_error",
    "is_exhausted",
    "is_exhausted_error",
    "mark_exhausted",
    "reset",
    "snapshot",
]

#: 熔断表的形状：完整 URL -> 判定当日的 ``YYYY-MM-DD``。
Table = dict[str, str]

#: 熔断时返回的错误短语前缀。门面按它区分"额度"与"网络"。
EXHAUSTED_PREFIX = "daily quota exhausted earlier today"


def is_exhausted(table: Table, url: str, today: str) -> bool:
    """这个接口今天已经被判定用尽了吗（日期一变自动失效）。"""
    return table.get(url) == today


def mark_exhausted(table: Table, url: str, today: str) -> None:
    """记一笔"今天这个接口用尽了"。只有真正的额度错误才该调它。"""
    table[url] = today


def reset(table: Table) -> None:
    """清空一张熔断表（测试与体检脚本用）。"""
    table.clear()


def snapshot(table: Table, today: str) -> dict[str, str]:
    """今天被判定用尽的接口（url -> 日期）的**副本**，调试与体检用。"""
    return {url: day for url, day in table.items() if day == today}


def exhausted_error(url: str) -> str:
    """熔断后不再发请求时返回的那句话（**一处生成，门面按前缀识别**）。"""
    short = url.split("/ws/")[-1].split("amap.com/v3/")[-1]
    return (
        f"{EXHAUSTED_PREFIX} ({short}) —— 今天不再重试，次日 0 点重置"
    )


def is_exhausted_error(error: str | None) -> bool:
    """这句错误是不是"今天已熔断"（而不是网络故障）。"""
    return bool(error) and str(error).startswith(EXHAUSTED_PREFIX)
