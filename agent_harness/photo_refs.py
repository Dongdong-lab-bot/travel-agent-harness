"""最终回答里的本地配图引用校验（防模型编造 ``/assets/spots/`` 地址）。

为什么单独成模块：生成端（``AgentHarness``）与落库端（``app.runs``）都要用
**同一套**「什么是真实本地图」的判断。两边各写一个正则，迟早一边放宽、一边收紧。

这里的“真实”只有一个判据：文件名对应的文件确实落在 ``_images.ASSET_DIR`` 下。
目录不在 import 时固定读取 —— 测试会用 ``monkeypatch`` 把 ``ASSET_DIR`` 指到
``tmp_path``，所以每次调用都从 ``_images.ASSET_DIR`` 现取。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from agent_harness.tools import _images

__all__ = [
    "LOCAL_SPOT_RE",
    "local_photo_exists",
    "local_photo_files",
    "missing_local_photos",
    "strip_invalid_local_photos",
]

#: 与 ``app.runs._IMG_RE`` 同一口径：只认同源 ``/assets/spots/`` 下的文件名。
LOCAL_SPOT_RE = re.compile(r"/assets/spots/([A-Za-z0-9._%-]+)")

#: Markdown 图片：``![alt](/assets/spots/x.jpg "optional title")``。
#: alt 里不接受换行/右方括号；目标是可带尖括号的本地路径。只用于**删除**破图，
#: 不做完整 Markdown 解析，宁可少删一个奇怪写法，也不能误删正常正文。
_MD_IMAGE_RE = re.compile(
    r"!\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)"
)

#: 普通 Markdown 链接（前面不是 ``!``）：把假本地图地址当链接贴出来同样不该留。
_MD_LINK_RE = re.compile(
    r"(?<!!)\[[^\]\n]*\]\(\s*<?([^)\s>]+)>?(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)"
)


def _asset_dir(asset_dir: Any = None) -> Path:
    return Path(asset_dir) if asset_dir is not None else Path(_images.ASSET_DIR)


def _is_safe_name(name: str) -> bool:
    """文件名只允许正则字符集，且不能是当前/上级目录这种特殊名。"""
    return bool(name) and name not in (".", "..") and "/" not in name and "\\" not in name


def local_photo_exists(name: str, asset_dir: Any = None) -> bool:
    """文件名是不是一个真实存在的本地图片文件。"""
    if not _is_safe_name(name):
        return False
    try:
        return (_asset_dir(asset_dir) / name).is_file()
    except OSError:
        return False


def local_photo_files(text: str) -> list[str]:
    """回答正文里引用到的本地图片文件名，去重且保持出现顺序。"""
    return list(dict.fromkeys(LOCAL_SPOT_RE.findall(text or "")))


def missing_local_photos(text: str, asset_dir: Any = None) -> list[str]:
    """正文引用了、但磁盘上不存在的本地图片文件名（去重保序）。"""
    return [
        name
        for name in local_photo_files(text)
        if not local_photo_exists(name, asset_dir=asset_dir)
    ]


def _name_in_target(target: str) -> str:
    match = LOCAL_SPOT_RE.search(target)
    return match.group(1) if match else ""


def strip_invalid_local_photos(
    text: str, asset_dir: Any = None
) -> tuple[str, list[str]]:
    """删除指向不存在本地文件的图片/链接 Markdown，返回 ``(清理后文本, 缺失文件名)``。

    - 图片 ``![alt](/assets/spots/fake.jpg)`` 整段删掉，避免前端渲染成破图卡片；
    - 普通链接指向缺失本地图时保留链接文字，删除目标地址；
    - 最后扫一遍残留的裸地址，保证最终正文里不再出现不存在的
      ``/assets/spots/...``。

    **只在确有缺失文件时改文本**；合法图链一个字都不动。
    """
    original = text or ""
    missing = missing_local_photos(original, asset_dir=asset_dir)
    if not missing:
        return original, []
    missing_set = set(missing)

    def _replace_image(match: re.Match[str]) -> str:
        name = _name_in_target(match.group(1))
        return "" if name in missing_set else match.group(0)

    def _replace_link(match: re.Match[str]) -> str:
        name = _name_in_target(match.group(1))
        if name not in missing_set:
            return match.group(0)
        # 普通链接不是图片，保留它的可见文字比整段消失更自然
        label = match.group(0).split("](", 1)[0]
        return label[1:] if label.startswith("[") else ""

    cleaned = _MD_IMAGE_RE.sub(_replace_image, original)
    cleaned = _MD_LINK_RE.sub(_replace_link, cleaned)
    cleaned = LOCAL_SPOT_RE.sub(
        lambda match: "" if match.group(1) in missing_set else match.group(0),
        cleaned,
    )

    # 删除整行图片后通常会留下多余空行；压到最多一个空行，同时清理行尾空白。
    lines = [line.rstrip() for line in cleaned.splitlines()]
    cleaned = "\n".join(lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, missing
