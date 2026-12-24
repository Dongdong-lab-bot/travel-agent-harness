"""工具层共用的 HTTP 设施与文本小工具。

单独成模块的原因：``search`` / ``fetch`` / 后面的 ``weather`` / ``currency``
都需要同一套「UA + 超时 + 退避重试 + 代理跟随环境变量」的行为，
写一份比每个工具各写一份更不容易走样。

设计要点：
    - **重试只针对可恢复错误**（429 / 5xx 与连接层异常），4xx 不重试；
    - 超时拆成 **连接超时** 与 **读取超时**，避免慢站点把整个循环拖死；
    - ``err()`` 统一错误形状，见 ``docs/数据契约.md`` 第 6 节。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from agent_harness.cancellation import checkpoint

__all__ = [
    "USER_AGENT",
    "CONNECT_TIMEOUT",
    "READ_TIMEOUT",
    "TIMEOUT",
    "as_int",
    "build_session",
    "clamp_int",
    "err",
    "get_env",
    "get_json",
    "tidy_text",
]

#: 伪装成常见浏览器。很多站点（含搜索引擎）对默认的 ``python-requests`` UA 直接拒绝。
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

CONNECT_TIMEOUT = 8.0
READ_TIMEOUT = 20.0
#: requests 接受 ``(连接超时, 读取超时)`` 元组
TIMEOUT: tuple[float, float] = (CONNECT_TIMEOUT, READ_TIMEOUT)

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 只重试这些状态码；4xx 属于"请求本身有问题"，重试无意义。
_RETRY_STATUS = (429, 500, 502, 503, 504)


class _ToolSession(requests.Session):
    def send(self, request, **kwargs):
        checkpoint()
        return super().send(request, **kwargs)


def build_session() -> requests.Session:
    """建一个带退避重试的 Session。

    ``requests`` 默认会读取 ``HTTP_PROXY`` / ``HTTPS_PROXY`` 环境变量，
    这里不覆盖该行为 —— 本机正是靠本地代理才连得通外网。
    """
    session = _ToolSession()
    retry = Retry(
        total=2,
        connect=2,
        read=1,
        backoff_factor=0.6,
        status_forcelist=_RETRY_STATUS,
        allowed_methods=frozenset({"GET", "POST", "HEAD"}),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": (
                "text/html,application/xhtml+xml,application/xml;q=0.9,"
                "image/avif,image/webp,*/*;q=0.8"
            ),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            # 下面这几个是真实浏览器"地址栏导航"时会发、而脚本常常漏掉的头。
            # 补上它们能明显降低被 403 反爬拦截的概率（如百度百科、知乎）。
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
            "Cache-Control": "max-age=0",
        }
    )
    return session


def err(message: str, **extra: Any) -> str:
    """产出统一的错误 JSON 字符串（工具绝不抛异常）。"""
    payload: dict[str, Any] = {"error": message}
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False, default=str)


def clamp_int(value: Any, low: int, high: int, default: int) -> int:
    """把外部参数钳制到 ``[low, high]``；转不成整数就退回 ``default``。

    工具入参来自模型，**一定会有越界与脏值**（``"abc"`` / ``None`` / ``999``）。
    与其让每个工具各写一遍，不如只留这一份 —— 原来 ``train`` / ``flight`` /
    ``stay`` 各有一份同名实现，改一处很容易漏掉另外两处。
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(number, high))


def as_int(value: Any) -> Optional[int]:
    """宽容地把"看起来像数字"的值转成 int。

    **为什么需要它**：第三方接口的数值字段类型并不统一 —— 博查的 ``code``
    实测是**字符串** ``"403"``，用 ``isinstance(x, int)`` 判定会静默漏掉，
    把失败误判成成功。

    转不出来返回 ``None``，**不退化成 0** —— 调用方需要区分
    "没有这个字段" 与 "字段值就是 0"。

    （``web_search`` 与 ``scripts/probe_bocha_key.py`` 共用这一份实现，
    避免两边各写一套、改一处漏一处。）
    """
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def get_json(
    session: Any, url: str, params: dict[str, Any]
) -> tuple[dict[str, Any] | None, str | None]:
    """发一个 GET 并解析 JSON，返回 ``(payload, error)`` —— **不抛异常**。

    网络的三种坏法（连不上、HTTP 非 2xx、返回的不是 JSON）在这里统一归一，
    于是每个数据源只需要关心"拿到 JSON 之后怎么判业务成败"。

    **HTTP 200 不代表成功**：腾讯与高德都把业务错误码放在 body 里
    （``status`` / ``infocode``），判定交给各自的 ``check_status``。

    两家地图服务共用这一份实现 —— 否则"连不上时错误文案是什么样"会有两个版本，
    排查时又要先猜是哪条链出的错。
    """
    try:
        response = session.get(url, params=params, timeout=TIMEOUT)
    except Exception as exc:  # noqa: BLE001 —— 连接层异常统一归一
        return None, f"{type(exc).__name__}: {exc}"[:200]

    status_code = getattr(response, "status_code", 200)
    if status_code >= 400:
        return None, f"HTTP {status_code}"

    try:
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 —— 网关错误页常返回 HTML
        return None, f"InvalidJSON: {type(exc).__name__}"

    if not isinstance(payload, dict):
        return None, "InvalidJSON: expected a JSON object"
    return payload, None


def get_env(name: str, default: str = "") -> str:
    """读环境变量，顺带（幂等地）加载项目根目录的 ``.env``。

    工具模块可能在 ``Config`` 被构造之前导入，因此这里不依赖 config 层。
    """
    import os

    try:
        from dotenv import load_dotenv

        load_dotenv(dotenv_path=_PROJECT_ROOT / ".env", override=False)
    except Exception:  # noqa: BLE001 —— 没有 .env 也要能跑
        pass

    return (os.getenv(name) or default).strip()


def tidy_text(text: str) -> str:
    """清理 HTML 取文后常见的多余空白。

    搜索引擎会在命中关键词两侧插 ``<strong>``，导致取文出现
    ``杭州旅游 ： 西湖 十景`` 这类断裂。这里压缩空白并去掉中文标点两侧的空格，
    让给模型的标题/摘要是干净的句子。
    """
    import re

    if not text:
        return ""
    text = re.sub(r"\s+", " ", text).strip()
    # 中文标点两侧不留空格
    text = re.sub(r"\s*([，。、；：！？（）《》【】“”‘’·—…])\s*", r"\1", text)
    # 汉字之间不留空格
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", text)
    # 开括号后 / 闭括号前不留空格
    text = re.sub(r"([（《【])\s+", r"\1", text)
    text = re.sub(r"\s+([）》】])", r"\1", text)
    return text.strip()
