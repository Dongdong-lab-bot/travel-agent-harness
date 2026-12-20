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
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urljoin, urlparse, urlsplit

from bs4 import BeautifulSoup

from agent_harness import photo_gate
from agent_harness.tools import _images, _vision
from agent_harness.tools._http import TIMEOUT, build_session
from agent_harness.tools.fetch_js import (
    chromium_available,
    page_images,
    playwright_available,
    search_images,
)
from agent_harness.tools.web_search import search

__all__ = [
    "DEFAULT_REGION_PHOTOS",
    "decide_from_search",
    "find_more_photos",
    "find_page",
    "find_photos",
    "group_by_page",
    "name_matches",
    "need_shape",
    "official_pages",
    "page_title",
    "parse_bing_images",
    "pick_images",
    "pick_search_results",
]

#: Bing 图片结果页。``cn.`` 排在前面：国内直连更快，``www.`` 作为备用。
_BING_IMG_HOSTS = ("https://cn.bing.com", "https://www.bing.com")

#: 一次拿多少条候选。Bing 一页给 35 条，取前 N 条足够 —— 再多只是多几次下载。
_SEARCH_LIMIT = 12

#: 「更多图片 / 多机位」那一路的候选池（2026-12-16）：12 条里常有图库预览与
#: 上一轮给过的图，``skip`` 一滤就没剩几张。扩到 24 条让"再来些"能继续往下
#: 换帖 —— 每页仍只取 2 张，放大的是候选面，不是单页张数。
_MORE_SEARCH_LIMIT = 24

#: 单点“更多图片”模式的候选池（2026-12-17）：24 条里要凑 10 张、还要跳过上一轮
#: 已展示的图，候选面必须再放开一档；实际能拿多少仍受 ``_RAW_SEARCH_LIMIT`` 限制。
_WIDE_SEARCH_LIMIT = 60

#: 图搜**原始**候选要抓多少条。``_SEARCH_LIMIT`` 是"挑完给几张"的上限，
#: 但页面里前十几条常常全是图库站的素材预览（搜「深圳大学文山湖」时，前 12 条
#: 有 9 条来自文秘苑/昵图）。只解析 12 条等于把后面的搜狐图集全丢了 ——
#: 那些才是真正拍到湖的东西。抓 35 条、筛完再取前 12，是这一步的关键。
_RAW_SEARCH_LIMIT = 35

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
    # 视频封面（腾讯视频 `puui.qpic.cn/vpic_cover/...`）：2026-11-13 实测，
    # 搜「雷峰塔 地宫」补上来一张古装剧截帧 —— 名字对得上（页面确实在讲地宫），
    # 图却是演员剧照。封面不是实景照片，拦在下载前。
    "vpic_cover",
    "og_image",
    "ogimage",
    "share_img",
    "shareimg",
    "social_",
)

#: **抓不到**的站：登录墙 / 反爬 / 只有 JS 壳。图拿不下来，但「搜到了这一页」
#: 本身是事实 —— 把地址交给用户自己开，比说「没找到」有用。
#:
#: 2026-11-11 用户定的语义：这类链接**不是备用图源，是能力边界的出口**。
#: 所以它们只拦「开浏览器」，不拦「交链接」；后面那些图库站两者都拦。
_NO_FETCH_HOSTS = (
    "zhihu.com",  # 正文与图都在登录墙后
    "xiaohongshu.com",  # 扫码/登录墙
    "xhslink.com",  # 小红书的分享短链，跳过去还是同一道墙
    "weibo.com",
    "weibo.cn",  # 移动端域名与 weibo.com 不互为子域，要单独列
    "douban.com",
)

#: **不值得给**的站：图库（付费预览/水印）、文档站（扫描件）、搜索与广告页。
#: 既不抓图，也不交链接 —— 这类地址对用户没有价值，给出来只是在凑数。
_HARD_SKIP_HOSTS = (
    "baidu.com",
    "bdimg.com",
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
    # 视觉中国系的海外站（hellorf）：站名不带 vcg，但卖的是同一批带水印的预览图。
    # 实测搜"福田区夜景"时它排在候选页前六 —— 图确实"是福田夜景"，但带水印，
    # 而且下载要授权。
    "hellorf.com",
    "hellorf.com.cn",
    # 文档站：正文是扫描件，图没有参考价值
    "doc88.com",
    "docin.com",
    "wendang.",
    # 2026-11-13 新增：浏览器图搜（Bing async）的中文结果里，这几家占了前排 ——
    # 文秘苑图库、千库、包图、90设计、觅知、站酷。它们的图是**素材/模板预览**，
    # 带水印、常常是合成图，不是"这个地方的实景"。搜"深圳大学文山湖"时，
    # 前六条有六条来自文秘苑与昵图，真正拍到湖的那条是搜狐图集。
    "wenmiyuan.com",
    "588ku.com",
    "ibaotu.com",
    "90sheji.com",
    "51miz.com",
    "chuangkit.com",
    "zcool.com.cn",
)

#: 合并名单，给**图片地址**用。知乎图床（``pic1.zhimg.com``）的图必须拦在下载
#: 之前，不管整页能不能打开 —— 所以 ``_skipped_url`` 继续按全量判，页面级该不该
#: 给链接是另一件事（见 ``_page_kind``）。
_SKIP_HOST_HINTS = _NO_FETCH_HOSTS + _HARD_SKIP_HOSTS

#: 2026-12-16：「百家号」是媒体稿的主阵地（「深圳坪山河：一条河的重生」这类
#: 稿件只发在那里），之前被 ``_HARD_SKIP_HOSTS`` 里的 ``baidu.com`` 整域连坐，
#: 页面与正文图一起被丢。现在只放行百家号文章页与它的 ``/feed/`` 图片 CDN；
#: 百度搜索/图片搜索/文库/贴吧/知道仍是硬拦（检索页、付费预览、文档）。
_BAIDU_ARTICLE_HOSTS = ("baijiahao.baidu.com",)

#: 候选页的文本搜索词（2026-12-16）：旧链路只问「游记 图片」，读特/深圳新闻网/
#: 新浪/搜狐/奥一网的报道标题常是「夏日坪山漫游记」这类，不会出现在那一组里。
#: 加一组「新闻 实拍」，命中即停，不会多花一轮。
_PAGE_QUERY_SUFFIXES = ("新闻 实拍", "游记 图片")

#: 媒体稿站点：Bing 图搜返回的页面凡是落在这几家，直接收进候选优先打开
#: （正文配图多、静态可读）；其它站点仍按标题相关性判定。
_MEDIA_HOSTS = (
    "dutenews.com",  # 读特
    "sznews.com",  # 深圳新闻网
    "sina.com.cn",
    "sina.cn",
    "sohu.com",
    "oeeee.com",  # 奥一网
    "thepaper.cn",
    "toutiao.com",
    "qq.com",
    "163.com",
    "ifeng.com",
)

#: 站点**版式模板图**（2026-12-16 实测）：政务/门户站的 ``/images/index20230710_1.png``
#: 是页面装饰，1920×1021 过得了尺寸闸，却会挤占正文图名额、还要白跑一次视觉判定。
#: 只认"放在静态资源目录里、文件名以 index 开头且带编号"的图片，不碰正文图片。
_TEMPLATE_IMAGE_DIRS = ("images", "img", "static", "skin", "templets", "templates", "tpl")
_TEMPLATE_IMAGE_PATH = re.compile(
    r"^index[0-9a-z_-]*\d+\.(?:png|jpe?g|webp|gif)$", re.IGNORECASE
)


def _template_image_url(url: str) -> bool:
    path = (urlsplit(url).path or "").lower()
    if not path:
        return False
    parts = [part for part in path.split("/") if part]
    if len(parts) < 2 or parts[-2] not in _TEMPLATE_IMAGE_DIRS:
        return False
    return bool(_TEMPLATE_IMAGE_PATH.match(parts[-1]))


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _gif_url(url: str) -> bool:
    """地址的主干是不是以 ``.gif`` 结尾（2026-11-13：动图不是实景照片）。

    为什么不用 ``_SKIP_URL_HINTS`` 的子串匹配：``a.gifted.jpg`` 里也含 ``".gif"``，
    一刀切会把正常图片误伤。这里要求 ``.gif`` 后面紧跟结尾、``?``、``#``、``/``
    （腾讯图床就有 ``xxx.gif/1280`` 这种写尾巴的），才算动图。

    只处理"地址能看出来"的一半；无后缀的 CDN 图由 ``_images.localize``
    按文件头判 —— 两处都要有，CDN 常回 ``?format=gif``。
    """
    _, sep, tail = url.lower().partition(".gif")
    if not sep:
        return False
    return not tail or tail[0] in "?#&/"


def _skipped_url(url: str) -> bool:
    low = url.lower()
    if any(hint in low for hint in _SKIP_URL_HINTS):
        return True
    if _gif_url(low):
        return True
    if _template_image_url(low):
        return True
    host = _host(url)
    if not host:
        return False
    if _host_in(url, _NO_FETCH_HOSTS):
        return True
    return _hard_skip_url(url)


def _host_in(url: str, hosts: tuple[str, ...]) -> bool:
    """``url`` 的域名是不是落在 ``hosts`` 里的某一族（``zhuanlan.zhihu.com`` 对 ``zhihu.com``）。"""
    host = _host(url)
    if not host:
        return False
    return any(host == h or host.endswith("." + h) or h in host for h in hosts)


def _baidu_allowed(url: str) -> bool:
    """百度系域名里两类放行：百家号文章页、正文图 CDN ``*.baidu.com/feed/...``。

    百家号图片实际落在 ``pics1.baidu.com/feed/xxx.jpg@f_auto?token=...``；只按
    ``/feed/`` 路径 + ``.baidu.com`` 域放行，百度图片搜索的缩略图
    （``img*.baidu.com/it/u=...``）与其它百度页面不受影响。
    """
    host = _host(url)
    if not host:
        return False
    if any(
        host == h or host.endswith("." + h) for h in _BAIDU_ARTICLE_HOSTS
    ):
        return True
    return host.endswith(".baidu.com") and (urlsplit(url).path or "").lower().startswith(
        "/feed/"
    )


def _hard_skip_url(url: str) -> bool:
    """``url`` 是否被 ``_HARD_SKIP_HOSTS`` 拦掉（百家号文章与它的正文图除外）。"""
    if not _host_in(url, _HARD_SKIP_HOSTS):
        return False
    return not _baidu_allowed(url)


def _is_index_page(url: str) -> bool:
    """这页是不是站点的**首页/栏目索引页**（导航页，配图多为横幅与栏目图标）。

    用途只有一个：``_collect_pages`` 的"读正文认页"那道口子不许对首页开。
    站点首页当然会提到"湖畔""图书馆"（校园简介里全有），于是一读正文就通过，
    接着把首页横幅当成"图书馆的实拍"发出去 —— 2026-11-13 实测就是这样拿到
    四张校园横幅与一张"新闻中心"栏目图的。

    注意**不能**一刀切拒绝首页：``lib.sztu.edu.cn`` 的首页标题就叫
    「深圳技术大学图书馆」，那正是用户要的那一页。所以在调用处配的是
    "首页 **且** 标题里没有对象词"才拦。
    """
    parsed = urlsplit(url or "")
    path = (parsed.path or "/").rstrip("/")
    if not path:
        return True  # 裸域名 / 只有 "/"
    tail = path.rsplit("/", 1)[-1].lower()
    return tail.startswith(("index.", "default.", "main."))


def _page_kind(url: str) -> str:
    """这个候选页该怎么用：``"fetch"`` 开浏览器取图 / ``"link"`` 只交地址 / ``"drop"`` 丢掉。

    中间那一档是 2026-11-11 用户定的「三档出口」的第三档：

    - 有图能发 → 发图；
    - 打开了但定不下是哪张 → 给链接（``multiple_images`` / ``official_page``）；
    - **压根打不开**（登录墙/反爬）→ 也给链接，并说明「打不开，你自己看」。

    第三档以前是不存在的：``_usable_page`` 一个 True/False 把「知乎」和「图库站」
    一起否掉，于是既不出图也不出链接 —— 知乎的图文攻略在整条链里等于不存在。
    现在把「读不到」与「不值得给」分开：读不到的留地址，图库站（付费预览）
    连地址也不留，因为那不是打不开，是打开了也没用。
    """
    if not url.startswith(("http://", "https://")):
        return "drop"
    if _hard_skip_url(url):
        return "drop"
    if url.lower().endswith((".pdf", ".mp4", ".zip")):
        # 能下载，但取不出「一张实拍图」；页面本身仍值得交给用户。
        return "link"
    if _host_in(url, _NO_FETCH_HOSTS):
        return "link"
    # 视频页（``toutiao.com/video/…``）：HTML 里只有播放器和封面，正文图一张都没有，
    # 开浏览器纯属浪费；但页面本身讲的就是这件事，地址值得交出去。
    if any(mark in url.lower() for mark in ("/video/", "/shipin/")):
        return "link"
    # 走到这里剩下的只有文件名类黑名单（logo / bg / banner…），那只对图有意义。
    return "drop" if _skipped_url(url) else "fetch"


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


def _place_stem(name: str) -> str:
    """剥掉通名后的「地名主干」：``坪山河湿地公园`` → ``坪山河``。

    2026-12-16 用户反馈：同一片地方在标题里写法不一（坪山河公园 / 坪山河湿地公园 /
    坪山河湿地），硬要求 4 字连续命中会把它们互相判成"不沾边"。只剥**结尾的通名**
    （公园/湿地/生态/森林/景区…），不碰中间的专名；剥到 2 字以内就停 ——
    2 字主干（深圳/南山）太泛，宁可收紧。
    """
    text = _norm_name(name)
    changed = True
    while changed and len(text) > 2:
        changed = False
        for word in _PLACE_GENERIC_SUFFIXES:
            if text.endswith(word) and len(text) > len(word):
                text = text[: -len(word)]
                changed = True
                break
    return text


#: 结尾可剥的通名。只用于**网页标题/正文的相关性判据**（``_relevant`` /
#: ``_page_matches`` / 锚点），不用于高德 POI 的硬校验 ``name_matches`` ——
#: 那条仍坚持"湿地 ≠ 生态"，因为换错 POI 会直接发成另一处的照片。
_PLACE_GENERIC_SUFFIXES: tuple[str, ...] = tuple(
    sorted(
        (
            "生态",
            "国家",
            "级",
            "风景",
            "名胜",
            "旅游",
            "度假",
            "自然",
            "保护",
            "示范",
            "城市",
            "主题",
            "文化",
            "湿地",
            "森林",
            "公园",
            "景区",
            "风景区",
            "旅游区",
            "度假区",
            "保护区",
            "示范区",
            "游览区",
        ),
        key=len,
        reverse=True,
    )
)


def _stem_in(text: str, name: str) -> bool:
    """``text`` 里有没有出现 ``name`` 的**变体主干**（必须真的剥掉了词、且 ≥3 字）。"""
    stem = _place_stem(name)
    if len(stem) < 3 or stem == _norm_name(name):
        return False
    return stem in _norm_name(text)


def _relevant(text: str, name: str) -> bool:
    """标题/页面地址是不是**说人话地**提到了这个地点。

    门槛取 ``min(4, len(name))``：名字够长要求 4 字连上，短名字（``陆佑堂``）
    要求整串。够严才挡得住"只要沾上城市名就算数"的泛泛结果。

    2026-12-16 起补一条**变体主干**：带通名的名字先剥掉尾部的公园/湿地/生态/
    森林/景区等，主干 ≥3 字且出现就算沾边（坪山河公园 / 坪山河湿地公园互认）。
    """
    if not name:
        return True
    if _name_hits(text, name) >= min(4, len(name)):
        return True
    return _stem_in(text, name)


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


#: 省级行政区 → 地级行政区（**短名**，不带「省/市/自治区」后缀）。
#: 只作**错城否决**用：2026-12-16 放宽"标题不写城市也能按地名主干匹配"之后，
#: 像「丹东凤凰山攻略」这种*别的城市的同名景点*会借主干进来；这份表用来在
#: 文本里认出"写的是另一座城市/省份"并一票否决。拿不到城市或不在表里就跳过
#: （宁可保持宽松，也不误杀小地名）。
_PROVINCE_CITIES: dict[str, str] = {
    "北京": "北京",
    "天津": "天津",
    "上海": "上海",
    "重庆": "重庆",
    "河北": "石家庄 唐山 秦皇岛 邯郸 邢台 保定 张家口 承德 沧州 廊坊 衡水",
    "山西": "太原 大同 阳泉 长治 晋城 朔州 晋中 运城 忻州 临汾 吕梁",
    "内蒙古": (
        "呼和浩特 包头 乌海 赤峰 通辽 鄂尔多斯 呼伦贝尔 巴彦淖尔 乌兰察布 "
        "兴安 锡林郭勒 阿拉善"
    ),
    "辽宁": "沈阳 大连 鞍山 抚顺 本溪 丹东 锦州 营口 阜新 辽阳 盘锦 铁岭 朝阳 葫芦岛",
    "吉林": "长春 吉林 四平 辽源 通化 白山 松原 白城 延边",
    "黑龙江": (
        "哈尔滨 齐齐哈尔 鸡西 鹤岗 双鸭山 大庆 伊春 佳木斯 七台河 牡丹江 "
        "黑河 绥化 大兴安岭"
    ),
    "江苏": "南京 无锡 徐州 常州 苏州 南通 连云港 淮安 盐城 扬州 镇江 泰州 宿迁",
    "浙江": "杭州 宁波 温州 嘉兴 湖州 绍兴 金华 衢州 舟山 台州 丽水",
    "安徽": (
        "合肥 芜湖 蚌埠 淮南 马鞍山 淮北 铜陵 安庆 黄山 滁州 阜阳 宿州 六安 "
        "亳州 池州 宣城"
    ),
    "福建": "福州 厦门 莆田 三明 泉州 漳州 南平 龙岩 宁德",
    "江西": "南昌 景德镇 萍乡 九江 新余 鹰潭 赣州 吉安 宜春 抚州 上饶",
    "山东": (
        "济南 青岛 淄博 枣庄 东营 烟台 潍坊 济宁 泰安 威海 日照 临沂 德州 "
        "聊城 滨州 菏泽"
    ),
    "河南": (
        "郑州 开封 洛阳 平顶山 安阳 鹤壁 新乡 焦作 濮阳 许昌 漯河 三门峡 南阳 "
        "商丘 信阳 周口 驻马店 济源"
    ),
    "湖北": (
        "武汉 黄石 十堰 宜昌 襄阳 鄂州 荆门 孝感 荆州 黄冈 咸宁 随州 恩施 "
        "仙桃 潜江 天门 神农架"
    ),
    "湖南": "长沙 株洲 湘潭 衡阳 邵阳 岳阳 常德 张家界 益阳 郴州 永州 怀化 娄底 湘西",
    "广东": (
        "广州 韶关 深圳 珠海 汕头 佛山 江门 湛江 茂名 肇庆 惠州 梅州 汕尾 河源 "
        "阳江 清远 东莞 中山 潮州 揭阳 云浮"
    ),
    "广西": "南宁 柳州 桂林 梧州 北海 防城港 钦州 贵港 玉林 百色 贺州 河池 来宾 崇左",
    "海南": "海口 三亚 三沙 儋州 五指山 文昌 琼海 万宁 东方",
    "四川": (
        "成都 自贡 攀枝花 泸州 德阳 绵阳 广元 遂宁 内江 乐山 南充 眉山 宜宾 "
        "广安 达州 雅安 巴中 资阳 阿坝 甘孜 凉山"
    ),
    "贵州": "贵阳 六盘水 遵义 安顺 毕节 铜仁 黔西南 黔东南 黔南",
    "云南": (
        "昆明 曲靖 玉溪 保山 昭通 丽江 普洱 临沧 楚雄 红河 文山 西双版纳 大理 "
        "德宏 怒江 迪庆"
    ),
    "西藏": "拉萨 日喀则 昌都 林芝 山南 那曲 阿里",
    "陕西": "西安 铜川 宝鸡 咸阳 渭南 延安 汉中 榆林 安康 商洛",
    "甘肃": "兰州 嘉峪关 金昌 白银 天水 武威 张掖 平凉 酒泉 庆阳 定西 陇南 临夏 甘南",
    "青海": "西宁 海东 海北 黄南 果洛 玉树 海西",
    "宁夏": "银川 石嘴山 吴忠 固原 中卫",
    "新疆": (
        "乌鲁木齐 克拉玛依 吐鲁番 哈密 昌吉 博尔塔拉 巴音郭楞 阿克苏 克孜勒苏 "
        "喀什 和田 伊犁 塔城 阿勒泰 石河子 阿拉尔 图木舒克 五家渠"
    ),
    "香港": "香港",
    "澳门": "澳门",
    "台湾": "台北 高雄 台中 台南 新北 桃园 基隆 新竹 嘉义",
}

#: 短名 → 所属省级名（省本身也指向自己；「吉林」市/省同名，值一致）。反向表
#: 用来判断"文本里写的这座城是不是目标城市 / 目标城市的省"。
_PLACE_PROVINCE: dict[str, str] = {}
for _prov, _cities_text in _PROVINCE_CITIES.items():
    _PLACE_PROVINCE[_prov] = _prov
    for _one_city in _cities_text.split():
        _PLACE_PROVINCE.setdefault(_one_city, _prov)
del _prov, _cities_text, _one_city

#: 一次扫出文本里所有省/市短名（长的优先：「乌鲁木齐」不能被拆成「木齐」之类）。
_PLACE_NAME_RE = re.compile(
    "|".join(
        re.escape(_name)
        for _name in sorted(_PLACE_PROVINCE, key=len, reverse=True)
    )
)

#: 跟在省/市短名后的行政后缀。带后缀的写法（「丹东市」「辽宁省」）不论出现在
#: 句子哪里都算明确的城市归属；不带后缀时只看它是不是贴在景点名前面。
_ADMIN_SUFFIXES = ("特别行政区", "自治区", "自治州", "省", "市", "盟", "地区")

#: 紧贴在景点名前面、且其末字是这些字的"别的城市"才算错城前缀
#: （「到丹东凤凰山」算；「长白山天池」的「白山」前面是「长」，不算，避免误杀）。
_BOUNDARY_CHARS = set("在去到访游逛探看拍登赏爬走行经至从往赴来玩过入离出城的与和及之了着")


def _norm_city(city: str) -> str:
    """城市名去掉行政后缀并归一标点：``深圳市`` → ``深圳``；``内蒙古自治区`` → ``内蒙古``。"""
    text = _norm_name(city)
    for suffix in _ADMIN_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[: -len(suffix)]
    return text


def _place_conflict(text: str, name: str, city: str) -> bool:
    """``text`` 写的是不是**另一座城市**的同名景点 —— 错城一票否决。

    2026-12-16 放宽主干匹配后（``_place_stem`` / ``_stem_in``）新增的护栏：
    「凤凰山森林公园」的标题只写「丹东凤凰山攻略」也能靠主干命中，若不拦就会
    把丹东的凤凰山当成深圳凤凰山发出去。判据三条，只在**能确定目标城市**
    且文本**没写目标城市/省份**时生效：

    1. 文本里带行政后缀的省/市名（``丹东市`` / ``辽宁省`` / ``延边州``）与目标不符；
    2. 景点名（或主干）**紧贴的前缀**是另一座城市（``丹东凤凰山`` / ``到鞍山莲花山``）；
    3. 目标城市或目标省份本身出现在文本里 → 视为归属正确，不否决。

    判不出就返回 False（保持宽松）。县/区级重名（「番禺莲花山」vs「深圳莲花山」）
    不在表内，是已知边界。
    """
    c = _norm_city(city)
    if not text or not name or not c or c not in _PLACE_PROVINCE:
        return False
    t = _norm_name(text)
    if not t:
        return False
    province = _PLACE_PROVINCE.get(c, "")
    own = {c, province} - {""}
    if any(token in t for token in own):
        return False

    # 1) 带行政后缀的明确地名（"凤凰山森林公园位于丹东市" / "辽宁省凤凰山"）
    for match in _PLACE_NAME_RE.finditer(t):
        place = match.group(0)
        if place in own:
            continue
        rest = t[match.end() :]
        if rest.startswith(_ADMIN_SUFFIXES):
            return True

    # 2) 紧贴景点名/主干前面的错城前缀（"丹东凤凰山攻略"）
    norm = _norm_name(name)
    targets = [norm] if norm else []
    stem = _place_stem(name)
    if stem and stem != norm:
        targets.append(stem)
    for target in targets:
        start = 0
        while True:
            idx = t.find(target, start)
            if idx < 0:
                break
            prefix = t[:idx]
            for span in range(min(4, len(prefix)), 1, -1):
                cand = prefix[-span:]
                if cand in own:
                    break
                if cand in _PLACE_PROVINCE:
                    before = prefix[: -span]
                    if not before or before[-1] in _BOUNDARY_CHARS:
                        return True
                    break
            start = idx + 1
    return False


def _anchor_city(anchor: Any) -> str:
    """锚点里的第一段当城市用（``[城市, 父景点]`` / ``"城市"``）；空锚点返回空串。"""
    parts = _anchor_parts(anchor)
    return parts[0] if parts else ""


#: 景点通名里**可有可无的修饰词**。2026-12-16 实测：用户问「聚龙山生态公园」，
#: 高德 POI 叫「聚龙山公园」（3 张实拍），旧判据要求尾 3 字「态公园」连续命中，
#: 直接误杀，于是这一层等于没有。这类词不改变"是不是同一个地方"（「XX生态公园」
#: 和「XX公园」在导航里就是同一个 POI），去掉后再比对才算公平。
#:
#: **刻意不收**「湿地 / 森林 / 文化 / 主题 / 古城」这些：它们常被用来**区分**
#: 相邻的两个景点 ——「聚龙山湿地公园」和「聚龙山生态公园」是两处，收进来就会
#: 把湿地照当成生态公园发出去。宁可少匹配，也不能再出一次错图。
_GENERIC_PLACE_WORDS: tuple[str, ...] = (
    "生态",
    "国家",
    "级",
    "风景",
    "名胜",
    "旅游",
    "度假",
    "自然",
    "保护",
    "示范",
)


def _strip_generic(name: str) -> str:
    """去掉通名里的修饰词并归一标点，用来判"同点位简写"。"""
    text = _norm_name(name)
    for word in _GENERIC_PLACE_WORDS:
        text = text.replace(word, "")
    return text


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
    说没找到"，也不能再出一张错图。

    第三条通道（2026-12-16 补）：**同点位简写**。名称/POI 里常多写或少写
    "生态/国家/级/风景/名胜"这类修饰词（「聚龙山生态公园」/「聚龙山公园」），
    去掉这些词后两边完全相同、且剩余 ≥3 字，就当作同一个点位。只剥固定白名单，
    不做任意子序列匹配 —— 否则「聚龙山湿地公园」会被错认成「聚龙山生态公园」。
    """
    t, n = _norm_name(text), _norm_name(name)
    if not t or not n:
        return False
    tail = n[-min(3, len(n)) :]
    if tail in t and (len(n) <= 3 or _name_hits(t, n) >= 4):
        return True
    short_t, short_n = _strip_generic(t), _strip_generic(n)
    return len(short_n) >= 3 and short_t == short_n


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
    items: list[dict[str, str]],
    name: str = "",
    city: str = "",
    limit: int = 3,
    anchor: str = "",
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
    scored: list[tuple[int, int, int, float, int, dict[str, str]]] = []
    eff_city = _norm_city(city) or _norm_city(_anchor_city(anchor))
    for order, item in enumerate(items):
        src = str(item.get("src") or "").strip()
        if not src.startswith(("http://", "https://")) or _skipped_url(src):
            continue
        # **按所在页面判图**（2026-11-13）：图搜的 ``src`` 常落在图库自己的 CDN
        # （``img.wenmiyuan.com``），域名看着干净，但页面是"素材预览"。
        # 真正能说明"这张图是谁拍的、讲的是哪"的是它所在的页面，不是图床。
        page = str(item.get("page") or "").strip()
        if page and _hard_skip_url(page):
            continue
        title = str(item.get("title") or "")
        text = f"{title} {item.get('page') or ''}"
        # 错城否决（2026-12-16）：放宽主干匹配后，「丹东凤凰山攻略」也会靠"凤凰山"
        # 进候选；文本明写别的地名而没写目标城市 → 直接丢，不进排序。
        if eff_city and _place_conflict(text, name, eff_city):
            continue
        if not _relevant(text, name):
            continue
        # 机构名必须严格对上（2026-12-17）：名称含「XX大学/学院/图书馆…」时，
        # 4 字连续命中太松 ——「深圳技术大学图书馆」会放过「深圳职业技术大学
        # 图书馆」（公共片段「技术大学」4 字），把别校的图当成本馆的。
        org = _org_scope(name)
        if org and not _org_in(text, org):
            continue
        hits = _name_hits(text, name)
        density = _name_hits(title, name) / max(len(title), 8)
        in_city = 1 if (eff_city and eff_city in _norm_name(text)) else 0
        # 父锚点与城市不同：城市是"加分"，锚点是"**采纳资格**"。同名观光点
        # （断桥、观景台、玻璃栈道）在别的城市一样有图，标题里没有父景点名就
        # 根本分不出是哪一个 —— 那种图宁可不要。
        in_anchor = 1 if (anchor and _anchor_ok(text, anchor, name)) else 0
        scored.append((-in_anchor, -in_city, -hits, -density, order, item))

    if anchor:
        # ``row[0]`` 是 ``-in_anchor``：命中锚点 = -1。这里要留的是**满足锚点**的，
        # 原来写成 ``not row[0]``（留 0，即不满足）—— 方向正好反了（2026-11-13
        # 修）。后果有两层：标题里带地名的正确结果被丢掉，不带地名的反倒留下；
        # 而所有候选都带地名时列表直接清空，于是"搜到了却一张不给"。
        # 这就是「Edge 上满屏是图、工具说没有」的第二个主因。
        scored = [row for row in scored if row[0] < 0]

    scored.sort(key=lambda row: (row[0], row[1], row[2], row[3], row[4]))
    return [item for *_rank, item in scored[:limit]]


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


#: 图片搜索的两条端点，按顺序试。``/images/async`` 是浏览器滚动加载时真正取
#: 结果流的地址；``/images/search`` 在无 JS 时给的是"热门图片"兜底块。
#:
#: 2026-11-13 实测（同一台机器、同一批查询）：
#:
#: | 查询 | ``/images/search`` | ``/images/async`` |
#: |---|---|---|
#: | 深圳大学文山湖 | 35 条全是泛深圳城市图（699pic / 携程） | 搜狐《等一个你——文山湖"守护者"》图集 |
#: | 深圳技术大学 人工湖 | 同上，完全没有"深技大"三个字 | 深技大官网、西电人工湖治理报道 |
#:
#: 用户的原话是"Edge 浏览器有很多图，却给不出图" —— 差别就在这个端点上，
#: 不是搜索能力不够。所以 async 排第一，search 只当它挂了的备胎。
_BING_IMG_PATHS: tuple[tuple[str, dict[str, str]], ...] = (
    ("/images/async", {"async": "1", "first": "1", "count": "35"}),
    ("/images/search", {"form": "HDRSC2", "count": "35"}),
)


def _bing_images(query: str) -> list[dict[str, str]]:
    """问一次 Bing 图片搜索，返回原始候选（失败返回空列表）。"""
    session = build_session()
    for host in _BING_IMG_HOSTS:
        for path, extra in _BING_IMG_PATHS:
            try:
                response = session.get(
                    f"{host}{path}",
                    params={"q": query, **extra},
                    timeout=10,
                )
                response.raise_for_status()
            except Exception:  # noqa: BLE001 —— 换下一个端点 / host
                continue
            items = parse_bing_images(response.text, limit=_RAW_SEARCH_LIMIT)
            if items:
                return items
    return []


# --------------------------------------------------------------------------- #
# 浏览器图搜：机构 / 校园这类"文字搜索容易跑偏"的地方优先走它
# --------------------------------------------------------------------------- #

#: 一眼能看出是"机构内部场景"的词。命中就走浏览器图搜 —— 用户 2026-11-13 的
#: 原话：「public 机构能不能直接把 playwright 搜索浏览器得到的图片作为首选，
#: 因为 edge 浏览器出的图前几张通常是没问题的」。
#:
#: 为什么这些词要单列：学校/机关的名字常是"机构名 + 小地名"（深圳技术大学 + 湖畔），
#: 文字搜索会把"湖畔"当成独立关键词，搜回"东野圭吾《湖畔》""南科大湖畔书院"；
#: 而浏览器里的图片频道按整句理解，第一屏基本就是校内实拍。
_INSTITUTION_HINTS = (
    "大学",
    "学院",
    "学校",
    "中学",
    "小学",
    "幼儿园",
    "校区",
    "校园",
    "研究院",
    "研究所",
    "实验室",
    "图书馆",
    "博物馆",
    "博物院",
    "美术馆",
    "科技馆",
    "档案馆",
    "展览馆",
    "体育馆",
    "医院",
    "政府",
    "管理局",
    "委员会",
    "办事处",
    "车站",
    "机场",
)


def _looks_institutional(name: str, city: str = "") -> bool:
    """这个名字是不是"机构 / 校园内部"的场景（决定要不要先开浏览器）。"""
    text = f"{city}{name}"
    return any(hint in text for hint in _INSTITUTION_HINTS)


#: 浏览器图搜的进程内缓存。同一轮里 ``_from_search`` 会依次试 ``城市+地名`` 和
#: ``地名``，再叠上"锚点分档"，同一句查询可能被用两三次 —— 每用一次起一个浏览器
#: 就是 2~5 秒。10 分钟内同一句查询直接复用结果。
_BROWSER_SEARCH_TTL_S = 10 * 60
#: 浏览器图搜缓存只留 16 条：每条最多 35 个候选 URL，96 条常驻内存没必要。
_BROWSER_CACHE_MAX = 16
_BROWSER_CACHE: dict[str, tuple[float, list[dict[str, str]]]] = {}
_BROWSER_LOCK = threading.Lock()

#: 总开关。离线测试与"不想让一次图搜就起一个 Edge"的场景置 False。
#: 它同时挡住 ``browser_images_available()`` 与真正的浏览器调用 —— 只挡一处
#: 会留下"明明关掉了还是起浏览器"的漏洞。
_BROWSER_SEARCH = True


def browser_images_available() -> bool:
    """本机能不能走浏览器图搜（只做轻量探测，不启动浏览器）。"""
    if not _BROWSER_SEARCH:
        return False
    try:
        return playwright_available() and chromium_available()
    except Exception:  # noqa: BLE001 —— 探测失败就当没有
        return False


def _browser_images(query: str) -> list[dict[str, str]]:
    """用真浏览器搜一次图片（带缓存）；失败返回空列表，绝不抛。"""
    if not _BROWSER_SEARCH:
        return []
    key = (query or "").strip()
    if not key:
        return []
    now = time.time()
    with _BROWSER_LOCK:
        hit = _BROWSER_CACHE.get(key)
    if hit and now - hit[0] < _BROWSER_SEARCH_TTL_S:
        return list(hit[1])

    try:
        rows, _error = search_images(key, limit=_RAW_SEARCH_LIMIT)
    except Exception:  # noqa: BLE001 —— 浏览器是附加能力，坏了就当没有
        return []
    if not rows:
        return []
    with _BROWSER_LOCK:
        if len(_BROWSER_CACHE) >= _BROWSER_CACHE_MAX:
            _BROWSER_CACHE.clear()
        _BROWSER_CACHE[key] = (now, list(rows))
    return rows


def _image_items(query: str, *, prefer_browser: bool = False) -> list[dict[str, str]]:
    """一句查询拿候选：``prefer_browser`` 时先浏览器再 HTTP，否则反过来。

    两套都留着而不是只留一套：浏览器**准**（和 Edge 同一页结果），代价是每次
    2~5 秒；HTTP 快（0.3~1 秒），但对"机构名 + 小地名"容易跑偏。机构类地点
    用户更在意"对不对"，普通景区更在意"快"，所以按名字类型分工。
    """
    if prefer_browser and browser_images_available():
        rows = _browser_images(query)
        if rows:
            return rows
        return _bing_images(query)
    rows = _bing_images(query)
    if rows:
        return rows
    return _browser_images(query)


# --------------------------------------------------------------------------- #
# 第二步：抓帖子（兜底）
# --------------------------------------------------------------------------- #


def pick_images(
    raw: list[dict[str, Any]],
    limit: int = 3,
    *,
    min_width: int = MIN_WIDTH,
    min_height: int = MIN_HEIGHT,
) -> list[str]:
    """从页面里的 ``<img>`` 列表挑出像"实拍大图"的那几张（纯函数，可离线测）。

    判据只有像素尺寸和长宽比 —— 不需要理解图片内容，也不会误伤。
    按面积从大到小排，因为帖子里的头图通常就是最好的那张。

    ``min_width`` / ``min_height`` 可低配：**区域图集**要的量级不一样。地点图要
    "看清这个景点"，小图不够；区域图是"看看这片区什么样"，多张并排看氛围。
    实测本地宝的攻略配图统一是 500×200 的横幅（为列表和正文共用一套版式），
    按地点的 480×300 门槛会把整页挡成零张 —— 而那条 300 的线本来是为"缩略图"
    划的，不是为这种横图划的。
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
        if width < min_width or height < min_height:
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


#: 区域名的"通名"。判据取**词尾** —— 中文地名的区别信息几乎总落在最后 1~2 字，
#: 这和 ``_split_place`` / ``name_matches`` 判"尾串"是同一个道理。
#: 只收高置信的几个：``大道`` 这类线性地物不收，它更像一个点（问"XX大道"给的
#: 是那条路的实景，不是一片街区）。
_REGION_TAILS = ("区", "县", "镇", "乡", "新区", "片区", "商圈", "一带", "辖区")

#: 以"区/镇"结尾却**不是**一片地方，或者虽然是片地方但该按"一个点"处理：
#: 「世界之窗景区」要的是景区大门，不是整片街景。
_NOT_REGION_WORDS = (
    "景区",
    "园区",
    "校区",
    "厂区",
    "小区",
    "社区",
    "街区",
    "库区",
    "灾区",
    "开发区",
    "度假区",
)


def need_shape(name: str) -> str:
    """这个名字该走哪条找图链路：``"region"``（一片地方）或 ``"point"``（一个点）。

    **为什么是规则，不是让模型判**（2026-11-11）：模型在这件事上已经有前科 ——
    问"福田区夜景"时它把名字拆成"市民中心、平安金融中心、会展中心"三个地标，
    拆分那一刻"夜景"两个字就丢了（后来靠 ``theme`` 参数补救）。再把"这是区域
    需求吗"交给它判断，等于把同一个错误换个地方重犯。规则判错了至少能复现、
    能写测试、能直接指到词表里的哪一项。

    形态只看 ``name``，**不看 theme**：``"市民中心夜景"`` 是点状需求（百科和高德
    都能给到合格的夜景图），只有名字本身指一片地方时才该走区域图集。
    把"带不带夜景"混进形态判断，会把点状需求误送进区域通道。

    ``public``（学校/博物馆这类有官网的地方）不在这里判：那件事靠
    ``travel._is_public_site`` 的词表，且优先级高于本函数（有官网的点，官网是
    一手图源；而"区"没有官网可言）。
    """
    text = _norm_name(name)
    if not text:
        return "point"
    if text.endswith(_NOT_REGION_WORDS):
        return "point"
    if text.endswith(_REGION_TAILS):
        return "region"
    return "point"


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


def _is_org_site(url: str) -> bool:
    """是不是**机构自己的站点**（可作"官网绝对可信"的候选）。

    只看 ``_OFFICIAL_SUFFIXES`` 不够：``gov.cn`` 是**政府门户**（一个网站讲
    好几所学校/场馆是常态），它不等于"这个机构的官网" —— 把政府网页当机构
    官网，网页里同框的另一家机构的图就可能被当成本机构的图发出去（2026-12-17
    用户提出的场景）。所以这里把 ``.gov.cn`` 排除在"机构官网"之外，它按普通
    页面处理（多图分不清仍降级给链接，不会"取第一张"）。
    """
    if not _is_official(url):
        return False
    return not _host(url).endswith(".gov.cn")


#: 判"名字本身是不是一家机构"用的词尾（比 ``_INSTITUTION_WORDS`` 窄：
#: 公园/景区/车站只是地点，不享受"机构官网图片绝对可信"）。
_ORG_TRUST_WORDS = (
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
)


def _org_scope(name: str) -> str:
    """``name`` 里的**机构全名**；不是机构名就返回空串。

    ``深圳技术大学人工湖`` → ``深圳技术大学``；``深圳大学图书馆`` → ``深圳大学``；
    ``深圳大学`` → ``深圳大学``（``_split_place`` 对"纯机构名"切不出对象，
    返回 org 为空，这里按词尾补回整串）。``坪山河湿地公园`` → ``""``。
    """
    org, _obj = _split_place(name)
    if org:
        return org
    text = _norm_name(name)
    for word in _ORG_TRUST_WORDS:
        if text.endswith(word) and len(text) > len(word):
            return text
    return ""


def _own_official_page(page: str, name: str, *, title_hint: str = "") -> bool:
    """这个页面是不是**目标机构自己的官网**（可享"多图取第一张"的绝对可信）。

    2026-12-17 用户追问「只看后缀会不会把深圳技术大学/深圳大学或政府网页混了」
    之后的收紧，三道都要过：

    1. 域名是机构站点（``_is_org_site``：排除 ``gov.cn`` 政府门户）；
    2. ``name`` 里能切出机构全名（``_org_scope``，公园/景区这类地点不享受）；
    3. 页面自己的标题（缓存里的 ``page_title``，图搜路径退回图片标题提示）
       出现**这个机构全名** —— 走 ``_org_in``：整串出现或只漏一字（且 ≥4 字
       连续）。``深圳技术大学`` 不会通过 ``深圳大学`` 的校验（两者最长连续
       公共片段只有 2 字）；简称与全名也互不通用（"深大" 不是 "深圳大学" 的
       连续子串）。
    """
    if not _is_org_site(page):
        return False
    org = _org_scope(name)
    if not org:
        return False
    title = page_title(page) or (title_hint or "").strip()
    if not title:
        return False
    return _org_in(title, org)


def _org_in(text: str, org: str) -> bool:
    """``text`` 里出现的是不是**这个**机构（``深圳技术大学`` 不是 ``南宁师范大学``）。

    阈值必须比"通用地名"严一档（2026-11-13 实测）：``深圳技术大学`` 与
    ``深圳职业技术大学`` 的最长连续公共片段是「技术大学」四个字，按四字阈值
    会判成同一所学校 —— 于是深技大图书馆的配图里混进了深职大图书馆的图。
    机构名本身就是一个专名，**少一个字就是另一家**，所以要求整串出现，或者
    只允许漏一个字（``深圳技术大学`` 六字要连上五字）。
    """
    if not org:
        return True
    if org in text:
        return True
    return _name_hits(text, org) >= max(4, len(org) - 1)


def _anchor_parts(anchor: Any) -> list[str]:
    """把锚点参数归一成**必须全部命中**的一组词。

    2026-11-12 起锚点是 ``[城市, 父景点]`` 这样的多元组而不是一个字符串：
    只给城市的一级 point 也要"城市 + 景点同现"（「星光大道」搜回央视节目，
    就是因为城市没参与判定），二级 point 还要再加父景点。
    """
    if not anchor:
        return []
    if isinstance(anchor, str):
        return [anchor.strip()] if anchor.strip() else []
    parts: list[str] = []
    for item in anchor:
        text = str(item or "").strip()
        if text and text not in parts:
            parts.append(text)
    return parts


def _anchor_ok(text: str, anchor: Any, name: str = "") -> bool:
    """锚点（城市 / 上级景区）是否**全部**出现在这段文字里。

    2026-11-12 用户定的规矩：「查找图片时必须要带上必要地名信息，即帖子、官网
    等都要同时有地名、景点」。没有地名、或判断不出是哪个城市，就**绝不采纳**。

    为什么必须是硬门槛而不是加分项：同名景点的图往往比"没有图"危险得多 ——
    「星光大道」搜回来的是央视节目 Logo、「断桥」在好几个城市都有，视觉模型
    又判断不了"这是不是杭州那座桥"。宁可交链接，不可交错图。

    ``anchor`` 为空时恒真（调用方确实判断不出城市的情况不收紧）；传列表时
    **每一个**都要命中，任一缺失即否决。

    ``name`` 给出时放宽一档（2026-12-16）：标题写全了地点本身（「漫步坪山河
    湿地」）却没写城市（深圳），地名主干已经在文里，不该再把这条当"没提地名"。
    只有"其余锚点都成立、且文里出现变体主干"才放行；主干判据见 ``_stem_in``。
    """
    parts = _anchor_parts(anchor)
    if not parts:
        return True
    if all(_anchor_one_ok(text, part) for part in parts):
        return True
    if (
        name
        and _stem_in(text, name)
        and not _place_conflict(text, name, parts[0])
        and all(_anchor_one_ok(text, part) for part in parts[1:])
    ):
        return True
    return False


def _anchor_one_ok(text: str, anchor: str) -> bool:
    """单个锚点是否出现：整串优先，拆写时按命中字数退让。"""
    if anchor in text:
        return True
    # 名称被拆写（"杭州西湖" → 标题只写"西湖"）时退一步按命中字数判，
    # 阈值与 ``_org_in`` 一致：4 字以内要求整串，长名允许漏一两个字。
    return _name_hits(text, anchor) >= min(4, len(anchor))


def _page_matches(
    text: str, name: str, *, org_ok: bool = False, title: str = "", anchor: str = ""
) -> bool:
    """候选页（尤其是官网文章）与目标地点的关系够不够硬。

    只按 ``_relevant``（4 字连续）判会把官网一堆同站文章放进来：``深圳技术大学
    人工智能学院`` 事故之后这里再松一次，就会变成"标题带校名就算"。所以顺序是：

    1. **对象词整串出现**（``人工湖`` / ``本部大楼``）—— 最强证据，直接放行；
    2. **对象词的尾字（通名）出现**（``湖畔`` 里的"湖"）—— 官网文章标题的写法
       就是「日期 + 湖畔」，不放宽这一档，最好的那篇反而进不来；
    3. 两档都不成立就否掉 —— "投放一批锦鲤""英语角预告"这类同站文章不含通名，
       正是被这一条挡住的。

    ``org_ok``：机构归属**已经由域名担保**时置 True（见 ``_collect_pages``）。
    2026-11-11 的缺口：高校写湖不写校名，官方那篇标题就叫「润园湖」，域名
    ``zs.sztu.edu.cn``、URL 里只有拼音缩写和数字 ID —— 要求标题复述校名，
    等于把**最该发的那张图**挡在门外。这个开关只放宽"机构名"这一条，对象词
    那两档一个字都不松。

    放宽之后噪声面变大（同站标题只要含通名就进来，``松山湖网球赛`` 就是这类），
    所以 ``org_ok`` 时通名档额外要求**通名落在标题尾部**（``title`` 参数，不含
    URL 部分）—— 学校和场馆命名景物，"湖"几乎总在末尾。
    """
    if not text or not name:
        return False
    # 错城否决（2026-12-16）：锚点第一段是城市时，文本明写别的城市（"丹东凤凰山"）
    # 就不管它有没有靠主干对上——「同名景点在别的城市」正是要防的事故。
    if _place_conflict(text, name, _anchor_city(anchor)):
        return False
    # 父锚点先判：它比"对象词"更便宜、也更硬 —— 地名都对不上，后面几档没有意义。
    if not _anchor_ok(text, anchor, name):
        return False
    org, obj = _split_place(name)
    if not obj:
        return _relevant(text, name)
    # 有机构就必须连机构一起对上：否则「南宁师范大学师园学院」那篇《人工湖》
    # 会因为"对象词出现"被当成深技大的湖 —— 与高德那次事故是同一类错。
    # 例外只有一种：域名已经证明是本机构（``org_ok``）。
    if not org_ok and org and not _org_in(text, org):
        return False
    if obj in text:
        return True
    # 变体写法（「坪山河湿地」对「坪山河湿地公园」）先剥通名比主干；
    # 放在通名档之前：标题连"园"字都没写全，但主干已经在，就是它。
    if _stem_in(text, name):
        return True
    noun = obj[-1:]
    if noun not in _HEAD_NOUNS or noun not in text:
        return False
    if not org_ok or not title:
        return True
    # 通名要落在**标题的景物名末尾**。官网标题的尾巴上常挂着「-深圳技术大学-
    # 新材料与新能源」这类部门/栏目后缀，得先剥掉，否则「湖」会被挤到 8 字之外；
    # 而剥完之后只看末尾 3 字，才挡得住「松山湖网球赛」（湖在中间，那是场比赛）。
    return noun in _title_head(title)[-3:]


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

#: 与地名同框的"内容垃圾页"：中小学作文库、范文站、试题站。它们标题里必有完整
#: 地名（《游深圳博物馆》），所以能过相关性判据，但正文是学生习作 —— 给链接等于
#: 把用户送错地方（2026-11-11 实测：问"深圳博物馆"的链接，第一条是"游深圳博物馆
#: 小学作文"）。这一类**既不给图也不给链接**。
_JUNK_TITLE_HINTS = (
    "作文",
    "范文",
    "读后感",
    "观后感",
    "日记",
    "周记",
    "试题",
    "练习题",
    "教案",
    "课件",
    "简历",
    "模板下载",
)


#: 与景点无关的页面：搜区域名时会被"福田区"三个字吸进来，但正文是楼盘广告/成交数据。
#: 2026-12-17 实测搜「深圳福田区 实景」前几条全是「XX楼盘测评」「二手成交」「公租房认租」，
#: 占着候选页名额把真正的景点汇总挤掉，所以按标题直接当垃圾页丢掉。
_OFFTOPIC_TITLE_HINTS = (
    "楼盘",
    "房价",
    "二手房",
    "二手成交",
    "售楼",
    "户型",
    "在售",
    "新房",
    "租房",
    "公租房",
    "认租",
    "置业",
    "楼市",
    "买房",
    "看房",
    "房产",
)


def _is_junk_title(title: str) -> bool:
    text = title or ""
    return any(hint in text for hint in _JUNK_TITLE_HINTS) or any(
        hint in text for hint in _OFFTOPIC_TITLE_HINTS
    )


def _usable_page(url: str) -> bool:
    """这个页面能不能开浏览器取图。等价于 ``_page_kind(url) == "fetch"``。

    保留这个名字是因为它被当作"页面可抓"的通俗说法在用；真正的三态判断在
    ``_page_kind`` —— 打不开但值得给链接的页面（知乎）在这里是 False，
    在 ``_page_kind`` 里是 ``"link"``。
    """
    return _page_kind(url) == "fetch"


#: 候选页的标题。链接降级时要把 `[标题](url)` 交给模型，没有标题就只能写个
#: 干巴巴的地址；而标题只在"搜索"那一步拿得到（后面 `page_images` 只给图）。
#: 用一个有上限的小字典缓存，避免长跑进程里无限增长。
_PAGE_TITLES: dict[str, str] = {}
_MAX_PAGE_TITLES = 200


def _title_head(title: str) -> str:
    """剥掉标题上的站点/栏目后缀，留下"这件事叫什么"。

    ``2024年1月1日鱼跃润湖-深圳技术大学-新材料与新能源`` → ``2024年1月1日鱼跃润湖``

    官网标题几乎都是「正文标题-部门-栏目」这种拼法，判断"这篇讲的是不是这个
    景物"必须看前半截；直接取尾巴会取到「新材料与新能源」。
    """
    text = (title or "").strip()
    if not text:
        return ""
    short = text.split("_")[0].split(" - ")[0].split("|")[0].strip() or text
    return short.split("-")[0].strip() or short


def _remember_title(url: str, title: str) -> None:
    """记下候选页标题，压成"给人看的一行"（去掉站点后缀）。"""
    if not url:
        return
    short = _title_head(title)
    if not short:
        return
    _PAGE_TITLES[url] = short[:40]
    while len(_PAGE_TITLES) > _MAX_PAGE_TITLES:
        _PAGE_TITLES.pop(next(iter(_PAGE_TITLES)))


def page_title(url: str) -> str:
    return _PAGE_TITLES.get(url, "")


#: 正文探测的小缓存。键是页面地址，值是剥过标签的正文。
#: 上限 120 条就够：一次配图最多探 2 页，长跑进程里也不会无限涨。
_PAGE_TEXT: dict[str, str] = {}
_PAGE_TEXT_MAX = 120


def _page_text_has(url: str, name: str, *, anchor: str = "") -> bool:
    """这页的**正文**有没有提到 ``name``（标题没提到时的补充判据）。

    为什么需要它：官网新闻的标题常常只写事件（「后勤保障部投放一批锦鲤」），
    真正的地点（人工湖）在正文里。用户问「深技大湖畔」时，那篇正文有 4 张
    湖照，却是全站唯一相关的一页 —— 按标题判会全军覆没。

    为什么敢放宽：这道口子只对 ``org_ok`` 的**本机构官网**开、且限量 2 页。
    域名已经担保了"这是深技大说的"，正文再担保"讲的是湖"，两层合起来
    比图搜里一条"标题含地名"的二手转载更硬。

    ``anchor``（城市/父景点）同样要在正文里出现：问「断桥残雪」时，
    官网讲西湖全景的稿子不能因为提到"西湖"就过关。
    """
    text = _PAGE_TEXT.get(url, "")
    if not text:
        try:
            response = build_session().get(url, timeout=8)
            response.raise_for_status()
            soup = BeautifulSoup(response.text, "lxml")
            for tag in soup(["script", "style", "noscript"]):
                tag.decompose()
            text = " ".join(soup.get_text(" ").split())[:20000]
        except Exception:  # noqa: BLE001 —— 附加判据，失败就当"没提到"
            text = ""
        if len(_PAGE_TEXT) >= _PAGE_TEXT_MAX:
            _PAGE_TEXT.clear()
        _PAGE_TEXT[url] = text
    if not text:
        return False
    if _place_conflict(text, name, _anchor_city(anchor)):
        return False
    if anchor and not _anchor_ok(text, anchor, name):
        return False
    return _relevant(text, name)


def _collect_pages(
    items: list[dict[str, Any]],
    name: str,
    *,
    official_only: bool,
    roots: list[str] | tuple[str, ...] = (),
    link_pool: list[str] | None = None,
    anchor: str = "",
    body_probe: list[int] | None = None,
) -> list[str]:
    """从一次搜索结果里挑出值得开浏览器看的页面。

    ``anchor`` 是父锚点（城市或上级景区）：非空时，标题里必须同时出现它才收。
    二级 point（"西湖 → 断桥"）靠这一条挡住"别的城市的同名断桥"。一级 point 传
    城市也可以，但**不强制** —— 中文标题常只写景物名（"西湖风景名胜区"不提杭州），
    硬要城市会把最好的官网页面挡在外面。

    ``roots`` 是本轮**已确认属于该机构**的根域（``sztu.edu.cn``）。页面落在这
    些域名下时，机构归属已由域名担保，标题不必再复述一遍校名 —— 见
    ``_page_matches`` 的 ``org_ok``。

    ``link_pool`` 传进来的话，**打不开**的页面（``_page_kind == "link"``）会追加到
    这个列表里，而不是混进返回值 —— 返回值只放"能开浏览器"的页面。

    **判断顺序是刻意的**：先 ``_page_matches``（标题讲的是不是这件事），再分
    「能不能抓」。反过来做的话，打不开的页面在"相关性都没确认"时就被丢掉，
    兜底链接会变成瞎给：点了打不开、内容还不沾边，比"没找到"更糟。
    """
    pages: list[str] = []
    links: list[str] = []
    for item in items:
        url = str(item.get("url") or "")
        title = str(item.get("title") or "")
        kind = _page_kind(url)
        if kind == "drop":
            continue
        if official_only and not _is_official(url):
            continue
        if any(hint in title for hint in _ADMIN_TITLE_HINTS):
            continue
        if _is_junk_title(title):
            continue
        host_root = _root_domain(url) if official_only else ""
        org_ok = bool(host_root) and host_root in roots
        if not _page_matches(
            f"{title} {url}", name, org_ok=org_ok, title=title, anchor=anchor
        ):
            # 官网里"标题没写清、正文写了"的稿子很常见：深技大后勤部那篇
            # 《后勤保障部投放一批锦鲤》正文讲的就是校园人工湖，标题里只有"锦鲤"。
            # 只看标题会把这类**唯一有实拍图的官方页**挡在门外 —— 2026-11-13
            # 实测，用户问"深技大湖畔"，回答只有一句"没图"+ 这篇的链接，
            # 而它正文里躺着 4 张湖照。
            #
            # 只对**同域官网**开这道口子，并且限量（``body_probe`` 是可变预算，
            # 每轮最多探 2 页）：多开一个页面就是多 1~3 秒，不能为了一次配图
            # 把所有候选都探一遍。
            _obj = _split_place(name)[1]
            if not (
                body_probe
                and body_probe[0] > 0
                and org_ok
                # 站内首页/栏目索引页不认正文：它必然提到这个地名（校园简介里
                # 全都有），一读就过，然后横幅被当成实拍。除非标题本身就叫这个
                # 对象（``lib.sztu.edu.cn`` 那种专站首页）。
                and not (_is_index_page(url) and _obj not in title)
                and _page_text_has(url, name, anchor=anchor)
            ):
                continue
            body_probe[0] -= 1
        # 标题先记下：打不开的页面也要能显示成 `[标题](url)`，否则给出去的
        # 是光秃秃一条地址。
        _remember_title(url, title)
        if kind == "link":
            if url not in links:
                links.append(url)
            continue
        if url not in pages:
            pages.append(url)
    if link_pool is not None:
        for url in links:
            if url not in link_pool:
                link_pool.append(url)
    return pages


def _official_pages(
    base: str,
    name: str,
    limit: int = MAX_PAGES,
    link_pool: list[str] | None = None,
    anchor: str = "",
) -> list[str]:
    """去**机构官网**找。分三层，前一层空才走下一层：

    1. ``机构 对象 官网`` —— 直接问，命中率不高但最准；
    2. ``机构 官网`` —— 只为拿到根域（``sztu.edu.cn``），从结果里的官网域名推；
    3. ``site:<根域> <对象>`` / ``site:<根域> <通名>`` —— 官网文章标题常写成
       「日期 + 湖畔」，用"人工湖"问不到、用"湖"才问得到（2026-11-11 实测）。

    为什么值得多花这两三次搜索：高校、医院、机关这类地点，**官网才是最早、
    最全的图片来源**，而它们几乎从不出现在"游记/图片"这类查询里。

    ``link_pool``：官网里的 PDF（招生简章、场馆导览）取不出实拍图，但地址本身
    对用户有用，收进这里当兜底。
    """
    org, obj = _split_place(name)
    # 纯机构名（「深圳大学」）切不出对象，``org`` 为空；但收根域时必须拿
    # 机构全名去核标题，否则「深圳大学 官网」里混进别家学校官网会把别家
    # 根域当成本机构的（2026-12-17 用户担心深圳大学/深圳技术大学混淆）。
    org_guard = org or _org_scope(name)
    keyword = obj or name
    noun = keyword[-1:] if keyword else ""

    pages: list[str] = []
    roots: list[str] = []
    queries: list[str] = []
    #: 本轮允许"按正文认页面"的次数。2 足够（官网同一件事通常就一两篇），
    #: 又不至于为了一份配图连开十个页面。
    body_probe: list[int] = [2]
    if org and obj:
        queries.append(f"{org} {obj} 官网")
    queries.append(f"{name} 官网")

    batches: list[list[dict[str, Any]]] = []
    for query in queries:
        items = _search_items(query)
        batches.append(items)
        # **先收域名、再判内容**：结果里那些"标题不沾边"的官方页（后勤发锦鲤、
        # 英语角预告）本身不能当候选，但它们把机构根域（``sztu.edu.cn``）暴露了
        # 出来 —— 后面的站内搜索就靠这个域名。丢了它，官网那一层等于没走。
        for item in items:
            url = str(item.get("url") or "")
            title = str(item.get("title") or "")
            if not _is_org_site(url):
                continue
            # 域名也必须属于**这个**机构：问"深圳技术大学人工湖"时，第一条官方
            # 结果常是「南宁师范大学师园学院·人工湖」，它的域名 gxsy.edu.cn 一旦
            # 被当成根域，后面的站内搜索就全跑到别人学校去了（实测踩过）。
            # ``_org_in`` 要求整串或漏一字（且 ≥4 字连续）：深圳技术大学 过不了
            # 深圳大学 这一关。
            if org_guard and not _org_in(title, org_guard):
                continue
            root = _root_domain(url)
            if root and root not in roots:
                roots.append(root)
    if not roots and org_guard:
        # 上面两条查询都没遇到官方域名时，才单独问一次"机构 官网"来发现根域。
        for item in _search_items(f"{org_guard} 官网"):
            url = str(item.get("url") or "")
            title = str(item.get("title") or "")
            if not _is_org_site(url):
                continue
            # 这次同样要核标题机构名：不核的话，"深圳大学 官网"返回的第一条
            # 官方结果若是别家学校（sztu.edu.cn），整个站内搜索都会跑偏。
            if not _org_in(title, org_guard):
                continue
            root = _root_domain(url)
            if root and root not in roots:
                roots.append(root)
    # **域名收齐了再挑页面**：判断"这篇官方文章讲的是不是这个地点"要靠 roots
    # （同域即本机构），边搜边挑会漏掉先出现的那批。
    for items in batches:
        for url in _collect_pages(
            items,
            name,
            official_only=True,
            roots=roots,
            link_pool=link_pool,
            anchor=anchor,
            body_probe=body_probe,
        ):
            # 只收**已验证根域**下的页面（roots 不含 gov.cn 门户、且来自
            # 标题含机构全名的结果）。``_collect_pages`` 的 official_only 宽松地
            # 放行所有官方后缀（含政府站），这里再把一道关：政府网页/别校页面
            # 不进"机构官网"这一层，免得被当成本机构的官网图。
            if _root_domain(url) not in roots:
                continue
            if url not in pages:
                pages.append(url)
        if len(pages) >= limit:
            return pages[:limit]
    for root in roots[:1]:
        # "对象 + 校园"：加这个词是为了压掉同站里**同名但不同地**的文章
        # （``site:sztu.edu.cn 湖`` 会把「松山湖·网球赛」排上来 —— 那是东莞的湖）。
        # 实测 ``site:sztu.edu.cn 人工湖 校园`` 的第一条正是「鱼跃润湖」。
        probes = [f"site:{root} {keyword} 校园"]
        if noun and noun != keyword:
            probes.append(f"site:{root} {noun} 校园")
        for query in probes:
            found = _search_items(query)
            for url in _collect_pages(
                found,
                name,
                official_only=True,
                roots=roots,
                link_pool=link_pool,
                anchor=anchor,
                body_probe=body_probe,
            ):
                if _root_domain(url) not in roots:
                    continue
                if url not in pages:
                    pages.append(url)
            if len(pages) >= limit:
                break
    return pages[:limit]


def _media_page_matches(text: str, url: str, name: str, anchor: Any) -> bool:
    """Bing 图搜命中的媒体页：标题只写到「坪山」这一级也认（2026-12-16）。

    为什么松这一档：图搜是按「深圳坪山河湿地公园」召回的，``page`` 就是那张图
    所在的那篇报道；而「夏日坪山漫游记」这类媒体标题只写片区名，要求复述全名
    会把读特/深圳新闻网/新浪/搜狐/奥一网的图文报道全挡在门外。代价控制：仍
    要求城市锚点、仍走错城否决，且至少命中地名主干前 2 字（``坪山``）。
    """
    if not _host_in(url, _MEDIA_HOSTS):
        return False
    if _place_conflict(text, name, _anchor_city(anchor)):
        return False
    if not _anchor_ok(text, anchor, name):
        return False
    stem = _place_stem(name)
    need = min(2, len(stem))
    return need > 0 and _name_hits(text, stem) >= need


def _candidate_pages(
    query: str,
    name: str = "",
    limit: int = MAX_PAGES,
    link_pool: list[str] | None = None,
    anchor: str = "",
) -> list[str]:
    """搜索候选页，挑出值得开浏览器看的几个。

    **官网排在前面**：官方站点讲的是这个地方本身，不是"顺手拍到的旅游照"；
    游记/媒体类站点留给官网没结果时兜底。给了 ``name`` 就要求标题沾边才进候选
    —— 抓页面这一步最怕"打开一篇完全不相干的稿子"，而标题是开浏览器之前唯一的信号。

    ``link_pool`` 收"打不开但确实讲这件事"的页面：知乎、小红书的图文攻略是
    这一类的主要来源（登录墙/反爬），用户自己点开能看，我们抓不到。
    """
    pages: list[str] = _official_pages(
        query, name, limit=limit, link_pool=link_pool, anchor=anchor
    )
    if len(pages) >= limit:
        return pages[:limit]

    def _extend(found: list[str]) -> bool:
        for url in found:
            if url not in pages:
                pages.append(url)
            if len(pages) >= limit:
                return True
        return False

    # **向图搜借召回**（2026-11-13）：文本搜索对「机构 + 小地名」这类组合
    # 会跑偏 —— 实测「深圳技术大学 湖畔 校园」回的是深圳政府在线和东野圭吾
    # 的小说《湖畔》，而同一批词的**图片搜索**是通的，每条结果还自带
    # ``page``（图所在的那篇文章）。于是那条官网新闻（标题只写"投放锦鲤"、
    # 正文和配图都是校内湖）就有机会被捞回来，再由 ``body_probe`` 核正文。
    #
    # 2026-12-16：大站媒体页排到文本搜索之前 —— 读特/深圳新闻网/新浪/搜狐/
    # 奥一网的图文报道正文常有大图，却不一定出现在"游记 图片"的文本结果里。
    media_pages: list[str] = []
    image_pages: list[str] = []
    for item in _bing_images(query):
        url = str(item.get("page") or "").strip()
        title = str(item.get("title") or "")
        if not url or url in pages or _page_kind(url) != "fetch":
            continue
        if _hard_skip_url(url):
            continue
        text = f"{title} {url}"
        if not (
            _page_matches(text, name, title=title, anchor=anchor)
            or _media_page_matches(text, url, name, anchor)
        ):
            continue
        _remember_title(url, title)
        bucket = media_pages if _host_in(url, _MEDIA_HOSTS) else image_pages
        if url not in bucket:
            bucket.append(url)

    if _extend(media_pages):
        return pages[:limit]

    for suffix in _PAGE_QUERY_SUFFIXES:
        found = _collect_pages(
            _search_items(f"{query} {suffix}"),
            name,
            official_only=False,
            link_pool=link_pool,
            anchor=anchor,
        )
        if _extend(found):
            return pages[:limit]

    _extend(image_pages)
    return pages[:limit]


# --------------------------------------------------------------------------- #
# 对外入口
# --------------------------------------------------------------------------- #


def find_page(
    name: str,
    city: str = "",
    *,
    official_first: bool = False,
    theme: str = "",
    shape: str = "",
    anchor: str = "",
) -> dict[str, Any] | None:
    """只要**页面**，不取图 —— 用户明说"给个链接/在哪看"时走这条。

    用户 2026-11-11 的规矩：「用户特别提出要链接时就直接给相关链接」。这时再去
    下载、过视觉闸、压缩落盘是白费时间，而且**多一层失败可能**：他本来就没要图，
    图下不下来与答案无关，却会让整条路径报"没找到"。

    选页面的顺序与取图那条链一致（机构先官网、区域先专题文章），只是终点从
    "一张图"换成"一条 URL"：

    - ``official_first`` → 官网页面（机构类的地点是它自己写的，最准）；
    - 区域 → 专题文章（``_collect_region_pages``），顺序即相关度；
    - 其余 → 图片搜索/游记的候选页，再退到"打不开但确实讲这件事"的池子。

    **不下载 ≠ 不验证相关性**：进池前都过了 ``_page_matches`` 或
    ``_collect_region_pages`` 的标题判据，所以不会把"沾边就给"的链接交出去。
    """
    name = (name or "").strip()
    if not name:
        return None
    base = name
    for part in [city, *_anchor_parts(anchor)]:
        if part and part not in base:
            base = f"{part}{base}"
    pool: list[str] = []
    pages: list[str] = []
    try:
        if official_first:
            pages = _official_pages(
                base, name, limit=MAX_PAGES, link_pool=pool, anchor=anchor
            )
        if not pages:
            if (shape or need_shape(name)) == "region":
                for query in _region_queries(base, theme):
                    for url in _collect_region_pages(
                        _search_items(query),
                        name,
                        city=city,
                        theme=theme,
                        link_pool=pool,
                    ):
                        if url not in pages:
                            pages.append(url)
                    if len(pages) >= MAX_PAGES:
                        break
            else:
                pages = _candidate_pages(base, name, link_pool=pool, anchor=anchor)
    except Exception:  # noqa: BLE001 —— 附加功能，拿不到就当没有
        pass

    for url in _prefer_readable_pages(pages + pool):
        # 只认 https：前端链接白名单只放行 https，给个 http 过去等于死链。
        if not url.startswith("https://"):
            continue
        if _is_guide_url(url):
            # 排到这里的只剩"怎么用这个网站"的教程页 —— 用户要的是"这个地方的
            # 链接"，交一篇《认识图书馆门户网站》的视频页不合用。站点首页比他更
            # 想看的东西都在这儿，退到首页。
            root = _site_root(url)
            return {
                "url": root,
                "title": page_title(root) or name,
                "count": None,
                "reason": "page",
            }
        return {
            "url": url,
            "title": page_title(url) or name,
            "count": None,
            "reason": "page",
        }
    return None


#: "怎么用这个网站/这个馆"的页面：招生简章、使用指南、视频导览。
#: 它们确实讲这家机构，但**没在讲这个地方本身** —— 用户要"深圳大学图书馆的链接"，
#: 交一篇《认识图书馆门户网站》的视频教程页是不合用的（2026-11-11 实测命中）。
_GUIDE_URL_HINTS = (
    "/video",
    "/shipin",
    "guide",
    "/help",
    "使用指南",
    "导览",
    "操作说明",
)


def _prefer_readable_pages(urls: list[str]) -> list[str]:
    """把"怎么用"这类教程页沉底，保持其余页面的原有顺序（即相关度）。

    只调顺序、不删条目：万一只有教程页可用，给一条总比一条不给好（``find_page``
    在只剩教程页时会退到站点的首页）。
    """
    head: list[str] = []
    tail: list[str] = []
    for url in urls:
        if _is_guide_url(url):
            tail.append(url)
        else:
            head.append(url)
    return head + tail


def _is_guide_url(url: str) -> bool:
    low = url.lower()
    return any(hint in low for hint in _GUIDE_URL_HINTS)


def _site_root(url: str) -> str:
    """``https://www.lib.szu.edu.cn/help/guide/videos/02`` → ``https://www.lib.szu.edu.cn/``

    只换路径、不换域名：库的站点和学校站点是两个站，退到学校首页就答错了。
    """
    parsed = urlsplit(url)
    if not parsed.netloc:
        return url
    return f"{parsed.scheme}://{parsed.netloc}/"



def official_pages(name: str, city: str = "", limit: int = MAX_PAGES) -> list[str]:
    """谈这个地点的**机构官网**页面（URL 列表，按相关度）。

    给 ``poi_info`` 用：机构类地点的开放时间、预约方式、馆藏说明，官网一手的
    比聚合站二手的好，所以这些页面要排在候选最前面读（2026-11-11 用户要求）。
    """
    base = f"{city}{name}" if city and city not in name else name
    try:
        return _official_pages(base, name, limit=limit)
    except Exception:  # noqa: BLE001 —— 附加功能，拿不到就当没有
        return []


def _photo_from_url(
    src: str,
    name: str,
    page: str = "",
    thumb: str = "",
    demand: dict[str, Any] | None = None,
    index: int = 0,
) -> tuple[dict[str, Any] | None, str]:
    """下载一张图、**看一眼它到底是什么**，再决定要不要。

    原图太大（>3MB，帖子里常见）时改用 Bing 的缩略图顶上：那张一定小、一定快，
    分辨率虽降到 1000px 级，放进聊天卡片里看不出来。

    **官方页**额外开 ``shrink``：官网正文图是编辑器传的原图（实测 10662×5584 /
    28MB），按 3MB 拒掉等于白走一趟官网；缩到 1920px 就够聊天卡片用。

    **视觉判定（2026-11-11）**：下载完先让 ``_vision`` 标注，地图/手绘/截图/徽标/
    拼图一律不发 —— 官网的**校园导览图**被当成"图书馆外景"发出去，就是这么来的。
    需求（要湖、要夜景）由 ``demand`` 传；不传就从地名里推断。
    判定服务不可用时 ``fits`` 返回 True，行为与改造前一致。
    """
    local, image_error = _images.localize(
        src,
        allow_any=True,
        shrink=_is_official(page) if page else False,
        # 同站图片放行：这个页面我们已经打开过，取它的图不扩大访问面。
        # 校园网里 ``www.sztu.edu.cn`` 常解析到 10.x 内网地址，只按公网判会把
        # 官网图全判死（2026-11-13 实测：4 张候选全是"host not allowed"）。
        trusted_host=_host(page) if page else "",
    )
    if not local and thumb and "too large" in (image_error or ""):
        local, image_error = _images.localize(
            thumb, allow_any=True, trusted_host=_host(page) if page else ""
        )
    if not local:
        return None, image_error or "ImageError"

    tags = _vision.describe(local)
    wanted = demand if demand is not None else _vision.demand_from_name(name)
    ok, why = _vision.fits(tags, wanted)
    if not ok:
        return None, f"视觉判否：{why}"

    page_host = _host(page) or _host(src) or "网页"
    return (
        {
            "url": local,
            "source": f"网页（{page_host}）",
            "origin": src,
            "caption": name,
            "credit": f"图片来自公开网页 {page_host}，仅用于行程参考",
            # 溯源三件套：出问题时能答"这张出自哪篇文章的第几幅"。**不参与判重**
            # —— 同一张图会从百科、帖子、图搜三处进来，来源不同、图是同一张；
            # 判重必须凭图片本身，凭来源会漏。
            "page": page,
            "page_title": page_title(page) if page else "",
            "page_index": int(index or 0),
            # 标签只用于排查"这张为什么被留下"，不进前端
            "tags": tags or None,
        },
        "",
    )


#: 一页里最多送几张去视觉判定。判定 1~3 秒/张（并发 4 路），再多就是拿时间
#: 换一个大概率不存在的更好候选。
_VISION_PROBES = 4

#: 最多试几个帖子组。头名组判否要往后看，但不能把 12 条候选全试一遍 ——
#: 三组约等于"给两次补救机会"，再往后收益断崖式下降。
_MAX_PAGE_GROUPS = 3


def _photo_from_many(
    candidates: list[dict[str, Any]],
    name: str,
    page: str,
    demand: dict[str, Any] | None = None,
    budget: int = _VISION_PROBES,
    *,
    accept_first: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    """一页里好几张合格大图时，用视觉判定挑出**唯一**那张符合需求的。

    这是在给"同帖多图就降级给链接"那条规则松绑：以前 5 张图里明明有一张是湖，
    也只能把整页链接交出去。现在能挑出来 —— 但默认**只有恰好一张**符合才发；
    两张以上仍降级，因为那正是"分不清哪张才是它"（用户 2026-11-10 定的尺度）。

    ``accept_first=True`` 是给**机构官网**的例外（用户 2026-12-17 定：官网图片
    「绝对可信」）：官网页面上的图就是这个地方的图，好几张都合格时不必再纠结
    哪张才是它，按 ``pick_images`` 的顺序（面积从大到小）取第一张即可，不再
    因为"分不清"降级交链接。视觉形态闸仍保留（官网上的导览图/拼图/徽标
    依旧不能当实拍发）。

    ``candidates`` 是候选**项**（带 ``src``/``thumb``/``page``），不是裸 URL：
    原图下载失败时还要靠 ``thumb`` 顶上。
    """
    probes = [
        item
        for item in candidates
        if isinstance(item, dict) and str(item.get("src") or "").startswith("http")
    ][: max(1, int(budget or _VISION_PROBES))]
    if not probes:
        return None, "网页图片：这一页没有可下载的候选"

    def _one(pair: tuple[int, dict[str, Any]]):
        index, item = pair
        return _photo_from_url(
            str(item["src"]),
            name,
            str(item.get("page") or page),
            str(item.get("thumb") or ""),
            demand=demand,
            index=index,
        )

    indexed = list(enumerate(probes))
    if len(indexed) == 1:
        photo, error = _one(indexed[0])
        if not photo:
            return None, error
        # 唯一候选也要过闸：这一页里恰好只有它对得上，不代表用户没看过它
        keep, why = photo_gate.check(photo)
        return (photo, "") if keep else (None, f"这一页的图刚给过（{why}）")

    with ThreadPoolExecutor(max_workers=min(2, len(indexed))) as pool:
        results = list(pool.map(_one, indexed))
    matched = [photo for photo, _error in results if photo]
    # 先过闸再判"是不是恰好一张"：判重之后只剩一张，仍然是"能确定"的
    matched = [photo for photo in matched if photo_gate.check(photo)[0]]
    if len(matched) == 1:
        return matched[0], ""
    if matched and accept_first:
        return matched[0], ""
    if not matched:
        reasons = [error for _photo, error in results if error]
        detail = "；".join(dict.fromkeys(reasons))[:90]
        return None, f"网页图片：这一页 {len(probes)} 张候选都不符合（{detail}）"
    return None, f"网页图片：这一页有 {len(matched)} 张都符合，无法确定哪张才是它"


def _pick_with_tiers(
    items: list[dict[str, str]],
    name: str,
    city: str,
    *,
    limit: int,
    anchor: Any,
) -> list[dict[str, str]]:
    """锚点由严到松挑候选：`城市+父景点` → `父景点` → `不设锚点`。

    为什么不是一档到底：著名景点（故宫、西湖）的图片标题几乎不写城市，
    硬要"北京"会把整页结果清空；而同名观光点（断桥残雪）又必须要求父景点。
    先严后松，两类都能拿到图 —— 松的那一档只在严的那档**一条都没有**时才启用。
    """
    parts = _anchor_parts(anchor)
    tiers: list[Any] = [anchor]
    if len(parts) > 1:
        tiers.append(parts[-1])
    if parts:
        tiers.append("")
    for tier in tiers:
        picked = pick_search_results(items, name, city, limit=limit, anchor=tier)
        if picked:
            return picked
    return []


def _from_search(
    base: str,
    name: str,
    city: str = "",
    demand: dict[str, Any] | None = None,
    *,
    anchor: str = "",
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """图片搜索：先按"城市+地名"问，问不出来再退回"地名"单独问。

    返回 ``(照片, 说明, 无法定夺的原帖)``，后两者最多一个非空。

    为什么要退这一步：带城市不是万能药。``香港陆佑堂`` 几乎没人这么写，
    加了前缀反而把 Bing 带偏（实测 0 条可用）；而 ``陆佑堂`` 单独问就能拿到
    百度百科的图集。反过来 ``星光大道`` 单独问会命中央视同名节目 —— 所以
    **带城市的查询永远排在前面**，退到地名只是补救，不是等价替换。

    **筛选而不是一问定生死（2026-11-11 方案A）**：头名那张判否（地图 / 没水 /
    白天）时继续往后看，不再"选中就发" —— 一张手绘地图曾经把后面真正的实拍
    全挡住。但头名**组里多张都符合**时仍然降级给链接，不换帖再猜：那才是用户
    说的"换个帖子碰运气"。
    """
    queries: list[str] = []
    # 有明确主题词时，**带主题的查询排最前**：否则"福田区夜景"这一路搜回来的
    # 全是白天的图，视觉闸只能一张张判否，最后一无所获。查询词是唯一能
    # 表达"我要夜里那张"的手段（百科/高德的代表图永远是白天）。
    if demand and demand.get("time") == "night":
        for query in (f"{base} 夜景", f"{name} 夜景"):
            if query not in queries:
                queries.append(query)
    # **不给查询硬加「实景」**（2026-11-13）：实测「深圳技术大学图书馆 实景」
    # 会被 Bing 放宽成"深圳城市风光"，35 条全是 699pic 素材与携程攻略；
    # 去掉后缀反而头一条就是招生网的图书馆页。视觉闸本来就负责剔掉"不是照片"，
    # 查询词再加它只会把结果带偏 —— 这是"Edge 有图、工具没图"的主因。
    for query in (base, name):
        if query and query not in queries:
            queries.append(query)

    # **锚点分档，由严到松**：见 ``_pick_with_tiers``。著名景点的图片标题
    # 几乎不写城市（「日出时的故宫有多美」），硬要"北京"会清空整页结果。
    # **机构/校园先开浏览器**（2026-11-13）：这类名字是"机构 + 小地名"，
    # 文字搜索会把小地名当独立关键词，搜回同名的小说、别处的同名点位。
    # 浏览器里的图片频道按整句理解，第一屏基本就是校内/馆内实拍 —— 用户原话
    # 「edge 浏览器出的图前几张通常是没问题的」。
    prefer_browser = _looks_institutional(name, city)

    last_error = ""
    for query in queries:
        items = _image_items(query, prefer_browser=prefer_browser)
        if not items:
            last_error = "图片搜索：没有结果"
            continue
        picked = _pick_with_tiers(
            items, name, city, limit=_SEARCH_LIMIT, anchor=anchor
        )
        if not picked and not prefer_browser and browser_images_available():
            # HTTP 回来一堆图，却一条都不沾边（实测「深圳技术大学 人工湖」：
            # 35 条全是别的学校的湖）。换浏览器再搜一次同一句 —— 这就是用户
            # 在 Edge 里看到的那一页，还不行才算"确实没有"。
            alt = _browser_images(query)
            if alt:
                picked = _pick_with_tiers(
                    alt, name, city, limit=_SEARCH_LIMIT, anchor=anchor
                )
        if not picked:
            last_error = "图片搜索：结果与地点名不沾边"
            continue
        for page, group in group_by_page(picked)[:_MAX_PAGE_GROUPS]:
            # 图搜命中的页面**属于目标机构自己的官网**时同样「绝对可信」
            # （2026-12-17）：多张都合格时取相关性最高的第一张，不再判"分不清"。
            # 这里必须过 ``_own_official_page`` 而不是只看 ``_is_official``：
            # 政府门户（gov.cn）或别家学校的官网里混进同名/相近校名的图时，
            # 不能当成本机构的官网图来"取第一张"。视觉形态/需求闸照常逐张判。
            photo, error = _photo_from_many(
                group,
                name,
                page,
                demand,
                accept_first=_own_official_page(
                    page,
                    name,
                    title_hint=str((group[0] if group else {}).get("title") or ""),
                ),
            )
            if photo:
                return photo, "", None
            if len(group) >= _MAX_IMAGES_PER_POST:
                # 头名组多图且挑不出唯一一张 → 按约束给链接，不换帖再猜
                head = group[0]
                return (
                    None,
                    error,
                    {
                        "url": str(head.get("page") or ""),
                        "title": str(head.get("title") or ""),
                        "count": len(group),
                    },
                )
            last_error = error or last_error
    return None, last_error or "图片搜索：没有结果", None


def image_size(head: bytes) -> tuple[int, int]:
    """从图片**文件头**读出 ``(宽, 高)``；读不出来返回 ``(0, 0)``。

    为什么不用浏览器给尺寸：``page_images`` 靠 Playwright，而 Playwright 是
    **可选依赖**（``requirements-web.txt``，不装项目照跑）。官网的文章图几乎都
    躺在静态 HTML 的 ``<img>`` 里，没道理因为"本机没装浏览器"就把整条官网图片
    链路废掉。头部解析不下载整张图，前 256KB 就够。

    只认四种常见格式：PNG / JPEG / GIF / WEBP。别的返回 0，交给上层当"不知道"。
    """
    if not head or len(head) < 16:
        return 0, 0
    if head[:8] == b"\x89PNG\r\n\x1a\n" and len(head) >= 24:
        return (
            int.from_bytes(head[16:20], "big"),
            int.from_bytes(head[20:24], "big"),
        )
    if head[:6] in (b"GIF87a", b"GIF89a") and len(head) >= 10:
        return (
            int.from_bytes(head[6:8], "little"),
            int.from_bytes(head[8:10], "little"),
        )
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
        chunk = head[12:16]
        if chunk == b"VP8X":
            width = int.from_bytes(head[24:27], "little") + 1
            height = int.from_bytes(head[27:30], "little") + 1
            return width, height
        if chunk == b"VP8L" and len(head) >= 25:
            bits = int.from_bytes(head[21:25], "little")
            return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
        return 0, 0
    if head[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(head):
            if head[index] != 0xFF:
                index += 1
                continue
            marker = head[index + 1]
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                index += 2
                continue
            segment = int.from_bytes(head[index + 2 : index + 4], "big")
            if segment <= 0:
                return 0, 0
            # SOF0..SOF3 / SOF5..SOF7 / SOF9..SOF11 / SOF13..SOF15 都带尺寸
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                return (
                    int.from_bytes(head[index + 7 : index + 9], "big"),
                    int.from_bytes(head[index + 5 : index + 7], "big"),
                )
            index += 2 + segment
    return 0, 0


#: 静态 HTML 里每页最多探多少个 ``<img>``。2026-12-16 实测：政府页前 6 张是
#: 5 个 30px 图标 + 1 张站点模板图，真正的正文图排在第 10~13 张 —— 只看前 6 个
#: 等于永远看不见正文图。上限提到 24，按批探、探够就停。
_STATIC_IMAGE_PROBES = 24
#: 探到这么多张"像正文配图"的大图就停，别把页脚/推荐位也探完。
_STATIC_PHOTO_TARGET = 8
#: 每批并发探几个（保持 4 路左右，够快也不至于把目标站打爆）。
_STATIC_PROBE_BATCH = 6
_SIZE_PROBE_BYTES = 256 * 1024


def _static_photo_size_ok(width: int, height: int) -> bool:
    """探到的尺寸够不够当正文配图（用区域那档高度，静态图同时供区域图集用）。"""
    if width < MIN_WIDTH or height < _REGION_MIN_HEIGHT:
        return False
    ratio = width / height if height else 0
    return MIN_RATIO <= ratio <= MAX_RATIO


def _probe_image_size(http: Any, url: str) -> tuple[int, int]:
    """流式读一点就判尺寸；拿不到返回 ``(0, 0)``。"""
    try:
        response = http.get(url, timeout=TIMEOUT, stream=True)
    except Exception:  # noqa: BLE001
        return 0, 0
    try:
        if getattr(response, "status_code", 200) >= 400:
            return 0, 0
        buffer = b""
        for chunk in response.iter_content(chunk_size=16 * 1024):
            if not chunk:
                continue
            buffer += bytes(chunk)
            width, height = image_size(buffer)
            if width and height:
                return width, height
            if len(buffer) >= _SIZE_PROBE_BYTES:
                break
        return image_size(buffer)
    except Exception:  # noqa: BLE001
        return 0, 0
    finally:
        closer = getattr(response, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # noqa: BLE001
                pass


def _static_page_images(url: str) -> tuple[list[dict[str, Any]], str]:
    """**不开浏览器**，只读静态 HTML 里的 ``<img>``，并探出真实尺寸。

    这是 ``page_images`` 的降级：本机没装 Playwright（可选依赖）时，官方文章页
    的图照样在 HTML 里，能读出来就不该报"这页没图"。尺寸探不出来的一律丢掉 ——
    没有尺寸就没有"够不够大、是不是长条拼图"的判据，宁可不给。
    """
    try:
        http = build_session()
        response = http.get(url, timeout=TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}"
    if getattr(response, "status_code", 200) >= 400:
        return [], f"HTTP {response.status_code}"
    try:
        # 官网常不声明 charset，requests 会退到 ISO-8859-1，中文全成乱码。
        # 配图只按 URL 走，正文乱码不影响；但 apparent_encoding 让"跳过广告图"
        # 这类按字判断的规则也能用上。
        encoding = getattr(response, "apparent_encoding", None)
        if encoding:
            response.encoding = encoding
        html = response.text
    except Exception as exc:  # noqa: BLE001
        return [], f"{type(exc).__name__}"
    if not html:
        return [], "EmptyBody"

    soup = BeautifulSoup(html, "lxml")
    sources: list[str] = []
    for node in soup.find_all("img"):
        src = str(node.get("src") or node.get("data-src") or "").strip()
        if not src or src.startswith("data:"):
            continue
        absolute = urljoin(url, src)
        if not absolute.startswith(("http://", "https://")):
            continue
        if _skipped_url(absolute) or absolute in sources:
            continue
        sources.append(absolute)

    if not sources:
        return [], "NoImages"

    # 分批往下探，直到攒够 ``_STATIC_PHOTO_TARGET`` 张"像正文配图"的大图。
    # 图标/站标虽然探得出尺寸，但不占名额 —— 否则它们又把正文图挤出前 6 个。
    limit = min(len(sources), _STATIC_IMAGE_PROBES)
    images: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        cursor = 0
        while cursor < limit and len(images) < _STATIC_PHOTO_TARGET:
            batch = sources[cursor : min(cursor + _STATIC_PROBE_BATCH, limit)]
            cursor += len(batch)
            sizes = list(pool.map(lambda item: _probe_image_size(http, item), batch))
            for src, (width, height) in zip(batch, sizes):
                if width and height and _static_photo_size_ok(width, height):
                    images.append({"src": src, "w": width, "h": height})
    return images, "" if images else "NoImages"


def _photo_from_page(
    page: str,
    name: str,
    *,
    official: bool | None = None,
    demand: dict[str, Any] | None = None,
    browser: bool = False,
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """在**一个**页面里取图：``(照片, 说明, 降级链接)``，三者最多一个非空。

    ``pick_images(limit=3)`` 会把"这一页到底有几张"抹平，所以传
    ``len(images)`` —— 数出来的数量才是"能不能确定"的依据。

    多图时不再一刀切降级（2026-11-11）：先交给视觉判定，能挑出**唯一**一张就发；
    挑不出才把链接交出去。校园风光页、招生网图文页都是这样，以前整页作废。
    """
    # **配图路径默认不开浏览器**（2026-11-11 改）：官网、门户、百科的文章图本来就在
    # HTML 里，读一遍 1~2 秒；开一次浏览器是 5~8 秒，而一条配图链要过两三个页面，
    # 实测"市民中心夜景"因此从 12 秒涨到 57 秒。
    # 多拿到的东西很有限：搜狐那种 ``data-src`` 懒加载页，浏览器也读不到正文大图
    # （拿到的是 300×200 的裁切缩略图，过不了尺寸闸）。真正的 SPA 站（小红书、
    # 知乎）本来就在 ``_NO_FETCH_HOSTS`` 里，开浏览器也是登录墙。
    #
    # **但机构官网是例外**（2026-11-13）：高校/图书馆的站点越来越多是 JS 渲染，
    # 静态 HTML 里一张 ``<img>`` 都没有 —— 实测 ``lib.sztu.edu.cn`` 静态 0 张、
    # 浏览器 56 张（含 1920×880 的馆舍实拍）。这不是"懒加载慢半拍"，是"不跑 JS
    # 就没有正文"。所以官网这一层允许回落到浏览器，且**只在静态为空时**才付这
    # 3~4 秒 —— 静态能拿到就一步都不多走。
    images = _static_page_images(page)[0]
    if not images and browser:
        browser_images, _browser_error = page_images(page)
        images = browser_images or []
    if not images:
        return None, "网页图片：页面里没有可用的实拍大图", None
    is_official_page = _is_official(page) if official is None else official
    # 只有**目标机构自己的官网**才享「多张合格取第一张」（2026-12-17 收紧）：
    # 官方直抓路径的 ``official=True`` 来自已验根的官网页面（见
    # ``_official_pages`` / ``_from_pages``）；其余页面（图搜召回的官网页、
    # 政府门户、别的学校站）逐字过 ``_own_official_page``：域名属机构站点、
    # 名字带机构全名、页面标题也含这个全名。
    trusted_official = bool(is_official_page) and (
        official is True or _own_official_page(page, name)
    )
    picked = pick_images(images, limit=len(images))
    if len(picked) >= _MAX_IMAGES_PER_POST:
        # **官网首页的图要往后多看几张**（2026-11-13 实测）：图书馆首页的轮播
        # 前四张是活动海报（视觉判否：示意图/截图），真正的馆舍照排在第五张。
        # 只探前 4 张时整页作废，用户看到的是"找不到图"，而那一页里明明有。
        # 官网是我们自己确认过的站点，多看几张的误判成本最低。
        photo, note = _photo_from_many(
            [{"src": src, "page": page} for src in picked],
            name,
            page,
            demand,
            budget=8 if is_official_page else _VISION_PROBES,
            # 机构官网：多张都合格时按顺序取第一张，不再"分不清"降级给链接
            accept_first=trusted_official,
        )
        if photo:
            return photo, "", None
        link: dict[str, Any] = {
            "url": page,
            "title": page_title(page),
            "count": len(picked),
        }
        # 机构官网的多张候选**全部**被视觉闸判否（如首页是人物/室内/物品新闻图），
        # 不是「几张都合格、分不清哪张」。留一个内部标记，让上层把它当兜底链接
        # 继续试下一张官网页、百科、高德和其余来源；否则会把官网第一页的新闻图
        # 当成最终结论，明明高德有校园实拍也不给用户看。
        if trusted_official:
            link["_all_rejected"] = True
        return (
            None,
            note,
            link,
        )
    if not picked:
        # 官方文章里常见"多张照片拼成一条长图"（实测 1170×2532 的拼图），
        # 尺寸判据把它排除在外 —— 这恰恰是**不能当某一张用**的图。
        # 但页面本身值得给：机构官网讲这个地方，比"没找到"有用得多。
        if official is None:
            official = _is_official(page)
        link = (
            {"url": page, "title": page_title(page), "count": 0, "reason": "official_page"}
            if official
            else None
        )
        return None, "网页图片：官网有这一页，但配图是一张拼图/无法对应到单个场景", link
    photo, image_error = _photo_from_url(picked[0], name, page, demand=demand)
    if photo:
        keep, why = photo_gate.check(photo)
        if keep:
            return photo, "", None
        return None, f"网页图片：这张刚给过（{why}）", None
    return None, f"网页图片：{image_error or '候选不可用'}", None


def _blocked_link(
    pool: list[str],
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """把「搜到了、但打不开」的页面做成兜底链接（三档出口的第三档）。

    **只取第一条**：后面几条基本是同义重复（同一篇攻略在几个站转载），给一屏
    链接不如给一条最相关的 —— 候选池本身已按搜索相关性排过序。

    **只接受 https**：``travel.py`` 那侧和前端白名单都只放行 https，给个 http
    过去等于死链。

    ``count`` 是 ``None`` 而不是 0：这页从来没打开过，不知道里面有几张图。
    写成 0 会让下游误以为"打开了、只有零张"。
    """
    url = next((u for u in pool if u.startswith("https://")), "")
    if not url:
        return None, "", None
    return (
        None,
        "网页图片：搜到了这一页，但打不开（登录墙/反爬），没有取到图",
        {"url": url, "title": page_title(url), "count": None, "reason": "blocked"},
    )


def _from_pages(
    base: str,
    name: str,
    *,
    official_first: bool = False,
    demand: dict[str, Any] | None = None,
    anchor: str = "",
    allow_browser: bool = False,
) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
    """抓帖子兜底；页里合格大图多时先让视觉挑一张，挑不出才交链接。

    ``official_first=True`` 时只走 ``_official_pages``（机构官网），不去搜游记 ——
    给"学校、博物馆、图书馆"这类地点用：官网是唯一的一手图源，别的都是二手。

    **优先级是「打开看过」压过「没打开」**：官网页面上的图全被判否、只能交链接
    （``official_link``）比"知乎那页打不开"（``blocked``）信息量大得多，所以先给
    前者。两者都只是兜底，一张图都没发出去。官网一页多张都合格时已由
    ``_photo_from_many(accept_first=True)`` 直接取第一张，不再落到这里。
    """
    pool: list[str] = []
    pages = (
        _official_pages(base, name, link_pool=pool, anchor=anchor)
        if official_first
        else _candidate_pages(base, name, link_pool=pool, anchor=anchor)
    )
    last_error = ""
    official_link: dict[str, Any] | None = None
    rejected_error = ""
    for page in pages:
        # 官网这一层允许"静态为空时开浏览器"（见 ``_photo_from_page(browser=)``）：
        # 高校/图书馆站点普遍是 JS 渲染，不跑 JS 读不到任何正文图。
        # ``official=True`` 只给 ``official_first``：``_official_pages`` 返回的
        # 页面都已验过根域归属（根域来自标题含机构全名的官方结果，且排除
        # gov.cn 政府门户），可放心享"官网绝对可信"；普通路径不传，逐页按
        # ``_own_official_page`` 严格判。
        photo, error, link = _photo_from_page(
            page,
            name,
            demand=demand,
            browser=allow_browser,
            official=True if official_first else None,
        )
        if photo:
            return photo, "", None
        all_rejected = bool(link and link.get("_all_rejected"))
        if (
            link
            and int(link.get("count") or 0) >= _MAX_IMAGES_PER_POST
            and not all_rejected
        ):
            # 这一页好几张、视觉也挑不出唯一那张 —— 立刻降级，别换页再猜
            return None, error, link
        if link and official_link is None:
            official_link = link
            if all_rejected and error:
                rejected_error = error
        if error and not all_rejected:
            last_error = error
    if official_link:
        return (
            None,
            rejected_error
            or "网页图片：官网有这一页，但配图是一张拼图/无法对应到单个场景",
            official_link,
        )
    blocked = _blocked_link(pool)
    if blocked[2]:
        return blocked
    if not pages and not last_error:
        return None, "网页图片：没搜到可读的页面", None
    if last_error:
        return None, last_error, None
    return None, "网页图片：页面里没有可用的实拍大图", None


#: 区域图集默认给几张。2026-11-11 用户定："用户需要多张/多张图片时，默认是 5 张"。
DEFAULT_REGION_PHOTOS = 5

#: 单个**具体地点**明确要“更多图片”时，一次最多交付几张（2026-12-17 第一阶段）。
#: 先放在 10 张验证候选池、视觉闸与耗时，再决定是否提到 20~30。
SINGLE_POINT_MAX = 10

#: **一个页面最多取几张**。用户的原话是"每个节点最多只能取两张，然后往下取图"——
#: 节点在这里就是"一篇文章/一个页面"。取两张的理由：同一篇攻略里的图风格重复度高，
#: 第三张开始基本是同机位换角度，对"看看这片区"没有新增信息，却要多付一次视觉判定。
_MAX_PER_REGION_PAGE = 2

#: 单点“更多图片”模式下每页最多取几张（2026-12-17）。常规 2 张是为了避免
#: 一页重复；明确要 10 张时同一篇图集/图搜页里允许取 4 张，否则 24 条候选
#: 集中在两三个页面里会只凑出 4 张。
_MULTI_PAGE_LIMIT = 4

#: **一个地点要多张时，网页这一层最多给几张**（不含首图）。用户 2026-11-13：
#: "明明有那么多图片来源，Edge 浏览器有很多图，却给不出图" —— 旧值 2 是
#: "每个节点最多两张"那条例的外推，但它把"我全都要"压成了"只多一张"。
#: 现在放成 4：首图 1 + 网页 4 = 默认的 5 张，一层就够，不必再等第二层。
#: 页内仍然最多 2 张（同一篇文章的同机位图重复度高），靠多开页面凑数。
_MULTI_MAX = 4

#: 区域通道最多**开出图**的专题页数（每页最多 2 张，3 页 × 2 = 6 张才够默认 5 张）。
#: 第一页静态拿不到图时才会开浏览器，后两页静态读（约 1~3 秒/页）。
#: 注意这是"有产出的页"上限，不是"打开过的页"上限 —— 见 ``_REGION_PAGE_TRIES``。
_REGION_PAGES = 3

#: 区域通道最多**打开**几个候选页（含一张图都拿不到的页）。2026-12-17 实测
#: 「福田区」：前 3 页里第 1 页是纯文字列表（浏览器兜底后仍 0 张），后两页各 2 张 →
#: 只凑到 4 张。0 张的页白占一个名额，后面的攻略页根本没轮到。所以 0 张不算产出，
#: 继续看下一个候选；候选池也相应多收几页。上限仍是有限值：每多开一页都是一次
#: 视觉判定（甚至一次 5~8 秒的浏览器渲染）。
_REGION_PAGE_TRIES = 5

#: 「一个地点要多张」（多机位）时最多看几个页面。三页是为了**容错**：这一层
#: 全是静态读（1~2 秒/页），前两页常见"打不开/正文是懒加载"（政府站证书、
#: 搜狐 data-src），多备一页比多付一次浏览器划算。累计张数仍受
#: ``_MAX_PER_REGION_PAGE`` 约束 —— 页多不等于图多。
_MULTI_PAGES = 3

#: 单点“更多图片”模式下网页翻页最多看几页（每页最多 ``_MULTI_PAGE_LIMIT`` 张）。
#: 比常规多一页：图搜拿不全时还有文章页兜底，但仍是有限值。
_MULTI_PAGES_WIDE = 4

#: 问答页沉底。搜狗问问、百度知道这类页面在"哪里看"这类查询里排得很靠前，
#: 但里面是零散回答、几乎不配图 —— 先开它们等于白等 2~3 秒才轮到真正的文章页。
_QA_URL_HINTS = ("wenwen.", "zhidao.", "/wenda/", "/ask/", "answers.")

#: 区域图集的尺寸下限（比地点低一档）。实测本地宝攻略页的配图统一是 500×200 的
#: 横幅 —— 那是为"列表页和正文共用一套版式"做的，不是缩略图。按地点的 480×300
#: 判，整页一张都进不来。降高度而不是降宽度：宽度 480 仍然是"小图"的分界，
#: 而 200 高的横图在聊天里并排看完全够。
_REGION_MIN_WIDTH = MIN_WIDTH
_REGION_MIN_HEIGHT = 180


def _region_queries(base: str, theme: str) -> list[str]:
    """区域/主题需求的查询词：**带意图，且不出现"图片"**。

    为什么不能直接搜「福田区 夜景」：搜索引擎把它当**素材词**，图片频道返回的是
    卖这张图的人（699pic / veer / vcg，标题里塞满关键词，按密度排必然霸榜）。
    加上"哪里看 / 打卡地 / 攻略"之后，意图分类会切到"攻略内容"，本地宝、马蜂窝
    那类真去拍过的页面才排得上来。这一步比事后筛素材站更前置 —— 素材站是被
    拦掉了，但拦完之后候选池只剩空的。

    没给主题时（"福田区图片"）不能搜「实景」：2026-12-17 实测「深圳福田区 实景」
    前几条是政府新闻、楼盘测评、二手成交，真正的景点汇总在「景点推荐 / 有什么
    好玩 / 攻略」里。所以先用明确带"去哪儿玩"意图的词，把房源和新闻挤出去。
    """
    topic = (theme or "").strip()
    if not topic:
        return [f"{base} 景点推荐", f"{base} 有什么好玩", f"{base} 攻略"]
    return [f"{base} {topic} {tail}" for tail in ("哪里看", "打卡地", "攻略")]


#: 主题词的近义写法。只用来判断"这页讲的是不是这个主题"，不进查询词。
#: 中文攻略标题很少写"福田区夜景"，写的是"深圳夜游打卡指南""灯光秀观赏点"——
#: 所以按整串比对会把图最多的那几篇挡在外面。
_THEME_ALIASES = {
    "夜景": ("夜景", "夜色", "夜游", "夜拍", "灯光", "灯光秀", "晚上", "深夜"),
    "日落": ("日落", "夕阳", "黄昏", "傍晚", "余晖"),
    "雪景": ("雪景", "下雪", "雪后", "冰雪"),
    "秋景": ("秋景", "秋天", "赏秋", "红叶", "银杏"),
}


def _theme_ok(text: str, theme: str) -> bool:
    """这页的标题沾不沾这个主题（``theme`` 为空时一律算沾）。"""
    if not theme:
        return True
    if theme in text:
        return True
    return any(word in text for word in _THEME_ALIASES.get(theme, ()))


def _region_core(name: str) -> str:
    """``福田区`` → ``福田``。图片搜索的标题里很少写"区"字（"深圳福田夜景"）。

    ``_relevant`` 要求"名字整串连续命中"，拿"福田区"去比"深圳福田夜景"只有
    "福田"两字，直接判否 —— 图搜这一档会变成永远空手。
    """
    text = _norm_name(name)
    # **长尾优先**：``新区``/``片区`` 是先匹配"区"就会被切错一个字的
    # （「龙岗区大鹏新区」→「龙岗区大鹏新」），所以按长度倒序试。
    for tail in sorted(_REGION_TAILS, key=len, reverse=True):
        if text.endswith(tail) and len(text) > len(tail):
            return text[: -len(tail)]
    return text


def _from_region_search(
    base: str,
    name: str,
    *,
    city: str = "",
    theme: str = "",
    demand: dict[str, Any] | None = None,
    want: int = DEFAULT_REGION_PHOTOS,
) -> tuple[list[dict[str, Any]], str]:
    """区域图集的第二档：图片搜索。``(照片, 说明)``。

    **为什么排在专题页后面**：图搜对"区域 + 氛围"这类无主体查询，返回的大头是
    素材站（实测前 12 条里 699pic 占 6 条），而素材图带水印、是商品不是记录。
    但素材站已经被 ``_HARD_SKIP_HOSTS`` 硬拦掉了 —— 拦完剩下的（客路、去哪儿、
    地方新闻）虽然少，却是真拍的，比"一张都没有"强。

    它也不能排第一：拦掉素材站之后候选本来就不多，先跑它会把"有正文图的专题页"
    永远压在后面。

    ``want`` 在这里是"最多试几张"：候选总数本来就不够时，别为了凑数去撞
    ``_MAX_PAGE_GROUPS`` 之外的低相关帖。
    """
    query = f"{base} {theme}" if theme else f"{base} 实景"
    items = _bing_images(query)
    if not items:
        return [], "图片搜索：没有结果"
    picked = pick_search_results(items, _region_core(name) or name, city, limit=_SEARCH_LIMIT)
    if not picked:
        return [], "图片搜索：结果与这个区域不沾边"

    photos: list[dict[str, Any]] = []
    seen: set[str] = set()
    for page, group in group_by_page(picked)[:_MAX_PAGE_GROUPS]:
        candidates = [
            {
                "src": str(item.get("src") or ""),
                "thumb": str(item.get("thumb") or ""),
                "page": page,
            }
            for item in group
        ]
        for photo in _photos_from_many(candidates, name, page, demand, want):
            origin = str(photo.get("origin") or "")
            if origin and origin in seen:
                continue
            if origin:
                seen.add(origin)
            photos.append(photo)
            if len(photos) >= want:
                return photos, ""
    return photos, ""


def _collect_region_pages(
    items: list[dict[str, Any]],
    name: str,
    *,
    city: str = "",
    theme: str = "",
    link_pool: list[str] | None = None,
) -> list[str]:
    """区域需求的候选页筛选：**允许"上级地名"担保**。

    区域需求有个陷阱：中文攻略习惯按**整城**写。「深圳福田区最适合看夜景的地方」
    这样的标题少见，多的是「深圳夜游打卡指南」—— 福田是深圳的一部分，那篇文章
    里很可能就有福田的点位和图，但标题一个字都不含"福田区"。

    只按 ``_page_matches``（要求名字本身在标题里）筛，实测六条候选里只有本地宝
    那篇过关，而它是纯文字列表、正文一张图都没有（20 张 `<img>` 全是 500×200
    的广告位）。放宽到"市名 + 主题词都在"之后，搜狐、头条的图文才进得来。

    放宽的代价必须用**主题词**顶住：只要 ``city`` 出现就收，会把整城的天气、
    房价、招聘页全收进来，那些页面也带图，但跟"夜景"无关。
    """
    pages: list[str] = []
    for item in items:
        url = str(item.get("url") or "")
        title = str(item.get("title") or "")
        kind = _page_kind(url)
        if kind == "drop":
            continue
        if any(hint in title for hint in _ADMIN_TITLE_HINTS):
            continue
        if _is_junk_title(title):
            continue
        text = f"{title} {url}"
        strict = _page_matches(text, name, title=title)
        loose = bool(city) and city in text and _theme_ok(text, theme)
        if not (strict or loose):
            continue
        _remember_title(url, title)
        if kind == "link":
            if link_pool is not None and url not in link_pool:
                link_pool.append(url)
            continue
        if url not in pages:
            pages.append(url)
    # 问答页沉底：它们常排在"哪里看"结果的前面，但几乎是纯文字回答，
    # 先开它们只是把真正的攻略文章往后推。
    pages.sort(key=lambda u: 1 if any(hint in u for hint in _QA_URL_HINTS) else 0)
    return pages


def _photos_from_many(
    candidates: list[dict[str, Any]],
    name: str,
    page: str,
    demand: dict[str, Any] | None = None,
    limit: int = _MAX_PER_REGION_PAGE,
    skip: set[str] | None = None,
) -> list[dict[str, Any]]:
    """一页里取最多 ``limit`` 张**过得了闸**的图（区域图集用）。

    与 ``_photo_from_many`` 的分工：那个回答"这一页里是不是只有一张对得上"
    （地点需求，多图反而说明分不清），这个回答"这一页能给几张能用的"
    （区域需求，图集正是用户要的）。判据同源，结论相反 —— 所以是两个函数。

    并发判定，但**按候选顺序**取结果（``ThreadPoolExecutor.map`` 保序），
    而候选本身已由 ``pick_images`` 按面积从大到小排好 —— 拿到的就是这页里
    最大的那几张，不是随机两张。
    """
    probes = [
        item
        for item in candidates
        if isinstance(item, dict)
        and str(item.get("src") or "").startswith("http")
        # 已经给用户看过的图不再下载、不再判定：2026-11-13 用户要"再来些"时，
        # 链路把同样那五张又算了一遍，然后全被冷却丢掉 → 一张不剩。
        # 在这里就跳过，候选池才会往下走，换到没见过的那些。
        and (not skip or str(item.get("src") or "") not in skip)
    ][: max(limit * 2, _VISION_PROBES)]
    if not probes:
        return []

    def _one(pair: tuple[int, dict[str, Any]]):
        index, item = pair
        return _photo_from_url(
            str(item["src"]),
            name,
            str(item.get("page") or page),
            str(item.get("thumb") or ""),
            demand=demand,
            index=index,
        )

    with ThreadPoolExecutor(max_workers=min(2, len(probes))) as pool:
        results = list(pool.map(_one, list(enumerate(probes))))

    photos: list[dict[str, Any]] = []
    seen: set[str] = set()
    for photo, _error in results:
        if not photo:
            continue
        # 判重在**主线程**做：``_photo_from_url`` 跑在线程池里，contextvars 不跨
        # 线程继承，在那里判会落到"脚本兜底"那份全局记录上，语义全错。
        keep, _why = photo_gate.check(photo)
        if not keep:
            continue
        origin = str(photo.get("origin") or "")
        if origin and origin in seen:
            continue
        seen.add(origin)
        photos.append(photo)
        if len(photos) >= limit:
            break
    return photos


def _photos_from_page(
    page: str,
    name: str,
    *,
    demand: dict[str, Any] | None = None,
    limit: int = _MAX_PER_REGION_PAGE,
    browser: bool = False,
    skip: set[str] | None = None,
) -> list[dict[str, Any]]:
    """在一个专题页里取最多 ``limit`` 张合格图；取不到返回空列表（不报错）。

    **先读静态 HTML；静态一张都取不到、且 ``browser=True`` 时才开浏览器兜底**
    （2026-12-17 改）。旧语义是 ``browser=True`` 就先开浏览器，只有第一页给这个
    开关；实测「福田区」挑了 3 页，第一页本地宝开浏览器仍是 0 张，第三页澎湃
    静态 0 张但浏览器能拿到 35 张图里 2 张合格实拍 —— 只给第一页开浏览器等于
    白丢第三页。现在每页都允许兜底，但静态能出图就不付 5~8 秒的浏览器钱。
    """
    def _from_images(images: list[Any]) -> list[dict[str, Any]]:
        if not images:
            return []
        picked = pick_images(
            images,
            limit=max(limit * 2, _VISION_PROBES),
            min_height=_REGION_MIN_HEIGHT,
        )
        if not picked:
            return []
        return _photos_from_many(
            [{"src": src, "page": page} for src in picked],
            name,
            page,
            demand,
            limit,
            skip=skip,
        )

    photos = _from_images(_static_page_images(page)[0])
    if photos or not browser:
        return photos
    browser_images, _error = page_images(page)
    return _from_images(browser_images or [])


def _from_region_articles(
    base: str,
    name: str,
    *,
    city: str = "",
    theme: str = "",
    demand: dict[str, Any] | None = None,
    want: int = DEFAULT_REGION_PHOTOS,
) -> tuple[list[dict[str, Any]], str, dict[str, Any] | None]:
    """区域/主题需求的入口：**去专题文章里取图，不碰图片搜索**。

    为什么单独一条路（而不是扩 ``_from_search`` 的查询词）：图片搜索对"区域 +
    氛围"这类**无主体**查询没有正确答案可给 —— 它返回的是"卖这张图的人"。
    代码里那些图库站已经被 ``_HARD_SKIP_HOSTS`` 拦掉了，但拦完之后前 12 条里
    剩不下东西，于是整趟变成"没结果"。真正的候选在文章里，不在图片频道里。

    **可信度结构也不同**：地点图能靠图本身核（有主体，"这是不是陆佑堂"）；
    区域图没有主体可核 —— 没有任何一张图能自证"这是福田区不是南山区"。
    所以这里的担保来自**来源页标题**（"深圳福田区夜景打卡地"这篇里的图），
    视觉判定只负责剔形态（手绘 / 素材水印 / 白天 / 不是城市夜景）。
    两者是并集：缺了来源担保，图对了地方也不对；缺了形态闸，景对了但没法看。
    """
    pool: list[str] = []
    pages: list[str] = []
    for query in _region_queries(base, theme):
        for url in _collect_region_pages(
            _search_items(query), name, city=city, theme=theme, link_pool=pool
        ):
            if url not in pages:
                pages.append(url)
        if len(pages) >= _REGION_PAGE_TRIES:
            break

    photos: list[dict[str, Any]] = []
    seen: set[str] = set()
    productive = 0
    for page in pages[:_REGION_PAGE_TRIES]:
        # 每页都允许浏览器兜底，但 ``_photos_from_page`` 只在静态 HTML 一张都
        # 取不到时才真开（见函数说明）：澎湃/微信这类懒加载页靠它补齐，
        # 静态有图的页不付 5~8 秒。
        found = _photos_from_page(page, name, demand=demand, browser=True)
        if not found:
            # 0 张的页（纯文字列表/打不开）不占名额，继续试后面的候选页。
            continue
        productive += 1
        for photo in found:
            origin = str(photo.get("origin") or "")
            if origin and origin in seen:
                continue
            if origin:
                seen.add(origin)
            photos.append(photo)
            if len(photos) >= want:
                return photos, "", None
        if productive >= _REGION_PAGES:
            break

    if len(photos) < want:
        # 专题页不够（很常见：本地宝那类攻略页是纯文字列表，二十张 <img> 全是
        # 广告位）→ 落到图片搜索补。素材站已被硬拦，剩下的是真实拍摄的转载图。
        more, _search_note = _from_region_search(
            base,
            name,
            city=city,
            theme=theme,
            demand=demand,
            want=want - len(photos),
        )
        for photo in more:
            origin = str(photo.get("origin") or "")
            if origin and origin in seen:
                continue
            if origin:
                seen.add(origin)
            photos.append(photo)

    if photos:
        # 少给了就少给了，说清楚比凑满诚实。上层会把这句话原样交给用户。
        note = (
            f"网页图片：凑到 {len(photos)} 张符合的实拍图（要 {want} 张）"
            if len(photos) < want
            else ""
        )
        return photos, note, None

    blocked = _blocked_link(pool)
    if blocked[2]:
        return [], blocked[1], blocked[2]
    if not pages:
        return [], "网页图片：没搜到讲这一片的专题页", None
    return [], "网页图片：专题页里没有符合的实拍图", None


def find_photos(
    name: str,
    city: str = "",
    *,
    want: int = 1,
    with_link: bool = False,
    official_first: bool = False,
    demand: dict[str, Any] | None = None,
    theme: str = "",
    shape: str = "",
    anchor: str = "",
    browser_fallback: bool = False,
) -> tuple[list[dict[str, Any]], str] | tuple[list[dict[str, Any]], str, dict[str, Any] | None]:
    """给一个"内部/细节"场景找实拍图。

    默认返回 ``(照片列表, 说明)``；``with_link=True`` 时多给一项
    ``{url, title, count}`` —— 那是"找到了谈它的帖子，但帖里图太多、定不了
    是哪张"时唯一能给的东西（2026-11-10 用户要的第二种情况）。

    为什么用开关而不是新开一个 ``find_photos_ex``：``tests/conftest.py`` 的
    autouse 夹具和多个用例都 monkeypatch 了 ``find_photos`` 这个名字，改名会让
    离线护栏失效（测试会真的连外网）。开关方式下老桩照样生效 —— 它们只返回
    二元组，调用方按长度兼容。

    ``official_first=True``：**先去机构官网**，官网没有页面才退回图片搜索。
    给学校、博物馆、图书馆这类场所用 —— 2026-11-11 用户提的要求：公众场所的
    信息与图片「应当优先查询官网」。2026-12-17 用户进一步定：**机构官网图片
    绝对可信** —— 官网一页有多张都合格时按面积顺序取第一张，不再判"分不清"；
    只有官网页面上的图全被判否（拼图/导览图）才交链接，且不回落游记碰运气。

    ``demand`` 是"这张图得是什么样"（``{"water": "lake", "time": "night"}``）。
    不传就从地名里推断（``_vision.demand_from_name``）—— 问"人工湖"自然要求
    画面里有水，问"夜景"自然要求是夜里。**形态**（地图/手绘/截图/徽标/拼图）
    永远拦，不看 demand。

    照片形状与 ``_images`` 那条链一致：``url`` 是**同源路径**，
    ``source`` 标明来自哪个站点，``origin`` 只用于追溯。

    ``shape="region"``（或名字本身就指一片地方，见 ``need_shape``）时改走
    ``_from_region_articles``：**专题文章**取代图片搜索，且允许回 ``want`` 张。
    这是唯一会返回多张的入口 —— 地点需求多图恰恰是"分不清"的信号，区域需求
    多图才是目标。
    """
    name = (name or "").strip()
    if not name:
        empty = ("", "WebImageError: empty name")
        return ([], *empty, None) if with_link else ([], *empty)

    # 检索词按 **城市 → 父景点 → 点位** 叠起来：``杭州西湖断桥残雪``。
    # 但 ``name`` 本身保持原名 —— 词条名、POI 名、标题校验都用它，
    # 拼进去的只是"去哪儿搜"。
    base = name
    for part in [city, *_anchor_parts(anchor)]:
        if part and part not in base:
            base = f"{part}{base}"

    if (shape or need_shape(name)) == "region":
        # ``theme`` 必须落进 demand：不问"夜景"就只查形态，白天图会一路放行。
        # 这里自己推一遍而不是指望调用方传 —— 直接调 ``find_photos`` 的路径
        # （脚本、测试、以后新加的调用点）不会替我们算。
        need = demand if demand is not None else _vision.demand_from_name(
            f"{name} {theme}".strip() if theme else name
        )
        photos, region_note, region_link = _from_region_articles(
            base, name, city=city, theme=theme, demand=need, want=max(1, want)
        )
        if photos:
            return (photos, region_note, None) if with_link else (photos, region_note)
        return ([], region_note, region_link) if with_link else ([], region_note)

    #: 官网只给出「打不开」的页面（多半是招生简章 PDF）时先记在这，**不打断**
    #: 后面的找图 —— 那是能力边界，不是结论。真的一张图都没有才交出去。
    official_blocked: dict[str, Any] | None = None

    if official_first:
        photo, official_error, official_link = _from_pages(
            base,
            name,
            official_first=True,
            demand=demand,
            anchor=anchor,
            allow_browser=browser_fallback,
        )
        if photo:
            return ([photo], "", None) if with_link else ([photo], "")
        if official_link and str(official_link.get("reason") or "") == "blocked":
            official_blocked = official_link
        elif official_link:
            # 官网给了明确结论（拼图 / 多图分不清）—— 按约束交给链接，不换帖再猜
            return (
                ([], official_error, official_link)
                if with_link
                else ([], official_error)
            )
        # 官网连页面都没有，才落到下面两条路

    photo, search_error, ambiguous = _from_search(base, name, city, demand, anchor=anchor)
    if photo:
        return ([photo], "", None) if with_link else ([photo], "")
    if ambiguous:
        # 图片搜索已经给出"帖里有好几张"的结论，就不必再开浏览器抓一遍
        return ([], search_error, ambiguous) if with_link else ([], search_error)

    photo, page_error, page_link = _from_pages(base, name, demand=demand, anchor=anchor)
    if photo:
        return ([photo], "", None) if with_link else ([photo], "")

    note = f"{search_error}；{page_error}"
    fallback = page_link or official_blocked
    return ([], note, fallback) if with_link else ([], note)


def _from_search_many(
    base: str,
    name: str,
    city: str = "",
    *,
    want: int = 2,
    demand: dict[str, Any] | None = None,
    anchor: str = "",
    skip: set[str] | None = None,
    wide: bool = False,
) -> list[dict[str, Any]]:
    """图片搜索里**同一个地点**的几张图（多机位补图用）。

    与 ``_from_search`` 的差别就是"多图不是歧义"：用户已经拿到首图、明确要多看
    几个角度，所以这里不判"多图即降级"，只保证每张都过视觉闸 + 每页最多 2 张。

    为什么它比翻页面快：一次图搜就是一次请求，页面里要等浏览器把懒加载滚出来
    （``find_more_photos`` 那条路 5~15 秒）。实测「深圳大学文山湖 更多图片」，
    图搜能给出搜狐图集里的实拍，而翻官网只翻出一张百科图。
    """
    photos: list[dict[str, Any]] = []
    # ``skip`` 是"上一轮已经贴过的原图地址"。放进 ``seen`` 就不会被再次下载，
    # 候选池才会继续往下走 —— 这是"再来些"能真的换一批的前提。
    seen: set[str] = set(skip or ())
    # **两个查询都要试**：``base`` 是"城市 + 地名"，对同名景点必要（香港星光
    # 大道）；但搜索引擎对前缀很敏感 ——「北京故宫」几乎搜不到东西，「故宫」
    # 一搜一大把（2026-11-13 实测：前者 0 张，后者 4 张）。所以不能"有结果就
    # 停"，得按"有没有可用照片"来判断要不要换下一个查询。
    queries = [base] if base == name else [base, name]
    # 候选池比单图搜索宽一倍（2026-12-16）：12 条里常有已看过的图和图库预览，
    # 每页仍只取 2 张；放宽的是"还能往下翻几个帖子"，让"更多图片"真的换一批。
    # ``wide``（单点更多图片，2026-12-17）再放开一档候选与每页张数。
    limit = _WIDE_SEARCH_LIMIT if wide else _MORE_SEARCH_LIMIT
    page_limit = _MULTI_PAGE_LIMIT if wide else _MAX_PER_REGION_PAGE
    # 常规多机位只在机构类场景优先浏览器；用户明确要“更多图片”时，浏览器
    # 图搜（与 Edge 图片选项卡同类结果）对普通地标也优先，HTTP 端点仅作备胎。
    prefer_browser = wide or _looks_institutional(name, city)
    picked: list[dict[str, str]] = []
    picked_src: set[str] = set()
    for query in queries:
        items = _image_items(query, prefer_browser=prefer_browser)
        if not items:
            continue
        got = _pick_with_tiers(items, name, city, limit=limit, anchor=anchor)
        if not got and not prefer_browser and browser_images_available():
            alt = _browser_images(query)
            if alt:
                got = _pick_with_tiers(alt, name, city, limit=limit, anchor=anchor)
        for item in got:
            src = str(item.get("src") or "")
            if src and src not in picked_src:
                picked_src.add(src)
                picked.append(item)
        if picked and not wide:
            break
        if wide and len(picked) >= limit:
            break
    for page, group in group_by_page(picked):
        if not page or _hard_skip_url(page):
            continue
        for photo in _photos_from_many(
            group, name, page, demand, page_limit, skip=seen
        ):
            origin = str(photo.get("origin") or "")
            if origin and origin in seen:
                continue
            if origin:
                seen.add(origin)
            photos.append(photo)
            if len(photos) >= want:
                return photos
    return photos


def find_official_photos(
    name: str,
    city: str = "",
    *,
    want: int = 3,
    demand: dict[str, Any] | None = None,
    skip: set[str] | None = None,
) -> tuple[list[dict[str, Any]], str, dict[str, Any] | None]:
    """**机构官网**里给同一个地点取最多 ``want`` 张：``(照片, 说明, 兜底链接)``。

    为什么单开一条而不是调 ``find_more_photos``：后者先走图搜，而高校/图书馆/
    博物馆这类地方的图搜结果经常是"别的学校、别处的同名场馆"。用户 2026-11-13
    的原话是"细到具体的校内场景时，直接带上具体场景重新走 public，重新去浏览器
    找" —— 也就是说：**认得出这是机构的地方，图就该从它自己的站点上取**，
    而不是去全网碰运气。

    「重新去浏览器找」是这条的关键：这类站点越来越多是 JS 渲染，静态 HTML 里
    一张 ``<img>`` 都没有（实测 ``lib.sztu.edu.cn`` 静态 0 张、浏览器 56 张）。
    所以这里 ``browser=True``，代价是每页 3~4 秒，只对官网付。
    """
    name = (name or "").strip()
    if not name:
        return [], "WebImageError: empty name", None
    want = max(1, int(want or 1))
    limit = min(want, DEFAULT_REGION_PHOTOS)
    base = name
    if city and city not in base:
        base = f"{city}{base}"

    pool: list[str] = []
    pages = _official_pages(base, name, link_pool=pool)
    photos: list[dict[str, Any]] = []
    seen: set[str] = set(skip or ())
    last_error = ""
    for page in pages[:2]:
        left = limit - len(photos)
        if left <= 0:
            break
        for photo in _photos_from_page(
            page, name, demand=demand, limit=left, browser=True, skip=seen
        ):
            origin = str(photo.get("origin") or "")
            if origin and origin in seen:
                continue
            if origin:
                seen.add(origin)
            photos.append(photo)
            if len(photos) >= limit:
                return photos, "", None
        if not photos:
            last_error = "网页图片：官网页面里没有可用的实拍大图"

    if photos:
        return photos, "", None
    blocked = _blocked_link(pool)
    if blocked[2]:
        return [], blocked[1], blocked[2]
    return [], last_error or "网页图片：没找到官网页面", None


def find_more_photos(
    name: str,
    city: str = "",
    *,
    want: int = 2,
    demand: dict[str, Any] | None = None,
    official_first: bool = False,
    anchor: str = "",
    skip: set[str] | None = None,
    wide: bool = False,
) -> tuple[list[dict[str, Any]], str, dict[str, Any] | None]:
    """给**同一个地点**再补几张图（多机位）：``(照片列表, 说明, 兜底链接)``。

    与 ``find_photos`` 的分工不是"要 1 张还是要 N 张"，而是**问的东西不同**：

    - ``find_photos`` 问"这个地点是哪一张" —— 所以同页出现 ≥2 张反而要降级给链接
      （分不清才是那一路的结论，2026-11-10 定的）；
    - 这个函数问"这个地点还能不能再给几张" —— 用户**已经拿到了首图**，明确要
      多机位（不同角度/不同时段），此时多张不是歧义，是需求本身。

    正因为它跳过了"多图即降级"那一步，**只能由调用方在 want>1 时调用**，
    不许拿它当 ``find_photos`` 的多图版本用：单张需求走这里，会绕开那道防线。

    每页常规最多 ``_MAX_PER_REGION_PAGE``（2）张、最多 ``_MULTI_PAGES`` 页，
    累计常规上限 ``_MULTI_MAX``（4）张 —— 首图 1 + 网页 4 正好是默认的 5 张。
    单点明确需要“更多图片”（``want > _MULTI_MAX``）时切到宽模式：候选池
    ``_WIDE_SEARCH_LIMIT``、每页 ``_MULTI_PAGE_LIMIT`` 张、累计最多
    ``SINGLE_POINT_MAX`` 张（2026-12-17）。
    """
    name = (name or "").strip()
    if not name:
        return [], "WebImageError: empty name", None
    limit = max(1, min(int(want or 1), SINGLE_POINT_MAX if wide else _MULTI_MAX))
    base = name
    for part in [city, *_anchor_parts(anchor)]:
        if part and part not in base:
            base = f"{part}{base}"

    pool: list[str] = []
    # **先图搜、后翻页**（2026-11-13 用户定的）：他要的是"Edge 里那些图"。
    # 翻页那一路受懒加载和反爬限制，一个页常常只出一张；图搜一次就能拿到
    # 同一地点不同角度的好几张。翻页留作补位，不是主路。
    photos: list[dict[str, Any]] = _from_search_many(
        base, name, city, want=limit, demand=demand, anchor=anchor, skip=skip,
        wide=wide,
    )
    seen: set[str] = {
        str(photo.get("origin") or "") for photo in photos if photo.get("origin")
    }
    if len(photos) >= limit:
        return photos[:limit], "", None

    pages = (
        _official_pages(base, name, link_pool=pool, anchor=anchor)
        if official_first
        else _candidate_pages(
            base,
            name,
            limit=(_MULTI_PAGES_WIDE + 1 if wide else _MULTI_PAGES + 1),
            link_pool=pool,
            anchor=anchor,
        )
    )

    page_limit = _MULTI_PAGE_LIMIT if wide else _MAX_PER_REGION_PAGE
    for page in pages[: (_MULTI_PAGES_WIDE if wide else _MULTI_PAGES)]:
        # **全静态**：多机位这一步要连开两三页，每页开一次浏览器就是 5~12 秒，
        # 而这一层只是"补几张"，不值得让用户等半分钟。实测第一页常是政府/高校
        # 官网页（证书或懒加载，浏览器也拿不到图），多开几次纯属白等。
        for photo in _photos_from_page(
            page, name, demand=demand, limit=page_limit, browser=False, skip=skip
        ):
            origin = str(photo.get("origin") or "")
            if origin and origin in seen:
                continue
            if origin:
                seen.add(origin)
            photos.append(photo)
            if len(photos) >= limit:
                return photos, "", None

    if photos:
        return photos, f"网页图片：只凑到 {len(photos)} 张（要 {limit} 张）", None

    blocked = _blocked_link(pool)
    if blocked[2]:
        return [], blocked[1], blocked[2]
    if not pages:
        return [], "网页图片：没搜到讲它的页面", None
    return [], "网页图片：页面里没有符合的实拍图", None
