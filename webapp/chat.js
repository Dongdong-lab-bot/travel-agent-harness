/**
 * 对话流：消息渲染、SSE 进度、元信息条。
 *
 * 关键取舍：**SSE 只是加速，不是唯一通道**。每次发送后还有一个低速轮询兜底，
 * 因为代理吞掉 SSE、休眠断网都会让"回复中"永远转圈；轮询发现 running=false
 * 就把结果补上。宁可多几次请求，也不要让用户对着转圈干等。
 */
(function () {
  "use strict";

  var S = window.App.S;
  var api = window.App.api;
  var $ = window.App.$;
  var $$ = window.App.$$;
  var esc = window.App.esc;

  var es = null;
  var activeRunId = null;
  var awaitingRun = null;
  var stopping = false;
  var turnSeq = 0;
  var earlyDone = null;
  var currentAssistantId = null;
  var steps = [];
  var pollTimer = 0;
  var pendingOpen = null;
  var stickBottom = true;
  // message_id -> [photo]：模型漏贴 markdown 时的兜底图带（产物里已经有图）。
  var photoByMsg = {};
  // message_id -> {no, total}：这条回复是第几次规划。有值就在气泡下挂
  // 「查看路线」按钮 —— 只认**已经入库**的产物，所以它不会在流式过程中闪一下。
  var routeVer = {};
  // message_id -> {no, total}：行程版本表，用来挂「查看流程」按钮。
  var planVer = {};
  // message_id -> {no, total}：附近住宿表格版本表，用来挂「查看住宿」按钮。
  var stayVer = {};
  // message_id -> {no, total}：预算版本表，用来挂「查看预算」按钮。
  var budgetVer = {};

  var TOOL_LABEL = {
    search: "搜索网页",
    spot_photos: "找图片",
    plan_itinerary: "排行程",
    estimate_budget: "算预算",
    search_hotels: "找酒店",
    search_live_hotels: "比酒店价",
    search_nearby: "找附近",
    search_nearby_prices: "核对附近住宿报价",
    find_stay: "找住宿",
    flight_deals: "查机票",
    search_live_flights: "查航班",
    search_train: "查火车",
    plan_route: "算路线",
    plan_intercity: "规划城际",
    mark_location: "标记位置",
    get_weather: "查天气",
    poi_info: "查景点",
    fetch: "读取网页",
    fetch_js: "读取网页",
    calculator: "算一下",
    convert_currency: "换汇率",
    get_current_time: "看时间",
  };

  // 运行中“小游正在忙什么”：只用于进行中的提示，口吻更活泼一点；
  // 已完成的步骤与「过程」详情仍用短标签 TOOL_LABEL，回看时一眼能扫完。
  var TOOL_ACTIVITY = {
    search: "小游正在努力翻资料",
    fetch: "小游正在努力翻网页",
    fetch_js: "小游正在努力翻网页",
    spot_photos: "小游正在努力翻图片",
    plan_route: "小游正在帮你规划路线",
    plan_intercity: "小游正在帮你规划城际路线",
    plan_itinerary: "小游正在帮你排行程",
    estimate_budget: "小游正在帮你算预算",
    get_weather: "小游正在帮你查天气",
    poi_info: "小游正在帮你查景点",
    mark_location: "小游正在地图上标位置",
    search_hotels: "小游正在帮你找酒店",
    search_live_hotels: "小游正在帮你比酒店价",
    search_nearby: "小游正在帮你找附近",
    search_nearby_prices: "小游正在帮你核对住宿报价",
    find_stay: "小游正在帮你找住宿",
    flight_deals: "小游正在帮你查机票",
    search_live_flights: "小游正在帮你查航班",
    search_train: "小游正在帮你查火车",
    calculator: "小游正在掰手指算一下",
    convert_currency: "小游正在帮你换汇率",
    get_current_time: "小游正在看时间",
  };

  function toolLabel(name) {
    return TOOL_LABEL[name] || name || "查资料";
  }

  function activityText(name) {
    return TOOL_ACTIVITY[name] || "小游正在努力翻资料";
  }

  function setState(text, ok) {
    var stopBtn = $("#chat-stop");
    if (stopBtn) {
      stopBtn.disabled = !S.running || stopping;
      stopBtn.textContent = stopping ? "停止中…" : "停止";
    }
    var el = $("#chat-state");
    if (!el) return;
    el.textContent = text;
    el.classList.toggle("ok", !!ok);
  }

  // ------------------------------------------------------------ 打开会话

  function opened(id) {
    if (pendingOpen && pendingOpen.id === id) return pendingOpen.promise;
    return Promise.resolve();
  }

  function open(id) {
    // **先登记 promise，再做事**。反过来的话，调用方 `await Chat.opened(id)`
    // 会在 GET 还没发出时就拿到 resolved，接着发的消息会被这次 GET 的返回覆盖掉
    // （用户气泡凭空消失，只剩助手回复）。
    if (pendingOpen && pendingOpen.id === id) return pendingOpen.promise;
    var entry = { id: id, promise: null };
    // 打开失败（断网/超时）后必须撤掉登记：否则「重新连接」再调 open(id) 会在这里
    // 直接拿回那个已经失败的 promise，按钮看着能点、实际没有重发请求（2026-12-29 用户反馈）。
    function failed() {
      if (pendingOpen === entry) pendingOpen = null;
    }
    entry.promise = openInner(id, failed);
    pendingOpen = entry;
    entry.promise.catch(failed);
    return entry.promise;
  }

  async function openInner(id, onFail) {
    var seq = ++turnSeq;
    stopping = false;
    earlyDone = null;
    S.running = false;
    closeStream();
    stopPolling();
    S.currentId = id;
    window.App.markActiveConv();

    // 点击瞬间就先切过去：清掉右侧面板/地图/抽屉，标题先用侧栏里的，消息区放
    // 小游循环动图。否则请求在路上这几百毫秒里，右边还挂着上一条会话的路线、
    // 消息还是旧的，观感就是"点了没反应"。数据回来后整块替换；失败仍 toast + 回首页。
    window.Tabs.reset(id);
    var earlyConv = null;
    (S.convs || []).forEach(function (c) {
      if (c.id === id) earlyConv = c;
    });
    var earlyTitle = (earlyConv && earlyConv.title) || "对话";
    if ($("#chat-title")) $("#chat-title").textContent = earlyTitle;
    document.title = earlyTitle + " · 旅小游";
    if ($("#messages")) $("#messages").innerHTML = window.App.loadingHtml("正在加载聊天内容");
    if ($("#tab-body")) $("#tab-body").innerHTML = window.App.loadingHtml("正在加载内容", true);
    setState("加载中", false);

    // **一个请求拿全**。以前这里串了 6~7 轮 GET（会话详情、图片列表、版本表、
    // 图片产物、产物列表、最新各产物、路线产物），每轮至少一个 RTT；在跨境/
    // 弱网线路上点开一个会话要等好几秒。服务端 /opening 一次返回聊天区和
    // 右侧面板所需的全部数据（与旧接口同一套查询逻辑，旧接口保留给增量刷新）。
    var pack;
    try {
      // 弱网/断网时 fetch 可能一直挂着；限时后按“连不上小游”展示插画，不把页面踢回首页
      pack = await api("/conversations/" + id + "/opening", { timeout: 12000 });
    } catch (e) {
      if (S.currentId !== id || seq !== turnSeq) return;
      if (onFail) onFail();
      if (!e || !e.status) {
        showChatOffline(id);
        return;
      }
      window.App.toast("这个对话打不开了");
      window.App.go("/");
      return;
    }
    // 连点两个会话时先发的那条可能后到：晚到的包不能盖住当前会话
    if (S.currentId !== id || seq !== turnSeq) return;
    var conv = pack.conversation || {};
    var convId = conv.id || id;
    S.convCity = conv.city || "";

    $("#chat-title").textContent = conv.title || "对话";
    document.title = (conv.title || "对话") + " · 旅小游";
    // 只带**本会话**还没被服务端确认的本地气泡；否则 A 会话的占位会跑到 B 会话里
    S.messages = mergeLocal(conv.messages, id);
    S.running = !!conv.running;

    activeRunId = null;
    awaitingRun = null;
    steps = [];
    currentAssistantId = null;

    if (S.running) {
      var running = lastRunning();
      if (running) {
        activeRunId = (running.meta && running.meta.run_id) || null;
        currentAssistantId = running.id;
      }
    }

    setState(S.running ? "小游回复中" : "已就绪", !S.running);
    // 图带和版本表都在同一个包里：先灌进内存再渲染 —— 气泡下的「查看路线」
    // 按钮与图集一次成型，不会先出文字后补按钮。
    applyPhotos((pack.artifacts && pack.artifacts.photos) || []);
    var routeVers = applyVersions(pack.route_versions || []);
    applyPlanVersions(pack.itinerary_versions || []);
    applyStayVersions(pack.stay_versions || []);
    applyBudgetVersions(pack.budget_versions || []);
    (pack.artifacts || (pack.artifacts = {})).itinerary_versions =
      pack.itinerary_versions || [];
    (pack.artifacts || (pack.artifacts = {})).stay_versions =
      pack.stay_versions || [];
    (pack.artifacts || (pack.artifacts = {})).budget_versions =
      pack.budget_versions || [];
    renderMessages();
    scrollBottom(true);

    connectStream(id, S.running);
    if (S.running) startPolling(id);
    await window.Tabs.load(convId, routeVers, pack.artifacts);
  }

  /** 服务器消息 + 本会话尚未确认的本地气泡；同一 id 只留一条。 */
  function mergeLocal(serverMessages, convId) {
    var pending = S.messages.filter(function (m) {
      return m.local && m.conv === convId;
    });
    var out = (serverMessages || []).slice();
    var seen = {};
    out.forEach(function (m) { seen[m.id] = true; });
    pending.forEach(function (m) {
      if (!seen[m.id]) out.push(m);
    });
    return out;
  }

  /**
   * 把本会话的配图产物按 message_id 分组，存进 ``photoByMsg``。
   *
   * 为什么要有这一层：正文里的图靠模型把工具给的 `markdown` 原样抄一遍，
   * 模型漏抄时用户就一张都看不到（2026-11-16 实测）。产物已经入库，这里
   * 按"哪个回答产生的图"补回去 —— 只补正文里没有的那几张。
   *
   * 数据来自 ``/opening`` 的 ``artifacts.photos``；**同一份数组也交给 Tabs
   * 当相册数据**，聊天区和右侧面板不会各拉一遍（以前每次打开会话 photos
   * 产物都会重复请求 2 遍）。
   */
  function applyPhotos(arts) {
    photoByMsg = {};
    (arts || []).forEach(function (a) {
      if (!a || !a.message_id) return;
      var box = photoByMsg[a.message_id] || (photoByMsg[a.message_id] = []);
      var seen = {};
      box.forEach(function (p) { seen[p.url] = true; });
      var photos = (a.payload && a.payload.photos) || [];
      photos.forEach(function (p) {
        if (!p || !p.url || p.url.indexOf("/assets/") !== 0 || seen[p.url]) return;
        seen[p.url] = true;
        box.push(p);
      });
    });
  }

  /**
   * 灌版本表（"规划过几次"），用来给气泡挂「查看路线」按钮。
   *
   * **必须在 ``renderMessages()`` 之前**：按钮是静态渲染出来的，``message_done``
   * 事件不会为历史消息回放。返回原数组，调用方紧接着要 ``Tabs.load(convId, 表, …)``，
   * 让它复用这一份，不要为同样的数据再发一次请求。
   */
  function applyVersions(list) {
    routeVer = {};
    list = list || [];
    var total = list.length;
    list.forEach(function (v) {
      routeVer[v.message_id] = { no: v.no, total: total, point: v.is_point,
                                 pointCount: Number(v.point_count) || 0 };
    });
    return list;
  }

  /** 灌行程版本表，用来给气泡挂「查看流程」按钮（每版一个按钮，与路线一致）。 */
  function applyPlanVersions(list) {
    planVer = {};
    list = list || [];
    var total = list.length;
    list.forEach(function (v) {
      planVer[v.message_id] = { no: v.no, total: total };
    });
    return list;
  }

  /** 灌住宿表格版本表，用来给气泡挂「查看住宿」按钮（与路线/流程同一套机制）。 */
  function applyStayVersions(list) {
    stayVer = {};
    list = list || [];
    var total = list.length;
    list.forEach(function (v) {
      stayVer[v.message_id] = { no: v.no, total: total };
    });
    return list;
  }

  /** 灌预算版本表，用来给气泡挂「查看预算」按钮（仅做过预算的回复才有）。 */
  function applyBudgetVersions(list) {
    budgetVer = {};
    list = list || [];
    var total = list.length;
    list.forEach(function (v) {
      budgetVer[v.message_id] = { no: v.no, total: total };
    });
    return list;
  }

  /**
   * 回复结束后刷新图带 / 版本表 / 右侧面板 —— 同样只发**一个** ``/opening``。
   *
   * 产物在 ``message_done`` 之前已经入库（``runs.py`` 的顺序），所以这里拿到
   * 的一定包含这一轮新产生的路线和图片。刷新失败静默：不影响已经画出来的
   * 正文，下次打开会话会再补齐。
   */
  async function refreshAfterRun(convId) {
    if (!convId) return;
    var seq = turnSeq;
    var pack;
    try {
      pack = await api("/conversations/" + convId + "/opening");
    } catch (e) {
      return;
    }
    if (S.currentId !== convId || seq !== turnSeq) return;
    var conv = pack.conversation || {};
    if (conv.title) {
      var el = $("#chat-title");
      if (el) el.textContent = conv.title;
      document.title = conv.title + " · 旅小游";
      (S.convs || []).forEach(function (c) {
        if (c.id === conv.id) c.title = conv.title;
      });
      window.App.markActiveConv();
    }
    applyPhotos((pack.artifacts && pack.artifacts.photos) || []);
    var vers = applyVersions(pack.route_versions || []);
    applyPlanVersions(pack.itinerary_versions || []);
    applyStayVersions(pack.stay_versions || []);
    applyBudgetVersions(pack.budget_versions || []);
    (pack.artifacts || (pack.artifacts = {})).itinerary_versions =
      pack.itinerary_versions || [];
    (pack.artifacts || (pack.artifacts = {})).stay_versions =
      pack.stay_versions || [];
    (pack.artifacts || (pack.artifacts = {})).budget_versions =
      pack.budget_versions || [];
    renderMessages();
    await window.Tabs.load(convId, vers, pack.artifacts);
  }

  /** 断网 / 加载超时：聊天区不空着也不报错弹窗，放一张无背景小游插画 + 小字。 */
  function showChatOffline(id) {
    S.running = false;
    setState("离线", false);
    var box = $("#messages");
    if (!box) return;
    box.innerHTML =
      '<div class="chat-offline" id="chat-offline">' +
      '<img class="chat-offline-img" src="/assets/illustrations/xiaoyou-offline.png" alt="">' +
      '<div class="chat-offline-title">连不上小游</div>' +
      '<div class="chat-offline-sub">网络好像不太稳定，检查一下网络再试试</div>' +
      '<button type="button" class="chat-offline-retry" id="chat-offline-retry">重新连接</button>' +
      '</div>';
    var btn = $("#chat-offline-retry");
    if (btn) btn.addEventListener("click", function () { open(id); });
    var tab = $("#tab-body");
    if (tab) tab.innerHTML = '<div class="empty-tab">网络不太好，稍后再试</div>';
  }

  /** 产物里、但**正文没贴**的图，收进图集。贴过的不能再补一遍。 */
  function lastRunning() {
    for (var i = S.messages.length - 1; i >= 0; i--) {
      if (S.messages[i].role === "assistant" && S.messages[i].status === "running") {
        return S.messages[i];
      }
    }
    return null;
  }

  /**
   * 这条消息是不是"此刻真在跑"的那一条。
   *
   * 服务端重启 / 线程启动失败会在库里留下永远 status="running" 的空占位
   * （2026-12-21 线上事故）。内存里没有 run（S.running=false）时绝不能再画
   * 转圈卡片，否则打开旧会话就是永远「正在想一想」—— 收尾事件永远不会来。
   */
  function isLiveRunning(m) {
    if (!m || m.status !== "running" || !S.running) return false;
    return !currentAssistantId || m.id === currentAssistantId;
  }

  // ------------------------------------------------------------ 渲染

  function renderMessages() {
    var box = $("#messages");
    var html = S.messages.map(renderMessage).join("");
    if (S.running && !lastRunning()) {
      html += renderRunningCard();
    }
    box.innerHTML = html || emptyHint();
    bindMessageEvents(box);
    scrollBottom();
  }

  function emptyHint() {
    return (
      '<div class="empty-tab" style="padding-top:18vh">' +
      "想问什么都可以，比如「深圳一日游怎么排」「带爸妈去杭州三天」" +
      "</div>"
    );
  }

  function renderMessage(m) {
    if (m.role === "user") {
      return (
        '<div class="msg-wrap user"><div class="bubble-user">' +
        esc(m.content) +
        "</div></div>"
      );
    }
    if (isLiveRunning(m)) {
      return '<div class="msg-wrap bot" data-mid="' + esc(m.id) + '">' + runningCardHtml() + "</div>";
    }
    return '<div class="msg-wrap bot" data-mid="' + esc(m.id) + '">' + botHtml(m) + "</div>";
  }

  /** 产物里、但**正文没贴**的图。贴过的不能再补一遍。 */
  function botHtml(m) {
    var body = "";
    if (m.content) body = window.MD.render(m.content);
    else if (m.status === "running") body = '<p style="color:var(--muted)">这次回复中断了，要不再问一次？</p>';
    else if (m.status === "error") body = '<p style="color:var(--danger)">这次没答上来，要不再问一次？</p>';
    else if (m.status === "stopped") body = '<p style="color:var(--muted)">本次回答已停止，可以继续提问。</p>';
    else body = '<p style="color:var(--muted)">（没有内容）</p>';

    // 图片交给 gallery.js 收拢：单张 / 单景点多图合成一个图集，多景点推荐时
    // 逐张插到对应景点标题下面（见 gallery.js 与前后端契约 5.2.1）。
    if (body && window.Gallery) {
      body = window.Gallery.decorate(body, photoByMsg[m.id] || []);
    }

    return '<div class="bubble-bot"><div class="body">' + body + "</div>" +
      routeCtaHtml(m) + planCtaHtml(m) + stayCtaHtml(m) + budgetCtaHtml(m) + metaBar(m) + "</div>";
  }

  /**
   * 气泡下的「查看路线」。**挂在消息上，不挂在消息体里** —— 正文是模型写的，
   * 它漏写、改写都不该让入口消失。
   *
   * 文案按"第几版"说：第一次是「已生成」，之后都是「已更新」。多版时补
   * 「第 N/M 版」—— 用户点旧版时得知道自己在看哪一版，否则会以为"点错了"。
   */
  function routeCtaHtml(m) {
    var v = routeVer[m.id];
    if (!v) return "";
    var head = v.no > 1 ? "路线已更新" : "路线已生成";
    if (v.point) head = v.pointCount > 1 ? "位置已标记（" + v.pointCount + " 处）" : "位置已标记";
    var tail = v.total > 1 ? " · 第 " + v.no + "/" + v.total + " 版" : "";
    return '<div class="route-cta"><button type="button" data-route="' + esc(m.id) + '">' +
      // 箭头用实体：源文件必须能存成 cp936（中文 cmd 里不乱码），
      // U+203A 这个字符在 GBK 里没有码位，写进去就编不出来
      head + (v.point ? "，查看位置" : "，查看路线") + tail + '<i class="arrow" aria-hidden="true">&#8250;</i>' +
      "</button></div>";
  }

  /**
   * 气泡下的「查看流程」：与「查看路线」同一套机制，挂在这一条回复的
   * 行程版本上。每一次重新规划都是一个独立按钮，各自切到自己的那一版。
   */
  function planCtaHtml(m) {
    var v = planVer[m.id];
    if (!v) return "";
    var head = v.no > 1 ? "行程已更新" : "行程已生成";
    var tail = v.total > 1 ? " · 第 " + v.no + "/" + v.total + " 版" : "";
    return '<div class="route-cta plan-cta"><button type="button" data-plan="' + esc(m.id) + '">' +
      head + "，查看流程" + tail + '<i class="arrow" aria-hidden="true">&#8250;</i>' +
      "</button></div>";
  }

  /** 气泡下的「查看住宿」：与「查看路线 / 查看流程」同一套机制，挂到住宿选项卡。 */
  function stayCtaHtml(m) {
    var v = stayVer[m.id];
    if (!v) return "";
    var head = v.no > 1 ? "住宿已更新" : "住宿已生成";
    var tail = v.total > 1 ? " · 第 " + v.no + "/" + v.total + " 版" : "";
    return '<div class="route-cta stay-cta"><button type="button" data-stay="' + esc(m.id) + '">' +
      head + "，查看住宿" + tail + '<i class="arrow" aria-hidden="true">&#8250;</i>' +
      "</button></div>";
  }

  /** 气泡下的「查看预算」：只有这一条回复真的算过预算（有 budget 产物）才挂。
   *  只是推荐景点、没调 estimate_budget 的回复不会出现这个按钮。 */
  function budgetCtaHtml(m) {
    var v = budgetVer[m.id];
    if (!v) return "";
    var head = v.no > 1 ? "预算已更新" : "预算已生成";
    var tail = v.total > 1 ? " · 第 " + v.no + "/" + v.total + " 版" : "";
    return '<div class="route-cta budget-cta"><button type="button" data-budget="' + esc(m.id) + '">' +
      head + "，查看预算" + tail + '<i class="arrow" aria-hidden="true">&#8250;</i>' +
      "</button></div>";
  }

  function metaBar(m) {
    var meta = m.meta || {};
    var bits = [];
    var sources = meta.sources || 0;
    if (sources) {
      bits.push(
        '<span class="chipm" data-sources="' + esc(m.id) + '">来源 ' + sources + "</span>"
      );
    }
    var total = meta.total_ms || 0;
    if (total) {
      var think = meta.thinking_ms || 0;
      bits.push("<span>耗时 " + window.App.fmtDuration(total) + "</span>");
    }
    var tk = (meta.tokens && meta.tokens.total) || 0;
    if (tk) bits.push("<span>" + window.App.fmtTokens(tk) + " tokens</span>");
    if ((meta.cost_est && meta.cost_est.priced) || false) {
      bits.push("<span>约 ￥" + (meta.cost_est.amount || 0).toFixed(4) + "</span>");
    }
    if (meta.error) bits.push('<span style="color:var(--danger)">有一步失败了</span>');

    if (!bits.length) return "";
    bits.push('<span class="chipm" data-more="' + esc(m.id) + '">详情</span>');

    return (
      '<div class="meta-bar">' + bits.join("") + "</div>" +
      '<div class="meta-detail" id="detail-' + esc(m.id) + '">' + detailHtml(meta) + "</div>"
    );
  }

  function detailHtml(meta) {
    var parts = [];
    var tools = meta.tools || [];
    if (tools.length) {
      parts.push("<h5>过程（" + tools.length + " 次工具调用）</h5><ul>");
      parts.push(
        tools
          .map(function (t) {
            var mark = t.ok ? '<span style="color:var(--ok)">√</span>' : '<span style="color:var(--danger)">×</span>';
            var info = typeof t.matched === "number" ? " · 本店报价 " + t.matched + "/" + t.candidates : "";
            if (t.pool_count > t.candidates) info += " · 全部候选 " + t.pool_matched + "/" + t.pool_count;
            if (t.reason) info += " · " + t.reason;
            return "<li>" + mark + " " + esc(toolLabel(t.name)) + " · " + window.App.fmtDuration(t.ms) + esc(info) + "</li>";
          })
          .join("")
      );
      parts.push("</ul>");
    }
    var tk = meta.tokens || {};
    if (tk.total) {
      parts.push(
        "<h5>用量</h5><div>" +
          "输入 " + window.App.fmtTokens(tk.prompt) +
          " · 输出 " + window.App.fmtTokens(tk.completion) +
          "</div>"
      );
    }
    if (meta.thinking_ms || meta.tool_ms) {
      parts.push(
        "<div style='margin-top:6px;color:var(--muted)'>思考 " +
          window.App.fmtDuration(meta.thinking_ms) + " · 工具 " +
          window.App.fmtDuration(meta.tool_ms) + "</div>"
      );
    }
    if (meta.error) parts.push("<div style='margin-top:6px;color:var(--danger)'>" + esc(meta.error) + "</div>");
    if (!parts.length) parts.push('<div class="empty-tab">这一条没有额外记录</div>');
    return parts.join("");
  }

  // ------------------------------------------------------------ 运行卡片

  function currentActivity() {
    if (stopping) return "正在停止本次回答";
    if (!steps.length) return "小游正在想想怎么帮你";
    var last = steps[steps.length - 1];
    if (last.state === "run") return activityText(last.name);
    return "小游正在整理答案";
  }

  function stepsHtml() {
    if (!steps.length) {
      return '<li><span class="spinner"></span> 小游正在理解你的问题</li>';
    }
    return steps
      .slice(-6)
      .map(function (s) {
        if (s.state === "run") {
          return '<li><span class="spinner"></span> ' + esc(activityText(s.name)) + "…</li>";
        }
        var mark = s.ok ? '<span class="ok">√</span>' : '<span class="bad">×</span>';
        return "<li>" + mark + " " + esc(toolLabel(s.name)) +
          ' <span style="margin-left:auto">' + window.App.fmtDuration(s.ms) + "</span></li>";
      })
      .join("");
  }

  function runningCardHtml() {
    return (
      '<div class="running-card" id="running-card">' +
      '<div class="running-line"><span class="spinner"></span>' +
      esc(currentActivity()) +
      "…</div>" +
      '<ul class="steps" id="running-steps">' + stepsHtml() + "</ul>" +
      "</div>"
    );
  }

  function renderRunningCard() {
    return '<div class="msg-wrap bot" id="running-slot">' + runningCardHtml() + "</div>";
  }

  function updateRunningCard() {
    var card = $("#running-card");
    if (!card) {
      // 还没有占位就插一条（刷新后正在跑的场景）
      var box = $("#messages");
      box.insertAdjacentHTML("beforeend", renderRunningCard());
      card = $("#running-card");
      if (!card) return;
    }
    var line = card.querySelector(".running-line");
    if (line) {
      line.innerHTML = '<span class="spinner"></span>' + esc(currentActivity()) + "…";
    }
    var ul = $("#running-steps");
    if (ul) ul.innerHTML = stepsHtml();
    scrollBottom();
  }

  function removeRunningCard() {
    var slot = $("#running-slot");
    if (slot) slot.remove();
  }

  // ------------------------------------------------------------ SSE

  function connectStream(id, replay) {
    closeStream();
    es = new EventSource(
      "/api/conversations/" + id + "/stream?replay=" + (replay ? "1" : "0")
    );
    es.onmessage = function (ev) {
      var data;
      try { data = JSON.parse(ev.data); } catch (e) { return; }
      handleEvent(id, data);
    };
    es.onerror = function () {
      /* EventSource 会自己重连；断线期间靠轮询兜底 */
    };
  }

  function closeStream() {
    if (es) {
      try { es.close(); } catch (e) { /* 忽略 */ }
      es = null;
    }
  }

  function handleEvent(id, data) {
    if (id !== S.currentId || !S.running) return;
    // 发送请求尚未返回时，旧连接可能收到上一轮的迟到事件。
    if (awaitingRun) {
      if (data.type === "message_done") earlyDone = data;
      return;
    }
    if (!activeRunId || data.run_id !== activeRunId) return;
    if (data.type === "message_done") {
      onDone(data);
      return;
    }
    if (stopping) return;

    if (data.type === "step_start") {
      updateRunningCard();
    } else if (data.type === "llm_response") {
      updateRunningCard();
    } else if (data.type === "tool_result") {
      var p = data.payload || {};
      // 上一件"进行中"的标记为完成
      for (var i = steps.length - 1; i >= 0; i--) {
        if (steps[i].state === "run") { steps[i] = null; break; }
      }
      steps = steps.filter(Boolean);
      steps.push({
        name: p.name || "",
        ms: p.elapsed_ms || 0,
        ok: !p.is_error,
        state: "done",
      });
      updateRunningCard();
    } else if (data.type === "error") {
      updateRunningCard();
    }
  }

  function onDone(d) {
    stopping = false;
    activeRunId = null;
    S.running = false;
    awaitingRun = null;
    stopPolling();
    removeRunningCard();

    var found = null;
    for (var i = S.messages.length - 1; i >= 0; i--) {
      if (S.messages[i].id === d.message_id) { found = S.messages[i]; break; }
    }
    if (found) {
      found.content = d.content || "";
      found.status = d.status || "done";
      found.meta = d.meta || {};
    } else {
      S.messages.push({
        id: d.message_id,
        role: "assistant",
        content: d.content || "",
        status: d.status || "done",
        meta: d.meta || {},
      });
    }
    steps = [];
    setState("已就绪", true);
    renderMessages();
    // 产物在 message_done 之前已经入库（runs.py 的顺序）：用聚合接口补一次
    // 图带、版本表、标题和右侧面板 —— 一个请求，不再分别拉 photos / 版本表 /
    // 产物列表 / 会话标题。
    refreshAfterRun(S.currentId);
    window.App.loadConvs();
    scrollBottom();
  }

  // ------------------------------------------------------------ 轮询兜底

  function startPolling(id) {
    stopPolling();
    var seq = turnSeq;
    pollTimer = setInterval(async function () {
      if (!S.running) { stopPolling(); return; }
      try {
        var conv = await api("/conversations/" + id);
        if (seq !== turnSeq || S.currentId !== id || !S.running) return;
        S.messages = mergeLocal(conv.messages, id);
        if (!conv.running) {
          stopping = false;
          activeRunId = null;
          S.running = false;
          awaitingRun = null;
          setState("已就绪", true);
          stopPolling();
          steps = [];
          removeRunningCard();
          renderMessages();
          refreshAfterRun(id);
          window.App.loadConvs();
        }
      } catch (e) { /* 网络抖动，下次再来 */ }
    }, 4000);
  }

  function stopPolling() {
    if (pollTimer) { clearInterval(pollTimer); pollTimer = 0; }
  }

  // ------------------------------------------------------------ 附带位置

  /* 「更新当前位置」：用户点了才随下一条消息发出去，发完即清（画像里的
     「当前位置」由服务端在收到消息时自动更新）。
     - 定位失败（没授权 / 非 HTTPS）→ toast 说明，**不退回 IP 城市**（那是"在哪座城"）；
     - 逆地址解析把坐标翻成「南山区科技中一路」这种能读的地名，让用户核对再发；
     - 服务端只把它拼进发给模型的那句话，不落库消息显示（见 app/runs.py）。 */
  var locAttach = null;
  var locBusy = false;
  var LOC_BTNS = [["#loc-btn", "#loc-chip"], ["#hero-loc-btn", "#hero-loc-chip"]];

  function locChipText() {
    if (!locAttach) return "";
    var name = locAttach.label ||
      (Number(locAttach.lat).toFixed(4) + ", " + Number(locAttach.lng).toFixed(4));
    var acc = Math.round(Number(locAttach.accuracy) || 0);
    return "已附带位置：" + name + (acc > 0 ? "（误差约 " + acc + " 米）" : "");
  }

  function renderLoc() {
    LOC_BTNS.forEach(function (pair) {
      var btn = $(pair[0]);
      var chip = $(pair[1]);
      if (btn) {
        btn.classList.toggle("on", !!locAttach);
        btn.textContent = locBusy ? "定位中…" : (locAttach ? "已用当前位置" : "更新当前位置");
        btn.disabled = locBusy;
      }
      if (!chip) return;
      chip.hidden = !locAttach;
      chip.textContent = "";
      if (!locAttach) return;
      chip.appendChild(document.createTextNode(locChipText()));
      var x = document.createElement("button");
      x.type = "button";
      x.className = "loc-x";
      x.title = "去掉位置";
      x.setAttribute("aria-label", "去掉位置");
      x.textContent = "×";
      x.addEventListener("click", function () { locAttach = null; renderLoc(); });
      chip.appendChild(x);
    });
  }

  async function attachLoc() {
    if (locBusy) return;
    if (locAttach) { locAttach = null; renderLoc(); return; }  // 再点一次 = 取消
    locBusy = true;
    renderLoc();
    try {
      var pos = null;
      if (window.RouteMap && window.RouteMap.ensurePos) pos = await window.RouteMap.ensurePos();
      if (!pos) {
        window.App.toast("拿不到定位：请在浏览器里允许位置权限（需要 HTTPS 或本机 localhost）");
        return;
      }
      locAttach = {
        lat: Number(pos.lat),
        lng: Number(pos.lng),
        accuracy: Number(pos.accuracy) || 0,
        label: String(pos.label || "")
      };
      if (!locAttach.label) {
        try {
          var r = await api("/reverse_geocode?lat=" + locAttach.lat.toFixed(6) +
            "&lng=" + locAttach.lng.toFixed(6));
          if (r && r.ok) locAttach.label = String(r.label || r.district || r.city || "");
        } catch (e) { /* 逆地理失败就只显示坐标，照样能发 */ }
      }
    } finally {
      locBusy = false;
      renderLoc();
    }
  }

  // ------------------------------------------------------------ 发送

  /**
   * 把没发出去的话放回输入框。
   *
   * 发送时输入框会先被清空（回车/点发送都是），服务端明确没接收（409 忙 /
   * 503 过载）时要把原话还给用户，免得重打。用户已经开始打新内容就不覆盖。
   */
  function restoreDraft(text) {
    var input = $("#chat-input");
    if (!input || input.value.trim()) return;
    input.value = text;
    window.App.autoGrow(input);
    input.focus();
  }

  async function send(text) {
    text = (text || "").trim();
    if (!text || !S.currentId) return;
    if (S.running) { window.App.toast("这一条还在回复中"); return; }

    // 真的发出去一条，输入框灰字就换下一条（首页与对话页共用同一个游标）。
    window.App.nextComposerHint();

    var localId = "local-" + Date.now();
    var seq = ++turnSeq;
    stopping = false;
    earlyDone = null;
    currentAssistantId = null;
    S.messages.push({ id: localId, role: "user", content: text, local: true, conv: S.currentId });
    S.running = true;
    var pending = { id: S.currentId, stop: false };
    awaitingRun = pending;
    activeRunId = null;
    steps = [];
    setState("小游思考中");
    renderMessages();
    scrollBottom(true);

    try {
      var payload = { text: text };
      if (locAttach) {
        payload.location = {
          lat: locAttach.lat,
          lng: locAttach.lng,
          accuracy: locAttach.accuracy || 0
        };
      }
      var res = await api("/conversations/" + S.currentId + "/messages", {
        method: "POST",
        body: payload,
      });
      if (seq !== turnSeq) {
        // 已切到别的会话，仍执行之前按下的停止，但不改当前界面。
        if (pending.stop) requestStop(pending.id, res.run_id, seq);
        return;
      }
      // 位置只跟这一条走：服务端收下就清掉，别让下一句又被自动带上
      if (locAttach) { locAttach = null; renderLoc(); }
      // **把本地气泡换成服务器的消息**：服务端已经落库了这一条，占位气泡留着
      // 就会和 GET / 轮询回来的同一句话叠成两条（用户看到自己的问题出现了两次）。
      adoptLocal(localId, res.user_message_id);
      awaitingRun = null;
      activeRunId = res.run_id;
      currentAssistantId = res.assistant_message_id;
      if (earlyDone && earlyDone.run_id === activeRunId) {
        onDone(earlyDone);
        earlyDone = null;
        return;
      }
      connectStream(S.currentId, true);
      startPolling(S.currentId);
      if (stopping) requestStop(S.currentId, activeRunId, seq);
      window.App.loadConvs();
    } catch (e) {
      if (seq !== turnSeq) return;
      stopping = false;
      S.messages = S.messages.filter(function (m) { return m.id !== localId; });
      S.running = false;
      awaitingRun = null;
      setState("已就绪", true);
      removeRunningCard();
      renderMessages();
      // 服务端明确没接住（409 忙 / 503 过载）→ 回填输入框；网络超时等不确定的
      // 情况不回填（服务端可能已经收下了，回填会让用户重发两遍）。
      if (e.status === 409 || e.status === 503) restoreDraft(text);
      window.App.toast(e.status === 409 ? (e.message || "这一条还在回复中，等一下呀") : e.message || "发送失败");
    }
  }

  /** 本地占位 → 服务端消息（同 id 就只清标记，避免本地列表里出现两条）。 */
  function adoptLocal(localId, realId) {
    S.messages.forEach(function (m) {
      if (m.id === localId) {
        m.id = realId || localId;
        m.local = false;
      } else if (realId && m.id === realId) {
        m.local = false;
      }
    });
    // 服务端可能已经通过轮询把同一条塞进来了：按 id 去重，保留后者
    var seen = {};
    S.messages = S.messages.filter(function (m) {
      if (seen[m.id]) return false;
      seen[m.id] = true;
      return true;
    });
  }

  async function stop() {
    if (!S.currentId || !S.running || stopping) return;
    stopping = true;
    setState("正在停止", false);
    updateRunningCard();
    // /messages 在途时先记下意图，拿到编号再停，避免误停同会话的新任务。
    if (awaitingRun) awaitingRun.stop = true;
    else await requestStop(S.currentId, activeRunId, turnSeq);
  }

  async function requestStop(id, runId, seq) {
    function current() {
      return seq === turnSeq && S.currentId === id && S.running && activeRunId === runId;
    }
    try {
      var res = await api("/conversations/" + id + "/stop?run_id=" + encodeURIComponent(runId),
                          { method: "POST", body: {}, timeout: 8000 });
      if (!current()) return;
      if (res.ok) {
        onDone({ message_id: currentAssistantId, status: "stopped", meta: { run_id: runId } });
      } else {
        // 本轮先一步完成，交给 SSE 或轮询取回真实结果。
        setState("正在同步结果", false);
      }
    } catch (e) {
      if (!current()) return;
      stopping = false;
      setState("小游回复中", false);
      updateRunningCard();
      window.App.toast("未确认停止，请重试");
    }
  }

  // ------------------------------------------------------------ 交互绑定

  function bindMessageEvents(root) {
    // 保留原生新标签页导航。只预连接已知预订站点，不预取用户的查询链接。
    $$('a[target="_blank"]', root).forEach(function (a) {
      if (["https://hk.trip.com", "https://www.trip.com", "https://www.booking.com",
           "https://hotels.ctrip.com"].indexOf(a.origin) >= 0 &&
          !document.head.querySelector('link[rel="preconnect"][href="' + a.origin + '"]')) {
        var hint = document.createElement("link");
        hint.rel = "preconnect";
        hint.setAttribute("href", a.origin);
        document.head.appendChild(hint);
      }
      a.addEventListener("click", function (ev) {
        if (!ev.defaultPrevented && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey && !ev.altKey)
          window.App.toast("正在打开 " + a.hostname + "…");
      });
    });
    $$("[data-more]", root).forEach(function (el) {
      el.addEventListener("click", function () {
        var box = document.getElementById("detail-" + el.dataset.more);
        if (box) box.classList.toggle("on");
      });
    });
    $$("[data-sources]", root).forEach(function (el) {
      el.addEventListener("click", function () {
        window.App.openPanel();
        window.Tabs.showSources(el.dataset.sources);
      });
    });
    // 「查看路线」：先把面板推出来再切版本 —— 窄屏上面板是抽屉，
    // 顺序反了会先渲染进一个不可见的容器。
    $$("[data-route]", root).forEach(function (el) {
      el.addEventListener("click", function () {
        window.App.openPanel();
        window.Tabs.showVersion(el.dataset.route);
      });
    });
    // 「查看流程」同理：先推面板再切到那一版行程。
    $$("[data-plan]", root).forEach(function (el) {
      el.addEventListener("click", function () {
        window.App.openPanel();
        window.Tabs.showPlanVersion(el.dataset.plan);
      });
    });
    // 「查看住宿」：先推面板再切到那一版住宿表格。
    $$("[data-stay]", root).forEach(function (el) {
      el.addEventListener("click", function () {
        window.App.openPanel();
        window.Tabs.showStayVersion(el.dataset.stay);
      });
    });
    // 「查看预算」：先推面板再切到那一版预算。
    $$("[data-budget]", root).forEach(function (el) {
      el.addEventListener("click", function () {
        window.App.openPanel();
        window.Tabs.showBudgetVersion(el.dataset.budget);
      });
    });
  }

  function scrollBottom(force) {
    var box = $("#messages");
    if (!box) return;
    if (force) stickBottom = true;
    if (stickBottom) box.scrollTop = box.scrollHeight + 400;
  }

  // ------------------------------------------------------------ 初始化

  function init() {
    var input = $("#chat-input");
    var sendBtn = $("#chat-send");

    input.addEventListener("input", function () { window.App.autoGrow(input); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        if (S.running) { window.App.toast("请等本次回答结束"); return; }
        var t = input.value;
        input.value = "";
        window.App.autoGrow(input);
        send(t);
      }
    });
    sendBtn.addEventListener("click", function () {
      if (S.running) { window.App.toast("请等本次回答结束"); return; }
      var t = input.value;
      input.value = "";
      window.App.autoGrow(input);
      send(t);
    });
    $("#chat-stop").addEventListener("click", stop);

    // 首页与对话输入区各有一个「更新当前位置」，共用同一份 locAttach
    LOC_BTNS.forEach(function (pair) {
      var b = $(pair[0]);
      if (b) b.addEventListener("click", attachLoc);
    });
    renderLoc();

    $("#messages").addEventListener("scroll", function () {
      var box = $("#messages");
      stickBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 120;
    });
  }

  // 破图兜底：图被清理或路径变了时，别留一个裂图标。资源错误不冒泡，
  // 只能用捕获阶段；统一挂一次，图带和选项卡里的图都覆盖到。
  document.addEventListener(
    "error",
    function (ev) {
      var img = ev.target;
      if (!img || img.tagName !== "IMG") return;
      var fig = img.closest ? img.closest("figure") : null;
      if (fig) fig.classList.add("img-fail");
    },
    true
  );

  window.Chat = {
    open: open,
    opened: opened,
    send: send,
    stop: stop,
    renderMessages: renderMessages,
    scrollBottom: scrollBottom,
    attachLoc: attachLoc,
  };

  document.addEventListener("DOMContentLoaded", init);
})();
