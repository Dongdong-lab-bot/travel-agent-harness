/**
 * 图集（一条回复 = 一个图集）+ 全屏查看器。
 *
 * 为什么要收成一个图集：原来每张图都是独立的 ``figure.ph``，竖着往下堆 ——
 * 五个景点就是五张图加五遍地点名，一条回复能占两三屏。用户要的是"像微信/
 * 豆包那样：一格里看图，点开能放大，多张时能用左右箭头翻"。
 *
 * 两条硬规则（用户明确要求，别改）：
 *   - **只有一张**：两个箭头都不出现，也不显示 "1 / 1"；
 *   - **多张**：第一张不出左箭头，最后一张不出右箭头。到边界就消失，不是置灰。
 *
 * 实现上走"先渲染再收拢"：``MD.render`` 仍然逐张输出 ``figure.ph``（Markdown
 * 渲染器不该知道图集长什么样），这里把同一条回复里的 ``figure`` 摘出来合成图集。
 * 单张图 / 单景点多图：合成**一个**容器，插在第一张图原来的位置 —— 阅读顺序
 * 不乱，正文里"上图/下图"还指得对。产物里有、正文没贴的图（模型漏抄 markdown）
 * 也并进同一个图集，按 URL 去重。
 *
 * 多景点推荐（图集里有 >= 2 个不同的景点名，用户 2026-12-22 定的规则）：一景点
 * 一张图，**逐张插到对应景点的标题下面**（按正文 1、2、3… 的推荐顺序），不再
 * 把整组图堆在第一个景点下或挪到回复开头。定位与插入见 ``placePerSpot``。
 */
(function () {
  "use strict";

  function esc(s) {
    return window.MD ? window.MD.escape(s) : String(s == null ? "" : s);
  }

  /** 产物里的照片 → {src, caption}。地点只出现一次，父景点用「父 · 子」写法。 */
  function fromPhoto(p) {
    if (!p || !p.url || p.url.indexOf("/assets/") !== 0) return null;
    var name = p.caption || p.name || "景点图片";
    var title = p.parent ? p.parent + " · " + name : name;
    return { src: p.url, caption: String(title || "").trim() };
  }

  function captionOf(fig) {
    var cap = fig.querySelector("figcaption");
    var text = (cap && cap.textContent) || (fig.querySelector("img") || {}).alt || "";
    return String(text || "").trim();
  }

  function navButton(kind, label, title) {
    var b = document.createElement("button");
    b.type = "button";
    b.className = "gallery-nav " + kind;
    b.setAttribute("aria-label", title);
    b.innerHTML = label;
    return b;
  }

  /** 按当前索引刷新：只显示"还能翻过去的那一侧"的箭头。 */
  function sync(wrap, index) {
    var slides = wrap.querySelectorAll(".gallery-slide");
    var total = slides.length;
    if (!total) return;
    index = Math.max(0, Math.min(total - 1, index));
    wrap.setAttribute("data-index", String(index));
    for (var i = 0; i < total; i++) {
      slides[i].classList.toggle("on", i === index);
    }
    var prev = wrap.querySelector(".gallery-nav.prev");
    var next = wrap.querySelector(".gallery-nav.next");
    var count = wrap.querySelector(".gallery-count");
    if (prev) prev.hidden = index <= 0;
    if (next) next.hidden = index >= total - 1;
    if (count) count.textContent = index + 1 + " / " + total;
  }

  function slideNode(item, index) {
    var fig = document.createElement("figure");
    fig.className = "gallery-slide" + (index === 0 ? " on" : "");
    var img = document.createElement("img");
    img.src = item.src;
    img.alt = item.caption || "景点图片";
    img.loading = "lazy";
    img.referrerPolicy = "no-referrer";
    img.addEventListener("error", function () {
      // 静态资源被清理时不留下裂图标（与 .img-fail 的兜底文案配套）
      fig.classList.add("img-fail");
      img.removeAttribute("src");
    });
    fig.appendChild(img);
    if (item.caption) {
      var cap = document.createElement("figcaption");
      cap.textContent = item.caption;
      fig.appendChild(cap);
    }
    return fig;
  }

  function build(items) {
    var wrap = document.createElement("div");
    wrap.className = "gallery" + (items.length === 1 ? " single" : "");
    wrap.setAttribute("data-gallery", "1");

    var stage = document.createElement("div");
    stage.className = "gallery-stage";
    items.forEach(function (item, i) {
      stage.appendChild(slideNode(item, i));
    });
    wrap.appendChild(stage);

    if (items.length > 1) {
      wrap.appendChild(navButton("prev", "&#8249;", "上一张"));
      wrap.appendChild(navButton("next", "&#8250;", "下一张"));
      var count = document.createElement("div");
      count.className = "gallery-count";
      count.textContent = "1 / " + items.length;
      wrap.appendChild(count);
    }
    sync(wrap, 0);
    return wrap;
  }

  /**
   * 一条回复是否在推荐「多个景点」（图集里有 >= 2 个不同的景点名）。
   * 多景点时逐张插到对应景点下面；单景点/单张图维持原来的图集与位置。
   */
  function isMultiSpot(items) {
    var seen = {};
    var n = 0;
    for (var i = 0; i < items.length; i++) {
      var key = String((items[i] && items[i].caption) || "").trim();
      if (!key || key === "景点图片" || seen[key]) continue;
      seen[key] = 1;
      n++;
    }
    return n >= 2;
  }

  /** 去掉图片后的正文纯文本：景点名在这段文字里出现的先后 = 介绍顺序。 */
  function plainText(box) {
    var copy = box.cloneNode(true);
    var figs = copy.querySelectorAll("figure.ph");
    for (var i = 0; i < figs.length; i++) {
      if (figs[i].parentNode) figs[i].parentNode.removeChild(figs[i]);
    }
    return String(copy.textContent || "").replace(/\s+/g, " ");
  }

  /** 景点名（含「父 · 子」写法）在正文里首次出现的位置；找不到给 Infinity。 */
  function textIndex(caption, plain) {
    var name = String(caption || "").trim();
    if (!name || !plain) return Infinity;
    var names = [name];
    var parts = name.split(" · ");
    if (parts.length > 1) {
      names.push(parts[0], parts.slice(1).join(" · "));
    }
    var best = Infinity;
    for (var i = 0; i < names.length; i++) {
      var n = names[i].trim();
      if (!n) continue;
      var at = plain.indexOf(n);
      if (at >= 0 && at < best) best = at;
    }
    return best;
  }

  /**
   * 按「景点名在正文介绍的先后」重排图片；正文里找不到的保持原相对顺序排最后。
   * 纯函数（不碰 DOM），便于测试。
   */
  function orderByText(items, plain) {
    return items
      .map(function (item, i) {
        return { item: item, at: textIndex(item && item.caption, plain), i: i };
      })
      .sort(function (a, b) {
        if (a.at === b.at) return a.i - b.i;
        if (a.at === Infinity) return 1;
        if (b.at === Infinity) return -1;
        return a.at - b.at;
      })
      .map(function (row) { return row.item; });
  }

  // ------------------------------------------------------------ 多景点逐张插到对应位置
  //
  // 用户要求（2026-12-22）：推荐多个景点时通常一景点一张图，图要逐张放在
  // **对应景点标题下面**，顺序跟着正文 1、2、3… 的推荐顺序走；不能再把整组
  // 图堆在第一个景点下面，也不能整组挪到开头。
  //
  // 做法：先按景点名在正文的块级元素里找「锚点」，再把每张图（或同一景点
  // 的多张图）单独建一个小图集插在锚点后面。图片原先贴在哪不重要 —— 模型
  // 贴乱序、全堆一处、漏贴（由 extras 补）最后都会落到对应景点位置上。

  /** 归并空白（含全角空格）。 */
  function norm(text) {
    return String(text == null ? "" : text).replace(/\s+/g, " ").trim();
  }

  /** 图片标题可能写法：全名、父景点、子点位（「父 · 子」）。 */
  function spotNames(caption) {
    var name = norm(caption);
    if (!name || name === "景点图片") return [];
    var names = [name];
    var parts = name.split(" · ");
    if (parts.length > 1) {
      names.push(norm(parts[0]), norm(parts.slice(1).join(" · ")));
    }
    return names.filter(function (n) { return !!n; });
  }

  /** 去掉行首编号 / 项目符号 / # 号：「1. 中国第一滩」→「中国第一滩」。 */
  function stripLead(text) {
    return norm(text)
      .replace(/^#{1,4}\s*/, "")
      .replace(/^\d+\s*[.、)）:：]\s*/, "")
      .replace(/^[-*\u2022·]\s*/, "")
      .replace(/^[\s\u3000]+/, "");
  }

  /**
   * 以景点名开头时，返回景点名之后的剩余文字（去掉紧贴的「（电白）」这类
   * 括号注释与一个分隔标点）；不是以它开头则返回 null。
   */
  function titleRest(lead, name) {
    if (lead.indexOf(name) !== 0) return null;
    return lead
      .slice(name.length)
      .replace(/^\s*[（(][^）)]*[）)]/, "")
      .replace(/^\s*[:：\-—·、.。,，]?\s*/, "");
  }

  /**
   * 这个块是不是「该景点的标题块」：
   * - 正文标题（h2~h6）里出现景点名；
   * - 块文本去掉编号后以景点名开头，后面只剩括号注释/标点或很短（如
   *   「1. 中国第一滩（电白）」），带长介绍的段落不算；
   * - 块里 <strong>/<b> 的开头就是景点名（如「**1. 断桥残雪**：免费…」）。
   */
  function isTitleBlock(block, text, name) {
    var tag = String(block.tagName || "").toUpperCase();
    if (/^H[1-6]$/.test(tag)) return text.indexOf(name) >= 0;
    var rest = titleRest(stripLead(text), name);
    if (rest !== null) return rest.length <= 16;
    var strong = block.querySelector ? block.querySelector("strong,b") : null;
    if (!strong) return false;
    return titleRest(stripLead(strong.textContent || ""), name) !== null;
  }

  // 不含 td/th：表格单元格里塞块级容器会破坏表格结构；景点列在表格里时
  // 这些图会走「找不到锚点 → 放末尾」的兜底。
  var BLOCK_TAGS = "h2,h3,h4,h5,h6,p,li";

  /** 正文的块级元素（图片摘干净后再取，免得 figcaption 里的景点名冒充正文）。 */
  function textBlocks(box) {
    var all = Array.prototype.slice.call(box.querySelectorAll(BLOCK_TAGS));
    return all.filter(function (el) {
      var anc = el.parentNode;
      while (anc && anc !== box) {
        if (anc.nodeType === 1 && anc.matches && anc.matches(BLOCK_TAGS)) return false;
        anc = anc.parentNode;
      }
      return true;
    });
  }

  /**
   * 给一张图找正文里对应的景点块：先找标题块（跳过开头「推荐 1、2、3…」
   * 这种导语列举），找不到再退回任意包含景点名的块；都没有给 null。
   */
  function findAnchor(blocks, caption) {
    var names = spotNames(caption);
    if (!names.length) return null;
    for (var pass = 0; pass < 2; pass++) {
      for (var i = 0; i < blocks.length; i++) {
        var text = norm(blocks[i].textContent);
        for (var j = 0; j < names.length; j++) {
          if (pass === 0 ? isTitleBlock(blocks[i], text, names[j]) : text.indexOf(names[j]) >= 0) {
            return blocks[i];
          }
        }
      }
    }
    return null;
  }

  /**
   * 多景点：每张图单独插到对应景点块下面，按正文介绍顺序排；同一景点的多张
   * 图合成一组轮播插在同一处；对不上号的图按原顺序放到回复末尾。
   */
  function placePerSpot(box, items) {
    var blocks = textBlocks(box);
    var groups = [];
    var tail = [];
    items.forEach(function (item) {
      var anchor = findAnchor(blocks, item.caption);
      if (!anchor) { tail.push(item); return; }
      for (var i = 0; i < groups.length; i++) {
        if (groups[i].anchor === anchor) { groups[i].items.push(item); return; }
      }
      groups.push({ anchor: anchor, items: [item] });
    });
    groups.forEach(function (g) {
      var node = build(g.items);
      var tag = String(g.anchor.tagName || "").toUpperCase();
      if (tag === "LI") {
        // <li> 里面允许放块级容器：放在条目末尾（标题/介绍文字下面）
        g.anchor.appendChild(node);
      } else {
        // 段落/标题/单元格里不能塞块级容器（会被重新解析踢出来）：插在块后面。
        // 标题是单独一段时，这就是「标题下面、介绍上面」。
        g.anchor.parentNode.insertBefore(node, g.anchor.nextSibling);
      }
    });
    if (tail.length) box.appendChild(build(tail));
    return groups.length;
  }

  /** 摘掉图之后留下的空段落与行尾 ``<br>``。 */
  function tidy(box) {
    var ps = box.querySelectorAll("p");
    for (var i = ps.length - 1; i >= 0; i--) {
      var p = ps[i];
      if (!p.textContent.trim() && !p.querySelector("img,video")) {
        p.parentNode.removeChild(p);
        continue;
      }
      while (p.lastChild && p.lastChild.nodeName === "BR") p.removeChild(p.lastChild);
      while (p.firstChild && p.firstChild.nodeName === "BR") p.removeChild(p.firstChild);
    }
  }

  /**
   * 把一条回复的正文 HTML 收成一个图集。
   * @param {string} html            MD.render 的输出
   * @param {Array}  extras          产物里有、正文没贴的图（``{url,caption,name,parent}``）
   * @returns {string} 处理后的 HTML（不含图片时原样返回）
   */
  function decorate(html, extras) {
    var source = String(html || "");
    if (!source) return source;

    var box = document.createElement("div");
    box.innerHTML = source;

    var figs = Array.prototype.slice.call(box.querySelectorAll("figure.ph"));
    var items = [];
    var seen = {};
    figs.forEach(function (fig) {
      var img = fig.querySelector("img");
      var src = img ? img.getAttribute("src") : "";
      if (!src || seen[src]) {
        // 同一张图在一段话里被贴了两次：只留一处，其余直接摘掉
        if (fig.parentNode) fig.parentNode.removeChild(fig);
        return;
      }
      seen[src] = 1;
      items.push({ src: src, caption: captionOf(fig) });
    });

    (extras || []).forEach(function (raw) {
      var item = fromPhoto(raw);
      if (!item || seen[item.src]) return;
      // 正文里出现过这个地址（例如被渲染成链接）就不再补一遍
      if (source.indexOf(item.src) >= 0) return;
      seen[item.src] = 1;
      items.push(item);
    });

    if (!items.length) return source;

    // 多景点推荐：逐张放到对应景点标题下面（顺序跟着正文 1、2、3… 的推荐顺序）。
    // 模型贴乱序、全堆在第一个景点下、或漏贴（extras 补）都会在这里归位。
    // 单景点多图 / 单张图：保持原来的图集与位置，与旧行为一致。
    if (isMultiSpot(items)) {
      figs.forEach(function (fig) {
        if (fig.parentNode) fig.parentNode.removeChild(fig);
      });
      placePerSpot(box, items);
      tidy(box);
      return box.innerHTML;
    }

    var gallery = build(items);
    var first = figs.filter(function (fig) { return fig.parentNode; })[0];
    if (first) {
      first.parentNode.replaceChild(gallery, first);
      figs.forEach(function (fig) {
        if (fig !== first && fig.parentNode) fig.parentNode.removeChild(fig);
      });
    } else {
      box.appendChild(gallery);
    }
    tidy(box);
    return box.innerHTML;
  }

  // ------------------------------------------------------------ 交互
  //
  // 全部走**事件委托**：``renderMessages`` 每次都会重建 DOM，绑在节点上的
  // 监听会跟着消失，绑在 document 上才不会被重渲染冲掉。

  function step(gallery, delta) {
    if (!gallery) return;
    var total = gallery.querySelectorAll(".gallery-slide").length;
    var index = parseInt(gallery.getAttribute("data-index"), 10) || 0;
    sync(gallery, index + delta);
  }

  function currentItems(gallery) {
    return Array.prototype.map.call(
      gallery.querySelectorAll(".gallery-slide"),
      function (fig) {
        var img = fig.querySelector("img");
        var cap = fig.querySelector("figcaption");
        return {
          src: img ? img.getAttribute("src") : "",
          caption: cap ? cap.textContent : "",
        };
      }
    ).filter(function (item) { return item.src; });
  }

  document.addEventListener("click", function (ev) {
    var target = ev.target;
    if (!target || !target.closest) return;

    var nav = target.closest(".gallery-nav");
    if (nav) {
      step(nav.closest(".gallery"), nav.classList.contains("next") ? 1 : -1);
      ev.preventDefault();
      return;
    }
    var img = target.closest(".gallery-slide img");
    if (img) {
      var gallery = img.closest(".gallery");
      openLightbox(currentItems(gallery), parseInt(gallery.getAttribute("data-index"), 10) || 0);
    }
  });

  // ------------------------------------------------------------ 全屏查看器

  var lightbox = null;
  var lbItems = [];
  var lbIndex = 0;
  var lastFocus = null;

  function lbSync() {
    if (!lightbox) return;
    var total = lbItems.length;
    var item = lbItems[lbIndex] || { src: "", caption: "" };
    var img = lightbox.querySelector(".lb-img");
    img.src = item.src;
    img.alt = item.caption || "景点图片";
    var cap = lightbox.querySelector(".lb-caption");
    cap.textContent = item.caption || "";
    var prev = lightbox.querySelector(".lb-nav.prev");
    var next = lightbox.querySelector(".lb-nav.next");
    var count = lightbox.querySelector(".lb-count");
    // 与图集同一套规则：单张两个都不要，首/末张各少一个
    prev.hidden = total <= 1 || lbIndex <= 0;
    next.hidden = total <= 1 || lbIndex >= total - 1;
    count.hidden = total <= 1;
    count.textContent = lbIndex + 1 + " / " + total;
  }

  function lbMove(delta) {
    if (!lightbox) return;
    var total = lbItems.length;
    lbIndex = Math.max(0, Math.min(total - 1, lbIndex + delta));
    lbSync();
  }

  function closeLightbox() {
    if (!lightbox) return;
    lightbox.remove();
    lightbox = null;
    lbItems = [];
    document.body.classList.remove("lb-open");
    document.removeEventListener("keydown", onKey);
    if (lastFocus && lastFocus.focus) {
      try { lastFocus.focus(); } catch (e) { /* 元素可能已经不在文档里 */ }
    }
    lastFocus = null;
  }

  function onKey(ev) {
    if (ev.key === "Escape") { closeLightbox(); return; }
    if (ev.key === "ArrowLeft") { lbMove(-1); ev.preventDefault(); return; }
    if (ev.key === "ArrowRight") { lbMove(1); ev.preventDefault(); }
  }

  function openLightbox(items, index) {
    if (!items.length) return;
    closeLightbox();
    lastFocus = document.activeElement;
    lbItems = items;
    lbIndex = Math.max(0, Math.min(items.length - 1, index || 0));

    var box = document.createElement("div");
    box.className = "lightbox";
    box.setAttribute("role", "dialog");
    box.setAttribute("aria-modal", "true");
    box.setAttribute("aria-label", "查看大图");
    box.innerHTML =
      '<button type="button" class="lb-close" aria-label="关闭">&#215;</button>' +
      '<button type="button" class="lb-nav prev" aria-label="上一张">&#8249;</button>' +
      '<figure class="lb-stage"><img class="lb-img" alt="" referrerpolicy="no-referrer">' +
      '<figcaption class="lb-caption"></figcaption></figure>' +
      '<button type="button" class="lb-nav next" aria-label="下一张">&#8250;</button>' +
      '<div class="lb-count"></div>';
    document.body.appendChild(box);
    document.body.classList.add("lb-open");
    lightbox = box;
    lbSync();

    box.addEventListener("click", function (ev) {
      var t = ev.target;
      if (!t || !t.closest) return;
      if (t.closest(".lb-close")) { closeLightbox(); return; }
      if (t.closest(".lb-nav.prev")) { lbMove(-1); return; }
      if (t.closest(".lb-nav.next")) { lbMove(1); return; }
      // 点背景（不是图片本身）关闭
      if (t === box || t.classList.contains("lb-stage")) closeLightbox();
    });
    document.addEventListener("keydown", onKey);
    var close = box.querySelector(".lb-close");
    if (close) { try { close.focus(); } catch (e) { /* 忽略 */ } }
  }

  // 手机上左右滑动换图
  var touchX = 0;
  document.addEventListener(
    "touchstart",
    function (ev) {
      if (!lightbox || !ev.touches || ev.touches.length !== 1) return;
      touchX = ev.touches[0].clientX;
    },
    { passive: true }
  );
  document.addEventListener(
    "touchend",
    function (ev) {
      if (!lightbox || !touchX) return;
      var end = (ev.changedTouches && ev.changedTouches[0]) || null;
      var dx = end ? end.clientX - touchX : 0;
      touchX = 0;
      if (Math.abs(dx) > 40) lbMove(dx < 0 ? 1 : -1);
    },
    { passive: true }
  );

  window.Gallery = {
    decorate: decorate,
    open: openLightbox,
    close: closeLightbox,
    // 纯函数，导出给单测用（见 tests/test_webapp_gallery.py）
    orderByText: orderByText,
  };
})();
