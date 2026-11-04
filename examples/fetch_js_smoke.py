"""联网冒烟 W4：浏览器渲染链路（``fetch`` 的自动兜底 + ``fetch_js``）。

**不需要 API Key**；也**不需要外网** —— 这是刻意的设计。

为了把"静态抓取读不到、渲染抓取读得到"这件事证成**确定的事实**（而不是
碰运气看某个网站今天长什么样），本脚本会在本机起一个临时 HTTP 服务，
它返回的页面正文**只由 JavaScript 动态写入**。三段验证：

    1. ``fetch``（关掉兜底）  -> 只能读到"正在加载..."，拿不到正文；
    2. ``fetch_js``           -> 浏览器执行完脚本，正文完整出现；
    3. ``fetch``（兜底打开）  -> **自己**发现读不到就换浏览器，一次调用拿回正文。

第 3 段是本项目"读取分层策略"（架构决策 D-11：``requests`` 为主、
Playwright 有条件兜底）的可复现证据：同一份 HTML、同一行调用代码，
只是让不让它兜底。

**可选依赖**：需要 ``playwright`` + ``chromium``。没装时本脚本以退出码
``SKIP_EXIT``（77）结束，由 ``run_milestones.py`` 记为"跳过"而不是"失败"。
"""

from __future__ import annotations

import http.server
import json
import os
import threading

from _common import BAR, SKIP_EXIT, fail, ok, step, title

# 本机地址不该走代理；显式声明一下，避免 http_proxy 环境变量把它带偏。
os.environ.setdefault("NO_PROXY", "127.0.0.1,localhost")
os.environ.setdefault("no_proxy", "127.0.0.1,localhost")

from agent_harness.tools import build_default_registry  # noqa: E402
from agent_harness.tools.fetch_js import (  # noqa: E402
    chromium_available,
    playwright_available,
)
from agent_harness.tools.web_fetch import _JS_MIN_HTML  # noqa: E402

#: 只有 JS 执行后才存在的正文。字符串用数组拼出来，
#: 确保它不可能出现在静态 HTML 源码里。
_JS_PAGE = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>动态渲染演示页</title></head>
<body>
  <div id="app">正在加载...</div>
  <script>
    var lines = [
      '这是由 JavaScript 动态渲染出来的正文内容。',
      '静态抓取只能看到一个空的加载占位符，因为源码里根本没有这段文字。',
      '真实浏览器执行页面脚本之后，这些内容才会出现在 DOM 里，',
      '于是 fetch_js 就能像读普通网页一样把它抽出来交给模型。',
      '这段文字足够长，是为了越过正文抽取器的最小长度阈值。'
    ];
    document.getElementById('app').innerHTML = '<p>' + lines.join('</p><p>') + '</p>';
  </script>
  <!-- 下面这段是刻意的填充：真实的单页应用外壳（框架运行时 + 打包产物）
       总是有几百 KB，而 fetch 的浏览器兜底只在"抽不到正文、但源码明显不小"
       时才触发。页面太小会让这个冒烟测不到真实场景。 -->
  <!-- %s -->
</body></html>
""" % ("pad " * 320)


class _DynamicHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        body = _JS_PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:  # noqa: A003
        pass  # 别把访问日志刷到屏幕上


def _serve_local_page() -> tuple[http.server.ThreadingHTTPServer, str]:
    """在随机空闲端口起一个只返回动态页面的服务。"""
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DynamicHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}/"


def main() -> int:
    title("联网冒烟 W4：fetch_js 渲染抓取（Playwright）")

    if not playwright_available():
        print("\n[跳过] 未安装可选依赖 playwright。")
        print("       安装方式： pip install -r requirements-web.txt")
        print("                  playwright install chromium")
        return SKIP_EXIT
    if not chromium_available():
        print("\n[跳过] playwright 已装，但浏览器内核尚未下载。")
        print("       安装方式： playwright install chromium")
        return SKIP_EXIT

    registry = build_default_registry()
    print(f"已注册工具: {registry.names()}")

    # 自守前提：页面必须够大，否则第三段（自动兜底）测的是"门槛没被越过"
    # 而不是"兜底没生效" —— 那种绿是没有价值的绿。
    if len(_JS_PAGE) < _JS_MIN_HTML:
        fail(
            f"演示页只有 {len(_JS_PAGE)} 字，小于兜底门槛 {_JS_MIN_HTML} —— "
            "第三段会形同虚设，请加大填充"
        )
        return 1

    httpd, url = _serve_local_page()
    print(f"本地动态页面: {url}（源码 {len(_JS_PAGE)} 字）")
    try:
        # ---------- 1) 静态抓取（关掉兜底）：读不到 ----------
        step("1) fetch + FETCH_JS_FALLBACK=0（纯静态 HTTP 请求）")
        os.environ["FETCH_JS_FALLBACK"] = "0"
        static = json.loads(registry.execute("fetch", {"url": url}))
        static_text = static.get("content", "")
        if "error" in static:
            print(f"  结果：拿不到正文 -> {static['error']}")
            print(f"  提示：{static.get('hint', '')}")
            static_ok = True
        else:
            print(f"  结果：抽到 {static.get('total_chars', 0)} 字")
            print(f"  内容：{static_text[:120]!r}")
            static_ok = "动态渲染出来" not in static_text

        # ---------- 2) 渲染抓取：读到了 ----------
        step("2) fetch_js（真实浏览器渲染）读同一个动态页面")
        rendered = json.loads(registry.execute("fetch_js", {"url": url}))
        if "error" in rendered:
            fail(f"fetch_js 失败：{rendered['error']}")
            print(f"  提示：{rendered.get('hint', '')}")
            return 1

        print(f"  标题      : {rendered['title']}")
        print(f"  抽取器    : {rendered['extractor']}")
        print(f"  全文字数  : {rendered['total_chars']}")
        print(f"  已渲染    : {rendered['rendered']}")
        print(f"\n{BAR}\n渲染出的正文：\n{BAR}")
        print(rendered["content"][:400])

        if "动态渲染出来" not in rendered["content"]:
            fail("fetch_js 没有读到 JS 动态写入的正文，渲染可能没生效")
            return 1

        # ---------- 3) fetch 自动兜底：一次调用就拿到 ----------
        step("3) fetch + 兜底打开（默认）：应当自己换浏览器并成功")
        os.environ.pop("FETCH_JS_FALLBACK", None)  # 恢复默认 = 开启
        auto = json.loads(registry.execute("fetch", {"url": url}))
        auto_reason = auto.get("js_fallback")
        if "error" in auto:
            fail(f"自动兜底没有生效：{auto['error']}")
            print("  提示：确认 .env 里没有把 FETCH_JS_FALLBACK 设成 0")
            return 1
        print(f"  兜底理由  : {auto_reason}")
        print(f"  抽取器    : {auto.get('extractor')}")
        print(f"  全文字数  : {auto.get('total_chars')}")
        if auto_reason != "thin-text-but-html-is-big" or "动态渲染出来" not in auto.get(
            "content", ""
        ):
            fail("fetch 没有按预期自动兜底（应返回 js_fallback=thin-text-but-html-is-big）")
            return 1

        # ---------- 4) 对比结论 ----------
        step("4) 对比")
        print(f"  fetch（关兜底）-> {'读不到动态正文（符合预期）' if static_ok else '竟然读到了，需复查'}")
        print(f"  fetch_js        -> 读到 {rendered['total_chars']} 字动态正文（符合预期）")
        print(f"  fetch（开兜底）-> 自动兜底后读到 {auto.get('total_chars')} 字（符合预期）")
        if not static_ok:
            fail("静态抓取不该读到 JS 内容，请检查测试页是否泄漏了正文")
            return 1

        # ---------- 5) 错误路径 ----------
        step("5) 错误路径（确认失败也不抛异常）")
        bad_url = json.loads(registry.execute("fetch_js", {"url": "not-a-url"}))
        print(f"  非法 url -> {bad_url['error']}")
        assert "error" in bad_url

        ok(
            "W4 通过：fetch 纯静态读不到，fetch_js 与 fetch 自动兜底都读到 "
            f"{rendered['total_chars']} 字 —— 渲染链路与兜底策略均有效"
        )
        return 0
    finally:
        os.environ.pop("FETCH_JS_FALLBACK", None)
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
