"""测试夹具与契约校验器。

``assert_messages_valid()`` 是整套测试的总护栏：任何一处破坏了
"assistant 的 tool_calls 与 tool 消息一一对应"的不变式，它都会立刻报出来。
"""

from __future__ import annotations

import pytest

from agent_harness.config import Config
from agent_harness.models import VALID_ROLES, Message
from agent_harness.tools import build_default_registry


@pytest.fixture
def dummy_config() -> Config:
    """不需要真实 Key 的配置对象。"""
    return Config(api_key="test-key")


@pytest.fixture
def registry():
    """全新的注册表实例（避免全局注册表在测试间串状态）。"""
    return build_default_registry()


@pytest.fixture(autouse=True)
def _isolate_travel_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("TRAVEL_CACHE_PATH", str(tmp_path / "travel_cache.db"))


@pytest.fixture(autouse=True)
def _disable_js_fallback(monkeypatch):
    """离线测试一律关闭 ``fetch`` 的"读不到就起浏览器"兜底。

    不加这条会有一个隐蔽的坑：只要哪个用例喂进来一大坨 HTML 又抽不出正文，
    pytest 就会**真去启动 Chromium**（1~3 秒起步、依赖本机已装 playwright），
    测试既不快也不可复现。

    需要验证兜底逻辑的用例，自己把 ``FETCH_JS_FALLBACK`` 设回 ``1``，
    并把 ``fetch_js.fetch_js`` 换成假的 —— 不碰真浏览器。
    """
    monkeypatch.setenv("FETCH_JS_FALLBACK", "0")
    yield


@pytest.fixture(autouse=True)
def _disable_map_key(monkeypatch):
    """离线测试一律把**所有**地图 Key 都当成"没配"（腾讯/高德/百度）。

    不加这条会有两个问题，而且都是**静默**的：

    1. 本机 ``.env`` 里**确实**配了 Key，于是 ``poi_info``（它会尽力取一次坐标）、
       ``plan_route``、``find_stay`` 都会真打网络请求 —— 测试变慢、结果随配额状态
       变化，还可能因为配额用尽而在别处"偶发红"。
    2. "没配 Key 时也要给出准确提示"这条路径**永远测不到**。

    **三家都要关**（2026-10-19 补百度）：门面 ``_geo`` 现在虽然只有百度一家，
    但 ``PROVIDERS`` 是可以加回的，只要别家 Key 还在，那些"断言报错"的用例
    就可能变成"前一家报错、后一家成功"，红得莫名其妙，或者更糟 —— 静默联网。

    需要验证地图功能的用例，自己把对应 provider 的读 Key 函数换成假 Key，
    再把 ``build_session`` 换成假 Session —— 不碰真网络。
    （与 ``_disable_js_fallback`` 同一个套路：**把可选的外部依赖默认关掉**。）
    """
    from agent_harness.tools import _amap, _baidu, _tencent

    monkeypatch.setattr(_tencent, "get_map_key", lambda: "")
    # 备用 Key（``TENCENT_MAP_KEY_2`` … ``_9``）**要单独摘**：``_call`` 会依次
    # 试 ``get_map_keys()`` 里的每一把，而那个列表 = 主 Key + 备用 Key。
    # 只摘主 Key 的话，本机 .env 里真实存在的 ``_2`` / ``_3`` 会被拿去发请求
    # —— 测试不但联网，还会真扣家人的额度，而且红得很随机（看谁先到上限）。
    monkeypatch.setattr(_tencent, "_extra_map_keys", lambda: [])
    monkeypatch.setattr(_amap, "get_key", lambda: "")
    monkeypatch.setattr(_baidu, "get_key", lambda: "")
    # **浏览器端那把也要摘**：``/api/state`` 下发的是 ``get_js_key()``。
    # 2026-10-19 用户真的往 .env 填了两把 AK 之后，``test_api_state_..._map_key_flag``
    # 立刻红了 —— 它断言的"没 Key 时下发空串"被本机配置污染。
    # 只摘 ``get_key`` 是漏了一半：两把 AK 是两个变量、两条读 env 的路径。
    monkeypatch.setattr(_baidu, "get_js_key", lambda: "")
    # 「当日额度用尽」的熔断状态是**进程内全局**的（每家一张表）。
    # 不在这里清，某个用例模拟出来的 121 / 10003 / 302 会让后面的用例直接拿到
    # "今天不再重试"，变成**跨用例串状态**的偶发红 —— 这种红最难查。
    _tencent.reset_quota_state()
    _amap.reset_quota_state()
    _baidu.reset_quota_state()
    yield


@pytest.fixture(autouse=True)
def _disable_stayapi_key(monkeypatch):
    """离线测试一律把 StayAPI Key 当成没配（不联网、不扣真实额度）。

    和 ``_disable_map_key`` 同一个原因：本机 ``.env`` 里真配了 ``STAYAPI_KEY`` /
    ``_2`` / ``_3`` 之后，``search_live_hotels`` 的兜底分支会真的打到
    ``api.stayapi.com`` —— 测试变慢、结果随余额变化，还会把 Key 泄露进请求。
    需要验证轮换/兜底的用例自己把 ``get_stayapi_keys`` 换掉、把 ``_http_get``
    换成假响应。缓存与额度状态是进程级全局，每个用例前清一次防串状态。
    """
    from agent_harness.tools import _stayapi

    _real_get_env = _stayapi.get_env

    def _no_stayapi_env(name, default=""):
        if name.startswith("STAYAPI_KEY"):
            return ""
        return _real_get_env(name, default)

    monkeypatch.setattr(_stayapi, "get_env", _no_stayapi_env)
    _stayapi.reset_state()
    yield


@pytest.fixture(autouse=True)
def _disable_spot_images(monkeypatch, tmp_path):
    """离线测试一律掐掉"景点配图"这条链路（百科查询 + 图片下载）。

    和 ``_disable_map_key`` 同一个道理：不加这条，``poi_info`` / ``spot_photos``
    每次都会**真去打百度百科、真下载图片**，测试变慢、依赖外网，还会把一堆
    jpg 写进仓库的 ``webapp/assets/spots/``。

    需要验证配图的用例，自己把 ``_baike.build_session`` 换成假 Session、
    把 ``_images.ASSET_DIR`` 指到临时目录 —— 不碰真网络，也不写仓库目录。
    """
    from agent_harness.tools import _baike, _images, _vision, _webimg, travel

    def _offline(*_args, **_kwargs):
        raise RuntimeError("offline test: network disabled")

    monkeypatch.setattr(_baike, "build_session", _offline)
    monkeypatch.setattr(_images, "build_session", _offline)
    # 视觉判定会真发一次多模态请求（1~3 秒 + 花钱）。离线测试一律返回"未判定"，
    # 也就是 ``fits`` 放行 —— 那正好是改造前的行为，老用例不受影响。
    # 需要验证判否逻辑的用例自己把 ``describe`` 换成固定标签。
    monkeypatch.setattr(_vision, "describe", lambda *_a, **_k: {})
    monkeypatch.setattr(_vision, "describe_many", lambda items, *a, **k: [{} for _ in items])
    # "网页抓图"这条路是最后兜底：一开浏览器就是好几秒，还会真连外网。
    # 离线测试一律掐掉，需要验证它的用例自己换回来。
    monkeypatch.setattr(_webimg, "find_photos", lambda *_a, **_k: ([], "offline test"))
    # 「一个地点要多张」（多机位）是另一条联网路径：搜页面 + 下载图，一并掐掉。
    monkeypatch.setattr(
        _webimg, "find_more_photos", lambda *_a, **_k: ([], "offline test", None)
    )
    # "只要链接"那条路同样要联网搜页面（只是不下载图），一并掐掉。
    monkeypatch.setattr(_webimg, "find_page", lambda *_a, **_k: None)
    # ``page_images`` 失败时 ``_photo_from_page`` 会退回读静态 HTML（不依赖浏览器）。
    # 那也是真连外网，离线测试里一并掐掉。
    monkeypatch.setattr(
        _webimg, "_static_page_images", lambda *_a, **_k: ([], "offline test")
    )
    # **浏览器图搜**（2026-11-13 新增）：机构/校园场景会先开 Edge 搜图片。
    # 不加这条，只要哪条用例的查询词里带"大学""图书馆"，pytest 就会真起一个
    # 浏览器 —— 每次 2~5 秒，本机有没有装 Edge 还会让结果不一样。
    # 需要验证它的用例自己把 ``_browser_images`` 换成假的。
    monkeypatch.setattr(_webimg, "_BROWSER_SEARCH", False)
    # "最近展示过"是进程级缓存，用例之间必须清干净，否则先跑的用例会把后跑的挤掉
    travel.reset_shown_cache()
    # 下载目录也换掉：万一哪条用例真的走到了写文件，也只写在 tmp 里
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path / "spots")
    yield


def assert_messages_valid(messages: list[Message]) -> None:
    """逐条校验 messages 是否符合 docs/数据契约.md 的不变式。"""
    assert messages, "messages 不应为空"
    assert messages[0].role == "system", "第 0 条必须是 system 消息"

    for msg in messages:
        assert msg.role in VALID_ROLES, f"非法 role: {msg.role}"

        if msg.role == "assistant" and msg.tool_calls:
            # 铁律 2：带工具且无文本时 content 必须是显式 None
            assert msg.content is None, (
                f"assistant 带工具调用时 content 必须是 None，实际为 {msg.content!r}"
            )
            for call in msg.tool_calls:
                assert call.type == "function", "tool_call.type 必须是 function"
                # 铁律 1：arguments 必须是字符串
                assert isinstance(call.arguments, str), (
                    f"arguments 必须是 JSON 字符串，实际类型 {type(call.arguments)}"
                )

        if msg.role == "tool":
            assert msg.tool_call_id, "tool 消息必须带 tool_call_id"
            assert isinstance(msg.content, str), "tool 消息的 content 必须是字符串"

    # 配对检查：每个带 tool_calls 的 assistant，后面必须紧跟同样数量、同顺序的 tool 消息
    index = 0
    while index < len(messages):
        msg = messages[index]
        if msg.role == "assistant" and msg.tool_calls:
            expected = [c.id for c in msg.tool_calls]
            actual: list[str] = []
            cursor = index + 1
            while cursor < len(messages) and messages[cursor].role == "tool":
                actual.append(messages[cursor].tool_call_id or "")
                cursor += 1
            assert actual == expected, (
                f"tool 消息与 tool_calls 不匹配：expected={expected}, actual={actual}"
            )
            index = cursor
            continue
        index += 1
