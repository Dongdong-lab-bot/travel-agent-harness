/* 卡片层：把**工具的真实返回**整理成可读的卡片。
 *
 * 三条纪律（写在这里是为了以后改代码时先看到它们）：
 *
 * 1. **只渲染工具返回里有的东西**。少一个字段就少显示一行，绝不补一个"合理猜测"。
 *    前端是最后一道防止编造的关口 —— 页面上出现的每个数字都能在 tool_result 里找到。
 * 2. **"排不了"必须显式画出来**（FR-35）。`plan_itinerary` 撤掉的时段会在该日
 *    `cuts` 里写明原因；空槽位渲染成"排不了"，不能变成一行空白让人以为没排。
 * 3. **模拟数据必须自己说自己是模拟的**（C-8 / 6D.14）。`search_hotels` 顶层带
 *    `is_mock`、`real_fields`、`mock_fields`，卡片据此给"演示数据"角标并标出
 *    哪些字段是真的 —— 不靠一句"仅供参考"糊过去。
 */
(function () {
  "use strict";

  var SLOTS = [["morning", "上午"], ["afternoon", "下午"], ["evening", "晚上"]];
  var PACE_CN = { relaxed: "轻松", balanced: "适中", intensive: "紧凑" };

  var state = {
    itinerary: null,
    hotels: null,
    stays: null,
    transports: [],
    coords: {},      // 地名 -> {lat, lng}
    asked: {},       // 地名 -> true（已向 /api/geocode 问过，避免反复打配额）
    mapKey: "",
    city: ""
  };

  var syncSeq = 0;

  /* ------------------------------------------------------------------ */
  /* 小工具                                                              */
  /* ------------------------------------------------------------------ */

  function esc(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  function money(value) {
    if (value == null || value === "") return "";
    if (typeof value === "string" && value.indexOf("\uffe5") === 0) return value;
    var n = Number(value);
    if (!isFinite(n)) return esc(value);
    return "\uffe5" + n.toLocaleString("zh-CN");
  }

  function shortDate(text) {
    var s = String(text || "");
    return /^\d{4}-\d{2}-\d{2}$/.test(s) ? s.slice(5) : s;
  }

  function isPlaceName(name) {
    if (!name) return false;
    if (String(name).indexOf("自由安排") === 0) return false;
    if (String(name).indexOf("推荐方向") >= 0) return false;
    return true;
  }

  /** 兼容两种坐标形态：`{lat,lng}` 与 `"lat,lng"` 字符串（契约 6.5 / 6.7 各自不同）。 */
  function toCoord(location) {
    var lat = null, lng = null;
    if (!location) return null;
    if (typeof location === "object") { lat = location.lat; lng = location.lng; }
    else if (typeof location === "string" && location.indexOf(",") > 0) {
      var parts = location.split(",");
      lat = parseFloat(parts[0]); lng = parseFloat(parts[1]);
    }
    if (!isFinite(lat) || !isFinite(lng)) return null;
    if (lat === null || lng === null) return null;
    return { lat: lat, lng: lng };
  }

  function flashTab(name) {
    var dot = document.getElementById("dot-" + name);
    if (dot) dot.classList.add("on");
  }

  /* ------------------------------------------------------------------ */
  /* 面板骨架（地图容器必须常驻，不能被 innerHTML 冲掉）                 */
  /* ------------------------------------------------------------------ */

  function ensureShell() {
    var plan = document.getElementById("plan");
    if (!plan || document.getElementById("plan-cards")) return;

    var empty = document.getElementById("plan-empty");
    if (empty) empty.style.display = "none";

    var cards = document.createElement("div");
    cards.id = "plan-cards";

    var mapCard = document.createElement("section");
    mapCard.className = "card";
    mapCard.id = "plan-map";
    mapCard.style.display = "none";
    mapCard.innerHTML =
      '<div class="card-head"><h2>行程地图</h2>' +
      '<span class="sub" id="map-sub"></span></div>' +
      '<div class="map-wrap" id="map-wrap"><div id="mapbox"></div></div>' +
      '<div class="map-fallback" id="map-fallback" style="display:none"></div>' +
      '<div class="map-caption" id="map-caption"></div>';

    plan.appendChild(cards);
    plan.appendChild(mapCard);

    if (window.PlanMap) {
      window.PlanMap.onPick(function (props) {
        var caption = document.getElementById("map-caption");
        if (!caption || !props) return;
        caption.textContent = "第 " + props.day + " 天 · " + (props.slot || "") +
          " · " + (props.name || "");
      });
    }
  }

  function restoreEmpty() {
    var plan = document.getElementById("plan");
    var cards = document.getElementById("plan-cards");
    var mapCard = document.getElementById("plan-map");
    if (cards) cards.remove();
    if (mapCard) mapCard.remove();
    var empty = document.getElementById("plan-empty");
    if (empty) empty.style.display = "";
    var count = document.getElementById("plancount");
    if (count) count.textContent = "空";
    if (window.PlanMap) window.PlanMap.clear();
  }

  /* ------------------------------------------------------------------ */
  /* 行程卡片                                                            */
  /* ------------------------------------------------------------------ */

  function renderItinerary(it) {
    var html = ['<section class="card">'];

    var transport = it.transport || null;
    html.push('<div class="card-head"><h2>' + esc(it.destination) + " · " +
      esc(it.days) + " 天</h2>");
    html.push('<span class="sub">节奏 ' + esc(PACE_CN[it.pace] || it.pace) +
      (it.interests && it.interests.length ? " · " + esc(it.interests.join(" / ")) : "") +
      "</span></div>");

    if (transport && (transport.arrive_time || transport.depart_time)) {
      var bits = [];
      if (transport.arrive_time) bits.push("首日 " + esc(transport.arrive_time) + " 抵达");
      if (transport.depart_time) bits.push("末日 " + esc(transport.depart_time) + " 出发");
      html.push('<div class="transport-bar">已按真实交通时刻收缩行程：' +
        bits.join("，") + "。落地/进站各预留 " +
        esc(transport.arrival_buffer_minutes || 90) + " 分钟，装不下的时段整段撤掉。" +
        "</div>");
    }

    if (it.unplaced && it.unplaced.length) {
      html.push('<div class="unplaced">没排进 ' + esc(it.days) + " 天的地点：" +
        esc(it.unplaced.join("、")) + "。可以考虑加天数或取舍。</div>");
    }

    (it.itinerary || []).forEach(function (day) {
      var cuts = day.cuts || {};
      html.push('<div class="day">');
      html.push('<div class="day-head"><span class="day-no">第 ' + esc(day.day) +
        ' 天</span><span class="day-theme">' + esc(day.theme) + "</span></div>");

      SLOTS.forEach(function (pair) {
        var key = pair[0], label = pair[1];
        var slots = day.slots || {};

        if (cuts[key]) {
          // 撤掉的时段：**显式写"排不了"**，并把原因原样带出来
          var reason = String(cuts[key]).replace(/^[^\uff1a]*\u64a4\u6389\uff1a/, "");
          html.push('<div class="slot cut"><span class="slot-time">' + label +
            '</span><div class="slot-items"><span class="cut-tag">排不了</span>' +
            '<span class="cut-reason">' + esc(reason) + "</span></div></div>");
          return;
        }

        var items = slots[key] || [];
        if (!items.length) {
          html.push('<div class="slot blank"><span class="slot-time">' + label +
            '</span><div class="slot-items">这一段没有安排</div></div>');
          return;
        }

        html.push('<div class="slot"><span class="slot-time">' + label +
          '</span><ul class="slot-items">');
        items.forEach(function (name) {
          html.push("<li>" + esc(name) + "</li>");
        });
        html.push("</ul></div>");
      });

      html.push("</div>");
    });

    if (it.notes && it.notes.length) {
      html.push('<div class="card-foot">' +
        it.notes.map(function (n) { return esc(n); }).join("<br>") + "</div>");
    }

    html.push("</section>");
    return html.join("");
  }

  /* ------------------------------------------------------------------ */
  /* 酒店卡片                                                            */
  /* ------------------------------------------------------------------ */

  function renderHotels(h) {
    var q = h.query || {};
    var isMock = h.is_mock === true;
    var realFields = h.real_fields || [];
    var mockFields = h.mock_fields || [];

    var html = ['<section class="card">'];
    html.push('<div class="card-head"><h2>酒店</h2>' +
      '<span class="sub">' + esc(q.city || "") +
      (q.checkin ? " · " + esc(shortDate(q.checkin)) + " 至 " + esc(shortDate(q.checkout)) : "") +
      (h.nights ? " · " + esc(h.nights) + " 晚" : "") +
      (q.guests ? " · " + esc(q.guests) + " 人" : "") +
      (q.rooms ? " " + esc(q.rooms) + " 间" : "") +
      "</span>");
    if (isMock) {
      html.push('<span class="mock-badge" title="' +
        esc("价格与房态是演示数据，不是真实房价。") + '">演示报价</span>');
    }
    html.push("</div>");

    var hotels = h.hotels || [];
    if (!hotels.length) {
      html.push('<div class="card-body" style="font-size:12.5px;color:var(--muted);line-height:1.8">' +
        esc(h.hint || "没有符合条件的结果。") + "</div>");
    }

    hotels.forEach(function (hotel) {
      html.push('<div class="hotel">');
      html.push('<div class="hotel-top"><div style="min-width:0">');
      html.push('<div class="hotel-name">' + esc(hotel.name) + "</div>");

      var starText = hotel.star ? esc(hotel.star) + " 星" +
        (hotel.star_source === "estimated" ? "（估）" : "") : "";
      var metaBits = [];
      if (starText) metaBits.push(starText);
      if (hotel.district) metaBits.push(esc(hotel.district));
      if (hotel.address) metaBits.push(esc(hotel.address));
      if (hotel.tel) metaBits.push("电话 " + esc(hotel.tel));
      html.push('<div class="hotel-meta">' + metaBits.join(" · ") + "</div>");

      var tags = [];
      tags.push('<span class="tag real">店名/地址：真实 POI</span>');
      if (isMock) tags.push('<span class="tag mock">价格/房态：演示数据</span>');
      html.push('<div class="tags">' + tags.join("") + "</div>");
      html.push("</div>");

      html.push('<div class="hotel-price"><span class="num">' + money(hotel.nightly_from) +
        '</span><span class="unit">每晚起</span></div>');
      html.push("</div>");

      if (hotel.total_estimate) {
        html.push('<div class="hotel-meta">' + esc(h.nights || "") + " 晚约 " +
          money(hotel.total_estimate) +
          (q.rooms ? "（" + esc(q.rooms) + " 间）" : "") + "</div>");
      }

      (hotel.rooms || []).slice(0, 3).forEach(function (room) {
        var bits = [];
        if (room.beds) bits.push(esc(room.beds));
        if (room.breakfast) bits.push("含早");
        if (room.rooms_left != null) bits.push("余 " + esc(room.rooms_left) + " 间");
        html.push('<div class="room"><span class="rt">' + esc(room.room_type) +
          (bits.length ? '<span style="color:var(--muted);font-size:11px"> · ' +
            bits.join(" · ") + "</span>" : "") +
          '</span><span class="rp"><b>' + money(room.price_per_night) +
          "</b>/晚</span></div>");
      });

      var basis = hotel.rate_basis;
      if (basis && basis.anchor_per_night) {
        html.push('<div class="hotel-meta" style="font-size:11px">报价算法：基准 ' +
          money(basis.anchor_per_night) + " x 酒店 " + esc(basis.hotel_factor) +
          " x 季节 " + esc(basis.season_factor) + (basis.season ? "（" + esc(basis.season) + "）" : "") +
          " x 周末 " + esc(basis.weekend_factor) +
          "，取整到 10 元、下限 88 元</div>");
      }

      if (hotel.booking_url) {
        html.push('<a class="book-btn" href="' + esc(hotel.booking_url) +
          '" target="_blank" rel="noopener noreferrer">去官方页面查看</a>');
      }
      html.push("</div>");
    });

    var footBits = [];
    if (h.price_note) footBits.push(esc(h.price_note));
    if (realFields.length) footBits.push("真实字段：" + esc(realFields.join("、")));
    if (mockFields.length) footBits.push("模拟字段：" + esc(mockFields.join("、")));
    if (h.disclaimer) footBits.push(esc(h.disclaimer));
    if (footBits.length) {
      html.push('<div class="card-foot">' + footBits.join("<br>") + "</div>");
    }

    html.push("</section>");
    return html.join("");
  }

  /* ------------------------------------------------------------------ */
  /* 住宿区域（find_stay：零价格）                                       */
  /* ------------------------------------------------------------------ */

  function renderStays(s) {
    var stays = s.stays || [];
    var html = ['<section class="card">'];
    html.push('<div class="card-head"><h2>住宿区域</h2>' +
      '<span class="sub">' + esc(s.city || "") +
      (s.area ? " · " + esc(s.area) : "") + " · " + esc(stays.length) + " 处</span></div>");

    if (!stays.length) {
      html.push('<div class="card-body" style="font-size:12.5px;color:var(--muted)">' +
        esc(s.note || "没有匹配到住宿地点。") + "</div>");
    }

    stays.forEach(function (stay) {
      html.push('<div class="hotel"><div class="hotel-name">' + esc(stay.name) + "</div>");
      var bits = [];
      if (stay.district) bits.push(esc(stay.district));
      if (stay.address) bits.push(esc(stay.address));
      if (stay.tel) bits.push("电话 " + esc(stay.tel));
      if (bits.length) html.push('<div class="hotel-meta">' + bits.join(" · ") + "</div>");
      html.push("</div>");
    });

    if (s.price_note) {
      html.push('<div class="card-foot">' + esc(s.price_note) + "</div>");
    }
    html.push("</section>");
    return html.join("");
  }

  /* ------------------------------------------------------------------ */
  /* 交通卡片                                                            */
  /* ------------------------------------------------------------------ */

  function renderTransport(item) {
    var data = item.data;
    var html = ['<section class="card">'];

    if (item.kind === "train") {
      html.push('<div class="card-head"><h2>火车</h2><span class="sub">' +
        esc(data.from || "") + " → " + esc(data.to || "") +
        (data.date ? " · " + esc(data.date) : "") +
        " · " + esc(data.count || 0) + " 趟</span></div>");
      (data.trains || []).slice(0, 6).forEach(function (train) {
        var price = "";
        if (train.prices && typeof train.prices === "object") {
          var keys = Object.keys(train.prices);
          if (keys.length) price = String(train.prices[keys[0]]);
        }
        html.push('<div class="trip-row"><span class="time">' + esc(train.depart_time) +
          " → " + esc(train.arrive_time) + '</span><span class="code">' +
          esc(train.train_no) + " · " + esc(train.duration) +
          (train.from_station ? " · " + esc(train.from_station) + "-" + esc(train.to_station) : "") +
          '</span><span class="price">' + esc(price) + "</span></div>");
      });
      if (!(data.trains || []).length) {
        html.push('<div class="trip"><div class="trip-meta">' +
          esc(data.note || "没有查到直达车次。") + "</div></div>");
      }
    } else {
      html.push('<div class="card-head"><h2>机票</h2><span class="sub">' +
        esc(data.from_city || "") + " → " + esc(data.to_city || "") +
        (data.date ? " · " + esc(data.date) : "") +
        (data.airline ? " · " + esc(data.airline) : "") + "</span></div>");
      (data.deals || []).slice(0, 6).forEach(function (deal) {
        html.push('<div class="trip-row"><span class="time">' + esc(deal.date) +
          '</span><span class="code">' + esc(deal.from_city) + " → " + esc(deal.to_city) +
          '</span><span class="price">' + money(deal.price) + "</span></div>");
      });
      if (!(data.deals || []).length) {
        html.push('<div class="trip"><div class="trip-meta">' +
          esc(data.note || "没有匹配到特价航线。注意：查不到不等于没有航班。") +
          "</div></div>");
      }
    }

    if (data.booking_url) {
      html.push('<div class="card-body"><a class="book-btn" href="' + esc(data.booking_url) +
        '" target="_blank" rel="noopener noreferrer">去官方平台购票</a>');
      if (data.booking_note) {
        html.push('<div class="disclaimer">' + esc(data.booking_note) + "</div>");
      }
      html.push("</div>");
    }

    html.push('<div class="card-foot">跳转至官方平台购票。本工具仅提供行程规划与快捷入口，' +
      "不售卖车票机票，也不代订、不支付，不持有任何订单信息。</div>");
    html.push("</section>");
    return html.join("");
  }

  /* ------------------------------------------------------------------ */
  /* 地图                                                                */
  /* ------------------------------------------------------------------ */

  function stopsOf(it) {
    var out = [];
    var order = 0;
    (it.itinerary || []).forEach(function (day) {
      var slots = day.slots || {};
      SLOTS.forEach(function (pair) {
        (slots[pair[0]] || []).forEach(function (name) {
          if (!isPlaceName(name)) return;
          out.push({ name: String(name).trim(), day: day.day, slot: pair[1], order: order++ });
        });
      });
    });
    return out;
  }

  function mapFallback(text) {
    var wrap = document.getElementById("map-wrap");
    var box = document.getElementById("map-fallback");
    var sub = document.getElementById("map-sub");
    if (wrap) wrap.style.display = "none";
    if (box) { box.style.display = ""; box.innerHTML = text; }
    if (sub) sub.textContent = "";
  }

  function syncMap() {
    var card = document.getElementById("plan-map");
    if (!card) return;

    var it = state.itinerary;
    var caption = document.getElementById("map-caption");
    var sub = document.getElementById("map-sub");

    if (!it) { card.style.display = "none"; return; }
    var stops = stopsOf(it);
    if (!stops.length) { card.style.display = "none"; return; }

    card.style.display = "";
    if (caption) caption.textContent = "点击标记可查看是第几天、哪个时段。";
    if (sub) sub.textContent = stops.length + " 个地点";

    if (!window.PlanMap || !state.mapKey) {
      mapFallback("<b>地图未启用</b><br>没有配置地图 AK。在项目根目录 .env 里填 " +
        "BAIDU_MAP_JS_AK=&lt;浏览器端 AK&gt; 后重启服务即可。<br>" +
        "行程卡片不受影响。");
      return;
    }

    var wrap = document.getElementById("map-wrap");
    var box = document.getElementById("map-fallback");

    var seq = ++syncSeq;
    var city = String(it.destination || "").trim();
    var missing = [];
    stops.forEach(function (s) {
      if (!state.coords[s.name] && !state.asked[s.name]) missing.push(s.name);
    });

    function paint() {
      if (seq !== syncSeq) return;   // 行程又变了，这一批结果已经过期
      var points = [];
      stops.forEach(function (s) {
        var c = state.coords[s.name];
        if (!c) return;
        points.push({ name: s.name, day: s.day, slot: s.slot, order: s.order,
          lat: c.lat, lng: c.lng });
      });
      if (!points.length) {
        mapFallback("<b>没有取到坐标</b><br>地图 Key 已配置，但这批地名没有解析出坐标" +
          "（可能是配额不足或地名太泛）。行程卡片不受影响。");
        return;
      }
      if (wrap) wrap.style.display = "";
      if (box) box.style.display = "none";
      window.PlanMap.setKey(state.mapKey);

      // 底图瓦片 403 时，画布上只剩"红点 + 蓝线 + 空白网格"，看起来像我们画错了。
      // 这里把它说清楚：点位与折线是好的，缺的是百度底图（AK 鉴权没通过）。
      if (window.PlanMap.onTilesFail) {
        window.PlanMap.onTilesFail(function () {
          if (!caption) return;
          caption.innerHTML = "<b>底图没加载出来</b>：红点与蓝线是正常画出的，缺的只是百度底图瓦片。" +
            "去百度地图开放平台看这把浏览器端 AK —— ① 启用服务里有没有勾「jsapi底图」" +
            "（只有这一项管底图瓦片，勾「Javascript API」只够加载 SDK、够画点线）；" +
            "② 校验方式应是「Referer 白名单」，白名单要含 " +
            location.protocol + "//" + location.host + " 或填 <code>*</code>。";
        });
      }

      window.PlanMap.update(points).then(function (ok) {
        if (seq !== syncSeq) return;
        if (!ok) {
          mapFallback("<b>地图加载失败</b><br>可能是断网、地图服务不可达，或 AK 没启用 " +
            "「Javascript API」/「jsapi底图」。<br>行程卡片照常可用。");
          return;
        }
        var lost = stops.length - points.length;
        if (caption) {
          caption.textContent = "点击标记可查看是第几天、哪个时段。" +
            (lost > 0 ? "（另有 " + lost + " 个地点没有坐标，未上图）" : "");
        }
      });
    }

    if (!missing.length) { paint(); return; }

    fetch("/api/geocode", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ city: city, places: missing })
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (seq !== syncSeq) return;
      (d.points || []).forEach(function (p) {
        state.asked[p.name] = true;
        if (p.lat != null && p.lng != null) {
          state.coords[p.name] = { lat: p.lat, lng: p.lng };
        }
      });
      (missing || []).forEach(function (n) { state.asked[n] = true; });
      paint();
    }).catch(function () {
      if (seq !== syncSeq) return;
      missing.forEach(function (n) { state.asked[n] = true; });
      mapFallback("<b>坐标服务不可用</b><br>请求 /api/geocode 失败（离线或服务异常）。<br>" +
        "行程卡片不受影响。");
    });
  }

  /* ------------------------------------------------------------------ */
  /* 渲染入口                                                            */
  /* ------------------------------------------------------------------ */

  function render() {
    ensureShell();
    var host = document.getElementById("plan-cards");
    if (!host) return;

    var html = [];
    if (state.itinerary) html.push(renderItinerary(state.itinerary));
    if (state.hotels) html.push(renderHotels(state.hotels));
    if (state.stays) html.push(renderStays(state.stays));
    state.transports.forEach(function (item) { html.push(renderTransport(item)); });

    host.innerHTML = html.join("");

    var count = 0;
    if (state.itinerary) count++;
    if (state.hotels) count++;
    if (state.stays) count++;
    count += state.transports.length;
    var badge = document.getElementById("plancount");
    if (badge) badge.textContent = count ? count + " 张卡片" : "空";

    if (!count) {
      restoreEmpty();
      return;
    }
    flashTab("plan");
    syncMap();
  }

  /* ------------------------------------------------------------------ */
  /* 吸收工具结果                                                        */
  /* ------------------------------------------------------------------ */

  function upsertTransport(kind, data) {
    var key = kind + "|" + (data.from || data.from_city || "") + "|" +
      (data.to || data.to_city || "") + "|" + (data.date || "");
    for (var i = 0; i < state.transports.length; i++) {
      if (state.transports[i].key === key) {
        state.transports[i] = { key: key, kind: kind, data: data };
        return true;
      }
    }
    state.transports.push({ key: key, kind: kind, data: data });
    if (state.transports.length > 6) state.transports.shift();
    return true;
  }

  function absorb(toolName, content) {
    var data;
    try { data = JSON.parse(content); } catch (_) { return false; }
    if (!data || typeof data !== "object") return false;

    var changed = false;

    if (toolName === "plan_itinerary" && Array.isArray(data.itinerary)) {
      state.itinerary = data;
      changed = true;

    } else if (toolName === "search_hotels" && Array.isArray(data.hotels)) {
      state.hotels = data;
      // 顺带收坐标：酒店卡片里的店名如果就是行程里的点，能省一次配额
      (data.hotels || []).forEach(function (h) {
        var c = toCoord(h.location);
        if (c && h.name) state.coords[h.name] = c;
      });
      changed = true;

    } else if (toolName === "find_stay" && Array.isArray(data.stays)) {
      state.stays = data;
      (data.stays || []).forEach(function (s) {
        var c = toCoord(s.location);
        if (c && s.name) state.coords[s.name] = c;
      });
      changed = true;

    } else if (toolName === "search_train" && Array.isArray(data.trains)) {
      changed = upsertTransport("train", data);

    } else if (toolName === "flight_deals" && Array.isArray(data.deals)) {
      changed = upsertTransport("flight", data);

    } else if (toolName === "poi_info" && data.name) {
      var point = toCoord(data.location);
      if (point) state.coords[data.name] = point;
    }

    if (changed) render();
    return changed;
  }

  /* ------------------------------------------------------------------ */
  /* 对外接口                                                            */
  /* ------------------------------------------------------------------ */

  window.PlanPanel = {
    absorb: absorb,

    setMapKey: function (key) { state.mapKey = String(key || ""); },

    hasMapKey: function () { return !!state.mapKey; },

    /** 切到"行程"页时调用：让被隐藏过的地图容器重新量尺寸。 */
    refresh: function () {
      if (window.PlanMap) window.PlanMap.refresh();
    },

    clear: function () {
      state.itinerary = null;
      state.hotels = null;
      state.stays = null;
      state.transports = [];
      state.coords = {};
      state.asked = {};
      syncSeq++;
      restoreEmpty();
    }
  };
})();
