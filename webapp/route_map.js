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
 * 5. **一段交通方式一条线、一个颜色**：步行绿、驾车蓝、公交紫、地铁橙、
 *    高铁玫红、航班青。市内公交从 /api/transit_path 拿逐段几何后拆开画，
 *    沿线站点打点、换乘打环点。
 * 6. **跨城不取地图厂商的铁路/航路**：高铁与航班的线路几何没有任何可靠来源
 *    （腾讯的公交库在跨城时会给城际铁路，画出来是市内地铁的形状）。所以跨城段
 *    改问 /api/intercity：站点取自 12306 / 机场 POI，中间**只连一条直线**，
 *    两端各接一段真实的市内公交路线 —— 地图上是"起点 → 高铁站 → 高铁站 → 终点"
 *    完整的三段，而不是一条悬在两城之间的线。
 * 7. **标签是 DOM 不是 Label**：BMapGL.Label 被 removeOverlay 后 div 会残留，
 *    重画几次就叠出好几个同样的标签。DOM + pointToPixel 才是这版 SDK 的正解。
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

  /* 每段一种交通方式一个颜色。**颜色本身是信息**：同一条行程里蓝的是车、
     绿的是走、橙的是地铁、玫红的是高铁、青的是航班 —— 用户扫一眼就知道
     "哪一段要坐车、哪一段要走路"，不用去读卡片。
     数值取的是能在一张偏白的底图上都能分清、又不会被 3D 楼块吃掉的色相。 */
  var MODE = {
    driving: { color: "#1f7aec", weight: 5 },   // 驾车
    walking: { color: "#12a065", weight: 4 },   // 步行
    riding: { color: "#0ca678", weight: 4 },    // 骑行
    transit: { color: "#8250df", weight: 4 },   // 公交（没有逐段几何时的兜底色）
    rail: { color: "#c2255c", weight: 5 },      // 高铁 / 城际
    flight: { color: "#0891b2", weight: 5 }     // 航班
  };

  /* 一段公交方案里的**每一小段**各自上色：走一段、坐一站、再换乘。
     与上面的 MODE 分开是因为它们回答两个不同的问题 —— MODE 是"这段路怎么走"
     （一个 artifact 一种方式），LEG 是"这趟车由哪几种方式拼起来"。 */
  var LEG = {
    walk: { color: "#12a065", weight: 3 },      // 接驳步行：细一档，不抢主线
    bus: { color: "#8250df", weight: 5 },       // 公交
    subway: { color: "#e8590c", weight: 5 },    // 地铁
    rail: { color: "#c2255c", weight: 5 },      // 高铁 / 城际
    flight: { color: "#0891b2", weight: 5 }     // 航班
  };

  /* 跨城的方式：**中间那段只连直线**。
   *
   * 不是因为"取不到几何就凑合"，而是因为跨城铁路/航路本来就没有可靠数据源：
   * 腾讯的公交库在跨城时会返回城际铁路（画出来是市内地铁的形状），百度只给
   * 距离耗时。用户要看的是"从深圳北到北京西"，不是"铁轨怎么拐弯"。
   * 站点与时刻改由 /api/intercity 取自 12306，两端接驳仍是真实公交几何。 */
  var STRAIGHT_MODES = { rail: 1, flight: 1 };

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
  /* 公交的逐段几何：段 key -> legs[{kind, vehicle, points, stops, ...}]。
     与 pathCache 分开存：一个是一个数组，一个是"数组的数组 + 站点"，
     混在同一个字典里，取用方每次都要判断"这个是点还是段"。 */
  var transitCache = {};
  /* 跨城段的班次信息：段 key -> {option, timing, access, egress}。
     与几何分开存：几何是"画什么"，这一份是"卡片上写几点的车、几点该出发"。
     抽屉里那张卡片要靠它才说得清"赶不赶得上"。 */
  var tripCache = {};
  var tripCb = null;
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

    // 蓝点和所有站点标签都是 DOM 层，地图一动就要重新钉位置
    ["moveend", "zoomend", "moving", "zooming"].forEach(function (name) {
      try {
        map.addEventListener(name, function () { syncMe(); syncPins(); });
      } catch (e) { /* 个别版本没有这些事件 */ }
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
        // 面板被拖宽/窗口变化后，**地图的可见区也变了**：不重新全览的话，
        // 原来的"抽屉以上正中"会变成偏在左半边（实测拖宽后整条路线歪到左边）。
        // 用户自己拖过地图（autoFit = false）就不动他的视野。
        if (autoFit) fitAll();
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

  /* 图上的"小东西"（序号徽标、地名、站点圆点、换乘环点）全部是 DOM 节点，
     不用 `BMapGL.Label`。**实测**：这个版本的 SDK 里 `removeOverlay(label)`
     只摘掉地图内部引用，对应的 div 还留在容器里 —— 每重画一次就多叠一层，
     数据一换旧标签全浮出来（跨城演示里同时出现两个"起"就是这么来的）。
     DOM 层反而简单：自己跟四个地图事件同步像素坐标即可。 */
  var PINS = [];
  /* 同一次绘制里已经放过的符号。两条分段常常共用同一段地铁（来回都坐 2 号线），
     同一个站会被画两遍 —— 白描边叠两层，那几颗圆点看起来比别处粗一圈。 */
  var PIN_KEYS = {};

  function pinHost() {
    return document.getElementById("route-overlay");
  }

  function addPin(html, point, dx, dy, cls) {
    var host = pinHost();
    if (!host) return null;
    var key = (cls || "") + "|" + html + "|" + q(point.lat) + "," + q(point.lng);
    if (PIN_KEYS[key]) return null;
    PIN_KEYS[key] = 1;
    var el = document.createElement("div");
    el.className = "route-pin" + (cls ? " " + cls : "");
    el.style.transform = "translate(-9999px,-9999px)";
    el.innerHTML = html;
    host.appendChild(el);
    PINS.push({ el: el, point: point, dx: dx || 0, dy: dy || 0 });
    return el;
  }

  /** 地图一动就把每个 pin 钉回它的像素位置（与蓝点同一套做法）。 */
  function syncPins() {
    if (!map) return;
    var host = pinHost();
    var w = host ? host.clientWidth : 0;
    var h = host ? host.clientHeight : 0;
    PINS.forEach(function (pin) {
      var px = null;
      try { px = map.pointToPixel(pin.point); } catch (e) { px = null; }
      if (!px) { pin.el.style.display = "none"; return; }
      // 视野外直接隐藏：否则缩小时一屏外的几百个站点会全堆在容器边缘
      if (px.x < -80 || px.y < -80 || (w && px.x > w + 80) || (h && px.y > h + 80)) {
        pin.el.style.display = "none";
        return;
      }
      pin.el.style.display = "";
      pin.el.style.transform =
        "translate(" + Math.round(px.x + pin.dx) + "px," + Math.round(px.y + pin.dy) + "px)";
    });
  }

  function clearPins() {
    PINS.forEach(function (pin) {
      if (pin.el && pin.el.parentNode) pin.el.parentNode.removeChild(pin.el);
    });
    PINS = [];
    PIN_KEYS = {};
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
    function drop(o) { try { map.removeOverlay(o); } catch (e) { /* ignore */ } }
    // st.lines / st.casings 是**按段分组**的数组：一段公交可能画出三根线
    // （步行接驳 + 地铁 + 换乘后再走），清的时候要展开。
    st.lines.forEach(function (group) { (group || []).forEach(drop); });
    st.casings.forEach(function (group) { (group || []).forEach(drop); });
    clearPins();
    st.lines = [];
    st.casings = [];
  }

  /** 一条折线 + 它的白色包边。导航软件那种"路线包边"就是两条线叠出来的。
   *  公交方案里一段行程含多种交通方式，会调多次 —— 所以这里只管"画一根"，
   *  "哪几根属于同一张卡片"由 ``st.lines[i]`` 这个数组表达。 */
  function pushLine(points, style, i, opts) {
    var opt = opts || {};
    var weight = opt.weight || style.weight;

    if (!opt.noCasing) {
      var casing = new BMapGL.Polyline(points, {
        strokeColor: "#ffffff",
        strokeWeight: weight + 5,
        strokeOpacity: 0.9,
        strokeStyle: "solid"
      });
      try { map.addOverlay(casing); } catch (e) { casing = null; }
      if (casing) st.casings[i] = (st.casings[i] || []).concat(casing);
    }

    var line = new BMapGL.Polyline(points, {
      strokeColor: style.color,
      strokeWeight: weight,
      strokeOpacity: opt.opacity == null ? 0.95 : opt.opacity,
      strokeStyle: opt.dashed ? "dashed" : "solid"
    });
    line._baseWeight = weight;
    try {
      line.addEventListener("click", function () { emit("pick", String(i)); });
    } catch (e) { /* ignore */ }
    try { map.addOverlay(line); } catch (e) { return null; }
    st.lines[i] = (st.lines[i] || []).concat(line);
    return line;
  }

  function legPoints(leg) {
    var pts = [];
    (leg.points || []).forEach(function (p) {
      if (p && isFinite(p.lat) && isFinite(p.lng)) pts.push(toPoint(p.lat, p.lng));
    });
    return pts;
  }

  /** 只取两个端点：跨城方式（高铁/航班）用它，接口给的折线也别用 ——
   *  跨省的稀疏折线拐得很生硬，画出来比直线更像画错了。 */
  function straightLeg(leg) {
    var a = leg.from_stop, b = leg.to_stop;
    if (a && b && isFinite(a.lat) && isFinite(b.lat)) {
      return [toPoint(a.lat, a.lng), toPoint(b.lat, b.lng)];
    }
    var pts = leg.points || [];
    if (pts.length >= 2) {
      var f = pts[0], t = pts[pts.length - 1];
      return [toPoint(f.lat, f.lng), toPoint(t.lat, t.lng)];
    }
    return [];
  }

  /** 沿线的站点：每站一个小圆点，上车/下车/换乘站加名字。
   *  中间站只打点不写字 —— 一条地铁五站还好，跨省高铁三十几站，
   *  全写出来地图就成电话簿了。 */
  function drawStations(leg, style) {
    // 上车点/下车点在 `from_stop` / `to_stop`，**跨城段没有中途站**（12306 只给
    // 上车站与下车站，机场同理）。所以上下车点必须单独画 —— 否则"深圳北站、
    // 北京西站、机场"一个都不会出现在图上，而这正是跨城段最该让人看见的东西。
    var list = [];
    var seen = {};
    [leg.from_stop, leg.to_stop].forEach(function (s) {
      if (!s || !isFinite(s.lat) || !isFinite(s.lng)) return;
      var key = q(s.lat) + "," + q(s.lng);
      if (seen[key]) return;
      seen[key] = 1;
      list.push({ name: s.name, lat: s.lat, lng: s.lng, big: true });
    });

    var stops = leg.stops || [];
    stops.forEach(function (s) {
      if (!s || !isFinite(s.lat) || !isFinite(s.lng)) return;
      var key = q(s.lat) + "," + q(s.lng);
      if (seen[key]) return;          // 上下车点已经画过了，别叠第二颗
      seen[key] = 1;
      list.push({ name: s.name, lat: s.lat, lng: s.lng, big: false });
    });
    if (!list.length) return;

    var labelAll = list.length <= 8;
    list.forEach(function (s) {
      var pt = toPoint(s.lat, s.lng);
      var size = s.big ? -5 : -4;
      addPin(
        '<span class="route-station' + (s.big ? " big" : "") + '" style="border-color:' +
          style.color + '"></span>',
        pt,
        size,
        size
      );
      if (!s.name) return;
      if (!labelAll && !s.big) return;
      addPin(esc(s.name), pt, 6, -7, "route-station-name");
    });
  }

  /** 换乘点：第 N 趟车的下车点 = 第 N+1 趟车的上车点，用**环点**标出来。
   *  实心点是"沿线经过的站"，环点是"在这里换车" —— 两种含义不能长一样。 */
  function markTransfers(rides) {
    for (var k = 0; k + 1 < rides.length; k += 1) {
      // 跨城段的两端不是"市内换乘"：那里是进站/出站，画空心环点会跟车站圆点
      // 叠在一起，还会让人以为要在站台上换一条地铁线。
      if (STRAIGHT_MODES[rides[k].vehicle] || STRAIGHT_MODES[rides[k + 1].vehicle]) continue;
      var off = rides[k].to_stop;
      if (!off || !isFinite(off.lat) || !isFinite(off.lng)) continue;
      addPin(
        '<span class="route-transfer"></span>',
        toPoint(off.lat, off.lng),
        -7,
        -7
      );
    }
  }

  /** 一段公交方案：**一段交通方式一条线**。
   *  以前这里整段画一根紫色虚线 —— 因为接口只给换乘汇总、没有坐标。
   *  现在有逐段几何了（/api/transit_path），就该拆开画：步行绿、公交紫、
   *  地铁橙、高铁玫红，换乘点用环点标出来。
   *
   *  跨城段（高铁/航班）用**虚线**：它本来就不是一段可以照着走的路，
   *  而是一条"从深圳北到北京西"的示意连线。虚线在这里表示"这一段是直连的
   *  示意"，颜色仍按交通方式区分。 */
  function drawTransitSeg(seg, i) {
    var legs = transitCache[seg.key] || [];
    var rides = [];
    var drawn = 0;

    legs.forEach(function (leg) {
      var isWalk = leg.kind !== "ride";
      var kind = isWalk ? "walk" : (leg.vehicle || "bus");
      var style = LEG[kind] || LEG.bus;
      var hop = !!STRAIGHT_MODES[kind];

      var points = hop ? straightLeg(leg) : legPoints(leg);
      if (points.length < 2) points = straightLeg(leg);
      if (points.length < 2) return;

      pushLine(points, style, i, {
        // 步行是细线，再包一圈白边就跟主线糊成一条了
        noCasing: isWalk,
        dashed: hop,
        opacity: isWalk ? 0.9 : 0.95
      });
      drawn += 1;

      if (!isWalk) {
        rides.push(leg);
        drawStations(leg, style);
      }
    });

    markTransfers(rides);

    // 一段都没画出来（legs 全是不足两点的残段）：退回直线示意，
    // **不能留成空白** —— 那一段会从地图上凭空消失。
    if (!drawn) drawSegLine(seg, i);
  }

  /** 非公交段：一段一条线（驾车/步行/骑行/高铁/航班）。 */
  function drawSegLine(seg, i) {
    var style = MODE[seg.mode] || MODE.driving;
    var pts = pathCache[seg.key];
    var real = !!(pts && pts.length >= 2);

    var points = real
      ? pts.map(function (p) { return toPoint(p.lat, p.lng); })
      : [toPoint(seg.from.lat, seg.from.lng), toPoint(seg.to.lat, seg.to.lng)];

    // 跨城段：**直虚线**。它不是一段能照着走的路，只是"从深圳北到北京西"
    // 这条示意连线，所以用虚线；但保持满不透明 + 本方式的颜色，跟"没取到路线"
    // 的浅色兜底虚线区分开（那种是半透明的细线，并且状态条会说明原因）。
    if (STRAIGHT_MODES[seg.mode]) {
      pushLine(points, style, i, { dashed: true, opacity: 0.95 });
      return;
    }

    var dashed = !real;
    pushLine(points, style, i, {
      dashed: dashed,
      weight: dashed ? 3 : style.weight,
      opacity: dashed ? 0.45 : 0.95
    });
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
      addPin(
        '<span class="' + cls + '">' + esc(text) + "</span>",
        toPoint(p.lat, p.lng),
        -11,
        -11
      );
      // 名字放到序号圆点**右侧**，不放在正下方：百度自己的 POI 文字
      // 一律压在点位正下方，放同一个位置必然撞字（景点/商场尤其密）。
      addPin(esc(p.name || ""), toPoint(p.lat, p.lng), 4, -8, "route-name");
    });

    st.segs.forEach(function (seg, i) {
      // 有逐段几何就按段画（公交的步行/地铁，跨城的接驳/高铁/接驳）；
      // 没有才退回"两端一条线"。
      if (transitCache[seg.key]) {
        drawTransitSeg(seg, i);
        return;
      }
      drawSegLine(seg, i);
    });

    syncPins();       // 新加的 pin 先按当前视野摆好，不用等下一次拖动
    applyActive();
  }

  function applyActive() {
    st.segs.forEach(function (seg, i) {
      var on = st.active < 0 || st.active === i;
      (st.lines[i] || []).forEach(function (line) {
        var base = line._baseWeight || (MODE[seg.mode] || MODE.driving).weight;
        try {
          line.setStrokeOpacity(on ? (i === st.active ? 1 : 0.95) : 0.2);
          line.setStrokeWeight(i === st.active ? base + 3 : base);
        } catch (e) { /* ignore */ }
      });
      (st.casings[i] || []).forEach(function (casing) {
        try { casing.setStrokeOpacity(on ? 0.9 : 0.15); } catch (e) { /* ignore */ }
      });
    });
  }

  function segPointsOf(seg) {
    var out = [];
    var legs = transitCache[seg.key];
    if (legs) {
      legs.forEach(function (leg) {
        (leg.points || []).forEach(function (p) {
          if (isFinite(p.lat) && isFinite(p.lng)) out.push(toPoint(p.lat, p.lng));
        });
      });
      return out;
    }
    var cached = pathCache[seg.key];
    if (cached) {
      cached.forEach(function (p) { out.push(toPoint(p.lat, p.lng)); });
    } else {
      out.push(toPoint(seg.from.lat, seg.from.lng), toPoint(seg.to.lat, seg.to.lng));
    }
    return out;
  }

  function pathPoints() {
    var pts = [];
    st.segs.forEach(function (seg) {
      segPointsOf(seg).forEach(function (p) { pts.push(p); });
    });
    return pts;
  }

  /** 墨卡托纵坐标（纬度 -> 无量纲）。像素 y 与它成线性关系。 */
  function merc(latDeg) {
    var r = (latDeg * Math.PI) / 180;
    return Math.log(Math.tan(Math.PI / 4 + r / 2));
  }

  /** 反墨卡托（无量纲 -> 纬度）。 */
  function invMerc(m) {
    return ((2 * Math.atan(Math.exp(m)) - Math.PI / 2) * 180) / Math.PI;
  }

  /** 抽屉此刻**实际**占了多高（像素）。
   *
   *  `setBottomInset` 是渲染抽屉之后才传进来的，而且只在"变了 2px 以上"时生效；
   *  面板第一次显示时它可能还是默认的 240，抽屉却已经是 480 —— 于是"可见区"
   *  算大了一倍，整条路线被放大到钻进抽屉底下。现场量 offsetHeight 最准。 */
  function currentInset() {
    var sheet = document.getElementById("route-sheet");
    if (sheet) {
      var h = sheet.offsetHeight || 0;
      if (h > 0) return h;
    }
    return Math.max(0, insetBottom);
  }

  /** 抽屉以上那块"真正看得见"的像素区域（容器坐标）。
   *  顶部 56 让开状态条，底部让开抽屉；左右各留 24，圆点与站名不至于贴边。 */
  function visibleBox(W, H) {
    var top = 56;
    var bottom = Math.max(top + 120, H - currentInset() - 40);
    return { top: top, bottom: bottom, left: 24, right: Math.max(24 + 80, W - 24) };
  }

  /** 一组点当前的像素包围盒（`null` = 一个点都投不出来）。 */
  function pixelBox(pts) {
    if (!map) return null;
    var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    pts.forEach(function (p) {
      var px = null;
      try { px = map.pointToPixel(p); } catch (e) { px = null; }
      if (!px || !isFinite(px.x) || !isFinite(px.y)) return;
      if (px.x < minX) minX = px.x;
      if (px.x > maxX) maxX = px.x;
      if (px.y < minY) minY = px.y;
      if (px.y > maxY) maxY = px.y;
    });
    if (!isFinite(minX)) return null;
    return { x: minX, y: minY, w: Math.max(1, maxX - minX), h: Math.max(1, maxY - minY) };
  }

  /** 把一组点摆进"抽屉以上"那块可见区。
   *
   *  做法：**先造一个比内容更大的取景框，再交给 `setViewport`**。
   *  setViewport 会把整个框塞进容器，框内的内容就自然落在框该在的位置 ——
   *  上边留 56px 让开状态条、下边留"抽屉高度 + 40"、左右各 24px。
   *
   *  为什么绕这么一圈（三条都是实测踩出来的）：
   *  1. `setViewport` 的 `margins` 这版 SDK **完全不认**：传 `[56,24,490,24]`
   *     与不传，中心与缩放一模一样（见 `.tmp-pytest/margin_probe.py`）。
   *  2. `setZoom` / `setCenter` **异步生效**，同一帧里 `getZoom`/`pointToPixel`
   *     还是旧值；想"量了再调"永远差半步，调两次就是把视野抖两下。
   *  3. `pixelToPoint` 与 `pointToPixel` 不是同一套坐标（拿屏幕像素喂进去，
   *     中心会差半屏）。
   *  只有 `setViewport` 是"说一次就到位"，所以只让它干活：把留白折成经纬度
   *  加进框里，缩放与居中一次算完。 */
  function fitVisible(pts) {
    if (!map || !pts.length) return;
    var size = null;
    try { size = map.getSize(); } catch (e) { size = null; }
    var W = size ? Number(size.width) : 0;
    var H = size ? Number(size.height) : 0;
    if (!W || !H) {
      try { map.setViewport(pts); } catch (e) { /* ignore */ }
      return;
    }

    var box = visibleBox(W, H);
    var availW = Math.max(80, box.right - box.left);
    var availH = Math.max(80, box.bottom - box.top);

    // 内容包围盒：经度直接比，纬度换成墨卡托再比（否则高纬度会被拉长）
    var minLng = Infinity, maxLng = -Infinity, minM = Infinity, maxM = -Infinity;
    pts.forEach(function (p) {
      var lng = Number(p.lng), lat = Number(p.lat);
      if (!isFinite(lng) || !isFinite(lat)) return;
      if (lng < minLng) minLng = lng;
      if (lng > maxLng) maxLng = lng;
      var m = merc(lat);
      if (m < minM) minM = m;
      if (m > maxM) maxM = m;
    });
    if (!isFinite(minLng) || !isFinite(minM)) return;

    var lngSpan = Math.max(1e-7, maxLng - minLng);
    var mSpan = Math.max(1e-9, maxM - minM);
    // 四周留白按"像素占比"折成度数：内容占 availW/availH 像素，
    // 留白 px 对应 lngSpan * px / availW
    var padL = (box.left / availW) * lngSpan;
    var padR = ((W - box.right) / availW) * lngSpan;
    var padT = (box.top / availH) * mSpan;
    var padB = ((H - box.bottom) / availH) * mSpan;

    var frame = [
      toPoint(invMerc(maxM + padT), maxLng + padR),
      toPoint(invMerc(minM - padB), minLng - padL)
    ];
    try {
      map.setViewport(frame.concat(pts));
    } catch (e) {
      try { map.setViewport(pts); } catch (e2) { /* ignore */ }
    }
  }

  function fitAll() {
    if (!map) return;
    var pts = pathPoints();
    if (!pts.length) {
      if (me.bd) { try { map.centerAndZoom(me.bd, 15); } catch (e) { /* ignore */ } }
      return;
    }
    autoFit = true;
    fitVisible(pts);
  }

  function focusSegment(i) {
    var seg = st.segs[i];
    if (!map || !seg) return;
    st.active = i;
    applyActive();
    autoFit = false;
    // 公交一段可能是"步行 + 地铁 + 步行"三根线，取整段的所有点，
    // 否则点第二张卡片只会框住其中一小截。
    var pts = segPointsOf(seg);
    if (!pts.length) return;
    fitVisible(pts);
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

  /** 取一段**公交方案**的逐段几何。返回 `{legs, reason}`。
   *
   *  为什么单独一个接口：公交一段里混着"走 2 公里 → 坐 5 站 → 再走 600 米"，
   *  每种交通方式要各自上色、各自标站，一串点表达不了这层结构。
   *  `/api/route_path` 仍然只服务驾车/步行/骑行。 */
  function fetchTransit(seg) {
    var url =
      "/api/transit_path?from=" +
      encodeURIComponent(fix(seg.from.lat) + "," + fix(seg.from.lng)) +
      "&to=" +
      encodeURIComponent(fix(seg.to.lat) + "," + fix(seg.to.lng));

    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) return { legs: null, reason: "http_" + res.status };
        return res.json();
      })
      .then(function (data) {
        if (!data) return { legs: null, reason: "unexpected_response" };
        if (data.ok && Array.isArray(data.legs) && data.legs.length) {
          return { legs: data.legs, reason: "" };
        }
        return {
          legs: null,
          reason: data.reason || "unexpected_response",
          error: data.error
        };
      })
      .catch(function () { return { legs: null, reason: "network_error" }; });
  }

  /** 取一段**跨城**（高铁/航班）的全程：两端市内接驳 + 城际直线。
   *
   *  为什么不走 `/api/route_path` 或 `/api/transit_path`：
   *  地图厂商没有铁路时刻表，跨城公交还会把城际铁路画成市内地铁的形状。
   *  `/api/intercity` 用 12306 的车站与时刻（航班用机场位置），中间只连直线。
   *
   *  返回里多带一个 `trip`（班次与"须几点出发"），供抽屉卡片使用。 */
  function fetchIntercity(seg) {
    var url =
      "/api/intercity?mode=" + encodeURIComponent(seg.mode) +
      "&from=" + encodeURIComponent(fix(seg.from.lat) + "," + fix(seg.from.lng)) +
      "&to=" + encodeURIComponent(fix(seg.to.lat) + "," + fix(seg.to.lng)) +
      (seg.date ? "&date=" + encodeURIComponent(seg.date) : "");

    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) return { legs: null, reason: "http_" + res.status };
        return res.json();
      })
      .then(function (data) {
        if (!data) return { legs: null, reason: "unexpected_response" };
        if (data.ok && Array.isArray(data.legs) && data.legs.length) {
          return { legs: data.legs, reason: "", trip: data };
        }
        return {
          legs: null,
          reason: data.reason || "unexpected_response",
          error: data.error
        };
      })
      .catch(function () { return { legs: null, reason: "network_error" }; });
  }

  /** 按段的出行方式选通路：公交与跨城要结构（legs），其余要一串点（points）。 */
  function fetchGeom(seg) {
    if (seg.mode === "transit") return fetchTransit(seg);
    if (STRAIGHT_MODES[seg.mode]) return fetchIntercity(seg);
    return fetchPath(seg);
  }

  /** 取一段几何，限流/断网时补一次。
   *  退避 900ms 是因为百度按秒计窗口 —— 立刻重试等于在同一个窗口里再撞一次。 */
  function fetchGeomWithRetry(seg, left) {
    return fetchGeom(seg).then(function (out) {
      var got = out.points || out.legs;
      if (got || !left || !PATH_RETRYABLE[out.reason]) return out;
      return new Promise(function (resolve) {
        setTimeout(function () {
          resolve(fetchGeomWithRetry(seg, left - 1));
        }, PATH_RETRY_DELAY);
      });
    });
  }

  function reasonText(reason, message) {
    if (reason === "no_key") return "路线数据源未配置，地图显示的是示意连线";
    if (reason === "rate_limited") return "请求太密被地图服务限流，稍等会自动恢复";
    if (reason === "quota_exhausted") return "地图配额用尽，今天只能显示示意连线";
    if (reason === "config_error") return "地图 AK 配置有问题（服务未开通或白名单不符）";
    if (reason === "rejected") return "地图服务拒绝了这两个坐标";
    if (reason === "unsupported") return message || "这种出行方式没有折线，已用直线示意";
    if (reason === "network_error") return "路线服务暂时连不上，已用直线示意";
    if (reason === "no_geometry") return "有一段没有可通行道路，已用直线示意";
    // 跨城的几类失败：车站/车次/机场没落地。**每条都要分出不同的原因**，
    // 否则用户看到"路线没取到"永远不知道该改日期还是改地点。
    if (reason === "no_service") return message || "这一天没有直达车次，已用直线示意";
    if (reason === "date_out_of_window") return "日期超出 12306 预售期，已用直线示意";
    if (reason === "unknown_city") return message || "没认出两端是哪座城市，已用直线示意";
    if (reason === "station_point") return message || "车站位置没查到，已用直线示意";
    if (reason === "airport_point") return message || "机场位置没查到，已用直线示意";
    if (reason === "same_city") return "两端在同一座城市，请用市内路线";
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

  /** 一段跨城拿到了班次：存起来、通知卡片、并在状态条写"几点发、几点该走"。
   *
   *  这是"赶得上吗"落到界面上的唯一一处。**不发 warn 也不发 error 之外的
   *  模糊话** —— 用户要照着这个时间出门。 */
  function storeTrip(index, trip) {
    if (!trip) return;
    tripCache[index] = trip;
    if (typeof tripCb === "function") tripCb(index, trip);

    var option = trip.option || {};
    var timing = trip.timing || {};
    if (option.code && option.depart) {
      // 卡片/状态条都要写"次日"：18:25–06:32 不加前缀会被读成当天清晨到
      var arrive = option.arrive
        ? "–" + (option.arrive_next_day ? "次日 " : "") + option.arrive
        : "";
      var text = option.code + " " + option.depart + arrive + " · " +
        (option.from_station || "") + " → " + (option.to_station || "");
      if (timing.must_leave_by) text += " · " + timing.must_leave_by + " 前出发";
      // 当天出发且"该走了"的时间已经过去：这趟车赶不上，要按错误级别报
      if (timing.missed) text = option.code + " " + option.depart + arrive + " 已赶不上 · 换更晚的车次";
      emit(timing.feasible === false ? "error" : "info", text, "trip-" + index);
    } else if (option.from_station && option.to_station) {
      emit(
        "info",
        "航班 " + option.from_station + " → " + option.to_station +
          (timing.check_in_minutes ? " · 起飞前 " + timing.check_in_minutes + " 分钟到机场" : ""),
        "trip-" + index
      );
    }
  }

  function upgradePaths(seq) {
    var todo = [];
    st.segs.forEach(function (seg) {
      if (pathCache[seg.key] || transitCache[seg.key]) return;
      // 跨城段也要取：它取的不是折线，而是"车站 + 两端接驳"，
      // 取不到才退回原来的两端直线（drawSegLine 的默认行为）。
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
      fetchGeomWithRetry(seg, PATH_RETRY).then(function (out) {
        if (st.seq !== seq) return;

        if (out.legs) {
          transitCache[seg.key] = out.legs;
          drawAll();                                // 只重画，**不重新定位**
          if (out.trip) storeTrip(st.segs.indexOf(seg), out.trip);
        } else if (out.points) {
          pathCache[seg.key] = out.points;
          drawAll();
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
        tripCache = {};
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

    /** 跨城班次到达时回调 `(index, trip)`。卡片要写"G302 07:55 · 06:10 前出发"，
     *  而这些数据是异步取回来的 —— 抽屉先渲染、班次后到，只能靠回调补。 */
    onTrip: function (cb) { tripCb = cb; },

    /** 已到达的班次；抽屉重渲染后用它把文字补回去。 */
    tripOf: function (i) { return tripCache[i] || null; },

    refresh: function () {
      if (!map) { if (st.pending) show(st.pending); return; }
      resize();
    },

    clear: function () {
      st.dataKey = "";
      st.segs = [];
      st.lines = [];
      st.casings = [];
      st.active = -1;
      clearPins();
      st.seq += 1;
      st.pending = null;
      pathCache = {};
      transitCache = {};
      tripCache = {};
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

    /** 供调试/用例看全览是怎么算的：可见区、内容包围盒、缩放、中心。
     *  视野"偏了半屏"这类问题只靠截图猜会绕很久，把中间量摊开最快。 */
    fitInfo: function () {
      if (!map) return null;
      var size = null;
      try { size = map.getSize(); } catch (e) { size = null; }
      var W = size ? Number(size.width) : 0;
      var H = size ? Number(size.height) : 0;
      var bbox = pixelBox(pathPoints());
      var c = map.getCenter();
      return {
        size: [W, H],
        sheet: currentInset(),
        box: W && H ? visibleBox(W, H) : null,
        bbox: bbox,
        zoom: map.getZoom(),
        center: { lat: c.lat, lng: c.lng },
        insetBottom: insetBottom,
        autoFit: autoFit
      };
    },
    toBd09: gcj02ToBd09,
    wgs84ToGcj02: wgs84ToGcj02
  };
})();
