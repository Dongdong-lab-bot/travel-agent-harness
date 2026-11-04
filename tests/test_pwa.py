"""PWA 的离线用例（6C.12）：清单、图标、service worker 的三条硬规矩。

这些断言都**不需要浏览器**：读文件、解 JSON、看 PNG 头、做几处顺序检查。
"装得上、能离线打开"这件事必须在真浏览器里验（见
``examples/pwa_smoke.py``，它真的断网重载一次），但下面这些能保证
**即便浏览器那条没跑、（更常见的）改了代码忘了改资源时也能立刻发现**。

守的重点是**顺序**：``/api/`` 的跳过必须发生在 ``respondWith`` **之前**。
写成"先接管、发现是 /api/ 再放行"是不行的 —— ``respondWith`` 一调，
SSE 那条长连接就被 SW 接管了，事件流会卡住或直接被缓存住。
这种 bug 只在真机上看得到，所以在此处用顺序断言把它钉住。
"""

from __future__ import annotations

import json
import re
import struct
from pathlib import Path

import pytest

import web_server

WEB = Path(__file__).resolve().parents[1] / "web"


def _read(name: str) -> str:
    return (WEB / name).read_text(encoding="utf-8")


# ----------------------------------------------------------------------
# 清单
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def manifest() -> dict:
    return json.loads(_read("manifest.webmanifest"))


def test_manifest_parses(manifest: dict) -> None:
    assert isinstance(manifest, dict)


@pytest.mark.parametrize(
    "key", ["name", "short_name", "start_url", "display", "icons", "theme_color"]
)
def test_manifest_has_required_keys(manifest: dict, key: str) -> None:
    assert key in manifest, f"PWA 清单缺 {key}"


def test_manifest_standalone(manifest: dict) -> None:
    assert manifest["display"] == "standalone"
    assert manifest["start_url"] == "/"
    assert manifest["scope"] == "/"


def test_manifest_has_both_sizes_and_maskable(manifest: dict) -> None:
    sizes = {icon["sizes"] for icon in manifest["icons"]}
    assert "192x192" in sizes
    assert "512x512" in sizes
    purposes = " ".join(icon.get("purpose", "") for icon in manifest["icons"])
    assert "maskable" in purposes, "没有 maskable 图标，Android 会自己加白边"


def test_manifest_icon_files_exist(manifest: dict) -> None:
    for icon in manifest["icons"]:
        path = WEB / icon["src"].lstrip("/")
        assert path.is_file(), f"清单引用了不存在的图标 {icon['src']}"
        assert icon["type"] == "image/png"


# ----------------------------------------------------------------------
# 图标：真的是 PNG，而且尺寸写得对
# ----------------------------------------------------------------------


def _png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"{path.name} 不是 PNG"
    length, tag = struct.unpack(">I4s", data[8:16])
    assert tag == b"IHDR"
    width, height = struct.unpack(">II", data[16:24])
    return width, height


@pytest.mark.parametrize("size", [180, 192, 512])
def test_icon_png_dimensions(size: int) -> None:
    path = WEB / f"icon-{size}.png"
    assert path.is_file(), f"缺 icon-{size}.png（跑 scripts/make_icons.py）"
    assert _png_size(path) == (size, size)


# ----------------------------------------------------------------------
# service worker：三条硬规矩
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def sw() -> str:
    return _read("sw.js")


def test_sw_precache_list_has_no_api(sw: str) -> None:
    """预缓存列表里绝不能出现接口 —— 缓存的 SSE 就是"永远不会更新的假事件流"。"""
    shell = sw.split("const SHELL = [", 1)[1].split("];", 1)[0]
    assert "/api/" not in shell


def test_sw_shell_files_all_exist(sw: str) -> None:
    """预缓存写错文件名不会报错，只会静默少缓存一个 —— 离线时才发现。"""
    shell = sw.split("const SHELL = [", 1)[1].split("];", 1)[0]
    entries = re.findall(r"'([^']+)'", shell)
    assert entries, "SHELL 解析失败"
    for entry in entries:
        rel = entry.lstrip("/") or "index.html"
        assert web_server.resolve_static(rel) is not None, f"SHELL 里的 {entry} 取不到"


def test_sw_skips_api_before_intercepting(sw: str) -> None:
    """**核心顺序断言**：跳过 ``/api/`` 必须在任何 ``respondWith`` 之前。"""
    handler = sw.split("addEventListener('fetch'", 1)[1]
    skip_at = handler.find("startsWith('/api/')")
    intercept_at = handler.find("respondWith(")
    assert skip_at >= 0, "找不到 /api/ 的跳过逻辑"
    assert intercept_at >= 0, "找不到 respondWith"
    assert skip_at < intercept_at, "先接管再放行 = SSE 会被缓冲，事件流会断"


def test_sw_skips_cross_origin(sw: str) -> None:
    """跨域（腾讯地图 SDK 与瓦片）不能碰。"""
    assert "url.origin !== self.location.origin" in sw


def test_sw_only_caches_get(sw: str) -> None:
    assert "request.method !== 'GET'" in sw


def test_sw_never_caches_api_path(sw: str) -> None:
    """除了 SHELL，任何 ``cache.put`` 都必须在 /api/ 已经被挡掉之后。"""
    assert "/api/" in sw
    # 不允许出现"专门缓存 /api/ 的结果"这种写法
    assert "cache.put('/api" not in sw
    assert 'cache.put("/api' not in sw


def test_sw_declares_a_cache_name(sw: str) -> None:
    assert re.search(r"const CACHE = '[\w.-]+';", sw)


# ----------------------------------------------------------------------
# 页面接线
# ----------------------------------------------------------------------


@pytest.fixture(scope="module")
def html() -> str:
    return _read("index.html")


def test_html_links_manifest(html: str) -> None:
    assert 'rel="manifest"' in html
    assert 'href="/manifest.webmanifest"' in html


def test_html_has_ios_meta(html: str) -> None:
    """iOS 不认清单里的 display:standalone，只认这几个 meta。

    **这条不是"iOS 验过了"** —— 手上没有 iPhone，真机效果标注为未验证。
    它守的是另一端：规范要求的标签一个都不能少，少了在真机上就是
    带地址栏打开、图标下显示一长串 URL、刘海屏裁掉第一行字。
    能确定的部分钉死，不能确定的部分如实标注 —— 比含糊地说"应该没问题"强。
    """
    assert 'name="apple-mobile-web-app-capable"' in html
    assert 'rel="apple-touch-icon"' in html
    assert "icon-180.png" in html
    # 主屏图标下显示的名字，不写就是网页标题（太长会被截成"...Harness"）
    assert 'name="apple-mobile-web-app-title"' in html
    # 刘海屏 / 圆角屏：不写 cover 时安全区内边距会把顶栏压掉一截
    assert "viewport-fit=cover" in html


def test_html_has_theme_color(html: str) -> None:
    assert 'name="theme-color"' in html


def test_app_registers_service_worker() -> None:
    js = _read("app.js")
    assert 'register("/sw.js")' in js


def test_app_guards_insecure_context() -> None:
    """http://192.168.x.x 不是安全上下文 —— 注册会被拒，必须提前判并给出提示。"""
    js = _read("app.js")
    assert "isSecureContext" in js
    assert "pwa-hint" in js


# ----------------------------------------------------------------------
# 服务端：新后缀要发得出去，且不能顺手把危险后缀放进来
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name, expected_prefix",
    [
        ("manifest.webmanifest", "application/manifest+json"),
        ("sw.js", "text/javascript"),
        ("icon-192.png", "image/png"),
    ],
)
def test_content_types_cover_pwa_assets(name: str, expected_prefix: str) -> None:
    suffix = Path(name).suffix.lower()
    assert web_server._CONTENT_TYPES[suffix].startswith(expected_prefix)


def test_resolve_static_serves_pwa_assets() -> None:
    for name in ("manifest.webmanifest", "sw.js", "icon-192.png", "icon-512.png"):
        assert web_server.resolve_static(name) is not None, name


@pytest.mark.parametrize("suffix", [".py", ".md", ".env", "", ".toml", ".txt"])
def test_still_no_dangerous_suffixes(suffix: str) -> None:
    """加 PWA 后缀时顺手把别的东西放进来，是最容易犯的错。"""
    assert suffix not in web_server._CONTENT_TYPES


# ----------------------------------------------------------------------
# 局域网与二维码
# ----------------------------------------------------------------------


def test_local_ip_is_bare_ip_or_empty() -> None:
    """要么是 IPv4 字面量，要么是空串 —— 不要"主机名:端口"这种奇怪东西。"""
    address = web_server.local_ip()
    assert isinstance(address, str)
    if address:
        assert re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", address), address
        assert not address.startswith("127."), "回环地址对手机没有意义"


def test_qr_block_renders_or_degrades() -> None:
    block = web_server.qr_block("http://192.168.1.5:8000")
    assert block, "正常地址应该能渲染出二维码"
    assert set(block) <= {" ", "\u2588", "\n"}


def test_qr_block_bad_input_does_not_raise() -> None:
    """装饰件绝不能把启动搞挂：超长内容只返回空串。"""
    assert web_server.qr_block("x" * 5000) == ""


# ----------------------------------------------------------------------
# 启动参数
# ----------------------------------------------------------------------


@pytest.fixture
def captured(monkeypatch):
    """把 ``serve`` 换成记录参数的假函数，专测参数解析。"""
    box: dict = {}

    def fake_serve(port, **kwargs):
        box["port"] = port
        box.update(kwargs)
        return 0

    monkeypatch.setattr(web_server, "serve", fake_serve)
    return box


def test_default_binds_loopback_only(captured: dict) -> None:
    assert web_server.main([]) == 0
    assert captured["host"] == "127.0.0.1", "默认不能开到局域网"


def test_lan_flag_binds_all(captured: dict) -> None:
    assert web_server.main(["--lan"]) == 0
    assert captured["host"] == "0.0.0.0"


def test_host_flag_overrides(captured: dict) -> None:
    assert web_server.main(["--host", "192.168.1.5"]) == 0
    assert captured["host"] == "192.168.1.5"


def test_no_qr_flag(captured: dict) -> None:
    web_server.main(["--lan", "--no-qr"])
    assert captured["show_qr"] is False


def test_port_parsed(captured: dict) -> None:
    web_server.main(["--port", "8123"])
    assert captured["port"] == 8123


def test_bad_port_returns_error(captured: dict) -> None:
    assert web_server.main(["--port"]) == 2
    assert web_server.main(["--port", "abc"]) == 2
    assert "port" not in captured


def test_bad_host_returns_error(captured: dict) -> None:
    assert web_server.main(["--host"]) == 2
    assert "host" not in captured


# ----------------------------------------------------------------------
# 启动器：**只允许一个**，而且不许写死项目路径
# ----------------------------------------------------------------------
#
# 2026-11-02 之前有 6 个 bat，每个都写死
# ``C:\Users\Hi\WorkBuddy\2026-10-12-11-44-48``。项目目录改名成「旅小游Agent」后，
# 那个路径还在但**是个空文件夹**，``cd /d`` 之后所有相对路径全部落空 ——
# 6 个启动器一起报"找不到 web_server.py"，而报错长得像"文件丢了"。
#
# 所以这里守三件事：
#   1. 只有一个 .bat（多一个就多一处会过期的东西）；
#   2. 用 ``%~dp0`` 定位，**不许**出现写死的项目绝对路径；
#   3. GBK + CRLF（cmd 按系统代码页读文件，UTF-8 中文会乱码）。


ROOT = Path(__file__).resolve().parents[1]

#: 唯一启动器
LAUNCHER = "启动网页演示.bat"


def _bat_raw(name: str) -> bytes:
    path = ROOT / name
    assert path.is_file(), f"缺少启动器 {name}"
    return path.read_bytes()


def _bat_text(name: str) -> str:
    # cmd 按系统代码页读 bat（中文系统 GBK）。这里用 gbk 解码，
    # 顺便当成一条编码门禁：哪天有人把 bat 存成 UTF-8，这里先红。
    return _bat_raw(name).decode("gbk")


def test_only_one_launcher() -> None:
    found = sorted(p.name for p in ROOT.glob("*.bat"))
    assert found == [LAUNCHER], f"启动器应当有且只有一个，实际: {found}"


def test_launcher_locates_project_by_itself() -> None:
    """``%~dp0`` 定位 + 不出现写死的项目路径 —— 这就是那次"6 个一起失效"的根因。"""
    text = _bat_text(LAUNCHER)
    assert 'cd /d "%~dp0"' in text
    assert "2026-10-12-11-44-48" not in text
    assert "%PRJ%" not in text


def test_launcher_runs_real_model_by_default() -> None:
    """正文那行必须是 ``--open``（真模型）。

    带 ``--demo`` 的是失败提示里的备选，写法不同，所以精确匹配不会误判。
    """
    text = _bat_text(LAUNCHER)
    assert '"%PY%" web_server.py --open' in text
    # 依赖自检：缺 requests / dotenv / rich 时服务根本起不来，要先说清楚
    assert "import requests, dotenv, rich" in text


def test_launchers_use_crlf() -> None:
    for path in ROOT.glob("*.bat"):
        raw = path.read_bytes()
        assert raw.count(b"\r\n") == raw.count(b"\n"), f"{path.name} 行尾不是全 CRLF"


# ----------------------------------------------------------------------
# 旧实例还在跑：页面"看起来正常、用的却是旧代码"
# ----------------------------------------------------------------------
#
# 2026-11-02 真踩了一次：15:17 和 16:00 各双击出一份服务，**两个都绑住了 8000**，
# 请求全落到 15:17 那个旧进程上。于是公交线路的新解析明明写好了，页面回答仍然是
# 旧版"接口没有返回线路" —— 没有任何报错，只有"我改了怎么没生效"的错觉。
#
# 两层防护，缺一不可：
#   ① 启动器先探端口，占用就问一句要不要重启（不让第二份悄悄起来）；
#   ② 服务端在 Windows 上关掉 allow_reuse_address，让"第二个"直接失败。


def test_launcher_restarts_instead_of_silently_stacking() -> None:
    text = _bat_text(LAUNCHER)
    assert "connect_ex(('127.0.0.1',8000))" in text, "启动前要探一下端口"
    assert "taskkill" in text, "选了重启就得真的关掉旧实例"
    assert ":waitport" in text, "taskkill 是异步的，要等端口真释放"
    assert ":openonly" in text, "也要允许\"只开页面、不动旧实例\""


def test_server_drops_so_reuseaddr_on_windows() -> None:
    """Windows 的 ``SO_REUSEADDR`` 语义是"允许抢占"，不是"回收 TIME_WAIT"。"""
    import sys

    assert web_server.DemoServer.allow_reuse_address is (
        not sys.platform.startswith("win")
    )


def test_server_refuses_a_second_instance_on_the_same_port() -> None:
    """同一端口起第二个实例必须**当场失败**，而不是静悄悄地并行起来。"""
    first = web_server.DemoServer(("127.0.0.1", 0), web_server.Handler)
    try:
        port = first.server_address[1]
        with pytest.raises(OSError):
            web_server.DemoServer(("127.0.0.1", port), web_server.Handler)
    finally:
        first.server_close()


# ----------------------------------------------------------------------
# W9 的自动降级：外部配额用尽时不许把"前端坏了"判成结论
# ----------------------------------------------------------------------


def _load_web_ui_smoke():
    """按路径加载 ``examples/web_ui_smoke.py``（它不是包，且有 ``_common`` 依赖）。"""
    import importlib.util
    import sys

    examples = ROOT / "examples"
    if str(examples) not in sys.path:
        sys.path.insert(0, str(examples))
    spec = importlib.util.spec_from_file_location(
        "web_ui_smoke_under_test", examples / "web_ui_smoke.py"
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_web_ui_smoke_downgrades_when_poi_quota_exhausted(monkeypatch) -> None:
    """POI 报 121 时必须自动走「无地图」口径 —— 否则酒店断言会因为外部配额而误红。"""
    from agent_harness.tools import _baidu

    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-key")
    monkeypatch.setattr(
        _baidu,
        "poi_search",
        lambda *a, **k: ({"status": 121, "message": "此key每日调用量已达到上限"}, None),
    )
    smoke = _load_web_ui_smoke()
    opts = smoke._auto_mode({"no_map": False, "shots": ""})
    assert opts["no_map"] is True


def test_web_ui_smoke_keeps_full_mode_when_poi_works(monkeypatch) -> None:
    """探针正常时**不许**降级：降级写宽了就等于把酒店与地图那几项悄悄不验了。"""
    from agent_harness.tools import _baidu

    monkeypatch.setattr(_baidu, "get_key", lambda: "fake-key")
    monkeypatch.setattr(
        _baidu,
        "poi_search",
        lambda *a, **k: (
            {"status": 0, "data": [{"location": {"lat": 30.6, "lng": 104.0}}]},
            None,
        ),
    )
    smoke = _load_web_ui_smoke()
    opts = smoke._auto_mode({"no_map": False, "shots": ""})
    assert opts["no_map"] is False


def test_web_ui_smoke_no_map_flag_is_respected(monkeypatch) -> None:
    """显式 ``--no-map`` 时不该再去打一次 POI（省配额，也别让探针影响结论）。"""
    from agent_harness.tools import _baidu

    called: list[int] = []

    def boom(*a, **k):  # noqa: ANN002, ANN003
        called.append(1)
        raise AssertionError("显式 --no-map 时不应该探测 POI")

    monkeypatch.setattr(_baidu, "poi_search", boom)
    smoke = _load_web_ui_smoke()
    assert smoke._auto_mode({"no_map": True, "shots": ""})["no_map"] is True
    assert called == []
