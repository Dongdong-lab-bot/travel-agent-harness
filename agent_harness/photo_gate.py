"""配图的**唯一闸门**：所有出图路径都从这里过。

为什么要有这么一个模块
----------------------
改之前，"这张图是不是刚给过"的检查只写在两个地方（``poi_info`` 与
``spot_photos`` 交付前），而真正的候选来自六七条路径：图搜、专题页、官网、
高德实拍、区域图集…… 它们各自只靠一个 ``skip`` 集合剪枝，而 ``skip`` 在跨轮
时基本是空的（Web 端恢复历史只存 user/assistant 文本，工具消息不在里面）。
于是同一张图能从没设检查的那条路重新流进来，用户看到的就是"市民中心又来了"。

判断分三层，顺序不能换 —— **确定性优先、成本递增**：

1. ``origin``：原图地址。下载**之前**就能判，省掉无用的等待；
2. ``sha1`` / 文件名：落盘后的字节摘要。字节相同才相同，零误判；
3. ``ahash`` + ``dhash``：8×8 灰度指纹。挡"换站重压、缩放、浅水印"这类
   字节变了但画面没变的重复。两道都过才算同图，压低夜景误杀。

三条都拦不住的是裁切、加白边、拼图 —— 那是这套方案的**能力边界**，不要为了
"多拦一点"把阈值调高，误杀新机位的代价比多给一张大得多。
"""

from __future__ import annotations

from typing import Any

from agent_harness import photo_shown
from agent_harness.tools import _images

__all__ = ["AHASH_MAX", "DHASH_MAX", "check", "fingerprint_of", "asset_name"]

#: 感知哈希阈值（64 位里的汉明距离）。经验值，用 ``scripts/calibrate_phash.py``
#: 在本地图库上标定后再定；改这里之前先看那个脚本的输出。
AHASH_MAX = 6
DHASH_MAX = 8


def asset_name(photo: dict[str, Any]) -> str:
    """``/assets/spots/x.jpg`` → ``x.jpg``；不是本地图返回空串。"""
    url = str(photo.get("url") or "")
    if not url.startswith(_images.PUBLIC_PREFIX):
        return ""
    return url.rsplit("/", 1)[-1]


def fingerprint_of(photo: dict[str, Any]) -> dict[str, str]:
    """这张本地图的指纹；不是本地图或读不到就返回 ``{}``。

    只对**已经落盘**的图有效：``_shrink`` 会在落盘前重编码，拿网络流算会得到
    两个不同的 sha1。
    """
    name = asset_name(photo)
    if not name:
        return {}
    return _images.fingerprint(_images.ASSET_DIR / name)


def check(
    photo: dict[str, Any],
    *,
    allow_reuse: bool = False,
    allow_own: bool = False,
    grace: float = 15.0,
) -> tuple[bool, str]:
    """过闸：``(是否放行, 原因)``。

    原因取值：``""``（新图）、``"origin"``、``"sha1"``、``"file"``、
    ``"phash:<距离>"``。调用方拿原因写 ``notes`` / 打 ``reused`` 标记。

    ``allow_reuse=True`` 只用于"用户明确要再看一次"：仍然算出原因（好让模型
    如实说"还是前面那张"），但**放行**，不丢。

    ``allow_own=True`` 给"这一轮刚取回、准备交付"的最终闸门：``own`` 是
    本轮链路自己下载的图，超过宽限期后内层已经 ``mark`` 过，若按普通规则
    会被误判成"刚给过"（2026-12-17 实测：10 张多图里 4 张高德图下载+视觉
    超过 15 秒，在 ``spot_photos`` 最终闸门被整批丢掉）。它只放行 ``own``，
    历史真看过的图照拦。

    无论放行与否都会 ``mark``：这一轮工具已经返回过它，同一轮里另一条路径
    不该再下载、再判定第二遍。
    """
    if not isinstance(photo, dict):
        return False, "invalid"

    origin = str(photo.get("origin") or "")
    name = asset_name(photo)
    fp = fingerprint_of(photo)
    sha1 = str(fp.get("sha1") or "")
    key = f"sha1:{sha1}" if sha1 else ""

    reason = ""
    if origin and photo_shown.origin_seen(origin, min_age=grace):
        reason = "origin"
    elif key and photo_shown.seen([key], grace):
        reason = "sha1"
    elif name and photo_shown.seen(photo_shown.tokens("", name), grace):
        reason = "file"
    elif fp:
        close, distance = photo_shown.near(
            fp.get("ahash") or "",
            fp.get("dhash") or "",
            ahash_max=AHASH_MAX,
            dhash_max=DHASH_MAX,
            min_age=grace,
        )
        if close:
            reason = f"phash:{distance}"

    # is_own 必须在 mark 之前算：mark 会把这张写进 own_*，先写再判就恒为真了。
    own = bool(reason) and photo_shown.is_own(origin, fp)

    photo_shown.mark(key, origin, name, fp or None)
    if reason and own and allow_own:
        # 本轮自己刚取回的图，不被内层 mark 误伤；理由仍为空（不是"旧图"）。
        return True, ""
    if reason and not allow_reuse:
        return False, reason
    if own:
        # 命中的是本轮自己刚取回来的那张：去重照旧（不重复下载），但它**不是**
        # 用户看过的东西，不能给调用方一个"旧图"的理由。
        return True, ""
    return True, reason
