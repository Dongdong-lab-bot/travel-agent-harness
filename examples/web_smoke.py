"""阶段三冒烟：真实联网验证 ``search`` / ``fetch`` 两个工具。

**不需要 API Key**（不调用模型），但**需要网络**。

运行::

    python examples/web_smoke.py

它走的是模型将来会走的同一条路径 —— ``registry.execute(name, arguments)``，
因此同时验证了「参数校验 -> 调用 -> 序列化」整条链路。

通过标准：
    1. ``search`` 返回可解析的 JSON，且带 url 的候选来源 >= 1 条；
    2. ``fetch`` 能对其中一条 url 抽出正文（长度可观、标题非空）；
    3. 两者都**不抛异常**，失败也以错误 JSON 形式返回。

为什么准备**多个查询词**：搜索引擎的候选池会随时间和 IP 状态变化 ——
实测某次 8 条候选**全部**是 ``baijiahao.baidu.com``，而该站点当时对本机
全量弹「百度安全验证」（302 到 ``wappass.baidu.com/static/captcha``），
于是"换一个来源继续"这条降级链无处可走。这不是 ``fetch`` 的问题
（同一时刻 ``www.gov.cn`` 能正常抽出正文），而是**候选池单点化**。
所以本脚本自己也要走降级链：一个查询词的候选全军覆没时换下一个查询词，
换到成功为止。断言标准不变 —— 仍然必须真抽出一篇够长的正文。
"""

from __future__ import annotations

import json
from urllib.parse import urlparse

from _common import BAR, fail, ok, step, title

from agent_harness.tools import build_default_registry

#: 依次尝试的查询词。第一个是主场景，后面的是"候选池单点化"时的备选。
QUERIES = (
    "杭州 三日游 攻略 行程 安排",
    "杭州旅游 官方 文旅局 景点 开放时间",
)
CANDIDATES = 8

#: "读到正文"的门槛（字数）。**循环判据与最终断言共用这一个常量**。
#:
#: 循环里原本只判"没有 error"，那是错的：404 页 / 只剩导航的页面会返回
#: HTTP 200 + 一小段站内文字，既不是错误、也不像正文。实测踩到过 ——
#: 某条候选是搜狐的失效链接，渲染后只抽出 97 字全是导航（"您访问的页面不见了"），
#: 却被当成"成功"立刻 break，于是整个查询词白费。
MIN_USEFUL_CHARS = 200


def _hosts(results: list[dict]) -> str:
    """把候选来源按域名归并成 ``3x a.com, 2x b.com`` 这样的一行摘要。"""
    counts: dict[str, int] = {}
    for item in results:
        host = urlparse(item.get("url", "")).netloc.lower() or "?"
        counts[host] = counts.get(host, 0) + 1
    ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    return ", ".join(f"{n}x {host}" for host, n in ordered)


def main() -> int:
    title("阶段三冒烟：search / fetch 真实联网")
    registry = build_default_registry()
    print(f"已注册工具: {registry.names()}")

    page: dict | None = None
    used_url = ""
    used_query = ""
    used_source = ""
    hit_count = 0
    attempts: list[str] = []

    for query in QUERIES:
        # ---------- 1) search ----------
        step(f"1) search(query={query!r}, max_results={CANDIDATES})")
        raw = registry.execute("search", {"query": query, "max_results": CANDIDATES})
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            fail("search 返回值不是合法 JSON")
            print(raw[:500])
            return 1

        if "error" in payload:
            print(f"  跳过（{payload['error']}）")
            attempts.append(f"search({query!r}) -> {payload['error']}")
            continue

        results = payload["results"]
        print(f"  命中 {len(results)} 条，来源 = {payload['source']}")
        print(f"  域名分布 = {_hosts(results)}")
        for i, item in enumerate(results, 1):
            print(f"\n  [{i}] {item['title']}")
            print(f"      {item['url']}")
            print(f"      {item['snippet'][:100]}")

        if not results:
            print("  跳过（search 返回空结果）")
            attempts.append(f"search({query!r}) -> 空结果")
            continue

        # ---------- 2) fetch ----------
        # 单条网页读不到不算致命（可能反爬 / 需要登录 / 纯前端渲染），
        # 这正是"降级链"的意义：换一个来源继续。这里依次试到成功为止。
        step(f"2) fetch：依次尝试 {len(results)} 条候选来源，直到读到正文")
        for index, item in enumerate(results, 1):
            candidate = item["url"]
            outcome = json.loads(
                registry.execute("fetch", {"url": candidate, "max_chars": 1500})
            )
            if "error" in outcome:
                print(f"  [{index}] 跳过（{outcome['error']}）：{candidate}")
                continue
            if len(outcome.get("content", "")) < MIN_USEFUL_CHARS:
                print(
                    f"  [{index}] 跳过（正文仅 {outcome.get('total_chars', 0)} 字，"
                    f"多半是 404 或只剩导航）：{candidate}"
                )
                continue
            print(f"  [{index}] 成功：{candidate}")
            page, used_url = outcome, candidate
            break

        if page is not None:
            used_query = query
            used_source = payload["source"]
            hit_count = len(results)
            break

        print(f"  跳过（{len(results)} 条候选都读不到正文，换下一个查询词）")
        attempts.append(f"fetch({query!r}) -> {len(results)} 条候选全部不可读")

    if page is None:
        fail("所有查询词都拿不到可读正文")
        for line in attempts:
            print(f"    - {line}")
        print("\n提示：这通常意味着当前 IP 被主要来源弹了验证码，而非工具故障。")
        return 1

    print(f"\n  采用查询词: {used_query!r}（来源 = {used_source}）")
    print(f"  标题      : {page['title']}")
    print(f"  抽取器    : {page['extractor']}")
    print(f"  全文字数  : {page['total_chars']}")
    print(f"  是否截断  : {page['truncated']}")
    print(f"\n{BAR}\n正文前 300 字：\n{BAR}")
    print(page["content"][:300])

    if page["total_chars"] < MIN_USEFUL_CHARS:
        fail(f"fetch 抽出的正文过短（{page['total_chars']} 字），抽取器可能没命中")
        return 1

    # ---------- 3) 错误路径 ----------
    step("3) 错误路径（确认失败也不抛异常）")
    bad_url = json.loads(registry.execute("fetch", {"url": "not-a-url"}))
    bad_args = json.loads(registry.execute("search", "{}"))
    print(f"  非法 url    -> {bad_url['error']}")
    print(f"  缺参数      -> {bad_args['error']}")
    assert "error" in bad_url and "error" in bad_args

    ok(
        f"阶段三冒烟通过：search 命中 {hit_count} 条，"
        f"fetch 从 {used_url} 抽出 {page['total_chars']} 字正文（{page['extractor']}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
