"""把外链图片**下载到本地**，改由本服务同源下发。

为什么不直接让浏览器加载原图
----------------------------
外链图有两个不确定：**防盗链**（校验 ``Referer``，站内引用就是裂图）和**过期**
（签名 URL 几小时后 403）。演示时最难看的状态不是"没图"，是"图裂了"。

同源下发以后，页面只连 ``127.0.0.1:8000``：没有 Referer 校验、没有签名、没有时效，
断网也能从 Service Worker 缓存里出来（``sw.js`` 的 cacheFirst 自动接住 ``/assets/``）。

三条硬约束
----------
1. **只接受白名单域名。** 这个函数是"按 URL 下载任意文件"的形状，不做限制就等于
   给模型开了一个 SSRF 口子（``http://127.0.0.1:8000/api/...`` 之类）。
   白名单只有当前在用的两个图床。
2. **按魔数判类型，不按扩展名。** 百科的 ``?x-bce-process=image/format,f_auto``
   会按 UA 返回 webp/avif，URL 结尾却没有后缀；按扩展名存会得到一个"名字是 jpg、
   内容是 webp"的文件 —— 浏览器能显示，但 ``Content-Type`` 是错的。
3. **失败不抛异常。** 返回 ``(None, 原因)``，调用方降级成"这次没有图"。
"""

from __future__ import annotations

import hashlib
import ipaddress
import socket
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from agent_harness.tools._http import TIMEOUT, build_session

__all__ = [
    "ALLOWED_HOSTS",
    "ASSET_DIR",
    "MAX_BYTES",
    "PUBLIC_PREFIX",
    "localize",
    "public_host",
    "served_name",
    "sniff_ext",
]

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 下载回来的图放在 ``web/`` 下，才能被 ``web_server.resolve_static`` 发出去。
ASSET_DIR = _PROJECT_ROOT / "web" / "assets" / "spots"

#: 页面里引用的前缀（同源绝对路径）。
PUBLIC_PREFIX = "/assets/spots/"

#: 单张图上限。百科摘要图多在 100~800KB，3MB 是留余量的硬闸 ——
#: 再大的多半是原图，塞进 PWA 缓存只会拖慢离线包。
MAX_BYTES = 3 * 1024 * 1024

#: 只认这两个图床（百度百科 / 高德 POI 图片）。
ALLOWED_HOSTS: tuple[str, ...] = (
    "bkimg.cdn.bcebos.com",
    "store.is.autonavi.com",
    "aos-comment.amap.com",
)

#: 魔数 -> 扩展名。顺序有意义：WEBP 的 ``RIFF`` 头要连长度一起判，放最后。
_MAGIC: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xd8\xff", ".jpg"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
)


def sniff_ext(data: bytes) -> Optional[str]:
    """按文件头判真实图片类型；判不出返回 ``None``。

    为什么不信任 ``Content-Type``：BOS/OSS 这类对象存储对 ``f_auto`` 的响应头
    并不总是跟着变，实测出现过"头写 image/jpeg、内容其实是 webp"。
    """
    if not data:
        return None
    for magic, ext in _MAGIC:
        if data.startswith(magic):
            return ext
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return ".avif"
    return None


def served_name(url: str) -> str:
    """URL -> 稳定的本地文件名（不含扩展名）。

    用 URL 的哈希而不是"景点名"：同一个景点换了词条图，哈希跟着变，旧文件自然失效；
    而景点名会中文、会重名、会带 ``/``。
    """
    return hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]


def _existing(stem: str) -> Optional[Path]:
    """已经下载过就复用（同一进程内多次问同一个景点不该反复下）。"""
    if not ASSET_DIR.is_dir():
        return None
    for candidate in sorted(ASSET_DIR.glob(f"{stem}.*")):
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def _allowed(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    return any(host == item or host.endswith("." + item) for item in ALLOWED_HOSTS)


def public_host(host: str) -> bool:
    """这个域名/字面 IP 解析出来全是**公网地址**吗。

    用于 ``allow_any=True`` 那条路（网页抓回来的图，域名千奇百怪）。白名单挡的是
    "已知安全"，这里挡的是"已知危险"：回环、内网、链路本地、保留段一律拒绝，
    否则就等于把 ``http://127.0.0.1:8000/api/...`` 这类地址交给模型去取。
    """
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return False
    if not infos:
        return False
    for info in infos:
        raw = str(info[4][0]).split("%")[0]
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            return False
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    return True


def _close(response: Any) -> None:
    """尽力关掉连接；关不掉也不影响结论。"""
    closer = getattr(response, "close", None)
    if callable(closer):
        try:
            closer()
        except Exception:  # noqa: BLE001
            pass


def _read_capped(response: Any) -> Any:
    """边收边数，超过 ``MAX_BYTES`` 立刻收手。

    ``Content-Length`` 不可信的场合（分块传输、代理改写）靠这一层兜住：
    收到一半就断开，别把 10MB 全拉下来再拒。
    """
    iterator = getattr(response, "iter_content", None)
    if not callable(iterator):
        # 测试里的假响应没有 iter_content，退回一次性读取
        data = getattr(response, "content", None)
        return data if isinstance(data, (bytes, bytearray)) else None

    chunks: list[bytes] = []
    total = 0
    try:
        for chunk in iterator(chunk_size=64 * 1024):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_BYTES:
                _close(response)
                return None, f"ImageError: too large (> {MAX_BYTES} bytes)"
            chunks.append(bytes(chunk))
    except Exception as exc:  # noqa: BLE001 —— 断流就当这次没图
        return None, f"{type(exc).__name__}: {exc}"[:160]
    return b"".join(chunks)


def localize(
    url: str,
    *,
    session: Any = None,
    timeout: Any = None,
    allow_any: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """下载一张图并返回页面可用的同源路径 ``/assets/spots/xxx.jpg``。

    返回 ``(路径, 错误)``；成功时错误为 ``None``，失败时路径为 ``None``。

    ``allow_any=True`` 给"从网页里抓到的图"用：域名不设白名单，但**必须解析到
    公网地址**（见 ``public_host``）。默认仍是白名单，只有百科/高德两个图床。
    """
    if not isinstance(url, str) or not url.strip():
        return None, "ImageError: empty url"
    url = url.strip()
    try:
        parsed = urlparse(url)
    except ValueError:
        return None, "ImageError: bad url"
    if parsed.scheme not in ("http", "https"):
        return None, "ImageError: unsupported scheme"
    if not _allowed(url):
        # 白名单外的域名默认拒绝：这个函数会"按给定 URL 下载文件"，
        # 不设限就等于给模型一个能打内网的口子。
        if not (allow_any and public_host(parsed.hostname or "")):
            return None, "ImageError: host not allowed"

    stem = served_name(url)
    cached = _existing(stem)
    if cached is not None:
        return f"{PUBLIC_PREFIX}{cached.name}", None

    http = session
    try:
        if http is None:
            http = build_session()
        response = http.get(url, timeout=timeout or TIMEOUT, stream=True)
    except Exception as exc:  # noqa: BLE001 —— 连接层异常统一归一
        return None, f"{type(exc).__name__}: {exc}"[:160]

    status = getattr(response, "status_code", 200)
    if status >= 400:
        return None, f"HTTP {status}"

    # 先看长度再收：网页抓回来的"原图"常有 6~10MB，收完再按大小拒是纯浪费 ——
    # 实测两张 6MB 的图让"找一张配图"多花了 16 秒，用户看到的就是一直转圈。
    declared = getattr(response, "headers", {}) or {}
    try:
        length = int(str(declared.get("Content-Length") or 0))
    except (TypeError, ValueError):
        length = 0
    if length > MAX_BYTES:
        _close(response)
        return None, f"ImageError: too large ({length} bytes)"

    data = _read_capped(response)
    if isinstance(data, tuple):  # (None, 原因) 形态，说明中途被判超限
        return data
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None, "ImageError: empty body"
    if len(data) > MAX_BYTES:
        return None, f"ImageError: too large ({len(data)} bytes)"

    ext = sniff_ext(bytes(data))
    if ext is None:
        return None, "ImageError: not a recognised image"

    filename = f"{stem}{ext}"
    try:
        ASSET_DIR.mkdir(parents=True, exist_ok=True)
        target = ASSET_DIR / filename
        # 先写临时文件再改名：并发下两个请求同时写同一个景点时，
        # 直接写目标文件会读到"写了一半"的图（浏览器显示成灰色残图）。
        tmp = target.with_suffix(target.suffix + ".part")
        tmp.write_bytes(bytes(data))
        tmp.replace(target)
    except OSError as exc:
        return None, f"ImageError: {type(exc).__name__}"

    return f"{PUBLIC_PREFIX}{filename}", None
