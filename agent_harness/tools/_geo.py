"""地图门面：**当前只走腾讯**（2026-11-25 起停用百度）。

``PROVIDERS = ("tencent",)``

## 为什么换了

原来（2026-10-19）是"百度主力、腾讯接公交、高德兜底"，理由是百度允许个人认证
开发者买配额（30 元/万次），而腾讯买配额要营业执照。2026-11-25 用户决定：
**统一到腾讯一家**，理由是坐标系统一（腾讯与 artifacts 同为 GCJ-02，不再需要
BD-09 换算）、公交折线本来就只有腾讯能画、POI 额度 200/日 比百度 100/日 宽。

代价要记住：腾讯的免费额度**用尽之后不能充值**（要营业执照），所以一旦撞线就是
硬停。真要兜底就把百度加回元组（``("tencent", "baidu")``）—— 它的实现一行没删。

## 这一层解决两件事

上层（``plan_route`` / ``find_stay`` / ``search_hotels`` / ``poi_info`` / 网页取坐标）
只该关心"我要一个坐标 / 一串酒店 / 一段路程"，不该关心：

1. **今天额度还剩多少**（额度类错误码命中即熔断当天）；
2. **这家的错误码是什么意思**（各家的白名单 / 没勾服务 / 签名三套排查动作，
   混成一句"调用失败"等于没说）。

## 坐标系

内部口径**始终是 GCJ-02**，这一层**保证**从任何 provider 出来的坐标都是 GCJ-02：

- 腾讯、高德原生就是 GCJ-02；
- 百度原生是 BD-09，且它的 ``ret_coordtype=gcj02`` 实测**不生效**
  （传 ``gcj02`` 与 ``bd09`` 拿回来一模一样），所以在 ``_baidu`` 的边界上
  **自己换**（``bd09_to_gcj02`` / ``gcj02_to_bd09``）。这两步只在回滚百度时才用得上。

**浏览器端已经彻底没有 BD-09 了**：底图换成 TMap GL 之后，底图、折线、artifacts
三方同为 GCJ-02，``gcj02ToBd09`` 整层删除。全链路只剩一步换算 —— 浏览器定位给的
是 WGS-84，``webapp/route_map.js`` 里 ``wgs84ToGcj02`` 转一次。
**这一步不能省也不能重复**：不转差几百米（点在马路对面），转两次同样几百米，
两种错都不报错，只有贴到海岸线或路口才露馅。

## 多源切换判据（机制还在，单源时走不到）

下面这张表说明"什么时候该换下一家"。**2026-11-25 起 ``PROVIDERS`` 只有腾讯一家，
所以"换下一家"这条分支暂时不会被触发** —— 表留着是因为它同时定义了**错误分类**
（返回里的 ``attempts[].outcome``、``source_note`` 的措辞都照这张表来）。
把百度写回元组，切换立刻恢复，不用重写一遍判据。

| 当前这家的情况 | 切下一家 | 归类 |
|---|---|---|
| 没配 Key / 今日已熔断 | 是（不发请求） | ``no_key`` / ``breaker_open`` |
| 连不上 / HTTP 4xx+ / 不是 JSON | 是 | ``network_error`` |
| ``status`` 缺失、结构变了、未知码 | 是 | ``unexpected_response`` |
| ``121`` 日额度（或额度没分配给该 Key） | 是（并记熔断） | ``quota_exhausted`` |
| ``347`` 无匹配（地理编码 / POI） | 是 | ``no_result`` |
| ``110/111/112/113/190/301/303/356`` Key 配置问题 | **是** | ``config_error`` |
| ``120`` 每秒限流 | **否** | ``rate_limited`` |
| ``300/348`` 参数错误 | **否** | ``rejected`` |

最后两行是**故意不切**的：

- ``120`` 是秒级的，下一秒就好；切过去会让来源在两次调用之间漂移，还烧高德更小的池；
- ``300/348`` 意味着**我们自己把参数拼错了**，那是代码 bug，必须暴露出来。

``110/113/190`` 这类"Key 配错了"按用户要求**也切**（否则一把坏 Key 会让整个
服务不可用），但**切换必须留痕**：返回里带 ``source: "amap_lbs"`` 与
``source_note``（写明腾讯侧到底报了什么）。兜底可以救场，但不能把配置问题藏起来。

## 三条工程约束

- **门面总是返回"第一个真正产出的 payload"**，并原样保留它的 ``status``
  （腾讯是字符串 ``"121"``，别顺手转 int，有断言守着）。
- ``attempts`` 是**函数局部变量**随 payload 返回，**绝不**放模块全局 ——
  ``app/api.py`` 的同步端点跑在 FastAPI 的线程池里，同一个进程内会并发进来。
- 内部一律 ``_tencent.xxx(...)`` / ``_amap.xxx(...)`` **按模块属性调用**，
  不 ``from ... import xxx``：这样离线用例只 monkeypatch provider 一处，
  整条网络路径就摘掉了。
"""

from __future__ import annotations

from typing import Any

from agent_harness.tools import _amap, _baidu, _quota, _tencent
from agent_harness.tools._http import as_int

__all__ = [
    "NO_KEY_HINT",
    "PROVIDERS",
    "available",
    "check_status",
    "error_extra",
    "geocode",
    "has_any_key",
    "is_fallback",
    "outcome_of",
    "path_available",
    "poi_search",
    "reverse_geocode",
    "route",
    "route_path",
    "source_extra",
    "source_name",
    "transit_available",
    "transit_path",
    "transit_path_available",
]

#: 优先级顺序：**只走腾讯**（2026-11-25 用户决定停用百度）。
#: 百度、高德的实现**一行没删** —— ``_run`` 的循环、``attempts`` 留痕、切换判定、
#: 错误码分表都是按"有序多家"写的，单源与多源走的是**同一条代码路径**。
#: 想加回一家只改这一行（例如 ``("tencent", "baidu")`` 让百度接住腾讯的额度）。
#:
#: 切到腾讯单源前必须先确认它**能画折线**：``_tencent.route_path`` 是本次补的
#: （腾讯的几何在 ``routes[0].polyline``，是压缩串，不是百度那种 ``steps[].path``）。
PROVIDERS: tuple[str, ...] = ("tencent",)

#: 哪些 provider 有公交数据。百度与腾讯都有；高德的公交要城市编码，本项目的
#: ``plan_route`` 没有城市参数，所以历史上就没接。**这个集合与 PROVIDERS 分开**：
#: 一家 provider 存在不等于它能做所有事。
TRANSIT_PROVIDERS: frozenset[str] = frozenset({"tencent", "baidu"})

#: **一片 Key 都没有**时统一给这一句（``has_any_key()`` 为假才用它）。
#:
#: 现在只走腾讯，所以只点名 ``TENCENT_MAP_KEY``；把百度/高德加回 ``PROVIDERS`` 时，
#: 这句提示要跟着改 —— 否则用户会被指去申请一把当前链上根本不用的 Key。
NO_KEY_HINT = (
    "在项目根目录的 .env 里填地图 Key（TENCENT_MAP_KEY=<腾讯位置服务 Key>，"
    "控制台里要勾 WebServiceAPI；网页底图还要勾 JavaScript API GL，"
    "或用 TENCENT_MAP_JS_KEY 单独指定底图 Key），然后运行 "
    "scripts\\probe_tmap_key.py 体检（用装好依赖的那个 Python，见 docs/如何运行.md §2）。"
    "服务端 Key 的产品白名单选「授权 IP」并填 0.0.0.0/0（本地宽带是动态 IP）。"
)

#: 腾讯的配置类错误：不是额度问题，是 Key 配错了。按约定**也切**，但必须留痕。
_TENCENT_CONFIG_STATUS: frozenset[int] = frozenset({110, 111, 112, 113, 190, 301, 303, 356})
#: 腾讯"没有匹配数据"：覆盖差异，另一家可能有。
_TENCENT_NO_RESULT: frozenset[int] = frozenset({347})
#: 腾讯"参数错误"：是我们拼错了，不许用兜底盖住。
_TENCENT_PARAM_STATUS: frozenset[int] = frozenset({300, 348})
#: 腾讯"每秒限流"：下一秒就好，不切（切过去会让来源漂移）。
_TENCENT_RATE_STATUS: frozenset[int] = frozenset({120})

#: 高德的配置类错误。
_AMAP_CONFIG_INFOCODE: frozenset[int] = frozenset(
    {10001, 10002, 10005, 10006, 10007, 10009, 10012, 10013, 10026}
)
#: 高德的限流类错误（都不熔断）。
_AMAP_RATE_INFOCODE: frozenset[int] = frozenset({10004, 10014, 10016, 10019, 10020, 10021})

#: 百度错误码分组**直接引用 provider 的定义**，不在这里再抄一份。
#:
#: 抄一份的代价很隐蔽：单源时熔断发生在 ``_baidu._call`` 里，门面这份副本
#: 只影响 ``_classify`` 的返回值，而它的返回值在单源下不改变任何外部行为 ——
#: 于是"改坏了也全绿"。2026-10-19 的违例演练就是这么发现它的。
#:
#: **注意不要把 ``301`` 记成腾讯那种"Key 字段缺失"**：百度的 301 是"永久配额超限"。
#: 同一个数字在两家的含义可以完全不同，这也是 ``check_status`` 必须分表的原因。
_BAIDU_CONFIG_STATUS = _baidu.CONFIG_STATUS
_BAIDU_QUOTA_STATUS = _baidu.QUOTA_STATUS
_BAIDU_RATE_STATUS = _baidu.RATE_STATUS
_BAIDU_PARAM_STATUS = _baidu.PARAM_STATUS

#: 写进 ``attempts[].detail`` 的接口短名（**不写完整 URL、更不写 Key**）。
_INTERFACE: dict[str, dict[str, str]] = {
    "tencent": {
        "geocode": "geocoder/v1",
        "reverse": "geocoder/v1",
        "poi": "place/v1/search",
        "route": "direction/v1",
        # 公交几何与公交路线是**同一个接口**，两种投影：``route`` 给模型读站名、
        # ``transit_path`` 给地图画折线。
        "transit_path": "direction/v1/transit",
    },
    "amap": {
        "geocode": "geocode/geo",
        "poi": "place/text",
        "route": "direction",
    },
    "baidu": {
        "geocode": "geocoding/v3",
        "reverse": "reverse_geocoding/v3",
        "poi": "place/v2/search",
        "route": "directionlite/v1",
        # 折线与路线同一个接口（``steps[].path``），只是用途不同：
        # ``route`` 给模型数字，``path`` 给前端几何。
        "path": "directionlite/v1",
    },
}

#: ``kind`` -> provider 上必须存在的函数名。缺了就在 ``_run`` 里**跳过**这家：
#: "没有这个能力"不是"试过并失败"，记成 attempt 会让日志把两件事混成一件。
_CAPABILITY: dict[str, str] = {
    "path": "route_path",
    "transit_path": "transit_path",
    # 逆地理编码（坐标 -> 城市）百度与腾讯都有，形状已归一到同一份
    # ``{"city","province","district","address"}``；高德没接（它要多一层 citycode 转换，
    # 没人调用就先不写）。没有这个能力的 provider 由 ``_run`` 跳过，**不记 attempt**。
    "reverse": "reverse_geocode",
}


#: ``attempts[].outcome`` 的全部取值（写死一份，文档与测试都照它断言）。
OUTCOMES: tuple[str, ...] = (
    "no_key",
    "breaker_open",
    "network_error",
    "unexpected_response",
    "quota_exhausted",
    "no_result",
    "config_error",
    "rate_limited",
    "rejected",
)

#: 归类结果 -> 给人看的一句话（``source_note`` 用）。
_OUTCOME_CN: dict[str, str] = {
    "no_key": "未配置 Key",
    "breaker_open": "今天已判定额度用尽",
    "network_error": "网络请求失败",
    "unexpected_response": "响应结构异常",
    "quota_exhausted": "当日额度用尽",
    "no_result": "没有匹配结果",
    "config_error": "Key 配置有问题",
    "rate_limited": "请求频率超限",
    "rejected": "请求参数被拒绝",
}


# ----------------------------------------------------------------------
# 谁可用
# ----------------------------------------------------------------------


def _has_key(provider: str) -> bool:
    """这个 provider 配了 Key 吗（**动态读**，方便离线用例摘掉 Key）。"""
    if provider == "tencent":
        return bool(_tencent.get_map_key())
    if provider == "amap":
        return bool(_amap.get_key())
    return bool(_baidu.get_key())


def has_any_key() -> bool:
    """至少一家配了 Key 吗 —— 工具层的"能不能用地图"闸就看这个。

    为什么不能用 ``_baidu.get_key()`` 直接判：``PROVIDERS`` 现在是**只有腾讯一家**，
    但把某一家写死当闸，就等于把"加回第二家"这件事变成一处会静默漏判的地雷
    （只配了腾讯却被判成"地图整体不可用"—— 用户明明配了 Key 却拿到一句
    "没配 Key"，这是最难自证的那种 bug）。
    """
    return any(_has_key(provider) for provider in PROVIDERS)


def available() -> dict[str, bool]:
    """各家的可用状态（体检脚本与验收表头用）。"""
    return {provider: _has_key(provider) for provider in PROVIDERS}


def transit_available() -> bool:
    """公交路线现在能查吗。

    百度与腾讯都有公交数据，高德没有（它要城市编码，而 ``plan_route`` 没有城市参数）。
    所以判据是"**有没有任意一家既配了 Key、又能做公交、且今天没熔断**"，
    不是"当前第一家有没有 Key" —— 这样加回第二家时不用改这里。

    不可用时上层要**明确告诉模型"查不到公交"**，不能让它把"没查"讲成"两地不通公交"。
    """
    for provider in PROVIDERS:
        if provider not in TRANSIT_PROVIDERS:
            continue
        if not _has_key(provider):
            continue
        url = _transit_url(provider)
        if url and _is_exhausted(provider, url):
            continue
        return True
    return False


def path_available() -> bool:
    """折线几何现在取得到吗 —— 需要"**会画折线**且配了 Key"的 provider。

    **不要拿 ``has_any_key()`` 顶替**：不是每家都能画折线（高德就没有），
    所以"配了 Key"为真、地图整体确实可用（能算距离、能出 POI 卡片），
    但"画真实折线"未必成立。两件事混成一个闸，后果是 ``/api/route_path``
    会把"没有折线源"误诊成 ``network_error`` —— 用户照着去查网络，方向全错
    （2026-10-19 三家启用时发现）。

    这里**不写死任何一家**：谁实现了 ``route_path`` 谁就参与。
    2026-11-25 给腾讯补上之后，单源腾讯也返回真 —— 这条函数一行没改。
    """
    for provider in PROVIDERS:
        module = _PROVIDER_MODULES.get(provider)
        if module is None or not hasattr(module, "route_path"):
            continue
        if _has_key(provider):
            return True
    return False


def transit_path_available() -> bool:
    """公交**逐段几何**现在取得到吗。

    与 ``transit_available()`` 是两个问题：那个问"能不能算出公交方案"（腾讯、百度都算），
    这个问"能不能画出来"（目前只有腾讯给了 ``routes[].steps[].lines[].polyline`` 与站点坐标）。
    混成一个闸的后果是：换到只配百度的链时前端会一直请求、一直拿不到几何，最后每条
    公交都退化成一条直线，看起来像"我们没做公交"。
    """
    for provider in PROVIDERS:
        module = _PROVIDER_MODULES.get(provider)
        if module is None or not hasattr(module, "transit_path"):
            continue
        if _has_key(provider):
            return True
    return False


def _transit_url(provider: str) -> str:
    """该 provider 的公交接口地址（用来查熔断状态）；没有就返回空串。"""
    if provider == "tencent":
        return _tencent.DIRECTION_URLS.get("transit", "")
    if provider == "baidu":
        return _baidu.DIRECTION_URLS.get("transit", "")
    return ""


def _is_exhausted(provider: str, url: str) -> bool:
    """这个 provider 的这个接口今天是否已判定用尽（各读各的表）。"""
    if provider == "tencent":
        return _tencent.is_exhausted(url)
    if provider == "amap":
        return _amap.is_exhausted(url)
    return _baidu.is_exhausted(url)


# ----------------------------------------------------------------------
# 来源标注
# ----------------------------------------------------------------------


def _provider_of(payload: Any) -> str:
    """payload 出自哪家。

    缺省返回 ``PROVIDERS[0]``（当前是 ``tencent``）；用例把 ``PROVIDERS``
    monkeypatch 成 ``("baidu", ...)`` 时就是 ``baidu``。**不要写死某一个** ——
    那样换主源之后，"没标 ``_provider`` 的 payload"会被喂进错误的那张错误码表。
    """
    if isinstance(payload, dict):
        value = payload.get("_provider")
        if value in PROVIDERS:
            return str(value)
    return PROVIDERS[0] if PROVIDERS else "tencent"


def source_name(payload: Any) -> str:
    """写进工具返回值的 ``source`` 字段：``baidu_lbs`` / ``tencent_lbs`` / ``amap_lbs``。"""
    provider = _provider_of(payload)
    if provider == "amap":
        return "amap_lbs"
    if provider == "baidu":
        return "baidu_lbs"
    return "tencent_lbs"


def is_fallback(payload: Any) -> bool:
    """这条数据是不是**切换**来的。

    判据是"成功返回但前面有人失败过"（``_attempts`` 非空）。**不按 provider 名字判** ——
    那样"腾讯挂在第一个、百度接住"会被漏掉，而它恰恰是最该标注来源的情形。
    """
    if not isinstance(payload, dict):
        return False
    return bool(payload.get("_attempts"))


def _attempt_note(attempt: dict[str, Any]) -> str:
    """把一条 attempts 记录翻成人话（给 ``source_note`` 用）。"""
    outcome = str(attempt.get("outcome") or "")
    text = _OUTCOME_CN.get(outcome, outcome)
    status = attempt.get("status")
    if status is not None:
        text += f"（status={status}）"
    return text


#: provider -> 中文叫法（``source_note`` 里用）。
_PROVIDER_CN: dict[str, str] = {
    "tencent": "腾讯位置服务",
    "amap": "高德",
    "baidu": "百度地图",
}


def source_extra(payload: Any) -> dict[str, Any]:
    """切换过就补一句 ``source_note``；正常情况返回空字典。

    这样"这次是别家出的数"永远不是静默的 —— 用户与前端都能看见。
    文案按**实际出数的那家**拼，不写死名字。
    """
    if not is_fallback(payload):
        return {}
    attempts = payload.get("_attempts") or []
    first = attempts[0] if attempts and isinstance(attempts[0], dict) else {}
    provider = str(first.get("provider") or "")
    reason = _attempt_note(first) if first else "不可用"
    who = _PROVIDER_CN.get(provider, "前一家")
    target = source_name(payload)
    note = f"{who}{reason}，本条数据来自{_PROVIDER_CN.get(_provider_of(payload), '备用源')}（{target}）。"
    if first.get("outcome") == "config_error":
        note += f"{who}的 Key 配置需要修一下，否则会一直走兜底。"
    return {"source_note": note}


def error_extra(payload: Any) -> dict[str, Any]:
    """两家都试过时，把 ``attempts`` / ``providers`` 注入错误 JSON。

    让"腾讯 121 用尽 + 高德 10003 用尽"能被一眼看见，而不是一句
    "service unreachable"—— 那句会让人去查网络，方向全错。
    """
    if not isinstance(payload, dict):
        return {}
    attempts = payload.get("_attempts")
    if not isinstance(attempts, list) or not attempts:
        return {}
    providers = [str(item.get("provider")) for item in attempts if isinstance(item, dict)]
    return {"providers": providers, "attempts": attempts}


# ----------------------------------------------------------------------
# 错误码分表
# ----------------------------------------------------------------------


def check_status(payload: Any) -> tuple[str, str]:
    """检查**归一后**的响应，返回 ``(错误短语, 修复提示)``；成功两个都是空串。

    按 ``payload["_provider"]`` 选错误码表：百度看 ``status``（4/210/240/302...），
    腾讯看 ``status``（121/113/190...），高德看归一后的 ``infocode``（10003/10009...）。
    上层只管 ``if message:``。

    **必须分表**：同一个数字在两家含义可以完全不同 —— 百度 ``301`` 是"永久配额超限"，
    腾讯 ``301`` 是"Key 字段缺失"。混表的后果是把额度问题误诊成配置问题。

    多家都试过时，修复提示后面会补一句"另一家也失败：..."，否则只看到一家的
    错误会让人以为另一家还能用。
    """
    provider = _provider_of(payload)
    if provider == "amap":
        message, hint = _amap.check_status(payload)
    elif provider == "baidu":
        message, hint = _baidu.check_status(payload)
    else:
        message, hint = _tencent.check_status(payload)

    attempts = payload.get("_attempts") if isinstance(payload, dict) else None
    if message and isinstance(attempts, list) and len(attempts) > 1:
        own = _provider_of(payload)
        # 只列**别家**的失败：这条 payload 自己的错已经在 message / hint 里了
        others = [
            item
            for item in attempts
            if isinstance(item, dict) and item.get("provider") != own
        ]
        notes = []
        for item in others:
            text = f"{item.get('provider')}：{_OUTCOME_CN.get(str(item.get('outcome')), '失败')}"
            if item.get("status") is not None:
                text += f"（status={item['status']}）"
            notes.append(text)
        if notes:
            prefix = "主源此前也失败：" if own == "amap" else "备用源也失败："
            hint = (hint + " " if hint else "") + prefix + "；".join(notes) + "。"
    return message, hint


# ----------------------------------------------------------------------
# 归类与切换
# ----------------------------------------------------------------------


def _classify(payload: dict[str, Any], provider: str) -> str:
    """把一次业务失败归类成 ``OUTCOMES`` 里的一个。"""
    status = as_int(payload.get("status"))
    if status is None or status == 0:
        return "unexpected_response"

    if provider == "amap":
        if status in _amap.EXHAUSTED_INFOCODE:
            return "quota_exhausted"
        if status in _AMAP_RATE_INFOCODE:
            return "rate_limited"
        if status in _AMAP_CONFIG_INFOCODE:
            return "config_error"
        if status in (20000, 20001, 20002, 20003):
            return "rejected"
        return "unexpected_response"

    if provider == "baidu":
        if status in _BAIDU_QUOTA_STATUS:
            return "quota_exhausted"
        if status in _BAIDU_CONFIG_STATUS:
            return "config_error"
        if status in _BAIDU_RATE_STATUS:
            return "rate_limited"
        if status in _BAIDU_PARAM_STATUS:
            return "rejected"
        return "unexpected_response"

    if status in _tencent.EXHAUSTED_STATUS:
        return "quota_exhausted"
    if status in _TENCENT_NO_RESULT:
        return "no_result"
    if status in _TENCENT_CONFIG_STATUS:
        return "config_error"
    if status in _TENCENT_RATE_STATUS:
        return "rate_limited"
    if status in _TENCENT_PARAM_STATUS:
        return "rejected"
    return "unexpected_response"


def _should_switch(outcome: str, kind: str) -> bool:
    """这个归类结果要不要再试下一家。

    只有两种情况**不切**：频率限流（下一秒就好）与参数错误（是我们自己的 bug）。
    路线的"无匹配"也不切：驾车/步行没有路线通常是真的没有，换一家大概率一样。
    """
    if outcome in ("rate_limited", "rejected"):
        return False
    if outcome == "no_result" and kind == "route":
        return False
    return True


def _call_provider(
    provider: str, kind: str, args: tuple, kwargs: dict
) -> tuple[dict[str, Any] | None, str | None]:
    """按 provider + 用途分派。**按模块属性取函数**，不提前绑死。

    三个 provider 的公开函数签名是刻意对齐的（``geocode(address, session=None)``、
    ``poi_search(keyword, boundary, page_size, page_index, session=None)``、
    ``route(mode, origin, destination, session=None)``），所以这里可以直接
    ``*args, **kwargs`` 转发。**加 provider 时先对齐签名，不要在这里写特判**。
    """
    module = _PROVIDER_MODULES.get(provider)
    if module is None:
        return None, f"unknown provider: {provider}"

    if kind == "geocode":
        return module.geocode(*args, **kwargs)
    if kind == "reverse":
        return module.reverse_geocode(*args, **kwargs)
    if kind == "poi":
        return module.poi_search(*args, **kwargs)
    if kind in ("path", "transit_path"):
        # 折线与公交几何都是**可选能力**：不是每家 provider 都会实现
        # （2026-11-25 起腾讯两样都有；高德两样都没有，百度只有 ``route_path``）。
        # 用 getattr 探一步，缺了就当成"这家没有这个能力"，而不是抛 AttributeError。
        func = getattr(module, _CAPABILITY[kind], None)
        if func is None:
            return None, f"{provider}: no {kind} capability"
        return func(*args, **kwargs)
    return module.route(*args, **kwargs)


#: provider -> 模块。**按属性取函数**（不 from-import），这样离线用例
#: monkeypatch 一个函数就能摘掉整条网络路径。
_PROVIDER_MODULES: dict[str, Any] = {
    "tencent": _tencent,
    "amap": _amap,
    "baidu": _baidu,
}


def _transit_itinerary_missing(payload: Any) -> bool:
    """这条公交 payload 里**有没有可照着走的换乘链**。

    判据是归一化后的 ``routes[].segments`` —— 两家 provider 都要把自己的
    ``steps[]`` 收成这个字段（``_baidu.parse_transit_steps`` /
    ``_tencent.parse_transit_steps``），所以这里不必知道任何一家的原始形状。

    **为什么需要这个函数**：``status == 0`` 不等于"答得上"。2026-11-02 实测，
    百度的 ``directionlite/v1/transit`` 对成都的查询返回
    ``result.routes[].{distance,duration}`` —— **没有 ``steps``**，于是
    "天府广场到锦里"能算出"35 分钟"，却说不出一句"坐 1 号线到省体育馆换 3 号线"。
    同一对坐标走腾讯的 ``direction/v1/transit`` 是有完整 ``lines[]`` 的。
    旧的 ``_run`` 见到 ``status == 0`` 就返回，于是永远停在百度，
    永远不会去问那家**真给得出线路**的。
    """
    if not isinstance(payload, dict):
        return True
    routes = (payload.get("result") or {}).get("routes") or []
    for candidate in routes:
        if not isinstance(candidate, dict):
            continue
        segments = candidate.get("segments")
        if isinstance(segments, list) and segments:
            return False
    return True


def _run(
    kind: str, args: tuple, kwargs: dict
) -> tuple[dict[str, Any] | None, str | None]:
    """依次试 PROVIDERS，返回 ``(payload, error)`` —— 两者必有其一。

    ``error`` 只在整个链**一个 payload 都没拿到**时出现（都没配 Key / 都网络失败）。
    """
    # 没传 session 就不传这个关键字：provider 的默认值本来就是 None，
    # 而离线用例常常把 ``geocode`` 换成一个只收位置参数的 lambda ——
    # 硬塞一个 ``session=None`` 会把那些老用例打成 TypeError。
    if kwargs.get("session") is None:
        kwargs = {key: value for key, value in kwargs.items() if key != "session"}

    attempts: list[dict[str, Any]] = []
    payloads: list[dict[str, Any]] = []
    errors: list[str] = []
    #: 公交专用：某家给了距离耗时却给不出换乘链，先存着。等所有 provider 试完
    #: 仍没人给得出线路，再把它当降级结果返回（"35 分钟，但说不出坐几号线"）。
    degraded: dict[str, Any] | None = None

    # 公交只有部分 provider 有（高德要城市编码，本项目没有）。按能力矩阵**跳过**而不是
    # ``break``：这既支持"百度在前"的现状，也支持将来把腾讯放前面。跳过**不记 attempt** ——
    # "没有这个能力"不是"试过并失败"，记下来会让日志把两件事混成一件。
    wants_transit = kind == "route" and bool(args) and str(args[0]) == "transit"

    for provider in PROVIDERS:
        if wants_transit and provider not in TRANSIT_PROVIDERS:
            continue
        # 折线/公交几何同理：没有这个函数的 provider 直接跳过，**不记 attempt** ——
        # 同上，"没有这个能力"不是"试过并失败"。
        capability = _CAPABILITY.get(kind)
        if capability and not hasattr(_PROVIDER_MODULES.get(provider), capability):
            continue

        if not _has_key(provider):
            attempts.append({"provider": provider, "outcome": "no_key"})
            errors.append(f"{provider}: no key configured")
            continue

        payload, error = _call_provider(provider, kind, args, kwargs)
        if error:
            outcome = (
                "breaker_open" if _quota.is_exhausted_error(error) else "network_error"
            )
            attempts.append(
                {
                    "provider": provider,
                    "outcome": outcome,
                    "detail": _INTERFACE[provider].get(kind, kind),
                }
            )
            errors.append(f"{provider}: {error}")
            continue

        assert payload is not None  # 契约：error 为空时必须有 payload
        payload = dict(payload)
        payload["_provider"] = provider

        message, _hint = check_status(payload)
        if not message:
            # 公交：成功了却没换乘链，等于"算出多远、说不出坐哪路"。**继续问下一家**，
            # 而不是拿这份回去 —— 用户问的是"坐几号线"，答"35 分钟"不算答上。
            # 这里记一次 attempt：它确实被问过了，只是给不出要的东西。
            if wants_transit and _transit_itinerary_missing(payload):
                judge = {
                    "provider": provider,
                    "outcome": "no_itinerary",
                    "detail": _INTERFACE[provider].get(kind, kind),
                }
                attempts.append(judge)
                errors.append(f"{provider}: transit route without itinerary")
                if degraded is None:
                    degraded = payload
                continue
            if attempts:
                payload["_attempts"] = attempts  # 兜底过：留痕
            return payload, None

        outcome = _classify(payload, provider)
        judge: dict[str, Any] = {
            "provider": provider,
            "outcome": outcome,
            "detail": _INTERFACE[provider].get(kind, kind),
        }
        status = as_int(payload.get("status"))
        if status is not None:
            judge["status"] = status
        attempts.append(judge)
        errors.append(f"{provider} {message}")

        payload["_attempts"] = list(attempts)  # 失败 payload 也带一条完整链
        payloads.append(payload)

        if not _should_switch(outcome, kind):
            break

    if degraded is not None:
        # 谁都没给出换乘链。退回那份"至少有距离耗时"的 —— 有数字总比全空强，
        # 但必须**带着 attempts 一起交出去**，让上层说得清"查过了，但只给到汇总"。
        # 这里不能编线路：站名和线路号是用户要照着走的东西。
        degraded = dict(degraded)
        degraded["_attempts"] = list(attempts)
        return degraded, None
    if payloads:
        # 返回第一条失败 payload：它的 status 是原样保留的，上层 check_status 会
        # 给出那一家的人话与修复提示。**attempts 必须换成完整那条链** ——
        # 它在生成时只记到当时为止，不覆盖的话"另一家也失败了"就看不见。
        first = payloads[0]
        first["_attempts"] = list(attempts)
        return first, None
    return None, "; ".join(errors) or "no map provider available"


# ----------------------------------------------------------------------
# 对外的三个请求函数（签名与 ``_tencent`` 完全一致）
# ----------------------------------------------------------------------


def geocode(
    address: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """地址/地名 -> GCJ-02 坐标（当前走腾讯 ``geocoder/v1``）。"""
    return _run("geocode", (address,), {"session": session})


def reverse_geocode(
    lat: float, lng: float, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """坐标 -> 所在城市（GCJ-02 进、GCJ-02 出；腾讯 ``geocoder/v1`` 不给坐标那一段）。"""
    return _run("reverse", (lat, lng), {"session": session})


def poi_search(
    keyword: str,
    boundary: str,
    page_size: int = 10,
    page_index: int = 1,
    session: Any = None,
    *,
    orderby: str = "",
) -> tuple[dict[str, Any] | None, str | None]:
    """地点检索（当前走腾讯 ``place/v1/search``；``boundary`` 本来就是腾讯写法 ``region(成都,0)``）。"""
    kwargs: dict[str, Any] = {
        "page_size": page_size,
        "page_index": page_index,
        "session": session,
    }
    if str(orderby or "").strip():
        # 腾讯官方地点检索的排序参数，取值 `_distance`（按距离由近到远）。
        # 只在周边检索的调用方传；老调用不传，请求形状保持原样。
        kwargs["orderby"] = str(orderby).strip()
    return _run(
        "poi",
        (keyword, boundary),
        kwargs,
    )


def route_path(
    mode: str, origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """一段路线的**折线几何**（``driving`` / ``walking`` / ``riding``）。

    返回 ``{"status": 0, "result": {"path": [{"lat","lng"}, ...]}}``，与 ``route()``
    同形，所以 ``check_status`` / ``outcome_of`` / ``attempts`` 全都能照用。

    它与 ``route()`` 的区别只在**给谁用**：这个结果进的是网页画线，不进模型上下文
    （唯一调用方是 ``app/mapview.route_path``，出口是 ``/api/route_path``）。公交
    不在支持范围内 —— ``_tencent.PATH_MODES`` 里有原因（公交是 ``legs`` 不是一串点）。
    """
    return _run("path", (mode, origin, destination), {"session": session})


def transit_path(
    origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """公交方案的**逐段几何**（步行段 + 乘车段 + 途经站坐标），只给地图画线用。

    返回 ``{"status": 0, "result": {"legs": [...]}}`` —— 与 ``route_path`` 同形
    （都看 ``status`` / ``result``），所以 ``check_status`` / ``outcome_of`` 直接照用。

    它和 ``route("transit", ...)`` 是同一个接口的两种投影：那个给模型读站名，
    这个给前端画线。**不要合并** —— 合并的代价见 ``_tencent.transit_path``。
    """
    return _run("transit_path", (origin, destination), {"session": session})


def outcome_of(payload: Any) -> str:
    """这次失败属于 ``OUTCOMES`` 里的哪一类（按 payload 自己的 provider 查表）。

    ``app/mapview`` 用它把错误翻成前端能分支的 ``reason``，避免在 web 层再抄一份
    错误码表 —— 抄一份的代价见上面 ``_BAIDU_*`` 的注释。
    成功时返回空串。
    """
    if not isinstance(payload, dict):
        return "unexpected_response"
    if not check_status(payload)[0]:
        return ""
    return _classify(payload, _provider_of(payload))


def route(
    mode: str, origin: str, destination: str, session: Any = None
) -> tuple[dict[str, Any] | None, str | None]:
    """路线（``origin`` / ``destination`` 是 ``"纬度,经度"``）。

    支持 ``driving`` / ``walking`` / ``transit`` 三种。公交由 ``TRANSIT_PROVIDERS``
    里的 provider 承担（百度、腾讯都有；高德没有，见 ``transit_available``）。
    """
    return _run("route", (mode, origin, destination), {"session": session})
