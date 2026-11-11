"""从公开网页里抓**实拍图** —— 百科给不出图时的最后一条路。

为什么需要它
------------
百科的词条卡片图只覆盖"有词条、且配了摘要图"的地点。用户问的往往是更细的东西：

    "香港大学本部大楼"、"陆佑堂内部"、"深大图书馆里面长什么样"

这类"内部细节 / 具体场景"，百科要么没词条、要么词条没图。硬拿一张别的图顶上
就是答错（实测问"本部大楼"，`bk_key=本部大楼` 根本查不到；问"星光大道"，
命中的是央视同名节目，配图是节目 Logo）。

所以这里换个来源，**两步走**：

1. **图片搜索**（主力）。Bing 图片结果页里有一份结构化数据
   （每个缩略图对应 ``<a class="iusc" m='{"murl":...,"purl":...,"t":...}'>``），
   原图地址、所在页面、标题都在里面。命中率与相关性都远好于"抓一篇文章里的图"。
2. **抓帖子**（兜底）。图片搜索没结果时，才开真浏览器渲染搜索结果页，
   把页面里的大图取出来。

为什么第 2 步只能当兜底（实测教训）：随手打开一篇"留学中介"/图库站的页面，
页面里最大的一张图常常是**模板背景图**（``bps_form_bg_big.jpg``），
或者带水印的付费图。这类图不算"没有"，而是"答错"，比没图更糟。
所以第 2 步加了站点黑名单（图库/水印站/文档站）和文件名黑名单（bg/banner/template）。

三条边界（和 ``web_fetch`` 的立场一致）
--------------------------------------
1. **只读公开页面，不绕反爬。** 没有登录态、没有验证码破解。读不到就算了。
2. **下载必须解析到公网地址。** 图床域名千奇百怪，不能再用白名单，改用
   ``_images.public_host`` 挡内网/回环地址（SSRF）。图仍然下载到本地同源下发。
3. **失败不抛异常、不连累主流程。** 拿不到就返回空列表，调用方说"没有图"。

代价：一次 1~3 秒；走到第 2 步则是 5~15 秒。所以只在**确实没图**时才走到这里。
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from agent_harness.tools import _images
from agent_harness.tools._http import build_session
from agent_harness.tools.fetch_js import page_images
from agent_harness.tools.web_search import search

__all__ = [
    "decide_from_search",
    "find_photos",
    "group_by_page",
    "name_matches",
    "page_title",
    "parse_bing_images",
    "pick_images",
    "pick_search_results",
]

#: Bing 图片结果页。``cn.`` 排在前面：国内直连更快，``www.`` 作为备用。
_BING_IMG_HOSTS = ("https://cn.bing.com", "https://www.bing.com")

#: 一次拿多少条候选。Bing 一页给 35 条，取前 N 条足够 —— 再多只是多几次下载。
_SEARCH_LIMIT = 12

#: 最多翻两个页面：**官网优先**，第二篇留给游记兜底。
#: 开一次浏览器的代价是 4~8 秒，两页是"宁可多等一下，也别把官网那篇漏掉"与
#: "别让用户盯着'正在找图'十几秒"的折中 —— 只有前面几层全都没图时才会走到这儿。
MAX_PAGES = 2

#: 小图不入围。480x300 是"缩略图"与"正文配图"的分界线。
MIN_WIDTH = 480
MIN_HEIGHT = 300

#: 过扁（横幅/长图）或过窄（侧栏图）都不像景物照。
MIN_RATIO = 0.55
MAX_RATIO = 2.8

#: 地址里带这些词的多半是站标、头像、二维码、统计像素、**模板背景**。
_SKIP_URL_HINTS = (
    "logo",
    "icon",
    "avatar",
    "favicon",
    "sprite",
    "qrcode",
    "qr_",
    "pixel",
    "placeholder",
    "loading",
    "default.",
    # 模板/版式类资源：实测 留学中介站 的首图就是 `bps_form_bg_big.jpg`
    "background",
    "banner",
    "template",
    "bg_big",
    "/bg_",
    "_bg.",
    "watermark",
    "shuiyin",
    # 社交分享图（`og-image.png`）：站点的门面图，实测与正文毫无关系
    "og-image",
    "og_image",
    "ogimage",
    "share_img",
    "shareimg",
    "social_",
)

#: 这些站点要么读不到，要么图全是水印/付费预览图，别浪费一次浏览器。
_SKIP_HOST_HINTS = (
    "baidu.com",
    "bdimg.com",
    "zhihu.com",
    "douban.com",
    "weibo.com",
    "xiaohongshu.com",
    "zhimg.com",
    "gstatic.com",
    "google.com",
    "doubleclick.net",
    "googlesyndication.com",
    # 图库站：图是**付费预览**，带水印；下载下来只会让回答显得不专业
    "699pic.com",
    "58pic.com",
    "quanjing.com",
    "vcg.com",
    "veer.com",
    "redocn.com",
    "nipic.com",
    "16pic.com",
    "huitu.com",
    "aigei.com",
    "chinaz.com",
    "tuchong.com",
    "imageshop.com",
    "xinpianchang.com",
    "tooopen.com",
    "photophoto.cn",
    # 文档站：正文是扫描件，图没有参考价值
    "doc88.com",
    "docin.com",
    "wendang.",
)


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _skipped_url(url: str) -> bool:
    low = url.lower()
    if any(hint in low for hint in _SKIP_URL_HINTS):
        return True
    host = _host(url)
    return any(host == h or host.endswith("." + h) or h in host for h in _SKIP_HOST_HINTS)


def _name_hits(text: str, name: str) -> int:
    """``text`` 与 ``name`` 的**最长连续公共片段**有多长。

    为什么不是"命中几个二字片段"：那个判据太松。测 ``深圳大学图书馆`` 时，
    只要标题里出现"深圳"就算命中，于是"深圳自由行旅游攻略""深圳摄影图"
    全都过线 —— 拿到的第一张图是深圳天际线，不是图书馆。

    连续片段就没这个漏洞：``深圳大学图书馆`` 要求至少 4 个字连着对上
    （``深圳大学``），"深圳"两个字不够；``陆佑堂`` 这种三字地名则要求
    整串命中。中文地名颗粒度正好卡在这儿。
    """
    if not text or not name:
        return 0
    best = 0
    prev = [0] * (len(name) + 1)
    for ch in text:
        cur = [0] * (len(name) + 1)
        for j, target in enumerate(name, start=1):
            if ch == target:
                cur[j] = prev[j - 1] + 1
                if cur[j] > best:
                    best = cur[j]
        prev = cur
    return best


def _relevant(text: str, name: str) -> bool:
    """标题/页面地址是不是**说人话地**提到了这个地点。

    门槛取 ``min(4, len(name))``：名字够长要求 4 字连上，短名字（``陆佑堂``）
    要求整串。够严才挡得住"只要沾上城市名就算数"的泛泛结果。
    """
    if not name:
        return True
    return _name_hits(text, name) >= min(4, len(name))


#: 比对名字时要先去掉的标点。高德 POI 名里括号、中点是常态：
#: 「深圳大学图书馆(南馆)」「维多利亚港(香港)」。不先去标点，尾串比对会误杀
#: —— ``香港大学(本部)`` 的尾串会变成 ``本部）``，永远对不上任何 POI。
_NAME_PUNCT = "()（）[]【】〔〕{}<>《》〈〉·.,，。、;；:：!！?？\"'‘’“”-_—–/\\| \t"

#: 同一个帖子出现这么多张"合格候选图"，就认为没人能确定哪张才是那个地点。
#: 2026-11-10 用户定的尺度：**≥2 即降级** —— 不发图，给原帖链接自己看。
_MAX_IMAGES_PER_POST = 2


def _norm_name(text: str) -> str:
    """去掉标点与空白，只留下能用来比对的字。"""
    return "".join(ch for ch in (text or "") if ch not in _NAME_PUNCT)


def name_matches(text: str, name: str) -> bool:
    """``text``（高德 POI 名）说的是不是用户要的那 ``name`` —— **硬校验**。

    为什么 ``_relevant`` 不够（2026-11-10 真事故）：

        用户问「深圳技术大学人工湖的图片」，高德 ``place/text`` 返回的点位是
        「深圳技术大学人工智能学院」，它评论区的照片是**机房实验室**。
        两者最长公共子串是「深圳技术大学人工」= 8 字，远超 4 字门槛，
        旧判据全票通过 —— 于是图、配文、署名全错，用户在自己的高德里核实过
        那张图跟"湖"毫无关系。

    两条同时成立才算命中：

    1. **尾部通名必须出现**。中文地名的区别信息几乎总在尾部（湖 / 塔 / 馆 /
       楼 / 大道 / 公园 / 寺 / 港），「人工湖」不在「人工智能学院」里 → 一票否决；
    2. **长名字还要求 4 字连续**。挡住"沾了城市/学校前缀就当年"的结果。

    代价（已知、刻意接受）：简称与繁体/英文名会被拒 —— ``深大图书馆`` 对不上
    ``深圳大学图书馆``，``West Lake`` 对不上 ``西湖``。宁可退化成"给链接 /
    说没找到"，也不能再出一张错图。提示词里已要求模型写全称。
    """
    t, n = _norm_name(text), _norm_name(name)
    if not t or not n:
        return False
    tail = n[-min(3, len(n)) :]
    if tail not in t:
        return False
    return len(n) <= 3 or _name_hits(t, n) >= 4


# --------------------------------------------------------------------------- #
# 第一步：图片搜索（纯解析部分可离线测）
# --------------------------------------------------------------------------- #


def parse_bing_images(html: str, limit: int = _SEARCH_LIMIT) -> list[dict[str, str]]:
    """从 Bing 图片结果页抽出 ``[{src, title, page}]``。

    页面里每张缩略图是一个 ``<a class="iusc">``，属性 ``m`` 是转义过的 JSON
    （``murl`` 原图、``purl`` 所在页面、``t`` 标题）。用解析器读属性而不是正则：
    实体转义（``&quot;``）会让正则少抓一大半（实测 35 条只匹配到 1 条）。
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "lxml")
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    for node in soup.select("a.iusc"):
        raw = node.get("m")
        if not isinstance(raw, str):
            continue
        try:
            meta = json.loads(raw)
        except ValueError:
            continue
        src = str(meta.get("murl") or "").strip()
        if not src.startswith(("http://", "https://")) or src in seen:
            continue
        seen.add(src)
        out.append(
            {
                "src": src,
                "title": str(meta.get("t") or "").strip(),
                "page": str(meta.get("purl") or "").strip(),
                # Bing 自己的缩略图。原图动辄 6MB 时用它顶上（见 `_photo_from_url`）
                "thumb": str(meta.get("turl") or "").strip(),
            }
        )
        if len(out) >= limit:
            break
    return out


def pick_search_results(
    items: list[dict[str, str]], name: str = "", city: str = "", limit: int = 3
) -> list[dict[str, str]]:
    """把搜索结果排序、过滤，挑出"最可能就是这个地方"的几张（纯函数）。

    排序看"标题与地点名的重叠度"。过滤看两件事：

    - 图库/站标类地址（``_skipped_url``）直接丢；
    - **一条都不沾边就全丢**（返回空列表）。这一条不是洁癖，是防线上的一环：
      实测同一台机器上 Bing 偶尔会回一页**完全无关**的结果（问"陆佑堂"回来的是
      "手机桌面怎么设置"、问"本部大楼"回来的是"三元乙丙胶水"），标题与地点名
      一个字都不重合。此时"返回一张图"就是答错，宁可退回上一步说没有。

    **同分时看"密度"而不是 Bing 的原始顺序**：标题里地点名占的比重越大，越可能是
    "这个词条本身"的图。实测只按命中次数排，"香港｜去香港高校拍大片｜图书馆｜打卡｜
    香港大学｜圆湖｜陆佑堂_新浪新闻"这类**图集**会压过"陆佑堂_百度百科"，
    而图集里的第一张是**粉岭地铁站牌**，跟陆佑堂毫无关系 —— 密度一算就翻过来了。

    **有城市就优先带城市的**：中文里重名的建筑太多。"陆佑堂"既是港大的礼堂，
    也是中山大学附中的一间教室（`【国旗下讲话】我们在陆佑堂做实验`）。两条标题
    都整串命中，只有一条提到"香港"—— 这一分必须给。
    """
    scored: list[tuple[int, int, float, int, dict[str, str]]] = []
    for order, item in enumerate(items):
        src = str(item.get("src") or "").strip()
        if not src.startswith(("http://", "https://")) or _skipped_url(src):
            continue
        title = str(item.get("title") or "")
        text = f"{title} {item.get('page') or ''}"
        if not _relevant(text, name):
            continue
        hits = _name_hits(text, name)
        density = _name_hits(title, name) / max(len(title), 8)
        in_city = 1 if (city and city in text) else 0
        scored.append((-in_city, -hits, -density, order, item))

    scored.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
    return [item for _city, _hits, _density, _order, item in scored[:limit]]


def group_by_page(
    items: list[dict[str, str]],
) -> list[tuple[str, list[dict[str, str]]]]:
    """把候选按"图片所在页面"归组，组序 = 组内最强那条在 ``items`` 里的名次。

    ``items`` 必须是 ``pick_search_results`` 的输出（已按相关度排好），
    所以第一组就是"最像这个地点的那个帖子"。

    为什么要归组：一个帖子/图集里往往有七八张图，"湖"只是其中一张。
    它们全都通过了标题相关性（标题确实提到了湖），但**没人能指出哪张是湖**
    —— 这正是用户 2026-11-10 说的第二种情况。归组才数得出"这一帖有几张"。

    ``page`` 缺失时用 ``src`` 当组键：不会把不同站点的图误并成一组。
    """
    groups: dict[str, list[dict[str, str]]] = {}
    for item in items:
        key = str(item.get("page") or item.get("src") or "")
        groups.setdefault(key, []).append(item)
    return list(groups.items())


def decide_from_search(
    items: list[dict[str, str]],
    name: str = "",
    city: str = "",
    limit: int = _SEARCH_LIMIT,
) -> tuple[dict[str, str] | None, dict[str, Any] | None, str]:
    """``(可以发的单张图, 无法定夺的原帖, 说明)`` —— 最多一个非空。

    - 头名帖子只有一张合格图 → 发它（``(item, None, "")``）；
    - 头名帖子有 ≥2 张 → **不发图**，返回该帖 ``{url,title,count}`` 交上层给链接；
    - 一条都不沾边 → ``(None, None, 原因)``。

    **头名帖是多图时不往后找一个"单图帖"顶上**：那等于换一个帖子猜。
    用户要的是"确定"，不是"尽量给一张"。
    """
    picked = pick_search_results(items, name, city, limit=limit)
    if not picked:
        return None, None, "图片搜索：结果与地点名不沾边"
    page, group = group_by_page(picked)[0]
    if len(group) >= _MAX_IMAGES_PER_POST:
        head = group[0]
        return (
            None,
            {
                "url": str(head.get("page") or ""),
                "title": str(head.get("title") or ""),
                "count": len(group),
            },
            "图片搜索：同一篇帖子里有多张候选图，无法确定哪张是它",
        )
    return group[0], None, ""


def _bing_images(query: str) -> list[dict[str, str]]:
    """问一次 Bing 图片搜索，返回原始候选（失败返回空列表）。"""
    session = build_session()
    for host in _BING_IMG_HOSTS:
        try:
            response = session.get(
                f"{host}/images/search",
                params={"q": query, "form": "HDRSC2", "count": "35"},
                timeout=8,
            )
            response.raise_for_status()
        except Exception:  # noqa: BLE001 —— 换下一个 host
            continue
        items = parse_bing_images(response.text)
        if items:
            return items
    return []


# --------------------------------------------------------------------------- #
# 第二步：抓帖子（兜底）
# --------------------------------------------------------------------------- #


def pick_images(raw: list[dict[str, Any]], limit: int = 3) -> list[str]:
    """从页面里的 ``<img>`` 列表挑出像"实拍大图"的那几张（纯函数，可离线测）。

    判据只有像素尺寸和长宽比 —— 不需要理解图片内容，也不会误伤。
    按面积从大到小排，因为帖子里的头图通常就是最好的那张。
    """
    picked: list[tuple[int, str]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        src = str(item.get("src") or "").strip()
        if not src.startswith(("http://", "https://")):
            continue
        if src in seen or _skipped_url(src):
            continue
        try:
            width = int(item.get("w") or 0)
            height = int(item.get("h") or 0)
        except (TypeError, ValueError):
            continue
        if width < MIN_WIDTH or height < MIN_HEIGHT:
            continue
        ratio = width / height if height else 0
        if not (MIN_RATIO <= ratio <= MAX_RATIO):
            continue
        seen.add(src)
        picked.append((width * height, src))
    picked.sort(reverse=True)
    return [src for _area, src in picked[:limit]]


#: 机构类后缀。用来把「深圳技术大学人工湖」切成「深圳技术大学」+「人工湖」：
#: 官网做站内搜索时，用"机构 对象"分开问比把整串塞进去准得多。
_INSTITUTION_WORDS = (
    "大学",
    "学院",
    "中学",
    "小学",
    "学校",
    "医院",
    "图书馆",
    "博物馆",
    "美术馆",
    "体育馆",
    "科技馆",
    "公园",
    "景区",
    "车站",
    "机场",
)

#: 机构官网的后缀。官网对"这个地方长什么样"最有发言权，而且几乎不发图库水印图；
#: 唯一的问题是它们**很少出现在"游记/图片"这类查询里** —— 2026-11-11 用户拿
#: 深圳技术大学新材料学院官网的文章页来问"为什么找不到"，就是这条缺口。
_OFFICIAL_SUFFIXES = (".edu.cn", ".gov.cn", ".org.cn", ".ac.cn")

#: 地名与建筑的"通名"几乎总落在最后一个字（湖 / 塔 / 馆 / 楼 / 堂 / 桥 / 港…）。
#: 官网文章标题常常不写全称 —— 「2021年4月30日 湖畔」里没有"深圳技术大学人工湖"，
#: 只按全名比对会把**最好的那篇**挡在外面；所以官方站点额外放行"标题含通名"。
_HEAD_NOUNS = set("湖塔桥馆楼堂园寺港湾山岛门场站宫陵碑亭阁池泉溪河江滩堤道街巷")


def _split_place(name: str) -> tuple[str, str]:
    """把地名切成 ``(机构, 对象)``；切不开就返回 ``("", name)``。

    ``深圳技术大学人工湖`` → ``("深圳技术大学", "人工湖")``
    ``深圳大学图书馆``     → ``("深圳大学", "图书馆")`` —— 机构词取**最靠右且
    不是结尾**的那个，否则"图书馆"会被当成机构、对象留空。
    """
    text = _norm_name(name)
    cut = 0
    for word in _INSTITUTION_WORDS:
        idx = text.rfind(word)
        end = idx + len(word)
        if idx >= 0 and end < len(text) and end > cut:
            cut = end
    return (text[:cut], text[cut:]) if cut else ("", text)


def _is_official(url: str) -> bool:
    host = _host(url)
    return any(host.endswith(suffix) for suffix in _OFFICIAL_SUFFIXES)


def _root_domain(url: str) -> str:
    """``nmne.sztu.edu.cn`` → ``sztu.edu.cn``；站内搜索要用机构根域。"""
    host = _host(url)
    for suffix in _OFFICIAL_SUFFIXES:
        if host.endswith(suffix):
            head = host[: -len(suffix)]
            return f"{head.split('.')[-1]}{suffix}"
    return host


def _org_in(text: str, org: str) -> bool:
    """``text`` 里出现的是不是**这个**机构（``深圳技术大学`` 不是 ``南宁师范大学``）。"""
    if not org:
        return True
    return org in text or _name_hits(text, org) >= min(4, len(org))


def _page_matches(text: str, name: str) -> bool:
    """候选页（尤其是官网文章）与目标地点的关系够不够硬。

    只按 ``_relevant``（4 字连续）判会把官网一堆同站文章放进来：``深圳技术大学
    人工智能学院`` 事故之后这里再松一次，就会变成"标题带校名就算"。所以顺序是：

    1. **对象词整串出现**（``人工湖`` / ``本部大楼``）—— 最强证据，直接放行；
    2. **对象词的尾字（通名）出现**（``湖畔`` 里的"湖"）—— 官网文章标题的写法
       就是「日期 + 湖畔」，不放宽这一档，最好的那篇反而进不来；
    3. 两档都不成立就否掉 —— "投放一批锦鲤""英语角预告"这类同站文章不含通名，
       正是被这一条挡住的。
    """
    if not text or not name:
        return False
    org, obj = _split_place(name)
    if not obj:
        return _relevant(text, name)
    # 有机构就必须连机构一起对上：否则「南宁师范大学师园学院」那篇《人工湖》
    # 会因为"对象词出现"被当成深技大的湖 —— 与高德那次事故是同一类错。
    if org and org not in text and _name_hits(text, org) < min(4, len(org)):
        return False
    if obj in text:
        return True
    noun = obj[-1:]
    return noun in _HEAD_NOUNS and noun in text


def _search_items(query: str, max_results: int = 8) -> list[dict[str, Any]]:
    """调一次网页搜索，失败当没结果（配图是附加功能，不冒泡）。"""
    try:
        payload = json.loads(search(query, max_results=max_results))
    except Exception:  # noqa: BLE001
        return []
    results = payload.get("results") if isinstance(payload, dict) else None
    return [item for item in (results or []) if isinstance(item, dict)]


#: 官网里"讲这件事本身"的文章与"行政公文"混在一起。采购公示、招标、通知、讲座
#: 预告同样会带校名和地名（「湖景餐厅完善工程设计服务-采购与招投标」），但配图
#: 是设计图或表格 —— 这一类直接不进候选。
_ADMIN_TITLE_HINTS = (
    "采购",
    "招标",
    "中标",
    "公示",
    "通知",
    "招聘",
    "询价",
    "会议",
    "讲座",
    "预告",
    "简章",
    "招生",
)


def _usable_page(url: str) -> bool:
    if not url.startswith(("http://", "https://")):
        return False
    if _skipped_url(url):
        return False
    return not url.lower().endswith((".pdf", ".mp4", ".zip"))


#: 候选页的标题。链接降级时要把 `[标题](url)` 交给模型，没有标题就只能写个
#: 干巴巴的地址；而标题只在"搜索"那一步拿得到（后面 `page_images` 只给图）。
#: 用一个有上限的小字典缓存，避免长跑进程里无限增长。
_PAGE_TITLES: dict[str, str] = {}
_MAX_PAGE_TITLES = 200


def _remember_title(url: str, title: str) -> None:
    """记下候选页标题，压成"给人看的一行"（去掉站点后缀）。"""
    text = (title or "").strip()
    if not url or not text:
        return
    short = text.split("_")[0].split(" - ")[0].split("|")[0].strip() or text
    short = short.split("-")[0].strip() or short
    _PAGE_TITLES[url] = short[:40]
    while len(_PAGE_TITLES) > _MAX_PAGE_TITLES:
        _PAGE_TITLES.pop(next(iter(_PAGE_TITLES)))


def page_title(url: str) -> str:
    return _PAGE_TITLES.get(url, "")


def _collect_pages(items: list[dict[str, Any]], name: str, *, official_only: bool) -> list[str]:
    pages: list[str] = []
    for item in items:
        url = str(item.get("url") or "")
        title = str(item.get("title") or "")
        if not _usable_page(url):
            continue
        if official_only and not _is_official(url):
            continue
        if any(hint in title for hint in _ADMIN_TITLE_HINTS):
            continue
        if not _page_matches(f"{title} {url}", name):
            continue
        _remember_title(url, title)
        if url not in pages:
            pages.append(url)
    return pages


def _official_pages(base: str, name: str, limit: int = MAX_PAGES) -> list[str]:
    """去**机构官网**找。分三层，前一层空才走下一层：

    1. ``机构 对象 官网`` —— 直接问，命中率不高但最准；
    2. ``机构 官网`` —— 只为拿到根域（``sztu.edu.cn``），从结果里的官网域名推；
    3. ``site:<根域> <对象>`` / ``site:<根域> <通名>`` —— 官网文章标题常写成
       「日期 + 湖畔」，用"人工湖"问不到、用"湖"才问得到（2026-11-11 实测）。

    为什么值得多花这两三次搜索：高校、医院、机关这类地点，**官网才是最早、
    最全的图片来源**，而它们几乎从不出现在"游记/图片"这类查询里。
    """
    org, obj = _split_place(name)
    keyword = obj or name
    noun = keyword[-1:] if keyword else ""

    pages: list[str] = []
    roots: list[str] = []
    queries: list[str] = []
    if org and obj:
        queries.append(f"{org} {obj} 官网")
    queries.append(f"{name} 官网")

    for query in queries:
        items = _search_items(query)
        # **先收域名、再判内容**：结果里那些"标题不沾边"的官方页（后勤发锦鲤、
        # 英语角预告）本身不能当候选，但它们把机构根域（``sztu.edu.cn``）暴露了
        # 出来 —— 后面的站内搜索就靠这个域名。丢了它，官网那一层等于没走。
        for item in items:
            url = str(item.get("url") or "")
            title = str(item.get("title") or "")
            if not _is_official(url):
                continue
            # 域名也必须属于**这个**机构：问"深圳技术大学人工湖"时，第一条官方
            # 结果常是「南宁师范大学师园学院·人工湖」，它的域名 gxsy.edu.cn 一旦
            # 被当成根域，后面的站内搜索就全跑到别人学校去了（实测踩过）。
            if org and not _org_in(title, org):
                continue
            root = _root_domain(url)
            if root and root not in roots:
                roots.append(root)
        for url in _collect_pages(items, name, official_only=True):
            if url not in pages:
                pages.append(url)
        if len(pages) >= limit:
            return pages[:limit]
    if not roots and org:
        # 上面两条查询都没遇到官方域名时，才单独问一次"机构 官网"来发现根域。
        for item in _search_items(f"{org} 官网"):
            url = str(item.get("url") or "")
            if not _is_official(url):
                continue
            root = _root_domain(url)
            if root and root not in roots:
                roots.append(root)
    for root in roots[:1]:
        # "对象 + 校园"：加这个词是为了压掉同站里**同名但不同地**的文章
        # （``site:sztu.edu.cn 湖`` 会把「松山湖·网球赛」排上来 —— 那是东莞的湖）。
        # 实测 ``site:sztu.edu.cn 人工湖 校园`` 的第一条正是「鱼跃润湖」。
        probes = [f"site:{root} {keyword} 校园"]
        if noun and noun != keyword:
            probes.append(f"site:{root} {noun} 校园")
        for query in probes:
            for url in _collect_pages(_search_items(query), name, official_only=True):
                if url not in pages:
                    pages.append(url)
            if len(pages) >= limit:
                break
    return pages[:limit]


def _candidate_pages(query: str, name: str = "", limit: int = MAX_PAGES) -> list[str]:
    """搜索候选页，挑出值得开浏览器看的几个。

    **官网排在前面**：官方站点讲的是这个地方本身，不是"顺手拍到的旅游照"；
    游记类站点留给官网没结果时兜底。给了 ``name`` 就要求标题沾边才进候选 ——
    抓页面这一步最怕"打开一篇完全不相干的稿子"，而标题是开浏览器之前唯一的信号。
    """
    pages: list[str] = _official_pages(query, name, limit=limit)

    for url in _collect_pages(_search_items(f"{query} 游记 图片"), name, official_only=False):
        if url not in pages:
            pages.append(url)
        if len(pages) >= limit:
            break
    return pages[:limit]


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #


def _photo_from_url(
    src: str, name: str, page: str = "", thumb: str = ""
) -> tuple[dict[str, Any] | None, str]:
    """下载一张图并包装成统一的照片结构；失败返回 ``(None, 原因)``。

    原图太大（>3MB，帖子里常见）时改用 Bing 的缩略图顶上：那张一定小、一定快，
    分辨率虽降到 1000px 级，放进聊天卡片里看不出来。
    """
    local, image_error = _images.localize(src, allow_any=True)
    if not local and thumb and "too large" in (image_error or ""):
        local, image_error = _images.localize(thumb, allow_any=True)
    if not local:
        return None, image_error or "ImageError"
    page_host = _host(page) or _host(src) or "网页"
    return (
        {
            "url": local,
            "source": f"网页（{page_host}）",
            "origin": src,
            "caption": name,
            "credit": f"图片来自公开网页 {page_host}，仅用于行程参考",
        },
        "",
    )


def _from_search(
    base: str, name: str, city: str = ""
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """图片搜索：先按"城市+地名"问，问不出来再退回"地名"单独问。

    返回 ``(照片, 说明, 无法定夺的原帖)``，后两者最多一个非空。

    为什么要退这一步：带城市不是万能药。``香港陆佑堂`` 几乎没人这么写，
    加了前缀反而把 Bing 带偏（实测 0 条可用）；而 ``陆佑堂`` 单独问就能拿到
    百度百科的图集。反过来 ``星光大道`` 单独问会命中央视同名节目 —— 所以
    **带城市的查询永远排在前面**，退到地名只是补救，不是等价替换。

    头名帖子是多图时**直接返回链接**，不再换查询试：换个查询只会换来另一个
    图集，多花的几秒换不到"确定"。
    """
    queries: list[str] = []
    for query in (f"{base} 实景", f"{name} 实景"):
        if query not in queries:
            queries.append(query)

    last_error = ""
    for query in queries:
        items = _bing_images(query)
        if not items:
            last_error = "图片搜索：没有结果"
            continue
        item, ambiguous, note = decide_from_search(items, name, city)
        if ambiguous:
            return None, note, ambiguous
        if not item:
            last_error = note or "图片搜索：结果与地点名不沾边"
            continue
        photo, error = _photo_from_url(
            item["src"], name, item.get("page", ""), item.get("thumb", "")
        )
        if photo:
            return photo, "", None
        last_error = f"图片搜索：候选都下载失败（{error}）"
    return None, last_error or "图片搜索：没有结果", None


def _from_pages(
    base: str, name: str
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """抓帖子兜底；页里合格大图 ≥2 张时**不挑图**，只把链接交上去。

    ``pick_images(limit=3)`` 会把"这一页到底有几张"抹平，所以这里传
    ``len(images)`` —— 数出来的数量就是"能不能确定"的依据。
    """
    pages = _candidate_pages(base, name)
    if not pages:
        return None, "网页图片：没搜到可读的页面", None
    last_error = ""
    official_link: dict[str, Any] | None = None
    for page in pages:
        images, error = page_images(page)
        if error or not images:
            continue
        picked = pick_images(images, limit=len(images))
        if len(picked) >= _MAX_IMAGES_PER_POST:
            return (
                None,
                f"网页图片：这一页有 {len(picked)} 张合格大图，无法确定哪张是它",
                {"url": page, "title": page_title(page), "count": len(picked)},
            )
        if not picked:
            # 官方文章里常见"多张照片拼成一条长图"（实测 1170×2532 的拼图），
            # 尺寸判据把它排除在外 —— 这恰恰是**不能当某一张用**的图。
            # 但页面本身值得给：机构官网讲这个地方，比"没找到"有用得多。
            if official_link is None and _is_official(page):
                official_link = {
                    "url": page,
                    "title": page_title(page),
                    "count": 0,
                    "reason": "official_page",
                }
            continue
        photo, image_error = _photo_from_url(picked[0], name, page)
        if photo:
            return photo, "", None
        last_error = image_error
    if official_link:
        return (
            None,
            "网页图片：官网有这一页，但配图是一张拼图/无法对应到单个场景",
            official_link,
        )
    if last_error:
        return None, f"网页图片：候选都下载失败（{last_error}）", None
    return None, "网页图片：页面里没有可用的实拍大图", None


def find_photos(
    name: str,
    city: str = "",
    *,
    want: int = 1,
    with_link: bool = False,
) -> tuple[list[dict[str, Any]], str] | tuple[list[dict[str, Any]], str, dict[str, Any] | None]:
    """给一个"内部/细节"场景找实拍图。

    默认返回 ``(照片列表, 说明)``；``with_link=True`` 时多给一项
    ``{url, title, count}`` —— 那是"找到了谈它的帖子，但帖里图太多、定不了
    是哪张"时唯一能给的东西（2026-11-10 用户要的第二种情况）。

    为什么用开关而不是新开一个 ``find_photos_ex``：``tests/conftest.py`` 的
    autouse 夹具和多个用例都 monkeypatch 了 ``find_photos`` 这个名字，改名会让
    离线护栏失效（测试会真的连外网）。开关方式下老桩照样生效 —— 它们只返回
    二元组，调用方按长度兼容。

    照片形状与 ``_images`` 那条链一致：``url`` 是**同源路径**，
    ``source`` 标明来自哪个站点，``origin`` 只用于追溯。
    """
    name = (name or "").strip()
    if not name:
        empty = ("", "WebImageError: empty name")
        return ([], *empty, None) if with_link else ([], *empty)

    base = f"{city}{name}" if city and city not in name else name

    photo, search_error, ambiguous = _from_search(base, name, city)
    if photo:
        return ([photo], "", None) if with_link else ([photo], "")
    if ambiguous:
        # 图片搜索已经给出"帖里有好几张"的结论，就不必再开浏览器抓一遍
        return ([], search_error, ambiguous) if with_link else ([], search_error)

    photo, page_error, page_link = _from_pages(base, name)
    if photo:
        return ([photo], "", None) if with_link else ([photo], "")

    note = f"{search_error}；{page_error}"
    return ([], note, page_link) if with_link else ([], note)
