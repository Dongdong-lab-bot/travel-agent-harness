/* 主逻辑：对话、事件流、tab 切换、SSE 重连。
 *
 * 这里是"纯搬运 + 转发"层 —— 原来网页演示能做的事一件都没少（6C.10），
 * 新增的只是把 tool_result 转发给 PlanPanel 去画卡片。
 * 渲染职责的边界是：**app.js 管对话与事件流，cards.js 管工具数据**。
 */
(function () {
  "use strict";

  var $ = function (id) { return document.getElementById(id); };
  var chat = $("chat"), trace = $("trace"), input = $("input"), send = $("send");
  var busy = false, steps = 0, pendingBubble = null, stepNo = 0;

  /* ---------------- 状态 ---------------- */
  fetch("/api/state").then(function (r) { return r.json(); }).then(function (s) {
    $("model").textContent = s.model;
    $("mode").textContent = s.demo ? "演示模式" : "真实模型";
    $("mode").className = "badge" + (s.demo ? " demo" : " live");
    // 演示模式下模型名已经是 FakeLLM，这里补一句"会发生什么"，免得有人拿它当真模型的输出。
    // 文案放在 title 里而不是页面上：手机上没有悬停，但长按能看到，也不占顶栏宽度。
    $("mode").title = s.demo
      ? "回复来自固定脚本，不调用任何模型、不花钱。要用真模型：run.bat web_server.py --lan"
      : "调用 .env 里配置的真实模型";
    // 工具清单只是"注册成功"的凭证，不必把 15 个名字全铺开 ——
    // 手机上一铺就是 4 行，能把输入框顶得很难看。
    var shown = s.tools.slice(0, 6);
    var chips = shown.map(function (t) {
      return '<span class="toolchip" title="' + esc(t.description) + '">' +
        esc(t.name) + "</span>";
    }).join("");
    if (s.tools.length > shown.length) {
      chips += '<span class="toolchip" title="' +
        esc(s.tools.map(function (t) { return t.name; }).join(" / ")) + '">等 ' +
        s.tools.length + " 个</span>";
    }
    $("toolhint").innerHTML = "已注册 " + s.tools.length + " 个工具：" + chips;

    if (window.PlanPanel) {
      window.PlanPanel.setMapKey(s.map_key || "");
    }
  }).catch(function () { /* 页面照样能用，只是没有工具清单 */ });

  /* ---------------- 工具函数 ---------------- */
  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  function fmtTime(ts) {
    if (!ts) return "";
    return new Date(ts * 1000).toTimeString().slice(0, 8);
  }

  function scrollBottom(el) { el.scrollTop = el.scrollHeight; }

  function flashTab(name) {
    var dot = $("dot-" + name);
    if (dot) dot.classList.add("on");
  }

  /* ---------------- tab 切换（窄屏） ---------------- */
  function setTab(name) {
    document.body.dataset.tab = name;
    var tabs = document.querySelectorAll(".tabbar button");
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].setAttribute("aria-selected", String(tabs[i].dataset.goto === name));
    }
    var dot = $("dot-" + name);
    if (dot) dot.classList.remove("on");
    // 地图容器刚从隐藏变可见：必须让它重新量一次尺寸，否则是一张空白图
    if (name === "plan" && window.PlanPanel) window.PlanPanel.refresh();
  }

  (function bindTabs() {
    var tabs = document.querySelectorAll(".tabbar button");
    for (var i = 0; i < tabs.length; i++) {
      (function (btn) {
        btn.addEventListener("click", function () { setTab(btn.dataset.goto); });
      })(tabs[i]);
    }
  })();

  /* ---------------- 对话气泡 ----------------
     只认**两种** markdown：图片 `![说明](地址)` 与链接 `[文字](https://地址)`；
     图片地址必须是同源 /assets/ 或 https，链接地址只允许 https。
     别的一律当纯文本（加粗、列表、裸 URL 都不解析）——理由很简单：
     解析得越多，越容易把模型输出的 HTML 当代码执行。

     顺序必须是「先整体转义 → 再换图片 → 最后换链接」：
     反过来（直接 innerHTML = text）等于把模型的输出当 HTML 跑，一个 <script>
     就能执行。先转义再替换，危险字符在这之前就已经变成实体了。 */
  function escapeHtml(text) {
    return String(text)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  /* 只认两种地址：本站 /assets/... 与 https://...（原型 http 不放行） */
  var IMG_RE = /!\[([^\]]*)\]\(((?:\/assets\/|https:\/\/)[^\s)]+)\)/g;
  /* 普通链接 `[文字](https://…)`：只放行 https，http / javascript: / data: 一概不认。
     只有"多图帖子降级"这一种场景会用到它 —— 图定不下来时，把原帖交给用户自己看。 */
  var LINK_RE = /\[([^\]\n]{1,80})\]\((https:\/\/[^\s)]+)\)/g;

  function richHtml(text) {
    return escapeHtml(text)
      /* 图片必须**先**替换：`![a](b)` 里也含 `[a](b)`，顺序反了链接会先把中括号吃掉，
         图片语法就此失效。 */
      .replace(IMG_RE, function (_all, alt, src) {
        /* alt 里可能出现 `[x](https://…)`（模型把 markdown 写进了标题），那样替换出来
           的 <a> 会落进 alt="…" 属性里，引号一撑就破出标签。方括号圆括号在这里本来
           也没有意义，直接去掉最省事。 */
        var cap = String(alt).replace(/[[\]()]/g, "");
        return '<img src="' + src + '" alt="' + cap + '"' +
          ' referrerpolicy="no-referrer" loading="lazy"' +
          " onerror=\"this.style.display='none'\" />";
      })
      .replace(LINK_RE, function (_all, label, href) {
        /* href 来自**已转义**的字符串：`"` 已经变成 `&quot;`，而 HTML 解析器只在遇到
           字面量引号时才结束属性值，实体不会截断它 —— 所以放进 href="…" 出不来。
           再挡一层实体与尖括号，属于纵深防御。 */
        if (/&quot;|&#|<|>/.test(href)) return _all;
        return '<a href="' + href + '" target="_blank"' +
          ' rel="noopener noreferrer nofollow">' + label + "</a>";
      });
  }

  function addMsg(who, text, cls) {
    var wrap = document.createElement("div");
    wrap.className = "msg " + cls;
    var whoEl = document.createElement("div");
    whoEl.className = "who";
    whoEl.textContent = who;
    var bubble = document.createElement("div");
    bubble.className = "bubble";
    if (cls === "bot") bubble.innerHTML = richHtml(text);
    else bubble.textContent = text;
    wrap.appendChild(whoEl);
    wrap.appendChild(bubble);
    chat.appendChild(wrap);
    scrollBottom(chat);
    return bubble;
  }

  /* ---------------- 事件渲染 ---------------- */
  var LABEL = {
    step_start: "开始新一轮",
    llm_response: "模型返回",
    tool_result: "工具执行完成",
    loop_detected: "检测到重复调用",
    max_steps_reached: "达到步数上限",
    final_answer: "生成最终答案",
    error: "出错了"
  };

  function detailOf(type, p) {
    p = p || {};
    if (type === "step_start") return "Agent 开始第 " + stepNo + " 轮循环";
    if (type === "llm_response") {
      var parts = [];
      if (p.content) parts.push(String(p.content));
      if (p.n_tool_calls) parts.push("决定调用 " + p.n_tool_calls + " 个工具");
      else parts.push("不需要调用工具");
      if (p.usage) parts.push("tokens: " + (p.usage.total_tokens == null ? "?" : p.usage.total_tokens));
      return parts.join(" · ");
    }
    if (type === "tool_result") {
      var name = p.name || "?";
      var ms = (p.elapsed_ms != null) ? " (" + Math.round(p.elapsed_ms) + " ms)" : "";
      var out = "工具 " + name + ms;
      if (p.content) out += "\n" + String(p.content);
      return out;
    }
    if (type === "loop_detected") {
      return "工具 " + (p.name || "?") + " 以相同参数被调用了 " + (p.count || "?") +
        " 次，已提醒模型收敛";
    }
    if (type === "max_steps_reached") return "已达最大步数，强制收尾";
    if (type === "final_answer") return (p.forced ? "（强制收尾）" : "") + String(p.content || "");
    if (type === "error") return String(p.message || "");
    return JSON.stringify(p);
  }

  function addEvent(ev) {
    var placeholder = trace.querySelector("#trace-empty");
    if (placeholder) placeholder.remove();

    var p = ev.payload || {};
    if (ev.type === "step_start") {
      stepNo = ev.step;
      steps = Math.max(steps, ev.step);
      $("stepcount").textContent = steps + " 步";
    }

    /* 工具结果转发给卡片层：**只转发成功的结果**（is_error 的返回也是 JSON，
       但结构不对，卡片层本来就会忽略；这里显式挡一道更清楚）。 */
    if (ev.type === "tool_result" && p.name && !p.is_error && window.PlanPanel) {
      window.PlanPanel.absorb(p.name, p.content || "");
    }

    var el = document.createElement("div");
    el.className = "ev " + ev.type;

    var head = document.createElement("div");
    head.className = "t";
    var nm = document.createElement("span");
    nm.className = "name";
    nm.textContent = LABEL[ev.type] || ev.type;
    var st = document.createElement("span");
    st.className = "step";
    st.textContent = "step " + ev.step + " · " + fmtTime(ev.ts);
    head.appendChild(nm);
    head.appendChild(st);

    var det = document.createElement("div");
    det.className = "detail";
    det.textContent = detailOf(ev.type, p);
    if ((det.textContent || "").length > 220) {
      det.classList.add("expandable");
      det.title = "点击展开/收起";
      det.addEventListener("click", function () { det.classList.toggle("open"); });
    }

    el.appendChild(head);
    el.appendChild(det);
    trace.appendChild(el);
    scrollBottom(trace);

    if (document.body.dataset.tab !== "trace") flashTab("trace");

    if (ev.type === "final_answer") finishWith(String(p.content || ""));
  }

  function finishWith(text) {
    if (pendingBubble) {
      pendingBubble.classList.remove("pending");
      // 最终答案里可能有景点配图（FR-51），走同一套最小 markdown 渲染
      pendingBubble.innerHTML = richHtml(text);
      pendingBubble = null;
    } else {
      addMsg("Agent", text, "bot");
    }
    setBusy(false);
  }

  /* ---------------- 发问 ---------------- */
  function setBusy(v) {
    busy = v;
    send.disabled = v;
    input.disabled = v;
    $("status").textContent = v ? "思考中…" : "空闲";
    $("status").className = "badge" + (v ? " busy" : "");
  }

  function ask() {
    var text = input.value.trim();
    if (!text || busy) return;
    var placeholder = chat.querySelector("#chat-empty");
    if (placeholder) placeholder.remove();

    addMsg("你", text, "user");
    pendingBubble = addMsg("Agent", "正在思考…", "bot");
    pendingBubble.classList.add("pending");
    input.value = "";
    input.style.height = "46px";
    setBusy(true);

    fetch("/api/ask", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text: text })
    }).then(function (r) {
      if (!r.ok) throw new Error("服务返回 HTTP " + r.status);
      return r.json();
    }).then(function (d) {
      if (!d.ok) finishWith("[请求失败] " + (d.error || "未知错误"));
    }).catch(function (e) {
      /* 这里的报错原本直接是 "TypeError: Failed to fetch"，用户看了无从下手。
         它只有两种来源，分开说清楚：
         1) 请求根本没发出去（断网 / 后台服务已经退出）—— 本地演示最常见就是
            启动脚本那个黑窗口被关了，服务随之结束；
         2) 服务在，但返回的不是正常 JSON（崩了 / 被代理拦截）。 */
      console.error("[ask] 请求失败", e);
      var offline = e && e.name === "TypeError";
      finishWith(
        offline
          ? "[连接不上后台服务] 页面本身还开着，但处理问题的服务已经停了。" +
            "请确认「启动网页演示.bat」那个黑窗口还在运行（关掉窗口服务就停），" +
            "重新启动后再刷新本页重问一次。"
          : "[这次没问出去] " + (e && e.message ? e.message : e) +
            " 服务可能刚重启或出现异常，刷新页面后重试。"
      );
    });
  }

  send.addEventListener("click", ask);
  input.addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(); }
  });
  input.addEventListener("input", function () {
    input.style.height = "auto";
    input.style.height = Math.min(input.scrollHeight, 140) + "px";
  });

  $("reset").addEventListener("click", function () {
    if (busy) return;
    fetch("/api/reset", { method: "POST" }).then(function () {
      chat.innerHTML = "";
      trace.innerHTML = "";
      steps = 0;
      stepNo = 0;
      $("stepcount").textContent = "0 步";
      $("dot-trace").classList.remove("on");
      $("dot-plan").classList.remove("on");

      var ce = document.createElement("div");
      ce.className = "empty";
      ce.id = "chat-empty";
      ce.innerHTML = "问点什么试试 —— 另外两个面板会同步显示 Agent 的每一步和整理好的行程。";
      chat.appendChild(ce);

      var te = document.createElement("div");
      te.className = "empty";
      te.id = "trace-empty";
      te.innerHTML = "这里会逐条显示 Agent 的思考与动作。";
      trace.appendChild(te);

      if (window.PlanPanel) window.PlanPanel.clear();
      setTab("chat");
    });
  });

  /* ---------------- SSE ---------------- */
  function connect() {
    var es = new EventSource("/api/events");
    es.onmessage = function (m) {
      try { addEvent(JSON.parse(m.data)); } catch (_) { /* 坏行跳过，别让一条脏数据毁掉整页 */ }
    };
    es.onerror = function () {
      es.close();
      setTimeout(connect, 1500);   // 断了就重连
    };
  }

  /* --------------- PWA（6C.12）---------------
   * 注册 service worker，让页面能装到主屏、断网也能打开。
   *
   * 关键是 `isSecureContext` 这道判断 —— **不是可选的**：
   * 浏览器只允许在"安全上下文"（https、localhost、127.0.0.1）里注册 SW。
   * 拿手机通过 http://192.168.x.x 访问时，页面本身完全正常，
   * 但 SW 注册会抛 `SecurityError`，而且**"安装应用"的提示也不会出现**。
   * 这不是 bug，是浏览器的硬规定。所以这里不静默失败：把这句实话
   * 显示在顶栏，省得人以为是自己手机的问题。
   *
   * iOS 走的是另一条路：Safari 不要求 https 也能"添加到主屏幕"，
   * 只是没有 SW、没有离线缓存（靠的是 index.html 里的 apple-* 那几个 meta）。
   */
  function setupPwa() {
    var secure = window.isSecureContext === true;
    var localHosts = ["127.0.0.1", "localhost", "[::1]"];
    var isLocal = localHosts.indexOf(location.hostname) >= 0;
    var hasSW = "serviceWorker" in navigator;

    if (hasSW && secure) {
      navigator.serviceWorker.register("/sw.js").catch(function (e) {
        // 注册失败不影响页面本身，控制台留一条就够了
        console.warn("service worker 注册失败：", e && e.message);
      });
      return;
    }

    if (!secure && !isLocal) {
      var badge = document.createElement("span");
      badge.className = "badge";
      badge.id = "pwa-hint";
      badge.title =
        "浏览器要求 https 或 localhost 才允许安装成应用。" +
        "iOS Safari 仍可用「分享 → 添加到主屏幕」；Android 需要 https。";
      badge.textContent = "未启用离线（http 局域网）";
      var header = document.querySelector("header");
      if (header) header.appendChild(badge);
    }
  }

  setupPwa();

  connect();
  input.focus();
})();
