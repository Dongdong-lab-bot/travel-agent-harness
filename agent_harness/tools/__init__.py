"""工具层。

新增一个工具只需两步：
    1. 在某个工具模块里用 ``@tool`` 装饰一个普通函数
    2. 把该模块名加进下面的 ``_TOOL_MODULES``

``build_default_registry()`` 每次调用都会**新建**一个注册表实例，并从函数的
元数据重新登记。这样测试之间不会互相串状态（全局 ``_DEFAULT_REGISTRY``
只服务于 ``@tool`` 装饰器"注册即生效"的语义）。
"""

from __future__ import annotations

import importlib

from agent_harness.registry import ToolRegistry

__all__ = ["build_default_registry", "TOOL_MODULES"]

#: 工具模块清单。新增工具模块后记得加到这里。
#: 顺序 = 注册顺序 = 发给模型时 ``tools`` 数组的顺序，把主力工具放前面。
TOOL_MODULES: tuple[str, ...] = (
    "agent_harness.tools.web_search",  # search：找"去哪里找"
    "agent_harness.tools.web_fetch",  # fetch：读"这个网页写了什么"
    "agent_harness.tools.fetch_js",  # fetch_js：渲染后再读（JS 页面专用，依赖可选）
    "agent_harness.tools.travel",  # 旅游工具箱：天气 / 汇率 / 预算 / 景点 / 行程
    "agent_harness.tools.train",  # search_train：12306 真实余票与票价
    "agent_harness.tools.flight",  # flight_deals：航司官网真实特价机票
    "agent_harness.tools.map",  # plan_route：两点之间的真实距离与耗时
    "agent_harness.tools.live_price",  # search_live_flights / search_live_hotels：个人自用公开页实时价
    "agent_harness.tools.hotel_match",
    "agent_harness.tools.intercity",  # plan_intercity：跨城高铁/航班的门到门规划
    "agent_harness.tools.stay",  # find_stay：住宿候选 + 官方预订跳转
    "agent_harness.tools.hotel",  # search_hotels：真实 POI 身份 + 模拟报价
    "agent_harness.tools.builtin",  # calculator / get_current_time
)


def build_default_registry() -> ToolRegistry:
    """构建一个包含全部已注册工具的全新注册表。"""
    registry = ToolRegistry()
    for module_name in TOOL_MODULES:
        module = importlib.import_module(module_name)
        for value in vars(module).values():
            spec = getattr(value, "_tool_spec", None)
            if spec is not None:
                registry.register(spec)
    return registry
