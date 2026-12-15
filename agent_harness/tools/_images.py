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
import io
import ipaddress
import socket
import threading
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from agent_harness.tools._http import TIMEOUT, build_session

__all__ = [
    "ALLOWED_HOSTS",
    "ASSET_DIR",
    "MAX_BYTES",
    "PUBLIC_PREFIX",
    "SHRINK_MAX_BYTES",
    "anymatch",
    "fingerprint",
    "hamming",
    "localize",
    "public_host",
    "served_name",
    "sniff_ext",
]

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 下载回来的图放在新前端目录下，由 ``app/api.py`` 的 ``/assets`` 静态挂载发出去。
#: 对外 URL 前缀不变（``/assets/spots/``），换的只是磁盘位置。
ASSET_DIR = _PROJECT_ROOT / "webapp" / "assets" / "spots"

#: 页面里引用的前缀（同源绝对路径）。
PUBLIC_PREFIX = "/assets/spots/"

#: 单张图上限。百科摘要图多在 100~800KB，3MB 是留余量的硬闸 ——
#: 再大的多半是原图，塞进 PWA 缓存只会拖慢离线包。
MAX_BYTES = 3 * 1024 * 1024

#: ``shrink=True`` 时允许收到多大，以及缩完的最大边长。
#:
#: 机构官网的正文图是"编辑器直接传的原图"：实测深圳技术大学招生网那张润园湖是
#: **10662×5584 / 28MB**，按 ``MAX_BYTES`` 一进来就被拒 —— 官网明明是最好的一手
#: 图源，却因为"图太清楚"拿不到。所以官网图放宽到 32MB，收下来缩到 1920px 的
#: JPEG（约 300KB）再落盘；超过这个体积就不再是"正文配图"，直接放弃。
SHRINK_MAX_BYTES = 32 * 1024 * 1024
SHRINK_SIDE = 1920
SHRINK_QUALITY = 85

#: 落盘前的统一瘦身阈值（2026-12-15）。
#:
#: 景点图是给网页相册看的：卡片缩略图 400px 左右、点开大图也就一屏宽，
#: 长边 1600 已超过 2 倍图。但百科/高德常给 2000~4000px 的原图，单张
#: 1~3MB —— 线上 62 张 26MB、最大 2.9MB，弱网线路上打开一个带图会话要
#: 等十几秒。超阈值/超大边统一重编码成 JPEG(q80)，一般落到 100~300KB。
PHOTO_MAX_SIDE = 1600
PHOTO_QUALITY = 80
PHOTO_COMPRESS_THRESHOLD = 150 * 1024

#: 允许走瘦身重编码的输入格式。GIF 在 ``localize`` 里已被拒收，不在此列。
_PHOTO_RECOMPRESSIBLE = (".jpg", ".png", ".webp")

#: 只认这两个图床（百度百科 / 高德 POI 图片）。
ALLOWED_HOSTS: tuple[str, ...] = (
    "bkimg.cdn.bcebos.com",
    # 高德图床的域名一直在加：``store.is.autonavi.com``（门脸图）、
    # ``aos-comment.amap.com``（评论图）、``aos-cdn-image.amap.com``
    # （2026-11 新出的 UGC 图床）。逐个列就会一直漏 —— 实测"莲花山公园夜景"
    # 就卡在新域名上，用户看到的是"找到了但下载失败：host not allowed"。
    # 按域名族放行：``_allowed`` 是后缀匹配，这两个基域覆盖高德全部子域。
    "autonavi.com",
    "amap.com",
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


def _read_capped(response: Any, limit: int = MAX_BYTES) -> Any:
    """边收边数，超过 ``limit`` 立刻收手。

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
            if total > limit:
                _close(response)
                return None, f"ImageError: too large (> {limit} bytes)"
            chunks.append(bytes(chunk))
    except Exception as exc:  # noqa: BLE001 —— 断流就当这次没图
        return None, f"{type(exc).__name__}: {exc}"[:160]
    return b"".join(chunks)


def _shrink(data: bytes) -> tuple[bytes | None, str]:
    """把超大原图缩成 1920px 的 JPEG；失败返回 ``(None, 原因)``。

    先 ``draft()`` 再 ``thumbnail()``：``draft`` 让 JPEG 解码器直接按 1/2、1/4、
    1/8 出像素，一张 10662×5584 的图不必先展开成 178MB 的位图再缩。只用 Pillow，
    没装就如实返回 —— 不装依赖也能跑，只是拿不到这类超大图。
    """
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 —— Pillow 是可选依赖
        return None, "ImageError: Pillow not installed"
    try:
        with Image.open(io.BytesIO(data)) as img:
            if img.mode not in ("RGB", "L"):
                img = img.convert("RGB")
            drafter = getattr(img, "draft", None)
            if callable(drafter):
                drafter("RGB", (SHRINK_SIDE, SHRINK_SIDE))
            img.thumbnail((SHRINK_SIDE, SHRINK_SIDE))
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=SHRINK_QUALITY, optimize=True)
            shrunk = out.getvalue()
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"[:160]
    if not shrunk:
        return None, "ImageError: empty after shrink"
    return shrunk, ""


def _optimize_photo(data: bytes, ext: str) -> bytes:
    """落盘前统一瘦身：长边 > 1600 或体积 > 150KB 就缩成 JPEG(q80)。

    只返回字节；**失败 / 不划算一律原样返回** —— 压缩是优化，不能把一张
    本来能用的图搞丢。透明 PNG 压平成白底（景点实拍不需要 alpha），所以
    输出扩展名可能从 ``.png`` 变成 ``.jpg``，由调用方重新 ``sniff_ext``。
    """
    if ext not in _PHOTO_RECOMPRESSIBLE:
        return data
    try:
        from PIL import Image, ImageOps
    except Exception:  # noqa: BLE001 —— Pillow 是可选依赖
        return data
    try:
        with Image.open(io.BytesIO(data)) as img:
            img = ImageOps.exif_transpose(img)
            if max(img.size) <= PHOTO_MAX_SIDE and len(data) <= PHOTO_COMPRESS_THRESHOLD:
                return data
            if max(img.size) > PHOTO_MAX_SIDE:
                img.thumbnail((PHOTO_MAX_SIDE, PHOTO_MAX_SIDE))
            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )
            if has_alpha:
                rgba = img.convert("RGBA")
                canvas = Image.new("RGB", rgba.size, (255, 255, 255))
                canvas.paste(rgba, mask=rgba.split()[-1])
                img = canvas
            elif img.mode != "RGB":
                img = img.convert("RGB")
            out = io.BytesIO()
            img.save(
                out,
                format="JPEG",
                quality=PHOTO_QUALITY,
                optimize=True,
                progressive=True,
            )
            result = out.getvalue()
    except Exception:  # noqa: BLE001 —— 解码/编码失败就当没缩
        return data
    return result if result and len(result) < len(data) else data


def localize(
    url: str,
    *,
    session: Any = None,
    timeout: Any = None,
    allow_any: bool = False,
    shrink: bool = False,
    trusted_host: str = "",
) -> tuple[Optional[str], Optional[str]]:
    """下载一张图并返回页面可用的同源路径 ``/assets/spots/xxx.jpg``。

    返回 ``(路径, 错误)``；成功时错误为 ``None``，失败时路径为 ``None``。

    ``allow_any=True`` 给"从网页里抓到的图"用：域名不设白名单，但**必须解析到
    公网地址**（见 ``public_host``）。默认仍是白名单，只有百科/高德两个图床。

    ``shrink=True`` 给"机构官网的正文图"用：允许收到 ``SHRINK_MAX_BYTES``，
    超过 ``MAX_BYTES`` 的缩到 1920px 再存（见 ``_shrink``）。普通网页图不要开 ——
    收一张 20MB 的图只为缩成缩略图，是纯浪费。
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
        #
        # ``trusted_host`` 是"**我们已经打开过这个站点的页面**"的担保。
        # 为什么需要它（2026-11-13 实测）：``www.sztu.edu.cn`` 在这台机器上
        # 解析到 ``10.11.154.80``（校内 DNS / 代理），``public_host`` 一看是
        # 私有地址就把整站图片判死，用户看到的是"找到了但下载失败：host not
        # allowed"。既然同一主机的页面已经能抓，取它的图不构成新的访问面。
        host = (parsed.hostname or "").lower()
        same_site = bool(trusted_host) and host == trusted_host.lower()
        if not (same_site or (allow_any and public_host(host))):
            return None, "ImageError: host not allowed"

    stem = served_name(url)
    cached = _existing(stem)
    if cached is not None:
        # 历史落盘的 GIF 也要拦：只堵下载不堵缓存，旧动图会从这里原样发出去
        # （文件还在磁盘上，命中缓存就不走后面的格式判定）。
        if cached.suffix.lower() == ".gif":
            return None, "ImageError: animated gif is not a photo"
        return f"{PUBLIC_PREFIX}{cached.name}", None

    limit = SHRINK_MAX_BYTES if shrink else MAX_BYTES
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
    if length > limit:
        _close(response)
        return None, f"ImageError: too large ({length} bytes)"

    data = _read_capped(response, limit)
    if isinstance(data, tuple):  # (None, 原因) 形态，说明中途被判超限
        return data
    if not isinstance(data, (bytes, bytearray)) or not data:
        return None, "ImageError: empty body"
    if len(data) > limit:
        return None, f"ImageError: too large ({len(data)} bytes)"

    # **先判原始格式，再决定要不要缩**（2026-11-13）。
    #
    # 顺序反了会漏：GIF 动图超过 ``MAX_BYTES`` 时，``_shrink()`` 会把它按首帧
    # 转成 JPEG，之后的 ``sniff_ext`` 只能看到 ``.jpg`` —— 动图变成"打开时不动"
    # 的静态图，闸形同虚设。识别仍然交给 ``sniff_ext``（保留 ``_MAGIC`` 里的
    # GIF 两行），"不收动图"是**策略**，写在这里而不是识别层，原因才能说清。
    raw_ext = sniff_ext(bytes(data))
    if raw_ext is None:
        return None, "ImageError: not a recognised image"
    if raw_ext == ".gif":
        return None, "ImageError: animated gif is not a photo"

    if len(data) > MAX_BYTES:
        if not shrink:
            return None, f"ImageError: too large ({len(data)} bytes)"
        shrunk, shrink_error = _shrink(bytes(data))
        if shrunk is None:
            return None, f"ImageError: too large ({len(data)} bytes); {shrink_error}"
        data = shrunk

    # 落盘前统一瘦身：原图 2000~4000px / 1~3MB 的压到 1600px / 100~300KB。
    # 文件名仍是 URL 哈希（扩展名按实际内容重判，可能是 .png → .jpg）。
    data = _optimize_photo(bytes(data), sniff_ext(bytes(data)) or raw_ext)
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


# --------------------------------------------------------------------------- #
# 内容指纹（去重用）
# --------------------------------------------------------------------------- #
#
# 三类指纹各管一段，**顺序不能换**（确定性优先、成本递增）：
#
# 1. ``sha1``：文件字节的摘要。字节完全相同才相同 —— 零误判，这是确定性那一层；
# 2. ``ahash``：8×8 灰度均值哈希。挡住"换站重存、重新压缩、缩放、浅水印" ——
#    这些操作只改高频细节，64 位明暗分布几乎不变；
# 3. ``dhash``：9×8 灰度水平梯度哈希。和 aHash 的错误模式不重合（aHash 怕大片
#    同色，dHash 看边缘走向），两个一起判能明显压低"夜景/花海误杀新机位"。
#
# 注意这不是"识图"：认不出裁切后的同一张，也不该认 —— 构图变了就是另一个机位。

#: 指纹缓存：文件路径 -> (sha1, ahash, dhash)。文件名本身是 sha1(地址)，文件不会变。
_FP_CACHE: dict[str, tuple[str, str, str]] = {}
_FP_LOCK = threading.Lock()
_FP_CACHE_MAX = 2000


def _pixels(img: Any) -> list[int]:
    """按行取灰度值。Pillow 12 起 ``getdata`` 被废弃，新接口是
    ``get_flattened_data`` —— 两个都试，别为了一个警告把兼容性押在某个版本上。"""
    getter = getattr(img, "get_flattened_data", None)
    if callable(getter):
        return list(getter())
    return list(img.getdata())


def _bits_to_hex(bits: list[int]) -> str:
    value = 0
    for bit in bits:
        value = (value << 1) | (1 if bit else 0)
    return f"{value:016x}"


def hamming(a: str, b: str) -> int:
    """两个 16 位十六进制指纹的汉明距离；不可比就当"完全不同"（64）。"""
    try:
        return bin(int(str(a), 16) ^ int(str(b), 16)).count("1")
    except (TypeError, ValueError):
        return 64


def fingerprint(path: Any) -> dict[str, str]:
    """算一张**已经落盘**的图的指纹：``{"sha1", "ahash", "dhash"}``。

    为什么强调"已落盘"：落盘前字节还可能被 ``_shrink`` 重编码，拿网络流算会得到
    两个不同的 sha1，同一个存储结果反而判不出重复。

    Pillow 没装或解码失败时只返回 ``sha1``（够挡住"同一文件"），其余为空串 ——
    判重链路降级但不崩，和 ``_shrink`` 的写法一致。读不到文件返回 ``{}``。
    """
    p = Path(path)
    key = str(p)
    with _FP_LOCK:
        cached = _FP_CACHE.get(key)
    if cached:
        return {"sha1": cached[0], "ahash": cached[1], "dhash": cached[2]}

    try:
        data = p.read_bytes()
    except OSError:
        return {}

    digest = hashlib.sha1(data).hexdigest()[:16]
    ahash = ""
    dhash = ""
    try:
        from PIL import Image

        resample = getattr(getattr(Image, "Resampling", Image), "BILINEAR")
        with Image.open(io.BytesIO(data)) as img:
            gray = img.convert("L")
            block = _pixels(gray.resize((8, 8), resample))
            mean = sum(block) / len(block)
            ahash = _bits_to_hex([1 if value >= mean else 0 for value in block])

            wide = _pixels(gray.resize((9, 8), resample))
            rows: list[int] = []
            for y in range(8):
                row = wide[y * 9 : (y + 1) * 9]
                rows.extend(1 if row[x] > row[x + 1] else 0 for x in range(8))
            dhash = _bits_to_hex(rows)
    except Exception:  # noqa: BLE001 —— Pillow 缺失/坏图都只是"少一层判据"
        ahash = ""
        dhash = ""

    with _FP_LOCK:
        if len(_FP_CACHE) >= _FP_CACHE_MAX:
            _FP_CACHE.clear()
        _FP_CACHE[key] = (digest, ahash, dhash)
    return {"sha1": digest, "ahash": ahash, "dhash": dhash}
