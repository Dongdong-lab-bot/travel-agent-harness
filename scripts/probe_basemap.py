"""体检浏览器端 Key（``TENCENT_MAP_JS_KEY``）**能不能真的画出底图**。

为什么需要这个脚本
------------------
服务端那把 Key 有 ``scripts/probe_tmap_key.py`` 可查（地点检索 / 地理编码 / 路线都能试），
但浏览器端这把**没有任何命令行接口能"试一下"**：它的用途是让 JS SDK 在页面里
拉底图瓦片，瓦片地址由 SDK 内部拼出来，命令行拼不出来。

结果就是：SDK 能加载、地图对象能创建、红点和蓝线都画得好好的，
**底图却是一片空白网格** —— 2026-11-02 用户就这么截过一次图（当时是百度，
瓦片一律 ``403``）。所以这个脚本用真浏览器（Playwright）做一次最小复现：
只加载 ``gljs`` 的 SDK、放一张空地图，然后数一数地图域名上的响应码。判定标准很硬：

* 出现 **401 / 403** 的地图域名请求 → 这把 Key 拿不到底图
  （没启用「JavaScript API GL」/ 白名单类型不是「授权 Referer」/ Referer 不含本机）；
* 只有 200 且 ``tilesloaded`` 事件触发 → 底图正常。

2026-11-25 起底图源从百度换成了腾讯 GL，所以本脚本跟着改写：
SDK 地址、构造参数、事件名全按 TMap GL（``new TMap.LatLng(lat, lng)`` **纬度在前**，
与百度 ``BMapGL.Point(lng, lat)`` 相反 —— 这里刻意保留一行对照，省得下次又踩）。

用法::

    python scripts/probe_basemap.py

若 Playwright 升级过、本地浏览器还是旧版本（``Executable doesn't exist at
...ms-playwright/chromium-XXXX``），要么跑一次 ``playwright install chromium``，
要么指一个现成的：

    set PROBE_CHROME=C:\\Users\\<你>\\AppData\\Local\\ms-playwright\\chromium-1243\\chrome-win64\\chrome.exe

退出码：0 正常，1 底图不可用，2 缺依赖 / 缺 Key。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PAGE = """<!doctype html><meta charset="utf-8">
<style>html,body{margin:0}#box{width:800px;height:400px}</style>
<div id="box"></div>
<script>
window.__log = [];
window.__ok = false;
function init() {
  try {
    // TMap.LatLng(纬度, 经度) —— 纬度在前。百度是 Point(lng, lat)，别照抄旧代码。
    var map = new TMap.Map('box', {
      center: new TMap.LatLng(22.543527, 114.057939),
      zoom: 12,
      viewMode: '2D'
    });
    map.on('tilesloaded', function () { window.__log.push('tilesloaded'); });
    window.__ok = true;
  } catch (e) { window.__log.push('ERR ' + e.message); }
}
var s = document.createElement('script');
// gljs **不需要 callback 参数**：脚本加载完 window.TMap 就有了，用 onload 更早更稳。
s.src = 'https://map.qq.com/api/gljs?v=1.exp&key=__AK__';
s.onload = init;
s.onerror = function () { window.__log.push('ERR sdk not loaded'); };
document.head.appendChild(s);
</script>
"""

#: 只统计"地图自己发的请求"：底图瓦片、矢量切片、样式与 SDK 本体。
#: 不做精确域名白名单 —— 腾讯的瓦片域名会在 ``rt0~rt3.map.gtimg.com`` /
#: ``map.qq.com`` / ``minedata`` 之间变，写死会漏。
_MAP_HOSTS = ("map.qq.com", "gtimg.com", "minedata", "qq.com/tile")


def _is_map_url(url: str) -> bool:
    return any(host in url for host in _MAP_HOSTS)


def read_key() -> str:
    """读 Key 走**工具层同一入口**，避免脚本与工具对"配没配"判断不一致。"""
    from agent_harness.tools import _tencent

    return _tencent.get_js_key()


def main() -> int:
    key = read_key()
    if not key:
        print("[跳过] 没配 TENCENT_MAP_KEY / TENCENT_MAP_JS_KEY —— 网页底图本来就是可选加分项。")
        return 2

    try:
        from playwright.sync_api import sync_playwright
    except Exception:  # noqa: BLE001
        print("[跳过] 没装 playwright：pip install playwright && playwright install chromium")
        print("       底图问题可以在浏览器 F12 → Network 里看地图域名是不是 401/403。")
        return 2

    codes: dict[int, int] = {}
    bad_url = ""
    bad_status = 0

    tmp = ROOT / "_probe_basemap.html"
    tmp.write_text(PAGE.replace("__AK__", key), encoding="utf-8")
    try:
        with sync_playwright() as pw:
            exe = os.environ.get("PROBE_CHROME", "").strip()
            browser = pw.chromium.launch(**({"executable_path": exe} if exe else {}))
            page = browser.new_page(viewport={"width": 900, "height": 500})

            def on_response(resp) -> None:
                nonlocal bad_url, bad_status
                if not _is_map_url(resp.url):
                    return
                codes[resp.status] = codes.get(resp.status, 0) + 1
                if resp.status >= 400 and not bad_url:
                    bad_url, bad_status = resp.url, resp.status

            page.on("response", on_response)
            page.goto(tmp.as_uri())
            page.wait_for_timeout(7000)
            sdk_ok = page.evaluate("window.__ok === true")
            tiles = page.evaluate("window.__log.includes('tilesloaded')")
            logs = page.evaluate("window.__log")
            browser.close()
    finally:
        tmp.unlink(missing_ok=True)

    print(f"Key     : {key[:6]}…（{len(key)} 位）")
    print(f"SDK     : {'加载并创建了地图' if sdk_ok else '没起来'}")
    print(f"响应码  : {codes or '（一条地图域名请求都没有）'}")

    if not sdk_ok:
        print("\n[不可用] SDK 都没起来。")
        for line in logs:
            print(f"  页面日志：{line}")
        print("  按顺序查（腾讯位置服务 → 控制台 → 该 Key → 启用产品）：")
        print("   1. 勾上「JavaScript API GL」—— 底图只认这一项，勾成「JavaScript API」是两回事；")
        print("   2. 该产品的白名单类型选「授权 Referer」，值填 *（本地端口会变）；")
        print("   3. Key 复制完整 —— 腾讯的 Key 是 5 段横线分隔，少一段报 190/301。")
        return 1

    if bad_url:
        print(f"\n[不可用] 地图请求被拒绝（HTTP {bad_status}）：{bad_url[:120]}")
        print("  这是**授权**问题，不是网络问题。按顺序查：")
        print("   1. 该 Key 有没有启用「JavaScript API GL」；")
        print("   2. 该产品的白名单类型是不是「授权 Referer」、值是否包含 * ;")
        print("   3. 控制台「配额管理」里这个接口的「已分配」是不是 0（新 Key 最常见，报 121）。")
        print("  注意：这与页面能不能打开无关 —— 红点、折线、行程卡片都正常，只是没有底图。")
        return 1

    if not tiles:
        print("\n[存疑] 没有 4xx，但 7 秒内也没等到 tilesloaded —— 可能是网络慢，重跑一次。")
        return 1

    print("\n[通过] 底图瓦片正常加载。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
