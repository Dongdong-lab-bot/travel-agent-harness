"""视觉属性标注 —— 让多模态模型只回答"这张图长什么样"，不回答"这是不是那个地方"。

**为什么要有这一层（2026-11-11）**

整条配图链此前只有一种判据：**"是不是这个地点"**（词条名、POI 名、域名）。
从来没有一条判据在问**"这是不是一张该发出去的照片"**。于是：

- 深圳大学图书馆 → 官网那张**校园手绘导览图**被当成"图书馆外景"发了出去；
- 福田夜景 → 市民中心的**白天大晴天**照片被当成"夜景"发了出去。

这两次都不是"认错了地方"（地点完全正确），而是**根本没看画面**。

**为什么只问客观属性，不问"这是不是它"**

模型没去过那个湖。直接问"这是深圳技术大学的人工湖吗"，它会顺着话头说"是的"
（顺从偏差，sycophancy），而且越具体的专有名词越敢编。但问它"这张图里有没有
水面、是白天还是夜晚、是实景照片还是平面图"，这是**像素级事实**，它答得比人稳。

所以本模块的产出是**标签**，不是结论。要不要这张图，由 ``fits()`` 拿着需求去比对。

**边界**

- 永不抛异常：拿不到标签就返回 ``{}``，调用方按"未判定"处理（放行，不改变旧行为）；
- 永不阻塞：超时、无 Key、模型抽风，一律当作未判定；
- 结果按**图片内容**哈希缓存，同一张图换域名再来也是零成本。
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Iterable

import requests

from agent_harness.tools import _images

__all__ = [
    "MIN_WATER_SHARE",
    "clear_cache",
    "demand_from_name",
    "describe",
    "describe_many",
    "fits",
    "strip_demand_words",
]

#: 送模型前把图缩到这个长边。判"实拍还是地图"不需要高清：512px 已经能看清
#: 有没有水面、是不是平面图，而一张图最多只占 384 tokens。
MAX_SIDE = 512

#: 单次判定超时。超过就当"未判定"放行 —— 配图是附加信息，不能拖垮主流程。
TIMEOUT = 12.0

#: 水面积占画面的下限。低于这个值说明水只是背景一角（拍图书馆顺带带到湖），
#: 不能当"这个湖的照片"用。0.2 是肉眼"一眼能看出是水景"的经验阈值。
MIN_WATER_SHARE = 0.2

#: 这些类型**不是实景照片**，一律不能当配图发出去。
#:
#: ``collage`` 是 2026-11-11 新增的：官网正文里"多张照片拼成一条长图"很常见
#: （实测深圳技术大学招生网那张 1170×2532），它既不是单张实景，也不该冒充某一张。
#:
#: ``film`` 是 2026-11-13 新增的：问「雷峰塔 地宫」时，网页层补上来一张腾讯视频
#: 封面 —— 画面是戴八角帽、拿道具的男演员，一处古装剧截帧。它满足"真实拍摄"
#: （所以被判成 photo），但和地宫毫无关系。景区名 + 视频站 = 影视剧画面，
#: 这是二级 point（景点内点位）最容易踩的坑。
REJECT_KINDS = frozenset(
    {"map", "illustration", "screenshot", "logo", "collage", "film"}
)

_KIND_CN = {
    "map": "地图/平面图",
    "illustration": "示意图/手绘",
    "screenshot": "截图",
    "logo": "徽标",
    "collage": "多图拼接",
    "film": "影视剧画面/视频封面",
}

_OK_KINDS = frozenset({"photo", "unknown"})
#: 配图只要**风景/建筑**（2026-12-17 用户定：莲花山公园发过停车场收费牌、市民中心
#: 发过地铁出入口站名牌、深技大图书馆发过自助还书机）。标牌、设施特写、物品、
#: 人物都不算风景建筑 —— 即使它们是真实拍摄的彩色室外照。
_OK_SUBJECTS = frozenset({"landscape", "architecture", "unknown"})
_SUBJECT_CN = {
    "sign": "标牌/文字牌",
    "facility": "交通设施/设备特写",
    "object": "物品特写",
    "people": "人物画面",
}
_OK_WATERS = frozenset({"lake", "pond", "river", "sea", "reservoir", "wetland"})
_DEAD_WATERS = frozenset({"fountain", "pool"})
_ALL_WATERS = _OK_WATERS | _DEAD_WATERS | {"none", "unknown"}

#: 名字以这些词结尾 → 用户要的是"一片水面"的照片。
#:
#: 用 ``endswith`` 而不是 ``in`` 是有讲究的：``湖南大学`` / ``湖州`` 里也有"湖"，
#: 但它们是行政区名，按 ``in`` 判会把整所学校的照片都要求成水景。
_WATER_SUFFIXES = ("湖", "湖景", "水景", "池塘", "池", "水库", "河", "海滩", "海滨")

#: 名字里出现这些词 → 用户要的是夜景。这里用 ``in`` 是对的：
#: "福田区夜景""深圳夜景""外滩夜景"都是把主题词嵌在名字里。
_NIGHT_WORDS = ("夜景", "夜色", "夜游", "灯光秀", "亮灯")


def strip_demand_words(name: str) -> str:
    """把"需求词"从地名里剥掉，只留**主体**。

    ``深圳福田区夜景`` 要去搜的是"深圳福田区"，需求是"夜景"。整串丢进搜索
    只会零结果 —— 现实中没人给图片起名叫"福田区夜景"，图片标题写的是
    "福田CBD夜色""市民中心灯光"。

    只剥夜相关的词：``湖`` 不能剥（"西湖"剥完就没了），那是主体的一部分。
    """
    text = (name or "").strip()
    for word in _NIGHT_WORDS:
        text = text.replace(word, "")
    return text.strip(" 的·-—")

_SYSTEM = (
    "你是图片属性标注器。只描述**画面里客观存在的东西**，不做审美评价、"
    "不猜地点、不猜用途。严格按给定字段输出 JSON，不要解释。"
)

_ASK = """标注这张图的客观属性，只输出这个 JSON：
{
  "kind": "photo|film|map|illustration|screenshot|logo|collage",
  "subject": "landscape|architecture|sign|facility|object|people|unknown",
  "water": "lake|river|sea|pond|reservoir|wetland|fountain|pool|none",
  "water_share": 0.0,
  "time": "day|night|unknown",
  "scene": "outdoor|indoor|unknown",
  "color": "color|monochrome|unknown",
  "confidence": 0.0
}

判定标准：
- kind:
  photo=真实拍摄的照片（含手机随手拍、游客照）；
  film=影视剧/电影/综艺/短视频的画面或视频封面（有演员表演、剧情化打光、
      台词字幕、台标、播放按钮、进度条）；
  map=地图/平面图/导览图/路线图（有图例、比例尺、大量文字标注、俯视示意）；
  illustration=手绘、插画、卡通/动漫、渲染图、3D 效果图、绘画；
  screenshot=屏幕截图（含浏览器、聊天、PPT 界面）；
  logo=徽标、印章、纯图形标志；
  collage=多张照片上下/左右拼接成一张长图。
- subject: 这张图的**画面主体**是什么（只看主体，不要因为背景有天空/建筑就选景观）：
  landscape=自然或城市景观为主：山水、湖海、绿地、公园、广场全景、街景远景、
      天际线、夜景灯光；
  architecture=建筑/构筑物外观为主：楼宇、场馆、塔、桥、寺庙、牌坊、校园建筑
      的整体外立面/外形；
  sign=标牌/指示牌/收费牌/价目表/公告牌/招牌/站名牌/文字展板/海报，画面由
      文字和标志主导（常见于停车场收费标准牌、园区导览牌、通知公告）；
  facility=交通设施或设备设施特写：地铁/车站出入口（带站名牌、闸机、通道）、
      站台、自助售票机、自助还书机、取款机、停车场道闸、电梯、办事大厅门脸等；
  object=物品、美食、商品、展品、车辆特写；
  people=人物或人群为主；
  unknown=看不出主体。
  注意：地铁站出入口、门口挂着大字的办事大厅/服务中心门脸、自动机器，都算
  facility 或 sign，不算 architecture / landscape。
- water: 画面里的水面类型；完全没有水就填 none；看不出填 unknown。
  lake=湖泊，pond=池塘/小水塘，reservoir=水库，wetland=湿地，
  river=河流/河道，sea=海/海湾，fountain=喷泉，pool=游泳池。
- water_share: 水面大约占画面面积的比例，0 到 1 的小数。
- time: day=白天，night=夜晚（需要看到灯光、夜色、暗背景），否则 unknown。
- scene: outdoor=室外（能看到天空/建筑外立面/街景），indoor=室内，否则 unknown。
- color: color=彩色照片（画面有明显彩色）；monochrome=黑白/灰度/单色照片
  （老照片、黑白档案照，画面没有彩色信息）；看不出填 unknown。
- confidence: 你对以上判断的把握，0 到 1。
"""

_LOCK = threading.Lock()
_CACHE: dict[str, dict[str, Any]] = {}
_CACHE_MAX = 512

#: 判据版本。**改了 ``_ASK`` 的字段或口径就必须改它** —— 缓存的键是图片内容，
#: 不带版本时，同一张图会一直返回按老口径打的标签：新增 ``film`` 之后那张
#: 影视剧封面仍然会命中旧的 ``kind=photo``，等于判据白改。
_TAGGER_VERSION = b"2026-12-17-subject-landscape-building"

_CRED: tuple[str, str] | None | bool = False  # False = 还没读过


def clear_cache() -> None:
    """清空判定缓存。测试用，也让"换阈值重跑"不必重启进程。"""
    with _LOCK:
        _CACHE.clear()


def _credentials() -> tuple[str, str] | None:
    """取 (api_key, chat_url)。缺 Key 时返回 None —— 调用方按"未判定"处理。

    结果缓存到模块变量：``Config.from_env`` 每次都读一遍 ``.env``，而一次配图
    查询可能判定十几张图，没必要反复读盘。
    """
    global _CRED
    if _CRED is not False:
        return _CRED  # type: ignore[return-value]
    try:
        from agent_harness.config import Config

        cfg = Config.from_env()
        _CRED = (cfg.api_key, cfg.chat_url())
    except Exception:  # noqa: BLE001 —— 缺 Key / 读不到 .env 都只是"没这项能力"
        _CRED = None
    return _CRED  # type: ignore[return-value]


def _resolve(local: str) -> Path | None:
    """把同源路径 ``/assets/spots/xxx.jpg`` 变回磁盘路径。

    只接受单层文件名：一旦出现 ``..`` 或子目录就直接放弃 —— 这个函数会被
    工具层用"图里读出来的路径"调用，不该成为读任意文件的通道。
    """
    name = Path(str(local or "").replace("\\", "/")).name
    if not name or name in (".", ".."):
        return None
    path = _images.ASSET_DIR / name
    try:
        return path if path.is_file() else None
    except OSError:
        return None


def _encode(data: bytes) -> str:
    """缩到 ``MAX_SIDE`` 再转 base64 data URL。

    没装 Pillow（可选依赖）时退回原图 —— 大一点、慢一点，但判定照样能做，
    不能因为少一个可选包就把整条视觉能力废掉。
    """
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img = img.convert("RGB")
            img.thumbnail((MAX_SIDE, MAX_SIDE))
            buf = io.BytesIO()
            img.save(buf, format="JPEG", quality=82)
            data = buf.getvalue()
    except Exception:  # noqa: BLE001 —— 缩放失败就用原图
        pass
    return base64.b64encode(data).decode("ascii")


def _parse(text: str) -> dict[str, Any]:
    """从模型输出里抠出 JSON 并做字段白名单校验。

    模型偶尔会裹一层 ```json` 或加一句解释，所以不直接 ``json.loads``。
    非法取值一律归 ``unknown``：宁可"没判定"（放行），也不要因为模型
    回了个没见过的词就把好图拦掉。
    """
    raw = (text or "").strip()
    if not raw:
        return {}
    if "```" in raw:
        parts = raw.split("```")
        for part in parts:
            candidate = part.strip()
            if candidate.startswith("{"):
                raw = candidate
                break
            if candidate.lower().startswith("json"):
                raw = candidate[4:].strip()
                break
    if not raw.startswith("{"):
        match = re.search(r"\{.*\}", raw, re.S)
        if not match:
            return {}
        raw = match.group(0)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}

    kind = str(data.get("kind") or "").strip().lower()
    subject = str(data.get("subject") or "").strip().lower()
    water = str(data.get("water") or "").strip().lower()
    when = str(data.get("time") or "").strip().lower()
    scene = str(data.get("scene") or "").strip().lower()
    color = str(data.get("color") or "").strip().lower()

    def _share(value: Any) -> float:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(1.0, num))

    def _conf(value: Any) -> float:
        try:
            return max(0.0, min(1.0, float(value)))
        except (TypeError, ValueError):
            return 0.0

    return {
        "kind": kind if kind in _OK_KINDS | REJECT_KINDS else "unknown",
        "subject": (
            subject
            if subject in _OK_SUBJECTS | set(_SUBJECT_CN)
            else "unknown"
        ),
        "water": water if water in _ALL_WATERS else "unknown",
        "water_share": _share(data.get("water_share")),
        "time": when if when in {"day", "night"} else "unknown",
        "scene": scene if scene in {"outdoor", "indoor"} else "unknown",
        "color": color if color in {"color", "monochrome"} else "unknown",
        "confidence": _conf(data.get("confidence")),
    }


def _ask(data: bytes) -> dict[str, Any]:
    """发一次带图的请求。任何异常都折回 ``{}``。"""
    cred = _credentials()
    if not cred:
        return {}
    api_key, url = cred
    payload = {
        "model": _credentials_model(),
        "temperature": 0,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": _SYSTEM},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": _ASK},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{_encode(data)}"},
                    },
                ],
            },
        ],
    }
    try:
        response = requests.post(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=TIMEOUT,
        )
    except Exception:  # noqa: BLE001 —— 网络/超时都当"没判定"
        return {}
    if getattr(response, "status_code", 500) >= 400:
        return {}
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except Exception:  # noqa: BLE001
        return {}
    return _parse(content)


_MODEL_CACHE: str = ""


def _credentials_model() -> str:
    """判定用的模型名，跟主对话保持一致（用户可能配了自己的模型）。"""
    global _MODEL_CACHE
    if _MODEL_CACHE:
        return _MODEL_CACHE
    try:
        from agent_harness.config import Config

        _MODEL_CACHE = Config.from_env().model
    except Exception:  # noqa: BLE001
        _MODEL_CACHE = "deepseek-v4-flash"
    return _MODEL_CACHE


def describe(local: str) -> dict[str, Any]:
    """给一张**已下载到本地**的图打标签；拿不到就返回 ``{}``。

    ``local`` 是同源路径（``/assets/spots/xxx.jpg``），不是外链 —— 判定必须
    发生在下载之后，因为要先有像素才能问。
    """
    path = _resolve(local)
    if path is None:
        return {}
    try:
        data = path.read_bytes()
    except OSError:
        return {}
    if not data:
        return {}
    key = hashlib.sha1(data + _TAGGER_VERSION).hexdigest()
    with _LOCK:
        cached = _CACHE.get(key)
    if cached is not None:
        return dict(cached)
    tags = _ask(data)
    if tags:
        with _LOCK:
            if len(_CACHE) >= _CACHE_MAX:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = dict(tags)
    return tags


def describe_many(locals_: Iterable[str], workers: int = 2) -> list[dict[str, Any]]:
    """并发标注多张图（顺序与入参一致）。

    为什么要并发：一次配图查询里一个页面就有 4~6 张候选，串行判定是
    4~6 秒乘以每次调用，用户看到的就是"卡住了"。2 路并发把它压到 3 秒左右，
    同时把同时在途的图片字节与多模态请求减半（2 GiB 线上容器保命）。
    失败的项返回 ``{}``，不影响其他项。
    """
    items = list(locals_)
    if not items:
        return []
    if len(items) == 1:
        return [describe(items[0])]
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(items)))) as pool:
        return list(pool.map(describe, items))


def demand_from_name(name: str) -> dict[str, Any]:
    """从地名里读出"用户到底想要什么样的图"。

    这是**启发式**，不是理解：问"深圳技术大学人工湖"，名字已经把答案写在脸上了；
    但它不认识"想拍水天一色"这种自由表达 —— 那种要等 ``theme`` 参数（后续）。
    """
    text = (name or "").strip()
    demand: dict[str, Any] = {}
    if text.endswith(_WATER_SUFFIXES):
        demand["water"] = "lake" if text.endswith(("湖", "湖景", "池塘", "池")) else "any"
    if any(word in text for word in _NIGHT_WORDS):
        demand["time"] = "night"
    return demand


def fits(tags: dict[str, Any], demand: dict[str, Any] | None = None) -> tuple[bool, str]:
    """这张图**能不能当配图发**：``(通过与否, 不通过的原因)``。

    分三层，从严到宽：

    1. **形态**（永远查）：地图、手绘、截图、徽标、拼图 —— 一律不是"实景照片"。
       这一层不看需求，问什么都不能发，所以它管的是"外景图"这件事本身。
       同时要求是**彩色照片、室外视角**（2026-12-17 用户定）：黑白/灰度老照片
       和室内画面（如旧档案照里的人群）不能当风景图发；``outdoor``/``color``
       没看清（``unknown``）时仍放行，保持"未判定不误杀"的老规矩。
    2. **需求**（有要求才查）：要湖就得看见水，要夜景就不能是白天。
    3. **未判定放行**：``tags`` 为空（模型没答上来/超时/没 Key）时返回 True，
       保持改造前的行为 —— 宁可偶尔漏掉一张坏图，也不要因为判定服务抖动
       让整个配图功能瘫痪。
    """
    demand = demand or {}
    if not tags:
        return True, ""
    kind = str(tags.get("kind") or "unknown")
    if kind in REJECT_KINDS:
        return False, f"不是实景照片（{_KIND_CN.get(kind, kind)}）"
    if str(tags.get("color") or "unknown") == "monochrome":
        return False, "是黑白照片，不是彩色实景"
    if str(tags.get("scene") or "unknown") == "indoor":
        return False, "是室内画面，不是室外景观"
    subject = str(tags.get("subject") or "unknown")
    if subject not in _OK_SUBJECTS:
        return False, f"不是风景或建筑画面（{_SUBJECT_CN.get(subject, subject)}）"

    need_water = demand.get("water")
    if need_water:
        water = str(tags.get("water") or "unknown")
        if water == "none":
            return False, "画面里没有水面"
        if water in _DEAD_WATERS:
            return False, f"不是自然水面（{water}）"
        if need_water == "lake" and water in {"river", "sea"}:
            return False, f"是{water}，不是湖"
        if float(tags.get("water_share") or 0.0) < MIN_WATER_SHARE:
            return False, "水面只占画面一角，不像在拍水"

    if demand.get("time") == "night" and tags.get("time") != "night":
        return False, "这张不是夜景"

    return True, ""
