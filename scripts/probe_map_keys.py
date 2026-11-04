"""地图 Key 体检（腾讯 + 高德），以及"真的切换了"的实弹演练。

## 两个模式

- 默认（``--check``）：逐接口探一遍**已配置**的 Key，把"通过 / 环境问题 / 真的坏了"
  分开报。只看 body 里的业务码，不看 HTTP 状态码（两家都是 200 + 错误码）。
- ``--drill``：人为把腾讯三个接口标记成"今天用尽"，然后**真打**高德，验证
  「腾讯挂了 -> 高德出数 -> 返回里标 amap_lbs」。这一步花 3 次高德配额，
  但它是**唯一**能证明"切换真的发生了"的证据 —— 离线用例只能证明逻辑，
  证明不了真接口的参数与响应结构对得上。

退出码：0 全通 / 1 有真失败 / 77 没配置 Key（本项跳过）。

> ``scripts/probe_tmap_key.py`` 仍然保留：它的 3/3 记录写在文档里，
> 直接改它会牵动历史结论。两份脚本共用各 provider 的错误码表，不会各写一套。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent_harness.tools import _amap, _geo, _tencent  # noqa: E402
from agent_harness.tools._tencent import ROUTE_MODES  # noqa: E402

SKIP_EXIT = 77

#: 成都宽窄巷子 -> 太古里（纬度,经度）
ORIGIN = "30.669,104.063"
DESTINATION = "30.657,104.081"

#: 这些码是"环境状况"，不是代码缺陷。两家各一套。
ENV_TENCENT = {113, 121}
ENV_AMAP = {10003, 10009}


def _mask(key: str) -> str:
    return f"{key[:4]}****{key[-4:]}（{len(key)} 位）" if len(key) > 8 else "（太短，疑似填错）"


def _outcome(status: int | None, provider: str) -> str:
    env = ENV_TENCENT if provider == "tencent" else ENV_AMAP
    if status is None:
        return "坏"
    if status in env:
        return "环境"
    return "坏"


def _probe_one(provider: str, name: str, payload, error, status_check) -> str:
    """探一个接口并打印结果，返回 ``通过 / 环境 / 坏``。"""
    if error:
        print(f"  [{name:8s}] 坏  请求失败：{error}")
        return "坏"
    message, hint = status_check(payload)
    if not message:
        print(f"  [{name:8s}] 通过")
        return "通过"
    status = _int_of((payload or {}).get("status"))
    verdict = _outcome(status, provider)
    print(f"  [{name:8s}] {verdict} {message}")
    if verdict == "环境":
        print(f"           修复：{hint}")
    return verdict


def _int_of(value) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def check_tencent() -> list[str]:
    print("\n腾讯位置服务（主源）")
    if not _tencent.get_map_key():
        print("  未配置 TENCENT_MAP_KEY —— 跳过")
        return []
    print(f"  Key：{_mask(_tencent.get_map_key())}")
    session = _tencent.build_session()
    results = [
        _probe_one(
            "tencent",
            "geocoder",
            *_tencent.geocode("成都宽窄巷子", session),
            _tencent.check_status,
        ),
        _probe_one(
            "tencent",
            "place",
            *_tencent.poi_search("酒店", "region(成都,0)", page_size=1, session=session),
            _tencent.check_status,
        ),
        _probe_one(
            "tencent",
            "direction",
            *_tencent.route("driving", ORIGIN, DESTINATION, session),
            _tencent.check_status,
        ),
    ]
    return results


def check_amap() -> list[str]:
    print("\n高德开放平台（备用源）")
    if not _amap.get_key():
        print("  未配置 AMAP_KEY —— 跳过（没有它，腾讯用完就没有兜底了）")
        return []
    print(f"  Key：{_mask(_amap.get_key())}")
    session = _amap.build_session()
    results = [
        _probe_one(
            "amap", "geocode", *_amap.geocode("成都宽窄巷子", session), _amap.check_status
        ),
        _probe_one(
            "amap",
            "place",
            *_amap.poi_search("酒店", "region(成都,0)", page_size=1, session=session),
            _amap.check_status,
        ),
        _probe_one(
            "amap",
            "driving",
            *_amap.route("driving", ORIGIN, DESTINATION, session),
            _amap.check_status,
        ),
    ]

    # 公交是**按设计**不提供的（它要城市编码，而我们没有城市参数）。
    # 这里只确认"它确实拒绝了"，而不是把这条拒绝当成接口坏了。
    _payload, error = _amap.route("transit", ORIGIN, DESTINATION, session)
    if error and "not supported" in error:
        print("  [transit ] 通过（按设计不提供：高德公交需要城市编码）")
        results.append("通过")
    else:
        print(f"  [transit ] 坏  预期被拒绝，实际返回：{error or _payload}")
        results.append("坏")
    return results


def drill() -> int:
    """人为熔断腾讯，然后**真打**高德，验证切换真的发生。"""
    print("=" * 68)
    print("--drill：人为把腾讯标记成「今天已用尽」，再真打高德")
    print("=" * 68)
    print(f"腾讯三个接口：{', '.join([_tencent.GEOCODER_URL, _tencent.PLACE_URL, *_tencent.DIRECTION_URLS.values()])}")

    if not _amap.get_key():
        print("\n[跳过] 没有 AMAP_KEY —— 演练无法证明什么。先配 Key 再跑。")
        return SKIP_EXIT

    _tencent.reset_quota_state()
    for url in (_tencent.GEOCODER_URL, _tencent.PLACE_URL, _tencent.DIRECTION_URLS["driving"]):
        _tencent._mark_exhausted(url)  # noqa: SLF001 —— 演练脚本故意走这个入口

    failures: list[str] = []

    payload, error = _geo.geocode("成都宽窄巷子")
    if error or not payload or _geo.source_name(payload) != "amap_lbs":
        failures.append(f"geocode 没有切到高德（{error or _geo.source_name(payload)}）")
    else:
        print(f"  [ok] geocode  -> {_geo.source_name(payload)}（attempts 首条 {payload['_attempts'][0]['outcome']}）")

    payload, error = _geo.poi_search("酒店", "region(成都,0)", page_size=1)
    if error or not payload or _geo.source_name(payload) != "amap_lbs":
        failures.append(f"poi_search 没有切到高德（{error or _geo.source_name(payload)}）")
    else:
        print(f"  [ok] poi      -> {_geo.source_name(payload)}（{len(payload.get('data') or [])} 条）")

    payload, error = _geo.route("driving", ORIGIN, DESTINATION)
    if error or not payload or _geo.source_name(payload) != "amap_lbs":
        failures.append(f"route 没有切到高德（{error or _geo.source_name(payload)}）")
    else:
        legs = ((payload.get("result") or {}).get("routes") or [{}])[0]
        print(
            f"  [ok] driving  -> {_geo.source_name(payload)}"
            f"（{legs.get('distance')} 米 / {legs.get('duration')} 分钟）"
        )

    # 演练不改真实状态：清掉人为标记，免得影响同进程后续调用
    _tencent.reset_quota_state()

    print()
    if failures:
        print(f"[失败] {len(failures)} 项：{failures}")
        return 1
    print("[通过] 三个接口都真的切到了高德，且返回里标了 amap_lbs")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if "--drill" in args:
        return drill()

    print("=" * 68)
    print("地图 Key 体检：腾讯（主源）+ 高德（备用源）")
    print("=" * 68)

    tencent = check_tencent()
    amap = check_amap()
    print(f"\n路线模式：{', '.join(ROUTE_MODES)}（transit 只有腾讯提供，高德不兜底）")

    if not tencent and not amap:
        print("\n[跳过] 两家都没配 Key —— 地图类工具不可用（不是失败）。")
        return SKIP_EXIT

    all_results = tencent + amap
    print()
    if "坏" in all_results:
        print("[失败] 上面标「坏」的接口是真的坏了（HTTP/JSON/参数），不是额度问题。")
        return 1
    if "通过" in all_results:
        usable = [name for name, results in (("腾讯", tencent), ("高德", amap)) if "通过" in results]
        print(f"[通过] 当前可用：{'、'.join(usable)}。")
        if "通过" not in amap:
            print("       提示：高德还没通，腾讯额度用尽时就没有兜底了。")
        return 0

    print("[跳过] 所有已配置的接口都是环境问题（额度/授权），今天用不了，不是代码缺陷。")
    print("       腾讯：先查「配额管理 -> 账户额度」该接口那行的「已分配」是否为 0。")
    print("       高德：10003 次日 0 点解封；10009 是 Key 的「服务平台」选错了。")
    return SKIP_EXIT


if __name__ == "__main__":
    raise SystemExit(main())
