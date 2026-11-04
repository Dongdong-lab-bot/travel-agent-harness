"""博查 Web Search Key 体检：确认 ``.env`` 里的 ``BOCHA_API_KEY`` 真的能用。

读 Key 走**工具层同一入口**（``agent_harness.tools._http.get_env``），
请求地址与响应解析也**直接复用工具层的实现**（``agent_harness.tools.web_search``）——
所以这里通过 = 工具层一定拿得到这个 Key、也一定解得开同一份响应。
绝对不会出现"体检说通了、工具却读不出来"这种两头各写一套造成的假阳性。

依次打两个最小请求：

    1. 基础搜索   ``freshness=noLimit, summary=false``   验证 Key 与配额
    2. 带摘要     ``freshness=oneYear,  summary=true``   验证行程规划要用的长摘要

退出码：``0`` 两项全通过 / ``1`` 有 Key 但请求失败 / ``2`` 没配 Key。

用法：``%PY% scripts\\probe_bocha_key.py``

排错时记住两个**已实测**的坑（都体现在下面）：
错误信息的键是 ``message`` 而不是 ``msg``；``code`` 是**字符串** ``"403"`` 而不是整数。
两者都会让"证据消失"——只看到 ``msg=None``，白跑一轮。所以失败时
本脚本会连**原始响应体 + log_id** 一起打出来。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent_harness.tools._http import TIMEOUT, as_int, build_session, get_env  # noqa: E402
from agent_harness.tools.web_search import (  # noqa: E402
    BOCHA_ENDPOINT,
    bocha_error_message,
    bocha_pages,
    parse_bocha_payload,
)

#: 博查失败时既可能改 HTTP 状态码，也可能在 body 里回 ``code``；两处都要认。
_HINT: dict[int, str] = {
    400: "请求参数不合法",
    401: "API Key 无效或没带上（检查 .env 里的 BOCHA_API_KEY 是否填对）",
    403: (
        "额度不足。新账号默认是 0 额度，**光建 Key 不够**："
        "去 open.bochaai.com 的「资源包」页领取免费试用额度，"
        "再到首页「兑换」输入口令可再叠一份"
    ),
    429: "请求频率超限（放慢一点再试）",
    500: "博查服务端错误，稍后重试",
}


def _search_summary(payload: dict) -> str:
    """把响应压成一行可读结论。"""
    items = parse_bocha_payload(payload)
    if not items:
        return "webPages.value 为空，或所有条目都缺可用的 url"
    total = bocha_pages(payload).get("totalEstimatedMatches", "-")
    raw_items = [
        item for item in (bocha_pages(payload).get("value") or []) if isinstance(item, dict)
    ]
    has_summary = any(str(item.get("summary") or "").strip() for item in raw_items)
    return (
        f"命中 {len(items)} 条（估算总量 {total}），"
        f"首条：{items[0]['title']}，长摘要：{'有' if has_summary else '无'}"
    )


#: (名称, 请求体, 摘要函数)
_CHECKS: list[tuple[str, dict[str, Any], Callable[[dict], str]]] = [
    (
        "基础搜索 noLimit / 不带摘要",
        {"query": "成都三日游 行程 攻略", "freshness": "noLimit", "summary": False, "count": 5},
        _search_summary,
    ),
    (
        "带摘要   oneYear  / summary",
        {"query": "故宫博物院 开放时间 门票", "freshness": "oneYear", "summary": True, "count": 3},
        _search_summary,
    ),
]


def _hit(session, name: str, body: dict, key: str, summarize) -> bool:
    t0 = time.perf_counter()
    try:
        resp = session.post(
            BOCHA_ENDPOINT,
            json=body,
            headers={
                "Authorization": f"Bearer {key}",
                "Content-Type": "application/json",
            },
            timeout=TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 —— 体检脚本要能自己报告失败
        print(f"  [NO] {name}：连接失败 {type(exc).__name__}: {exc}")
        return False
    ms = (time.perf_counter() - t0) * 1000

    try:
        payload = resp.json()
    except ValueError:
        print(f"  [NO] {name}：HTTP {resp.status_code}，返回不是 JSON：{resp.text[:80]}")
        return False

    code = as_int(payload.get("code"))
    code_bad = code is not None and code not in (0, 200)
    if resp.status_code != 200 or code_bad:
        effective = code if code_bad else resp.status_code
        hint = _HINT.get(effective, "")
        # 失败时**必须把原始证据打出来**（见模块 docstring 里的两个坑）。
        print(f"  [NO] {name}：HTTP {resp.status_code} code={payload.get('code')}")
        if bocha_error_message(payload):
            print(f"       博查说：{bocha_error_message(payload)}")
        if payload.get("log_id"):
            print(f"       log_id：{payload['log_id']}（找客服时给这个）")
        if hint:
            print(f"       -> {hint}")
        print(f"       原始响应：{' '.join(resp.text.split())[:200]}")
        return False

    if not parse_bocha_payload(payload):
        print(
            f"  [NO] {name}：HTTP 200 但解析不出结果"
            f"（log_id={payload.get('log_id')}，可能是配额没生效或接口结构变了）"
        )
        return False

    print(f"  [OK] {name}：{ms:.0f} ms，{summarize(payload)}")
    return True


def main() -> int:
    key = get_env("BOCHA_API_KEY")

    print("博查 Web Search Key 体检")
    print("-" * 46)
    if not key:
        print("未检测到 BOCHA_API_KEY，跳过体检。")
        print()
        print("配置方法：打开项目根目录的 .env，把这一行填上你的 Key：")
        print("    BOCHA_API_KEY=")
        print("（.env 已被 .gitignore 忽略，不会进版本库。）")
        return 2

    print(f"Key：{key[:4]}****{key[-4:]}（长度 {len(key)}）")
    print(f"端点：{BOCHA_ENDPOINT}")
    print()

    session = build_session()
    passed = 0
    for name, body, summarize in _CHECKS:
        if _hit(session, name, body, key, summarize):
            passed += 1

    print()
    print(f"结果：{passed}/{len(_CHECKS)} 项通过")
    if passed < len(_CHECKS):
        print()
        print("排查顺序：")
        print("  1. 403 = 额度不足：新账号默认 0 额度，必须先去「资源包」页领取免费额度")
        print("     （或在首页「兑换」输口令再叠一份）；只创建 Key 不等于有额度")
        print("  2. 401 = Key 无效（注意粘贴时前后不要带空格）")
        print("  3. 429 = 请求太快，稍等再试")
    return 0 if passed == len(_CHECKS) else 1


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001 —— 没有 reconfigure 的流就跳过
        pass
    raise SystemExit(main())
