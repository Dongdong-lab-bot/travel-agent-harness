/* 路线地图：百度 BMapGL（WebGL 版）的懒加载、定位、画线与全览。
 *
 * 为什么单独一个文件：地图实例必须活在 #tab-body 之外（那边每次切页都
 * innerHTML 重建），所以它的生命周期与选项卡渲染是两件事，混在一起必丢实例。
 *
 * 四条硬要求：
 *
 * 1. **不在页面加载时拉 SDK**：没点「路线」就不该下载几百 KB 脚本。
 * 2. **没有 Key / 断网 / SDK 超时都能降级**：地图是加分项，不能成为打开页面的前提。
 * 3. **坐标系在最后一步转换**：artifacts 里是 GCJ-02，百度底图要 BD-09；
 *    浏览器定位给的是 WGS-84，所以定位要转两步。少转一层不会报错，只会整体偏
 *    500~900 米 —— 看起来像"数据错了"。
 * 4. **先画示意线，再换成真实道路**：真实折线逐段从 /api/route_path 取，
 *    取不到就留着虚线示意，一段失败不影响其他段。
 *
 * 合规：只使用百度地图（国内持证地图源），不引入 Google / Mapbox / OSM；
 * 浮层给底部留 28px，百度 logo 与版权始终可见。
 */
(function () {
  "use strict";

  var SDK_URL = "https://api.map.baidu.com/api";
  var LOAD_TIMEOUT_MS = 10000;
  var TILES_TIMEOUT_MS = 8000;

  /* 一段真实路线要打一次 /api/route_path。百度 Web 服务上限 3 次/秒，
     一次行程十几段全并发会撞限流，所以**串行**取，并且设一个硬上限：
     超出的段保持虚线示意 —— "少画几段"比"把当天配额磨光"划算。 */
  var MAX_PATH_FETCH = 12;

  /* 段与段之间至少隔这么久。百度路线规划限 3 QPS —— **串行不等于限速**：
   * 上一段 200ms 就返回时，一秒照样能塞五六发，第四发被拒，那一段就永久
   * 停在直线示意上（失败不进缓存，而同一批数据不会再走一遍）。350ms ≈ 2.8 QPS。 */
  var PATH_GAP_MS = 350;

  /* 只有这两类失败**重试有用**：限流等一会儿就好，网络抖一下会自己恢复。
   * 其余（没 Key、没这条路、不支持）重试只是白烧配额。 */
  var PATH_RETRYABLE = { rate_limited: 1, network_error: 1 };
  var PATH_RETRY = 1;
  var PATH_RETRY_DELAY = 900;      // 百度按秒计窗口，立刻重试等于再撞一次

  var MODE = {
    driving: { color: "#1f7aec", weight: 5 },
    walking: { color: "#12a065", weight: 4 },
    transit: { color: "#8250df", weight: 4 }
  };

  var X_PI = (Math.PI * 3000) / 180;

  var sdkPromise = null;
  var map = null;
  var key = "";
  var cityName = "";              // 会话所属城市，定位失败时的最后一级兜底
  var statusCb = null;

  var st = {
    dataKey: "",
    segs: [],
    lines: [],
    casings: [],
    stops: [],
    active: -1,
    seq: 0,
    pending: null,
    msgs: []          // 本轮加载的提示流水，见 pickStatus()
  };
  var me = { bd: null, el: null, circle: null, accuracy: 0, tried: false, precise: false };

  /* 用户一旦自己拖动/缩放，就不再自动全览 —— 否则每次折线回来视野都跳一次，
     看起来像地图在抽风。 */
  var autoFit = true;
  var insetBottom = 240;          // 抽屉高度 + 余量，由 tabs.js 传进来
  var pathCache = {};             // 段 key -> [{lat,lng}]（只存点，不存 overlay）
  var ro = null;
  var roTimer = 0;
  var tilesOk = false;
  var tilesTimer = null;

  /* ------------------------------------------------------------------ */
  /* 小工具                                                              */
  /* ------------------------------------------------------------------ */

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fix(v) {
    // 6 位小数 ≈ 0.1 米；不加这一步浮点长尾会让后端缓存几乎永不命中
    return Number(v).toFixed(6);
  }

  function q(v) {
    return Number(v).toFixed(5);
  }

  var LEVEL_RANK = { error: 3, warn: 2, info: 1, "": 0 };

  function emit(level, text, key) {
    var lv = level || "";
    var msg = String(text || "");
    if (!msg) return;

    // `pick` 是"高亮第几张卡片"的内部信号，不进状态栏流水
    if (lv === "pick") {
      if (typeof statusCb === "function") statusCb({ level: lv, text: msg });
      return;
    }

    var last = st.msgs[st.msgs.length - 1];
    if (last && last.level === lv && last.text === msg) return;   // 重画时别重复刷

    st.msgs.push({ level: lv, text: msg, key: key || "" });
    if (st.msgs.length > 6) st.msgs.shift();

    if (typeof statusCb === "function") statusCb(pickStatus());
  }

  /** 撤掉某一类提示（按 `key`）。
   *
   *  定位成功时只该撤"定位不可用"，**不能顺手清空** —— 那会把同时发生的
   *  "折线没取到"一起抹掉，而那才是真正需要修的。 */
  function retract(key) {
    if (!key) return;
    var before = st.msgs.length;
    st.msgs = st.msgs.filter(function (m) { return m.key !== key; });
    if (st.msgs.length !== before && typeof statusCb === "function") statusCb(pickStatus());
  }

  /** 状态条该显示哪一条。
   *
   *  **不是"最后到的那条"** —— 一次加载里"折线没取到"会被几十毫秒之后回来的
   *  "未拿到精确定位，已显示深圳"冲掉，用户永远看不到真正的原因，排查也会被
   *  带偏（真事：绿色步行段退成直线，被读成"定位降级而已"）。
   *
   *  规则：error > warn > info，同级取最新；其余条目留在 `all` 里供展开。 */
  function pickStatus() {
    var best = null;
    for (var i = st.msgs.length - 1; i >= 0; i--) {
      var m = st.msgs[i];
      if (!best || (LEVEL_RANK[m.level] || 0) > (LEVEL_RANK[best.level] || 0)) best = m;
    }
    if (!best) return { level: "", text: "" };

    return {
      level: best.level,
      text: best.text,
      more: st.msgs.length - 1,
      all: st.msgs.slice()
    };
  }

  function container() {
    return document.getElementById("route-canvas");
  }

  /* ------------------------------------------------------------------ */
  /* 坐标转换                                                            */
  /* ------------------------------------------------------------------ */

  function gcj02ToBd09(lng, lat) {
    var z = Math.sqrt(lng * lng + lat * lat) + 0.00002 * Math.sin(lat * X_PI);
    var theta = Math.atan2(lat, lng) + 0.000003 * Math.cos(lng * X_PI);
    return {
      lng: z * Math.cos(theta) + 0.0065,
      lat: z * Math.sin(theta) + 0.006
    };
  }

  var PI = Math.PI;
  var A = 6378245.0;
  var EE = 0.00669342162296594323;

  function outOfChina(lng, lat) {
    return !(lng > 73.66 && lng < 135.05 && lat > 3.86 && lat < 53.55);
  }

  function transformLat(x, y) {
    var ret = -100 + 2 * x + 3 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
    ret += ((20 * Math.sin(6 * x * PI) + 20 * Math.sin(2 * x * PI)) * 2) / 3;
    ret += ((20 * Math.sin(y * PI) + 40 * Math.sin((y / 3) * PI)) * 2) / 3;
    ret += ((160 * Math.sin((y / 12) * PI) + 320 * Math.sin((y * PI) / 30)) * 2) / 3;
    return ret;
  }

  function transformLng(x, y) {
    var ret = 300 + x + 2 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
    ret += ((20 * Math.sin(6 * x * PI) + 20 * Math.sin(2 * x * PI)) * 2) / 3;
    ret += ((20 * Math.sin(x * PI) + 40 * Math.sin((x / 3) * PI)) * 2) / 3;
    ret += ((150 * Math.sin((x / 12) * PI) + 300 * Math.sin((x / 30) * PI)) * 2) / 3;
    return ret;
  }

  /** 浏览器定位（WGS-84）-> 国测局坐标（GCJ-02）。出海就原样返回。 */
  function wgs84ToGcj02(lng, lat) {
    if (outOfChina(lng, lat)) return { lng: lng, lat: lat };
    var dLat = transformLat(lng - 105, lat - 35);
    var dLng = transformLng(lng - 105, lat - 35);
    var radLat = (lat / 180) * PI;
    var magic = Math.sin(radLat);
    magic = 1 - EE * magic * magic;
    var sqrtMagic = Math.sqrt(magic);
    dLat = (dLat * 180) / (((A * (1 - EE)) / (magic * sqrtMagic)) * PI);
    dLng = (dLng * 180) / ((A / sqrtMagic) * Math.cos(radLat) * PI);
    return { lng: lng + dLng, lat: lat + dLat };
  }

  /** GCJ-02 的 (lat,lng) -> BMapGL 能吃的点。
   *  **BMapGL.Point 是 (经度, 纬度)**，与腾讯 LatLng 相反；弄反了地图会飞到南半球。
   *  所有 Point 都从这里出，调用点不许手写 BMapGL.Point。 */
  function toPoint(lat, lng) {
    var c = gcj02ToBd09(Number(lng), Number(lat));
    return new BMapGL.Point(c.lng, c.lat);
  }

  /* ------------------------------------------------------------------ */
  /* SDK 与实例                                                          */
  /* ------------------------------------------------------------------ */

  function readKey() {
    var s = window.App && window.App.S && window.App.S.state;
    return (s && s.map_key) || "";
  }

  function loadSdk() {
    if (window.BMapGL) return Promise.resolve();
    if (sdkPromise) return sdkPromise;
    if (!key) return Promise.reject(new Error("no-key"));

    sdkPromise = new Promise(function (resolve, reject) {
      var settled = false;
      var timer = setTimeout(function () {
        if (settled) return;
        settled = true;
        sdkPromise = null;              // 允许下次重试（网络恢复后还能画出来）
        reject(new Error("timeout"));
      }, LOAD_TIMEOUT_MS);

      window.__bmapglReady = function () {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve();
      };

      var script = document.createElement("script");
      script.src =
        SDK_URL +
        "?v=3.0&type=webgl&ak=" +
        encodeURIComponent(key) +
        "&callback=__bmapglReady";
      script.onerror = function () {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        sdkPromise = null;
        reject(new Error("load-error"));
      };
      document.head.appendChild(script);
    });

    return sdkPromise;
  }

  /** 底图弱化：网约车应用的底图都是低饱和的，POI 标注少、道路像纸。
   *  样式接口需要合法 styleJson 与对应权限，失败就走默认底图 ——
   *  **绝不能因为"样式没设上"而影响画线**。 */
  /* 底图样式（V2）。三条硬约束，踩过一次都得重来：
   *   1. 颜色必须 8 位 `#RRGGBBAA` —— 6 位会被**静默忽略**，规则等于没写；
   *   2. V2 没有 `poi` 这个要素，只有 `poilabel`；
   *   3. 道路按等级拆开（highway / arterial / local …），一个 `road` 管不了全城。
   *
   * 取舍是"半开"：POI 图标和文字**都留着**（认路全靠它），只把彩色气泡压成灰字、
   * 底图提亮，让三条路线仍然是视野里最跳的那一层。 */
  function applyStyle() {
    if (!map) return;
    var json = [
      // 面：提亮，给彩色路线留对比
      { featureType: "background", elementType: "geometry", stylers: { color: "#f5f7faff" } },
      { featureType: "land", elementType: "geometry", stylers: { color: "#f8fafcff" } },
      { featureType: "water", elementType: "geometry", stylers: { color: "#d9e8f7ff" } },
      { featureType: "green", elementType: "geometry", stylers: { color: "#e8f1e6ff" } },
      { featureType: "scenicspots", elementType: "geometry", stylers: { color: "#e4f0e7ff" } },
      { featureType: "education", elementType: "geometry", stylers: { color: "#eff4faff" } },
      { featureType: "medical", elementType: "geometry", stylers: { color: "#fbededff" } },

      // 建筑：z≥15 才出现，但正是"看得出这是一条街"的关键
      { featureType: "building", elementType: "geometry.fill", stylers: { color: "#ecf0f6ff" } },
      { featureType: "building", elementType: "geometry.stroke", stylers: { color: "#dde4edff" } },

      // 道路分等级，才有主次，不再是一坨白
      { featureType: "highway", elementType: "geometry.fill", stylers: { color: "#ffe6a8ff" } },
      { featureType: "highway", elementType: "geometry.stroke", stylers: { color: "#f0cf82ff" } },
      { featureType: "cityhighway", elementType: "geometry.fill", stylers: { color: "#ffeec6ff" } },
      { featureType: "nationalway", elementType: "geometry.fill", stylers: { color: "#ffeec6ff" } },
      { featureType: "provincialway", elementType: "geometry.fill", stylers: { color: "#fff3d8ff" } },
      { featureType: "arterial", elementType: "geometry.fill", stylers: { color: "#ffffffff" } },
      { featureType: "arterial", elementType: "geometry.stroke", stylers: { color: "#e6ebf3ff" } },
      { featureType: "tertiaryway", elementType: "geometry.fill", stylers: { color: "#ffffffff" } },
      { featureType: "fourlevelway", elementType: "geometry.fill", stylers: { color: "#ffffffff" } },
      { featureType: "local", elementType: "geometry.fill", stylers: { color: "#ffffffff" } },

      // 轨道：地铁线是"我在哪一站"最直观的参照
      { featureType: "railway", elementType: "geometry", stylers: { color: "#ccd4dfff", weight: "2" } },
      { featureType: "subway", elementType: "geometry", stylers: { color: "#c4d2e6ff", weight: "2" } },
      { featureType: "subwaystation", elementType: "geometry", stylers: { color: "#b7c7ddff" } },

      // 文字统一带白描边，压在彩色路线上也认得出
      { featureType: "city", elementType: "labels.text.fill", stylers: { color: "#2f3a48ff" } },
      { featureType: "districtlabel", elementType: "labels.text.fill", stylers: { color: "#4a5563ff" } },
      { featureType: "districtlabel", elementType: "labels.text.stroke", stylers: { color: "#ffffffff" } },
      { featureType: "town", elementType: "labels.text.fill", stylers: { color: "#5c6773ff" } },
      { featureType: "road", elementType: "labels.text.fill", stylers: { color: "#8a94a3ff" } },
      { featureType: "road", elementType: "labels.text.stroke", stylers: { color: "#ffffffff" } },

      // POI：**放回来，但压色**。图标保留（一眼认出是商场还是公园），
      // 文字统一成灰，免得比我们画的站点名还抢眼
      { featureType: "poilabel", elementType: "labels.icon", stylers: { visibility: "on" } },
      { featureType: "poilabel", elementType: "labels.text.fill", stylers: { color: "#667182ff" } },
      { featureType: "poilabel", elementType: "labels.text.stroke", stylers: { color: "#ffffffff" } },
      { featureType: "scenicspotslabel", elementType: "labels.text.fill", stylers: { color: "#2f7a4dff" } },
      { featureType: "scenicspotslabel", elementType: "labels.text.stroke", stylers: { color: "#ffffffff" } },
      { featureType: "businesstowerlabel", elementType: "labels.text.fill", stylers: { color: "#7c8595ff" } },
      { featureType: "companylabel", elementType: "labels.text.fill", stylers: { color: "#8b93a1ff" } },
      { featureType: "airportlabel", elementType: "all", stylers: { visibility: "on" } },
      { featureType: "transportationlabel", elementType: "all", stylers: { visibility: "on" } }
    ];
    try {
      map.setMapStyleV2({ styleJson: json });
    } catch (e) { /* 默认底图 */ }
  }

  /* POI / 楼块的**内容开关**。它和样式表是两套独立面板：
   * 样式表管"长什么样"，这里管"展不展出来"。之前 POI 全关，
   * 底图就只剩路网，用户认不出"这是哪"——所以两边都得开。 */
  function applyDisplay() {
    if (!map || !map.setDisplayOptions) return;
    try {
      map.setDisplayOptions({
        poi: true,
        poiIcon: true,
        poiText: true,
        building: true,
        labelMargin: 6        // 标注间距，防止文字挤成一团
      });
    } catch (e) { /* 老版本没有这个接口，靠样式表兜着 */ }
  }

  function ensureMap() {
    var el = container();
    // 容器在 display:none / 未布局时宽度是 0，此时初始化会得到一张永远空白的画布
    if (!el || !el.offsetWidth) return null;
    if (map) return map;

    map = new BMapGL.Map(el, { enableMapClick: false });

    var home = { lng: 108.95, lat: 34.27 };
    map.centerAndZoom(toPoint(home.lat, home.lng), 5);

    try { map.enableScrollWheelZoom(true); } catch (e) { /* ignore */ }
    try { map.setMinZoom(5); map.setMaxZoom(19); } catch (e) { /* ignore */ }

    try {
      map.addEventListener("dragstart", function () { autoFit = false; });
    } catch (e) { /* ignore */ }

    // 蓝点是 DOM 层，地图一动就要重新钉位置
    ["moveend", "zoomend", "moving", "zooming"].forEach(function (name) {
      try { map.addEventListener(name, syncMe); } catch (e) { /* 个别版本没有这些事件 */ }
    });

    try {
      map.addEventListener("tilesloaded", function () {
        tilesOk = true;
        if (tilesTimer) { clearTimeout(tilesTimer); tilesTimer = null; }
      });
    } catch (e) { /* 个别版本没有这个事件：退化成"不告警" */ }

    applyStyle();
    applyDisplay();
    observe();
    window.addEventListener("resize", function () { resize(); });
    return map;
  }

  function resize() {
    if (!map) return;
    try { map.resize(); } catch (e) { /* ignore */ }
  }

  /** 拖分隔条只改 CSS 变量，不触发 window.resize；移动端抽屉是 transform，
   *  尺寸也不变。所以必须盯容器本身。 */
  function observe() {
    if (ro || typeof ResizeObserver === "undefined") return;
    var host = document.getElementById("panel-body");
    if (!host) return;
    ro = new ResizeObserver(function () {
      clearTimeout(roTimer);
      roTimer = setTimeout(function () {
        var el = container();
        if (!el || !el.offsetWidth) return;      // 面板收起/抽屉关闭：什么都别做
        if (!map && st.pending) { show(st.pending); return; }
        resize();
      }, 140);
    });
    ro.observe(host);
  }

  /* ------------------------------------------------------------------ */
  /* 我的位置                                                            */
  /* ------------------------------------------------------------------ */

  /* 我的位置画成一层普通的 DOM（`#route-overlay` 里的 .me-dot），坐标由
     `map.pointToPixel()` 换算。
     为什么不用 BMapGL.Label / Marker：实测（2026-11-17）Label 被 removeOverlay 后
     DOM 仍留在图上，重画几轮会叠出多个蓝点；Marker 的 `icon` 在这版 SDK 里也没
     渲染出来（div 有尺寸、无内容）。DOM 层反而最稳，还能直接用 CSS 做呼吸光圈。 */
  function ensureMeEl() {
    if (me.el && me.el.isConnected) return me.el;
    var host = document.getElementById("route-overlay");
    if (!host) return null;
    me.el = document.createElement("div");
    me.el.className = "me-dot";
    me.el.setAttribute("aria-hidden", "true");
    host.appendChild(me.el);
    return me.el;
  }

  /** 地图移动/缩放后把蓝点钉回正确像素。 */
  function syncMe() {
    var el = ensureMeEl();
    if (!el) return;
    if (!map || !me.bd) { el.style.display = "none"; return; }
    var px = null;
    try { px = map.pointToPixel(me.bd); } catch (e) { px = null; }
    if (!px) { el.style.display = "none"; return; }
    el.style.display = "";
    el.style.transform = "translate(" + Math.round(px.x) + "px," + Math.round(px.y) + "px)";
  }

  function placeMe() {
    if (!map || !me.bd) return;
    syncMe();

    if (me.accuracy && me.accuracy > 20) {
      try {
        if (!me.circle) {
          me.circle = new BMapGL.Circle(me.bd, me.accuracy, {
            strokeColor: "#1f7aec", strokeWeight: 1, strokeOpacity: 0.4,
            fillColor: "#1f7aec", fillOpacity: 0.08
          });
          map.addOverlay(me.circle);
        } else {
          me.circle.setCenter(me.bd);
          me.circle.setRadius(me.accuracy);
        }
      } catch (e) { me.circle = null; }
    }
  }

  /** IP 级兜底：拿不到精确位置时至少落在"所在城市"，不是全国地图。
   *  4 秒拿不到就放弃 —— 这个接口偶发不回调，等下去会让"定位中"永远不结束。 */
  function localCity() {
    return new Promise(function (resolve) {
      var done = false;
      var timer = setTimeout(function () {
        if (done) return;
        done = true;
        resolve(null);
      }, 4000);

      try {
        if (!window.BMapGL || !BMapGL.LocalCity) {
          clearTimeout(timer);
          resolve(null);
          return;
        }
        new BMapGL.LocalCity().get(function (r) {
          if (done) return;
          done = true;
          clearTimeout(timer);
          resolve(r && r.center ? new BMapGL.Point(r.center.lng, r.center.lat) : null);
        });
      } catch (e) {
        clearTimeout(timer);
        resolve(null);
      }
    });
  }

  /** 城市中心：**先问服务端**。
   *
   *  服务端走 Web 服务 AK（稳定、结果与用户无关还能缓存）；SDK 的
   *  ``Geocoder().getPoint()`` 依赖浏览器 AK 上勾了「地理编码」权限，实测某些 AK
   *  上回调根本不回来 —— 只能超时兜住，白等 4 秒。所以它退成第二选择。 */
  function cityCenter() {
    if (!cityName) return Promise.resolve(null);
    return fetchCity(cityName).then(function (p) {
      return p || sdkCityCenter(cityName);
    });
  }

  function fetchCity(name) {
    var url = "/api/city_center?name=" + encodeURIComponent(name);
    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) {
        if (!data || !data.ok) return null;
        // 服务端给的是 GCJ-02，与 artifacts 同源，这里统一转一次 BD-09
        return toPoint(data.lat, data.lng);
      })
      .catch(function () { return null; });
  }

  function sdkCityCenter(name) {
    return new Promise(function (resolve) {
      var done = false;
      var timer = setTimeout(function () {
        if (done) return;
        done = true;
        resolve(null);
      }, 4000);
      try {
        if (!window.BMapGL || !BMapGL.Geocoder) {
          clearTimeout(timer);
          resolve(null);
          return;
        }
        new BMapGL.Geocoder().getPoint(
          name,
          function (p) {
            if (done) return;
            done = true;
            clearTimeout(timer);
            resolve(p || null);
          },
          name
        );
      } catch (e) {
        clearTimeout(timer);
        resolve(null);
      }
    });
  }

  function cityFallback() {
    if (me.bd) { me.tried = true; return Promise.resolve(me.bd); }

    return localCity().then(function (p) {
      if (p) {
        me.bd = p;
        me.tried = true;
        me.precise = false;
        placeMe();
        if (!st.segs.length) { try { map.centerAndZoom(me.bd, 12); } catch (e) { /* ignore */ } }
        emit("info", "未拿到精确定位，已按「所在城市」显示", "locate");
        return me.bd;
      }

      return cityCenter().then(function (p2) {
        if (!p2) { me.tried = true; return null; }
        me.bd = p2;
        me.tried = true;
        me.precise = false;
        placeMe();
        if (!st.segs.length) { try { map.centerAndZoom(me.bd, 11); } catch (e) { /* ignore */ } }
        emit("info", "未拿到精确定位，已显示「" + cityName + "」", "locate");
        return me.bd;
      });
    });
  }

  /** 兜底来的点是"城市中心"，用街道级视野只会停在那座城市的某个路口，
   *  看起来像定到了错地方。精确坐标才给 15。 */
  function zoomFor() { return me.precise ? 15 : 11; }

  function locate(force) {
    if (!map) return Promise.resolve(null);
    if (!force && me.tried) {
      if (!st.segs.length && me.bd) { try { map.centerAndZoom(me.bd, zoomFor()); } catch (e) { /* ignore */ } }
      return Promise.resolve(me.bd);
    }

    if (!navigator.geolocation) return cityFallback();

    return new Promise(function (resolve) {
      var done = false;
      var timer = setTimeout(function () {
        if (done) return;
        done = true;
        resolve(cityFallback());
      }, 9000);

      navigator.geolocation.getCurrentPosition(
        function (pos) {
          if (done) return;
          done = true;
          clearTimeout(timer);
          var g = wgs84ToGcj02(pos.coords.longitude, pos.coords.latitude);
          me.bd = toPoint(g.lat, g.lng);
          me.accuracy = pos.coords.accuracy || 0;
          me.tried = true;
          me.precise = true;
          placeMe();
          if (!st.segs.length) { try { map.centerAndZoom(me.bd, 15); } catch (e) { /* ignore */ } }
          retract("locate");
          resolve(me.bd);
        },
        function () {
          if (done) return;
          done = true;
          clearTimeout(timer);
          // 拒绝授权、非 HTTPS（内网 IP）、超时都走这里 —— 文案不能写"你拒绝了"
          resolve(cityFallback());
        },
        { enableHighAccuracy: false, timeout: 8000, maximumAge: 60000 }
      );
    });
  }

  /* ------------------------------------------------------------------ */
  /* 绘制                                                                */
  /* ------------------------------------------------------------------ */

  function addLabel(html, point, offset, style) {
    var label = new BMapGL.Label(html, { position: point, offset: offset });
    label.setStyle(style);
    try { map.addOverlay(label); } catch (e) { return null; }
    st.stops.push(label);
    return label;
  }

  /** 一次绘制的全部节点（按出现顺序去重），用于"起 / 1 / 2 / 终"编号。 */
  function collectNodes(segs) {
    var out = [];
    var seen = {};
    segs.forEach(function (s) {
      [s.from, s.to].forEach(function (p) {
        if (!p) return;
        var k = q(p.lat) + "," + q(p.lng);
        if (seen[k]) return;
        seen[k] = true;
        out.push(p);
      });
    });
    return out;
  }

  /** 清理路线相关的 overlay。
   *  **不动"我的位置"**：它在整张地图里只有一个，清掉再补会重复（Label/Marker
   *  被 clearOverlays 移除后重新 add，DOM 可能残留）。它只更新位置。 */
  function clearAllOverlays() {
    if (!map) return;
    st.stops.forEach(function (o) { try { map.removeOverlay(o); } catch (e) { /* ignore */ } });
    st.lines.forEach(function (o) { try { map.removeOverlay(o); } catch (e) { /* ignore */ } });
    st.casings.forEach(function (o) { try { map.removeOverlay(o); } catch (e) { /* ignore */ } });
    st.stops = [];
    st.lines = [];
    st.casings = [];
  }

  function drawAll() {
    if (!map) return;
    clearAllOverlays();

    placeMe();          // 位置已知就补上；已存在则只更新坐标

    // 站点标记：起点绿、终点橙、中间带序号
    var nodes = collectNodes(st.segs);
    nodes.forEach(function (p, i) {
      var isStart = i === 0;
      var isEnd = i === nodes.length - 1 && nodes.length > 1;
      var text = isStart ? "起" : isEnd ? "终" : String(i + 1);
      var cls = "route-stop" + (isEnd ? " end" : isStart ? " start" : "");
      addLabel(
        '<span class="' + cls + '">' + esc(text) + "</span>",
        toPoint(p.lat, p.lng),
        new BMapGL.Size(-11, -11),
        { border: "0", background: "transparent", padding: "0" }
      );
      // 名字放到序号圆点**右侧**，不放在正下方：百度自己的 POI 文字
      // 一律压在点位正下方，放同一个位置必然撞字（景点/商场尤其密）。
      addLabel(
        esc(p.name || ""),
        toPoint(p.lat, p.lng),
        new BMapGL.Size(4, -8),
        {
          border: "0", background: "transparent", padding: "0",
          // 比 POI（#667182 常规字重）再深一号、再厚一层白描边，
          // 让"路线上的这个点"和"底图上的那个地方"在视觉上分得开。
          color: "#33404f", fontSize: "11px", fontWeight: "600",
          whiteSpace: "nowrap", textAlign: "left", width: "140px",
          textShadow: "0 0 2px #fff, 0 1px 2px #fff, 0 -1px 2px #fff, 0 0 6px #fff"
        }
      );
    });

    st.segs.forEach(function (seg, i) {
      var style = MODE[seg.mode] || MODE.driving;
      var pts = pathCache[seg.key];
      var real = !!(pts && pts.length >= 2);
      var points = real
        ? pts.map(function (p) { return toPoint(p.lat, p.lng); })
        : [toPoint(seg.from.lat, seg.from.lng), toPoint(seg.to.lat, seg.to.lng)];
      var dashed = !real || seg.mode === "transit";

      // 描边：下层宽而浅、上层窄而深。导航软件那种"路线包边"就是两条线叠出来的。
      if (!dashed) {
        var casing = new BMapGL.Polyline(points, {
          strokeColor: "#ffffff",
          strokeWeight: style.weight + 5,
          strokeOpacity: 0.9,
          strokeStyle: "solid"
        });
        try { map.addOverlay(casing); } catch (e) { casing = null; }
        st.casings[i] = casing;
      }

      var line = new BMapGL.Polyline(points, {
        strokeColor: style.color,
        strokeWeight: dashed ? 3 : style.weight,
        strokeOpacity: dashed ? 0.45 : 0.95,
        strokeStyle: dashed ? "dashed" : "solid"
      });
      try {
        line.addEventListener("click", function () { emit("pick", String(i)); });
      } catch (e) { /* ignore */ }
      try { map.addOverlay(line); } catch (e) { return; }
      st.lines[i] = line;
    });

    applyActive();
  }

  function applyActive() {
    st.lines.forEach(function (line, i) {
      var on = st.active < 0 || st.active === i;
      var base = (MODE[(st.segs[i] || {}).mode] || MODE.driving).weight;
      try {
        line.setStrokeOpacity(on ? (i === st.active ? 1 : 0.95) : 0.2);
        line.setStrokeWeight(i === st.active ? base + 3 : base);
      } catch (e) { /* ignore */ }
      var casing = st.casings[i];
      if (casing) {
        try { casing.setStrokeOpacity(on ? 0.9 : 0.15); } catch (e) { /* ignore */ }
      }
    });
  }

  function pathPoints() {
    var pts = [];
    st.segs.forEach(function (seg) {
      var cached = pathCache[seg.key];
      if (cached) {
        cached.forEach(function (p) { pts.push(toPoint(p.lat, p.lng)); });
      } else {
        pts.push(toPoint(seg.from.lat, seg.from.lng), toPoint(seg.to.lat, seg.to.lng));
      }
    });
    return pts;
  }

  function fitAll() {
    if (!map) return;
    var pts = pathPoints();
    if (!pts.length) {
      if (me.bd) { try { map.centerAndZoom(me.bd, 15); } catch (e) { /* ignore */ } }
      return;
    }
    autoFit = true;
    // 下方留出抽屉高度，否则"整条路线"有一半压在卡片底下
    var margins = [56, 24, Math.round(insetBottom) + 40, 24];
    try {
      map.setViewport(pts, { margins: margins });
    } catch (e) {
      try { map.setViewport(pts); } catch (e2) { /* ignore */ }
    }
  }

  function focusSegment(i) {
    var line = st.lines[i];
    if (!map || !line) return;
    st.active = i;
    applyActive();
    autoFit = false;
    var pts;
    try { pts = line.getPath(); } catch (e) { pts = null; }
    if (!pts || !pts.length) return;
    try {
      map.setViewport(pts, { margins: [56, 24, Math.round(insetBottom) + 40, 24] });
    } catch (e) { /* ignore */ }
  }

  /* ------------------------------------------------------------------ */
  /* 真实折线                                                            */
  /* ------------------------------------------------------------------ */

  /** 取一段折线。返回 `{points, reason}`。
   *  失败也把 `reason` 带出来 —— 外层既要知道"重试有没有用"，也要能把真实
   *  原因报给用户；只返回 `null` 的话这两件事都做不到。 */
  function fetchPath(seg) {
    var url =
      "/api/route_path?mode=" + encodeURIComponent(seg.mode) +
      "&from=" + encodeURIComponent(fix(seg.from.lat) + "," + fix(seg.from.lng)) +
      "&to=" + encodeURIComponent(fix(seg.to.lat) + "," + fix(seg.to.lng));

    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) return { points: null, reason: "http_" + res.status };
        return res.json();
      })
      .then(function (data) {
        if (!data) return { points: null, reason: "unexpected_response" };
        if (data.ok && Array.isArray(data.points) && data.points.length >= 2) {
          return { points: data.points, reason: "" };
        }
        return {
          points: null,
          reason: data.reason || "unexpected_response",
          error: data.error
        };
      })
      .catch(function () { return { points: null, reason: "network_error" }; });
  }

  /** 取一段折线，限流/断网时补一次。
   *  退避 900ms 是因为百度按秒计窗口 —— 立刻重试等于在同一个窗口里再撞一次。 */
  function fetchPathWithRetry(seg, left) {
    return fetchPath(seg).then(function (out) {
      if (out.points || !left || !PATH_RETRYABLE[out.reason]) return out;
      return new Promise(function (resolve) {
        setTimeout(function () {
          resolve(fetchPathWithRetry(seg, left - 1));
        }, PATH_RETRY_DELAY);
      });
    });
  }

  function reasonText(reason, message) {
    if (reason === "no_key") return "折线源未配置，地图显示的是示意连线";
    if (reason === "rate_limited") return "请求太密被地图服务限流，稍等会自动恢复";
    if (reason === "quota_exhausted") return "地图配额用尽，今天只能显示示意连线";
    if (reason === "config_error") return "地图 AK 配置有问题（服务未开通或白名单不符）";
    if (reason === "rejected") return "地图服务拒绝了这两个坐标";
    if (reason === "unsupported") return message || "这种出行方式没有折线，已用直线示意";
    if (reason === "network_error") return "路线服务暂时连不上，已用直线示意";
    if (reason === "no_geometry") return "有一段没有可通行道路，已用直线示意";
    return message || "真实路线没取到，已用直线示意";
  }

  /** 一批段全取完再汇总报**一次** —— 每段喊一句会把状态条刷成瀑布，
   *  而且用户真正需要知道的是"哪一类原因、影响几段"。 */
  function reportPathFailures(items) {
    var count = {};
    items.forEach(function (it) {
      count[it.reason] = (count[it.reason] || 0) + 1;
    });

    var reasons = Object.keys(count);
    var detail =
      reasons.length === 1
        ? reasonText(reasons[0], items[0].error)
        : reasons.map(function (r) { return reasonText(r); }).join(" / ");

    emit("warn", items.length + " 段路只能画直线：" + detail);
  }

  function upgradePaths(seq) {
    var todo = [];
    st.segs.forEach(function (seg) {
      if (seg.mode === "transit") return;      // 公交只有换乘汇总，没有几何
      if (pathCache[seg.key]) return;
      todo.push(seg);
    });
    todo = todo.slice(0, MAX_PATH_FETCH);
    if (!todo.length) return;

    var failed = [];

    // 串行 **+ 定间隔**：先画出来的段先显示，且真的压住百度的 3 QPS。
    // 只串行不限速的话，上一段 200ms 返回，一秒照样能打五六发。
    (function step(k) {
      if (st.seq !== seq) return;                   // 数据已经换了，这批作废
      if (k >= todo.length) {
        if (failed.length) reportPathFailures(failed);
        return;
      }

      var seg = todo[k];
      fetchPathWithRetry(seg, PATH_RETRY).then(function (out) {
        if (st.seq !== seq) return;

        if (out.points) {
          pathCache[seg.key] = out.points;
          drawAll();                                // 只重画，**不重新定位**
        } else {
          failed.push({ reason: out.reason, error: out.error });
        }

        if (k + 1 >= todo.length) {
          if (failed.length) reportPathFailures(failed);
          return;
        }
        setTimeout(function () { step(k + 1); }, PATH_GAP_MS);
      });
    })(0);
  }

  /* ------------------------------------------------------------------ */
  /* 对外接口                                                            */
  /* ------------------------------------------------------------------ */

  /** 底图 8 秒没出来就提示一次。
   *  瓦片被 403 拒绝时 `tilesloaded` **永远不会触发**，用户看到的是"有点有线、
   *  底下一片空白网格"，看起来像我们画错了 —— 必须自己解释一句。 */
  function watchTiles() {
    if (tilesOk || tilesTimer) return;
    tilesTimer = setTimeout(function () {
      tilesTimer = null;
      if (tilesOk) return;
      emit(
        "warn",
        "底图瓦片没加载出来：点与线是正常的，缺的只是百度底图。" +
          "去开放平台看浏览器端 AK ① 有没有勾「jsapi底图」，② Referer 白名单是否放行本站。"
      );
    }, TILES_TIMEOUT_MS);
  }

  function show(payload) {
    var segs = (payload && payload.segments) || [];
    var dataKey = (payload && payload.dataKey) || "";

    if (payload && payload.city) cityName = String(payload.city).trim();

    if (!key) key = readKey();
    if (!key) {
      emit("warn", "地图未配置（缺少浏览器端 AK）。分段信息仍可查看。");
      return Promise.resolve({ ok: false, reason: "no_key" });
    }

    return loadSdk()
      .then(function () {
        if (!ensureMap()) {
          st.pending = payload;
          return { ok: false, reason: "not_visible" };
        }
        st.pending = null;

        // 同一批数据：只校正尺寸，不重绘、不跳视野
        if (dataKey && dataKey === st.dataKey && st.segs.length === segs.length) {
          resize();
          // 城市/定位晚到（先点路线页、后打开会话）时补一次；试过就不再试
          if (!me.bd && !me.tried) locate(false);
          return { ok: true, reused: true };
        }

        // 新数据 = 新一轮提示。上一批的"折线没取到"不能挂在新路线上
        st.msgs = [];
        if (typeof statusCb === "function") statusCb(pickStatus());

        st.dataKey = dataKey;
        st.segs = segs;
        st.active = -1;
        st.seq += 1;

        drawAll();
        if (segs.length) fitAll();

        // 蓝点在后台补，不抢视野；两级别都失败才提示
        locate(false).then(function (p) {
          if (!p && !segs.length) {
            emit("info", "定位不可用：允许浏览器定位后，点左上角「定位」可重试", "locate");
          }
        });
        watchTiles();
        upgradePaths(st.seq);
        return { ok: true };
      })
      .catch(function () {
        emit("warn", "地图脚本加载失败：可能是断网，或浏览器端 AK 的 Referer 白名单没放行本页。");
        return { ok: false, reason: "sdk" };
      });
  }

  window.RouteMap = {
    setKey: function (k) {
      key = String(k || "");
      return !!key;
    },

    hasKey: function () { return !!(key || readKey()); },

    /** 只读诊断：当前中心与级别（验收脚本据此判断"有没有掉到全国视图"）。 */
    view: function () {
      if (!map) return null;
      var c = map.getCenter();
      return { lat: c.lat, lng: c.lng, zoom: map.getZoom() };
    },

    /** 会话城市：最后一级兜底用。
     *  这里**只记名字**，不自己发起定位 —— 一次 show 只该有一次定位，否则两个
     *  兜底链会互相覆盖状态栏文案（"未配置"被"已显示某城市"冲掉就是这么来的）。 */
    setCity: function (c) {
      cityName = String(c || "").trim();
      return cityName;
    },

    /** segments: [{key, from:{name,lat,lng}, to:{...}, mode}] */
    show: show,

    focusSegment: focusSegment,
    fitAll: fitAll,

    locate: function () {
      return locate(true).then(function (p) {
        if (p && map) { autoFit = false; try { map.centerAndZoom(p, zoomFor()); } catch (e) { /* ignore */ } }
        return p;
      });
    },

    /** 抽屉高度变化：只改视野留白，不动容器尺寸（resize 会造成抖动） */
    setBottomInset: function (px) {
      var v = Number(px) || 0;
      if (v <= 0) return;
      if (Math.abs(v - insetBottom) < 2) return;
      insetBottom = v;
      if (autoFit) fitAll();
    },

    onStatus: function (cb) { statusCb = cb; },

    refresh: function () {
      if (!map) { if (st.pending) show(st.pending); return; }
      resize();
    },

    clear: function () {
      st.dataKey = "";
      st.segs = [];
      st.lines = [];
      st.casings = [];
      st.stops = [];
      st.active = -1;
      st.seq += 1;
      st.pending = null;
      pathCache = {};
      autoFit = true;
      if (map) {
        // 换会话时连"我的位置"一起清掉：下一个会话重新定位，避免旧点留着
        if (me.circle) { try { map.removeOverlay(me.circle); } catch (e) { /* ignore */ } }
      }
      if (me.el && me.el.parentNode) me.el.parentNode.removeChild(me.el);
      me.el = null;
      me.circle = null;
      me.bd = null;
      me.tried = false;
      me.precise = false;
      st.msgs = [];
      if (typeof statusCb === "function") statusCb({ level: "", text: "" });
    },

    tilesLoaded: function () { return tilesOk; },
    /** 供调试/用例看：当前位置拿到了没。 */
    hasLocation: function () { return !!me.bd; },
    toBd09: gcj02ToBd09,
    wgs84ToGcj02: wgs84ToGcj02
  };
})();
