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
 * 渲染器不该知道图集长什么样），这里把同一条回复里的 ``figure`` 摘出来合成一个
 * 容器，插在第一张图原来的位置 —— 阅读顺序不乱，正文里"上图/下图"还指得对。
 * 产物里有、正文没贴的图（模型漏抄 markdown）也并进同一个图集，按 URL 去重。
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

  window.Gallery = { decorate: decorate, open: openLightbox, close: closeLightbox };
})();
