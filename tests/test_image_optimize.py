"""落盘前图片瘦身（2026-12-15）。

景点原图常是 2000~4000px / 1~3MB，弱网线路上打开带图会话要等十几秒。
``localize()`` 落盘前统一压到长边 1600 / JPEG q80；这里守三件事：
大的确实变小变矮、小的/坏的原样保留、格式扩展名跟着实际内容走。
"""

from __future__ import annotations

import io

from PIL import Image

from agent_harness.tools import _images


class _Resp:
    def __init__(self, content: bytes):
        self.content = content
        self.status_code = 200


class _Session:
    def __init__(self, content: bytes):
        self.content = content

    def get(self, url, params=None, timeout=None, **_kwargs):
        return _Resp(self.content)


def _big_png(size=(2000, 1500), sigma=8) -> bytes:
    """2.9MB 左右的噪声 PNG：超过阈值但仍在 MAX_BYTES(3MB) 以内。"""
    img = Image.effect_noise(size, sigma).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_large_photo_is_shrunk_and_converted_to_jpg(monkeypatch):
    raw = _big_png()
    assert len(raw) > _images.PHOTO_COMPRESS_THRESHOLD
    monkeypatch.setattr(_images, "build_session", lambda: _Session(raw))

    path, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/big")
    assert error is None
    assert path.endswith(".jpg"), "大图应被重编码为 JPEG，扩展名跟着实际内容走"

    saved = (_images.ASSET_DIR / path.rsplit("/", 1)[1]).read_bytes()
    assert len(saved) < len(raw) // 3
    with Image.open(io.BytesIO(saved)) as im:
        assert max(im.size) <= _images.PHOTO_MAX_SIDE
        assert im.mode == "RGB"
    assert _images.sniff_ext(saved) == ".jpg"


def test_small_valid_image_is_kept_as_is(monkeypatch):
    img = Image.new("RGB", (120, 90), (10, 120, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=70)
    raw = buf.getvalue()
    monkeypatch.setattr(_images, "build_session", lambda: _Session(raw))

    path, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/small")
    assert error is None and path.endswith(".jpg")
    saved = (_images.ASSET_DIR / path.rsplit("/", 1)[1]).read_bytes()
    assert saved == raw, "小图不该被重新编码一次"


def test_large_but_low_res_photo_is_still_compressed(monkeypatch):
    """边长没超但文件超过阈值（如高噪点图）也要缩体积。"""
    raw = _big_png(size=(1200, 900), sigma=16)
    assert max(Image.open(io.BytesIO(raw)).size) <= _images.PHOTO_MAX_SIDE
    monkeypatch.setattr(_images, "build_session", lambda: _Session(raw))

    path, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/noisy")
    assert error is None
    saved = (_images.ASSET_DIR / path.rsplit("/", 1)[1]).read_bytes()
    assert len(saved) < len(raw)


def test_corrupt_image_falls_back_to_original_bytes(monkeypatch):
    """魔数对但 PIL 解不开：压缩失败不能把图搞丢，原样落盘。"""
    fake = b"\xff\xd8\xff\xe0" + b"\x00" * 300_000
    monkeypatch.setattr(_images, "build_session", lambda: _Session(fake))

    path, error = _images.localize("https://bkimg.cdn.bcebos.com/pic/broken")
    assert error is None and path.endswith(".jpg")
    saved = (_images.ASSET_DIR / path.rsplit("/", 1)[1]).read_bytes()
    assert saved == fake


def test_transparent_png_is_flattened_onto_white():
    """透明底压白而不是压黑：JPEG 没有 alpha，直接转 RGB 透明区会变黑块。"""
    img = Image.effect_noise((640, 640), 90).convert("RGBA")
    px = img.load()
    for x in range(320, 640):
        for y in range(640):
            px[x, y] = (0, 0, 0, 0)      # 右半边全透明
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    raw = buf.getvalue()
    out = _images._optimize_photo(raw, ".png")
    assert _images.sniff_ext(out) == ".jpg"
    im = Image.open(io.BytesIO(out)).convert("RGB")
    r, g, b = im.getpixel((560, 320))  # 原来透明的区域
    assert min(r, g, b) > 230, (r, g, b)
