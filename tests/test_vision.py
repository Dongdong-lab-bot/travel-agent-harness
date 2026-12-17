"""视觉判定层（方案A）：模型只标注客观属性，规则层决定要不要。

对应 2026-11-11 的三次反馈：

1. 深圳大学图书馆 → 官网那张**校园导览图**被当成"外景"发了；
2. 深圳技术大学人工湖 → 机房照被当成湖发了；
3. 福田区夜景 → 市民中心的**白天**照片被当成夜景发了。

三次都不是"认错地方"，而是**没看画面**。这里的用例全部离线跑：
``_vision.describe`` 在 conftest 里已被换成"未判定"，本文件只测纯函数。
"""

from __future__ import annotations

import pytest

from agent_harness.tools import _vision

PHOTO = {
    "kind": "photo",
    "subject": "landscape",
    "water": "none",
    "water_share": 0.0,
    "time": "day",
    "scene": "outdoor",
    "color": "color",
    "confidence": 0.9,
}


def _tag(**changes):
    return {**PHOTO, **changes}


# ----------------------------------------------------------------------
# 1) 形态闸：地图 / 手绘 / 截图 / 徽标 / 拼图，问什么都不能发
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    ["map", "illustration", "screenshot", "logo", "collage", "film"],
)
def test_nothing_but_a_real_photo_is_ever_sent(kind):
    """这六类**不分需求**，一律不发 —— 它们是"外景图"这件事本身的底线。

    ``film`` 是 2026-11-13 补的：问「雷峰塔 地宫」时网页层补上来一张腾讯视频
    封面，画面是戴八角帽的男演员（古装剧截帧）。它确实是"真实拍摄"，所以旧
    判据给了 ``kind=photo`` 一路放行 —— 但它跟那座塔的地宫毫无关系。
    """
    ok, why = _vision.fits(_tag(kind=kind), {})
    assert ok is False
    assert why


def test_a_real_photo_passes_with_no_specific_demand():
    ok, why = _vision.fits(PHOTO, {})
    assert (ok, why) == (True, "")


def test_a_black_and_white_photo_is_never_sent():
    """黑白/灰度老照片不能当风景图 —— 2026-12-17「福田区」实测里旧档案照被当成实景。"""
    ok, why = _vision.fits(_tag(color="monochrome"), {})
    assert ok is False
    assert "黑白" in why


def test_an_indoor_shot_is_never_sent():
    """室内画面不能当室外景观发 —— 同上，那张旧会议/庆祝现场照必须被拦。"""
    ok, why = _vision.fits(_tag(scene="indoor"), {})
    assert ok is False
    assert "室内" in why


@pytest.mark.parametrize("subject", ["sign", "facility", "object", "people"])
def test_only_landscape_or_architecture_is_sent(subject):
    """配图只要风景或建筑（2026-12-17 用户定）。

    实测事故：莲花山公园给过停车场收费牌（sign）、市民中心给过地铁出入口
    站名牌（facility）、深技大图书馆给过自助还书机（facility）。这些图是
    真实拍摄的彩色室外照，形态/颜色/室内外闸都拦不住，只能按画面主体拦。
    """
    ok, why = _vision.fits(_tag(subject=subject), {})
    assert ok is False
    assert "风景或建筑" in why


@pytest.mark.parametrize("subject", ["landscape", "architecture", "unknown"])
def test_landscape_architecture_or_undecided_passes(subject):
    ok, why = _vision.fits(_tag(subject=subject), {})
    assert (ok, why) == (True, "")


@pytest.mark.parametrize(
    ("field", "value"),
    [("color", "unknown"), ("scene", "unknown"), ("subject", "unknown")],
)
def test_undecided_color_or_scene_still_passes(field, value):
    """没看清颜色/室内外/主体时按"未判定放行"，不能因为模型拿不准就把好图全拦。"""
    ok, why = _vision.fits(_tag(**{field: value}), {})
    assert (ok, why) == (True, "")


def test_undecided_means_pass():
    """模型没答上来（超时/无 Key/抽风）时保持改造前的行为。

    宁可偶尔漏掉一张坏图，也不能因为判定服务抖动让配图功能整体瘫痪。
    """
    ok, why = _vision.fits({}, {"water": "lake", "time": "night"})
    assert (ok, why) == (True, "")


# ----------------------------------------------------------------------
# 2) 需求闸：要湖就得看见水，要夜景就不能是白天
# ----------------------------------------------------------------------


@pytest.mark.parametrize("water", ["none", "unknown"])
def test_asking_for_a_lake_rejects_a_picture_without_water(water):
    ok, why = _vision.fits(_tag(water=water), {"water": "lake"})
    assert ok is False
    assert "水" in why


@pytest.mark.parametrize("water", ["fountain", "pool"])
def test_a_fountain_or_a_pool_is_not_a_lake(water):
    """喷泉/泳池在水面这个维度上"有水"，但它不是湖 —— 这是最容易蒙混的一类。"""
    ok, why = _vision.fits(_tag(water=water, water_share=0.8), {"water": "lake"})
    assert ok is False
    assert "自然水面" in why


@pytest.mark.parametrize("water", ["river", "sea"])
def test_a_river_or_the_sea_does_not_answer_a_question_about_a_lake(water):
    ok, why = _vision.fits(_tag(water=water, water_share=0.8), {"water": "lake"})
    assert ok is False
    assert "不是湖" in why


@pytest.mark.parametrize("water", ["lake", "pond", "reservoir"])
def test_lake_and_pond_both_count(water):
    """高校写的"人工湖"在模型眼里常是 pond —— 卡死 lake 会把正确答案误杀。"""
    ok, _why = _vision.fits(_tag(water=water, water_share=0.6), {"water": "lake"})
    assert ok is True


def test_water_in_the_corner_is_not_a_picture_of_the_lake():
    """拍图书馆、背景带一角湖 —— 问"图书馆"发它是对的，问"湖"就不对。"""
    ok, why = _vision.fits(_tag(water="lake", water_share=0.08), {"water": "lake"})
    assert ok is False
    assert "一角" in why


def test_asking_for_a_night_view_rejects_a_daytime_photo():
    ok, why = _vision.fits(_tag(time="day"), {"time": "night"})
    assert ok is False
    assert "夜景" in why


def test_a_night_photo_passes_a_night_request():
    ok, _why = _vision.fits(_tag(time="night"), {"time": "night"})
    assert ok is True


# ----------------------------------------------------------------------
# 3) 从地名里读出需求（启发式，但边界必须钉死）
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("深圳技术大学人工湖", {"water": "lake"}),
        ("西湖", {"water": "lake"}),
        ("深圳大学池塘", {"water": "lake"}),
        ("福田区夜景", {"time": "night"}),
        ("深圳湾公园", {}),  # 以"园"结尾，不该要求水景
        ("湖南大学", {}),  # 行政区名里的"湖"不能当景物词
        ("湖州", {}),
        ("深圳大学图书馆", {}),
    ],
)
def test_demand_inferred_from_the_name(name, expected):
    assert _vision.demand_from_name(name) == expected


def test_a_river_does_not_demand_a_lake():
    """问"XX河"要的是水面，但不该套"必须是湖"这条更严的档。"""
    assert _vision.demand_from_name("秦淮河") == {"water": "any"}


# ----------------------------------------------------------------------
# 4) 解析模型输出：裹代码块、夹废话、乱填字段
# ----------------------------------------------------------------------


def test_parse_accepts_a_fenced_json_block():
    text = '```json\n{"kind":"map","water":"none","water_share":0,"time":"day"}\n```'
    tags = _vision._parse(text)
    assert tags["kind"] == "map"


def test_parse_digs_json_out_of_a_sentence():
    text = '好的，这是结果：{"kind":"photo","water":"lake","water_share":0.7}'
    tags = _vision._parse(text)
    assert tags["water"] == "lake"
    assert tags["water_share"] == pytest.approx(0.7)


@pytest.mark.parametrize(
    ("raw", "field", "expected"),
    [
        ({"kind": "水彩画"}, "kind", "unknown"),
        ({"subject": "food"}, "subject", "unknown"),
        ({"water": "ocean"}, "water", "unknown"),
        ({"time": "dusk"}, "time", "unknown"),
        ({"scene": "somewhere"}, "scene", "unknown"),
        ({"color": "sepia"}, "color", "unknown"),
        ({"confidence": "高"}, "confidence", 0.0),
        ({"water_share": 3}, "water_share", 1.0),  # 越界夹到 0~1
    ],
)
def test_parse_never_trusts_an_unknown_value(raw, field, expected):
    """模型回了个没见过的词 → 归 unknown（放行），而不是拿它去判否。"""
    import json

    tags = _vision._parse(json.dumps(raw))
    assert tags[field] == expected


def test_parse_survives_garbage():
    assert _vision._parse("抱歉，我无法判断这张图片。") == {}
    assert _vision._parse("") == {}
    assert _vision._parse("[1,2,3]") == {}
