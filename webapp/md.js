/**
 * 白名单 Markdown 渲染（契约 6.5）。
 *
 * **为什么不用现成库、也不直接 innerHTML**：
 * 这里渲染的是模型输出。模型可能被"搜索结果"里的文字带偏，写出 `<script>` 或
 * `<img onerror=...>`。直接 innerHTML 就是把 XSS 递给用户。
 *
 * 做法：先把整段文本**全部转义**，再只对少量标记（粗体、列表、链接、图片）
 * 生成我们自己的标签。也就是说，输出里的每个 `<` 都来自这个文件，而不是来自输入。
 */
(function () {
  "use strict";

  // 图片只允许两个来源：本站资产、以及显式白名单。
  // 模型给的 origin（别人图床）自带防盗链、会过期，还可能是指纹追踪像素 —— 不渲染。
  var IMG_HOSTS = [
    "images.unsplash.com",
    "upload.wikimedia.org",
    "img.alicdn.com",
    "p0.ssl.qhimg.com",
  ];

  function escapeHtml(s) {
    return String(s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function safeUrl(url) {
    var u = String(url || "").trim();
    // 只认 https：http 在安全上下文里会被拦，放行只会多一个可点却打不开的链接；
    // javascript:/data: 这类则根本不该进 href 或 src。
    if (/^https:\/\//i.test(u)) return u;
    if (u.charAt(0) === "/") return u; // 本站 /assets/...
    return "";
  }

  function imgAllowed(url) {
    if (!url) return false;
    if (url.charAt(0) === "/") return url.indexOf("/assets/") === 0;
    try {
      var host = new URL(url, location.href).hostname;
      return IMG_HOSTS.indexOf(host) >= 0;
    } catch (e) {
      return false;
    }
  }

  function inline(text) {
    var out = escapeHtml(text);

    // 图片：![alt](url)
    out = out.replace(/!\[([^\]]*)\]\(([^)\s]+)\)/g, function (m, alt, url) {
      var u = safeUrl(url.replace(/&amp;/g, "&"));
      if (!imgAllowed(u)) return '<span class="img-blocked">[图片：' + alt + "]</span>";
      return (
        '<figure class="ph"><img src="' + escapeHtml(u) + '" alt="' + alt +
        '" loading="lazy" referrerpolicy="no-referrer">' +
        (alt ? "<figcaption>" + alt + "</figcaption>" : "") +
        "</figure>"
      );
    });

    // 链接：[text](url)
    out = out.replace(/\[([^\]]+)\]\(([^)\s]+)\)/g, function (m, label, url) {
      var u = safeUrl(url.replace(/&amp;/g, "&"));
      if (!u) return label;
      return (
        '<a href="' + escapeHtml(u) + '" target="_blank" rel="noopener noreferrer">' +
        label + "</a>"
      );
    });

    // 粗体、斜体、行内代码（顺序重要：先粗后斜，避免 *** 打架）
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
    out = out.replace(/`([^`\n]+)`/g, "<code>$1</code>");
    return out;
  }

  function render(src) {
    var lines = String(src || "")
      .replace(/\r\n/g, "\n")
      // 模型经常把整张表挤在一行里、用字面 <br> 换行。不先摊平成 \n 的话，
      // 整张表会被当成一个段落原样吐出来（页面上一排竖线，像没渲染）。
      // 两种写法都要收：``<br>`` 是模型直接写的，``&lt;br&gt;`` 是历史数据里
      // 已经被转义过一次的（后端从 app/text.py 起才统一规整，老消息还在库里）。
      .replace(/&lt;\s*br\s*\/?\s*&gt;/gi, "\n")
      .replace(/<br\s*\/?>/gi, "\n")
      .replace(/&nbsp;/gi, " ")
      .split("\n");
    var html = [];
    var i = 0;

    while (i < lines.length) {
      var line = lines[i];

      // 代码块
      if (/^```/.test(line)) {
        var buf = [];
        i++;
        while (i < lines.length && !/^```/.test(lines[i])) {
          buf.push(escapeHtml(lines[i]));
          i++;
        }
        i++;
        html.push("<pre><code>" + buf.join("\n") + "</code></pre>");
        continue;
      }

      // 分隔线
      if (/^\s*---+\s*$/.test(line)) {
        html.push("<hr>");
        i++;
        continue;
      }

      // 标题
      var h = line.match(/^(#{1,4})\s+(.*)$/);
      if (h) {
        var level = h[1].length + 1; // h1 留给页面标题，正文从 h2 起
        html.push("<h" + level + ">" + inline(h[2]) + "</h" + level + ">");
        i++;
        continue;
      }

      // 无序列表
      if (/^\s*[-*+]\s+/.test(line)) {
        var items = [];
        while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
          items.push("<li>" + inline(lines[i].replace(/^\s*[-*+]\s+/, "")) + "</li>");
          i++;
        }
        html.push("<ul>" + items.join("") + "</ul>");
        continue;
      }

      // 有序列表
      if (/^\s*\d+[.)]\s+/.test(line)) {
        var oitems = [];
        while (i < lines.length && /^\s*\d+[.)]\s+/.test(lines[i])) {
          oitems.push("<li>" + inline(lines[i].replace(/^\s*\d+[.)]\s+/, "")) + "</li>");
          i++;
        }
        html.push("<ol>" + oitems.join("") + "</ol>");
        continue;
      }

      // 表格（只支持 | a | b | 这种简单形式）
      // 分隔行里的竖线也要进字符类 —— 否则 |---|---| 这种多列表头匹配不上，
      // 整张表又退回成普通段落。
      if (/^\s*\|.*\|\s*$/.test(line) && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1] || "")) {
        var head = splitRow(line);
        i += 2;
        var rows = [];
        while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) {
          rows.push(splitRow(lines[i]));
          i++;
        }
        html.push(
          "<table><thead><tr>" +
            head.map(function (c) { return "<th>" + inline(c) + "</th>"; }).join("") +
            "</tr></thead><tbody>" +
            rows
              .map(function (r) {
                return "<tr>" +
                  r.map(function (c) { return "<td>" + inline(c) + "</td>"; }).join("") +
                  "</tr>";
              })
              .join("") +
            "</tbody></table>"
        );
        continue;
      }

      // 空行
      if (!line.trim()) {
        i++;
        continue;
      }

      // 段落（连续的图片/文字都并进一个段落）
      // 注意顺序：必须**逐行渲染再拼 <br>**。反过来先把各行用 "<br>" 连接、
      // 再丢给 inline()，那个 <br> 会被 escapeHtml 转成 &lt;br&gt;，
      // 页面上就会看到字面的 "<br>"（截图里那一排就是这个 bug）。
      var para = [];
      while (
        i < lines.length &&
        lines[i].trim() &&
        !/^```/.test(lines[i]) &&
        !/^(#{1,4})\s+/.test(lines[i]) &&
        !/^\s*[-*+]\s+/.test(lines[i]) &&
        !/^\s*\d+[.)]\s+/.test(lines[i]) &&
        !/^\s*---+\s*$/.test(lines[i])
      ) {
        para.push(lines[i]);
        i++;
      }
      html.push("<p>" + para.map(inline).join("<br>") + "</p>");
    }

    return html.join("");
  }

  function splitRow(line) {
    return line
      .trim()
      .replace(/^\|/, "")
      .replace(/\|$/, "")
      .split("|")
      .map(function (c) { return c.trim(); });
  }

  window.MD = { render: render, escape: escapeHtml };
})();
