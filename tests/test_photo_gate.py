"""配图闸门：origin → sha1/文件名 → 感知哈希，三层各管一段。

这里守的是"同一张图不要在短时间内重复出现"，口径有三条别改：
    1. 用户**真的看到**才算看过（工具返回 ≠ 看到），这条由 photo_shown 与
       app/runs.py 的落库点保证；
    2. 只有一张时不出现箭头，多张时首/末张各少一个 —— 那是前端的事；
    3. 阈值宁漏勿杀：漏了只是多给一张，误杀就是"这地方永远只有一张图"。
"""

from __future__ import annotations

import shutil

import pytest

from agent_harness import photo_gate, photo_shown
from agent_harness.tools import _images

Image = pytest.importorskip("PIL.Image")
ImageDraw = pytest.importorskip("PIL.ImageDraw")


@pytest.fixture(autouse=True)
def clean_state():
    photo_shown.reset()
    with _images._FP_LOCK:
        _images._FP_CACHE.clear()
    yield
    photo_shown.reset()
    with _images._FP_LOCK:
        _images._FP_CACHE.clear()


@pytest.fixture
def assets(tmp_path, monkeypatch):
    """图片目录换到临时目录：判重靠**本地文件**，不能拿真库里的图当输入。"""
    monkeypatch.setattr(_images, "ASSET_DIR", tmp_path)
    return tmp_path


def _draw(path, *, quality=92, shift=0, fill=(40, 120, 200)):
    img = Image.new("RGB", (160, 120), fill)
    brush = ImageDraw.Draw(img)
    brush.rectangle([10 + shift, 10, 90 + shift, 88], fill=(250, 240, 190))
    brush.ellipse([70 + shift, 40, 138 + shift, 104], fill=(25, 35, 55))
    img.save(path, "JPEG", quality=quality)
    return path


def _photo(name, origin):
    return {"url": f"/assets/spots/{name}", "origin": origin, "caption": "测试"}


# --------------------------------------------------------------------------- #
# 指纹本身
# --------------------------------------------------------------------------- #


def test_fingerprint_has_all_three_layers(assets):
    path = _draw(assets / "a.jpg")
    fp = _images.fingerprint(path)
    assert len(fp["sha1"]) == 16
    assert len(fp["ahash"]) == 16
    assert len(fp["dhash"]) == 16
    # 同一个文件算两次必须一致（缓存 + 确定性）
    assert _images.fingerprint(path) == fp


def test_same_pixels_different_bytes_are_close(assets):
    """换站重压：字节变了、画面没变 —— sha1 一定不同，感知哈希一定很近。"""
    a = _draw(assets / "a.jpg", quality=95)
    b = _draw(assets / "b.jpg", quality=40)
    fa, fb = _images.fingerprint(a), _images.fingerprint(b)
    assert fa["sha1"] != fb["sha1"]
    assert _images.hamming(fa["ahash"], fb["ahash"]) <= photo_gate.AHASH_MAX
    assert _images.hamming(fa["dhash"], fb["dhash"]) <= photo_gate.DHASH_MAX


def test_different_scene_stays_far(assets):
    a = _draw(assets / "a.jpg")
    b = _draw(assets / "b.jpg", shift=30, fill=(200, 60, 40))
    fa, fb = _images.fingerprint(a), _images.fingerprint(b)
    assert _images.hamming(fa["ahash"], fb["ahash"]) > photo_gate.AHASH_MAX


# --------------------------------------------------------------------------- #
# 三层拦截
# --------------------------------------------------------------------------- #


def test_first_photo_passes(assets):
    _draw(assets / "a.jpg")
    photo_shown.begin([])
    keep, why = photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=0)
    assert keep is True and why == ""


def test_second_time_same_origin_is_blocked(assets):
    _draw(assets / "a.jpg")
    photo_shown.begin([])
    photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=0)
    keep, why = photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=0)
    assert keep is False
    assert why == "origin"


def test_byte_identical_copy_with_new_url_is_blocked_by_sha1(assets):
    """同一份文件挂两个地址 → 文件名不同、origin 不同，只有 sha1 认得出。"""
    src = _draw(assets / "a.jpg")
    shutil.copyfile(src, assets / "copy.jpg")

    photo_shown.begin([])
    assert photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=0)[0] is True
    keep, why = photo_gate.check(_photo("copy.jpg", "https://y/copy.jpg"), grace=0)
    assert keep is False
    assert why in ("sha1", "phash:0")


def test_recompressed_copy_is_blocked_by_phash(assets):
    _draw(assets / "a.jpg", quality=95)
    _draw(assets / "repack.jpg", quality=40)

    photo_shown.begin([])
    assert photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=0)[0] is True
    keep, why = photo_gate.check(_photo("repack.jpg", "https://z/repack.jpg"), grace=0)
    assert keep is False
    assert why.startswith("phash:")


def test_new_angle_is_not_blocked(assets):
    """同景点不同机位是**该给**的新图，不是重复。"""
    _draw(assets / "a.jpg")
    _draw(assets / "b.jpg", shift=35, fill=(210, 70, 50))

    photo_shown.begin([])
    assert photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=0)[0] is True
    assert photo_gate.check(_photo("b.jpg", "https://y/b.jpg"), grace=0)[0] is True


def test_allow_reuse_keeps_it_but_says_it_is_old(assets):
    """用户明确"再看一次"时不能丢，但要说清"还是这张"。

    这里的"看过"必须来自 **DB 种入**（真跨轮），不能用同一轮的 ``mark`` 冒充 ——
    同一轮工具刚取回来的图不算看过，见 ``test_same_turn_mark_is_not_seen``。
    """
    path = _draw(assets / "a.jpg")
    fp = _images.fingerprint(path)
    photo_shown.begin(
        [],
        extra=[
            {
                "file": "a.jpg",
                "origin": "https://x/a.jpg",
                "sha1": fp["sha1"],
                "ahash": fp["ahash"],
                "dhash": fp["dhash"],
            }
        ],
    )

    keep, why = photo_gate.check(
        _photo("a.jpg", "https://x/a.jpg"), allow_reuse=True, grace=0
    )
    assert keep is True and why


def test_same_turn_mark_is_not_seen_even_after_the_grace(assets):
    """**本轮自己取回来**的图，过了宽限期也不算"用户看过"。

    2026-11-29 实测：用户要"更多校园风景"，链路下载 + 视觉识别三张一共超过
    15 秒，外层再过闸时被内层 ``mark`` 写下的 origin 判成"看过"，标了 reused，
    模型于是对用户说"前面三张是之前给你看过的" —— 那三张用户一次都没见过。

    去重照旧（同轮不重复取同一张），但理由必须是空：``reused`` 只能用来描述
    "用户看过的那张"，不能用来描述"这条链路刚取回来的那张"。
    """
    _draw(assets / "a.jpg")
    photo_shown.begin([])
    assert photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=15.0) == (
        True,
        "",
    )

    # 把本轮记下的时间戳往前拨 20 秒（模拟下载 + 视觉识别超过宽限）
    store = photo_shown._STATE.get()
    for key in list(store.origins):
        store.origins[key] -= 20
    store.fps = [(a, d, t - 20) for a, d, t in store.fps]
    for key in list(store.claimed):
        store.claimed[key] -= 20

    keep, why = photo_gate.check(
        _photo("a.jpg", "https://x/a.jpg"), allow_reuse=True, grace=15.0
    )
    assert keep is True
    assert why == "", "本轮取回来的不是旧图，不能给调用方一个 reused 理由"


def test_allow_own_keeps_same_turn_pictures_at_the_final_gate(assets):
    """最终闸门放行本轮自己取回的图，历史看过的仍拦。

    2026-12-17 实测：单点要 10 张，4 张高德图下载+视觉超过 15 秒，内层已经
    mark 过，最终 ``spot_photos`` 的闸门把它们误判成"刚给过"整批丢掉（10→6）。
    """
    _draw(assets / "a.jpg")
    photo_shown.begin([])
    assert photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=15.0) == (
        True,
        "",
    )
    store = photo_shown._STATE.get()
    for key in list(store.origins):
        store.origins[key] -= 20
    store.fps = [(a, d, t - 20) for a, d, t in store.fps]
    for key in list(store.claimed):
        store.claimed[key] -= 20

    # 普通闸门仍会把"超过宽限的同一张"判成已给过（历史保护不变）
    assert photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=15.0)[0] is False
    # allow_own=True 才放行本轮自己的图
    assert photo_gate.check(
        _photo("a.jpg", "https://x/a.jpg"), allow_own=True, grace=15.0
    ) == (True, "")


def test_real_history_survives_the_same_grace(assets):
    """对照组：**跨轮**看过的图，过了宽限期照样判得出（不是把闸门整体关掉）。"""
    path = _draw(assets / "a.jpg")
    fp = _images.fingerprint(path)
    photo_shown.begin(
        [],
        extra=[
            {
                "file": "a.jpg",
                "origin": "https://x/a.jpg",
                "sha1": fp["sha1"],
                "ahash": fp["ahash"],
                "dhash": fp["dhash"],
            }
        ],
    )
    keep, why = photo_gate.check(
        _photo("a.jpg", "https://x/a.jpg"), allow_reuse=True, grace=15.0
    )
    assert keep is True and why == "origin"


def test_db_seed_blocks_even_without_history(assets):
    """换会话：正文历史里什么都没有，靠 ``shown_photos`` 的种子照样拦得住。"""
    path = _draw(assets / "a.jpg")
    fp = _images.fingerprint(path)

    photo_shown.begin(
        [],
        extra=[
            {
                "file": "old-name.jpg",
                "origin": "https://old/addr.jpg",
                "sha1": fp["sha1"],
                "ahash": fp["ahash"],
                "dhash": fp["dhash"],
            }
        ],
    )
    keep, why = photo_gate.check(_photo("a.jpg", "https://x/a.jpg"), grace=0)
    assert keep is False
    assert why in ("sha1", "phash:0")


def test_grace_window_protects_the_same_turn(assets):
    """同一轮里先 poi_info 再 spot_photos：刚记的那张不能算"已经给过"。"""
    _draw(assets / "a.jpg")
    photo_shown.begin([])
    photo_gate.check(_photo("a.jpg", "https://x/a.jpg"))
    keep, _why = photo_gate.check(_photo("a.jpg", "https://x/a.jpg"))
    assert keep is True


# --------------------------------------------------------------------------- #
# 接线：所有出图路径都必须过闸
# --------------------------------------------------------------------------- #


def test_webimg_collector_goes_through_the_gate(monkeypatch):
    from agent_harness.tools import _webimg

    seen: list[str] = []

    def _check(photo, **_kw):
        seen.append(str(photo.get("url")))
        return True, ""

    monkeypatch.setattr(_webimg.photo_gate, "check", _check)
    monkeypatch.setattr(
        _webimg,
        "_photo_from_url",
        lambda *a, **k: ({"url": "/assets/spots/x.jpg", "origin": "https://a/x.jpg"}, ""),
    )
    photos = _webimg._photos_from_many(
        [{"src": "https://a/x.jpg"}], "X", "https://page", None, 1
    )
    assert photos and seen == ["/assets/spots/x.jpg"]


def test_spot_photos_delivery_goes_through_the_gate(monkeypatch):
    from agent_harness.tools import travel

    photo = {"url": "/assets/spots/x.jpg", "origin": "https://a/x.jpg", "caption": "X"}
    monkeypatch.setattr(
        travel, "_spot_photos_ex", lambda *a, **k: ([dict(photo)], "", None)
    )
    calls: list[int] = []
    real_check = travel.photo_gate.check

    def _check(p, **kw):
        calls.append(1)
        return real_check(p, **kw)

    monkeypatch.setattr(travel.photo_gate, "check", _check)
    payload = travel.spot_photos("X", "深圳")
    assert calls, "spot_photos 交付前必须过闸"
    assert payload  # 返回 JSON 字符串
