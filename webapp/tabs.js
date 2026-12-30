/**
 * 右侧选项卡：流程 / 路线 / 住宿 / 图片 / 预算 / 来源。
 *
 * 数据全部来自 `artifacts` 表（契约 4.4）——**不重放 SSE**。这样刷新页面、
 * 换设备打开同一个对话，选项卡里的内容完全一致；重放 SSE 则要按事件顺序
 * 重算，任何一次前端改动都可能算出不一样的结果。
 */
(function () {
  "use strict";

  var S = window.App.S;
  var api = window.App.api;
  var $ = window.App.$;
  var $$ = window.App.$$;
  var esc = window.App.esc;
  var placeName = window.App.placeName;

  var TABS = ["flow", "route", "stays", "photos", "budget", "sources"];
  var loaded = {};        // kind -> 完整产物；photos / routes / lodgings 是**数组**
  var currentConv = null;
  var currentSources = null;   // {message_id, items}
  var lastAssistantId = null;

  /* 地图相关。一次提问里的多次 plan_route 才是一条连贯路线，所以按 message_id
     取"最新一批"—— 同一会话里先问成都再问深圳时，混在一起会画出跨城的假线。 */
  var MAX_ROUTE_ARTS = 12;     // 一批最多拉这么多条完整产物
  var MAX_SEGMENTS = 16;       // 地图上最多画这么多段
  var routeSeenId = null;      // 已读提示用（「路线」标签的红点）
  var tabSeenSig = {};         // 各选项卡已看过的内容指纹（最新产物 id）
  var dotsSeeded = false;      // 本次打开会话是否已把现有内容记为已读
  var lastRouteKey = "";       // 浮层是否需要重绘
  var lastSegs = [];           // 当前这批分段：班次晚到时按索引回填卡片
  /* 跨城"门到门"复合段的展开缓存：artId -> /api/intercity 响应（含 legs）。
     地图侧取回 trip 后存进来，下一次渲染把复合段拆成
     「市内接驳 → 高铁/航班 → 市内接驳」三段（见 splitCrossSeg）。 */
  var crossTrips = {};
  var loadSeq = 0;             // 并发 load 守卫：后发的那次为准

  /* 住宿表格：当前渲染的行（地址链接按下标对应地图标记）与「从住宿页点地址
     跳到地图并放大」的临时视图。stayFocus 非空时路线页画的是这批酒店点。 */
  var currentStayRows = [];
  var stayFocus = null;

  /* 每段当前选中的方案号（`{段下标: 方案下标}`）。卡片上的里程、换乘、逐步骤
     都跟着它走；地图走 ``RouteMap.selectOption``。
     为什么要单独存：``applyTrip`` 在班次到货时会重写卡片的 meta，重绘时若不知道
     当前是哪一套，就会把用户选好的方案 3 又写成方案 1 的里程。整层重绘（换版本、
     换会话）时清空 —— 旧下标可能指向不存在的方案。 */
  var optBySeg = {};
  // 当前选中的方案组（见 segGroups）：多方案时地图与卡片只让这一组处于选中态，
  // 其余方案压到背景。跨版本/重新渲染时只要能匹配上就保留，否则取第一组。
  var activePlanKey = "";

  /* 版本：一次提问 = 一版。``routeVersions`` 是这条会话的版本表（按发生顺序，
     ``no`` 从 1 起），``viewMid`` 是**正在看**的那一版的消息 id。
     空串 = 最新一版 —— 它必须能被区分出来：用户看完旧版再发一句新的，
     打开的应该是新的那一版，而不是停在刚才回看的旧版上。 */
  var routeVersions = [];
  var viewMid = "";
  var routeRequest = null;    // 等待中的版本与已展示的 viewMid 分开，失败可重试
  var detailRequest = null;
  var sourceRequest = null;

  /* 行程版本：一次重新规划 = 一版（按 message_id 归组），与路线版本互不影响。
     ``planViewMid`` 语义同 ``viewMid``：空串 = 最新一版。 */
  var planVersions = [];
  var planViewMid = "";

  /* 用户最近点开的那条回复（查看路线 / 查看流程 / 查看住宿）。切到「路线」「流程」
     页时据此停在同一回复的对应版本，不悄悄拿另一条回复的内容顶上；打开会话
     （load）时清空 = 回到最新一版。 */
  var focusMid = "";

  /* 住宿表格版本：一次提问（含附近搜索/报价）= 一版，与路线、行程互不影响。 */
  var stayVersions = [];
  var stayViewMid = "";

  /* 预算版本：一条回复算过预算 = 一版（按 message_id 归组），与其它版本互不影响。
     ``budgetViewMid`` 语义同 ``viewMid``：空串 = 最新一版。 */
  var budgetVersions = [];
  var budgetViewMid = "";

  var MODE_CN = {
    driving: "驾车", walking: "步行", transit: "公交",
    riding: "骑行", rail: "高铁", flight: "航班"
  };

  /* 一小段交通的中文名。只用于**没有线路名**的兜底（产物没给 ``line``）：
     有线路名就写线路名，没给就写"地铁/公交"，绝不自己编一条线路。 */
  var LEG_CN = {
    walk: "步行", bus: "公交", subway: "地铁",
    rail: "高铁", flight: "航班"
  };

  /* 产物里的 ``mode`` 认这几种写法。``plan_route`` 只暴露 driving/walking/transit，
     但跨城行程里"高铁/航班"是真实存在的交通方式，模型会写成 rail/flight；
     这里统一归一，认不出的一律按驾车 —— 颜色可能不准，但**绝不能因为不在枚举里
     就把整段丢掉**（丢掉的那段在地图上会消失，用户只会觉得"路线缺了一块"）。 */
  var MODE_ALIAS = {
    driving: "driving", drive: "driving", car: "driving", taxi: "driving",
    walking: "walking", walk: "walking", foot: "walking",
    transit: "transit", bus: "transit", subway: "transit", metro: "transit",
    riding: "riding", bike: "riding", cycling: "riding",
    rail: "rail", train: "rail", hsr: "rail", highspeed: "rail", "high-speed": "rail",
    flight: "flight", plane: "flight", air: "flight", fly: "flight"
  };

  /* 地图那边的调色板（route_map.js 定义、挂在 window 上共享一份）。**不在这里
     另抄常量**：抄一份就会漂移，而漂移的后果正是"地图上橙绿相间、卡片上一片紫"。
     route_map.js 在 index.html 里先于本文件加载，所以这里读到的一定是那一份。 */
  function legPalette() {
    var pal = window.TravelPalette;
    return (pal && pal.LEG) || {};
  }

  /** 一小段交通的方式：色条、逐步骤明细、地图上色共用**同一个判据**。
   *
   *  以前这段判断只写在 ``legChain`` 里。P6 的明细要按同一套取值上色，抄一遍
   *  就会出现"色条是橙的、明细里那一步是紫的"—— 和 2026-11-26 的颜色事故是
   *  同一个成因，只是换了个地方。
   */
  function legKind(x) {
    if (!x) return "walk";
    if (x.kind === "walk") return "walk";
    var vehicle = String(x.vehicle || "").toUpperCase();
    if (x.subway || vehicle === "SUBWAY") return "subway";
    if (vehicle === "RAIL" || vehicle === "TRAIN") return "rail";
    return "bus";
  }

  /**
   * 把 ``plan_route`` 的换乘链压成"色段"（相邻同色合并、带耗时）。
   *
   * 地图画公交是**按每一小段**上色的（步行绿 / 公交紫 / 地铁橙），所以卡片也
   * 必须按同一条链子上色，否则同一条线在两处是两种颜色 —— 换腾讯之后公交有了
   * 逐段几何，这个口径差才暴露出来（2026-11-26 用户反馈"颜色对不上"）。
   *
   * 返回 ``null`` 表示"没有换乘链"（老产物 / 接口只给到汇总）：此时卡片退回
   * 单色徽章，与地图退回 ``MODE[transit]`` 那条兜底紫线**恰好是同一套口径**。
   *
   * **这里合并相邻同类是对的，但不能拿它渲染明细** —— 明细要能说清在哪换乘，
   * 合并掉就只剩"步行 + 地铁 + 步行"，见 ``stepList``。
   */
  function legChain(raw) {
    if (!Array.isArray(raw) || !raw.length) return null;
    var out = [];
    raw.forEach(function (x) {
      if (!x) return;
      var kind = legKind(x);
      var mins = Number(x.duration_minutes);
      if (!isFinite(mins) || mins < 0) mins = 0;
      var last = out[out.length - 1];
      if (last && last.kind === kind) { last.minutes += mins; return; }
      out.push({ kind: kind, minutes: mins });
    });
    return out.length ? out : null;
  }

  /** 一段公交的**逐步骤**：不合并相邻同类，一步就是用户要照着走的一步。
   *
   *  ``legChain`` 会合并相邻的步行（色条只需要"走了多长"），但明细里
   *  "步行 540 米 / 地铁 9 号线 / 步行 260 米"必须分开 —— 合并掉就说不清
   *  在哪换乘了。
   *
   *  只取产物里真有的字段。缺 ``line`` 时留空，由 ``stepText`` 退回
   *  "地铁/公交"，**不编线路名**（和"不许编线路号"是同一条底线）。
   */
  function stepList(raw) {
    if (!Array.isArray(raw) || !raw.length) return null;
    var out = [];
    raw.forEach(function (x) {
      if (!x) return;
      var mins = Number(x.duration_minutes);
      var meters = Number(x.distance_meters);
      var stops = Number(x.stop_count);
      out.push({
        kind: legKind(x),
        // 原始 steps 下标（服务端几何里每条 leg 也带同一个号）：点这一步时
        // 靠它在地图上找到"那根线"，而不是靠数组次序猜。
        step: (x.step == null || !isFinite(Number(x.step))) ? null : Number(x.step),
        line: String(x.line || x.name || "").trim(),
        from: String(x.from_stop || "").trim(),
        to: String(x.to_stop || "").trim(),
        stops: isFinite(stops) && stops > 0 ? Math.round(stops) : null,
        minutes: isFinite(mins) && mins >= 0 ? Math.round(mins) : null,
        meters: isFinite(meters) && meters > 0 ? Math.round(meters) : null,
        // 0 米（上游明说走了 0 米，不是缺字段）：站内换乘的信号，见 stepText
        meters0: isFinite(meters) && meters <= 0
      });
    });
    return out.length ? out : null;
  }

  /** 一步怎么读：步行「步行 540 米 · 8 分钟」；
   *  乘车「地铁9号线 深圳湾公园 → 红树湾南 · 1 站 · 3 分钟」。
   *
   *  站数只在 >0 时写：产物缺 ``stop_count`` 时写"0 站"比不写更误导
   *  （用户会以为就在原地）。
   *
   *  **0 米步行要说成"站内换乘"**：腾讯在两趟车之间常给一条 ``distance=0``、
   *  没有耗时的步行腿（就是站台走到站台）。只写"步行"的话，截图里出现过
   *  用户把它当成"最后一段步行"去点，结果地图停在南油站里、看着像跑错地方。
   *  判定要看位置：夹在两条乘车之间才算站内换乘；起点/终点外那条 0 米步行
   *  不这么叫（那里没有"换乘"可言）。
   */
  function stepText(st, k, steps) {
    var bits = [];
    if (st.kind === "walk") {
      var prev = steps && steps[k - 1];
      var next = steps && steps[k + 1];
      var betweenRides =
        !!prev && prev.kind !== "walk" && !!next && next.kind !== "walk";
      if (st.meters0 && betweenRides) bits.push("站内换乘");
      else bits.push(st.meters != null ? "步行 " + st.meters + " 米" : "步行");
    } else {
      var name = st.line || LEG_CN[st.kind] || "乘车";
      if (st.from && st.to) name += " " + st.from + " → " + st.to;
      bits.push(name);
      if (st.stops) bits.push(st.stops + " 站");
    }
    if (st.minutes != null) bits.push(st.minutes + " 分钟");
    return bits.join(" · ");
  }

  /** 公交段的文字按链子说清：地铁就是地铁，不再一律写"公交"。 */
  function legLabel(legs) {
    if (!legs || !legs.length) return "";
    var order = [];
    legs.forEach(function (l) {
      var cn = l.kind === "subway" ? "地铁"
        : (l.kind === "bus" ? "公交" : (l.kind === "rail" ? "城际" : ""));
      if (cn && order.indexOf(cn) < 0) order.push(cn);
    });
    return order.length ? order.join("+") : "步行";
  }

  /** 卡片色条：段序与地图一致，宽度按耗时占比（没有耗时则均分）。 */
  function legBar(legs) {
    if (!legs || !legs.length) return "";
    var pal = legPalette();
    var total = 0;
    var n = legs.length;
    legs.forEach(function (l) { total += l.minutes || 0; });
    var html = '<i class="seg-bar">';
    legs.forEach(function (l) {
      var color = (pal[l.kind] || {}).color || "currentColor";
      var share = total > 0
        ? Math.max(8, Math.round((l.minutes / total) * 100))
        : Math.round(100 / n);
      html += '<i style="flex:' + share + ';background:' + color + '"></i>';
    });
    return html + "</i>";
  }

  /** 这条线上"最占时间"的那一小段用什么颜色 —— 徽章文字跟着它上色。 */
  function legTint(legs) {
    var pal = legPalette();
    var best = null;
    (legs || []).forEach(function (l) {
      if (!best || (l.minutes || 0) > (best.minutes || 0)) best = l;
    });
    return best ? ((pal[best.kind] || {}).color || "") : "";
  }

  var SLOT_LABEL = { morning: "上午", afternoon: "下午", evening: "晚上" };
  var BUD_LABEL = {
    lodging: "住宿",
    meals: "餐饮",
    local_transit: "市内交通",
    tickets: "门票",
    intercity_roundtrip: "往返交通",
  };

  function setTab(name) {
    if (detailRequest && name !== detailRequest.tab) detailRequest = null;
    if (name !== "sources") sourceRequest = null;
    if (TABS.indexOf(name) < 0) name = "flow";
    if (name !== "route" || stayFocus) routeRequest = null;
    if (name !== "route") stayFocus = null;
    S.tab = name;
    // 点选项卡 / 点气泡下「查看…」按钮最终都会走到 setTab：当前这页即视为已读，
    // 红点立刻消失（不能等下一次 updateDots，那要等到下一轮回答才触发）
    markTabSeen(name);
    $$("#tabs button").forEach(function (b) {
      b.classList.toggle("on", b.dataset.tab === name);
    });
    followFocus(name);
    renderTab();
  }

  /** 手动切到「路线」「流程」「预算」页时跟着用户最近点开的那条回复走：
   *  「查看路线 / 查看流程 / 查看预算」是同一条回复的不同视图，在页之间来回切不该
   *  看到另一条回复的内容。已在内存里就直接切（不发请求），没加载过才按版本取；
   *  这条回复没有对应产物就保持现状（不拿别条回复的产物顶替这条）。 */
  function followFocus(name) {
    var mid = focusMid;
    if (!mid || (name !== "route" && name !== "flow" && name !== "budget")) return;
    if (name === "flow") {
      if (detailRequest && detailRequest.tab === "flow") return;
      if (loaded.itinerary && loaded.itinerary.message_id === mid) {
        planViewMid = mid;
        return;
      }
      if (planVersionOf(mid)) showPlanVersion(mid);
      return;
    }
    if (name === "budget") {
      if (detailRequest && detailRequest.tab === "budget") return;
      if (loaded.budget && loaded.budget.message_id === mid) {
        budgetViewMid = mid;
        return;
      }
      if (budgetVersionOf(mid)) showBudgetVersion(mid);
      return;
    }
    if (routeRequest && routeRequest.mid === mid) return;
    if (loaded.routes && loaded.routes.length && loaded.routes.every(function (a) {
      return a && a.payload && a.message_id === mid;
    })) {
      viewMid = mid;
      return;
    }
    if (versionOf(mid)) showVersion(mid);
  }

  function reset(convId) {
    detailRequest = sourceRequest = null;
    loaded = {};
    flowOpen = {};
    currentConv = convId;
    currentSources = null;
    lastAssistantId = null;
    routeSeenId = null;
    tabSeenSig = {};
    dotsSeeded = false;
    lastRouteKey = "";
    // 版本表属于"上一条会话"，不清会让新会话的抽屉短暂显示旧会话的「第 2/3 版」
    routeVersions = [];
    viewMid = "";
    planVersions = [];
    planViewMid = "";
    focusMid = "";
    stayVersions = [];
    stayViewMid = "";
    budgetVersions = [];
    budgetViewMid = "";
    stayFocus = null;
    currentStayRows = [];
    // 方案选择跟着这一批数据走：换会话后旧下标可能指向不存在的方案
    optBySeg = {};
    crossTrips = {};
    loadSeq += 1;
    clearDots();

    var wrap = $("#panel-body");
    if (wrap) wrap.classList.remove("map-mode");
    var overlay = $("#route-overlay");
    if (overlay) overlay.innerHTML = "";
    if (window.RouteMap) window.RouteMap.clear();

    setTab("flow");
  }

  /**
   * ``seed``：调用方**刚刚取过**的版本表（``chat.js`` 渲染气泡按钮时必取一次）。
   * 传进来就不再请求一遍 —— 打开一个会话连发两次同样的 GET，Network 面板里
   * 看着就像功能坏了。接受数组或 Promise：旧路径里 ``message_done`` 那条路
   * 拿不到结果，只能把 Promise 递进来。
   *
   * ``prefetched``：``/opening`` 聚合接口返回的 ``artifacts`` 块
   * （``{list, latest, photos, routes}``）。有它就**直接组装、不发任何请求**
   * —— 打开会话与回复结束后的刷新都走这条；没有（重新规划后的 ``load(convId)``
   * 旧调用）才走下面的逐条拉取。传了 ``prefetched`` 时 ``seed`` 必须是数组。
   */
  async function load(convId, seed, prefetched) {
    if (!convId) return;
    routeRequest = null;
    currentConv = convId;
    detailRequest = sourceRequest = null;
    var seq = ++loadSeq;
    // 打开会话 / 新一轮跑完 → 回到最新一版（回看旧版只是临时视图，不是状态）
    viewMid = "";
    planViewMid = "";
    stayViewMid = "";
    budgetViewMid = "";
    focusMid = "";
    stayFocus = null;

    if (prefetched) {
      routeVersions = seed || [];
      planVersions = prefetched.itinerary_versions || [];
      stayVersions = prefetched.stay_versions || [];
      budgetVersions = prefetched.budget_versions || [];
      loaded = {};
      var latestFull = prefetched.latest || {};
      Object.keys(latestFull).forEach(function (kind) {
        loaded[kind] = latestFull[kind];
      });
      loaded.photos = prefetched.photos || [];
      loaded.routes = prefetched.routes || [];
      // 与路线同一条回复里查到的车次：路线只有市内段时据此连出默认高铁段
      loaded.trains = prefetched.trains || [];
      loaded.lodgings = prefetched.lodgings || [];
      seedDotsSeen();
      updateDots(prefetched.list || []);
      renderTab();
      return;
    }

    var versionsP = Promise.resolve(seed === undefined ? loadVersions(convId) : seed)
      .then(function (items) {
        items = items || [];
        if (convId === currentConv) routeVersions = items;
        return items;
      });

    var list;
    try {
      list = await api("/conversations/" + convId + "/artifacts");
    } catch (e) {
      return;
    }
    if (seq !== loadSeq) return;
    var items = list.items || [];

    // 每种只取最新一条的完整内容：一堆历史行程全拉下来既慢又没用
    var latest = {};
    items.forEach(function (a) {
      if (!latest[a.kind]) latest[a.kind] = a;
    });
    // 路线要**多条**（一轮行程会调好几次 plan_route），下面单独按 kind 拉
    delete latest.route;

    loaded = {};
    var kinds = Object.keys(latest);
    await Promise.all(
      kinds.map(async function (kind) {
        if (kind === "photos") return; // 图片另走下面的"全量"逻辑
        try {
          var full = await api("/artifacts/" + latest[kind].id);
          loaded[kind] = full;
        } catch (e) { /* 单条失败忽略 */ }
      })
    );
    if (seq !== loadSeq) return;

    // 图片要**全量**：一次行程里 spot_photos 会被调好几次（每个景点一批），
    // 只取最新一条就只剩最后几个景点的图。上限 12 条，够一屏翻。
    var photoArts = items
      .filter(function (a) { return a.kind === "photos"; })
      .slice(0, 12);
    var photoFull = await Promise.all(
      photoArts.map(function (a) {
        return api("/artifacts/" + a.id).catch(function () { return null; });
      })
    );
    if (seq !== loadSeq) return;
    loaded.photos = photoFull.filter(Boolean);

    var batch = await loadRouteBatch(convId, seq);
    if (seq !== loadSeq) return;
    loaded.routes = batch.routes;
    loaded.trains = batch.trains;
    await versionsP;
    if (seq !== loadSeq) return;
    var pvers = await loadPlanVersions(convId);
    if (seq !== loadSeq) return;
    planVersions = pvers;
    loaded.lodgings = await loadLodgingBatch(convId, seq);
    if (seq !== loadSeq) return;
    var svers = await loadStayVersions(convId);
    if (seq !== loadSeq) return;
    stayVersions = svers;
    var bvers = await loadBudgetVersions(convId);
    if (seq !== loadSeq) return;
    budgetVersions = bvers;

    seedDotsSeen();
    updateDots(items);
    renderTab();
  }

  /**
   * 取"最新那一批"路线产物。
   *
   * 为什么要按 message_id 分组：一次提问 = 一条 assistant 消息，其中的多次
   * ``plan_route`` 调用构成一条连贯路线；而同一会话里换个目的地再问一次，
   * 那批是**另一条**路线。全量混在一起会画出"成都→深圳"这种不存在的线。
   *
   * 为什么单独按 kind 拉：``list_artifacts`` 默认 limit=50 且**所有 kind 共用**，
   * 一次行程十几张图就能把 route 挤出前 50 条。
   */
  async function loadRouteBatch(convId, seq, wantMid) {
    var list;
    try {
      list = (await api("/conversations/" + convId + "/artifacts?kind=route", { timeout: 12000 })).items || [];
    } catch (e) {
      return { routes: [], trains: [] };   // 路线是增强项，失败不连累其他选项卡
    }
    if (seq !== loadSeq || !list.length) return { routes: [], trains: [] };

    // 指定了版本就取那一版；否则取最新一批（列表是 created_at DESC）
    var mid = wantMid || list[0].message_id || "";
    var group = list.filter(function (a) { return (a.message_id || "") === mid; });
    // 列表是 created_at DESC；取最后 N 条（=最早的那几段）再反转成工具调用顺序
    group = group.slice(-MAX_ROUTE_ARTS).reverse();

    // 路段详情与同轮车次互不依赖。
    var trainsPromise = loadTrainBatch(convId, seq, mid);
    var full = await Promise.all(
      group.map(function (a) {
        return api("/artifacts/" + a.id, { timeout: 12000 }).catch(function () { return null; });
      })
    );
    if (seq !== loadSeq) return { routes: [], trains: [] };
    if (wantMid && full.some(function (art) { return !art || !art.payload; })) {
      return { routes: [], trains: [] };  // 不把缺段的历史路线当作完整结果
    }
    // 同一条回复里的查车次产物：模型只调了 search_train 没落跨城路线时，
    // 前端据此把地图上已有的两个高铁站连起来（默认第一班车）
    var trains = await trainsPromise;
    if (seq !== loadSeq) return { routes: [], trains: [] };
    return { routes: full.filter(Boolean), trains: trains };
  }

  /** 某条回复里的车次产物（search_train）。取不到就返回空数组，不连累路线。 */
  async function loadTrainBatch(convId, seq, mid) {
    if (!mid) return [];
    var list;
    try {
      list = (await api("/conversations/" + convId + "/artifacts?kind=trains", { timeout: 12000 })).items || [];
    } catch (e) {
      return [];
    }
    if (seq !== loadSeq || !list.length) return [];
    var group = list.filter(function (a) { return (a.message_id || "") === mid; });
    if (!group.length) return [];
    // 同轮可能查了多次（先看余票再查价）：按调用顺序取前 4 条，逐条取完整内容
    group = group.slice(-4).reverse();
    var full = await Promise.all(
      group.map(function (a) {
        return api("/artifacts/" + a.id, { timeout: 12000 }).catch(function () { return null; });
      })
    );
    if (seq !== loadSeq) return [];
    return full.filter(Boolean);
  }

  /**
   * 这条会话规划过几次（一次提问 = 一版）。
   *
   * 只取元数据：一版几十 KB，二十版就是几 MB，而这里只需要"第几版、几段"。
   * 晚到的响应不能盖住另一个会话的版本表 —— 快速来回切会话时会出现这种竞态。
   */
  async function loadVersions(convId) {
    if (!convId) {
      routeVersions = [];
      return [];
    }
    try {
      var data = await api("/conversations/" + convId + "/route_versions", { timeout: 12000 });
      var items = data.items || [];
      if (convId === currentConv) routeVersions = items;
      return items;
    } catch (e) {
      if (convId === currentConv) routeVersions = [];
      return [];
    }
  }

  /** 某条消息对应第几版。找不到就 ``null``（这条回复没规划过路线）。 */
  function versionOf(mid) {
    var want = String(mid || "");
    for (var i = 0; i < routeVersions.length; i++) {
      if (String(routeVersions[i].message_id) === want) {
        return { no: routeVersions[i].no, total: routeVersions.length, index: i };
      }
    }
    return null;
  }

  /** 正在看的是第几版。``viewMid`` 为空 = 最新一版。 */
  function currentVersion() {
    if (viewMid) return versionOf(viewMid);
    if (!routeVersions.length) return null;
    var last = routeVersions.length - 1;
    return { no: routeVersions[last].no, total: routeVersions.length, index: last };
  }

  /**
   * 切到某一版路线（聊天气泡下的按钮、抽屉里的上一版/下一版都走这里）。
   *
   * 只换 ``loaded.routes`` 再重绘，**不重新加载整条会话**：版本之间差的只有
   * 这一批产物，别的 tab 一个字都不会变。``lastRouteKey`` 清空是必须的 ——
   * 两版的 ``artId`` 不同，理论上 dataKey 一定不同，但别让"数据没变"这条
   * 捷径挡住一次人为的切换。
   */
  async function showVersion(mid) {
    var convId = currentConv;
    if (!convId) return;
    var target = String(mid || "");
    stayFocus = null;
    focusMid = target;
    // opening 已经带回当前版本及其车次。再次点击时保留地图节点和抽屉。
    if (target && loaded.routes && loaded.routes.length && loaded.routes.every(function (a) {
      return a && a.payload && a.message_id === target;
    })) {
      routeRequest = null;
      viewMid = target;
      focusMid = target;
      setTab("route");
      return;
    }
    if (routeRequest && routeRequest.seq === loadSeq && routeRequest.mid === target &&
        !routeRequest.failed) return;
    var seq = ++loadSeq;
    var request = { mid: target, seq: seq, failed: false };
    routeRequest = request;
    setTab("route");
    var versions = routeVersions.length ? null : loadVersions(convId);
    var batch = await loadRouteBatch(convId, seq, target);
    if (versions) await versions;
    if (seq !== loadSeq || routeRequest !== request || convId !== currentConv) return;
    if (!batch.routes.length) {
      request.failed = true;
      renderTab();
      return;
    }
    routeRequest = null;
    viewMid = target;
    loaded.routes = batch.routes;
    loaded.trains = batch.trains;
    lastRouteKey = "";
    focusMid = target;
    renderTab();
  }

  // ------------------------------------------------------------ 住宿表格（版本 + 数据）

  /** 取某一版「附近住宿」产物（同一消息里可能有附近搜索 + 报价两条）。 */
  async function loadLodgingBatch(convId, seq, wantMid) {
    var list;
    try {
      list = (await api("/conversations/" + convId + "/artifacts?kind=lodging")).items || [];
    } catch (e) {
      return [];
    }
    if (seq !== loadSeq || !list.length) return [];
    var mid = wantMid || list[0].message_id || "";
    var group = list.filter(function (a) { return (a.message_id || "") === mid; });
    group = group.slice(-MAX_ROUTE_ARTS).reverse();
    var full = await Promise.all(
      group.map(function (a) {
        return api("/artifacts/" + a.id).catch(function () { return null; });
      })
    );
    if (seq !== loadSeq) return [];
    return full.filter(Boolean);
  }

  async function loadStayVersions(convId) {
    if (!convId) {
      stayVersions = [];
      return [];
    }
    try {
      var data = await api("/conversations/" + convId + "/stay_versions");
      var items = data.items || [];
      if (convId === currentConv) stayVersions = items;
      return items;
    } catch (e) {
      if (convId === currentConv) stayVersions = [];
      return [];
    }
  }

  /** 某条消息对应第几版住宿表格。找不到就 null。 */
  function stayVersionOf(mid) {
    var want = String(mid || "");
    for (var i = 0; i < stayVersions.length; i++) {
      if (String(stayVersions[i].message_id) === want) {
        return { no: stayVersions[i].no, total: stayVersions.length, index: i };
      }
    }
    return null;
  }

  /** 正在看的住宿表格是第几版。stayViewMid 为空 = 最新一版。 */
  function currentStayVersion() {
    if (stayViewMid) return stayVersionOf(stayViewMid);
    if (!stayVersions.length) return null;
    var last = stayVersions.length - 1;
    return { no: stayVersions[last].no, total: stayVersions.length, index: last };
  }

  /** 切到某一版住宿表格（气泡下的「查看住宿」按钮、住宿页版本条都走这里）。 */
  function beginDetail(tab, mid) {
    if (detailRequest && detailRequest.tab === tab && detailRequest.mid === mid &&
        !detailRequest.failed && detailRequest.seq === loadSeq) return null;
    return (detailRequest = { tab: tab, mid: mid, seq: ++loadSeq });
  }

  function finishDetail(req, ok) {
    if (detailRequest !== req || req.seq !== loadSeq) return;
    if (ok) detailRequest = null;
    else req.failed = true;
    renderTab();
  }

  async function showStayVersion(mid) {
    var convId = currentConv;
    if (!convId) return;
    if (mid) focusMid = String(mid);
    if (mid && loaded.lodgings && loaded.lodgings.length &&
        loaded.lodgings.every(function (a) { return a && a.payload && a.message_id === mid; })) {
      detailRequest = null;
      stayViewMid = mid;
      setTab("stays");
      return;
    }
    var req = beginDetail("stays", mid);
    if (!req) return;
    setTab("stays");
    if (!stayVersions.length) await loadStayVersions(convId);
    if (req !== detailRequest) return;
    if (!stayVersionOf(mid)) return finishDetail(req, false);
    var arts = await loadLodgingBatch(convId, req.seq, mid);
    if (req !== detailRequest || req.seq !== loadSeq) return;
    if (!arts.length) return finishDetail(req, false);
    stayViewMid = mid;
    loaded.lodgings = arts;
    finishDetail(req, true);
  }

  // ------------------------------------------------------------ 预算（版本 + 数据）

  async function loadBudgetVersions(convId) {
    if (!convId) {
      budgetVersions = [];
      return [];
    }
    try {
      var data = await api("/conversations/" + convId + "/budget_versions");
      var items = data.items || [];
      if (convId === currentConv) budgetVersions = items;
      return items;
    } catch (e) {
      if (convId === currentConv) budgetVersions = [];
      return [];
    }
  }

  /** 某条消息对应第几版预算。找不到就 null。 */
  function budgetVersionOf(mid) {
    var want = String(mid || "");
    for (var i = 0; i < budgetVersions.length; i++) {
      if (String(budgetVersions[i].message_id) === want) {
        return {
          no: budgetVersions[i].no,
          total: budgetVersions.length,
          index: i,
          artifact_id: budgetVersions[i].artifact_id,
        };
      }
    }
    return null;
  }

  /** 正在看的预算是第几版。budgetViewMid 为空 = 最新一版。 */
  function currentBudgetVersion() {
    if (budgetViewMid) return budgetVersionOf(budgetViewMid);
    if (!budgetVersions.length) return null;
    var last = budgetVersions.length - 1;
    return {
      no: budgetVersions[last].no,
      total: budgetVersions.length,
      index: last,
      artifact_id: budgetVersions[last].artifact_id,
    };
  }

  /** 切到某一版预算（气泡下的「查看预算」按钮、预算页版本条都走这里）。 */
  async function showBudgetVersion(mid) {
    var convId = currentConv;
    if (!convId) return;
    var target = String(mid || "");
    focusMid = target;
    if (target && loaded.budget && loaded.budget.payload && loaded.budget.message_id === target) {
      detailRequest = null;
      budgetViewMid = target;
      setTab("budget");
      return;
    }
    var req = beginDetail("budget", target);
    if (!req) return;
    setTab("budget");
    if (!budgetVersions.length) await loadBudgetVersions(convId);
    if (req !== detailRequest) return;
    var v = budgetVersionOf(target);
    if (!v) return finishDetail(req, false);
    var art = null;
    try {
      if (v.artifact_id) {
        art = await api("/artifacts/" + v.artifact_id);
      } else {
        // 老响应没有 artifact_id 时按 kind 列表兜底找这一版
        var list = await api("/conversations/" + convId + "/artifacts?kind=budget");
        var hit = (list.items || []).filter(function (a) {
          return String(a.message_id) === target;
        })[0];
        if (hit) art = await api("/artifacts/" + hit.id);
      }
    } catch (e) {
      return finishDetail(req, false);
    }
    if (req !== detailRequest || req.seq !== loadSeq) return;
    if (!art || !art.payload) return finishDetail(req, false);
    budgetViewMid = target;
    loaded.budget = art;
    finishDetail(req, true);
  }

  /**
   * 行程版本表：一次重新规划（一条新的助手消息）= 一版。
   * 与路线版本分开取、分开记，两边各自切换互不影响。
   */
  async function loadPlanVersions(convId) {
    if (!convId) {
      planVersions = [];
      return [];
    }
    try {
      var data = await api("/conversations/" + convId + "/itinerary_versions");
      var items = data.items || [];
      if (convId === currentConv) planVersions = items;
      return items;
    } catch (e) {
      if (convId === currentConv) planVersions = [];
      return [];
    }
  }

  /** 某条消息对应第几版行程。找不到就 ``null``。 */
  function planVersionOf(mid) {
    var want = String(mid || "");
    for (var i = 0; i < planVersions.length; i++) {
      if (String(planVersions[i].message_id) === want) {
        return {
          no: planVersions[i].no,
          total: planVersions.length,
          index: i,
          artifact_id: planVersions[i].artifact_id,
        };
      }
    }
    return null;
  }

  /** 正在看的行程是第几版。``planViewMid`` 为空 = 最新一版。 */
  function currentPlanVersion() {
    if (planViewMid) return planVersionOf(planViewMid);
    if (!planVersions.length) return null;
    var last = planVersions.length - 1;
    return {
      no: planVersions[last].no,
      total: planVersions.length,
      index: last,
      artifact_id: planVersions[last].artifact_id,
    };
  }

  /**
   * 切到某一版行程（气泡下的「查看流程」按钮、流程页顶部的上一版/下一版都走这里）。
   * 只换 ``loaded.itinerary`` 再重绘流程页；路线、图片、预算原样不动。
   */
  async function showPlanVersion(mid) {
    var convId = currentConv;
    if (!convId) return;
    focusMid = String(mid || "");
    if (mid && loaded.itinerary && loaded.itinerary.payload && loaded.itinerary.message_id === mid) {
      detailRequest = null;
      planViewMid = mid;
      setTab("flow");
      return;
    }
    var req = beginDetail("flow", mid);
    if (!req) return;
    setTab("flow");
    if (!planVersions.length) await loadPlanVersions(convId);
    if (req !== detailRequest) return;
    var v = planVersionOf(mid);
    if (!v) return finishDetail(req, false);
    var art = null;
    try {
      if (v.artifact_id) {
        art = await api("/artifacts/" + v.artifact_id);
      } else {
        // 老响应没有 artifact_id 时按 kind 列表兜底找这一版
        var list = await api(
          "/conversations/" + convId + "/artifacts?kind=itinerary"
        );
        var hit = (list.items || []).filter(function (a) {
          return String(a.message_id) === String(mid || "");
        })[0];
        if (hit) art = await api("/artifacts/" + hit.id);
      }
    } catch (e) {
      return finishDetail(req, false);
    }
    if (req !== detailRequest || req.seq !== loadSeq) return;
    if (!art || !art.payload) return finishDetail(req, false);
    planViewMid = mid;
    loaded.itinerary = art;
    finishDetail(req, true);
  }

  function clearDots() {
    $$("#tabs button .dot").forEach(function (d) { d.remove(); });
  }

  function removeDot(tab) {
    var btn = $('#tabs button[data-tab="' + tab + '"]');
    if (!btn) return;
    var dot = btn.querySelector(".dot");
    if (dot) dot.remove();
  }

  /** 某选项卡当前展示内容（最新产物）的指纹，用来判断"有没有出现新东西"。 */
  function tabContentSig(tab) {
    if (tab === "route") {
      var routes = loaded.routes || [];
      return routes.length ? String(routes[routes.length - 1].id || "") : "";
    }
    if (tab === "flow") return loaded.itinerary ? String(loaded.itinerary.id || "") : "";
    if (tab === "budget") return loaded.budget ? String(loaded.budget.id || "") : "";
    if (tab === "stays") {
      var lodgings = loaded.lodgings && loaded.lodgings.length
        ? loaded.lodgings
        : (loaded.lodging ? [loaded.lodging] : []);
      return lodgings.map(function (a) { return String((a && a.id) || ""); }).join("|");
    }
    if (tab === "photos") {
      return (loaded.photos || []).map(function (a) { return String((a && a.id) || ""); }).join("|");
    }
    return "";
  }

  /** 首次打开会话：把现有产物记为已读，旧内容不亮红点；之后再出现更新的产物才亮。 */
  function seedDotsSeen() {
    if (dotsSeeded) return;
    dotsSeeded = true;
    TABS.forEach(function (tab) {
      if (tab === "route") return;
      tabSeenSig[tab] = tabContentSig(tab);
    });
    var routes = loaded.routes || [];
    routeSeenId = routes.length ? routes[routes.length - 1].id : null;
  }

  /** 用户点了选项卡或气泡下「查看…」按钮（都会走 setTab）：当前这页记为已读。 */
  function markTabSeen(tab) {
    if (tab === "route") { markRouteSeen(); return; }
    tabSeenSig[tab] = tabContentSig(tab);
    removeDot(tab);
  }

  function updateDots(items) {
    clearDots();
    var kinds = {};
    (items || []).forEach(function (a) { kinds[a.kind] = true; });
    var mapping = {
      photos: "photos",
      budget: "budget",
      flow: "itinerary",
      stays: "lodging",
    };

    var routes = loaded.routes || [];
    var newestRoute = routes.length ? routes[routes.length - 1].id : null;

    $$("#tabs button").forEach(function (b) {
      var tab = b.dataset.tab;
      if (tab === "route") {
        // 只提示"有新路线"，**不自动切页**；用户点进来（或点「查看路线」）就算已读
        if (newestRoute && newestRoute !== routeSeenId && S.tab !== "route") addDot(b);
        return;
      }
      var need = mapping[tab];
      // 住宿页现在也能展示 search_live_hotels / find_stay 的推荐结果
      if (!need || !(kinds[need] || (tab === "stays" && kinds.stays))) return;
      // 正在看的页：新内容马上就会渲染出来给用户看，直接记为已读、不亮红点
      if (S.tab === tab) { tabSeenSig[tab] = tabContentSig(tab); return; }
      // 只有比"已读指纹"更新的产物才亮红点：老内容在打开会话时已记为已读，
      // 不能因为是同一种 kind 就在每次刷新时重新亮起来
      var sig = tabContentSig(tab);
      if (sig && sig !== tabSeenSig[tab]) addDot(b);
    });
  }

  function addDot(btn) {
    var dot = document.createElement("span");
    dot.className = "dot";
    btn.appendChild(dot);
  }

  /** 用户点进「路线」即视为已读：清掉红点并把当前这一版记下来。 */
  function markRouteSeen() {
    var routes = loaded.routes || [];
    routeSeenId = routes.length ? routes[routes.length - 1].id : null;
    removeDot("route");
  }


  // ------------------------------------------------------------ 渲染入口

  function renderTab() {
    var body = $("#tab-body");
    if (!body) return;
    var name = S.tab;

    // 等待历史版本时用文字区显示状态，隐藏旧地图，保留独立的 SDK 容器。
    var wrap = $("#panel-body");
    var request = name === "route" && routeRequest && routeRequest.seq === loadSeq ? routeRequest : null;
    var mapMode = name === "route" && !request;
    if (wrap) wrap.classList.toggle("map-mode", mapMode);
    if (detailRequest && detailRequest.tab === name && detailRequest.seq === loadSeq) {
      var pending = detailRequest;
      var label = name === "flow" ? "行程" : (name === "budget" ? "预算" : "住宿");
      body.innerHTML = pending.failed
        ? '<div class="empty-tab" role="alert">未能加载这一版' + label + '。<button type="button" class="btn-ghost">重试</button></div>'
        : window.App.loadingHtml("正在加载" + label, true);
      if (pending.failed) body.querySelector("button").onclick = function () {
        (name === "flow" ? showPlanVersion : (name === "budget" ? showBudgetVersion : showStayVersion))(pending.mid);
      };
      return;
    }
    if (request) {
      body.innerHTML = request.failed
        ? '<div class="empty-tab" role="alert">未能加载这一版地图。<button type="button" class="btn-ghost">重试</button></div>'
        : window.App.loadingHtml("正在加载地图数据", true);
      if (request.failed) body.querySelector("button").onclick = function () {
        showVersion(request.mid);
      };
      return;
    }
    if (mapMode) { renderRouteLayer(); return; }

    if (name === "flow") { body.innerHTML = renderFlow(); bindFlow(); }
    else if (name === "stays") { body.innerHTML = renderStays(); bindStays(); }
    else if (name === "photos") body.innerHTML = renderPhotos();
    else if (name === "budget") { body.innerHTML = renderBudget(); bindBudget(); }
    else if (name === "sources") renderSourcesTab();
  }

  function empty(msg) {
    return '<div class="empty-tab">' + esc(msg) + "</div>";
  }

  // ------------------------------------------------------------ 行程数据

  function itineraryData() {
    var art = loaded.itinerary;
    if (!art || !art.payload) return null;
    var p = art.payload;
    if (!p.itinerary || !p.itinerary.length) return null;
    return p;
  }

  // ------------------------------------------------------------ 路线（地图 + 抽屉）

  // 中国大陆范围（含海南）：只拦"经纬度写反/占位 0"这类一眼可见的错，不追求精确国界
  function validLoc(loc) {
    return !!loc && isFinite(loc.lat) && isFinite(loc.lng) &&
      loc.lat > 3 && loc.lat < 54 && loc.lng > 73 && loc.lng < 136;
  }

  function q5(v) { return Number(v).toFixed(5); }

  /** 跨城方案的角标：车次（+ 中转方式）与上车站，用来区分同一段路的多个可选方案。
   *  例："G2930 · 深圳北出发"、"G6011/G6083 · 站内中转 · 深圳北出发"、"航班 · 深圳宝安国际机场出发"。 */
  function planTagOf(mode, p) {
    var opt = p.option || {};
    if (mode === "rail") {
      var code = String(opt.code || "").trim();
      var kind = opt.transfer_kind === "city" ? "市内中转"
        : opt.transfer_kind === "station" ? "站内中转" : "";
      var from = String(opt.from_station || "").trim();
      var bits = [];
      if (code) bits.push(code + (kind ? " · " + kind : ""));
      if (from) bits.push(from + "出发");
      return bits.join(" · ");
    }
    if (mode === "flight") {
      var airport = String(opt.from_station || "").trim();
      return airport ? "航班 · " + airport + "出发" : "航班";
    }
    return "";
  }

  /**
   * 把 `plan_route` / `plan_intercity` 的产物归一化成地图能吃的段。
   *
   * 口径（已与用户确认）：**只画模型算过的分段**。缺坐标的段直接跳过 ——
   * 编一个坐标会把人指到错误的地方，比少画一段更糟。
   */
  function routeSegments() {
    var arts = Array.isArray(loaded.routes) ? loaded.routes : [];
    var out = [];
    var seen = {};

    arts.forEach(function (art, artIdx) {
      var p = art && art.payload;
      if (!p) return;
      var f = p.from && p.from.location;
      var t = p.to && p.to.location;
      if (!validLoc(f) || !validLoc(t)) return;

      var mode = MODE_ALIAS[String(p.mode || "").trim().toLowerCase()] || "driving";
      var baseKey = mode + "|" + q5(f.lat) + "," + q5(f.lng) + "|" + q5(t.lat) + "," + q5(t.lng);
      // 跨城段与市内段是两套里程口径（直线 vs 路网），必须分开：
      // 混在一起既会把 12 km 和 2100 km 加成一个数，也会让两边的串链互相干扰
      // （实测同名地点在两类段里的坐标差 945~1016 m，接点根本对不上）。
      // 判据优先用产物自带的 distance_kind，早期产物没有就按 mode 兜底。
      var isCross = p.distance_kind === "straight_line" ||
                    mode === "rail" || mode === "flight";

      // 「同一段路」≠「同一个结果」。同起终点重新规划（换时间、改偏好）得到的
      // 里程/耗时不一样，那是**另一块**要画的东西；只按端点去重会把它静默吃掉，
      // 用户只看到"我说了改成地铁，图上却还是原来那条"。
      // 真正该合并的只有一种：模型重试，内容逐字相同 —— 用内容指纹判它。
      // 跨城段另有方案级去重（见下方 lastCross），这里不抢先去重。
      var sig = [p.distance_meters, p.duration_minutes, p.transfer_count, p.date].join("/");
      if (!isCross) {
        if (seen[baseKey + "#" + sig]) return;
        seen[baseKey + "#" + sig] = true;
      }

      // 跨城计划：**每个产物 = 一套可选方案**（不同车次 / 上车站 / 换乘方式）。
      // key 带上产物 id：两套同起终点方案拆出来的段（|acc / |ride1 / |egr）如果
      // 共用 key，地图的几何缓存会互相覆盖，后一套的线会把前一套盖掉。
      var key = isCross ? baseKey + "|" + (art.id || ("a" + artIdx)) : baseKey;
      var opt = p.option || {};
      var optLegs = Array.isArray(opt.legs) && opt.legs.length === 2 ? opt.legs : null;
      var planLabel = String(p.plan || "").trim();

      out.push({
        key: key,
        artId: art.id,
        mode: mode,
        // 产物自带的那份折线（P8）。有它就按它取几何 —— 卡片明细与折线来自
        // 同一次上游响应，不会再出现"卡片 9 号线、地图 13 号线"。
        // 老产物没有这个字段，地图照旧按起终点现取。
        geometryKey: String(p.geometry_key || ""),
        // 这一版**本该**带几何却没有：旁路落库失败（数据过大 / 写库失败）。
        // 与"老产物没这个字段"必须分开（见 replanNote）。
        geomMissing: p.geometry_missing === true,
        // 产物生成时间：老卡片的提示要说清"这是哪天排的"，否则用户会以为
        // 地图画错了，而其实是他 12 天前问的那趟。
        artAt: Number(art.created_at) || 0,
        // 公交段带上换乘链：卡片据此画出与地图逐段一致的色条（见 legChain 注释）
        legs: mode === "transit" ? legChain(p.segments) : null,
        // 逐步骤明细（P6）：**不能从 legs 反推** —— legChain 已经合并了相邻同类，
        // 换乘点全丢了。这里保留原始分段。
        steps: mode === "transit" ? stepList(p.segments) : null,
        // 同一段可能有好几套走法（腾讯一次返回 2~3 条）。少于两套不给 chip ——
        // 只有一个选项的"选择"是噪音。
        opts: mode === "transit" ? optList(p) : null,
        scope: isCross ? "cross" : "city",
        // 方案分组（见 segGroups / assignPlanKeys）：planKey 由 assignPlanKeys 统一算；
        // 这里先记显式标签（plan_route / plan_intercity 的 plan）与方案角标。
        planKey: "",
        planMode: isCross ? mode : "",
        planLabel: planLabel,
        planTag: planLabel || (isCross ? planTagOf(mode, p) : ""),
        // 跨城方案指纹：逐字相同的重复规划只留最后一次；不同班次/上车站/换乘
        // 指纹不同，是要分组给用户选的备选方案，必须都留着。
        planSig: isCross ? [
          mode, p.date || "", opt.code || "", opt.depart || "", opt.arrive || "",
          opt.transfer_kind || "", opt.from_station || "", opt.to_station || "",
          optLegs ? (optLegs[0].code || "") + "/" + (optLegs[1].code || "") : "",
          q5(f.lat) + "," + q5(f.lng), q5(t.lat) + "," + q5(t.lng)
        ].join("|") : "",
        // 方案的上下车站名：单独排出来的进站/出站市内段按站名并入所属方案
        planStationFrom: isCross
          ? String((optLegs ? optLegs[0].from_station : opt.from_station) || "")
          : "",
        planStationTo: isCross
          ? String((optLegs ? optLegs[1].to_station : opt.to_station) || "")
          : "",
        // 名字在这里就归一，下游（卡片 / 地图 pin）直接拿去显示，
        // 不用每个渲染点各判一次"这是不是一串坐标"
        from: { name: placeName(p.from, "起点"), lat: Number(f.lat), lng: Number(f.lng) },
        to: { name: placeName(p.to, "终点"), lat: Number(t.lat), lng: Number(t.lng) },
        km: p.distance_meters ? Math.round(p.distance_meters / 100) / 10 : null,
        minutes: p.duration_minutes != null ? Math.round(p.duration_minutes) : null,
        transfer: p.transfer_count || 0,
        // 跨城要用出行日期查 12306（预售期只有 14 天）；市内段不用，传空即可
        date: p.date || "",
        // 每段路的时间：市内段来自 plan_route 的 depart_time / arrive_time（预计到达），
        // 跨城段在拆成接驳/高铁后由 splitCrossSeg 按 trip 补齐。
        departTime: isCross ? "" : String(p.depart_time || ""),
        arriveTime: isCross ? "" : String(p.arrive_time || ""),
        arriveNextDay: !isCross && p.arrive_next_day === true,
        departTag: "",
        arriveTag: isCross ? "" : "预计",
        timeVerb: "出发",
        // 模型已选定的班次（plan_intercity 产物自带）：地图侧取接驳几何时
        // 必须按它锁定车次，否则 /api/intercity 会重新挑一趟更早的车 ——
        // 中转行程就会变成"11:23 才到贵阳、卡片却是 08:10 发的车"（换不上）。
        trainCode: (p.option && p.option.code) || "",
        departAfter: (p.option && p.option.depart) || "",
        // 用户指定的席别（如二等座）与「市内中转」是否已获同意：地图侧
        // /api/intercity 要与工具用同一口径重算，否则会挑回一趟直达/别的车次
        seatType: p.seat_type || "",
        allowCity: (p.option && p.option.transfer_kind === "city") ? 1 : ""
      });
    });

    // 同一套跨城方案被重复规划（重试 / 内容逐字相同）只保留**最后一次** ——
    // 正文最终推荐的是它。但不同班次、不同上车站、不同换乘方式是不同的候选
    // 方案（指纹不同），要分别保留并分组，不能按"同起终点"吃成一条。
    var lastCross = {};
    out.forEach(function (s) {
      if (s.scope === "cross") lastCross[s.planSig] = s;
    });
    out = out.filter(function (s) {
      return s.scope !== "cross" || lastCross[s.planSig] === s;
    });

    // 两类各自排顺序：跨城按调用顺序；市内要拆出独立游览路线（见 orderCityPlans）。
    var city = orderCityPlans(out.filter(function (s) { return s.scope === "city"; }));
    var cross = out.filter(function (s) { return s.scope === "cross"; });

    // 段数组顺序就是地图与卡片的渲染顺序（data-seg 索引与 tripOf(i) 保持一致），
    // 所以这里要把"进站前 → 跨城 → 出站后"拼对，不能简单市内在前、跨城在后。
    if (cross.length) return expandCross(assignPlanKeys(interleaveCityCross(city, cross)));

    // 没有跨城路线产物，但同一条回复里查过车次：把地图上已有的两个高铁站
    // 连起来，车次取查到的第一班（车次参考原本就已给出，见 trainCrossSeg）
    var trainCross = trainCrossSeg(city, loaded.trains || []);
    if (trainCross) return assignPlanKeys(interleaveCityCross(city, [trainCross]));
    return assignPlanKeys(city);
  }

  /** 市内路线按「方案」排好：带 `plan` 标签的各自成方案（同标签内按首尾相接排）；
   *  没标签的按首尾相接拆链 —— 环线闭合就收尾，同一起点的第二条路线另起一链。
   *  每条链记一个 `_chain` 下标，交给 assignPlanKeys 生成 planKey。 */
  function orderCityPlans(segs) {
    if (!segs.length) return segs;
    var labeled = {};
    var labelOrder = [];
    var plain = [];
    segs.forEach(function (s) {
      var lbl = s.planLabel || "";
      if (!lbl) { plain.push(s); return; }
      if (!labeled[lbl]) { labeled[lbl] = []; labelOrder.push(lbl); }
      labeled[lbl].push(s);
    });
    var out = [];
    labelOrder.forEach(function (lbl) {
      chainSegments(labeled[lbl]).forEach(function (s) {
        s._chain = null;
        out.push(s);
      });
    });
    splitChains(plain).forEach(function (chain, idx) {
      chain.forEach(function (s) { s._chain = idx; out.push(s); });
    });
    return out;
  }

  /** 把一串市内段拆成若干条首尾相接的链（每条链 = 一套游览路线）。
   *
   *  与 chainSegments 的区别：闭环（回到本链起点）就收尾，不会顺着同一起点把
   *  另一条游览路线接进来；分叉时也各自成链，不再串成一条。
   */
  function splitChains(segs) {
    var rest = (segs || []).slice();
    var chains = [];
    while (rest.length) {
      var start = 0;
      for (var i = 0; i < rest.length; i += 1) {
        var hasIn = false;
        for (var j = 0; j < rest.length; j += 1) {
          if (j !== i && samePlace(rest[j].to, rest[i].from)) { hasIn = true; break; }
        }
        if (!hasIn) { start = i; break; }
      }
      var chain = [rest.splice(start, 1)[0]];
      var moved = true;
      while (moved) {
        moved = false;
        var tail = chain[chain.length - 1].to;
        if (chain.length > 1 && samePlace(tail, chain[0].from)) break;
        for (var k = 0; k < rest.length; k += 1) {
          if (!samePlace(rest[k].from, tail)) continue;
          chain.push(rest.splice(k, 1)[0]);
          moved = true;
          break;
        }
      }
      chains.push(chain);
    }
    return chains;
  }

  /** 给每段算统一的 `planKey`（同一套可选方案共用）：
   *  1. 显式 `plan` 标签优先（模型推荐两套游览路线 / 多个高铁方案时打的标）；
   *  2. 跨城产物各自成方案，但首尾相接的两段（A→B、B→C 各调一次）并成一个；
   *  3. 市内链按链成方案；单独排的进站/出站段若唯一对接某个跨城方案的
   *     出发站/到达站，就并入那个方案。 */
  function assignPlanKeys(segs) {
    if (!segs || !segs.length) return segs;
    // 显式 `plan` 标签先按「交通方式 + 标签」分组：多段链 = 一套游览路线；
    // 带标签的跨城段本身就是一套前往方案；但带标签的**单段市内接驳**
    // （模型把「到达站→景点」起名成「游览：…」）先押后，等跨城方案建好后
    // 并进对应的前往方案，不冒充一套游览路线。
    var labelCount = {};
    segs.forEach(function (s) {
      var lbl = s.planLabel || "";
      if (!lbl) return;
      s._labelKey = "plan:" + (s.mode || "") + ":" + lbl;
      labelCount[s._labelKey] = (labelCount[s._labelKey] || 0) + 1;
    });
    segs.forEach(function (s) {
      var lbl = s.planLabel || "";
      if (lbl) {
        var defer = s.scope === "city" && s._chain == null && labelCount[s._labelKey] === 1;
        s.planKey = defer ? "" : s._labelKey;
        return;
      }
      if (s.scope === "cross") { s.planKey = "x:" + (s.artId || s.key); return; }
      if (s._chain != null) { s.planKey = "c:" + s._chain; return; }
      s.planKey = "";
    });

    // 连续两段跨城（A→B、B→C 各自一次 plan_intercity）：并成同一套方案。
    // 同起终点（A→B、A→B）是备选方案，不能并。
    var crossSegs = segs.filter(function (s) { return s.scope === "cross" && !s.planLabel; });
    crossSegs.forEach(function (cur) {
      if (cur.planKey !== "x:" + (cur.artId || cur.key)) return;
      for (var i = 0; i < crossSegs.length; i += 1) {
        var prev = crossSegs[i];
        if (prev === cur || prev.mode !== cur.mode) continue;
        if (!samePlace(prev.to, cur.from)) continue;
        if (samePlace(prev.from, cur.from)) continue;
        cur.planKey = prev.planKey;
        break;
      }
    });

    // 进站 / 出站市内段按站名归到跨城方案下（唯一命中才并）。
    // 跨城方案表带上带标签的跨城段（两套前往方案各自有标签，到达站在 planStationTo）。
    var crossPlans = {};
    segs.forEach(function (s) {
      if (s.scope !== "cross" || !s.planKey) return;
      (crossPlans[s.planKey] = crossPlans[s.planKey] || []).push(s);
    });
    var planKeys = Object.keys(crossPlans);
    var deferred = segs.filter(function (s) {
      return s.scope === "city" && s.planLabel && s.planKey === "" && s._chain == null;
    });
    if (!planKeys.length) {
      deferred.forEach(function (s) { s.planKey = s._labelKey; });
      return segs;
    }
    function hitsFor(s) {
      return planKeys.filter(function (pk) {
        return crossPlans[pk].some(function (x) {
          var stFrom = stationKey(x.planStationFrom || "");
          var stTo = stationKey(x.planStationTo || "");
          return (stFrom && stationKey(s.to && s.to.name) === stFrom) ||
                 (stTo && stationKey(s.from && s.from.name) === stTo);
        });
      });
    }
    var chains = {};
    segs.forEach(function (s) {
      if (s.scope !== "city" || s._chain == null || s.planLabel) return;
      (chains[s.planKey] = chains[s.planKey] || []).push(s);
    });
    Object.keys(chains).forEach(function (ck) {
      var items = chains[ck];
      // 只有单段的进站/出站接驳才能并入跨城方案；多段链是市内游览路线，
      // 即使从到达站出发也要单独成组（跨城方案与游览路线分开）。
      if (items.length !== 1) return;
      var head = items[0];
      var hits = hitsFor(head);
      if (hits.length === 1) head.planKey = hits[0];
    });
    // 带标签的单段接驳（典型：单景点时模型把 到达站→景点 起名「游览：…」）：
    // 只要首尾对上某个跨城方案的上/下车站就并进跨城方案，清掉「游览」标签；
    // 多套前往方案到同一站时每套都接上（复制该段），每套都是完整的门到门。
    var extra = [];
    deferred.forEach(function (s) {
      var hits = hitsFor(s);
      if (!hits.length) { s.planKey = s._labelKey; return; }
      function absorb(seg, pk) {
        seg.planKey = pk;
        seg.planLabel = "";
        seg.planTag = "";
      }
      absorb(s, hits[0]);
      hits.slice(1).forEach(function (pk) {
        var cp = {};
        Object.keys(s).forEach(function (k) { cp[k] = s[k]; });
        cp.planKey = pk;
        cp.key = String(s.key || "") + "|" + pk;
        absorb(cp, pk);
        extra.push({ after: s, seg: cp });
      });
    });
    if (!extra.length) return segs;
    var withClones = [];
    segs.forEach(function (s) {
      withClones.push(s);
      extra.forEach(function (e) { if (e.after === s) withClones.push(e.seg); });
    });
    return withClones;
  }

  /** 一段公交的几套走法：第一套取自顶层（主方案），其余来自 `alternatives`。
   *
   *  顺序必须与几何的 `options` 一致（都按腾讯返回的 routes 顺序），
   *  否则会出现"点方案 2、地图画方案 3"。两边都源自同一次 direction 请求。
   *  只有一套时返回 `null` —— 卡片上不出现 chip。
   *
   *  每套都带上**自己的**里程/耗时/换乘/逐步骤：方案之间不只是"同一条路的另一种
   *  画法"，换乘站、线路、步数都不一样（实测方案 3 是观光巴士，只有 3 步）。
   *  只切地图不切明细，就是"点了方案 2、下面还是方案 1 的走法"。
   */
  function optList(p) {
    function one(variant, distance, duration, transfer, segments) {
      return {
        // 这套方案在地图侧的编号（几何 `options[].variant`）。**必须写死**：
        // 地图按这个号挑折线、按这个号找"第几步"，缺了它两边的方案就对不上号，
        // 只剩数组位置这一条暗约定 —— 而按步定位恰恰不认暗约定（见
        // route_map.stepPoolOf）。少这个字段的后果是实测过的：方案 2 上点
        // 「地铁 9 号线」，比对的是方案 1 的 2 号线，于是"找不到对应的线"。
        variant: variant,
        // 与分段卡的 km 用同一个换算：米 -> 一位小数的公里
        km: distance ? Math.round(distance / 100) / 10 : null,
        minutes: duration != null ? Math.round(duration) : null,
        transfer: transfer || 0,
        steps: stepList(segments),
        legs: legChain(segments)
      };
    }
    var list = [one(0, p.distance_meters, p.duration_minutes, p.transfer_count, p.segments)];
    (p.alternatives || []).forEach(function (a) {
      if (!a) return;
      // 编号取列表长度而不是 `forEach` 的数组下标：哪个备选缺字段被跳过时，
      // 编号要跟 chip 的顺序一致，不能留个洞。
      list.push(
        one(list.length, a.distance_meters, a.duration_minutes, a.transfer_count, a.segments)
      );
    });
    return list.length > 1 ? list : null;
  }

  /* ------------------------------------------------------------------
     只有查车次（trains）没有跨城路线（plan_intercity）时的高铁段
     ------------------------------------------------------------------
     2026-12-24 实测：用户问「坪山去东莞」，模型调了 search_train 查车次、
     plan_route 排两端市内段（坪山创景路→深圳坪山站、东莞南站→市民中心），
     却没有调 plan_intercity 落跨城路线。路线页只读 route 产物，于是地图上
     两个高铁站都在、中间却没有铁轨连线。
     车次本来就已经查到了（车次参考表，用户还没定车次）：取找到的第一班，
     按它的首尾站补一条「站到站」的高铁段 —— 与 plan_intercity 掉落的
     rideOnly 段同形，卡片/地图直接用 trip 里的班次，不再请求 /api/intercity。 */

  /** 站点名归一：去空白、去括号，并去掉末尾「站」（"深圳坪山" = "深圳坪山站"）。
   *  **不能用 samePlace 的包含判定**："东莞" 会被 "东莞南" 包含，两站就串了。 */
  function stationKey(name) {
    var s = placeName({ name: name || "" });
    if (s.length > 1 && s.charAt(s.length - 1) === "站") s = s.slice(0, -1);
    return s;
  }

  /** "12:11" -> 分钟数；认不出返回 null。 */
  function hhmmMinutes(text) {
    var m = /^(\d+):(\d{1,2})$/.exec(String(text || "").trim());
    return m ? Number(m[1]) * 60 + Number(m[2]) : null;
  }

  /** 把 ``HH:MM`` 加上分钟数；跨过午夜时 ``next`` 为 true（用于预计到达时间）。 */
  function addMinutesHHMM(text, minutes) {
    var start = hhmmMinutes(text);
    var span = Number(minutes);
    if (start == null || minutes == null || minutes === "" || !isFinite(span) || span < 0) return null;
    var total = start + Math.round(span);
    var next = total >= 24 * 60;
    total %= 24 * 60;
    var h = Math.floor(total / 60);
    var m = total % 60;
    return {
      time: (h < 10 ? "0" : "") + h + ":" + (m < 10 ? "0" : "") + m,
      next: next
    };
  }

  /** 「出发时间 + 分钟数 → 预计到达」那一组时间字段（接驳段 / 换站段 / 出站段）。
   *  出发时间缺了或认不出就不画时间行 —— 宁可不写，不编时间。 */
  function estTimeFields(depart, minutes, verb, departTag, arriveTag) {
    var res = addMinutesHHMM(depart, minutes);
    if (!res) return { departTime: "", arriveTime: "" };
    return {
      departTime: String(depart || ""),
      arriveTime: res.time,
      departNextDay: false,
      arriveNextDay: res.next,
      departTag: departTag || "",
      arriveTag: arriveTag || "",
      timeVerb: verb || "出发"
    };
  }

  /** 班次（高铁 / 航班）那一段的时间：直接抄班次的发车（起飞）与到站（落地）时间。
   *  估算出来的时刻（航班）标「预计」，不冒充真实班次。 */
  function rideTimeFields(depart, arrive, nextDay, estimated, mode) {
    var dep = String(depart || "");
    var arr = String(arrive || "");
    if (!dep || !arr) return { departTime: "", arriveTime: "" };
    var d1 = hhmmMinutes(dep);
    var d2 = hhmmMinutes(arr);
    return {
      departTime: dep,
      arriveTime: arr,
      departNextDay: false,
      arriveNextDay: nextDay === true || (d1 != null && d2 != null && d2 < d1),
      departTag: estimated ? "预计" : "",
      arriveTag: estimated ? "预计" : "",
      timeVerb: String(mode || "").toLowerCase() === "flight" ? "起飞" : "发车"
    };
  }

  /** 由车次产物补一条高铁段：找到的第一班，车站两端的坐标取自市内段端点。
   *  车站没出现在市内段端点里（比如虎门）就跳过 —— 不凭空编坐标。 */
  function trainCrossSeg(city, trains) {
    var pts = {};
    (city || []).forEach(function (s) {
      [s.from, s.to].forEach(function (p) {
        if (!validLoc(p)) return;
        var k = stationKey(p.name);
        if (!k || pts[k]) return;
        pts[k] = {
          name: /站$/.test(p.name) ? p.name : p.name + "站",
          lat: Number(p.lat),
          lng: Number(p.lng)
        };
      });
    });

    var found = null;
    (trains || []).forEach(function (art) {
      if (found) return;
      var p = (art && art.payload) || {};
      var list = Array.isArray(p.trains) ? p.trains : [];
      for (var i = 0; i < list.length && !found; i += 1) {
        var tr = list[i] || {};
        var a = pts[stationKey(tr.from_station)];
        var b = pts[stationKey(tr.to_station)];
        if (!a || !b) continue;
        found = { tr: tr, a: a, b: b, date: tr.date || p.date || "" };
      }
    });
    if (!found) return null;

    var a = found.a;
    var b = found.b;
    var tr = found.tr;
    var depart = String(tr.depart_time || "");
    var arrive = String(tr.arrive_time || "");
    var mins = hhmmMinutes(tr.duration);
    if (mins == null && depart && arrive) {
      var d1 = hhmmMinutes(depart);
      var d2 = hhmmMinutes(arrive);
      if (d1 != null && d2 != null) mins = (d2 - d1 + 1440) % 1440;
    }
    var ride = {
      kind: "ride",
      vehicle: "rail",
      line: tr.train_no || "",
      from_stop: { name: a.name, lat: a.lat, lng: a.lng },
      to_stop: { name: b.name, lat: b.lat, lng: b.lng },
      duration_minutes: mins
    };
    var railTime = rideTimeFields(depart, arrive, !!(depart && arrive && arrive < depart), false, "rail");
    return {
      key: "rail|" + q5(a.lat) + "," + q5(a.lng) + "|" + q5(b.lat) + "," + q5(b.lng),
      artId: "train:" + (tr.train_no || ""),
      mode: "rail",
      scope: "cross",
      planKey: "",
      planMode: "rail",
      planLabel: "",
      planTag: (tr.train_no ? tr.train_no + " · " : "") + a.name + "出发",
      planSig: "",
      planStationFrom: a.name,
      planStationTo: b.name,
      rideOnly: true,
      from: { name: a.name, lat: a.lat, lng: a.lng },
      to: { name: b.name, lat: b.lat, lng: b.lng },
      // 高铁段不报公里（铁路里程不在数据源里）
      km: null,
      minutes: mins,
      transfer: 0,
      date: found.date,
      departTime: railTime.departTime,
      arriveTime: railTime.arriveTime,
      departNextDay: railTime.departNextDay,
      arriveNextDay: railTime.arriveNextDay,
      departTag: railTime.departTag,
      arriveTag: railTime.arriveTag,
      timeVerb: railTime.timeVerb,
      // 与 /api/intercity 的 trip 同形：卡片 meta 与状态条直接读 option
      trip: {
        mode: "rail",
        option: {
          code: tr.train_no || "",
          depart: depart,
          arrive: arrive,
          arrive_next_day: !!(depart && arrive && arrive < depart),
          from_station: a.name,
          to_station: b.name,
          ride_minutes: mins
        },
        timing: {},
        legs: [ride]
      },
      via: [],
      preloaded: [ride]
    };
  }

  /**
   * 市内段按"跨城段的起点"切成进站前 / 出站后，把跨城段夹进去：
   *
   *   深圳湾公园→世界之窗 、 世界之窗→故宫博物院（跨城）、 故宫博物院→景山公园
   *
   * 为什么不用坐标找接点：同一地点在两类产物里坐标本来就不同（实测 945 m / 1016 m，
   * 市内走 POI 检索、跨城走地理编码），判等必然失败，界面上就会变成"先跑完北京
   * 再坐高铁"。所以跨类接点只认**地名**。
   *
   * 两种跨城口径都要认：
   *   a) 跨城段的起终点就是接驳点（老口径）：市内段的*终点*落在 cx.from；
   *   b) 跨城段是"门到门"复合段（含两端接驳，终点是整趟目的地）：接驳段是
   *      *从* cx.from 出发、或*到* cx.to 结束。2026-12-24 实测三段
   *      「坪山创景路→深圳北（地铁）/ 高铁全程 / 广州南站→长隆（地铁）」，
   *      跨城段 from=创景路、to=长隆游客中心，只按 a) 判一个接点都找不到，
   *      退化成"市内全在前、跨城最后"→ 出站段 / 进站段 / 跨城 的乱序。
   * 找不到接点绝不猜位置：剩下的市内段保持原顺序收在最后；
   * 每个 scope 仍各自最多 MAX_SEGMENTS 段。
   */
  function interleaveCityCross(city, cross) {
    var out = [];
    if (!city.length || !cross.length) {
      out = city.concat(cross);
    } else {
      var rest = city.slice();
      cross.forEach(function (cx) {
        // 先把这个跨城段之前的"进站前"市内段按链式顺序取出来：
        // 第一段起点 = 跨城出发地，或终点 = 跨城出发地（老口径）；
        // 后续段接着上一段的终点。
        var last = null;
        var moved = true;
        while (moved) {
          moved = false;
          for (var k = 0; k < rest.length; k += 1) {
            var s = rest[k];
            // 已经到跨城目的地的那段属于"出站后"，不能当前置
            if (samePlace(s.to, cx.to)) continue;
            var hit = samePlace(s.to, cx.from) ||
              (last ? samePlace(s.from, last.to) : samePlace(s.from, cx.from));
            if (!hit) continue;
            out.push(s);
            rest.splice(k, 1);
            last = s;
            moved = true;
            break;
          }
        }
        out.push(cx);
      });
      // 剩下的市内段（出站后 / 对不上的）按原顺序收在最后
      out = out.concat(rest);
    }

    var nCity = 0;
    var nCross = 0;
    return out.filter(function (s) {
      if (s.scope === "cross") {
        if (nCross >= MAX_SEGMENTS) return false;
        nCross += 1;
      } else {
        if (nCity >= MAX_SEGMENTS) return false;
        nCity += 1;
      }
      return true;
    });
  }

  /** 跨城"门到门"复合段拆成三段：市内接驳 → 高铁/航班 → 市内接驳。
   *
   *  `/api/intercity` 的 `trip.legs` 本来就是"接驳 legs + 城际 leg + 接驳 legs"，
   *  以前整条链塞进一个复合段：卡片写「高铁 · 全程 285 分钟」，两端接驳折进
   *  "去车站/从车站"两行，市内段既没有换乘明细也没有自己的卡片（2026-12-24
   *  用户反馈）。现在拆成独立三段：
   *    - 两端接驳 = 普通市内公交段（换乘链、逐步骤、像市内卡片一样展开）；
   *    - 城际段只留头尾站（与中转站），不写"全程"，秒数就是车上时间。
   *  拿不到 trip / 认不出城际腿时原样返回复合段 —— 不猜。
   */
  function splitCrossSeg(cx, trip) {
    if (!cx || !trip || !Array.isArray(trip.legs)) return null;
    var k = crossRideIndex(trip);
    if (k < 0) return null;
    var legs = trip.legs;
    var opt = trip.option || {};
    var timing = trip.timing || {};
    // 中转行程（option.legs 两段车次）：拆成 接驳 + 高铁1 + [市内换站] + 高铁2 + 接驳；
    // 直达行程 specs 为 null，走原来的单段逻辑。
    var specs = Array.isArray(opt.legs) && opt.legs.length === 2 ? opt.legs : null;
    var rideIdx = [k];
    if (specs) {
      var k2 = rideIndexAfter(trip, k + 1, specs[1]);
      if (k2 < 0) return null;
      rideIdx.push(k2);
    }
    var ride = legs[k] || {};
    var lastRide = legs[rideIdx[rideIdx.length - 1]] || {};
    var board = ride.from_stop || null;
    var alight = lastRide.to_stop || null;
    if (!validLoc(board) || !validLoc(alight)) return null;
    for (var ri = 0; ri < rideIdx.length; ri += 1) {
      var rl = legs[rideIdx[ri]] || {};
      if (!validLoc(rl.from_stop) || !validLoc(rl.to_stop)) return null;
    }
    var accLegs = legs.slice(0, k);
    var egrLegs = legs.slice(rideIdx[rideIdx.length - 1] + 1);
    var parts = [];

    var boardPt = {
      name: board.name || opt.from_station || "车站",
      lat: Number(board.lat),
      lng: Number(board.lng)
    };
    var alightPt = {
      name: alight.name || opt.to_station || "车站",
      lat: Number(alight.lat),
      lng: Number(alight.lng)
    };

    // 起点本身就是上车那个站（或终点就是下车站）：这趟没有接驳可拆。
    // 不判掉会多出一张"公交 · 10 分钟 深圳北站 → 深圳北站"的 0 km 空卡片
    // （2026-12-24 实测 深圳北站→遵义站）。
    if (accLegs.length && !samePlace(cx.from, boardPt)) {
      // 去车站 / 去机场的接驳段：工具倒推的「建议出发时间」（must_leave_by）
      // → 加上接驳耗时得到「预计到达」。没有 must_leave_by（例如航班没有真实时刻）
      // 就不画时间行。
      var accMins = trip.access && trip.access.minutes != null
        ? Math.round(trip.access.minutes)
        : legsMinutes(accLegs);
      var accTime = estTimeFields(timing.must_leave_by, accMins, "出发", "建议", "预计");
      parts.push({
        key: cx.key + "|acc",
        artId: cx.artId,
        mode: "transit",
        scope: "city",
        // 这笔计划属于高铁还是航班：分组展示用（见 segGroups）
        planKey: cx.planKey || cx.key,
        planMode: cx.planMode || cx.mode,
        planLabel: cx.planLabel || "",
        planTag: cx.planTag || "",
        derived: true,
        from: cx.from,
        to: boardPt,
        legs: legChain(accLegs),
        steps: stepList(tripSteps(accLegs)),
        opts: null,
        km: trip.access && trip.access.distance_meters != null
          ? Math.round(trip.access.distance_meters / 100) / 10
          : legsKm(accLegs),
        minutes: accMins,
        transfer: rideTransfers(accLegs),
        approx: !!(trip.access && trip.access.approx),
        leaveBy: timing.must_leave_by || "",
        date: cx.date,
        departTime: accTime.departTime,
        arriveTime: accTime.arriveTime,
        departNextDay: accTime.departNextDay,
        arriveNextDay: accTime.arriveNextDay,
        departTag: accTime.departTag,
        arriveTag: accTime.arriveTag,
        timeVerb: accTime.timeVerb,
        preloaded: accLegs
      });
    }

    rideIdx.forEach(function (i, n) {
      var r = legs[i] || {};
      var spec = specs ? specs[n] : null;
      var rFrom = r.from_stop || {};
      var rTo = r.to_stop || {};
      var fromPt = {
        name: rFrom.name || (spec && spec.from_station) || opt.from_station || "车站",
        lat: Number(rFrom.lat),
        lng: Number(rFrom.lng)
      };
      var toPt = {
        name: rTo.name || (spec && spec.to_station) || opt.to_station || "车站",
        lat: Number(rTo.lat),
        lng: Number(rTo.lng)
      };
      // 中转的两段车各自有自己的班次/时刻（spec），直达用整趟的 option
      var rideOpt = spec ? {
        code: spec.code || "",
        depart: spec.depart || "",
        arrive: spec.arrive || "",
        from_station: spec.from_station || "",
        to_station: spec.to_station || "",
        ride_minutes: spec.ride_minutes != null
          ? spec.ride_minutes
          : (r.duration_minutes != null ? Math.round(r.duration_minutes) : null)
      } : opt;
      var rideTrip = spec ? { mode: trip.mode, option: rideOpt, timing: {}, legs: [r] } : trip;
      var rideMode = String(trip.mode || "").toLowerCase() === "flight" ? "flight" : "rail";
      // 高铁 / 航班段：直接抄这一段的班次发车时间与到站时间（中转行程每段各有各的班次）
      var rideTime = rideTimeFields(
        rideOpt.depart, rideOpt.arrive, rideOpt.arrive_next_day === true,
        rideOpt.estimated === true, rideMode
      );
      parts.push({
        key: cx.key + (spec ? "|ride" + (n + 1) : "|ride"),
        artId: cx.artId,
        mode: rideMode,
        scope: "cross",
        // 与其他派生段同一组：高铁组 / 航班组
        planKey: cx.planKey || cx.key,
        planMode: cx.planMode || cx.mode,
        planLabel: cx.planLabel || "",
        planTag: cx.planTag || "",
        rideOnly: true,
        from: fromPt,
        to: toPt,
        // 高铁段不报公里（铁路里程不在数据源里），只写班次时间与首尾站
        km: null,
        minutes: rideOpt.ride_minutes != null
          ? Math.round(rideOpt.ride_minutes)
          : (r.duration_minutes != null ? Math.round(r.duration_minutes) : null),
        transfer: 0,
        date: cx.date,
        departTime: rideTime.departTime,
        arriveTime: rideTime.arriveTime,
        departNextDay: rideTime.departNextDay,
        arriveNextDay: rideTime.arriveNextDay,
        departTag: rideTime.departTag,
        arriveTag: rideTime.arriveTag,
        timeVerb: rideTime.timeVerb,
        trip: rideTrip,
        via: spec ? [] : (Array.isArray(opt.via) ? opt.via.slice() : []),
        preloaded: [r]
      });
      // 两段高铁之间夹着的市内换站段（同站换乘时中间没有 legs，不出卡）
      if (spec && n === 0 && rideIdx.length === 2) {
        var xLegs = legs.slice(i + 1, rideIdx[1]);
        if (xLegs.length) {
          var xFromStop = r.to_stop || {};
          var xToStop = (legs[rideIdx[1]] || {}).from_stop || {};
          var xMins = legsMinutes(xLegs);
          // 换站段：从第一段车到站时刻出发，按换站耗时估算到达第二段车的站
          var xTime = estTimeFields(rideTime.arriveTime, xMins, "出发", "", "预计");
          parts.push({
            key: cx.key + "|xfer",
            artId: cx.artId,
            mode: "transit",
            scope: "city",
            planKey: cx.planKey || cx.key,
            planMode: cx.planMode || cx.mode,
            planLabel: cx.planLabel || "",
            planTag: cx.planTag || "",
            derived: true,
            from: {
              name: xFromStop.name || (specs[0] && specs[0].to_station) || "车站",
              lat: Number(xFromStop.lat),
              lng: Number(xFromStop.lng)
            },
            to: {
              name: xToStop.name || (specs[1] && specs[1].from_station) || "车站",
              lat: Number(xToStop.lat),
              lng: Number(xToStop.lng)
            },
            legs: legChain(xLegs),
            steps: stepList(tripSteps(xLegs)),
            opts: null,
            km: legsKm(xLegs),
            minutes: xMins,
            transfer: rideTransfers(xLegs),
            approx: false,
            date: cx.date,
            departTime: xTime.departTime,
            arriveTime: xTime.arriveTime,
            departNextDay: xTime.departNextDay,
            arriveNextDay: xTime.arriveNextDay,
            departTag: xTime.departTag,
            arriveTag: xTime.arriveTag,
            timeVerb: xTime.timeVerb,
            preloaded: xLegs
          });
        }
      }
    });

    if (egrLegs.length && !samePlace(alightPt, cx.to)) {
      var egrMins = trip.egress && trip.egress.minutes != null
        ? Math.round(trip.egress.minutes)
        : legsMinutes(egrLegs);
      // 出站接驳：从城际到站时刻出发，按接驳耗时估算到达最终目的地
      var egrTime = estTimeFields(opt.arrive, egrMins, "出发", "", "预计");
      parts.push({
        key: cx.key + "|egr",
        artId: cx.artId,
        mode: "transit",
        scope: "city",
        planKey: cx.planKey || cx.key,
        planMode: cx.planMode || cx.mode,
        planLabel: cx.planLabel || "",
        planTag: cx.planTag || "",
        derived: true,
        from: alightPt,
        to: cx.to,
        legs: legChain(egrLegs),
        steps: stepList(tripSteps(egrLegs)),
        opts: null,
        km: trip.egress && trip.egress.distance_meters != null
          ? Math.round(trip.egress.distance_meters / 100) / 10
          : legsKm(egrLegs),
        minutes: egrMins,
        transfer: rideTransfers(egrLegs),
        approx: !!(trip.egress && trip.egress.approx),
        date: cx.date,
        departTime: egrTime.departTime,
        arriveTime: egrTime.arriveTime,
        departNextDay: egrTime.departNextDay,
        arriveNextDay: egrTime.arriveNextDay,
        departTag: egrTime.departTag,
        arriveTag: egrTime.arriveTag,
        timeVerb: egrTime.timeVerb,
        preloaded: egrLegs
      });
    }

    return parts;
  }

  /** 在 trip.legs 里找"下一段城际腿"：fromIdx 起第一条 vehicle 相合、首尾站与 spec 相合。
   *  中转行程的两段车次各认各的站，否则第二段会被误认成第一段。 */
  function rideIndexAfter(trip, fromIdx, spec) {
    var legs = (trip && trip.legs) || [];
    var want = String((trip && trip.mode) || "").toLowerCase() === "flight" ? "flight" : "rail";
    var from = (spec && spec.from_station) || "";
    var to = (spec && spec.to_station) || "";
    for (var i = fromIdx; i < legs.length; i += 1) {
      var l = legs[i] || {};
      if (String(l.vehicle || "").toLowerCase() !== want) continue;
      var lf = (l.from_stop && l.from_stop.name) || "";
      var lt = (l.to_stop && l.to_stop.name) || "";
      if (from && lf && !nameLike(lf, from)) continue;
      if (to && lt && !nameLike(lt, to)) continue;
      return i;
    }
    return -1;
  }

  /** 拆出来的派生接驳（derived）与已并入同一跨城方案的单段接驳同起终点时丢掉：
   *  保留模型 plan_route 那一段（带真实路线明细），同一次接驳只出一张卡。 */
  function dropDuplicatedDerived(parts, citySegs, planKey) {
    return (parts || []).filter(function (p) {
      if (!p || !p.derived) return true;
      return !(citySegs || []).some(function (c) {
        return c && !c.derived && c.scope === "city" && c.planKey === planKey &&
          samePlace(c.from, p.from) && samePlace(c.to, p.to);
      });
    });
  }

  /** 有 trip 就展开、没有就原样放回（首帧 / 取不到班次时的兜底）。 */
  function expandCross(segs) {
    var out = [];
    var citySegs = segs.filter(function (s) {
      return s && s.scope === "city" && !s.derived;
    });
    segs.forEach(function (s) {
      if (s.scope !== "cross") { out.push(s); return; }
      var parts = splitCrossSeg(s, crossTrips[s.artId]);
      if (parts) out = out.concat(dropDuplicatedDerived(parts, citySegs, s.planKey));
      else out.push(s);
    });
    return out;
  }

  /** 在 trip.legs 里找"城际那一腿"：vehicle 与 mode 一致，且上下站就是班次首尾站。
   *  不能取"第一条 rail"：出站接驳本身也可能坐城际铁路（实测珠海站→珠海长隆站）。 */
  function crossRideIndex(trip) {
    var legs = (trip && trip.legs) || [];
    var opt = (trip && trip.option) || {};
    // 中转行程：option.legs 是两段车次，第一段按第一段的站名认
    if (Array.isArray(opt.legs) && opt.legs.length === 2) {
      return rideIndexAfter(trip, 0, opt.legs[0]);
    }
    var want = String((trip && trip.mode) || "").toLowerCase() === "flight" ? "flight" : "rail";
    var from = opt.from_station || "";
    var to = opt.to_station || "";
    for (var i = 0; i < legs.length; i += 1) {
      var l = legs[i] || {};
      if (String(l.vehicle || "").toLowerCase() !== want) continue;
      var lf = (l.from_stop && l.from_stop.name) || "";
      var lt = (l.to_stop && l.to_stop.name) || "";
      if (from && lf && !nameLike(lf, from)) continue;
      if (to && lt && !nameLike(lt, to)) continue;
      return i;
    }
    return -1;
  }

  /* 地名模糊判等（"深圳北" / "深圳北站"）：去空白与括号后相等或互相包含。 */
  function nameLike(a, b) {
    var na = placeName({ name: a || "" });
    var nb = placeName({ name: b || "" });
    if (!na || !nb) return false;
    return na === nb || na.indexOf(nb) >= 0 || nb.indexOf(na) >= 0;
  }

  /** trip 的 legs -> 卡片步骤。stepList 认的 ``from_stop`` 是字符串、站数叫
   *  ``stop_count``；/api/intercity 的 leg 里是对象与 ``station_count``，这里适配。 */
  function tripSteps(legs) {
    return (legs || []).map(function (l) {
      return {
        kind: l.kind,
        vehicle: l.vehicle,
        line: l.line,
        step: l.step,
        from_stop: (l.from_stop && l.from_stop.name) || "",
        to_stop: (l.to_stop && l.to_stop.name) || "",
        stop_count: l.station_count,
        duration_minutes: l.duration_minutes,
        distance_meters: l.distance_meters
      };
    });
  }

  /** 换乘次数 = 乘车段数 - 1（前后步行不算）。 */
  function rideTransfers(legs) {
    var n = 0;
    (legs || []).forEach(function (l) { if (l && l.kind === "ride") n += 1; });
    return n > 1 ? n - 1 : 0;
  }

  function legsKm(legs) {
    var m = 0;
    (legs || []).forEach(function (l) {
      if (l && isFinite(Number(l.distance_meters))) m += Number(l.distance_meters);
    });
    return m > 0 ? Math.round(m / 100) / 10 : null;
  }

  function legsMinutes(legs) {
    var total = 0;
    (legs || []).forEach(function (l) {
      if (l && isFinite(Number(l.duration_minutes))) total += Number(l.duration_minutes);
    });
    return total > 0 ? Math.round(total) : null;
  }

  /* 地名归一：去空白、去括号注释（"世界之窗（地铁站）" 与 "世界之窗" 是同一处）。 */
  function placeName(n) {
    return String((n && n.name) || "")
      .replace(/\s+/g, "")
      .replace(/[（(][^)）]*[)）]/g, "");
  }

  /* 跨类接点判等。名字相等或互相包含（"故宫" / "故宫博物院"）即认作同一地点，
     但两边坐标都在国内且相距超过 5 km 时否决 —— 挡的是异地同名（两个城市的
     "人民公园"）。5 km 远大于实测的解析偏差（945~1016 m），又远小于城市间距。 */
  function samePlace(a, b) {
    var na = placeName(a);
    var nb = placeName(b);
    if (!na || !nb) return false;
    var hit = na === nb ||
      (na.length >= 2 && nb.length >= 2 &&
        (na.indexOf(nb) >= 0 || nb.indexOf(na) >= 0));
    if (!hit) return false;
    if (validLoc(a) && validLoc(b) && approxMeters(a, b) > 5000) return false;
    return true;
  }

  function approxMeters(a, b) {
    var R = 6371000;
    var p1 = a.lat * Math.PI / 180;
    var p2 = b.lat * Math.PI / 180;
    var dp = p2 - p1;
    var dl = (b.lng - a.lng) * Math.PI / 180;
    var x = Math.sin(dp / 2) * Math.sin(dp / 2) +
      Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) * Math.sin(dl / 2);
    return 2 * R * Math.asin(Math.min(1, Math.sqrt(x)));
  }

  /**
   * 按"上一段的终点 = 下一段的起点"把分段串成一条链。
   *
   * 为什么需要：模型的 `plan_route` 调用顺序不一定等于游览顺序（实测有先算
   * "海上世界→莲花山"再补"深圳湾→海上世界"的）。不串的话，抽屉里第一条
   * 会从半路开始，看起来像排错了。对不上就原样返回，绝不编造连接。
   */
  function chainSegments(segs) {
    if (segs.length < 2) return segs;
    function node(loc) { return q5(loc.lat) + "," + q5(loc.lng); }

    var rest = segs.slice();
    var start = -1;
    for (var i = 0; i < rest.length; i += 1) {
      var key = node(rest[i].from);
      var isSomeonesEnd = false;
      for (var j = 0; j < rest.length; j += 1) {
        if (j !== i && node(rest[j].to) === key) { isSomeonesEnd = true; break; }
      }
      if (!isSomeonesEnd) { start = i; break; }
    }
    // 首尾相接的环（又回到起点）没有"真正的开头"：从第一条开始串，
    // 保证列表仍然连贯；完全对不上时同样的走法只会原样退回。
    if (start < 0) start = 0;

    var out = rest.splice(start, 1).slice();
    while (rest.length) {
      var tail = node(out[out.length - 1].to);
      var hit = -1;
      for (var k = 0; k < rest.length; k += 1) {
        if (node(rest[k].from) === tail) { hit = k; break; }
      }
      if (hit < 0) break;
      out.push(rest.splice(hit, 1)[0]);
    }
    return out.concat(rest);
  }

  function routeMapKey() {
    return (S.state && S.state.map_key) || "";
  }

  /** 地图定位的三级兜底里最后一级要城市名：本会话城市 → 常住城市。
   *  会话可能还没打开（先点路线页），此时 state 的 home_city 就是唯一线索。 */
  function routeCity() {
    return S.convCity || (S.state && S.state.home_city) || "";
  }

  function renderRouteLayer() {
    var segs = stayFocus ? [] : routeSegments();
    // 同轮有实际路线时优先展示路线；否则展示这一批里所有位置标记
    // （单点产物 mode="point"，多点产物 mode="points"，多轮单独调用也会合并）。
    var points = [];
    if (stayFocus) {
      // 从住宿表格点地址进来：显示这批酒店的全部标记，并放大到被点的那家
      points = stayFocus.points.map(function (pt) {
        return { lat: pt.lat, lng: pt.lng, name: pt.name, address: pt.address, artId: "stay" };
      });
    } else if (!segs.length) (loaded.routes || []).forEach(function (art) {
      var p = art && art.payload;
      if (!p) return;
      var add = function (it) {
        if (!it || !validLoc(it.location)) return;
        points.push({
          lat: it.location.lat, lng: it.location.lng,
          name: it.name || "", address: it.address || "",
          region: !!it.region, note: it.note || "", artId: art.id
        });
      };
      if (p.mode === "point") add(p);
      else if (p.mode === "points" && Array.isArray(p.points)) p.points.forEach(add);
    });
    if (points.length > 1) {
      var seenPts = {};
      points = points.filter(function (pt) {
        var k = q5(pt.lat) + "," + q5(pt.lng) + "|" + pt.name;
        if (seenPts[k]) return false;
        seenPts[k] = true;
        return true;
      });
    }
    lastSegs = segs;
    // 版本号进 dataKey：切版本时哪怕分段一模一样也得重绘 —— 选中态、班次缓存
    // 都挂在这一批上，沿用上一批会画出"第 2 版的样子、第 1 版的高亮"。
    var dataKey = stayFocus
      ? ("stayfocus@" + stayFocus.key)
      : (viewMid || "latest") + "@" + (segs.length
      ? segs.map(function (s) { return s.artId + "@" + s.key; }).join("|")
      : points.length
        ? "points@" + points.map(function (pt) {
            return pt.artId + ":" + q5(pt.lat) + "," + q5(pt.lng);
          }).join("|")
        : "empty");

    if (window.RouteMap) {
      window.RouteMap.onStatus(routeStatus);
      // 跨城班次是异步取回来的（12306 + 两段接驳），到货时把卡片文字补上
      window.RouteMap.onTrip(applyTrip);
      window.RouteMap.setKey(routeMapKey());
      window.RouteMap.setCity(routeCity());
    }

    var overlay = $("#route-overlay");
    if (overlay && dataKey !== lastRouteKey) {
      lastRouteKey = dataKey;
      // 重绘 = 换了一批分段（换版本 / 重新规划）：旧方案下标可能越界
      optBySeg = {};
      var prevSnap = (($("#route-sheet") || {}).dataset || {}).snap || "half";
      overlay.innerHTML = routeOverlayHtml(segs, points, !!stayFocus);
      var fresh = $("#route-sheet");
      if (fresh && segs.length) fresh.dataset.snap = prevSnap;
      bindRouteOverlay();
      // 多方案（高铁/航班、两套游览路线、多个高铁方案）默认只选中第一组；
      // 班次到货重绘时保留用户已选的那一组。
      initActivePlan(segs);
    }

    markRouteSeen();

    var sheet = $("#route-sheet");
    if (window.RouteMap) {
      window.RouteMap.setBottomInset(sheet ? sheet.offsetHeight : 260);
      // conv 只用于几何归属：服务端据此在删会话时把对应的折线一起清掉
      var shown = window.RouteMap.show({
        segments: segs,
        points: points,
        point: points.length === 1 ? points[0] : null,
        dataKey: dataKey,
        city: routeCity(),
        conv: currentConv || "",
        // 多方案时告诉地图哪一组是选中态（其余组压成背景线）
        activePlan: segs.length ? activePlanKey : ""
      });
      if (stayFocus && shown && typeof shown.then === "function") {
        var wantPoint = stayFocus.index;
        shown.then(function () {
          if (stayFocus && stayFocus.index === wantPoint && window.RouteMap) {
            window.RouteMap.focusPoint(wantPoint);
          }
        });
      }
    }
  }

  /** 地图彻底用不了（断网 / 额度用完 / 没配 Key）时盖住底图区的卡通插画。 */
  function mapOfflineHtml() {
    return (
      '<div class="map-offline" id="map-offline" hidden>' +
      '<img class="map-offline-img" src="/assets/illustrations/map-unavailable.png" alt="">' +
      '<div class="map-offline-title">地图暂时用不了</div>' +
      '<div class="map-offline-sub">可能是网络断开，或地图额度已用完</div>' +
      '</div>'
    );
  }

  function routeOverlayHtml(segs, points, hideVer) {
    points = points || [];
    var marked = points.length > 0;
    var bar = '<div class="route-bar">' +
      '<button type="button" data-act="all" title="' +
      (marked ? (points.length > 1 ? "查看全部标记" : "回到标记位置") : "全览整条路线") +
      '" aria-label="全览">全览</button>' +
      '<button type="button" data-act="me" title="回到我的位置" aria-label="定位">定位</button>' +
      '<button type="button" data-act="pick" title="在地图上指定我的位置" aria-label="设位置">设位置</button>' +
      "</div>";
    var status = mapOfflineHtml() + '<div class="route-status" id="route-status" hidden></div>';

    if (marked) {
      var snap = points.length > 1 ? "half" : "peek";
      var body;
      if (points.length === 1) {
        var p = points[0];
        body = '<div class="route-sum"><b>' + esc(p.name) + '</b></div>' +
          '<div class="point-address">' +
          esc(p.address || (p.lat + ", " + p.lng)) +
          (p.region ? '<div class="point-note">' + esc(p.note || "区中心代表点，不是行政区边界") + '</div>' : "") +
          '</div>';
      } else {
        var items = points.map(function (pt, i) {
          var title = pt.name || ("位置 " + (i + 1));
          return '<button type="button" class="point-item" data-point="' + i + '"' +
            ' aria-label="定位到 ' + esc(title) + '" title="点击定位并放大">' +
            '<span class="point-no">' + (i + 1) + '</span>' +
            '<div class="point-info"><b>' + esc(title) + '</b>' +
            '<div class="point-addr">' + esc(pt.address || (pt.lat + ", " + pt.lng)) + '</div>' +
            (pt.region ? '<div class="point-note">' + esc(pt.note || "区中心代表点，不是行政区边界") + '</div>' : "") +
            '</div></button>';
        }).join("");
        body = '<div class="route-sum"><b>已标记 ' + points.length + ' 处</b></div>' +
          '<div class="point-address"><div class="point-list">' + items + '</div></div>';
      }
      return bar + '<div id="route-sheet" data-snap="' + snap + '" class="point-sheet">' +
        '<div class="grab"></div>' + (hideVer ? "" : verBarHtml()) + body + '</div>' + status;
    }

    if (!segs.length) {
      // 这一版清洗后一段都不剩（坐标坏了）：仍给出翻页，否则用户卡在空页上
      // 回不去。有多版时必须展开抽屉，peek 高度会把版本条裁掉。
      var emptySnap = routeVersions.length > 1 ? "half" : "peek";
      return bar +
        '<div id="route-sheet" data-snap="' + emptySnap + '" class="is-empty">' +
        '<div class="grab"></div>' + (hideVer ? "" : verBarHtml()) +
        '<div class="route-sum"><b>这一段对话还没有路线</b>' +
        '<span>说一句「从酒店到机场怎么走」</span></div></div>' +
        status;
    }

    // 同一轮里既有跨城方案又有游览路线（或高铁 vs 航班、多套备选）时，按方案分组：
    // 每组各自一个「起点 → 终点 · N 段 · 查看全程」头 + 自己那几段。
    // 所有组头都放进 .seg-list，样式完全一致：跨城方案和游览路线是互相独立的兄弟组，
    // 不能再让第一组（往往是跨城方案）独占抽屉顶部当"总标题"，那会被看成
    // 游览路线隶属于跨城方案。抽屉顶部只留拖拽把手与版本条。
    var groups = segGroups(segs);
    var cards = "";
    if (groups) {
      groups.forEach(function (g) {
        cards += groupHeadHtml(segs, g.items, true, g.key, g.tag);
        g.items.forEach(function (i) { cards += segCardHtml(segs[i], i); });
      });
    } else {
      var onlyKey = segs.length ? (segs[0].planKey || "") : "";
      var onlyTag = segs.length ? (segs[0].planLabel || "") : "";
      cards = groupHeadHtml(segs, segs.map(function (_, i) { return i; }), true, onlyKey, onlyTag) +
        segs.map(function (s, i) { return segCardHtml(s, i); }).join("");
    }

    return bar +
      '<div id="route-sheet" data-snap="half"><div class="grab"></div>' + verBarHtml() +
      '<div class="seg-list">' + cards + "</div></div>" +
      status;
  }

  /** 同一轮里的路线不止一套可选方案时按方案分组。
   *
   *  分组依据是每段统一的 `planKey`（见 assignPlanKeys）：高铁 vs 航班、
   *  多个可选高铁方案（上车站 / 班次 / 换乘不同）、推荐两套游览路线都走这一套。
   *  只有一组（哪怕中转联程有好几段）不算多方案，返回 `null` 照旧平铺。
   *  返回 `[{key, mode, label, tag, items:[segIndex...]}]`。
   *
   *  另外兜底一类老口径/按段生成的 planKey：同一趟行程被拆成前后两段
   *  （上一段终点 = 下一段起点，且两段起点不同）时并回一组；同起点的备选
   *  方案（或共享起点的两条环线）不会被误并。 */
  function segGroups(segs) {
    if (!segs || segs.length < 2) return null;
    var order = [];
    var byKey = {};
    segs.forEach(function (s, i) {
      var k = (s && (s.planKey || s.planMode)) || "";
      if (!byKey[k]) {
        byKey[k] = {
          key: k,
          mode: (s && (s.planMode || s.mode)) || "",
          label: (s && s.planLabel) || "",
          tag: (s && s.planTag) || "",
          items: []
        };
        order.push(k);
      }
      byKey[k].items.push(i);
      if (!byKey[k].label && s && s.planLabel) byKey[k].label = s.planLabel;
      if (!byKey[k].tag && s && s.planTag) byKey[k].tag = s.planTag;
    });
    var groups = order.map(function (k) { return byKey[k]; });

    function chainable(a, b) {
      var af = segs[a.items[0]];
      var al = segs[a.items[a.items.length - 1]];
      var bf = segs[b.items[0]];
      if (!af || !al || !bf) return false;
      if (a.label || b.label) return false;
      // 跨城路线与市内游览路线必须各自成方案，不能因为首尾地名相接就并成一组；
      // 跨城方案的组里含市内接驳段，所以按「这一组有没有跨城段」判断而不是看首段 scope。
      var aCross = a.items.some(function (i) { return segs[i] && segs[i].scope === "cross"; });
      var bCross = b.items.some(function (i) { return segs[i] && segs[i].scope === "cross"; });
      if (aCross !== bCross) return false;
      if (!samePlace(al.to, bf.from)) return false;
      // 同起点 = 备选方案（两条游览路线 / 两趟车），不是前后两段
      if (samePlace(af.from, bf.from)) return false;
      return true;
    }

    var merged = [];
    groups.forEach(function (g) {
      var last = merged[merged.length - 1];
      if (last && chainable(last, g)) {
        last.items = last.items.concat(g.items);
        if (!last.tag && g.tag) last.tag = g.tag;
        return;
      }
      merged.push(g);
    });
    if (merged.length < 2) return null;

    // 没显式标签、也没法从方案信息里取到角标的组，用交通方式兜底；
    // 同方式有多组（两套公交游览路线）时补个序号方便区分。
    var modeCount = {};
    merged.forEach(function (g) { modeCount[g.mode] = (modeCount[g.mode] || 0) + 1; });
    var modeSeen = {};
    merged.forEach(function (g) {
      if (g.tag) return;
      var base = MODE_CN[g.mode] || g.mode || "方案";
      modeSeen[g.mode] = (modeSeen[g.mode] || 0) + 1;
      g.tag = modeCount[g.mode] > 1 ? base + " " + modeSeen[g.mode] : base;
    });
    return merged;
  }

  /** 分组结果 + 每段归属哪一组（合并后的组也按合并后的 key 算）。 */
  function planGroupInfo(segs) {
    var groups = segGroups(segs);
    var ofSeg = {};
    if (!groups) {
      var only = (segs && segs.length && segs[0].planKey) || "";
      (segs || []).forEach(function (_, i) { ofSeg[i] = only; });
      return { keys: only ? [only] : [], ofSeg: ofSeg, multi: false };
    }
    var keys = [];
    groups.forEach(function (g) {
      keys.push(g.key);
      g.items.forEach(function (i) { ofSeg[i] = g.key; });
    });
    return { keys: keys, ofSeg: ofSeg, multi: true };
  }

  /** 一组路线的头：起点 → 终点、方案角标（车次/中转/标签）、N 段、「查看全程」、
   *  市内/跨城摘要。
   *
   *  所有组头（包括第一组、跨城方案组）都放在 `.seg-list` 里，用同一套
   *  `.route-group-head` 样式（`inner` 保留是为了兼容调用方，实际恒为 true）。
   *  顶部只剩 `.grab` 把手与版本条，跨城方案与游览路线是互相独立的兄弟组。
   *  `data-gseg` 记着这组段的下标——切方案时摘要要按组重算（见 syncOption）；
   *  `data-gkey` 记组 key，点「查看全程」/选段时据此同步地图与卡片的选中态。 */
  function groupHeadHtml(segs, indices, inner, gkey, gtag) {
    var group = indices.map(function (i) { return segs[i]; }).filter(Boolean);
    if (!group.length) return "";
    var allBtn = group.length > 1
      ? '<button type="button" class="seg-all" data-show-all ' +
        'title="同时显示这一组方案的全部路段并取消选中">查看全程</button>'
      : "";
    var title = segGroupTitle(group);
    return '<div class="route-sum' + (inner ? " route-group-head" : "") + '"' +
      ' data-gseg="' + indices.join(",") + '"' +
      (gkey ? ' data-gkey="' + esc(gkey) + '"' : "") + '>' +
      (title ? '<b class="route-title">' + esc(title) + "</b>" : "") +
      (gtag ? '<span class="route-tag">' + esc(gtag) + "</span>" : "") +
      '<b class="route-count">' + esc(group.length + " 段") + "</b>" + allBtn +
      '<span class="route-detail">' + esc(sumText(group)) + "</span></div>";
  }

  /** 一组路线的全程标题：「起点 → 终点」（组内首段起点、末段终点）。 */
  function segGroupTitle(group) {
    var a = placeName(group[0].from);
    var b = placeName(group[group.length - 1].to);
    if (a && b) return a + " → " + b;
    return a || b || "";
  }

  /** 抽屉摘要那行「市内约 8.8 km · 点分段放大」。
   *
   *  公里数按**每段当前选中的方案**求和：切到方案 3（6.4 km）时摘要不能还写
   *  8.8 —— 卡片写 6.4、摘要写 8.8，两处打架比不写更让人犯迷糊。
   */
  function sumText(segs) {
    // 只把市内段相加。跨城段是直线距离，和路网公里不是一个口径，
    // 加在一起会得到「约 2118.0 km」这种没有意义的数。
    var cityKm = 0;
    var crossCount = 0;
    segs.forEach(function (s, i) {
      if (s.scope === "cross") crossCount += 1;
      else cityKm += segView(s, i).km || 0;
    });
    var detail = [];
    if (cityKm) detail.push("市内约 " + cityKm.toFixed(1) + " km");
    // 全是跨城时不再复述段数（标题里已经是「N 段」），改说清画的是什么线：
    // 跨城段是"接驳 + 城际 + 接驳"的复合段，详情在卡片三行里，摘要只交代线型
    if (crossCount) {
      detail.push(crossCount < segs.length ? "跨城 " + crossCount + " 段" : "跨城 · 直线示意");
    }
    detail.push("点分段放大");
    return detail.join(" · ");
  }

  /** 段卡上的时间行：**出发时间 → 到达时间**。
   *
   *  每段路都能看出"几点走、几点到"：
   *  - 去车站的接驳段：工具倒推的「建议出发时间」→ 按接驳耗时算的「预计到达」；
   *  - 高铁 / 航班：直接抄班次的发车（起飞）与到站时间；
   *  - 出站接驳 / 市内段：上一段到达或计划出发时间 → 按时长推算的预计到达。
   *  字段由后端 / 跨城拆段写入；缺任一端就不画这一行（宁可不写，不编时间）。 */
  function segTimeText(s) {
    if (!s || !s.departTime || !s.arriveTime) return "";
    var verb = s.timeVerb || "出发";
    var dep = (s.departTag ? s.departTag + " " : "") +
      (s.departNextDay ? "次日 " : "") + s.departTime;
    var arr = (s.arriveTag ? s.arriveTag + " " : "") +
      (s.arriveNextDay ? "次日 " : "") + s.arriveTime;
    return dep + " " + verb + " → " + arr + " 到达";
  }

  function segTimeHtml(s) {
    var text = segTimeText(s);
    if (!text) return "";
    return '<div class="seg-time">' + esc(text) + "</div>";
  }

  /** 一张分段卡：**段头常显，明细默认折叠**。
   *
   *  抽屉只有 44% 屏高，一段公交的明细能有七八步；全展开会把后面几段顶出
   *  可视区，用户反而看不到"这趟一共几段、每段多久"。折叠后点一下才展开。
   *
   *  可展开的判据是"有 steps 或有方案 chip"，两者都没有的段（比如驾车）
   *  不画箭头 —— 画了就是告诉用户"点我有点东西"，点开却什么都没有。
   */
  function segCardHtml(s, i) {
    // 这一段此刻正在看的那一套方案：里程、耗时、换乘、逐步骤都取自它。
    // 少了这一步就会出现"点了方案 2、地图换了、下面还是方案 1 的走法"。
    var v = segView(s, i);
    var mins = segMinsText(v);
    var opts = s.opts;
    var steps = opts ? null : v.steps;
    var expandable = !!(steps || opts);

    return '<div class="seg-card" role="button" tabindex="0" data-seg="' + i +
      '" aria-expanded="false">' +
      '<div class="seg-head">' + segModeHtml(v, mins) +
      (expandable ? '<i class="seg-chev" aria-hidden="true"></i>' : "") +
      "</div>" +
      '<div class="seg-path">' + esc(placeName(s.from)) + " → " + esc(placeName(s.to)) + "</div>" +
      segTimeHtml(v) +
      '<div class="seg-meta">' + segMetaHtml(v, i) + "</div>" +
      replanNote(s, i) +
      (expandable
        ? '<div class="seg-detail" hidden>' + optsHtml(opts) + optsStepsHtml(opts, v.steps) + "</div>"
        : "") +
      "</div>";
  }

  /** 某一段**此刻**选中的方案号。越界一律归 0 —— 切版本后旧下标可能指向
   *  不存在的方案，让它去索引别的方案比归零更糟。 */
  function optOf(i) {
    var v = Number(optBySeg[i]);
    var n = ((lastSegs[i] || {}).opts || []).length;
    if (!isFinite(v) || v < 0) return 0;
    if (n && v >= n) return 0;
    return Math.floor(v) || 0;
  }

  /** 把分段与"选中方案"合成一份视图：``km/minutes/transfer/legs/steps`` 换成
   *  那一套的值，起终点、跨城标记、日期这些与方案无关的照旧。
   *
   *  单套方案（无 chip）原样返回 —— 不能让没有 alternatives 的段也走一遍改写，
   *  老产物里 ``segments`` 可能缺失，改写反而把它弄成空。
   */
  function segView(s, i) {
    var list = s.opts;
    if (!list || !list.length) return s;
    var o = list[optOf(i)];
    if (!o) return s;
    return {
      key: s.key, artId: s.artId,
      mode: s.mode, scope: s.scope, from: s.from, to: s.to, date: s.date,
      km: o.km, minutes: o.minutes, transfer: o.transfer,
      // 时间属于这一段的班次/行程安排，不随备选方案（同一条路的另一套走法）变
      departTime: s.departTime, arriveTime: s.arriveTime,
      departTag: s.departTag, arriveTag: s.arriveTag,
      departNextDay: s.departNextDay, arriveNextDay: s.arriveNextDay,
      timeVerb: s.timeVerb,
      // 这一套没给换乘链/步骤时退回主方案的：宁可展示粗略的一套，
      // 也别让卡片突然空一块（老产物的 alternatives 只有里程和时长）
      legs: o.legs || s.legs,
      steps: o.steps || s.steps,
      opts: s.opts
    };
  }

  /** 「 · 50 分钟」。**未拆开的**跨城复合段标「全程」：它的 duration_minutes 是
   *  门到门总时长（接驳 + 车上 + 接驳），写「高铁 · 649 分钟」会被读成车上坐
   *  649 分钟 —— 实测 649 = 72 + 512 + 65。拆成三段后（rideOnly）城际段写的就是
   *  车上时间，两端接驳各自成段，不再需要「全程」这个前缀。 */
  function segMinsText(s) {
    if (s.minutes == null) return "";
    var whole = s.scope === "cross" && !s.rideOnly;
    return " · " + (whole ? "全程 " : "") + s.minutes + " 分钟";
  }

  /** 段头徽章：色条 + 「地铁 · 50 分钟」。抽出来是因为切方案时要整块重建
   *  （方案 3 是观光巴士，文字和颜色都得跟着变）。 */
  function segModeHtml(s, mins) {
    var legs = s.legs;
    var label = (legs && legLabel(legs)) || MODE_CN[s.mode] || s.mode;
    var tint = legs ? legTint(legs) : "";
    return '<span class="seg-mode ' + s.mode + (legs ? " has-legs" : "") + '"' +
      (tint ? ' style="color:' + tint + '"' : "") + ">" +
      legBar(legs) + esc(label) + esc(mins) + "</span>";
  }

  /** 逐方案一栏明细：每套方案一个 ``.seg-steps``，只有选中的那栏可见。
   *
   *  不能只换一份：切换时用户要能对照"这套多换一次乘、多走 300 米"，
   *  而且高度会跳（方案 3 只有 3 步），留一份会让抽屉忽高忽低。
   */
  function optsStepsHtml(opts, fallback) {
    if (!opts || opts.length < 2) return stepsHtml(fallback);
    return opts.map(function (o, v) {
      return stepsHtml(o.steps, v);
    }).join("");
  }

  /** 逐步骤明细。色块颜色与地图**同源**（TravelPalette.LEG），不另抄 hex。
   *
   *  ``opt`` 非空 = 这是「第 opt 套方案」那一栏：打上 ``data-opt``，只有第 0 栏
   *  默认可见，其余 ``hidden``（切换时只翻可见性，不重绘 —— 重绘会丢滚动位置）。 */
  function stepsHtml(steps, opt) {
    var attr = opt == null ? "" : ' data-opt="' + opt + '"';
    var hide = opt == null || opt === 0 ? "" : " hidden";
    if (!steps || !steps.length) {
      // 老产物的 alternatives 可能只有里程和时长：说清"这套没明细"，
      // 而不是留一块空白让人以为界面坏了
      return opt == null ? "" :
        '<ol class="seg-steps is-empty"' + attr + hide + ">" +
        '<li class="seg-step-empty">这套方案没有逐步骤明细</li></ol>';
    }
    var pal = legPalette();
    return "<ol class=\"seg-steps\"" + attr + hide + ">" + steps.map(function (st, k) {
      var color = (pal[st.kind] || {}).color || "currentColor";
      // data-step 用**原始编号**（st.step），没有才退回下标：地图按编号找线，
      // 两者平时相等，只在某条腿被清洗丢掉时不同 —— 那时按下标会框错一步。
      var sid = st.step == null ? k : st.step;
      return '<li class="seg-step" data-step="' + sid + '" tabindex="0">' +
        '<i class="swatch" style="background:' + color + '"></i>' +
        '<span class="seg-step-txt">' + esc(stepText(st, k, steps)) + "</span>" +
        "</li>";
    }).join("") + "</ol>";
  }

  /** 方案 chip：「方案1 · 8.8 km · 50 分钟」。第一套默认亮（地图上也画成满色）。
   *
   *  里程必须带上：同一条路上两套方案时长常常一样（实测 50/50/35 分钟），
   *  只写时长会出现两个一模一样的「方案1 · 50 分钟」，用户没法分辨该点哪个。 */
  function optsHtml(opts) {
    if (!opts || opts.length < 2) return "";
    return '<div class="seg-opts" role="group" aria-label="可选方案">' +
      opts.map(function (o, v) {
        var bits = [];
        if (o.km != null) bits.push(o.km + " km");
        if (o.minutes != null) bits.push(Math.round(o.minutes) + " 分钟");
        return '<button type="button" class="seg-opt' + (v === 0 ? " on" : "") +
          '" data-opt="' + v + '" aria-pressed="' + (v === 0 ? "true" : "false") + '">' +
          "方案" + (v + 1) + esc(bits.length ? " · " + bits.join(" · ") : "") + "</button>";
      }).join("") +
      "</div>";
  }

  /**
   * 抽屉顶部的版本条：只有一版时不出现（那行字没有信息量，只占高度）。   *
   *  编号用 ``no`` 而不是数组下标：两者平时相同，但 ``no`` 是服务端定的
   *  "这条会话第几次规划"，重启、删消息都不该让它跳号。
   *
   *  箭头写成 HTML 实体 ``&#8249;``/``&#8250;``：源文件要能存成 cp936，
   *  而 U+2039/U+203A 在 GBK 里没有码位（``test_console_encoding`` 拦得住）。
   */
  function verBarHtml() {
    var total = routeVersions.length;
    if (total < 2) return "";
    var cur = currentVersion();
    var no = cur ? cur.no : 1;
    return '<div class="ver-bar">' +
      '<button type="button" data-ver="-1" aria-label="上一版"' +
      (no <= 1 ? " disabled" : "") + ">&#8249;</button>" +
      "<span>第 " + no + " 版 / 共 " + total + " 版</span>" +
      '<button type="button" data-ver="1" aria-label="下一版"' +
      (no >= total ? " disabled" : "") + ">&#8250;</button>" +
      "</div>";
  }

  /** 接驳那一段（`access` / `egress`）：里程与时长都可能缺，缺哪个就少写哪个。
   *
   *  `distance_meters` 是 `app/intercity._fetch` 直接透传的字段名；老缓存里也可能
   *  叫 `meters`，两个都认 —— 别为一个键名让整行消失。 */
  function legText(prefix, leg, leaveBy) {
    var bits = [];
    if (leg) {
      var m = leg.distance_meters != null ? leg.distance_meters : leg.meters;
      if (m != null) bits.push((Math.round(m / 100) / 10) + " km");
      if (leg.minutes != null) bits.push(Math.round(leg.minutes) + " 分钟");
      if (leg.approx) bits.push("估算");
    }
    if (leaveBy) bits.push(leaveBy + " 前出发");
    return bits.length ? prefix + " " + bits.join(" · ") : prefix;
  }

  /** 一张分段卡片下方的元信息，**按行返回**。
   *
   *  跨城段是一条"门到门"的复合段（市内接驳 + 城际 + 市内接驳），而
   *  `distance_meters` 只是**两端直线** —— 既不是铁路里程，也不等于三段之和
   *  （实测 G302：直线 1946.4 km，而接驳 10.1 + 车上 + 接驳 6.9）。
   *  所以跨城段**不报这个公里**，改成三行分开写：去车站 / 班次 / 到目的地，
   *  每行自带自己那一段的里程或时长。市内段的重点本来就是距离，仍是一行。
   */
  function segMetaLines(s, i) {
    // 拆出来的城际段自带 trip（不再挂在 RouteMap 的段下标上）
    var trip = (s && s.trip) || (window.RouteMap && window.RouteMap.tripOf ? window.RouteMap.tripOf(i) : null);
    var opt = (trip && trip.option) || null;
    var timing = (trip && trip.timing) || null;
    var lines = [];

    // 拆出来的城际段：只写头尾站（有中转站就串成 头 → 中转 → 尾）与班次，
    // 两端接驳已经是独立卡片，不再重复"去车站 / 从车站"两行
    if (s && s.scope === "cross" && s.rideOnly) {
      var onlyFlight = s.mode === "flight";
      if (opt && opt.code && opt.depart) {
        var rideHead = opt.code + " " + opt.depart + "–" +
          (opt.arrive_next_day ? "次日 " : "") + (opt.arrive || "");
        if (opt.ride_minutes != null) rideHead += " · " + Math.round(opt.ride_minutes) + " 分钟";
        lines.push(rideHead);
      } else if (onlyFlight) {
        lines.push(opt && opt.ride_minutes != null
          ? "航班 · 飞行约 " + Math.round(opt.ride_minutes) + " 分钟（估算）"
          : "航班 · 飞行时长估算");
      } else {
        lines.push("高铁");
      }
      var stops = [];
      if (opt && opt.from_station) stops.push(opt.from_station);
      (s.via || []).forEach(function (v) { if (v) stops.push(String(v)); });
      if (opt && opt.to_station) stops.push(opt.to_station);
      if (stops.length) lines.push(stops.join(" → "));
      if (onlyFlight && timing && timing.check_in_minutes) {
        lines.push("起飞前 " + timing.check_in_minutes + " 分钟到机场");
      }
      return lines;
    }

    if (s && s.scope === "cross") {
      var flight = s.mode === "flight";
      var acc = trip && trip.access;
      var egr = trip && trip.egress;

      if (!trip) {
        // 班次还在路上，或者根本没取到（原因由状态条另说）。
        // 这里不写"正在取" —— 取失败时它会永远停在"正在"，比不说更糟。
        lines.push(flight ? "航班 + 两端接驳" : "高铁 + 两端接驳");
        lines.push("铁路/航路走向无可靠数据，按两点连线示意");
        return lines;
      }

      lines.push(legText(flight ? "去机场" : "去车站", acc, timing && timing.must_leave_by));

      if (opt && opt.code && opt.depart) {
        // 跨夜车要写"次日"：18:25–06:32 不加前缀会被读成当天清晨到
        var head = opt.code + " " + opt.depart + "–" +
          (opt.arrive_next_day ? "次日 " : "") + (opt.arrive || "");
        if (opt.ride_minutes != null) head += " · " + Math.round(opt.ride_minutes) + " 分钟";
        if (opt.from_station && opt.to_station) {
          head += " · " + opt.from_station + " → " + opt.to_station;
        }
        lines.push(head);
      } else if (opt && opt.from_station) {
        // 航班：没有真实班次，只报机场与提前量
        lines.push(opt.from_station + (opt.to_station ? " → " + opt.to_station : ""));
        if (timing && timing.check_in_minutes) {
          lines.push("起飞前 " + timing.check_in_minutes + " 分钟到机场");
        }
      } else {
        lines.push(flight ? "航班 · 两端接驳" : "高铁 · 两端接驳");
      }

      lines.push(legText(flight ? "从机场" : "从车站", egr));
      return lines;
    }

    if (s && s.km != null) lines.push(s.km + " km" + (s.approx ? " · 估算" : ""));
    if (s && s.mode === "transit") lines.push("换乘 " + s.transfer + " 次");
    if (s && s.leaveBy) lines.push(s.leaveBy + " 前出发");
    return lines.length ? lines : ["距离未知"];
  }

  /** 行数组 -> 卡片里的 DOM 片段：每行独立成块，不靠 `·` 硬挤成一行。 */
  function segMetaHtml(s, i) {
    return segMetaLines(s, i).map(function (line) {
      return '<span class="leg">' + esc(line) + "</span>";
    }).join("");
  }

  /** 班次到货：只改这一张卡片的文字，不重绘抽屉（重绘会丢滚动位置与选中态）。
   *
   *  meta 必须按**当前选中的方案**重算：否则用户选了方案 3（6.4 km），班次一到
   *  meta 就被写回方案 1 的 8.8 km —— 卡片内部自相矛盾。
   */
  function applyTrip(i, trip) {
    var seg = lastSegs[i] || {};
    // 跨城"门到门"复合段拿到了 legs：拆成 市内接驳 / 高铁 / 市内接驳 三段再渲染
    if (seg.scope === "cross" && !seg.rideOnly && trip && splitCrossSeg(seg, trip)) {
      if (!crossTrips[seg.artId]) crossTrips[seg.artId] = trip;
      if (S.tab === "route" && !stayFocus) { renderRouteLayer(); return; }
    }
    var card = document.querySelector('#route-overlay .seg-card[data-seg="' + i + '"]');
    if (!card) return;
    var view = segView(lastSegs[i] || {}, i);
    var metaEl = card.querySelector(".seg-meta");
    if (metaEl) metaEl.innerHTML = segMetaHtml(view, i);
    // 班次到货后卡片上可能才第一次有时间可写（首帧还没拿到 trip）：
    // 有时间行就替换，没有就插到 .seg-path 后面，与首帧渲染的位置一致。
    var timeHtml = segTimeHtml(view);
    var timeEl = card.querySelector(".seg-time");
    if (timeEl && timeHtml) timeEl.outerHTML = timeHtml;
    else if (timeEl) timeEl.remove();
    else if (timeHtml) {
      var pathEl = card.querySelector(".seg-path");
      if (pathEl) pathEl.insertAdjacentHTML("afterend", timeHtml);
    }
    // 赶不上的段标红：状态条只有一行，用户翻卡片时也必须看得出来
    if (trip && trip.timing && trip.timing.feasible === false) {
      card.classList.add("miss");
    }
  }

  /** 一段路线的说明横幅：只在"公交 + 没有产物几何"时出现。
   *
   *  两种原因必须分开说，否则用户永远分不清"系统坏了"还是"这是历史"：
   *  - ``geomMissing``：这一版**本该**有几何，但落库失败（数据过大 / 写库失败）→
   *    重排一次多半就好了；
   *  - 两者都没有：P8 之前的老产物，当时折线根本没进库 → 只能按今天的路况重排。
   *
   *  为什么非要说：地图这时画的是"现取"的另一份折线，可能是另一条线。不说清，
   *  用户只会看到"我点这一步，地图不动"，然后以为地图坏了。
   */
  function replanNote(s, i) {
    // 跨城展开出来的接驳段：几何来自同一次 /api/intercity，不是"老产物没存"，
    // 不该出现"当时没有保存地图轨迹"的横幅和重新规划按钮
    if (s.derived) return "";
    if (s.mode !== "transit" || s.geometryKey) return "";
    var why = s.geomMissing
      ? "这一版没能保存地图轨迹（数据可能过大），"
      : "这条路线生成于 " + shortDate(s.artAt) + "，当时没有保存地图轨迹；";
    return '<div class="seg-replan">' +
      '<span class="seg-replan-txt">' + esc(why) +
        "地图按最新路况现取，可能与上面的换乘不一致。</span>" +
      '<button type="button" class="seg-replan-btn" data-replan="' + i + '">重新规划</button>' +
      "</div>";
  }

  /** ``2026-12-11``。秒级时间戳（服务端 ``_now()`` 就是秒）。
   *
   *  取不到就给"某天"—— 宁可含糊，也不要显示 1970 或 NaN。
   */
  function shortDate(ts) {
    var t = Number(ts);
    if (!isFinite(t) || t <= 0) return "某天";
    var d = new Date(t * 1000);
    if (isNaN(d.getTime())) return "某天";
    var m = d.getMonth() + 1;
    var day = d.getDate();
    return d.getFullYear() + "-" + (m < 10 ? "0" + m : m) + "-" + (day < 10 ? "0" + day : day);
  }

  /** 「重新规划」：拿这张卡片上的**地名**重算一次，产出新一版。
   *
   *  为什么不用坐标：卡片写的是地名，用户认的也是地名；用坐标会绕过
   *  "这个名字现在指哪儿"的判断，还可能把"深圳湾公园"解析成一个门牌号。
   *
   *  成功后就 ``load`` —— 它会回到**最新一版**（``viewMid = ""``），新版卡片
   *  自带几何，横幅和按钮都不再出现。失败只提示，不动当前视图：
   *  用户还在看旧版，突然清空比失败本身更糟。
   */
  var replanBusy = false;

  function replanSeg(i) {
    var s = lastSegs[i];
    if (!s || !currentConv || replanBusy) return;
    replanBusy = true;
    var btn = document.querySelector(
      '#route-overlay .seg-card[data-seg="' + i + '"] .seg-replan-btn'
    );
    if (btn) {
      btn.disabled = true;
      btn.textContent = "重新规划中…";
    }
    api("/conversations/" + currentConv + "/replan", {
      method: "POST",
      body: {
        origin: s.from.name,
        destination: s.to.name,
        mode: s.mode,
        // 城市未知时的兜底：地名查不到城市，坐标不需要（腾讯 status=348）
        origin_point: q5(s.from.lat) + "," + q5(s.from.lng),
        destination_point: q5(s.to.lat) + "," + q5(s.to.lng)
      }
    })
      .then(function (res) {
        replanBusy = false;
        if (window.App) {
          window.App.toast(res && res.has_geometry ? "已重新规划，并切到最新一版" : "已重新规划，但这次仍没存下轨迹");
        }
        return load(currentConv);
      })
      .catch(function (e) {
        replanBusy = false;
        if (btn) {
          btn.disabled = false;
          btn.textContent = "重新规划";
        }
        if (window.App) {
          window.App.toast((e && e.message) || "重新规划失败，稍后再试");
        }
      });
  }


  function bindRouteOverlay() {
    // 事件委托到列表：``applyTrip`` 在班次到货时会重写卡片内部的 innerHTML，
    // 逐个节点绑定的话，重写一次之后点击就全失效了。列表本身只随整层重绘
    // 重建，和 bindRouteOverlay 同频，不必清理旧监听。
    var list = $("#route-overlay .seg-list");
    if (list) {
      list.addEventListener("click", function (ev) {
        // 「重新规划」：整张卡片的 click 是"展开/收起"，按钮不该触发它 ——
        // 而且重排之后这一版会被替换掉，展开状态也跟着没意义了。
        var replanBtn = ev.target.closest(".seg-replan-btn");
        if (replanBtn) {
          ev.stopPropagation();
          replanSeg(Number(replanBtn.dataset.replan));
          return;
        }
        // 方案 chip：只换这一段的高亮和地图上的线，**不重绘抽屉** ——
        // 重绘会丢滚动位置，用户手指还停在卡片上，卡片却跳回顶部
        var chip = ev.target.closest(".seg-opt");
        if (chip) {
          // 停在这里：外层卡片的 click 是"展开/收起"，chip 不该把它触发一遍
          ev.stopPropagation();
          var box = chip.closest(".seg-card");
          if (box) pickOption(box, chip);
          return;
        }
        // 明细里的某一步：框到那一步。同样要 stopPropagation ——
        // 否则外层卡片的"展开/收起"会跟着跑一遍，刚看到的地图又被收回整段
        var row = ev.target.closest(".seg-step");
        if (row) {
          ev.stopPropagation();
          focusStepIn(row);
          return;
        }
        var card = ev.target.closest(".seg-card");
        if (card) toggleSeg(Number(card.dataset.seg));
      });
      list.addEventListener("keydown", function (ev) {
        if (ev.key !== "Enter" && ev.key !== " ") return;
        // 步骤行是 li（不是 button），Enter/Space 不会自己派发 click
        var row = ev.target.closest(".seg-step");
        if (row) {
          ev.preventDefault();
          focusStepIn(row);
          return;
        }
        var card = ev.target.closest(".seg-card");
        // chip 是 <button>，Enter/Space 自己会派发 click，别在这里再处理一遍
        if (!card || ev.target !== card) return;
        ev.preventDefault();
        toggleSeg(Number(card.dataset.seg));
      });
    }
    // 位置卡片：点一条 = 选中它 + 地图跳到那个点并放大（和路线卡点分段同原理）
    $$("#route-overlay .point-item").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var i = Number(btn.dataset.point);
        $$("#route-overlay .point-item").forEach(function (b) {
          b.classList.toggle("on", b === btn);
        });
        if (window.RouteMap) window.RouteMap.focusPoint(i);
      });
    });
    // 每个方案组各有一个「查看全程」按钮：全绑上，任何一组点了都回到"全段同显"
    $$("#route-overlay .seg-all").forEach(function (btn) {
      btn.addEventListener("click", showAllSegs);
    });
    $$("#route-overlay [data-act]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (!window.RouteMap) return;
        if (btn.dataset.act === "all") window.RouteMap.fitAll();
        if (btn.dataset.act === "me") window.RouteMap.locate();
        if (btn.dataset.act === "pick") window.RouteMap.startPick();
      });
    });
    // 版本切换：按**次序**走，不按 no 加减 —— no 只是展示用的编号
    $$("#route-overlay [data-ver]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var cur = currentVersion();
        if (!cur) return;
        var idx = cur.index + Number(btn.dataset.ver);
        if (idx < 0 || idx >= routeVersions.length) return;
        showVersion(routeVersions[idx].message_id);
      });
    });
    bindSheetDrag();
  }

  /** 点一张卡：选中它 + 展开明细（**手风琴**，同时只开一张）。
   *
   *  抽屉只有 44% 屏高，允许同时展开多张的话，第二张一开第一张就被挤出可视区，
   *  用户还得回头找。再点同一张 = 收起，但**保持选中** —— 收起明细不该把地图
   *  上的高亮一起撤掉。
   */
  function toggleSeg(i) {
    var cards = $$("#route-overlay .seg-card");
    var target = null;
    cards.forEach(function (c) {
      if (Number(c.dataset.seg) === i) target = c;
      else setOpen(c, false);
    });
    if (!target) return;
    selectSeg(i);                     // 选中态 + 地图聚焦，和以前的行为一致
    // 没有明细的段（驾车 / 高铁）：点一下只是选中，不假装能展开
    if (!target.querySelector(".seg-detail")) return;
    var open = !target.classList.contains("open");
    setOpen(target, open);
    // 点最下面那张时，展开的内容会掉到抽屉可视区外 —— 等于没展开。
    // ``nearest`` 只滚最近的可滚容器（.seg-list），不会把整页带跑。
    if (open) target.scrollIntoView({ block: "nearest" });
  }

  /** 只改展开状态。``hidden`` 与 class 一起改：前者管可见性，后者管箭头朝向，
   *  只改一个就会出现"箭头转过去了、内容没出来"。 */
  function setOpen(card, open) {
    if (card.classList.contains("open") === open) return;
    card.classList.toggle("open", open);
    card.setAttribute("aria-expanded", open ? "true" : "false");
    var detail = card.querySelector(".seg-detail");
    if (detail) detail.hidden = !open;
  }

  /** 选方案 chip：换高亮 + 把卡片的里程/换乘/逐步骤一并换到那一套。
   *
   *  只换高亮不换明细，就是用户看到的那个问题：地图上的线变了、下面还是方案 1
   *  的走法（换乘站在科苑，图上却绕去深大）。不重绘抽屉 —— 重绘会丢滚动位置。
   */
  function pickOption(card, chip) {
    var i = Number(card.dataset.seg);
    var v = Number(chip.dataset.opt) || 0;
    var sibs = card.querySelectorAll(".seg-opt");
    for (var k = 0; k < sibs.length; k++) {
      var on = sibs[k] === chip;
      sibs[k].classList.toggle("on", on);
      sibs[k].setAttribute("aria-pressed", on ? "true" : "false");
    }
    // 先让这张卡进入选中态（其他段压淡），再切方案（把视野跟到这套上）
    if (!card.classList.contains("on")) selectSeg(i);
    syncOption(card, i, v);
    if (window.RouteMap) window.RouteMap.selectOption(i, v);
  }

  /** 把一张卡切到第 ``v`` 套方案：段头、里程/换乘、明细栏各换各的。
   *
   *  ``optBySeg`` 先记下，于是 ``segView`` 取到的就是新那套；``applyTrip``
   *  随后重写 meta 时也会用同一套数字，不会把用户选好的方案覆盖回方案 1。
   */
  function syncOption(card, i, v) {
    optBySeg[i] = v;
    var seg = lastSegs[i];
    if (!seg) return;
    var view = segView(seg, i);

    var head = card.querySelector(".seg-head");
    if (head) {
      // 箭头要保留：它是 DOM，不是文字
      head.innerHTML = segModeHtml(view, segMinsText(view)) +
        (head.querySelector(".seg-chev") ? '<i class="seg-chev" aria-hidden="true"></i>' : "");
    }
    var meta = card.querySelector(".seg-meta");
    if (meta) meta.innerHTML = segMetaHtml(view, i);

    // 抽屉摘要的公里数是**这一组**各段之和，换一套方案就得重算（否则卡片 6.4、
    // 摘要 8.8 两处打架）。多方案时每组一个头，data-gseg 记着这组包含哪几段。
    $$("#route-overlay .route-sum[data-gseg]").forEach(function (head) {
      var ids = String(head.dataset.gseg || "").split(",")
        .filter(function (x) { return x !== ""; })
        .map(Number);
      var group = ids.map(function (n) { return lastSegs[n]; })
        .filter(function (s) { return !!s; });
      var span = head.querySelector(".route-detail");
      if (span && group.length) span.textContent = sumText(group);
    });

    // 明细栏：只翻可见性。没有任何一栏匹配（老产物没 data-opt）时不动，
    // 免得把所有栏都隐藏掉、卡片变成空白
    var cols = card.querySelectorAll(".seg-detail .seg-steps[data-opt]");
    for (var k = 0; k < cols.length; k++) {
      cols[k].hidden = Number(cols[k].dataset.opt) !== v;
    }
  }

  /** 只改卡片的选中类，不动地图。步骤点击要"先亮卡片、再框那一步"：
   *  走 ``selectSeg`` 会先框整段、再框一步，视野连着跳两下。
   *  同时把所属方案组设为当前组（见 applyGroupMarks）：多方案时只有这一组是选中态。 */
  function markCardOn(i) {
    $$("#route-overlay .seg-card").forEach(function (x) {
      x.classList.toggle("on", Number(x.dataset.seg) === i);
    });
    var key = planGroupInfo(lastSegs).ofSeg[Number(i)];
    if (key != null) applyGroupMarks(key);
  }

  /** 撤掉步骤行的选中条。点段头「回到整段」时，那一步的高亮也该一起收。 */
  function clearStepMarks() {
    $$("#route-overlay .seg-step.on").forEach(function (el) {
      el.classList.remove("on");
    });
  }

  function selectSeg(i) {
    markCardOn(i);
    clearStepMarks();
    if (window.RouteMap) window.RouteMap.focusSegment(i);
  }

  /** 新渲染一批分段后确定当前方案组：能沿用就沿用（班次到货重绘时保持用户所选），
   *  否则默认选第一组。 */
  function initActivePlan(segs) {
    var info = planGroupInfo(segs);
    if (!info.keys.length) {
      activePlanKey = "";
      applyGroupMarks("");
      return;
    }
    if (info.keys.indexOf(activePlanKey) < 0) activePlanKey = info.keys[0];
    applyGroupMarks(activePlanKey);
  }

  /** 把「当前选中的方案组」同步到抽屉：组头高亮、非当前组的卡片压淡。
   *  多套方案（高铁/航班、两套游览路线、多个高铁方案）同时只让一套处于选中态。 */
  function applyGroupMarks(key) {
    activePlanKey = key || "";
    var info = planGroupInfo(lastSegs);
    $$("#route-overlay .route-sum[data-gkey]").forEach(function (h) {
      h.classList.toggle("is-on", !!key && h.dataset.gkey === key);
    });
    $$("#route-overlay .seg-card").forEach(function (card) {
      var k = info.ofSeg[Number(card.dataset.seg)];
      var off = !!key && info.multi && k != null && k !== key;
      card.classList.toggle("off", off);
    });
  }

  /** 一组方案的「查看全程」：只让这一组全部段同时显示，其他方案退到背景。
   *
   *  地图 ``st.active=-1`` + 该组为当前方案组；视野只框这一组（不把别的方案
   *  一起框进来，否则两套路线缩在一屏里谁也看不清）。 */
  function showAllSegs(ev) {
    var btn = ev && ev.currentTarget && ev.currentTarget.closest
      ? ev.currentTarget
      : (ev && ev.target && ev.target.closest ? ev.target.closest(".seg-all") : null);
    var head = btn && btn.closest ? btn.closest(".route-sum") : null;
    var key = (head && head.dataset && head.dataset.gkey) || activePlanKey || "";
    $$("#route-overlay .seg-card").forEach(function (c) {
      setOpen(c, false);
      c.classList.remove("on");
    });
    clearStepMarks();
    applyGroupMarks(key);
    if (window.RouteMap) window.RouteMap.showAll(key);
  }

  /** 点明细里的某一步：卡片进入选中态 + 地图框到那一步。
   *
   *  高亮只在**真的框过去**之后才加：这一步没有可用几何（腿被清洗丢了、
   *  老产物缺 points）时显示成选中，等于告诉用户"正在看这一步"，
   *  而他看的还是上一段的视野 —— 比没反应更让人困惑。
   */
  function focusStepIn(row) {
    var card = row.closest(".seg-card");
    if (!card) return;
    var i = Number(card.dataset.seg);
    // 明细按方案分栏（data-opt）；只有一套方案时没有这个属性，用当前方案
    var col = row.closest(".seg-steps[data-opt]");
    var v = col ? Number(col.dataset.opt) : optOf(i);
    var k = Number(row.dataset.step);

    markCardOn(i);
    clearStepMarks();
    if (!window.RouteMap) return;
    if (window.RouteMap.focusStep(i, v, k)) row.classList.add("on");
  }

  /** 状态条：主槽显示**级别最高**的那一条，其余收进 `+N`，点开看全部。
   *
   *  之前是 `el.textContent = text` 直接覆盖，只有一个槽 —— 一次加载里
   *  "某段路只能画直线"会被几十毫秒后回来的"未拿到精确定位，已显示深圳"
   *  冲掉，用户永远看不到真正的原因，排查也会被带偏。 */
  function routeStatus(st) {
    if (!st) return;
    // 地图上点线 -> 高亮对应卡片
    if (st.level === "pick") { selectSeg(Number(st.text)); return; }

    var el = $("#route-status");
    var offline = $("#map-offline");
    // 地图不可用（断网 / 额度用完）：不再弹深色错误条，改成卡通插画 + 小字
    if (st.level === "offline") {
      if (offline) offline.hidden = false;
      if (el) { el.hidden = true; el.innerHTML = ""; }
      return;
    }
    if (offline) offline.hidden = true;
    if (!el) return;

    var text = st.text || "";
    el.hidden = !text;
    el.className = "route-status" + (st.level ? " " + st.level : "");
    el.innerHTML = "";
    if (!text) return;

    var row = document.createElement("div");
    row.className = "route-status-row";

    var span = document.createElement("span");
    span.className = "route-status-text";
    span.textContent = text;
    row.appendChild(span);

    var list = document.createElement("ul");
    list.className = "route-status-list";
    list.hidden = true;

    if (st.more > 0) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.className = "route-status-more";
      btn.textContent = "+" + st.more;
      btn.title = "查看本轮全部 " + (st.all ? st.all.length : st.more + 1) + " 条提示";
      btn.setAttribute("aria-expanded", "false");
      btn.addEventListener("click", function () {
        list.hidden = !list.hidden;
        btn.setAttribute("aria-expanded", list.hidden ? "false" : "true");
      });
      row.appendChild(btn);
    }
    el.appendChild(row);

    (st.all || []).forEach(function (m) {
      var item = document.createElement("li");
      item.className = m.level || "";
      item.textContent = m.text;
      list.appendChild(item);
    });
    el.appendChild(list);
  }

  /**
   * 底部抽屉：**拖到哪儿停哪儿**，靠近三档吸附点才自动归位。
   *
   * 四个细节，都是实测踩出来的：
   *
   * 1. `pointerdown` 必须 `stopPropagation` + `preventDefault`，否则会连着拖动
   *    下面的地图（触摸端还会把页面一起滚）；
   * 2. 抓手不只是那根 4px 的小横条 —— 20px 的把手实测很难一次抓住，摘要那一行
   *    也一起当拖拽区；
   * 3. 松手后只改"视野留白"（`setBottomInset`），不调 `map.resize()` ——
   *    容器尺寸没变，resize 只会让底图抖一下；
   * 4. 滚轮必须**在这里吃掉**。底栏是地图上的一块浮层，滚轮一旦冒泡出去，
   *    腾讯地图就把当成了"在地图上滚" → 一路放大地图（用户原话：
   *    "鼠标放这个底栏上滚轮，地图在变大"）。`seg-list` 自己的滚动仍然照常，
   *    因为那是这张浮层内部的滚动，不会冒到地图上。
   */
  var SNAP_PEEK = 96;
  var SNAP_MAGNET = 28;   // 离吸附点 28px 以内就归位，超出则保留用户拖的高度

  function snapTargets(hostH) {
    return {
      peek: SNAP_PEEK,
      half: Math.round(hostH * 0.44),
      full: Math.round(hostH * 0.82)
    };
  }

  function bindSheetDrag() {
    var sheet = $("#route-sheet");
    if (!sheet || sheet._dragBound) return;
    sheet._dragBound = true;

    // 滚轮隔离：不管指针在卡片上还是空白处，都不让事件跑到地图那一层。
    // passive 让浏览器不因为"可能 preventDefault"而等主线程。
    sheet.addEventListener("wheel", function (e) { e.stopPropagation(); }, { passive: true });

    // 拖拽区：顶部把手 + 版本条（摘要/组头都进了可滚动的 .seg-list，不能再当把手，
    // 否则按住组头想拖抽屉会与列表滚动打架）。两处都试，哪个存在绑哪个。
    var handles = [sheet.querySelector(".grab"), sheet.querySelector(".ver-bar")]
      .filter(Boolean);
    if (!handles.length) return;

    var startY = 0, startH = 0, hostH = 0, dragging = false;

    function onMove(e) {
      if (!dragging || !hostH) return;
      var dy = startY - e.clientY;              // 往上拖 = 变高
      var next = Math.min(Math.max(startH + dy, SNAP_PEEK), Math.round(hostH * 0.92));
      sheet.style.height = next + "px";
    }

    function onUp() {
      if (!dragging) return;
      dragging = false;
      document.removeEventListener("pointermove", onMove, true);
      document.removeEventListener("pointerup", onUp, true);
      document.removeEventListener("pointercancel", onUp, true);
      sheet.classList.remove("dragging");

      var h = sheet.getBoundingClientRect().height;
      var t = snapTargets(hostH);
      var snap = "free";
      var best = SNAP_MAGNET;
      Object.keys(t).forEach(function (name) {
        var d = Math.abs(h - t[name]);
        if (d <= best) { best = d; snap = name; }
      });

      if (snap === "free") {
        // 保住用户拖出来的高度：内联 height 留着，data-snap 只用于"peek 时要藏列表"
        sheet.dataset.snap = h <= SNAP_PEEK + 4 ? "peek" : "free";
      } else {
        sheet.style.height = "";
        sheet.dataset.snap = snap;
      }

      requestAnimationFrame(function () {
        if (window.RouteMap) window.RouteMap.setBottomInset(sheet.offsetHeight);
      });
    }

    handles.forEach(function (handle) {
      handle.addEventListener("pointerdown", function (e) {
        if (e.button != null && e.button !== 0) return;   // 只认左键，右键菜单不拖
        // 摘要行里的「查看全程」是按钮：按下不该启动抽屉拖拽（否则 click 被吞）
        if (e.target.closest("button")) return;
        e.preventDefault();
        e.stopPropagation();
        dragging = true;
        startY = e.clientY;
        startH = sheet.getBoundingClientRect().height;
        hostH = (sheet.parentNode && sheet.parentNode.clientHeight) || 0;
        sheet.classList.add("dragging");
        // 指针捕获挂在 sheet 上：从把手拖到地图区域也不会被地图抢走事件
        try { sheet.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
        document.addEventListener("pointermove", onMove, true);
        document.addEventListener("pointerup", onUp, true);
        document.addEventListener("pointercancel", onUp, true);
      });
    });
  }

  // ------------------------------------------------------------ 图片

  function photoItems() {
    var out = [];
    var seen = {};
    var arts = Array.isArray(loaded.photos) ? loaded.photos : [];
    arts.forEach(function (art) {
      var arr = (art && art.payload && art.payload.photos) || [];
      arr.forEach(function (p) {
        var url = p && p.url;
        // 只认本站图片：origin 是别人图床的地址，有防盗链也会过期（契约口径）
        if (!url || url.indexOf("/assets/") !== 0 || seen[url]) return;
        seen[url] = true;
        out.push(p);
      });
    });
    return out;
  }

  function renderPhotos() {
    var items = photoItems();
    if (!items.length) {
      return empty("这一段对话还没有配图。问一句「深圳湾公园图片」试试。");
    }
    var cards = items
      .map(function (p) {
        var cap = p.caption || p.name || "景点图片";
        var title = p.parent ? p.parent + " · " + (p.name || cap) : cap;
        return (
          "<figure><img src=\"" + esc(p.url) + "\" alt=\"" + esc(title) +
          "\" loading=\"lazy\" referrerpolicy=\"no-referrer\">" +
          "<figcaption>" + esc(title) + "</figcaption></figure>"
        );
      })
      .join("");
    return '<div class="photo-grid">' + cards + "</div>";
  }

  // ------------------------------------------------------------ 预算

  /** 预算页顶部的版本条：只有一版时不出现，样式与流程/住宿页一致。 */
  function budgetVerBarHtml() {
    var total = budgetVersions.length;
    if (total < 2) return "";
    var cur = currentBudgetVersion();
    var no = cur ? cur.no : 1;
    return '<div class="ver-bar flow-ver budget-ver">' +
      '<button type="button" data-budget-ver="-1" aria-label="上一版"' +
      (no <= 1 ? " disabled" : "") + ">&#8249;</button>" +
      "<span>第 " + no + " 版 / 共 " + total + " 版</span>" +
      '<button type="button" data-budget-ver="1" aria-label="下一版"' +
      (no >= total ? " disabled" : "") + ">&#8250;</button>" +
      "</div>";
  }

  function renderBudget() {
    var bar = budgetVerBarHtml();
    var art = loaded.budget;
    if (!art || !art.payload) {
      return bar + empty("这一段对话还没有预算。问一句「两个人三天大概花多少」，这里会给出分项。");
    }
    var p = art.payload;
    var bd = p.breakdown || {};
    var total = p.total || 0;
    var keys = Object.keys(bd);
    if (!keys.length) return bar + empty("预算结果里没有分项。");
    var adjustments = Array.isArray(p.adjustments) ? p.adjustments.filter(function (a) {
      return a && typeof a === "object";
    }) : [];
    var adjByKey = {};
    adjustments.forEach(function (a) { if (a.key) adjByKey[a.key] = a; });

    var html = [bar, '<div style="font-size:13px;color:var(--muted);margin-bottom:10px">' +
      esc(p.destination || "") + " · " + (p.days || 0) + " 天 · " + (p.travelers || 1) + " 人</div>"];

    keys.forEach(function (k) {
      var v = bd[k] || 0;
      var pct = total ? Math.max(2, Math.round((v / total) * 100)) : 0;
      var adj = adjByKey[k];
      html.push(
        '<div class="bud-row' + (adj ? " adjusted" : "") + '"><span class="n">' + esc(BUD_LABEL[k] || k) +
        (adj ? '<i class="bud-tag">按建议</i>' : "") + "</span>" +
        '<span class="bar"><i style="width:' + pct + '%"></i></span>' +
        '<span class="v">￥' + v + "</span></div>"
      );
    });

    html.push('<div class="bud-total">合计 ￥' + total +
      (p.per_person ? ' <span style="font-weight:400;font-size:12px;color:var(--muted)">（人均 ￥' + p.per_person + "）</span>" : "") +
      "</div>");
    if (adjustments.length) {
      html.push('<ul class="bud-adj">');
      adjustments.forEach(function (a) {
        var label = BUD_LABEL[a.key] || a.label || a.key || "";
        var from = Number(a.from) || 0;
        var to = Number(a.to) || 0;
        html.push('<li><b>' + esc(String(label)) + "</b> " +
          (a.basis ? esc(String(a.basis)) : "") +
          '<span class="bud-adj-diff">原估算 ￥' + from + " → ￥" + to + "</span></li>");
      });
      html.push("</ul>");
      html.push('<div class="bud-note">已按本轮第一条建议酒店/班次更新住宿、往返交通；其余项目为估算值，实际以预订页面为准。</div>');
    } else {
      html.push('<div class="bud-note">这是估算值，不是实时报价；实际以预订页面为准。</div>');
    }
    return html.join("");
  }

  function bindBudget() {
    $$(".budget-ver [data-budget-ver]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var cur = currentBudgetVersion();
        if (!cur) return;
        var idx = cur.index + Number(btn.dataset.budgetVer);
        if (idx < 0 || idx >= budgetVersions.length) return;
        showBudgetVersion(budgetVersions[idx].message_id);
      });
    });
  }

  // ------------------------------------------------------------ 流程（垂直时间线）

  /* 每一天的展开状态：{ "1": true }。每天独立开合、互不影响，不设「选中天」。 */
  var flowOpen = {};

  var PACE_CN = { relaxed: "轻松", balanced: "适中", intensive: "紧凑" };

  /** 一天的天气短句：「小雨 7~14℃ · 降水 80%」。缺哪个字段就略过哪个，不补默认值。 */
  function flowWeatherText(w) {
    if (!w) return "";
    var bits = [];
    var name = String(w.weather || "").trim();
    if (name) bits.push(name);
    var lo = w.temp_min;
    var hi = w.temp_max;
    if (lo != null && hi != null) bits.push(lo + "~" + hi + "℃");
    else if (hi != null) bits.push("最高 " + hi + "℃");
    else if (lo != null) bits.push("最低 " + lo + "℃");
    if (w.precip_prob != null) bits.push("降水 " + w.precip_prob + "%");
    return bits.join(" ");
  }

  /** 单个时段的天气短句：「小雨 16℃ · 降水 70%」。缺哪个字段就略过哪个。 */
  function flowSlotWeatherText(sw) {
    if (!sw || typeof sw !== "object") return "";
    var bits = [];
    var head = String(sw.weather || "").trim();
    if (sw.temp != null) head = head ? head + " " + sw.temp + "℃" : sw.temp + "℃";
    if (head) bits.push(head);
    if (sw.precip_prob != null) bits.push("降水 " + sw.precip_prob + "%");
    return bits.join(" · ");
  }

  /* 天气建议：不管晴雨冷热都要给一句可执行的话（规则与后端 weather_advice 同一口径；
     新产物自带 advice，这里只给老产物兜底）。 */
  var FLOW_SEVERE_WX = /台风|飓风|龙卷|暴雨|暴雪|冰雹|雷暴|沙尘暴/;

  function flowWxNum(v) {
    if (v == null || v === "") return NaN;
    var n = Number(v);
    return isFinite(n) ? n : NaN;
  }

  function flowWeatherSevere(w) {
    return !!w && FLOW_SEVERE_WX.test(String(w.weather || ""));
  }

  function flowWeatherWet(w) {
    if (!w) return false;
    var weather = String(w.weather || "");
    var precip = flowWxNum(w.precip_prob);
    return w.wet === true || /雨|雪/.test(weather) || (isFinite(precip) && precip >= 50);
  }

  function flowWeatherAdvice(w) {
    if (!w) return "";
    if (typeof w.advice === "string" && w.advice.trim()) return w.advice.trim();
    var weather = String(w.weather || "");
    if (FLOW_SEVERE_WX.test(weather)) {
      return "天气恶劣，不建议出行；如非必要请改期，并留意当地气象预警。";
    }
    var hi = flowWxNum(w.temp_max), lo = flowWxNum(w.temp_min);
    var bits = [];
    if (flowWeatherWet(w)) bits.push("有降水，记得带伞，户外景点尽量安排在雨小时段或室内");
    if (isFinite(hi) && hi >= 35) bits.push("气温较高，建议午后安排室内活动并注意防暑补水");
    else if (isFinite(hi) && hi >= 31) bits.push("午后偏热，避免长时间户外并注意补水");
    if (isFinite(lo) && lo <= 0) bits.push("气温较低，注意防寒保暖");
    else if (isFinite(lo) && lo <= 8) bits.push("早晚偏凉，注意添衣");
    if (!bits.length) return "天气适宜，适合户外游玩。";
    return bits.join("；") + "。";
  }

  /** 流程页模型：逐日安排 + 逐日/分时段天气（来自工具产物 weather，缺了就不显示，不编天气）
   *  + 交通约束（transport）。 */
  function flowModel() {
    var p = itineraryData();
    if (!p) return null;
    var rows = Array.isArray(p.weather) ? p.weather : [];
    var days = [];
    p.itinerary.forEach(function (day, idx) {
      var nodes = [];
      var slots = day.slots || {};
      ["morning", "afternoon", "evening"].forEach(function (k) {
        (slots[k] || []).forEach(function (name) {
          nodes.push({ name: name, slot: SLOT_LABEL[k], key: k });
        });
      });
      if (!nodes.length) return;
      // 逐日天气与行程第 N 天一一对应（weather[0] = 第 1 天）
      var w = rows[idx] || null;
      var cuts = [];
      if (day.cuts && typeof day.cuts === "object") {
        ["morning", "afternoon", "evening"].forEach(function (k) {
          if (day.cuts[k]) cuts.push(String(day.cuts[k]));
        });
        Object.keys(day.cuts).forEach(function (k) {
          if (["morning", "afternoon", "evening"].indexOf(k) < 0 && day.cuts[k]) {
            cuts.push(String(day.cuts[k]));
          }
        });
      }
      days.push({ day: day.day, theme: day.theme, nodes: nodes, weather: w, cuts: cuts });
    });
    if (!days.length) return null;
    var rainy = 0;
    days.forEach(function (d) { if (d.weather && d.weather.wet) rainy += 1; });
    return {
      days: days,
      destination: String(p.destination || ""),
      pace: PACE_CN[p.pace] || "",
      interests: Array.isArray(p.interests) ? p.interests : [],
      transport: p.transport && typeof p.transport === "object" ? p.transport : null,
      // 出发地城市与其天气（跨城行程用；来自 plan_itinerary(origin_city, origin_weather)）
      origin: p.origin && typeof p.origin === "object" ? {
        city: String(p.origin.city || ""),
        weather: Array.isArray(p.origin.weather) ? p.origin.weather : [],
      } : null,
      weather: rows,
      rainy: rainy
    };
  }

  /** 跨城行程栏（「出发到达目的地」）：只读同一回复里 plan_intercity 的产物。
   *  不按天分；只取整段起点站 / 终点站（中转站不进这一栏），日期 + 时段写成「12月30日上午」。 */
  function flowTrips() {
    var art = loaded.itinerary;
    var mid = art && art.message_id != null ? String(art.message_id) : "";
    var arts = Array.isArray(loaded.routes) ? loaded.routes : [];
    var out = [], seen = {};
    arts.forEach(function (a, idx) {
      var p = a && a.payload;
      if (!p) return;
      if (mid && a.message_id != null && String(a.message_id) !== mid) return;
      var mode = MODE_ALIAS[String(p.mode || "").trim().toLowerCase()] || "driving";
      var isCross = p.distance_kind === "straight_line" || mode === "rail" || mode === "flight";
      if (!isCross) return;
      var opt = p.option || {};
      var fromStation = String(opt.from_station || "").trim();
      var toStation = String(opt.to_station || "").trim();
      if (!fromStation || !toStation) return;
      var sig = [mode, p.date || "", opt.depart || "", opt.arrive || "",
        opt.code || "", fromStation, toStation].join("|");
      if (seen[sig]) return;
      seen[sig] = true;
      out.push({
        key: String(a.id || ("t" + idx)),
        mode: mode,
        code: String(opt.code || "").trim(),
        date: String(p.date || ""),
        depart: String(opt.depart || "").trim(),
        arrive: String(opt.arrive || "").trim(),
        arriveNextDay: opt.arrive_next_day === true,
        fromStation: fromStation,
        toStation: toStation,
        fromCity: String((p.from && p.from.city) || ""),
        toCity: String((p.to && p.to.city) || ""),
      });
    });
    out.sort(function (x, y) {
      var kx = (x.date || "") + " " + (x.depart || "");
      var ky = (y.date || "") + " " + (y.depart || "");
      return kx < ky ? -1 : kx > ky ? 1 : 0;
    });
    return out;
  }

  /** 跨城时段标签：具体哪天的上午 / 下午 / 晚上，例如「12月30日上午」。 */
  function flowTripSlotLabel(date, time) {
    var m = /^(\d{4})-(\d{1,2})-(\d{1,2})/.exec(String(date || ""));
    var dayPart = m ? Number(m[2]) + "月" + Number(m[3]) + "日" : "";
    var h = parseInt(String(time || "").split(":")[0], 10);
    var slot = isFinite(h) ? (h < 12 ? "上午" : h < 18 ? "下午" : "晚上") : "";
    return dayPart + slot;
  }

  /** 按日期取当天天气行；无日期时只有一行才敢用（不拿别的日期顶替）。 */
  function flowWeatherOn(rows, date) {
    if (!Array.isArray(rows) || !rows.length) return null;
    var d = String(date || "");
    if (!d) return rows.length === 1 ? rows[0] : null;
    for (var i = 0; i < rows.length; i++) {
      if (rows[i] && String(rows[i].date || "") === d) return rows[i];
    }
    return null;
  }

  function flowTripsHtml(plan) {
    var trips = flowTrips();
    if (!trips.length) return "";
    var origin = plan && plan.origin ? plan.origin : null;
    var html = [
      '<section class="flow-trips">',
      '<div class="flow-trips-head"><b class="flow-trips-title">出发到达目的地</b>',
      '<span class="flow-trips-sub">跨城交通 · 起点站与终点站</span></div>',
    ];
    trips.forEach(function (t) {
      var slotLabel = flowTripSlotLabel(t.date, t.depart);
      var ow = flowWeatherOn(origin && origin.weather, t.date);
      var dw = flowWeatherOn(plan && plan.weather, t.date);
      var fromCity = String((origin && origin.city) || t.fromCity || "").trim();
      var toCity = String((plan && plan.destination) || t.toCity || "").trim();
      var severe = flowWeatherSevere(ow) || flowWeatherSevere(dw);
      html.push('<div class="flow-trip' + (severe ? " danger" : "") + '" data-trip="' + esc(t.key) + '">');
      html.push(
        '<div class="flow-trip-main">',
        (slotLabel ? '<span class="flow-trip-slot">' + esc(slotLabel) + "</span>" : ""),
        '<span class="flow-trip-route">' + esc(t.fromStation) +
          '<span class="flow-trip-arrow" aria-hidden="true">→</span>' +
          esc(t.toStation) + "</span>",
        "</div>"
      );
      var meta = [];
      if (t.code) meta.push('<span class="flow-trip-code">' + esc(t.code) + "</span>");
      if (t.depart || t.arrive) {
        var when = "";
        if (t.depart) when += esc(t.depart) + " 开";
        if (t.arrive) {
          when += (when ? " → " : "") + (t.arriveNextDay ? "次日 " : "") + esc(t.arrive) + " 到";
        }
        meta.push('<span class="flow-trip-time">' + when + "</span>");
      }
      if (meta.length) html.push('<div class="flow-trip-meta">' + meta.join("") + "</div>");
      var wx = [];
      if (ow || fromCity) {
        wx.push('<span class="flow-trip-wx' + (flowWeatherWet(ow) ? " wet" : "") + '">出发地 ' +
          esc(fromCity || "出发城市") + (ow ? " · " + esc(flowWeatherText(ow)) : " · 天气未查") +
          "</span>");
      }
      if (dw || toCity) {
        wx.push('<span class="flow-trip-wx' + (flowWeatherWet(dw) ? " wet" : "") + '">目的地 ' +
          esc(toCity || "目的城市") + (dw ? " · " + esc(flowWeatherText(dw)) : " · 天气未查") +
          "</span>");
      }
      if (wx.length) html.push('<div class="flow-trip-wxs">' + wx.join("") + "</div>");
      if (ow || dw) {
        var advice = severe
          ? "出发地或目的地天气恶劣，不建议出行；如非必要请改期，并留意当地气象预警。"
          : flowWeatherAdvice(dw || ow);
        if (advice) {
          html.push('<div class="flow-trip-advice' + (severe ? " danger" : "") + '">' +
            esc(advice) + "</div>");
        }
      }
      html.push("</div>");
    });
    html.push("</section>");
    return html.join("");
  }

  /** 流程页顶部的版本条：只有一版时不出现，样式与路线抽屉的版本条一致。 */
  function planVerBarHtml() {
    var total = planVersions.length;
    if (total < 2) return "";
    var cur = currentPlanVersion();
    var no = cur ? cur.no : 1;
    return '<div class="ver-bar flow-ver">' +
      '<button type="button" data-plan-ver="-1" aria-label="上一版"' +
      (no <= 1 ? " disabled" : "") + ">&#8249;</button>" +
      "<span>第 " + no + " 版 / 共 " + total + " 版</span>" +
      '<button type="button" data-plan-ver="1" aria-label="下一版"' +
      (no >= total ? " disabled" : "") + ">&#8250;</button>" +
      "</div>";
  }

  function renderFlow() {
    var plan = flowModel();
    var bar = planVerBarHtml();
    if (!plan) return bar + empty("这一段对话还没有行程。排好后这里会画出每天的参观顺序。");

    var html = [bar];

    // 概览卡：目的地 / 天数 / 节奏 / 交通时刻 / 有雨天数 / 兴趣方向
    var chips = [];
    if (plan.transport && plan.transport.arrive_time) {
      chips.push("首日 " + plan.transport.arrive_time + " 抵达");
    }
    if (plan.transport && plan.transport.depart_time) {
      chips.push("末日 " + plan.transport.depart_time + " 返程");
    }
    if (plan.rainy) chips.push(plan.rainy + " 天有雨");
    var headTitle = (plan.destination ? esc(plan.destination) + " · " : "") +
      plan.days.length + " 天行程";
    html.push(
      '<div class="flow-overview">',
      '<div class="flow-ov-head"><b class="flow-ov-title">' + headTitle + "</b>" +
        (plan.pace ? '<span class="flow-ov-pace">节奏 ' + esc(plan.pace) + "</span>" : "") +
        "</div>"
    );
    if (chips.length) {
      html.push('<div class="flow-ov-chips">' + chips.map(function (c) {
        return '<span class="flow-ov-chip">' + esc(c) + "</span>";
      }).join("") + "</div>");
    }
    if (plan.interests.length) {
      html.push('<div class="flow-ov-sub">兴趣方向：' + esc(plan.interests.join(" · ")) + "</div>");
    }
    html.push("</div>");

    // 跨城行程：出发到达目的地（不按天分，起点站/终点站 + 两城天气）
    html.push(flowTripsHtml(plan));

    html.push('<div class="flow-list">');
    plan.days.forEach(function (d) {
      var open = !!flowOpen[String(d.day)];
      var w = d.weather;
      var wText = flowWeatherText(w);
      var metaBits = [];
      var dateBits = [];
      if (w && w.date) dateBits.push(String(w.date).slice(5));
      if (w && w.weekday) dateBits.push(w.weekday);
      if (dateBits.length) metaBits.push(dateBits.join(" "));
      metaBits.push(d.nodes.length + " 个地点");
      html.push(
        '<section class="flow-day' + (open ? " open" : "") + '" data-day="' + esc(String(d.day)) + '">',
        '<button class="flow-day-head" type="button" aria-expanded="' + (open ? "true" : "false") + '">',
        '<span class="flow-day-no">第 ' + esc(String(d.day)) + " 天</span>",
        '<span class="flow-day-main">',
        (d.theme ? '<span class="flow-day-theme">' + esc(d.theme) + "</span>" : ""),
        '<span class="flow-day-meta">',
        '<span class="flow-day-when">' + esc(metaBits.join(" · ")) + "</span>",
        "</span>",
        "</span>",
        '<span class="flow-day-chev" aria-hidden="true">' +
          '<svg width="14" height="14" viewBox="0 0 14 14"><path d="M3 5.5 7 9.5l4-4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>' +
          "</span>",
        "</button>",
        '<div class="flow-day-body"><div class="flow-day-inner">'
      );
      // 当天的天气与建议全部放「天气预报」这一栏（不管晴雨冷热都有建议）
      if (wText) {
        var advice = flowWeatherAdvice(w);
        html.push(
          '<div class="flow-weather-note' + (w && w.wet ? " wet" : "") +
          (flowWeatherSevere(w) ? " danger" : "") + '">' +
          "天气预报：" + esc(wText) + (advice ? "。" + esc(advice) : "") +
          "</div>"
        );
      }
      // 因为交通时刻被撤掉的时段：说清为什么，别让用户以为漏排了
      d.cuts.forEach(function (c) {
        html.push('<div class="flow-cut">' + esc(c) + "</div>");
      });
      html.push('<ol class="flow-stops">');
      // 每个地点都带一个天气小框：优先用该时段天气（slots），缺了退回当天天气（标「全天」），
      // 两者都没有（超出预报期）就不显示，绝不编天气。
      d.nodes.forEach(function (n, k) {
        var free = /^(自由安排|机动)/.test(n.name);
        var slotW = w && w.slots && typeof w.slots === "object" ? (w.slots[n.key] || null) : null;
        var wxW = slotW || w;
        var wxText = slotW ? flowSlotWeatherText(slotW)
          : (w ? flowWeatherText(w) : "");
        if (!slotW && wxText) wxText = "全天 " + wxText;
        html.push(
          '<li class="flow-stop' + (free ? " is-free" : "") + '" data-slot="' + esc(n.key) + '">',
          '<span class="flow-stop-rail" aria-hidden="true"><i class="flow-stop-dot"></i></span>',
          '<span class="flow-stop-card">',
          '<span class="flow-stop-idx">' + (k + 1) + "</span>",
          '<span class="flow-stop-main">',
          '<span class="flow-stop-line">',
          '<span class="flow-stop-slot">' + esc(n.slot) + "</span>",
          '<span class="flow-stop-name">' + esc(n.name) + "</span>",
          "</span>",
          (wxText ? '<span class="flow-stop-wx' + (flowWeatherWet(wxW) ? " wet" : "") + '">' +
            esc(wxText) + "</span>" : ""),
          "</span>",
          "</span>",
        );
      });
      html.push("</ol></div></div></section>");
    });
    html.push("</div>");
    html.push('<div class="flow-hint">点击某一天展开当天安排，每天可单独展开或收起。</div>');
    return html.join("");
  }

  function bindFlow() {
    /* 行程版本切换：按次序走，不按 no 加减（与路线版本条同一口径）。 */
    $$(".flow-ver [data-plan-ver]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var cur = currentPlanVersion();
        if (!cur) return;
        var idx = cur.index + Number(btn.dataset.planVer);
        if (idx < 0 || idx >= planVersions.length) return;
        showPlanVersion(planVersions[idx].message_id);
      });
    });
    /* 每天各自独立开合：不互斥、不设选中态。 */
    $$(".flow-day-head").forEach(function (head) {
      head.addEventListener("click", function () {
        var day = head.closest ? head.closest(".flow-day") : head.parentNode;
        if (!day) return;
        var isOpen = day.classList.toggle("open");
        head.setAttribute("aria-expanded", isOpen ? "true" : "false");
        var key = day.dataset ? day.dataset.day : day.getAttribute("data-day");
        if (isOpen) flowOpen[key] = true;
        else delete flowOpen[key];
      });
    });
  }

  // ------------------------------------------------------------ 住宿表格

  function fmtStayDistance(v) {
    var n = Number(v);
    if (!isFinite(n)) return "—";
    if (n < 1000) return Math.round(n) + " 米";
    return (n / 1000).toFixed(1) + " 公里";
  }

  /** 当前这一版里信息最全的住宿产物：同一轮先搜索再报价时，优先取报价那条。 */
  function currentStayArt() {
    var arts = Array.isArray(loaded.lodgings) ? loaded.lodgings : [];
    for (var i = arts.length - 1; i >= 0; i--) {
      var p = arts[i] && arts[i].payload;
      if (p && (p.table_stage === "quoted" || "matched_count" in p)) return arts[i];
    }
    for (var k = arts.length - 1; k >= 0; k--) {
      var q = arts[k] && arts[k].payload;
      if (q && Array.isArray(q.results) && q.results.length) return arts[k];
    }
    return null;
  }

  function stayVerBarHtml() {
    var total = stayVersions.length;
    if (total < 2) return "";
    var cur = currentStayVersion();
    var no = cur ? cur.no : 1;
    return '<div class="ver-bar flow-ver stay-ver">' +
      '<button type="button" data-stay-ver="-1" aria-label="上一版"' +
      (no <= 1 ? " disabled" : "") + ">&#8249;</button>" +
      "<span>第 " + no + " 版 / 共 " + total + " 版</span>" +
      '<button type="button" data-stay-ver="1" aria-label="下一版"' +
      (no >= total ? " disabled" : "") + ">&#8250;</button>" +
      "</div>";
  }

  function stayPriceCell(row) {
    var q = row.quote || null;
    var ref = row.reference_price || null;
    var info = q || ref;
    if (!info || !(info.price_per_night_cny || info.total_price_cny)) {
      return '<span class="stay-none">未找到</span>';
    }
    var nightly = info.price_per_night_cny;
    var total = info.total_price_cny;
    var html = '<div class="stay-price"><b>￥' + esc(nightly || total) + "</b>" +
      (nightly ? '<span class="stay-price-unit">/晚</span>' : "") +
      (nightly && total ? '<div class="stay-price-sub">全程 ￥' + esc(total) + "</div>" : "") +
      "</div>";
    if (ref) {
      html += '<span class="stay-badge" title="' + esc(ref.reason || "同名门店参考价") +
        '">参考价</span>';
    }
    return html;
  }

  function stayMealCell(row) {
    if (row.meal === "yes") return '<span class="stay-meal yes">是</span>';
    if (row.meal === "no") return '<span class="stay-meal no">否</span>';
    return '<span class="stay-meal unknown">不确定</span>';
  }

  /** 没有附近住宿表格（或推荐酒店比旧表格更新）时，用 search_live_hotels /
   *  find_stay / search_hotels 的最新产物渲染住宿页。用户手动翻看旧版表格时不顶替。 */
  function liveStayArt(table) {
    var art = loaded.stays;
    if (!art || !art.payload) return null;
    var p = art.payload;
    var rows = Array.isArray(p.hotels) && p.hotels.length ? p.hotels
      : (Array.isArray(p.stays) && p.stays.length ? p.stays : null);
    if (!rows) return null;
    if (stayViewMid) return null;
    var tableAt = Number(table && table.created_at);
    var liveAt = Number(art.created_at);
    if (isFinite(tableAt) && isFinite(liveAt) && tableAt >= liveAt) return null;
    return art;
  }

  function renderLiveStays(art) {
    var p = art.payload;
    var rows = Array.isArray(p.hotels) ? p.hotels : (Array.isArray(p.stays) ? p.stays : []);
    var isLive = p.is_live === true;
    var isMock = p.is_mock === true;
    var title = isLive ? "推荐酒店" : (isMock ? "推荐酒店（演示价）" : "住宿位置");
    var sub = [];
    if (p.city) sub.push(p.city);
    if (p.checkin && p.checkout) {
      sub.push(p.checkin + " 至 " + p.checkout + (p.nights ? "（" + p.nights + " 晚）" : ""));
    }
    sub.push("共 " + rows.length + " 家");
    if (isLive) sub.push("Trip.com 公开页参考价");
    if (p.near && p.near.name) {
      sub.push("按距 " + p.near.name + " 由近到远" +
        (p.near.radius_m ? "（直线 " + fmtStayDistance(p.near.radius_m) + "内）" : ""));
    }
    var body = rows.map(function (h, i) {
      if (!h || typeof h !== "object") return "";
      var name = String(h.name || h.hotel_name || ("酒店 " + (i + 1)));
      var price = "";
      var subPrice = "";
      if (h.price_per_night_cny != null) {
        price = "￥" + h.price_per_night_cny + "/晚";
        if (h.total_price_cny != null) subPrice = "全程 ￥" + h.total_price_cny;
      } else if (h.total_price_cny != null) {
        price = "全程 ￥" + h.total_price_cny;
      } else if (h.nightly_from != null) {
        price = "￥" + h.nightly_from + "/晚起";
        if (h.total_estimate != null) subPrice = "全程约 ￥" + h.total_estimate;
      }
      var addr = String(h.address || h.location_text || h.area ||
        (typeof h.location === "string" ? h.location : "") || "").trim();
      if (!addr && h.distance_m != null && isFinite(Number(h.distance_m))) {
        addr = "距" + ((p.near && p.near.name) ? p.near.name : "所选地点") +
          " 约 " + fmtStayDistance(Number(h.distance_m));
      }
      var link = String(h.booking_url || "").trim();
      return "<tr>" +
        '<td class="stay-name-cell"><span class="stay-name">' + esc(name) + "</span></td>" +
        "<td>" + (addr ? esc(addr) : '<span class="stay-none">—</span>') + "</td>" +
        '<td class="stay-dist">' + (h.rank ? "第 " + esc(String(h.rank)) + " 位" : "—") + "</td>" +
        "<td>" + (price
          ? '<div class="stay-price"><b>' + esc(price) + "</b>" +
            (subPrice ? '<div class="stay-price-sub">' + esc(subPrice) + "</div>" : "") + "</div>"
          : '<span class="stay-none">—</span>') + "</td>" +
        "<td>" + (link
          ? '<a class="stay-addr" href="' + esc(link) + '" target="_blank" rel="noopener noreferrer">预订页</a>'
          : '<span class="stay-none">—</span>') + "</td>" +
        "</tr>";
    }).join("");
    var head = "<tr><th>酒店</th><th>位置</th><th>排序</th><th>价格</th><th>预订</th></tr>";
    var foot = isLive
      ? "这是查询时的公开页参考价，房价/房态会变，以预订页支付金额为准；总价含税情况以返回字段为准。"
      : (isMock ? "价格为演示数据，实际以官方页面为准。" : "仅提供位置与地址，不含价格。");
    return '<div class="stay-card">' +
      '<div class="stay-head"><h4>' + esc(title) + "</h4>" +
      '<span class="stay-sub">' + esc(sub.join(" · ")) + "</span></div>" +
      '<div class="stay-table-wrap"><table class="stay-table"><thead>' + head +
      "</thead><tbody>" + body + "</tbody></table></div>" +
      "</div>" +
      '<div class="stay-foot">' + esc(foot) + "</div>";
  }

  function renderStays() {
    var art = currentStayArt();
    var live = liveStayArt(art);
    if (live) return renderLiveStays(live);
    var bar = stayVerBarHtml();
    var p = art && art.payload;
    if (!p || !Array.isArray(p.results) || !p.results.length) {
      currentStayRows = [];
      return bar + empty("这一段对话还没有附近住宿表格。问一句附近的酒店，这里会列出来。");
    }
    var rows = p.results.filter(function (r) { return r && typeof r === "object"; });
    currentStayRows = rows;
    var priced = p.table_stage === "quoted" || ("matched_count" in p) ||
      rows.some(function (r) { return r.quote || r.reference_price || r.status; });
    if (!rows.length && !priced) {
      return bar + empty("这一段对话还没有附近住宿表格。问一句附近的酒店，这里会列出来。");
    }
    var mealOn = p.meal_mode === "info" || p.meal_mode === "require" ||
      rows.some(function (r) { return r.meal; });
    var mealOnly = p.meal_mode === "require" || p.meal_filtered === true;
    var title = priced ? "用户住宿要求" : "附近酒店";
    var centerName = (p.center && p.center.name) || "";
    var sub = [];
    if (centerName) sub.push("中心：" + centerName);
    sub.push("共 " + rows.length + " 家");
    var distanceLimit = p.max_distance_meters || p.radius_meters;
    if (distanceLimit) sub.push("直线 " + fmtStayDistance(distanceLimit) + "内");
    if (p.prefer_priced) sub.push("优先显示有本店报价的酒店");
    if (p.missing_count) sub.push("有 " + p.missing_count + " 家原门店未找到");
    if (priced && p.checkin && p.checkout) {
      sub.push(p.checkin + " 至 " + p.checkout + (p.nights ? "（" + p.nights + " 晚）" : ""));
    }
    if (mealOnly) sub.push("已筛选：提供餐食");

    var head = "<tr><th>酒店</th><th>地址</th><th>直线距离</th>" +
      (priced ? "<th>价格</th>" : "") +
      (mealOn ? "<th>是否提供</th>" : "") + "</tr>";
    var body = rows.map(function (r, i) {
      var addr = r.address
        ? (validLoc(r.location)
            ? '<a href="#" class="stay-addr" data-stay-idx="' + i +
              '" title="在地图上查看并放大">' + esc(r.address) + "</a>"
            : esc(r.address))
        : '<span class="stay-none">—</span>';
      return "<tr>" +
        '<td class="stay-name-cell"><span class="stay-name">' + esc(r.name || ("酒店 " + (i + 1))) + "</span></td>" +
        "<td>" + addr + "</td>" +
        '<td class="stay-dist">' + esc(fmtStayDistance(r.distance_meters)) + "</td>" +
        (priced ? "<td>" + stayPriceCell(r) + "</td>" : "") +
        (mealOn ? "<td>" + stayMealCell(r) + "</td>" : "") +
        "</tr>";
    }).join("");

    var tableHtml = rows.length
      ? '<div class="stay-table-wrap"><table class="stay-table">' +
        "<thead>" + head + "</thead><tbody>" + body + "</tbody></table></div>"
      : '<div class="stay-empty">按你的餐食要求筛选后，附近没有查到提供餐食的酒店。</div>';
    return bar +
      '<div class="stay-card">' +
      '<div class="stay-head"><h4>' + esc(title) + "</h4>" +
      '<span class="stay-sub">' + esc(sub.join(" · ")) + "</span></div>" +
      tableHtml +
      "</div>" +
      '<div class="stay-foot">价格可能与实际到店询问价格不同，仅供参考；最终以预订页为准。</div>';
  }

  function bindStays() {
    $$(".stay-ver [data-stay-ver]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var cur = currentStayVersion();
        if (!cur) return;
        var idx = cur.index + Number(btn.dataset.stayVer);
        if (idx < 0 || idx >= stayVersions.length) return;
        showStayVersion(stayVersions[idx].message_id);
      });
    });
    $$("#tab-body .stay-addr").forEach(function (a) {
      a.addEventListener("click", function (ev) {
        ev.preventDefault();
        focusStayOnMap(Number(a.dataset.stayIdx));
      });
    });
  }

  /** 点住宿表格里的地址：把这一版酒店全部标到地图上，并放大到被点的那家。 */
  function focusStayOnMap(idx) {
    var rows = currentStayRows || [];
    var points = [];
    var focusIdx = -1;
    rows.forEach(function (r, i) {
      if (!r || !validLoc(r.location)) return;
      if (i === idx) focusIdx = points.length;
      points.push({
        lat: r.location.lat, lng: r.location.lng,
        name: r.name || ("酒店 " + (i + 1)), address: r.address || "",
      });
    });
    if (focusIdx < 0) return;
    var target = points[focusIdx];
    stayFocus = {
      points: points,
      index: focusIdx,
      key: (stayViewMid || "latest") + "@" + points.length + "@" +
        q5(target.lat) + "," + q5(target.lng),
    };
    setTab("route");
    $$("#route-overlay .point-item").forEach(function (b) {
      b.classList.toggle("on", b.dataset.point === String(focusIdx));
    });
  }

  // ------------------------------------------------------------ 来源

  function latestAssistantMessage() {
    for (var i = S.messages.length - 1; i >= 0; i--) {
      if (S.messages[i].role === "assistant" && S.messages[i].status === "done") {
        return S.messages[i];
      }
    }
    return null;
  }

  async function showSources(messageId) {
    var mid = messageId || (latestAssistantMessage() || {}).id;
    if (!mid) {
      if (S.tab !== "sources") setTab("sources");
      $("#tab-body").innerHTML = empty("这一段对话还没有可查的来源。");
      return;
    }
    if (sourceRequest && sourceRequest.mid === mid) return;
    if (currentSources && currentSources.message_id === mid) {
      sourceRequest = null;
      setTab("sources");
      return;
    }
    // 先登记目标，避免切页时 renderSourcesTab 另查最新一条消息。
    var req = sourceRequest = { mid: mid };
    setTab("sources");
    try {
      var data = await api("/messages/" + mid + "/citations");
      if (sourceRequest !== req) return;
      currentSources = { message_id: mid, items: data.items || [] };
    } catch (e) {
      if (sourceRequest !== req) return;
      sourceRequest = null;
      var body = $("#tab-body");
      body.innerHTML = '<div class="empty-tab" role="alert">无法加载来源。<button type="button" class="btn-ghost">重试</button></div>';
      body.querySelector("button").onclick = function () { showSources(mid); };
      return;
    }
    sourceRequest = null;
    renderSourcesTab();
  }

  function renderSourcesTab() {
    var body = $("#tab-body");
    if (!body) return;
    if (sourceRequest) {
      body.innerHTML = window.App.loadingHtml("正在加载来源", true);
      return;
    }
    if (!currentSources) {
      var m = latestAssistantMessage();
      if (m) { showSources(m.id); return; }
      body.innerHTML = empty("这一段对话还没有来源。回答里用到的网页会出现在这里。");
      return;
    }
    var items = currentSources.items;
    if (!items.length) {
      body.innerHTML = empty("这一条没有引用外部网页（可能是纯行程计算或本地估算）。");
      return;
    }
    body.innerHTML =
      '<ul class="src-list">' +
      items
        .map(function (it) {
          var host = "";
          try { host = new URL(it.url).hostname.replace(/^www\./, ""); } catch (e) { host = ""; }
          var kind = it.kind === "official" ? "官方" : it.kind === "booking" ? "预订" : "";
          return (
            "<li><a href=\"" + esc(it.url) + "\" target=\"_blank\" rel=\"noopener noreferrer\">" +
            (it.title ? esc(it.title) : esc(host || it.url)) +
            "</a><div class=\"host\">" + esc(host) +
            (kind ? " · " + kind : "") +
            (it.tool ? " · 来自 " + esc(it.tool) : "") + "</div></li>"
          );
        })
        .join("") +
      "</ul>";
  }

  // ------------------------------------------------------------ 初始化

  function init() {
    $$("#tabs button").forEach(function (b) {
      b.addEventListener("click", function () {
        // 手动点选项卡 = 退出「从住宿地址跳来」的临时标记视图
        stayFocus = null;
        setTab(b.dataset.tab);
      });
    });
    window.addEventListener("DOMContentLoaded", function () { setTab("flow"); });
  }

  window.Tabs = {
    load: load,
    reset: reset,
    setTab: setTab,
    showSources: showSources,
    renderTab: renderTab,
    loadVersions: loadVersions,
    showVersion: showVersion,
    versionOf: versionOf,
    loadPlanVersions: loadPlanVersions,
    showPlanVersion: showPlanVersion,
    planVersionOf: planVersionOf,
    loadStayVersions: loadStayVersions,
    showStayVersion: showStayVersion,
    stayVersionOf: stayVersionOf,
    loadBudgetVersions: loadBudgetVersions,
    showBudgetVersion: showBudgetVersion,
    budgetVersionOf: budgetVersionOf,
    currentBudgetVersion: currentBudgetVersion,
    // 纯函数，供单测（tests/test_webapp_route_groups.py）直接用 node 跑
    segGroups: segGroups,
    segGroupTitle: segGroupTitle,
    planGroupInfo: planGroupInfo,
    splitChains: splitChains,
    assignPlanKeys: assignPlanKeys,
    expandCross: expandCross,
    dropDuplicatedDerived: dropDuplicatedDerived,
    splitCrossSeg: splitCrossSeg,
    crossRideIndex: crossRideIndex,
    // 路线卡片时间行 / 流程页天气（tests/test_webapp_flow_weather_time.py）
    addMinutesHHMM: addMinutesHHMM,
    segTimeText: segTimeText,
    routeSegments: routeSegments,
    flowModel: flowModel,
    renderFlow: renderFlow,
  };

  init();
})();
