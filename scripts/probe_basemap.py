"""体检浏览器端 AK（``BAIDU_MAP_JS_AK``）**能不能真的画出底图**。

为什么需要这个脚本
------------------
服务端那把 AK 有 ``scripts/probe_map_key.py`` 可查（地理编码 / 路线都能试），
但浏览器端这把**没有任何命令行接口能"试一下"**：它的用途是让 JS SDK 在页面里
拉底图瓦片，瓦片地址里的 ``param`` 是前端加密出来的，命令行拼不出来。

结果就是：SDK 能加载、地图对象能创建、红点和蓝线都画得好好的，
**底图却是一片空白网格** —— 2026-11-02 用户就是这么截的图，
而控制台里瓦片请求是 ``403`` ＋ ``X-Error-Info: auth_remote``。

所以这个脚本用真浏览器（Playwright）做一次最小复现：只加载 ``type=webgl`` 的
SDK、放一张空地图，然后数一数百度域名的响应码。判定标准很硬：

* 瓦片请求出现 **403** → 这把 AK 拿不到底图（**没勾 `jsapi底图`** /
  校验方式不是 Referer 白名单 / Referer 白名单不含本机）；
* 只有 200 且 ``tilesloaded`` 触发 → 底图正常。

``X-Error-Info: auth_remote`` 是百度瓦片服务给的原因码，看得到就直接打出来。

用法::

    python scripts/probe_basemap.py

退出码：0 正常，1 底图不可用，2 缺依赖 / 缺 AK。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ENV = ROOT / ".env"

PAGE = """<!doctype html><meta charset="utf-8">
<style>html,body{margin:0}#box{width:800px;height:400px}</style>
<div id="box"></div>
<script>
window.__log = [];
window.__ok = false;
window.__cb = function () {
  try {
    var map = new BMapGL.Map('box');
    map.centerAndZoom(new BMapGL.Point(114.06, 22.54), 12);
    map.addEventListener('tilesloaded', function () { window.__log.push('tilesloaded'); });
    window.__ok = true;
  } catch (e) { window.__log.push('ERR ' + e.message); }
};
var s = document.createElement('script');
s.src = 'https://api.map.baidu.com/api?v=3.0&type=webgl&ak=__AK__&callback=__cb';
document.head.appendChild(s);
</script>
"""


def read_key() -> str:
    if not ENV.is_file():
        return ""
    for line in ENV.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.startswith("BAIDU_MAP_JS_AK="):
            return line.split("=", 1)[1].strip()
    return ""


def main() -> int:
    key = read_key()
    if not key:
        print("[跳过] .env 里没有 BAIDU_MAP_JS_AK —— 网页底图本来就是可选加分项。")
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        print("[跳过] 没装 playwright：pip install playwright && playwright install chromium")
        print("       底图问题可以在浏览器 F12 → Network 里筛 bdimg，看是不是 403。")
        return 2

    codes: dict[int, int] = {}
    error_info = ""
    tile_hint = ""

    tmp = ROOT / "_probe_basemap.html"
    tmp.write_text(PAGE.replace("__AK__", key), encoding="utf-8")
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 900, "height": 500})

            def on_response(resp) -> None:
                nonlocal error_info, tile_hint
                if "bdimg.com" not in resp.url and "map.baidu.com" not in resp.url:
                    return
                codes[resp.status] = codes.get(resp.status, 0) + 1
                if resp.status >= 400 and not error_info:
                    error_info = resp.headers.get("x-error-info", "") or ""
                    if "vtile" in resp.url:
                        tile_hint = "底图瓦片"

            page.on("response", on_response)
            page.goto(tmp.as_uri())
            page.wait_for_timeout(7000)
            sdk_ok = page.evaluate("window.__ok === true")
            tiles = page.evaluate("window.__log.includes('tilesloaded')")
            browser.close()
    finally:
        tmp.unlink(missing_ok=True)

    print(f"AK      : {key[:6]}…（{len(key)} 位）")
    print(f"SDK     : {'加载并创建了地图' if sdk_ok else '没起来'}")
    print(f"响应码  : {codes or '（一条百度域名请求都没有）'}")

    bad = codes.get(403, 0) + codes.get(401, 0)
    if not sdk_ok:
        print("\n[不可用] SDK 都没起来：检查 AK 是否填对、应用类型是不是「浏览器端」。")
        return 1
    if bad:
        print(f"\n[不可用] {tile_hint or '有请求'}被拒绝（HTTP 403）。"
              f"{'百度给的原因：' + error_info if error_info else ''}")
        print("  按顺序查（都在百度地图开放平台 → 应用管理 → 该 AK）：")
        print("   1. 启用服务里勾上「jsapi底图」—— 底图瓦片只认这一项；")
        print("      控制台的勾选列表里**没有**「JavaScript API GL」这个名字，别去找它。")
        print("      只勾「Javascript API」也能加载 SDK、能建图、能画点线，但瓦片一律 403。")
        print("   2. 校验方式选「Referer 白名单」，不要用 IP 白名单")
        print("   3. Referer 白名单填 * 或 http://127.0.0.1:8000/")
        print("  注意：这与页面能不能打开无关 —— 红点、折线、行程卡片都正常，只是没有底图。")
        return 1
    if not tiles:
        print("\n[存疑] 没有 403，但 7 秒内也没等到 tilesloaded —— 可能是网络慢，重跑一次。")
        return 1

    print("\n[通过] 底图瓦片正常加载。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
