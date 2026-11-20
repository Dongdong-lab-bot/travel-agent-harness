/**
 * 右侧选项卡：规划 / 路线 / 预算 / 流程 / 来源。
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

  var TABS = ["itinerary", "route", "photos", "budget", "flow", "sources"];
  var loaded = {};        // kind -> 完整产物；photos / routes 是**数组**
  var currentConv = null;
  var currentSources = null;   // {message_id, items}
  var lastAssistantId = null;

  /* 地图相关。一次提问里的多次 plan_route 才是一条连贯路线，所以按 message_id
     取"最新一批"—— 同一会话里先问成都再问深圳时，混在一起会画出跨城的假线。 */
  var MAX_ROUTE_ARTS = 12;     // 一批最多拉这么多条完整产物
  var MAX_SEGMENTS = 16;       // 地图上最多画这么多段
  var routeSeenId = null;      // 已读提示用（「路线」标签的红点）
  var lastRouteKey = "";       // 浮层是否需要重绘
  var lastSegs = [];           // 当前这批分段：班次晚到时按索引回填卡片
  var loadSeq = 0;             // 并发 load 守卫：后发的那次为准

  var MODE_CN = {
    driving: "驾车", walking: "步行", transit: "公交",
    riding: "骑行", rail: "高铁", flight: "航班"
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

  var SLOT_LABEL = { morning: "上午", afternoon: "下午", evening: "晚上" };
  var BUD_LABEL = {
    lodging: "住宿",
    meals: "餐饮",
    local_transit: "市内交通",
    tickets: "门票",
    intercity_roundtrip: "往返交通",
  };

  function setTab(name) {
    if (TABS.indexOf(name) < 0) name = "itinerary";
    S.tab = name;
    $$("#tabs button").forEach(function (b) {
      b.classList.toggle("on", b.dataset.tab === name);
    });
    renderTab();
  }

  function reset(convId) {
    loaded = {};
    currentConv = convId;
    currentSources = null;
    lastAssistantId = null;
    routeSeenId = null;
    lastRouteKey = "";
    loadSeq += 1;
    clearDots();

    var wrap = $("#panel-body");
    if (wrap) wrap.classList.remove("map-mode");
    var overlay = $("#route-overlay");
    if (overlay) overlay.innerHTML = "";
    if (window.RouteMap) window.RouteMap.clear();

    setTab("itinerary");
  }

  async function load(convId) {
    if (!convId) return;
    currentConv = convId;
    var seq = ++loadSeq;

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

    loaded.routes = await loadRouteBatch(convId, seq);
    if (seq !== loadSeq) return;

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
  async function loadRouteBatch(convId, seq) {
    var list;
    try {
      list = (await api("/conversations/" + convId + "/artifacts?kind=route")).items || [];
    } catch (e) {
      return [];   // 路线是增强项，失败不连累其他选项卡
    }
    if (seq !== loadSeq || !list.length) return [];

    var mid = list[0].message_id || "";
    var group = list.filter(function (a) { return (a.message_id || "") === mid; });
    // 列表是 created_at DESC；取最后 N 条（=最早的那几段）再反转成工具调用顺序
    group = group.slice(-MAX_ROUTE_ARTS).reverse();

    var full = await Promise.all(
      group.map(function (a) {
        return api("/artifacts/" + a.id).catch(function () { return null; });
      })
    );
    if (seq !== loadSeq) return [];
    return full.filter(Boolean);
  }

  function clearDots() {
    $$("#tabs button .dot").forEach(function (d) { d.remove(); });
  }

  function updateDots(items) {
    clearDots();
    var kinds = {};
    (items || []).forEach(function (a) { kinds[a.kind] = true; });
    var mapping = {
      itinerary: "itinerary",
      photos: "photos",
      budget: "budget",
      flow: "itinerary",
    };

    var routes = loaded.routes || [];
    var newestRoute = routes.length ? routes[routes.length - 1].id : null;

    $$("#tabs button").forEach(function (b) {
      if (b.dataset.tab === "route") {
        // 只提示"有新路线"，**不自动切页**；用户点进来就算已读
        if (newestRoute && newestRoute !== routeSeenId && S.tab !== "route") addDot(b);
        return;
      }
      var need = mapping[b.dataset.tab];
      if (need && kinds[need]) addDot(b);
    });
  }

  function addDot(btn) {
    var dot = document.createElement("span");
    dot.className = "dot";
    btn.appendChild(dot);
  }

  /** 用户点进「路线」即视为已读：清掉红点并把当前批次记下来。 */
  function markRouteSeen() {
    var routes = loaded.routes || [];
    routeSeenId = routes.length ? routes[routes.length - 1].id : null;
    var btn = $('#tabs button[data-tab="route"]');
    if (btn) {
      var dot = btn.querySelector(".dot");
      if (dot) dot.remove();
    }
  }

  // ------------------------------------------------------------ 渲染入口

  function renderTab() {
    var body = $("#tab-body");
    if (!body) return;
    var name = S.tab;

    // 地图页：文字区收起、地图铺满。**永远不写 #tab-body** —— 地图实例在里面会被销毁。
    var wrap = $("#panel-body");
    var mapMode = name === "route";
    if (wrap) wrap.classList.toggle("map-mode", mapMode);
    if (mapMode) { renderRouteLayer(); return; }

    if (name === "itinerary") body.innerHTML = renderItinerary();
    else if (name === "photos") body.innerHTML = renderPhotos();
    else if (name === "budget") body.innerHTML = renderBudget();
    else if (name === "flow") { body.innerHTML = renderFlow(); bindFlow(); }
    else if (name === "sources") renderSourcesTab();
  }

  function empty(msg) {
    return '<div class="empty-tab">' + esc(msg) + "</div>";
  }

  // ------------------------------------------------------------ 规划

  function itineraryData() {
    var art = loaded.itinerary;
    if (!art || !art.payload) return null;
    var p = art.payload;
    if (!p.itinerary || !p.itinerary.length) return null;
    return p;
  }

  function renderItinerary() {
    var p = itineraryData();
    if (!p) {
      return empty("还没有行程。在对话里说一句「深圳三天怎么玩」，我就把日程排到这里。");
    }
    var html = [];
    p.itinerary.forEach(function (day) {
      html.push('<div class="itin-day"><h4>第 ' + day.day + " 天" +
        (day.theme ? ' · <span style="color:var(--muted);font-weight:400">' + esc(day.theme) + "</span>" : "") +
        "</h4>");
      var slots = day.slots || {};
      ["morning", "afternoon", "evening"].forEach(function (key) {
        var arr = slots[key] || [];
        if (!arr.length) return;
        html.push(
          '<div class="itin-slot"><span class="k">' + SLOT_LABEL[key] + "</span>" +
          '<span class="v">' + arr.map(esc).join(" · ") + "</span></div>"
        );
      });
      html.push("</div>");
    });

    if (p.unplaced && p.unplaced.length) {
      html.push(
        '<div class="bud-note">没排进去：' + p.unplaced.map(esc).join("、") + "</div>"
      );
    }
    return html.join("");
  }

  // ------------------------------------------------------------ 路线（地图 + 抽屉）

  // 中国大陆范围（含海南）：只拦"经纬度写反/占位 0"这类一眼可见的错，不追求精确国界
  function validLoc(loc) {
    return !!loc && isFinite(loc.lat) && isFinite(loc.lng) &&
      loc.lat > 3 && loc.lat < 54 && loc.lng > 73 && loc.lng < 136;
  }

  function q5(v) { return Number(v).toFixed(5); }

  /**
   * 把 `plan_route` 的产物归一化成地图能吃的段。
   *
   * 口径（已与用户确认）：**只画模型算过的分段**。缺坐标的段直接跳过 ——
   * 编一个坐标会把人指到错误的地方，比少画一段更糟。
   */
  function routeSegments() {
    var arts = Array.isArray(loaded.routes) ? loaded.routes : [];
    var out = [];
    var seen = {};

    arts.forEach(function (art) {
      var p = art && art.payload;
      if (!p) return;
      var f = p.from && p.from.location;
      var t = p.to && p.to.location;
      if (!validLoc(f) || !validLoc(t)) return;

      var mode = MODE_ALIAS[String(p.mode || "").trim().toLowerCase()] || "driving";
      var key = mode + "|" + q5(f.lat) + "," + q5(f.lng) + "|" + q5(t.lat) + "," + q5(t.lng);
      if (seen[key]) return;      // 模型重试会产生完全相同的段
      seen[key] = true;

      out.push({
        key: key,
        artId: art.id,
        mode: mode,
        from: { name: p.from.name || "起点", lat: Number(f.lat), lng: Number(f.lng) },
        to: { name: p.to.name || "终点", lat: Number(t.lat), lng: Number(t.lng) },
        km: p.distance_meters ? Math.round(p.distance_meters / 100) / 10 : null,
        minutes: p.duration_minutes != null ? Math.round(p.duration_minutes) : null,
        transfer: p.transfer_count || 0,
        // 跨城要用出行日期查 12306（预售期只有 14 天）；市内段不用，传空即可
        date: p.date || ""
      });
    });

    return chainSegments(out).slice(0, MAX_SEGMENTS);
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
    var segs = routeSegments();
    lastSegs = segs;
    var dataKey = segs.length
      ? segs.map(function (s) { return s.artId + "@" + s.key; }).join("|")
      : "empty";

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
      var prevSnap = (($("#route-sheet") || {}).dataset || {}).snap || "half";
      overlay.innerHTML = routeOverlayHtml(segs);
      var fresh = $("#route-sheet");
      if (fresh) fresh.dataset.snap = segs.length ? prevSnap : "peek";
      bindRouteOverlay();
    }

    markRouteSeen();

    var sheet = $("#route-sheet");
    if (window.RouteMap) {
      window.RouteMap.setBottomInset(sheet ? sheet.offsetHeight : 260);
      window.RouteMap.show({ segments: segs, dataKey: dataKey, city: routeCity() });
    }
  }

  function routeOverlayHtml(segs) {
    var bar = '<div class="route-bar">' +
      '<button type="button" data-act="all" title="全览整条路线" aria-label="全览">全览</button>' +
      '<button type="button" data-act="me" title="回到我的位置" aria-label="定位">定位</button>' +
      "</div>";
    var status = '<div class="route-status" id="route-status" hidden></div>';

    if (!segs.length) {
      return bar +
        '<div id="route-sheet" data-snap="peek"><div class="grab"></div>' +
        '<div class="route-sum"><b>还没有路线</b>' +
        '<span>说一句「从酒店到机场怎么走」</span></div></div>' +
        status;
    }

    var total = 0;
    segs.forEach(function (s) { total += s.km || 0; });

    var cards = segs.map(function (s, i) {
      return '<button type="button" class="seg-card" data-seg="' + i + '">' +
        '<span class="seg-mode ' + s.mode + '">' + (MODE_CN[s.mode] || s.mode) +
        (s.minutes != null ? " · " + s.minutes + " 分钟" : "") + "</span>" +
        '<div class="seg-path">' + esc(s.from.name) + " → " + esc(s.to.name) + "</div>" +
        '<div class="seg-meta">' + esc(segMeta(s, i)) + "</div>" +
        "</button>";
    }).join("");

    return bar +
      '<div id="route-sheet" data-snap="half"><div class="grab"></div>' +
      '<div class="route-sum"><b>' + esc(segs.length + " 段") + "</b>" +
      "<span>" + esc(total ? "约 " + total.toFixed(1) + " km · 点分段放大" : "点分段放大") +
      "</span></div>" +
      '<div class="seg-list">' + cards + "</div></div>" +
      status;
  }

  /** 一张分段卡片下方的元信息。
   *
   *  跨城段的重点不是"多远"，而是"几点发、几点该从家走" —— 用户照这个出门。
   *  班次是异步到的，所以这里先按"跨城 · 直线"渲染，到了再回填（见 applyTrip）。 */
  function segMeta(s, i) {
    var trip = window.RouteMap && window.RouteMap.tripOf ? window.RouteMap.tripOf(i) : null;
    var opt = (trip && trip.option) || null;
    var timing = (trip && trip.timing) || null;
    var parts = [];

    if (s && s.km != null) parts.push(s.km + " km");
    if (s && s.mode === "transit") parts.push("换乘 " + s.transfer + " 次");

    if (s && (s.mode === "rail" || s.mode === "flight")) {
      if (opt && opt.code && opt.depart) {
        // 跨夜车要写"次日"：18:25–06:32 不加前缀会被读成当天清晨到
        parts.push(opt.code + " " + opt.depart + "–" +
          (opt.arrive_next_day ? "次日 " : "") + opt.arrive);
        if (opt.from_station) parts.push(opt.from_station + " → " + opt.to_station);
        if (timing && timing.must_leave_by) parts.push(timing.must_leave_by + " 前出发");
      } else if (opt && opt.from_station) {
        // 航班：没有真实班次，只报机场与提前量
        parts.push(opt.from_station + " → " + opt.to_station);
        if (timing && timing.check_in_minutes) {
          parts.push("起飞前 " + timing.check_in_minutes + " 分钟到机场");
        }
      } else {
        parts.push("跨城 · 直线");
      }
    }

    return parts.length ? parts.join(" · ") : "距离未知";
  }

  /** 班次到货：只改这一张卡片的文字，不重绘抽屉（重绘会丢滚动位置与选中态）。 */
  function applyTrip(i, trip) {
    var card = document.querySelector('#route-overlay .seg-card[data-seg="' + i + '"]');
    if (!card) return;
    var metaEl = card.querySelector(".seg-meta");
    if (metaEl) metaEl.textContent = segMeta(lastSegs[i] || {}, i);
    // 赶不上的段标红：状态条只有一行，用户翻卡片时也必须看得出来
    if (trip && trip.timing && trip.timing.feasible === false) {
      card.classList.add("miss");
    }
  }

  function bindRouteOverlay() {
    $$("#route-overlay .seg-card").forEach(function (btn) {
      btn.addEventListener("click", function () {
        selectSeg(Number(btn.dataset.seg));
      });
    });
    $$("#route-overlay [data-act]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (!window.RouteMap) return;
        if (btn.dataset.act === "all") window.RouteMap.fitAll();
        if (btn.dataset.act === "me") window.RouteMap.locate();
      });
    });
    bindSheetDrag();
  }

  function selectSeg(i) {
    $$("#route-overlay .seg-card").forEach(function (x) {
      x.classList.toggle("on", Number(x.dataset.seg) === i);
    });
    if (window.RouteMap) window.RouteMap.focusSegment(i);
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
   * 底部抽屉的三档吸附。
   *
   * 两个细节：
   * 1. `pointerdown` 必须 `stopPropagation` + `preventDefault`，否则会连着拖动
   *    下面的地图（触摸端还会把页面一起滚）。
   * 2. 吸附结束后只改"视野留白"（`setBottomInset`），不调 `map.resize()` ——
   *    容器尺寸没变，resize 只会让底图抖一下。
   */
  function bindSheetDrag() {
    var sheet = $("#route-sheet");
    if (!sheet || sheet._dragBound) return;
    var grab = sheet.querySelector(".grab");
    if (!grab) return;
    sheet._dragBound = true;

    var startY = 0, startH = 0, hostH = 0;

    function onMove(e) {
      if (!hostH) return;
      var dy = startY - e.clientY;              // 往上拖 = 变高
      var next = Math.min(Math.max(startH + dy, 96), Math.round(hostH * 0.82));
      sheet.style.height = next + "px";
    }

    function onUp() {
      grab.removeEventListener("pointermove", onMove);
      grab.removeEventListener("pointerup", onUp);
      grab.removeEventListener("pointercancel", onUp);
      sheet.classList.remove("dragging");

      var h = sheet.getBoundingClientRect().height;
      var peek = 96;
      var half = Math.round(hostH * 0.44);
      var full = Math.round(hostH * 0.82);
      var snap = h < (peek + half) / 2 ? "peek" : h < (half + full) / 2 ? "half" : "full";

      sheet.style.height = "";
      sheet.dataset.snap = snap;

      requestAnimationFrame(function () {
        if (window.RouteMap) window.RouteMap.setBottomInset(sheet.offsetHeight);
      });
    }

    grab.addEventListener("pointerdown", function (e) {
      e.preventDefault();
      e.stopPropagation();
      startY = e.clientY;
      startH = sheet.getBoundingClientRect().height;
      hostH = (sheet.parentNode && sheet.parentNode.clientHeight) || 0;
      sheet.classList.add("dragging");
      try { grab.setPointerCapture(e.pointerId); } catch (err) { /* ignore */ }
      grab.addEventListener("pointermove", onMove);
      grab.addEventListener("pointerup", onUp);
      grab.addEventListener("pointercancel", onUp);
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
      return empty("这次对话还没有配图。问一句「深圳湾公园图片」试试。");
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

  function renderBudget() {
    var art = loaded.budget;
    if (!art || !art.payload) {
      return empty("还没有预算。问一句「两个人三天大概花多少」，这里会给出分项。");
    }
    var p = art.payload;
    var bd = p.breakdown || {};
    var total = p.total || 0;
    var keys = Object.keys(bd);
    if (!keys.length) return empty("预算结果里没有分项。");

    var html = ['<div style="font-size:13px;color:var(--muted);margin-bottom:10px">' +
      esc(p.destination || "") + " · " + (p.days || 0) + " 天 · " + (p.travelers || 1) + " 人</div>"];

    keys.forEach(function (k) {
      var v = bd[k] || 0;
      var pct = total ? Math.max(2, Math.round((v / total) * 100)) : 0;
      html.push(
        '<div class="bud-row"><span class="n">' + esc(BUD_LABEL[k] || k) + "</span>" +
        '<span class="bar"><i style="width:' + pct + '%"></i></span>' +
        '<span class="v">￥' + v + "</span></div>"
      );
    });

    html.push('<div class="bud-total">合计 ￥' + total +
      (p.per_person ? ' <span style="font-weight:400;font-size:12px;color:var(--muted)">（人均 ￥' + p.per_person + "）</span>" : "") +
      "</div>");
    html.push('<div class="bud-note">这是估算值，不是实时报价；实际以预订页面为准。</div>');
    return html.join("");
  }

  // ------------------------------------------------------------ 流程（SVG）

  function flowModel() {
    var p = itineraryData();
    if (!p) return null;
    var days = [];
    p.itinerary.forEach(function (day) {
      var nodes = [];
      var slots = day.slots || {};
      ["morning", "afternoon", "evening"].forEach(function (k) {
        (slots[k] || []).forEach(function (name) {
          nodes.push({ name: name, slot: SLOT_LABEL[k] });
        });
      });
      if (nodes.length) days.push({ day: day.day, theme: day.theme, nodes: nodes });
    });
    return days.length ? days : null;
  }

  function renderFlow() {
    var days = flowModel();
    if (!days) return empty("排好行程后，这里会画出每天的参观顺序。");

    var NODE_W = 132, NODE_H = 34, GAP_X = 34, GAP_Y = 26, LEFT = 54, TOP = 16;
    var maxCols = 1;
    days.forEach(function (d) { maxCols = Math.max(maxCols, d.nodes.length); });

    var width = LEFT + maxCols * (NODE_W + GAP_X) + 20;
    var height = TOP + days.length * (NODE_H + GAP_Y + 18) + 10;

    var parts = [];
    parts.push(
      '<svg class="flow-svg" width="' + width + '" height="' + height +
      '" viewBox="0 0 ' + width + " " + height + '" role="img" aria-label="参观流程">'
    );

    days.forEach(function (d, di) {
      var y = TOP + di * (NODE_H + GAP_Y + 18);

      // 天标签
      parts.push(
        '<text x="0" y="' + (y + 22) + '" font-size="12" fill="#8a95a5">第' + d.day + "天</text>"
      );

      d.nodes.forEach(function (n, ni) {
        var x = LEFT + ni * (NODE_W + GAP_X);
        var fill = ni === 0 ? "#eaf2ff" : "#f6f8fb";
        var stroke = ni === 0 ? "#bcd7ff" : "#e5eaf1";
        parts.push(
          '<rect x="' + x + '" y="' + y + '" rx="9" width="' + NODE_W +
          '" height="' + NODE_H + '" fill="' + fill + '" stroke="' + stroke + '"/>'
        );
        parts.push(
          '<text x="' + (x + 10) + '" y="' + (y + 15) + '" font-size="10" fill="#8a95a5">' +
          esc(n.slot) + "</text>"
        );
        parts.push(
          '<text x="' + (x + 10) + '" y="' + (y + 28) + '" font-size="12.5" fill="#17202e">' +
          esc(cut(n.name, 9)) + "</text>"
        );

        if (ni < d.nodes.length - 1) {
          var ax = x + NODE_W, ay = y + NODE_H / 2;
          parts.push(
            '<line x1="' + ax + '" y1="' + ay + '" x2="' + (ax + GAP_X - 6) + '" y2="' + ay +
            '" stroke="#c7d3e3" stroke-width="1.4"/>'
          );
          parts.push(
            '<path d="M' + (ax + GAP_X - 8) + " " + (ay - 4) + " l6 4 l-6 4 z" + '" fill="#c7d3e3"/>'
          );
        }
      });
    });

    parts.push("</svg>");
    return '<div class="flow-wrap">' + parts.join("") + "</div>" +
      '<div class="bud-note">横轴是同一天的游览顺序，纵轴是第几天。节点数与行程条目一致。</div>';
  }

  function cut(s, n) {
    s = String(s || "");
    return s.length > n ? s.slice(0, n) + "…" : s;
  }

  function bindFlow() {
    /* 预留：节点点击定位地图（M5） */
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
    setTab("sources");
    var mid = messageId || (latestAssistantMessage() || {}).id;
    if (!mid) {
      $("#tab-body").innerHTML = empty("还没有可查的来源。");
      return;
    }
    if (currentSources && currentSources.message_id === mid) {
      renderSourcesTab();
      return;
    }
    try {
      var data = await api("/messages/" + mid + "/citations");
      currentSources = { message_id: mid, items: data.items || [] };
    } catch (e) {
      currentSources = { message_id: mid, items: [] };
    }
    renderSourcesTab();
  }

  function renderSourcesTab() {
    var body = $("#tab-body");
    if (!body) return;
    if (!currentSources) {
      var m = latestAssistantMessage();
      if (m) { showSources(m.id); return; }
      body.innerHTML = empty("还没有来源。回答里用到的网页会出现在这里。");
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
      b.addEventListener("click", function () { setTab(b.dataset.tab); });
    });
    window.addEventListener("DOMContentLoaded", function () { setTab("itinerary"); });
  }

  window.Tabs = {
    load: load,
    reset: reset,
    setTab: setTab,
    showSources: showSources,
    renderTab: renderTab,
  };

  init();
})();
