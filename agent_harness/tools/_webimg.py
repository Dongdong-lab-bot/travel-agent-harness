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
    "find_photos",
    "parse_bing_images",
    "pick_images",
    "pick_search_results",
]

#: Bing 图片结果页。``cn.`` 排在前面：国内直连更快，``www.`` 作为备用。
_BING_IMG_HOSTS = ("https://cn.bing.com", "https://www.bing.com")

#: 一次拿多少条候选。Bing 一页给 35 条，取前 N 条足够 —— 再多只是多几次下载。
_SEARCH_LIMIT = 12

#: 最多翻一个页面。实测开一次浏览器的代价是 4~8 秒，而第二页的命中率很低 ——
#: 用户宁可听到"没有图"，也不想盯着"正在找图"十几秒。
MAX_PAGES = 1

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


def _candidate_pages(query: str, name: str = "", limit: int = MAX_PAGES) -> list[str]:
    """搜索候选页，挑出值得开浏览器看的几个。

    给了 ``name`` 就要求**标题沾边**才进候选：抓页面这一步最怕"打开一篇完全
    不相干的稿子"，而标题是唯一在开浏览器之前就能看到的信号。
    """
    try:
        payload = json.loads(search(f"{query} 游记 图片", max_results=8))
    except Exception:  # noqa: BLE001 —— 搜索挂了就当没找到
        return []
    pages: list[str] = []
    for item in (payload.get("results") or []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "")
        if not url.startswith(("http://", "https://")):
            continue
        if _skipped_url(url):
            continue
        if url.lower().endswith((".pdf", ".mp4", ".zip")):
            continue
        if not _relevant(f"{item.get('title') or ''} {url}", name):
            continue
        if url not in pages:
            pages.append(url)
        if len(pages) >= limit:
            break
    return pages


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


def _from_search(base: str, name: str, city: str = "") -> tuple[dict[str, Any] | None, str]:
    """图片搜索：先按"城市+地名"问，问不出来再退回"地名"单独问。

    为什么要退这一步：带城市不是万能药。``香港陆佑堂`` 几乎没人这么写，
    加了前缀反而把 Bing 带偏（实测 0 条可用）；而 ``陆佑堂`` 单独问就能拿到
    百度百科的图集。反过来 ``星光大道`` 单独问会命中央视同名节目 —— 所以
    **带城市的查询永远排在前面**，退到地名只是补救，不是等价替换。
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
        picked = pick_search_results(items, name, city, limit=3)
        if not picked:
            last_error = "图片搜索：结果与地点名不沾边"
            continue
        for item in picked:
            photo, error = _photo_from_url(
                item["src"], name, item.get("page", ""), item.get("thumb", "")
            )
            if photo:
                return photo, ""
            last_error = f"图片搜索：候选都下载失败（{error}）"
    return None, last_error or "图片搜索：没有结果"


def _from_pages(base: str, name: str) -> tuple[dict[str, Any] | None, str]:
    pages = _candidate_pages(base, name)
    if not pages:
        return None, "网页图片：没搜到可读的页面"
    last_error = ""
    for page in pages:
        images, error = page_images(page)
        if error or not images:
            continue
        for src in pick_images(images, limit=3):
            photo, image_error = _photo_from_url(src, name, page)
            if photo:
                return photo, ""
            last_error = image_error
    if last_error:
        return None, f"网页图片：候选都下载失败（{last_error}）"
    return None, "网页图片：页面里没有可用的实拍大图"


def find_photos(
    name: str,
    city: str = "",
    *,
    want: int = 1,
) -> tuple[list[dict[str, Any]], str]:
    """给一个"内部/细节"场景找实拍图，返回 ``(照片列表, 说明)``。

    照片形状与 ``_images`` 那条链一致：``url`` 是**同源路径**，
    ``source`` 标明来自哪个站点，``origin`` 只用于追溯。

    先走图片搜索，再兜底抓帖子 —— 顺序见模块头（第 2 步的坑）。
    """
    name = (name or "").strip()
    if not name:
        return [], "WebImageError: empty name"

    base = f"{city}{name}" if city and city not in name else name

    photo, search_error = _from_search(base, name, city)
    if photo:
        return [photo], ""

    photo, page_error = _from_pages(base, name)
    if photo:
        return [photo], ""

    return [], f"{search_error}；{page_error}"
