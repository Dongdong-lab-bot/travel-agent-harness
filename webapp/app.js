/**
 * 应用主控：路由、状态、首页、侧栏、个人页。
 *
 * 刻意不用框架：这个项目所有验收都是"打开页面、做一件事、看结果"，
 * 引入构建链只会让"双击就能跑"这条性质消失（契约 D-4）。
 */
(function () {
  "use strict";

  var S = {
    user: null,
    state: null,
    profile: null,      // /api/me/profile 的最近一次结果（气泡、选点都用它）
    convs: [],
    currentId: null,
    convCity: "",       // 当前会话的城市：地图定位全挂时的最后一级兜底
    messages: [],
    artifacts: [],
    running: false,
    tab: "flow",
    searchTimer: 0,
    // 用户拖出来的输入框高度（px）。0 = 没拖过，跟着内容长。
    inputMin: 0,
  };

  // ---------------------------------------------------------------- API

  async function api(path, opts) {
    opts = opts || {};
    var init = {
      method: opts.method || "GET",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
    };
    if (opts.body !== undefined) init.body = JSON.stringify(opts.body);
    var timer = 0;
    var ctrl = null;
    if (opts.timeout) {
      ctrl = new AbortController();
      init.signal = ctrl.signal;
      timer = setTimeout(function () { ctrl.abort(); }, opts.timeout);
    }
    var res;
    try {
      res = await fetch("/api" + path, init);
    } catch (e) {
      if (e && e.name === "AbortError") {
        var te = new Error("连接超时");
        te.code = "timeout";
        throw te;
      }
      throw e;
    } finally {
      if (timer) clearTimeout(timer);
    }
    var data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      var msg = (data && (data.message || data.detail)) || ("请求失败 " + res.status);
      // 会话过期：直接去登录页。留在这里每个请求都会 401，用户只会看到一串报错。
      if (res.status === 401 && location.pathname.indexOf("/login") !== 0) {
        location.href = "/login";
      }
      var err = new Error(msg);
      err.status = res.status;
      err.code = (data && data.error) || "";
      throw err;
    }
    return data;
  }

  // ---------------------------------------------------------------- 工具

  function $(sel, root) { return (root || document).querySelector(sel); }
  function $$(sel, root) { return Array.prototype.slice.call((root || document).querySelectorAll(sel)); }

  function esc(s) { return window.MD ? window.MD.escape(s) : String(s); }

  /** 加载内容时的小游循环动图占位（点击会话、右侧面板等待数据时共用）。
   *
   * 动图是 8fps / 200px 的透明 WebP，循环眨眼＋光环闪烁；系统开了
   * 「减弱动态效果」时由 <picture> 换静态 PNG，避免无休止的动效。
   * ``small`` 给右侧面板等窄区域用。文案由调用方传入，这里补省略号。
   */
  function loadingHtml(text, small) {
    return (
      '<div class="xy-loading' + (small ? " sm" : "") + '" role="status" aria-live="polite">' +
      '<picture><source media="(prefers-reduced-motion: reduce)" ' +
      'srcset="/assets/illustrations/xiaoyou-loading.png">' +
      '<img class="xy-loading-img" src="/assets/illustrations/xiaoyou-loading.webp" ' +
      'alt="" width="200" height="200" decoding="async"></picture>' +
      '<div class="xy-loading-text">' + esc(text) + "…</div></div>"
    );
  }

  /** ``"22.482923,113.916454"`` —— ``plan_route`` 的坐标入参就长这样。 */
  var COORD_RE = /^\s*-?\d{1,3}(?:\.\d+)?\s*[,，]\s*-?\d{1,3}(?:\.\d+)?\s*$/;

  /** 地点对象 -> 能给人看的一行字。
   *
   *  ## 为什么需要它
   *
   *  ``plan_route`` 的两端允许直接传 ``"纬度,经度"``（无歧义、省一次地理编码），
   *  早期产物里 ``name`` 就原样存成了那串数字。卡片和地图标签都直接显示
   *  ``name``，界面上于是出现「22.482923,113.916454 → 蛇口价值工厂」这种
   *  半截数字（用户 2026-12-04 反馈）。
   *
   *  后端已改成"入参是坐标就补一次逆地理"（见 ``map._readable_place``），
   *  这里兜住**历史产物**和逆地理失败的情况：认得出是坐标就换一句人话，
   *  绝不把数字摆给用户。宁可说"地图选点"，也不能让用户去读经纬度。
   */
  function placeName(p, fallback) {
    var name = p && p.name != null ? String(p.name).trim() : "";
    if (name && !COORD_RE.test(name)) return name;
    return fallback || "地图选点";
  }

  function toast(msg) {
    var el = $("#toast");
    el.textContent = msg;
    el.classList.add("on");
    clearTimeout(el._t);
    el._t = setTimeout(function () { el.classList.remove("on"); }, 2200);
  }

  function fmtTime(ts) {
    if (!ts) return "";
    var d = new Date(ts * 1000);
    var now = new Date();
    var sameDay = d.toDateString() === now.toDateString();
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    if (sameDay) return hh + ":" + mm;
    return (d.getMonth() + 1) + "月" + d.getDate() + "日";
  }

  function fmtDuration(ms) {
    if (!ms) return "0s";
    if (ms < 1000) return ms + "ms";
    var s = ms / 1000;
    return s < 10 ? s.toFixed(1) + "s" : Math.round(s) + "s";
  }

  function fmtTokens(n) {
    return (n || 0).toLocaleString("zh-CN");
  }

  // 输入框灰字轮播：每次真的发出一条消息就换下一句，7 条轮完回到第一条。
  // 首页与对话页共用一个游标——首页发出的那一句跳到对话页后，正好接着下一句。
  // 首句用「小游已就绪」：刚打开新会话时还没聊过，“还想去哪”缺少语境，放最后一句。
  var COMPOSER_HINTS = [
    "小游已就绪",
    "不知道从哪问起？让小游帮你出个主意",
    "有什么能帮到你，随时告诉小游",
    "查景点、排路线、算预算，问小游就行",
    "想去哪些地方玩？小游帮你安排",
    "想去哪儿、玩几天、和谁一起？说给小游听",
    "还想去哪？告诉小游",
  ];
  var composerHintIdx = 0;

  /** 写到两个输入框的 placeholder（不是 value，用户已经打过的字不受影响）。 */
  function paintComposerHint() {
    var text = COMPOSER_HINTS[composerHintIdx];
    ["#hero-input", "#chat-input"].forEach(function (sel) {
      var el = $(sel);
      if (el) el.setAttribute("placeholder", text);
    });
  }

  function nextComposerHint() {
    composerHintIdx = (composerHintIdx + 1) % COMPOSER_HINTS.length;
    paintComposerHint();
  }

  function greeting() {
    var h = new Date().getHours();
    if (h < 6) return "夜深啦，还想出去走走？";
    if (h < 11) return "早上好呀，今天想去哪儿玩？";
    if (h < 14) return "中午好，想去哪儿逛逛？";
    if (h < 18) return "下午好呀，安排一场小旅行？";
    return "晚上好，来计划下一次出发吧";
  }

  // ---------------------------------------------------------------- 路由

  function go(path, replace) {
    if (replace) history.replaceState({}, "", path);
    else history.pushState({}, "", path);
    route();
  }

  function showView(name) {
    document.body.classList.toggle("auth-view", name === "auth");
    // 首页自带「最近的对话」，左边聊天列表收起来（见 style.css 的 body.home-view）。
    document.body.classList.toggle("home-view", name === "home");
    $$(".view").forEach(function (v) { v.classList.remove("on"); });
    var el = $("#view-" + name);
    if (el) el.classList.add("on");
    syncMeTip();
  }

  function route() {
    var path = location.pathname;
    closeDrawers();

    // 没登录时只认登录/注册两页；已登录再访问它们就回首页
    if (path.indexOf("/login") === 0 || path.indexOf("/register") === 0) {
      if (S.user) { go("/", true); return; }
      showAuth(path.indexOf("/register") === 0 ? "register" : "login");
      return;
    }

    // 首页和"我的"没有行程可看，右侧面板留着只会挤窄正文
    var isChat = path.indexOf("/c/") === 0;
    $("#app").classList.toggle("no-panel", !isChat);
    syncLayoutButtons();

    if (isChat) {
      var id = path.slice(3).split("/")[0];
      showView("chat");
      window.Chat.open(id);
      return;
    }
    if (path.indexOf("/me") === 0) {
      showView("me");
      renderMe();
      return;
    }
    showView("home");
    renderHome();
  }

  // ---------------------------------------------------------------- 首页

  function renderHome() {
    $("#home-hello").textContent = greeting();
    var name = (S.user && S.user.nickname) || "";
    $("#home-sub").textContent = name
      ? name + "，想去哪儿？说一句就行，我来查资料、排路线、算预算。"
      : "说一句就行，我来查资料、排路线、算预算。";

    renderRecents();
    loadHomeCards();
  }

  /**
   * 推荐与模板来自 `/api/home`（契约 4.5）。**失败不影响首页**：
   * 取不到就不显示那一块，输入框和最近对话照常可用。
   */
  async function loadHomeCards() {
    var data;
    try {
      data = await api("/home");
    } catch (e) {
      return;
    }
    if (data.greeting) $("#home-hello").textContent = data.greeting;
    if (data.subtitle) $("#home-sub").textContent = data.subtitle;

    var recs = data.recommendations || [];
    var recBox = $("#home-recs");
    if (recBox) {
      if (!recs.length) {
        $("#home-recs-wrap").style.display = "none";
      } else {
        $("#home-recs-wrap").style.display = "";
        $("#home-recs-title").textContent = (data.city || "") + " · 值得先去";
        recBox.innerHTML = recs
          .map(function (r) {
            return (
              '<div class="rec-card" data-name="' + esc(r.name) + '">' +
              '<div class="t">' + esc(r.name) + "</div>" +
              '<div class="r">' + esc(r.reason || "") + "</div>" +
              (r.points ? '<div class="p">' + esc(r.points) + "</div>" : "") +
              "</div>"
            );
          })
          .join("");
        $$(".rec-card", recBox).forEach(function (el) {
          el.addEventListener("click", function () {
            submitHome(el.dataset.name + " 值得去吗？门票、开放时间和怎么去帮我查一下");
          });
        });
      }
    }

    var tplBox = $("#home-tpls");
    if (tplBox) {
      tplBox.innerHTML = (data.templates || [])
        .map(function (t) {
          return (
            '<div class="tpl-card" data-q="' + esc(t.prompt) + '">' + esc(t.title) +
            '<span class="d">' + (t.days || 1) + " 天</span></div>"
          );
        })
        .join("");
      $$(".tpl-card", tplBox).forEach(function (el) {
        el.addEventListener("click", function () { submitHome(el.dataset.q); });
      });
    }
  }

  function renderRecents() {
    var recent = S.convs.slice(0, 6);
    var box = $("#home-recents");
    if (!box) return;
    if (!recent.length) {
      box.innerHTML = '<div class="empty-tab">还没有对话。在上面说一句，就开始了。</div>';
      return;
    }
    box.innerHTML = recent
      .map(function (c) {
        return (
          '<div class="recent-card" data-id="' + esc(c.id) + '">' +
          '<div class="t">' + esc(c.title) + "</div>" +
          '<div class="s">' + (c.message_count || 0) + " 条 · " + fmtTime(c.updated_at) + "</div>" +
          "</div>"
        );
      })
      .join("");
    $$(".recent-card", box).forEach(function (el) {
      el.addEventListener("click", function () { go("/c/" + el.dataset.id); });
    });
  }

  function submitHome(text) {
    text = (text || "").trim();
    if (!text) return;
    $("#hero-input").value = "";
    createAndSend(text);
  }

  async function createAndSend(text) {
    try {
      var conv = await api("/conversations", { method: "POST", body: {} });
      await loadConvs();
      go("/c/" + conv.id);
      await window.Chat.opened(conv.id);
      window.Chat.send(text);
    } catch (e) {
      toast(e.message || "没能新建对话");
    }
  }

  // ---------------------------------------------------------------- 侧栏

  async function loadConvs() {
    try {
      var data = await api("/conversations?limit=50");
      S.convs = data.items || [];
      renderConvList(S.convs);
      if (location.pathname === "/") renderHome();
    } catch (e) {
      /* 侧栏加载失败不该挡住主流程 */
    }
  }

  function renderConvList(items) {
    var box = $("#conv-list");
    if (!items.length) {
      box.innerHTML = '<div class="empty-tab">没有对话</div>';
      return;
    }
    box.innerHTML = items
      .map(function (c) {
        var active = c.id === S.currentId ? " active" : "";
        return (
          '<div class="conv-item' + active + '" data-id="' + esc(c.id) + '">' +
          '<span class="t">' + esc(c.title) + "</span>" +
          '<span class="s">' + fmtTime(c.updated_at) + "</span>" +
          "</div>"
        );
      })
      .join("");
    $$(".conv-item", box).forEach(function (el) {
      el.addEventListener("click", function () {
        if (el.dataset.id !== S.currentId) go("/c/" + el.dataset.id);
      });
      // 右键 → 删除。**只在会话项上拦**，页面别处的右键（复制/检查）照常
      el.addEventListener("contextmenu", function (e) {
        e.preventDefault();
        openConvMenu(el.dataset.id, el.querySelector(".t").textContent, e.clientX, e.clientY);
      });
    });
  }

  function markActiveConv() {
    $$(".conv-item").forEach(function (el) {
      el.classList.toggle("active", el.dataset.id === S.currentId);
    });
  }

  // ------------------------------------------------------ 会话右键菜单 / 删除

  var menuConvId = "";

  /** 在鼠标位置弹一个只有一个选项的菜单。
   *
   *  为什么不用浏览器自带菜单做删除：那是全站行为，右键正文也会出现，
   *  而且没法把"删除"染成红色（危险动作必须一眼看出来）。 */
  function openConvMenu(convId, title, x, y) {
    var menu = $("#conv-menu");
    if (!menu) return;
    menuConvId = convId;
    menu.dataset.title = title || "";
    menu.innerHTML = '<button type="button" data-act="delete" class="danger">删除聊天</button>';
    menu.classList.add("on");

    // 先显示再量尺寸：display:none 时 offsetWidth 是 0，算出来永远贴左边
    var w = menu.offsetWidth || 128;
    var h = menu.offsetHeight || 40;
    menu.style.left = Math.max(8, Math.min(x, window.innerWidth - w - 8)) + "px";
    menu.style.top = Math.max(8, Math.min(y, window.innerHeight - h - 8)) + "px";

    menu.querySelector("[data-act]").addEventListener("click", function () {
      var id = menuConvId;
      var t = menu.dataset.title;
      closeConvMenu();
      deleteConversation(id, t);
    });
  }

  function closeConvMenu() {
    var menu = $("#conv-menu");
    if (menu) menu.classList.remove("on");
  }

  /** 通用确认框（返回 Promise<boolean>）。
   *
   *  **不用 `window.confirm`**：它挡不住误触（回车默认"确定"），而且删会话是
   *  不可逆操作 —— 必须让用户看清"删的是哪个会话"再点。
   */
  function confirmDialog(opts) {
    return new Promise(function (resolve) {
      var box = $("#confirm");
      if (!box) { resolve(false); return; }
      box.innerHTML =
        '<div class="modal-card" role="dialog" aria-modal="true">' +
        '<h3>' + esc(opts.title || "确认操作？") + "</h3>" +
        '<p>' + esc(opts.desc || "") + "</p>" +
        '<div class="modal-actions">' +
        '<button type="button" class="btn" data-act="cancel">' + esc(opts.cancel || "取消") + "</button>" +
        '<button type="button" class="btn danger-solid" data-act="ok">' + esc(opts.ok || "确定") + "</button>" +
        "</div></div>";
      box.classList.add("on");

      function done(v) {
        box.classList.remove("on");
        box.innerHTML = "";
        box.removeEventListener("click", onClick);
        document.removeEventListener("keydown", onKey);
        resolve(v);
      }
      function onClick(e) {
        var btn = e.target.closest ? e.target.closest("[data-act]") : null;
        if (btn) { done(btn.dataset.act === "ok"); return; }
        if (e.target === box) done(false);        // 点遮罩＝取消
      }
      function onKey(e) { if (e.key === "Escape") done(false); }

      box.addEventListener("click", onClick);
      document.addEventListener("keydown", onKey);
    });
  }

  /** 彻底删除一个会话：库里的消息/产物/图片记录一起走，面板与地图立刻清空。
   *
   *  磁盘上的图片文件**不删** —— 那是按 `sha1(原图URL)` 命名、跨会话共享的
   *  内容缓存，删了别的会话会裂图（后端的 `delete_conversation(hard=True)`
   *  也只清记录）。
   */
  async function deleteConversation(convId, title) {
    var ok = await confirmDialog({
      title: "删除这个对话？",
      desc: "「" + (title || "这个对话") + "」的聊天记录、行程、路线和配图记录都会永久删除，无法恢复。",
      ok: "删除",
    });
    if (!ok) return;

    try {
      await api("/conversations/" + convId + "?hard=1", { method: "DELETE" });
    } catch (e) {
      toast(e.message || "删除失败");
      return;
    }

    var wasCurrent = convId === S.currentId;
    S.convs = S.convs.filter(function (c) { return c.id !== convId; });
    renderConvList(S.convs);

    if (wasCurrent) {
      // 面板是"当前会话的投影"，会话没了就必须一起清，否则旧路线还挂在那儿
      S.currentId = null;
      S.messages = [];
      S.artifacts = [];
      if (window.Tabs) window.Tabs.reset(null);
      if (window.RouteMap) window.RouteMap.clear();
      go("/");
    } else {
      loadConvs();
    }
    toast("已删除");
  }

  function onSearchInput(e) {
    var q = e.target.value.trim();
    clearTimeout(S.searchTimer);
    if (!q) { renderConvList(S.convs); return; }
    S.searchTimer = setTimeout(async function () {
      try {
        var data = await api("/conversations/search?limit=20&q=" + encodeURIComponent(q));
        renderSearchResults(data.items || [], q);
      } catch (err) {
        toast("搜索失败");
      }
    }, 260);
  }

  function renderSearchResults(items, q) {
    var box = $("#conv-list");
    if (!items.length) {
      box.innerHTML = '<div class="empty-tab">没搜到「' + esc(q) + "」</div>";
      return;
    }
    box.innerHTML = items
      .map(function (r) {
        return (
          '<div class="search-result" data-id="' + esc(r.conversation_id) + '">' +
          '<div class="t">' + esc(r.conversation_title) + "</div>" +
          '<div class="p">' + esc(r.snippet).replace(/\[\[/g, "<b>").replace(/\]\]/g, "</b>") + "</div>" +
          '<div class="d">' + fmtTime(r.created_at) + "</div>" +
          "</div>"
        );
      })
      .join("");
    $$(".search-result", box).forEach(function (el) {
      el.addEventListener("click", function () { go("/c/" + el.dataset.id); });
    });
  }

  // ---------------------------------------------------------------- 个人页

  var meProfile = null;

  var PROFILE_FIELDS = [
    ["wake_habit", "作息", "select", ["", "early", "normal", "late"]],
    ["transport_pref", "交通偏好", "select", ["", "transit", "walk", "drive", "mixed"]],
    ["budget_level", "预算档位", "select", ["", "economy", "comfort", "luxury"]],
    ["diet", "饮食", "text", "例如 不吃辣"],
  ];

  var HOME_KINDS = [
    ["", "未设置"],
    ["home", "家"],
    ["school", "学校"],
    ["work", "公司 / 单位"],
    ["other", "其他"],
  ];

  var SELECT_LABEL = {
    early: "早起型", normal: "正常", late: "夜猫子",
    transit: "公共交通", walk: "多走路", drive: "自驾", mixed: "混合",
    economy: "经济", comfort: "舒适", luxury: "品质",
  };

  function homeKindOptions(current) {
    return HOME_KINDS.map(function (pair) {
      var value = pair[0], label = pair[1];
      return '<option value="' + esc(value) + '"' + (value === (current || "") ? " selected" : "") +
        ">" + label + "</option>";
    }).join("");
  }

  async function renderMe() {
    var profile = {};
    try { profile = await api("/me/profile"); } catch (e) { /* 忽略 */ }
    meProfile = profile || {};
    S.profile = meProfile;
    syncMeTip();

    var rows = PROFILE_FIELDS.map(function (f) {
      var key = f[0], label = f[1], type = f[2];
      var val = profile[key] == null ? "" : profile[key];
      if (type === "select") {
        var opts = f[3].map(function (o) {
          var text = o === "" ? "未设置" : (SELECT_LABEL[o] || o);
          return '<option value="' + esc(o) + '"' + (o === val ? " selected" : "") + ">" + text + "</option>";
        }).join("");
        return '<div class="field"><label>' + label + "</label>" +
          '<select data-k="' + key + '">' + opts + "</select></div>";
      }
      return '<div class="field"><label>' + label + "</label>" +
        '<input data-k="' + key + '" value="' + esc(val) + '" placeholder="' + esc(f[3] || "") + '"></div>';
    }).join("");

    var homeHtml =
      '<div class="field"><label for="me-home-city">常住城市</label>' +
      '<input id="me-home-city" data-k="home_city" value="' + esc(profile.home_city || "") + '" placeholder="例如 深圳"></div>' +
      '<div class="field addr-field"><label for="me-home-place">常住地址</label>' +
      '<input id="me-home-place" data-k="home_place" value="' + esc(profile.home_place || "") + '" placeholder="点「地图标记」选择常住地址" readonly>' +
      '<button type="button" class="btn-ghost me-pick-btn" id="me-pick-addr">地图标记</button></div>' +
      '<div class="field"><label for="me-home-kind">地址性质</label>' +
      '<select id="me-home-kind" data-k="home_kind">' + homeKindOptions(profile.home_kind) + "</select></div>" +
      '<div class="me-subhint">选「家」或「学校」后，以后说“回家 / 回学校”，小游就知道是哪里。</div>' +
      '<div class="field"><label for="me-current-place">当前位置</label>' +
      '<input id="me-current-place" value="' + esc(profile.current_place || "") + '" placeholder="还没有定位记录" readonly>' +
      '<button type="button" class="btn-ghost me-locate-btn" id="me-locate-now">定位</button></div>' +
      '<div class="me-subhint">和聊天里的「更新当前位置」联动：带位置发消息后，这里会自动更新。</div>';

    $("#me-fields").innerHTML = homeHtml + rows;
    $("#me-home-place") && $("#me-home-place").addEventListener("click", openAddrPicker);
    $("#me-pick-addr") && $("#me-pick-addr").addEventListener("click", openAddrPicker);
    $("#me-locate-now") && $("#me-locate-now").addEventListener("click", locateCurrentForProfile);

    var acc = $("#me-account");
    if (acc) acc.textContent = (S.user && S.user.email) ? "账号：" + S.user.email : "";

    try {
      var mem = await api("/me/memories");
      var items = mem.items || [];
      $("#me-memories").innerHTML = items.length
        ? items.map(function (m) {
            var tag = m.source === "inferred"
              ? '<span class="mem-tag inferred">我猜的</span>'
              : '<span class="mem-tag">你告诉我的</span>';
            return '<div class="mem-item"><span>' + tag + " " + esc(m.key) + "：" + esc(m.value) +
              '</span><button class="btn-ghost" data-mem="' + esc(m.id) + '">删除</button></div>';
          }).join("")
        : '<div class="empty-tab">还没有记忆。我只会记住你明确说过的偏好。</div>';

      $$("#me-memories [data-mem]").forEach(function (btn) {
        btn.addEventListener("click", async function () {
          try {
            await api("/me/memories/" + btn.dataset.mem, { method: "DELETE" });
            renderMe();
          } catch (e) { toast("删除失败"); }
        });
      });
    } catch (e) { /* 忽略 */ }
  }

  async function saveProfile() {
    var patch = {};
    $$("#me-fields [data-k]").forEach(function (el) {
      var v = el.value;
      if (v !== "") patch[el.dataset.k] = v;
    });
    try {
      var saved = await api("/me/profile", { method: "PATCH", body: patch });
      meProfile = saved || meProfile || {};
      S.profile = meProfile;
      toast("已保存");
    } catch (e) { toast(e.message || "保存失败"); }
  }

  // ---------------------------------------------------------------- 「我的」提醒气泡

  function meTipAllowed() {
    if (!S.profile || S.profile.me_tip_dismissed) return false;
    if (document.body.classList.contains("home-view")) return false;
    if (document.body.classList.contains("auth-view")) return false;
    if (location.pathname.indexOf("/me") === 0) return false;
    // 首页左侧列表已隐藏，气泡在 sidebar 里自然看不见；这里再兜一层
    var sidebar = $("#sidebar");
    if (sidebar && getComputedStyle(sidebar).display === "none") return false;
    return true;
  }

  /** 新用户（没点过「我已知道，不再显示」）只要侧栏可见就一直显示；
   *  点了之后按账号写入画像，永久不再出现。 */
  function syncMeTip() {
    var tip = $("#me-tip");
    if (!tip) return;
    tip.hidden = !meTipAllowed();
  }

  async function dismissMeTip(e) {
    if (e) { e.preventDefault(); e.stopPropagation(); }
    try {
      var saved = await api("/me/profile", { method: "PATCH", body: { me_tip_dismissed: true } });
      meProfile = Object.assign({}, meProfile || {}, saved || {}, { me_tip_dismissed: true });
      S.profile = meProfile;
      syncMeTip();
      toast("已关闭这个提醒");
    } catch (err) { toast(err.message || "操作失败"); }
  }

  async function loadProfileForUi() {
    try {
      var p = await api("/me/profile");
      meProfile = p || {};
      S.profile = meProfile;
    } catch (e) {
      S.profile = S.profile || {};
    }
    syncMeTip();
  }

  function initMeTip() {
    var btn = $("#me-tip-never");
    if (btn) btn.addEventListener("click", dismissMeTip);
  }

  // ---------------------------------------------------------------- 「我的」页定位

  /** 与路线页「定位」同一套：浏览器定位（WGS-84→GCJ-02），逆地理取地址文本，
   *  写进画像的「当前位置」，并立刻更新框里的文字。 */
  async function locateCurrentForProfile() {
    var btn = $("#me-locate-now");
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    btn.textContent = "定位中…";
    try {
      var pos = window.RouteMap && window.RouteMap.locateFresh
        ? await window.RouteMap.locateFresh()
        : null;
      if (!pos) {
        toast("拿不到定位：请在浏览器里允许位置权限（需要 HTTPS 或本机 localhost）");
        return;
      }
      var lat = Number(pos.lat), lng = Number(pos.lng);
      var label = "";
      try {
        var rev = await api("/reverse_geocode?lat=" + lat.toFixed(6) + "&lng=" + lng.toFixed(6), { timeout: 9000 });
        if (rev && rev.ok) label = String(rev.label || rev.address || "").trim();
      } catch (e) { /* 逆地理失败就先用坐标文本 */ }
      var place = (label || (lat.toFixed(5) + ", " + lng.toFixed(5))).slice(0, 120);
      var saved = await api("/me/profile", {
        method: "PATCH",
        body: {
          current_place: place,
          current_lat: lat,
          current_lng: lng,
          current_updated_at: Date.now() / 1000,
        },
      });
      meProfile = saved || Object.assign({}, meProfile || {}, { current_place: place, current_lat: lat, current_lng: lng });
      S.profile = meProfile;
      var input = $("#me-current-place");
      if (input) input.value = place;
      toast("当前位置已更新");
    } catch (e) {
      toast(e.message || "定位失败");
    } finally {
      btn.disabled = false;
      btn.textContent = "定位";
    }
  }

  // ---------------------------------------------------------------- 常住地址地图选点

  var addrMap = null;
  var addrOpen = false;
  var addrSeq = 0;
  var addrTimer = 0;
  var addrPoint = null;
  var addrInfo = null;
  var addrKind = "home";
  var addrLocating = false;

  function setAddrTip(text, busy) {
    var tip = $("#addr-tip");
    if (!tip) return;
    tip.textContent = text;
    tip.classList.toggle("busy", !!busy);
  }

  function setAddrSave(enabled) {
    var btn = $("#addr-save");
    if (btn) btn.disabled = !enabled;
  }

  function renderAddrKind() {
    $$(".addr-kind-pills button").forEach(function (btn) {
      var on = btn.dataset.kind === addrKind;
      btn.classList.toggle("on", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }

  function initAddrMap() {
    if (addrMap) return Promise.resolve(addrMap);
    var el = $("#addr-map");
    if (!el || !el.offsetWidth) return Promise.resolve(null);
    var mask = $("#addr-map-mask");
    if (!window.RouteMap || !window.RouteMap.loadSdk) {
      if (mask) mask.hidden = true;
      return Promise.resolve(null);
    }
    if (mask) { mask.hidden = false; mask.textContent = "地图加载中…"; }
    try { window.RouteMap.setKey(S.state && S.state.map_key); } catch (e) { /* ignore */ }
    return window.RouteMap.loadSdk().then(function () {
      if (!window.TMap) throw new Error("no TMap");
      if (!addrMap) {
        addrMap = new TMap.Map(el, {
          center: new TMap.LatLng(34.27, 108.95),
          zoom: 5,
          minZoom: 5,
          maxZoom: 19,
          pitch: 0,
          rotation: 0,
          viewMode: "2D",
          showControl: true,
          baseMap: { type: "vector", features: ["base", "building3d", "point", "label"] },
        });
        try { addrMap.setDraggable(true); } catch (e) { /* ignore */ }
        try { addrMap.setScrollable(true); } catch (e) { /* ignore */ }
        try {
          addrMap.on("idle", function () { if (addrOpen) scheduleAddrRead(); });
        } catch (e) { /* ignore */ }
      }
      if (mask) mask.hidden = true;
      return addrMap;
    }).catch(function () {
      if (mask) mask.hidden = true;
      setAddrTip("地图加载失败，可以直接点「定位」填写地址", false);
      return null;
    });
  }

  function scheduleAddrRead(delay) {
    if (!addrOpen) return;
    if (addrTimer) clearTimeout(addrTimer);
    addrTimer = setTimeout(function () {
      addrTimer = 0;
      if (!addrOpen || !addrMap) return;
      var c = null;
      try { c = addrMap.getCenter(); } catch (e) { return; }
      if (!c) return;
      addrPoint = { lat: Number(c.lat), lng: Number(c.lng) };
      reverseAddr(addrPoint);
    }, delay == null ? 420 : delay);
  }

  function reverseAddr(pt) {
    if (!addrOpen) return;
    var seq = ++addrSeq;
    setAddrTip("正在识别这里的地址…", true);
    setAddrSave(false);
    api("/reverse_geocode?lat=" + Number(pt.lat).toFixed(6) + "&lng=" + Number(pt.lng).toFixed(6), { timeout: 9000 })
      .then(function (data) {
        if (!addrOpen || seq !== addrSeq) return;
        var ok = data && data.ok;
        var label = ok ? String(data.label || data.address || "").trim() : "";
        var full = ok ? String(data.address || label || "").trim() : "";
        addrInfo = {
          lat: Number(pt.lat), lng: Number(pt.lng),
          label: label, address: full,
          city: ok ? String(data.city || "").trim() : "",
          district: ok ? String(data.district || "").trim() : "",
        };
        var input = $("#addr-text");
        if (input && (label || !input.value.trim())) {
          input.value = label || (Number(pt.lat).toFixed(5) + ", " + Number(pt.lng).toFixed(5));
        }
        if (!label && input && input.value.trim()) addrInfo.label = input.value.trim();
        setAddrTip(label || "没查到门牌，保存后只记这个地图位置", false);
        setAddrSave(true);
      })
      .catch(function () {
        if (!addrOpen || seq !== addrSeq) return;
        var input = $("#addr-text");
        var existing = input ? input.value.trim() : "";
        addrInfo = {
          lat: Number(pt.lat), lng: Number(pt.lng),
          label: existing, address: existing, city: "", district: "",
        };
        if (input && !existing) {
          input.value = Number(pt.lat).toFixed(5) + ", " + Number(pt.lng).toFixed(5);
        }
        setAddrTip("地址没查出来，保存后只记这个地图位置", false);
        setAddrSave(true);
      });
  }

  async function addrLocate() {
    if (addrLocating || !addrOpen) return;
    addrLocating = true;
    var btn = $("#addr-locate");
    if (btn) { btn.disabled = true; btn.classList.add("busy"); }
    setAddrTip("正在定位…", true);
    try {
      if (!window.RouteMap || !window.RouteMap.locateFresh) {
        setAddrTip("定位服务不可用，请拖动地图选择", false);
        return;
      }
      var pos = await window.RouteMap.locateFresh();
      if (!addrOpen) return;
      if (!pos) {
        setAddrTip("没拿到定位：请允许浏览器位置权限，或直接拖动地图", false);
        toast("拿不到定位：请在浏览器里允许位置权限（需要 HTTPS 或本机 localhost）");
        return;
      }
      addrPoint = { lat: Number(pos.lat), lng: Number(pos.lng) };
      if (addrMap) {
        try {
          addrMap.setCenter(new TMap.LatLng(addrPoint.lat, addrPoint.lng));
          addrMap.setZoom(17);
        } catch (e) { /* ignore */ }
        scheduleAddrRead(480);
      } else {
        reverseAddr(addrPoint);
      }
    } finally {
      addrLocating = false;
      if (btn) { btn.disabled = false; btn.classList.remove("busy"); }
    }
  }

  async function openAddrPicker() {
    var box = $("#addr-picker");
    if (!box) return;
    var profile = meProfile || S.profile || {};
    addrOpen = true;
    addrSeq++;
    if (addrTimer) { clearTimeout(addrTimer); addrTimer = 0; }
    addrPoint = null;
    addrInfo = null;
    var kindEl = $("#me-home-kind");
    addrKind = (kindEl && kindEl.value) || profile.home_kind || "home";
    renderAddrKind();
    var savedLat = profile.home_lat == null ? NaN : Number(profile.home_lat);
    var savedLng = profile.home_lng == null ? NaN : Number(profile.home_lng);
    var hasSaved = isFinite(savedLat) && isFinite(savedLng);
    var input = $("#addr-text");
    if (input) input.value = profile.home_place || "";
    setAddrSave(!!(hasSaved && profile.home_place));
    setAddrTip("拖动地图，把图钉对准你的常住地址", false);
    box.classList.add("on");
    box.setAttribute("aria-hidden", "false");

    var map = await initAddrMap();
    if (!addrOpen) return;
    if (hasSaved) {
      addrPoint = { lat: savedLat, lng: savedLng };
      addrInfo = {
        lat: savedLat, lng: savedLng,
        label: profile.home_place || "", address: profile.home_place || "",
        city: profile.home_city || "", district: "",
      };
      if (map) {
        try {
          map.setCenter(new TMap.LatLng(savedLat, savedLng));
          map.setZoom(16);
        } catch (e) { /* ignore */ }
        scheduleAddrRead(650);
      }
    } else {
      if (map && profile.home_city) {
        api("/city_center?name=" + encodeURIComponent(profile.home_city)).then(function (pt) {
          if (!addrOpen || addrPoint || !addrMap) return;
          if (pt && pt.ok && pt.lat != null && pt.lng != null) {
            try {
              addrMap.setCenter(new TMap.LatLng(Number(pt.lat), Number(pt.lng)));
              addrMap.setZoom(12);
            } catch (e) { /* ignore */ }
          }
        }).catch(function () { /* ignore */ });
      }
      // 还没有标记过：与路线页一样自动定位一次；没有地图也能靠定位+逆地理填地址
      addrLocate();
    }
  }

  function closeAddrPicker() {
    addrOpen = false;
    addrSeq++;
    if (addrTimer) { clearTimeout(addrTimer); addrTimer = 0; }
    var box = $("#addr-picker");
    if (box) {
      box.classList.remove("on");
      box.setAttribute("aria-hidden", "true");
    }
  }

  async function saveAddrPicker() {
    if (!addrOpen || !addrPoint) return;
    var input = $("#addr-text");
    var text = input ? input.value.trim() : "";
    var info = addrInfo || {};
    var pt = addrPoint;
    var patch = {
      home_place: (text || info.label || (Number(pt.lat).toFixed(5) + ", " + Number(pt.lng).toFixed(5))).slice(0, 120),
      home_lat: Number(pt.lat),
      home_lng: Number(pt.lng),
      home_kind: addrKind || "",
    };
    if (info.city) patch.home_city = String(info.city).replace(/市$/, "").slice(0, 40);
    var btn = $("#addr-save");
    if (btn) { btn.disabled = true; btn.textContent = "保存中…"; }
    try {
      var saved = await api("/me/profile", { method: "PATCH", body: patch });
      meProfile = saved || Object.assign({}, meProfile || {}, patch);
      S.profile = meProfile;
      var placeEl = $("#me-home-place");
      if (placeEl) placeEl.value = patch.home_place;
      var kindEl = $("#me-home-kind");
      if (kindEl) kindEl.value = patch.home_kind;
      var cityEl = $("#me-home-city");
      if (cityEl && patch.home_city) cityEl.value = patch.home_city;
      if (S.state && patch.home_city) S.state.home_city = patch.home_city;
      closeAddrPicker();
      toast("常住地址已保存");
    } catch (e) {
      toast(e.message || "保存失败");
    } finally {
      if (btn) { btn.textContent = "保存常住地址"; }
    }
  }

  function initAddrPicker() {
    var box = $("#addr-picker");
    if (!box) return;
    $("#addr-close") && $("#addr-close").addEventListener("click", closeAddrPicker);
    $("#addr-cancel") && $("#addr-cancel").addEventListener("click", closeAddrPicker);
    $("#addr-save") && $("#addr-save").addEventListener("click", saveAddrPicker);
    $("#addr-locate") && $("#addr-locate").addEventListener("click", addrLocate);
    box.addEventListener("click", function (e) {
      if (e.target === box) closeAddrPicker();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && addrOpen) closeAddrPicker();
    });
    $$(".addr-kind-pills button").forEach(function (btn) {
      btn.addEventListener("click", function () {
        addrKind = btn.dataset.kind || "home";
        renderAddrKind();
      });
    });
  }

  async function addMemory() {
    var key = $("#mem-key").value.trim();
    var value = $("#mem-value").value.trim();
    if (!key || !value) { toast("两栏都填一下"); return; }
    try {
      await api("/me/memories", { method: "POST", body: { key: key, value: value } });
      $("#mem-key").value = "";
      $("#mem-value").value = "";
      renderMe();
    } catch (e) { toast(e.message || "添加失败"); }
  }

  async function clearMemories() {
    try {
      var res = await api("/me/memories", { method: "DELETE" });
      toast(res && res.deleted ? "已清空 " + res.deleted + " 条" : "本来就是空的");
      renderMe();
    } catch (e) { toast(e.message || "清空失败"); }
  }

  // ---------------------------------------------------------------- 登录

  var authMode = "login";

  function showAuth(mode) {
    authMode = mode === "register" ? "register" : "login";
    document.body.classList.add("auth-view");
    showView("auth");
    $("#app").classList.add("no-panel");
    var isReg = authMode === "register";
    $("#auth-title").textContent = isReg ? "注册" : "登录";
    $("#auth-sub").textContent = isReg
      ? "注册一个账号，对话、行程和偏好在哪台设备上都能接着看。"
      : "用邮箱登录，你的对话和偏好会跟着账号走。";
    $("#auth-nick-wrap").style.display = isReg ? "" : "none";
    $("#auth-submit").textContent = isReg ? "注册并进入" : "登录";
    $("#auth-switch").textContent = isReg ? "已有账号？去登录" : "没有账号？去注册";
    $("#auth-error").textContent = "";
  }

  async function submitAuth() {
    var email = $("#auth-email").value.trim();
    var password = $("#auth-password").value;
    var nickname = $("#auth-nickname").value.trim();
    var errBox = $("#auth-error");
    errBox.textContent = "";
    if (!email || !password) {
      errBox.textContent = "邮箱和密码都填一下呀";
      return;
    }

    var path = authMode === "register" ? "/auth/register" : "/auth/login";
    var body = authMode === "register"
      ? { email: email, password: password, nickname: nickname }
      : { email: email, password: password };

    var btn = $("#auth-submit");
    btn.disabled = true;
    try {
      await api(path, { method: "POST", body: body });
      // 整页重载最省心：SSE、已注册的监听、内存状态全部按新账号重建一次
      location.href = "/";
    } catch (e) {
      errBox.textContent = e.message || "没能登录";
      btn.disabled = false;
    }
  }

  async function doLogout() {
    try {
      await api("/auth/logout", { method: "POST", body: {} });
    } catch (e) { /* 本地清掉就够了 */ }
    location.href = "/login";
  }

  function bindAuth() {
    $("#auth-submit").addEventListener("click", submitAuth);
    $("#auth-password").addEventListener("keydown", function (e) {
      if (e.key === "Enter") submitAuth();
    });
    $("#auth-switch").addEventListener("click", function () {
      showAuth(authMode === "register" ? "login" : "register");
      history.replaceState({}, "", authMode === "register" ? "/register" : "/login");
    });
    var out = $("#btn-logout");
    if (out) out.addEventListener("click", doLogout);
  }

  // ---------------------------------------------------------------- 三栏布局

  var NARROW = 920;              // 必须和 CSS 里 #panel 抽屉的断点一致
  var SB_MIN = 200, SB_MAX = 380;

  function narrow() { return window.innerWidth <= NARROW; }

  /**
   * 拖拽两条分隔条。两条边界的规则不对称，按产品定义来：
   *
   * - 拖**右**边界：只改行程面板宽度，夹在视口的 1/4 ~ 1/2。对话列表不动，
   *   被压缩/放大的是中间对话区。
   * - 拖**左**边界：只改对话列表宽度，行程面板不动，中间对话区跟着变。
   *
   * 所以每次只写一个 CSS 变量，另一侧保留用户上一次拖出来的值。
   */
  function initGutters() {
    var app = $("#app");
    var dragging = null;

    function onMove(ev) {
      if (!dragging) return;
      var vw = window.innerWidth;
      if (dragging === "left") {
        var w = Math.max(SB_MIN, Math.min(SB_MAX, ev.clientX));
        app.style.setProperty("--sb-user", Math.round(w) + "px");
      } else {
        var pw = vw - ev.clientX;
        pw = Math.max(vw / 4, Math.min(vw / 2, pw));
        app.style.setProperty("--panel-user", Math.round(pw) + "px");
      }
    }

    function stop() {
      if (!dragging) return;
      dragging = null;
      document.body.classList.remove("resizing");
      document.removeEventListener("mousemove", onMove);
      document.removeEventListener("mouseup", stop);
    }

    function start(side, ev) {
      if (ev.button !== 0) return;
      if (app.classList.contains(side === "left" ? "hide-left" : "hide-right")) return;
      dragging = side;
      document.body.classList.add("resizing");
      document.addEventListener("mousemove", onMove);
      document.addEventListener("mouseup", stop);
      ev.preventDefault(); // 不拦的话拖动过程会把正文文字刷成选中态
    }

    [["left", "#gutter-left"], ["right", "#gutter-right"]].forEach(function (pair) {
      var el = $(pair[1]);
      if (!el) return;
      el.addEventListener("mousedown", function (ev) { start(pair[0], ev); });
      // 双击还原默认宽度：拖窄了想恢复，不用去猜原来的像素
      el.addEventListener("dblclick", function () {
        app.style.removeProperty(pair[0] === "left" ? "--sb-user" : "--panel-user");
      });
    });
  }

  /** 宽屏折叠/展开某一侧；窄屏没有三栏，退回抽屉。 */
  function toggleSide(side) {
    var app = $("#app");
    if (narrow()) {
      var target = side === "left" ? $("#sidebar") : $("#panel");
      var wasOpen = target.classList.contains("on");
      closeDrawers();
      if (!wasOpen) openDrawer(target);
      return;
    }
    app.classList.toggle("hide-" + side);
    syncLayoutButtons();
  }

  /** 按钮的 title 与"已收起"样式跟着状态走，否则折叠后没人知道怎么还原。 */
  function syncLayoutButtons() {
    var app = $("#app");
    var isNarrow = narrow();
    [
      { side: "left", btn: "#toggle-sidebar", label: "对话列表" },
      { side: "right", btn: "#toggle-panel", label: "行程面板" },
    ].forEach(function (m) {
      var el = $(m.btn);
      if (!el) return;
      var off = !isNarrow && app.classList.contains("hide-" + m.side);
      el.classList.toggle("off", off);
      el.title = off ? "展开" + m.label : isNarrow ? "打开" + m.label : "收起" + m.label;
    });
  }

  /** 窗口缩小后用户拖出来的面板可能超过 1/2，把宽度夹回允许区间。 */
  function clampPanelWidth() {
    var app = $("#app");
    if (narrow() || app.classList.contains("hide-right") || app.classList.contains("no-panel")) return;
    var el = $("#panel");
    var w = el ? el.getBoundingClientRect().width : 0;
    if (!w) return;
    var vw = window.innerWidth;
    var next = Math.max(vw / 4, Math.min(vw / 2, w));
    if (Math.abs(next - w) > 1) app.style.setProperty("--panel-user", Math.round(next) + "px");
  }

  // ---------------------------------------------------------------- 抽屉

  function closeDrawers() {
    $("#sidebar").classList.remove("on");
    $("#panel").classList.remove("on");
    $("#scrim").classList.remove("on");
  }

  function openDrawer(el) {
    el.classList.add("on");
    $("#scrim").classList.add("on");
  }

  /** 把右侧面板"弄出来"（宽屏可能被折叠过，窄屏是抽屉）。
   *
   *  聊天里的「查看路线」按钮靠它把面板提到用户眼前。**调用顺序有讲究**：
   *  先切 tab 再开面板的话，地图容器此刻还是 0 宽，`ensureMap()` 会返回 false、
   *  把绘制挂起到 `st.pending`；反过来先开面板、再切 tab，容器已经有尺寸。
   */
  function openPanel() {
    var app = $("#app");
    if (narrow()) {
      closeDrawers();
      openDrawer($("#panel"));
      return;
    }
    if (app.classList.contains("hide-right")) {
      app.classList.remove("hide-right");
      syncLayoutButtons();
    }
  }

  // ---------------------------------------------------------------- 输入框自适应

  /** 输入框长高：跟着内容走，但有两道闸 ——
   *
   * 1. **上限**：`max-height: 160px` 写死在 CSS 里时，一段行程要求写到六七行就
   *    开始内部滚动，看着自己的字往上跑。改成按视口给（45vh 且不超过 420px）；
   * 2. **下限**：用户用把手拖出来的高度（`S.inputMin`）。没有这条，拖高之后
   *    打一个字就被 `autoGrow` 缩回去，等于白拖。
   */
  function autoGrow(ta) {
    ta.style.height = "auto";
    var cap = Math.min(Math.max(window.innerHeight * 0.45, 160), 420);
    var h = Math.min(ta.scrollHeight, cap);
    ta.style.height = Math.max(h, S.inputMin || 0) + "px";
  }

  /** 输入框拖高。把手在输入框上沿的中间，高度记在 localStorage。
   *
   *  只在对话页生效（首页那个 hero 输入框是另一套，不需要拖）。
   *  细节：监听挂在 document 的捕获阶段 + 指针捕获 —— 否则把指针拖出把手
   *  十几像素就断，手感很差。
   */
  function bindComposerResize() {
    var composer = $("#composer");
    var grab = $("#composer-grab");
    var ta = $("#chat-input");
    if (!composer || !grab || !ta) return;

    var KEY = "travel.composerH";

    function clamp(h) {
      return Math.max(38, Math.min(Math.round(h), Math.round(window.innerHeight * 0.5)));
    }
    function apply(h) {
      S.inputMin = clamp(h);
      ta.style.height = S.inputMin + "px";
    }

    var saved = Number(localStorage.getItem(KEY) || 0);
    if (saved > 0) apply(saved);

    var startY = 0, startH = 0, dragging = false;

    function onMove(e) {
      if (!dragging) return;
      apply(startH + (startY - e.clientY));   // 往上拖 = 变高
    }
    function onUp() {
      if (!dragging) return;
      dragging = false;
      composer.classList.remove("resizing");
      document.removeEventListener("pointermove", onMove, true);
      document.removeEventListener("pointerup", onUp, true);
      document.removeEventListener("pointercancel", onUp, true);
      try { localStorage.setItem(KEY, String(S.inputMin || 0)); } catch (e) { /* 隐身模式 */ }
      ta.focus();
    }

    grab.addEventListener("pointerdown", function (e) {
      if (e.button != null && e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      dragging = true;
      startY = e.clientY;
      startH = ta.getBoundingClientRect().height;
      composer.classList.add("resizing");
      try { grab.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      document.addEventListener("pointermove", onMove, true);
      document.addEventListener("pointerup", onUp, true);
      document.addEventListener("pointercancel", onUp, true);
    });

    // 双击把手 = 回到"跟着内容长"
    grab.addEventListener("dblclick", function () {
      S.inputMin = 0;
      try { localStorage.removeItem(KEY); } catch (e) { /* ignore */ }
      autoGrow(ta);
    });
  }

  // ---------------------------------------------------------------- 品牌

  /**
   * 左上角 logo。后端 `/api/brand` 会扫 `webapp/brand/` 里实际存在哪个文件，
   * 所以换图不用改代码 —— 覆盖文件、刷新即可。
   * 拿不到 / 加载失败就保留原来的圆点，不出现破图占位。
   */
  async function loadBrand() {
    var img = $("#brand-logo");
    if (!img) return;
    var info;
    try {
      info = await api("/brand");
    } catch (e) {
      return; // 接口不可用不该影响登录和对话
    }
    if (!info || !info.logo) return;

    img.addEventListener("load", function () {
      img.hidden = false;
      var dot = $(".brand .dot");
      if (dot) dot.hidden = true; // 有 logo 就不重复画那个小圆点
      useAsFavicon(info.logo);
    });
    img.addEventListener("error", function () {
      // 文件在、但内容坏了（比如改了后缀的 webp）：退回圆点，别留破图
      img.hidden = true;
      var dot = $(".brand .dot");
      if (dot) dot.hidden = false;
    });
    img.src = info.logo;
  }

  function useAsFavicon(href) {
    var link = document.querySelector("link[rel='icon']");
    if (!link) {
      link = document.createElement("link");
      link.rel = "icon";
      document.head.appendChild(link);
    }
    link.href = href;
  }

  // ---------------------------------------------------------------- 启动

  async function boot() {
    paintComposerHint();
    bindAuth();
    loadBrand();
    try {
      S.state = await api("/state");
      S.user = S.state.user;
    } catch (e) {
      if (e.status === 401) {
        // 没登录：welcome 页就是登录页，不要显示"服务没连上"
        showAuth("login");
        return;
      }
      document.body.innerHTML =
        '<div style="padding:40px;font-family:system-ui">服务没连上：' + esc(e.message) + "</div>";
      return;
    }

    $("#model-name").textContent = S.state.model || "";
    if (S.state.dev_auto_login) {
      var out = $("#btn-logout");
      if (out) out.style.display = "none";
    }
    if (S.state.dev_auto_login) {
      var out = $("#btn-logout");
      if (out) out.style.display = "none";
    }

    // 顶部问候与输入
    $("#hero-input").addEventListener("input", function (e) { autoGrow(e.target); });
    $("#hero-input").addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        submitHome(e.target.value);
      }
    });
    $("#hero-send").addEventListener("click", function () {
      submitHome($("#hero-input").value);
    });
    $$(".chip").forEach(function (el) {
      el.addEventListener("click", function () { submitHome(el.dataset.q); });
    });

    $("#btn-new").addEventListener("click", function () { createAndSend(""); });
    $("#search-input").addEventListener("input", onSearchInput);

    // 三栏：两条分隔条可拖拽，左右两侧各有一个收起/展开按钮
    initGutters();
    bindComposerResize();
    initMeTip();
    initAddrPicker();
    loadProfileForUi();
    $("#toggle-sidebar").addEventListener("click", function () { toggleSide("left"); });
    $("#toggle-panel").addEventListener("click", function () { toggleSide("right"); });
    var collapse = $("#collapse-sidebar");
    if (collapse) collapse.addEventListener("click", function () { toggleSide("left"); });
    $("#scrim").addEventListener("click", closeDrawers);

    // resize 里做事会一帧几十次，用 rAF 合并
    var rafId = null;
    window.addEventListener("resize", function () {
      if (rafId) return;
      rafId = requestAnimationFrame(function () {
        rafId = null;
        clampPanelWidth();
        syncLayoutButtons();
      });
    });

    $("#me-save").addEventListener("click", saveProfile);
    $("#mem-add").addEventListener("click", addMemory);
    $("#mem-clear").addEventListener("click", clearMemories);

    window.addEventListener("popstate", route);

    // 站内链接走前端路由，避免整页刷新（刷新会重连 SSE、丢掉正在跑的进度）
    document.addEventListener("click", function (e) {
      // 点别处关掉右键菜单（菜单项自己的 click 先冒泡到 menu，再到这里）
      if (!(e.target.closest && e.target.closest("#conv-menu"))) closeConvMenu();
      var a = e.target && e.target.closest ? e.target.closest("a[href^='/']") : null;
      if (!a) return;
      if (a.target === "_blank" || a.hasAttribute("download")) return;
      var href = a.getAttribute("href");
      if (!href || href.indexOf("/api") === 0) return;
      e.preventDefault();
      go(href);
    });

    await loadConvs();
    route();
  }

  window.App = {
    S: S,
    api: api,
    $: $,
    $$: $$,
    esc: esc,
    loadingHtml: loadingHtml,
    placeName: placeName,
    toast: toast,
    go: go,
    route: route,
    fmtTime: fmtTime,
    fmtDuration: fmtDuration,
    fmtTokens: fmtTokens,
    loadConvs: loadConvs,
    markActiveConv: markActiveConv,
    autoGrow: autoGrow,
    nextComposerHint: nextComposerHint,
    createAndSend: createAndSend,
    openPanel: openPanel,
    confirmDialog: confirmDialog,
    deleteConversation: deleteConversation,
  };

  document.addEventListener("DOMContentLoaded", boot);
})();
