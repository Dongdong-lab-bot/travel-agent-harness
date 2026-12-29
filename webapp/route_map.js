/* 路线地图：腾讯地图 GL（TMap）的懒加载、定位、画线与全览。
 *
 * 为什么单独一个文件：地图实例必须活在 #tab-body 之外（那边每次切页都
 * innerHTML 重建），所以它的生命周期与选项卡渲染是两件事，混在一起必丢实例。
 *
 * 六条硬要求：
 *
 * 1. **不在页面加载时拉 SDK**：没点「路线」就不该下载几百 KB 脚本。
 * 2. **没有 Key / 断网 / SDK 超时都能降级**：地图是加分项，不能成为打开页面的前提。
 * 3. **坐标系只剩一步转换**：artifacts、后端折线、腾讯底图**三者都是 GCJ-02**，
 *    所以页面上的点直接上图，不做 BD-09 换算（2026-11-25 停用百度底图后，那层
 *    换算整个删掉了）。只有浏览器定位给的是 WGS-84，那一步仍然要转。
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
 * 7. **标签是 DOM 不是 Label/Marker**：SDK 的 Label 被移除后 DOM 可能残留，
 *    重画几次就叠出好几个同样的标签。DOM + `projectToContainer` 最稳。
 *
 * 合规：只使用腾讯地图（国内持证地图源，审图号由 SDK 自带），不引入
 * Google / Mapbox / OSM；浮层给底部留 28px，腾讯 logo 与版权始终可见。
 */
(function () {
  "use strict";

  var SDK_URL = "https://map.qq.com/api/gljs";
  var LOAD_TIMEOUT_MS = 10000;
  var TILES_TIMEOUT_MS = 8000;

  /* 一段真实路线要打一次 /api/route_path。上游按秒限流（腾讯命中会回 120），
     一次行程十几段全并发会撞限流，所以**串行**取，并且设一个硬上限：
     超出的段保持虚线示意 —— "少画几段"比"把当天配额磨光"划算。 */
  var MAX_PATH_FETCH = 12;

  /* 段与段之间至少隔这么久。**串行不等于限速**：上一段 200ms 就返回时，
   * 一秒照样能塞五六发，第四发被拒，那一段就永久停在直线示意上
   * （失败不进缓存，而同一批数据不会再走一遍）。350ms ≈ 2.8 QPS。 */
  var PATH_GAP_MS = 350;

  /* 只有这两类失败**重试有用**：限流等一会儿就好，网络抖一下会自己恢复。
   * 其余（没 Key、没这条路、不支持）重试只是白烧配额。 */
  var PATH_RETRYABLE = { rate_limited: 1, network_error: 1 };
  var PATH_RETRY = 1;
  var PATH_RETRY_DELAY = 900;      // 上游按秒计窗口，立刻重试等于再撞一次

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

  /* 调色板**只能有一份**。卡片（tabs.js）要把同一套颜色用在分段色条上：
     地图按 legs 逐段上色（步行绿 / 公交紫 / 地铁橙），卡片若各抄一份常量，
     就会重演 2026-11-26 那个 bug —— 同一条线在地图上橙绿相间、在列表里却是
     一片紫色「公交」，用户一眼看出"颜色对不上"。
     两个文件都是零构建的 IIFE，所以用 window 挂一份共享引用，不引入构建。 */
  if (typeof window !== "undefined") {
    window.TravelPalette = { MODE: MODE, LEG: LEG };
  }

  /* 跨城的方式：**中间那段只连直线**。
   *
   * 不是因为"取不到几何就凑合"，而是因为跨城铁路/航路本来就没有可靠数据源：
   * 腾讯的公交库在跨城时会返回城际铁路（画出来是市内地铁的形状），而
   * 两家都只给距离耗时。用户要看的是"从深圳北到北京西"，不是"铁轨怎么拐弯"。
   * 站点与时刻改由 /api/intercity 取自 12306，两端接驳仍是真实公交几何。 */
  var STRAIGHT_MODES = { rail: 1, flight: 1 };

  var sdkPromise = null;
  var map = null;
  var key = "";
  var cityName = "";              // 会话所属城市，定位失败时的最后一级兜底
  var statusCb = null;

  var st = {
    dataKey: "",
    conv: "",         // 当前会话 id：只用于几何归属（删会话时清库），不影响画图
    segs: [],
    points: [],
    lines: [],
    active: -1,
    activePoint: -1,
    // 当前选中的方案组（seg.planKey）：多套可选方案（高铁/航班、两套游览路线、
    // 多个高铁方案）同时只让这一组满色显示，其余组压成背景参照线。
    activePlan: "",
    // 每段选中的方案号（公交一段可能带回 3 套走法）。缺省 = 0，也就是
    // 第一套；`drawTransitSeg` 按它决定哪套上色、哪套压淡。
    activeOpt: [],
    seq: 0,
    pending: null,
    /* 哪些段已经报过"卡片与地图不同源"。一次加载只报一次 —— drawAll 每取回
       一段就重画一遍，不记状态的话状态条会被同一句话刷满。 */
    fitWarn: {},
    msgs: []          // 本轮加载的提示流水，见 pickStatus()
  };
  var me = {
    bd: null,
    el: null,
    circle: null,
    accuracy: 0,
    tried: false,
    precise: false,
    manual: false,   // 用户在地图上自己指的点（比任何自动定位都优先）
    label: ""        // 手动点的短地址，只用于状态条
  };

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

  var LEVEL_RANK = { offline: 4, error: 3, warn: 2, info: 1, "": 0 };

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
  /* 坐标                                                                */
  /* ------------------------------------------------------------------ */

  /* 这里**没有** GCJ-02 -> BD-09 那一步了。
     artifacts、/api/route_path 的折线、腾讯底图三者都是 GCJ-02，直接上图。
     （2026-11-25 停用百度底图时删掉的：原来每个点都要加一次 BD-09 偏移，
     边界上还自己算过一遍，那是这条链上唯一一处"偏了也不报错"的地方。） */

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

  /** 浏览器定位（WGS-84）-> 国测局坐标（GCJ-02）。出海就原样返回。
   *  这是**唯一**还留着的坐标换算：百度底图时代它后面还有一层 GCJ->BD-09，
   *  换腾讯底图之后那层不需要了（腾讯就是 GCJ-02）。 */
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

  /** (lat, lng) -> 地图能吃的点。
   *  **TMap.LatLng 是 (纬度, 经度)**，与百度 `Point` 的 (经度, 纬度) 相反 ——
   *  这正是换底图时最容易留下的坑：参数顺序照着旧代码抄会飞到南半球，
   *  而且不报错。所有点都从这里出，调用点不许手写 `new TMap.LatLng`。 */
  function toPoint(lat, lng) {
    return new TMap.LatLng(Number(lat), Number(lng));
  }

  /* ------------------------------------------------------------------ */
  /* SDK 与实例                                                          */
  /* ------------------------------------------------------------------ */

  function readKey() {
    var s = window.App && window.App.S && window.App.S.state;
    return (s && s.map_key) || "";
  }

  function loadSdk() {
    if (window.TMap) return Promise.resolve();
    if (sdkPromise) return sdkPromise;
    // 「我的」页的地图选点可能比路线页先用到 SDK：那里还没调用过 setKey，
    // 这里自己从 /api/state 的 map_key 补一次。
    if (!key) key = readKey();
    if (!key) return Promise.reject(new Error("no-key"));

    sdkPromise = new Promise(function (resolve, reject) {
      var settled = false;
      var timer = setTimeout(function () {
        if (settled) return;
        settled = true;
        sdkPromise = null;              // 允许下次重试（网络恢复后还能画出来）
        reject(new Error("timeout"));
      }, LOAD_TIMEOUT_MS);

      var script = document.createElement("script");
      // 腾讯 GL 的 SDK **不需要 callback 参数**：脚本加载完 `window.TMap` 就有了。
      // （百度那版要传一个全局回调名，照抄过来会让 onload 永远不 resolve。）
      script.src = SDK_URL + "?v=1.exp&key=" + encodeURIComponent(key);
      script.onload = function () {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve();
      };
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

  /* 底图样式与 POI 开关：百度那套"内联样式表 + 内容开关"没有对应物。
     腾讯 GL 的**个性化样式要在控制台建样式 ID**（``setMapStyleId``），不能在代码里
     内联一份 JSON；而"展不展 POI"由构造时的 ``baseMap.features`` 决定
     （``base`` / ``building3d`` / ``point`` / ``label``，见 ensureMap）。
     所以这里不再有"颜色调不好就退回默认底图"的分支 —— 颜色换成 SDK 默认矢量底图，
     路线仍是视野里最跳的那一层。要恢复低饱和底图：控制台建样式 -> 把 ID 传给
     ``setMapStyleId``，别在这里再拼 JSON。 */

  /**
   * 拖拽"粘住"的兜底。
   *
   * 真机上出现过"我没按左键，地图却跟着鼠标动"。成因是地图内部的拖拽状态没被
   * 收回：松手那一刻如果落在拖拽容器之外（底栏那层浮层、浏览器窗口外、切换了
   * 应用），地图收不到 `mouseup`，就仍然认为手指按着，之后每一次 mousemove
   * 都在平移地图。
   *
   * 做法：**只在"地图自己报了 dragstart、却没报 dragend"时才动手** ——
   * `pointerup` 之后用一个 setTimeout 让地图自己的 handler 先跑完（所以正常
   * 拖拽的惯性滑动不会被误杀），再看状态；仍是拖拽中，就 `stopMoving()`
   * 强行收手。`blur` / 切标签页 也走同一条路 —— 那两个场景同样收不到 mouseup。
   */
  function bindUnstick() {
    var dragging = false;
    try {
      map.on("dragstart", function () { dragging = true; autoFit = false; });
    } catch (e) { /* ignore */ }
    try {
      map.on("dragend", function () { dragging = false; });
    } catch (e) { /* 个别版本没有 dragend：退化成"松手即停"，反而更符合直觉 */ }

    function unstick() {
      if (!dragging) return;
      dragging = false;
      // 两个都试：stopMoving 收手势，stopEase 收惯性动画；哪个不存在就跳过
      try { map.stopMoving(); } catch (e) { /* ignore */ }
      try { map.stopEase(); } catch (e) { /* ignore */ }
    }

    // 捕获阶段先挂、但延后执行 —— 顺序不能反，否则会在 map 自己的 handle 之前
    // 把状态清掉，等于每次拖完都"死停"，惯性没了。
    function later() { setTimeout(unstick, 0); }
    ["pointerup", "pointercancel", "mouseup", "touchend"].forEach(function (name) {
      document.addEventListener(name, later, true);
    });
    window.addEventListener("blur", later);
    document.addEventListener("visibilitychange", function () {
      if (document.hidden) later();
    });
  }

  function ensureMap() {
    var el = container();
    // 容器在 display:none / 未布局时宽度是 0，此时初始化会得到一张永远空白的画布
    if (!el || !el.offsetWidth) return null;
    if (map) return map;

    map = new TMap.Map(el, {
      center: toPoint(34.27, 108.95),      // 全国视图兜底，定位/路线到了再改
      zoom: 5,
      minZoom: 5,
      maxZoom: 19,
      pitch: 0,
      rotation: 0,
      viewMode: "2D",
      showControl: true,                    // 缩放控件 + 比例尺 + 腾讯 logo（合规）
      // POI 与路名都要：只留路网时用户认不出"这是哪"。
      // 这相当于百度的内容开关（POI 图标/文字/楼块），但只能在构造时给。
      baseMap: { type: "vector", features: ["base", "building3d", "point", "label"] }
    });

    try { map.setDraggable(true); } catch (e) { /* ignore */ }
    try { map.setScrollable(true); } catch (e) { /* 老版本只在构造参数里认 */ }

    bindUnstick();

    // 蓝点和所有站点标签都是 DOM 层，地图一动就要重新钉位置。
    // ``pan`` / ``zoom`` 在交互过程中持续触发（不是结束才触发），手指拖的时候
    // 图钉才跟得住；``idle`` 兜住"惯性滑动结束后"的最后一次。
    ["pan", "zoom", "idle", "bounds_changed"].forEach(function (name) {
      try {
        map.on(name, function () { syncMe(); syncPins(); schedulePick(); });
      } catch (e) { /* 个别版本没有这些事件 */ }
    });

    try {
      map.on("tilesloaded", function () {
        tilesOk = true;
        if (tilesTimer) { clearTimeout(tilesTimer); tilesTimer = null; }
      });
    } catch (e) { /* 个别版本没有这个事件：退化成"不告警" */ }

    // 折线图层只建一次（见 lineLayer 的注释）。点击回调按 geometry id 反查是哪一段。
    lineLayer = new TMap.MultiPolyline({ map: map, styles: {}, geometries: [] });
    try {
      lineLayer.on("click", function (evt) {
        var g = evt && evt.geometry;
        var rec = g && g.id ? lineRecById[g.id] : null;
        if (rec) emit("pick", String(rec.seg));
      });
    } catch (e) { /* 老版本没有图层级事件：点线不高亮，不影响画线 */ }

    observe();
    window.addEventListener("resize", function () { resize(); });
    return map;
  }

  /** 腾讯 GL 没有公开的 ``resize()`` 方法（百度有）。容器尺寸变了之后让它重排一次：
   *  先试 ``resize``（有就用），没有就拿当前中心 ``setCenter`` 兜一下 —— 这一步会
   *  触发一次重投影，DOM 图钉随之钉回正确像素。 */
  function resize() {
    if (!map) return;
    try {
      if (typeof map.resize === "function") { map.resize(); return; }
      var c = map.getCenter();
      if (c) map.setCenter(c);
    } catch (e) { /* ignore */ }
  }

  /** 定位到某点并给一个级别。
   *  腾讯没有 `centerAndZoom`（百度有），得分开调 `setCenter` + `setZoom`；
   *  收成一个函数是为了让调用点的意图仍然是"跳到这里、放到这么大"。 */
  function centerOn(point, zoom) {
    if (!map || !point) return;
    try { map.setCenter(point); } catch (e) { /* ignore */ }
    if (zoom != null) { try { map.setZoom(zoom); } catch (e) { /* ignore */ } }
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
     `map.projectToContainer()` 换算。
     为什么不用 SDK 的 Marker：百度那版实测（2026-11-17）Label 被移除后 DOM 仍留在
     图上、Marker 的 icon 也不渲染；换腾讯后这套 DOM 方案同样成立且不必重写，
     还能直接用 CSS 做呼吸光圈。 */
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
    // **没有精确定位就不显示点**：``me.bd`` 也可能是城市级兜底（IP 质心 /
    // 城市中心），那只是"地图该落在哪"，不是"你站在哪"。见 ``placeMe``。
    if (!map || !me.bd || !me.precise) { el.style.display = "none"; return; }
    var px = null;
    try { px = map.projectToContainer(me.bd); } catch (e) { px = null; }
    if (!px) { el.style.display = "none"; return; }
    // 视野外就摘掉，跟 ``syncPins`` 同一套判断。只靠 CSS 裁剪也看不见，
    // 但那样点会贴着容器边缘"半截露头"（pulse 会把 18px 的点撑到约 58px），
    // 看起来像地图边上长了个疙瘩。40px 是 pulse 半径 + 余量。
    var host = el.parentNode;
    var w = host ? host.clientWidth : 0;
    var h = host ? host.clientHeight : 0;
    if (px.x < -40 || px.y < -40 || (w && px.x > w + 40) || (h && px.y > h + 40)) {
      el.style.display = "none";
      return;
    }
    el.style.display = "";
    el.style.transform = "translate(" + Math.round(px.x) + "px," + Math.round(px.y) + "px)";
  }

  /** 定位精度圈：腾讯用 MultiCircle 图层（百度是 `map.addOverlay(new Circle)`）。
   *  整个地图只要一个圈，所以图层只建一次、之后 setGeometries 更新。 */
  function placeMe() {
    if (!map || !me.bd || !me.precise) return;
    syncMe();

    if (me.accuracy && me.accuracy > 20) {
      try {
        var geoms = [{ id: "me", center: me.bd, radius: me.accuracy }];
        if (!me.circle) {
          me.circle = new TMap.MultiCircle({
            map: map,
            styles: {
              me: new TMap.CircleStyle({
                color: "rgba(31,122,236,0.08)",
                showBorder: true,
                borderColor: "rgba(31,122,236,0.4)",
                borderWidth: 1
              })
            },
            geometries: [{ id: "me", styleId: "me", center: me.bd, radius: me.accuracy }]
          });
        } else {
          me.circle.setGeometries(geoms);
        }
      } catch (e) { me.circle = null; }
    }
  }

  /** 城市中心：问服务端。
   *
   *  **不再有 SDK 兜底**：百度那版还有一层"IP 级城市"与"SDK 地理编码"；
   *  腾讯 GL 没有对应组件，而且两者都依赖浏览器 Key
   *  上勾了额外产品权限、回调还可能静默不来。服务端这条用的是 Web 服务 Key，
   *  稳定且能进程级缓存 —— 一级就够，少两级白等。 */
  function cityCenter() {
    if (!cityName) return Promise.resolve(null);
    return fetchCity(cityName);
  }

  function fetchCity(name) {
    var url = "/api/city_center?name=" + encodeURIComponent(name);
    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) {
        if (!data || !data.ok) return null;
        // 服务端给的是 GCJ-02，与 artifacts、腾讯底图同源，直接上图
        return toPoint(data.lat, data.lng);
      })
      .catch(function () { return null; });
  }

  function cityFallback() {
    if (me.bd) { me.tried = true; return Promise.resolve(me.bd); }

    // 两级：服务端 IP 定位 -> 会话城市中心。
    //
    // **IP 排在城市中心前面**是有意的：`city` 多数时候是"常住城市"，
    // 它回答的是"你住哪"，而这里要回答"你现在在哪"。用户在成都出差、
    // 常住填的深圳时，先问 IP 才落得对。IP 拿不到才退回城市中心。
    return ipCity().then(function (hit) {
      if (hit && hit.point) return hit;
      return cityCenter().then(function (p) {
        return p ? { point: p, city: cityName, via: "city" } : null;
      });
    }).then(function (hit) {
      me.tried = true;
      if (!hit || !hit.point) return null;
      me.bd = hit.point;
      me.precise = false;
      // **不画点**：这里的坐标是城市级（IP 质心或城市中心），误差几十公里。
      // 画个圆点等于说"你就站在这里"，比不画更误导。只有精确定位才落点，
      // 见下面 getCurrentPosition 的成功分支。
      if (!st.points.length && !st.segs.length) { centerOn(me.bd, 11); }
      // 只在**空面板**上说这句话：有路线时视野由 fitAll 决定，定位兜底没有
      // 改变用户看到的东西，再提示一句就是噪音。
      if (!st.points.length && !st.segs.length) {
        if (hit.via === "ip") {
          if (!cityName && hit.city) cityName = hit.city;
          // 短一点：这是地图上的窄条，长句会挤成两行、还会盖住「全览/定位」。
          emit("info", "已按网络定位显示「" + (hit.city || "你所在的市") + "」", "locate");
        } else {
          emit("info", "未拿到精确定位，已显示「" + cityName + "」", "locate");
        }
      }
      return me.bd;
    });
  }

  /* 服务端 IP 定位：一次页面只问一次（结果缓存 6 小时，失败 60 秒）。
     它返回的是**城市级**坐标，只用来决定"地图先落在哪"，不能当精确定位。 */
  var ipPromise = null;

  function ipCity() {
    if (!ipPromise) {
      ipPromise = fetch("/api/ip_location", {
        credentials: "same-origin",
        headers: { Accept: "application/json" }
      })
        .then(function (res) { return res.ok ? res.json() : null; })
        .catch(function () { return null; })
        .then(function (data) {
          if (!data || !data.ok) return null;
          return {
            point: toPoint(data.lat, data.lng),
            city: String(data.city || "").replace(/市$/, ""),
            district: data.district || "",
            via: "ip"
          };
        });
    }
    return ipPromise;
  }

  /** 兜底来的点是"城市中心"，用街道级视野只会停在那座城市的某个路口，
   *  看起来像定到了错地方。精确坐标才给 15。 */
  function zoomFor() { return me.precise ? 15 : 11; }

  /* ------------------------------------------------------------------ */
  /* 手动选点                                                            */
  /* ------------------------------------------------------------------ */

  /* 为什么是"拖动地图 + 中心图钉"，而不是"点一下地图落个点"：
     手指按下去的地方会被指头盖住，点完想微调只能重来；而图钉钉在正中央，
     手指可以停在任意空白处，边拖边看，松手就落位。微信「发送位置」用的是
     同一套交互，用户不用学。

     它也是目前**唯一能把位置落到街道/楼**的路：浏览器精确定位依赖
     Google / Mozilla 的 Wi-Fi 指纹库，境内整条不通；IP 只到城市。 */

  var MINE_KEY = "lx_my_pos";

  var pick = {
    on: false,
    point: null,     // 图钉此刻对应的坐标
    label: "",       // 逆地理回来的短地址
    seq: 0,          // 请求序号：拖走之后旧响应必须作废
    timer: 0,        // 防抖句柄
    prevSnap: "",    // 进选点前抽屉的吸附状态，退出时要还原
    layer: null,
    tip: null,
    ok: null
  };

  /* 选点时把底栏收到最矮：它默认占 44%，图钉在容器几何中心，
     俩刚好撞在一起 —— 实测「就是这里」正好压在图钉上，针尖看不见。
     收起来之后地图可用区基本完整，也符合"我在看地图"的意图。 */
  function collapseSheet() {
    var s = document.getElementById("route-sheet");
    if (!s) return;
    pick.prevSnap = s.dataset.snap || "";
    s.dataset.snap = "peek";
  }

  function restoreSheet() {
    if (!pick.prevSnap) return;
    var s = document.getElementById("route-sheet");
    if (s) s.dataset.snap = pick.prevSnap;
    pick.prevSnap = "";
  }

  function pickLayer() {
    if (pick.layer && pick.layer.isConnected) return pick.layer;
    var host = document.getElementById("route-overlay");
    if (!host) return null;
    var el = document.createElement("div");
    el.className = "pick-layer";
    el.hidden = true;
    el.innerHTML =
      '<div class="pick-tip"><span class="pick-tip-main">拖动地图，把图钉对准你的位置</span></div>' +
      '<div class="pick-pin" aria-hidden="true"></div>' +
      '<div class="pick-bar">' +
      '<button type="button" class="pick-cancel">取消</button>' +
      '<button type="button" class="pick-ok">就是这里</button>' +
      "</div>";
    host.appendChild(el);
    pick.layer = el;
    pick.tip = el.querySelector(".pick-tip-main");
    pick.ok = el.querySelector(".pick-ok");
    el.querySelector(".pick-cancel").addEventListener("click", stopPick);
    pick.ok.addEventListener("click", commitPick);
    return el;
  }

  function setTip(text, busy) {
    if (!pick.tip) return;
    pick.tip.textContent = text;
    pick.tip.classList.toggle("busy", !!busy);
  }

  function startPick() {
    var el = pickLayer();
    if (!el || !map) return;
    pick.on = true;
    pick.seq += 1;              // 让还没回来的旧请求失效
    pick.label = "";
    if (pick.ok) pick.ok.disabled = true;
    el.hidden = false;
    collapseSheet();
    setTip("拖动地图，把图钉对准你的位置");
    // 从已有位置起步；没有就从当前视野开始，别把人甩回全国视图
    if (me.precise && me.bd) centerOn(me.bd, 16);
    else { try { map.setZoom(16); } catch (e) { /* ignore */ } }
    readPick();
  }

  function stopPick() {
    if (!pick.on) return;
    pick.on = false;
    pick.seq += 1;
    if (pick.timer) { clearTimeout(pick.timer); pick.timer = 0; }
    if (pick.layer) pick.layer.hidden = true;
    restoreSheet();
  }

  /** `idle` 一来就排一次识别，但只认最后一次。
   *
   *  拖动时 `idle` 会连着来两三条（松手一条、惯性结束一条、瓦片加载完一条），
   *  直接每次去问会白白消耗 6000/日 的 geocoder 配额。 */
  function schedulePick() {
    if (!pick.on) return;
    if (pick.timer) clearTimeout(pick.timer);
    pick.timer = setTimeout(readPick, 420);
  }

  function readPick() {
    pick.timer = 0;
    if (!pick.on || !map) return;
    var c = null;
    try { c = map.getCenter(); } catch (e) { return; }
    if (!c) return;

    var pt = toPoint(c.lat, c.lng);
    pick.point = pt;
    var seq = ++pick.seq;
    if (pick.ok) pick.ok.disabled = true;
    setTip("正在识别这里的地址…", true);

    var url = "/api/reverse_geocode?lat=" + Number(pt.lat).toFixed(6) +
      "&lng=" + Number(pt.lng).toFixed(6);
    fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) { return res.ok ? res.json() : null; })
      .then(function (data) {
        if (!pick.on || seq !== pick.seq) return;   // 用户已经拖走了
        var label = data && data.ok ? String(data.label || data.address || "") : "";
        pick.label = label;
        setTip(label || "没查到门牌，确认后只记坐标");
        if (pick.ok) pick.ok.disabled = false;
      })
      .catch(function () {
        if (!pick.on || seq !== pick.seq) return;
        pick.label = "";
        setTip("地址没查出来，确认后只记坐标");
        if (pick.ok) pick.ok.disabled = false;
      });
  }

  function commitPick() {
    if (!pick.point) return;
    var pt = pick.point;
    var label = pick.label;

    me.bd = pt;
    me.precise = true;
    me.accuracy = 0;            // 手点的点没有"精度半径"这回事
    me.tried = true;
    me.manual = true;
    me.label = label;
    if (me.circle) { try { me.circle.setGeometries([]); } catch (e) { /* ignore */ } }

    placeMe();
    if (!st.points.length && !st.segs.length) centerOn(me.bd, 16);
    stopPick();
    saveMine(pt, label);
    emit(
      "info",
      label ? "我的位置：已设为「" + label + "」" : "我的位置：已手动设置",
      "mine"
    );
  }

  function saveMine(pt, label) {
    try {
      localStorage.setItem(
        MINE_KEY,
        JSON.stringify({ lat: pt.lat, lng: pt.lng, label: label || "", ts: Date.now() })
      );
    } catch (e) {
      // 隐私模式 / 存储被禁用：这次照样能用，只是下次要重指一遍。
      // 绝不能因为存不下就把已经画上去的点撤掉。
    }
  }

  function adoptMine() {
    var raw = null;
    try { raw = localStorage.getItem(MINE_KEY); } catch (e) { return false; }
    if (!raw) return false;
    try {
      var o = JSON.parse(raw);
      var lat = Number(o.lat);
      var lng = Number(o.lng);
      if (!isFinite(lat) || !isFinite(lng)) return false;
      me.bd = toPoint(lat, lng);
      me.label = String(o.label || "");
      me.precise = true;
      me.tried = true;
      me.manual = true;
      return true;
    } catch (e) {
      return false;
    }
  }

  function locate(force) {
    if (!map) return Promise.resolve(null);

    // 手动设的点优先级最高 —— 用户自己指的，比"注定超时的浏览器定位"和
    // "只到城市的 IP"都可信。force 也不覆盖它：想改请点「设位置」。
    if (!me.manual) adoptMine();
    if (me.manual && me.bd) {
      me.tried = true;
      placeMe();
      if (!st.points.length && !st.segs.length) centerOn(me.bd, 16);
      return Promise.resolve(me.bd);
    }

    if (!force && me.tried) {
      if (!st.points.length && !st.segs.length && me.bd) { centerOn(me.bd, zoomFor()); }
      return Promise.resolve(me.bd);
    }

    if (!navigator.geolocation) return cityFallback();

    // 先按 IP 把视野落到你所在的城市（**只挪视野，不画点、不提示**），
    // 免得在全国视图上干等浏览器定位超时。定位成功后会再精确到街道。
    if (!st.points.length && !st.segs.length && !me.bd) {
      ipCity().then(function (hit) {
        if (hit && hit.point && !me.bd && !st.points.length && !st.segs.length) centerOn(hit.point, 11);
      });
    }

    return new Promise(function (resolve) {
      var done = false;
      var timer = setTimeout(function () {
        if (done) return;
        done = true;
        resolve(cityFallback());
      }, 4000);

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
          if (!st.points.length && !st.segs.length) { centerOn(me.bd, 15); }
          retract("locate");
          // 蓝点外面那个圈是**误差半径**（``me.accuracy``，单位米），不是装饰。
          // 不说明的话，用户看到"点外面套一个大圈"只会觉得地图坏了 ——
          // 实测就有人这么问。只在用户主动点「定位」时说，自动定位那次不说。
          if (force) {
            var acc = Math.round(me.accuracy || 0);
            emit("info", acc > 20 ? "已定位（误差约 " + acc + " 米）" : "已定位", "locate");
          }
          resolve(me.bd);
        },
        function () {
          if (done) return;
          done = true;
          clearTimeout(timer);
          // 拒绝授权、非 HTTPS（内网 IP）、超时都走这里 —— 文案不能写"你拒绝了"
          resolve(cityFallback());
        },
        // 内层超时（3.5s）比外层（4s）略早，让"超时"走 geolocation 的 error 回调，
        // 而不是外层定时器直接 resolve —— 两条路都收敛到 cityFallback，顺序更可控。
        { enableHighAccuracy: false, timeout: 3500, maximumAge: 60000 }
      );
    });
  }

  /* ------------------------------------------------------------------ */
  /* 「用当前位置」按钮                                                   */
  /* ------------------------------------------------------------------ */

  /** 只问浏览器要一次定位 —— 不依赖地图实例（首页还没有地图也能用）。
   *  失败 / 拒绝授权 / 非 HTTPS（此时浏览器直接走 error）一律 resolve(null)：
   *  **绝不退回 IP 或城市中心**，那是"你在哪座城"，不是"你在哪"。 */
  function geoOnly() {
    if (!navigator.geolocation) return Promise.resolve(null);
    return new Promise(function (resolve) {
      navigator.geolocation.getCurrentPosition(
        function (pos) {
          var g = wgs84ToGcj02(pos.coords.longitude, pos.coords.latitude);
          resolve({
            lat: g.lat,
            lng: g.lng,
            accuracy: pos.coords.accuracy || 0,
            source: "gps",
            label: ""
          });
        },
        function () { resolve(null); },
        { enableHighAccuracy: false, timeout: 8000, maximumAge: 60000 }
      );
    });
  }

  /** 现在**确定**知道的位置：手动选的点，或真正成功过的浏览器定位。
   *  IP / 城市中心兜底的 me.bd 不算 —— 那种精度几十公里，当"我在哪"会误导。 */
  function currentPos() {
    if (!me.bd) return null;
    if (me.manual) {
      return { lat: me.bd.lat, lng: me.bd.lng, accuracy: 0, source: "manual", label: me.label || "" };
    }
    if (me.precise) {
      return { lat: me.bd.lat, lng: me.bd.lng, accuracy: me.accuracy || 0, source: "gps", label: "" };
    }
    return null;
  }

  /** 给对话里的「用当前位置」按钮用：返回真实位置；拿不到返回 null。
   *  地图已就绪就走 locate()（顺手把蓝点也画上）；还没建地图（首页）就直接问浏览器。 */
  function ensurePos() {
    var known = currentPos();
    if (known) return Promise.resolve(known);
    if (map) {
      return locate(true).then(function () { return currentPos(); });
    }
    return geoOnly();
  }

  /* ------------------------------------------------------------------ */
  /* 绘制                                                                */
  /* ------------------------------------------------------------------ */

  /* 图上的"小东西"（序号徽标、地名、站点圆点、换乘环点）全部是 DOM 节点，
     不用 SDK 的 Label/Marker。**实测**（百度那版，2026-11-17）：移除 Label 只摘掉
     地图内部引用，对应的 div 还留在容器里 —— 每重画一次就多叠一层，数据一换旧标签
     全浮出来（跨城演示里同时出现两个"起"就是这么来的）。腾讯的 Label 没有这个
     毛病，但 DOM 这套已经跑通、样式更自由，换底图时**原样保留**。 */
  var PINS = [];
  /* 本轮绘制里带编号节点（起/终/途经）的名字集合：drawStations 据此跳过重名标签 */
  var nodeNames = {};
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
      try { px = map.projectToContainer(pin.point); } catch (e) { px = null; }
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

  /** 节点地名归一：去空白、去括号注释（"长隆（游客中心）" 与 "长隆" 是同一处）。 */
  function nodeName(p) {
    var n = p && p.name ? String(p.name) : "";
    if (window.App && window.App.placeName) n = window.App.placeName(p, "");
    return n.replace(/\s+/g, "").replace(/[（(][^)）]*[)）]/g, "");
  }

  /** 两点间大致距离（米）。只用来挡"异地同名"，精度不需要高。 */
  function nodeMeters(a, b) {
    var R = 6371000;
    var p1 = (Number(a.lat) * Math.PI) / 180;
    var p2 = (Number(b.lat) * Math.PI) / 180;
    var dp = p2 - p1;
    var dl = ((Number(b.lng) - Number(a.lng)) * Math.PI) / 180;
    var x = Math.sin(dp / 2) * Math.sin(dp / 2) +
      Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) * Math.sin(dl / 2);
    return 2 * R * Math.asin(Math.min(1, Math.sqrt(x)));
  }

  /** 两个节点是不是同一处。**坐标判等不够**：跨城段是"门到门"复合段，它的
   *  起终点（创景路 / 长隆游客中心）与市内接驳段的同名点差 945~1016 m，
   *  不合并就会在起点、终点各叠出两颗导航点（一颗"起"，旁边还挂个"2"）。
   *  判据：坐标重合（<80 m）直接认；否则按地名相等/互相包含 + 5 km 内否决
   *  异地同名（与 tabs.js 的 samePlace 同一口径）。 */
  function sameNode(a, b) {
    if (!a || !b) return false;
    var la = Number(a.lat), lb = Number(b.lat), ga = Number(a.lng), gb = Number(b.lng);
    if (!isFinite(la) || !isFinite(lb) || !isFinite(ga) || !isFinite(gb)) return false;
    if (Math.abs(la - lb) < 0.0008 && Math.abs(ga - gb) < 0.0008) return true;
    var na = nodeName(a), nb = nodeName(b);
    if (!na || !nb) return false;
    var hit = na === nb ||
      (na.length >= 2 && nb.length >= 2 &&
        (na.indexOf(nb) >= 0 || nb.indexOf(na) >= 0));
    if (!hit) return false;
    return nodeMeters(a, b) <= 5000;
  }

  /** 一次绘制的全部节点（按出现顺序去重），用于"起 / 1 / 2 / 终"编号。
   *
   *  **门到门跨城段（scope = "cross"）的端点不进节点表**（多段时）：
   *  它的 from / to 就是整趟的出发地与目的地（例：创景路 → 长隆游客服务中心），
   *  与首段起点、末段终点是同一处，但坐标差几百米、名字也不完全相等
   *  （"坪山区创景路" vs "创景路"、"长隆野生动物世界" vs "长隆游客服务中心"），
   *  按坐标/地名都合并不掉，硬加进来就会在起点、终点旁边再叠一颗编号钉。
   *  端点交给首段和末段去标：跨城段若不是首段就不出 from，不是末段就不出 to。 */
  function collectNodes(segs) {
    var out = [];
    segs.forEach(function (s, idx) {
      var drop = {};
      // 拆出来的城际段（rideOnly）两端是**车站**，不是整趟的起终点：
      // 必须进节点表，地图上才有「1 深圳北站 / 2 珠海站」的序号；只有门到门
      // 复合段（端点 = 整趟起终点，与首末段重复）才按位置丢弃
      if (s.scope === "cross" && !s.rideOnly && segs.length > 1) {
        if (idx > 0) drop.from = true;
        if (idx < segs.length - 1) drop.to = true;
      }
      [["from", s.from], ["to", s.to]].forEach(function (pair) {
        if (drop[pair[0]]) return;
        var p = pair[1];
        if (!p) return;
        for (var i = 0; i < out.length; i += 1) {
          if (sameNode(out[i], p)) return;
        }
        out.push(p);
      });
    });
    return out;
  }

  /* 折线只有**一个** MultiPolyline 图层，每段是图层里的一条 geometry。
   *
   *  为什么不像百度那样"一段一个 Polyline 对象"：腾讯 GL 的覆盖物是**图层制**
   *  （`addOverlay` / `removeOverlay` 这套没有对应物），一个图层里放几何，
   *  样式靠 `styleId` 引用样式表。好处是重画只是 `setGeometries([])`，
   *  不会像"逐个 removeOverlay"那样漏掉对象、越叠越多。
   *
   *  白边也不再画第二根线：`PolylineStyle` 自带 `borderWidth` / `borderColor`，
   *  描边是渲染器画的，比"两根线叠起来"更不容易在拐角处露怯。 */
  var lineLayer = null;       // TMap.MultiPolyline
  var lineStyles = {};        // styleId -> TMap.PolylineStyle
  var lineGeomById = {};      // geometryId -> geometry（更新样式时要整条传回去）
  var lineRecById = {};       // geometryId -> {seg, baseWeight, baseOpacity, color, dashed, casing}
  var geomSeq = 0;

  function hexToRgba(hex, alpha) {
    var h = String(hex || "#1f7aec").replace("#", "");
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    var n = parseInt(h, 16);
    if (!isFinite(n)) return "rgba(31,122,236," + alpha + ")";
    return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + alpha + ")";
  }

  /** 按"颜色+宽度+透明度+虚线+包边"取样式。同样的组合只建一次 ——
   *  一段行程里二十几条线往往只有五六种样子，逐条建样式会白占内存。 */
  function lineStyleId(rec) {
    var key = [rec.color, rec.weight, Math.round(rec.opacity * 100),
      rec.dashed ? "d" : "s", rec.casing ? "c" : ""].join("|");
    if (!lineStyles[key]) {
      // 描边宽度跟着线宽走。以前固定 5px：5px 的细线套一圈 5px 白边，白边比
      // 线本身还宽，压淡的对照线就成了一根发白的水印（用户："这条线依然非常淡"）。
      var border = rec.casing ? Math.max(2, Math.round(rec.weight / 3)) : 0;
      var spec = {
        color: hexToRgba(rec.color, rec.opacity),
        width: rec.weight,
        borderWidth: border,
        borderColor: "#ffffff",
        lineCap: "round"
      };
      // 实线不传 dashArray：`[0, 0]` 这种"零长虚线"没有意义，能少给一个
      // 未知参数就少一个变量（这个文件里已经被"看着无害的参数"坑过两次）。
      if (rec.dashed) spec.dashArray = [10, 8];
      lineStyles[key] = new TMap.PolylineStyle(spec);
      if (lineLayer) {
        try { lineLayer.setStyles(lineStyles); } catch (e) {
          // 吞异常会让"样式改不动"变成一只无声的 bug（画面永远是旧宽度）
          if (typeof window !== "undefined") window.__styleErr = String(e);
        }
      }
    }
    return key;
  }

  /** 清理路线相关的 overlay。
   *  **不动"我的位置"**：它的 DOM 节点与精度圈单独维护（见 placeMe/syncMe）。 */
  function clearAllOverlays() {
    if (!map) return;
    if (lineLayer) { try { lineLayer.setGeometries([]); } catch (e) { /* ignore */ } }
    lineStyles = {};
    lineGeomById = {};
    lineRecById = {};
    clearPins();
    st.lines = [];
  }

  /** 同段"其他方案"的透明度。
   *  0.18 在浅色底图上几乎看不见（截图要放大两倍才认得出走向），等于白画；
   *  0.3 既退到背景又能看出"另一条往哪边走"。 */
  var DIM_OPT_OPACITY = 0.3;

  /** 选中某一段后，**其他段**的透明度。
   *
   *  0.2 时用户的原话是"几乎看不出路线" —— 选中第二段之后，第一段整条消失，
   *  只剩下选中那段孤零零挂在图上，"这条路线一共两段、另一段从哪到哪"就没法看了。
   *  压淡的目的是**退到背景**，不是抹掉：0.45 还认得出走向，也不和选中段抢。 */
  var DIM_SEG_OPACITY = 0.45;

  /** 多方案组时，**未选中的其他方案组**的透明度。
   *  比"同组里没选中的段"再淡一档：它只是让人知道还有别的选择，不能和当前
   *  方案的线抢注意力（两套大方案同时满色 = 用户说的"两个路线都出现在地图上"）。 */
  var DIM_PLAN_OPACITY = 0.26;

  /** 这一段属于哪个方案组（tabs.js 的 assignPlanKeys 统一生成）。 */
  function segPlanKey(seg) {
    return (seg && seg.planKey) || "";
  }

  /** 这批分段里出现过哪些方案组 key（按出现顺序去重）。 */
  function planKeysOf(segs) {
    var out = [];
    (segs || []).forEach(function (s) {
      var k = segPlanKey(s);
      if (k && out.indexOf(k) < 0) out.push(k);
    });
    return out;
  }

  /** 这一段是否属于**未被选中**的另一个方案组。单方案/无分组时恒为 false。 */
  function isPlanFar(i) {
    if (!st.activePlan) return false;
    if (planKeysOf(st.segs).length < 2) return false;
    var k = segPlanKey(st.segs[i]);
    return !!k && k !== st.activePlan;
  }

  /** 聚焦某一步时，"这算不算一个点"的阈值（度，约 60 米）。
   *
   *  站内换乘那种腿是 ``distance=0``：两个坐标**完全一样**。交给 ``fitBounds``
   *  会让 SDK 一路放大到 19 级街道图 —— 屏幕上一根线都没有（本来就没有），
   *  底下全是路口和店铺名，看着像"地图跳到了别的地方去"。实测点南油那段
   *  0 米换乘就是这个效果（截图 2026-12-07）。 */
  var NEAR_ZERO_SPAN = 0.0006;

  /** 退化步段的定级：17 级能同时看见换乘站和两条地铁的走向，
   *  又不会把整段路缩成一根蚂蚁。 */
  var NEAR_ZERO_ZOOM = 17;

  /** 画一根线。公交方案里一段行程含多种交通方式，会调多次 —— 所以这里只管
   *  "画一根"，"哪几根属于同一张卡片"由 ``st.lines[i]``（几何 id 数组）表达。
   *
   *  **选中态的样式在这里就定好**，不靠事后改 styleId。
   *  以前是画完再用 applyActive() 换样式 + updateGeometries()，实测 rec 和
   *  geometry.styleId 都变成 8px 了，画面仍是 5px（量像素：切换前后完全一样）。
   *  所以"选中的加粗、非选中压淡"前移到构造 geometry 之前，
   *  切段时整层重画（see focusSegment）。 */
  function pushLine(points, style, i, opts) {
    var opt = opts || {};
    if (!map || !lineLayer || !points || points.length < 2) return null;

    var baseWeight = opt.weight || style.weight;
    var baseOpacity = opt.opacity == null ? 0.95 : opt.opacity;
    var optNo = opt.opt == null ? 0 : opt.opt;

    // 三档：整段不在焦点 0.45 < 同段其他方案 0.3 < 当前方案满色 + 加粗。
    //
    // 注意**没有选中段时也要分档**：一段公交会带回 2~3 套走法，全按原样画
    // 就是三条细线叠在一处、互相盖住，远看只剩一根发灰的细线 —— 用户的原话是
    // "这条线依然非常淡"。所以"当前方案"一直加粗到底，其余方案一直压淡；
    // 选中某段只是把**别的段**再压一档。
    var selected = st.active === i;
    var isAct = optNo === activeOptOf(i);
    var far = isPlanFar(i);
    var weight = baseWeight;
    var opacity = baseOpacity;
    if (far) {
      // 未选中的方案组：整组退到背景参照（不按段内方案分档，也不再包白边）
      opacity = DIM_PLAN_OPACITY;
    } else if (st.active >= 0 && !selected) {
      opacity = DIM_SEG_OPACITY;
    } else if (!isAct) {
      opacity = DIM_OPT_OPACITY;
    } else {
      opacity = 1;
      weight = baseWeight + 3;
    }

    var rec = {
      seg: i,
      color: style.color,
      weight: weight,
      baseWeight: baseWeight,
      baseOpacity: baseOpacity,
      opacity: opacity,
      dashed: !!opt.dashed,
      // 只有满色的主线才包白边：白边是不透明的，压在压淡的对照线外面
      // 会把它糊成一条发白的水印，比不包还难认。
      casing: !opt.noCasing && opacity >= 1,
      // 这套线属于哪个方案。非公交段恒为 0 —— 它们只有一套走法，
      // 判定"是不是当前方案"时永远为真，不需要分支。
      opt: optNo
    };
    rec.styleId = lineStyleId(rec);

    var id = "ln" + (geomSeq += 1);
    var geometry = { id: id, styleId: rec.styleId, paths: points };
    lineGeomById[id] = geometry;
    lineRecById[id] = rec;
    st.lines[i] = (st.lines[i] || []).concat(id);
    return id;
  }

  /** 把这一轮构造好的线**一次性**交给图层，并排好谁压谁。
   *
   *  1) **必须批量**。以前每根线自己 `add([g])`，两段路线时先画的那一段（下标 0）
   *     整段不显示 —— 13 条 geometry 都在图层里、坐标也投得出来，就是画不出。
   *  2) **后画的压在上面**，所以"要显眼的那套"必须排在数组最后。这一步不能
   *     靠推入顺序碰运气：`drawAll` 是按段遍历的，段 0 的选中方案先推、段 1 的
   *     0.45 参照线后推，结果段 1 的淡线压住了段 0 的加粗橙线，中间 10 个
   *     设备像素被冲成浅橙 —— 用户的原话是"地铁的橙色很淡，几乎看不到"。
   *     所以这里显式按 rank 排序，rank 0（选中段的当前方案）排最后。
   */
  function flushLines() {
    if (!lineLayer) return;
    var rows = [];
    st.lines.forEach(function (ids, i) {
      (ids || []).forEach(function (id) {
        var g = lineGeomById[id];
        var rec = lineRecById[id];
        if (!g || !g.paths || g.paths.length < 2) return;
        // rank 越小越该显眼：选中段 0 / 其他段 2 / 未选中的方案组 4；段内当前方案 +0、其他方案 +1
        var rank = (isPlanFar(i) ? 4 : 0) + (st.active === i ? 0 : 2) + (rec && rec.opt === activeOptOf(i) ? 0 : 1);
        rows.push({ g: g, rank: rank });
      });
    });
    // 稳定排序，按 rank **从大到小**入数组：rank 0（选中段的当前方案）排在最后，
    // 也就是最后画、压在最上面。同档内部保持原来的先后。
    rows.sort(function (a, b) { return b.rank - a.rank; });
    var all = rows.map(function (r) { return r.g; });
    // 样式表**先**落地，几何**后**设置。同一帧里连着调时，实测有一部分线
    // 拿不到刚创建的样式（图层里明明有 28 条 geometry，画面只出来一半）。
    try { lineLayer.setStyles(lineStyles); } catch (e) { /* ignore */ }
    setTimeout(function () {
      try { lineLayer.setGeometries(all); } catch (e) { /* ignore */ }
    }, 0);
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
  function drawStations(leg, style, skip) {
    if (skip) return;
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
      // 编号节点（起/终/途经站）已经画过名字：再写一遍会在同一点叠出两颗"深圳北站"
      if (nodeNames[nodeName({ name: s.name })]) return;
      addPin(esc(s.name), pt, 6, -7, "route-station-name");
    });
  }

  /** 换乘点：第 N 趟车的下车点 = 第 N+1 趟车的上车点，用**环点**标出来。
   *  实心点是"沿线经过的站"，环点是"在这里换车" —— 两种含义不能长一样。 */
  function markTransfers(rides, skip) {
    if (skip) return;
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
   *  **一套方案一组线**：腾讯一次请求就带回 2~3 条走法（见 P3 的 options），
   *  全画上去、被选中的那套满色，其余压淡。只画第一套的话，用户点"方案 2"
   *  看到卡片变了、地图没变，会以为切换没生效。
   *
   *  跨城段（高铁/航班）用**虚线**：它本来就不是一段可以照着走的路，
   *  而是一条"从深圳北到北京西"的示意连线。虚线在这里表示"这一段是直连的
   *  示意"，颜色仍按交通方式区分。 */
  function drawTransitSeg(seg, i) {
    var list = variantList(seg);
    if (!list.length) { drawSegLine(seg, i); return; }

    var act = activeOptOf(i);
    // 未选中的方案组只画淡线；站点环/换乘点不给它标（否则两套路线的站名叠在一起，
    // 看不出当前在看哪一套）。
    var farPlan = isPlanFar(i);

    // 谁压在上面由 `flushLines()` 统一排（靠前的在上），这里只负责把
    // 选中的那套排到最后推入，读起来顺一点，对最终层级没有影响。
    var draws = [];
    var actItem = null;
    list.forEach(function (item) {
      if (item.variant === act) actItem = item;
      else draws.push(item);
    });
    if (actItem) draws.push(actItem);

    var drawn = 0;
    draws.forEach(function (item) {
      var isAct = item === actItem;
      var rides = [];

      (item.legs || []).forEach(function (leg) {
        var isWalk = leg.kind !== "ride";
        var kind = isWalk ? "walk" : (leg.vehicle || "bus");
        var style = LEG[kind] || LEG.bus;
        var hop = !!STRAIGHT_MODES[kind];

        var points = hop ? straightLeg(leg) : legPoints(leg);
        if (points.length < 2) points = straightLeg(leg);
        if (points.length < 2) return;

        pushLine(points, style, i, {
          opt: item.variant,
          // 步行是细线，再包一圈白边就跟主线糊成一条了
          noCasing: isWalk,
          dashed: hop,
          opacity: isWalk ? 0.9 : 0.95
        });
        drawn += 1;

        if (!isWalk) {
          rides.push(leg);
          // 站点环只标选中的那套：三套各标一遍，同一站会套三个圈，
          // 地图上一片麻点，反而看不出自己在看哪条。
          // 拆出来的城际段只画头尾站（+ 中转站），这两站已是编号节点，不再叠圆点
          if (seg.rideOnly) { /* 站点由编号节点标出 */ }
          else if (isAct) drawStations(leg, style, farPlan);
        }
      });

      if (isAct) markTransfers(rides, farPlan);
    });

    // 一段都没画出来（legs 全是不足两点的残段）：退回直线示意，
    // **不能留成空白** —— 那一段会从地图上凭空消失。
    if (!drawn) drawSegLine(seg, i);

    noteFit(seg, i, act);
  }

  /** 卡片那套和图上这套不是同一套走法时，说一句（每段每轮只说一次）。
   *
   *  P8 之后**新排**的路线不会走到这里：折线随产物走，明细与几何同源。
   *  但 2026-12-07 之前的历史产物仍是"按起终点现取"，那些会话里卡片可能写
   *  9 号线、图上画 13 号线 —— 以前这种不一致是**静默**的，点某一步没反应，
   *  用户只能猜是地图坏了。宁可说一句"对不上"，也不要安静地骗人。
   */
  function noteFit(seg, i, v) {
    var fit = cardMapFit(seg, v);
    var key = "fit-" + i;
    if (fit && fit.ok === false) {
      if (st.fitWarn[i]) return;
      st.fitWarn[i] = true;
      // 说"卡片 / 地图"而不是"这一版"：抽屉顶上另有「第 N 版 / 共 M 版」，
      // "这一版"会被读成会话版本，而这里讲的是**同一版里的一套方案**。
      emit(
        "info",
        "卡片排的是 " + fit.card.join("、") + "，地图画的是 " + fit.map.join("、") +
          "；按步骤定位可能对不上",
        key
      );
      return;
    }
    if (st.fitWarn[i]) {
      st.fitWarn[i] = false;
      retract(key);
    }
  }

  /** 某段带的方案列表，规整成 `[{variant, legs, ...}]`。
   *
   *  缓存里统一存成 `{variants:[...]}`；`{legs:[...]}` 是 P5 之前的形状
   *  （服务重启后老会话仍可能从别处塞进来），这里兼容一下，免得整段消失。
   */
  function variantList(seg) {
    var entry = transitCache[cacheKeyOf(seg)];
    if (!entry) return [];
    if (entry.variants && entry.variants.length) return entry.variants;
    if (entry.legs) return [{ variant: 0, legs: entry.legs }];
    return [];
  }

  /** 这一段当前选中的方案号。
   *
   *  缺省取**列表里第一个真实存在的编号**，而不是写死 0：后端 `variant` 用的是
   *  原始下标，空方案会被跳过（见 `app/mapview.py`），编号完全可能从 1 开始。
   *  写死 0 时"默认选中那套"一根线也匹配不上，整段会被当成"其他方案"压淡 ——
   *  表现就是"这段路线怎么这么淡"，但卡片显示得好好的。 */
  function activeOptOf(i) {
    var v = st.activeOpt[i];
    if (v != null) return v;
    var list = variantList(st.segs[i] || {});
    return list.length ? list[0].variant : 0;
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

    // 站点标记：路线段按起点绿、终点橙、中间带序号；多点/单点标记按序显示圆点。
    // 多方案时只给**当前方案组**标站点/起终，别组的线退到背景（免得两套站名叠一起）。
    var marked = st.points.length > 0;
    var planSegs = [];
    st.segs.forEach(function (seg, i) { if (!isPlanFar(i)) planSegs.push(seg); });
    var nodes = marked ? st.points : collectNodes(planSegs);
    // 全程的"起 / 终"钉死在**当前方案组第一段的起点**与**最后一段的终点**（多段时就是
    // 第一段头、最后一段尾）。不能拿 nodes[0] / nodes[last] 充当：跨城复合段
    // 的端点会被 sameNode 合并、环线回到起点时尾也会被吞掉，最后一个节点
    // 未必是真正的终点。
    var head = !marked && planSegs.length ? planSegs[0].from : null;
    var foot = !marked && planSegs.length ? planSegs[planSegs.length - 1].to : null;
    nodeNames = {};
    nodes.forEach(function (p) {
      var key = nodeName(p);
      if (key) nodeNames[key] = true;
    });
    nodes.forEach(function (p, i) {
      var isStart = !!head && sameNode(p, head);
      var isEnd = !!foot && sameNode(p, foot) && !isStart;
      var text = marked
        ? (nodes.length > 1 ? String(i + 1) : "●")
        : isStart ? "起" : isEnd ? "终" : String(i);
      var cls = "route-stop" + (marked
        ? (nodes.length > 1 ? " mark" : " start")
        : (isEnd ? " end" : isStart ? " start" : "")) +
        (marked && st.activePoint === i ? " on" : "");
      // 起 / 终比途经点大一圈（26px），偏移取 -13 才居中
      var off = isStart || isEnd ? -13 : -11;
      addPin(
        '<span class="' + cls + '">' + esc(text) + "</span>",
        toPoint(p.lat, p.lng),
        off,
        off,
        isStart ? "pin-start" : isEnd ? "pin-end" : ""
      );
      // 名字放到序号圆点**右侧**，不放在正下方：底图自己的 POI 文字
      // 一律压在点位正下方，放同一个位置必然撞字（景点/商场尤其密）。
      // 名字是坐标串（``plan_route`` 收坐标入参）时不画：地图上多一个
      // 「22.48,113.91」的标签，比不画更糟。
      var label = window.App && window.App.placeName
        ? window.App.placeName(p, "")
        : (p.name || "");
      if (label) addPin(esc(label), toPoint(p.lat, p.lng), 4, -8, "route-name");
    });

    st.segs.forEach(function (seg, i) {
      // 有逐段几何就按段画（公交的步行/地铁，跨城的接驳/高铁/接驳）；
      // 没有才退回"两端一条线"。
      if (transitCache[cacheKeyOf(seg)]) {
        drawTransitSeg(seg, i);
        return;
      }
      drawSegLine(seg, i);
    });

    syncPins();       // 新加的 pin 先按当前视野摆好，不用等下一次拖动
    flushLines();     // 线统一在最后一次性交给图层（见 flushLines 注释）
  }

  /** 一段的点。``i`` 给出时只取**这一段当前选中那套方案**。
   *
   *  为什么不框所有方案（P5 曾这么做）：一次请求会带回 2~3 套并联走法，
   *  把三套一起框进来，视野被拉远一大截，路线在图上缩成一根细线 ——
   *  用户以为"没画出来"。真正要交代"另一套存在"的地方是方案 chip，
   *  不是把地图缩到看不见（P7 的口径）。
   */
  function segPointsOf(seg, i) {
    var list = variantList(seg);
    if (list.length) {
      var v = i == null ? list[0].variant : activeOptOf(i);
      var picked = variantPoints(seg, v);
      // 编号对不上（老几何 / 后端跳过的空方案）时退回第一套，别让视野落空
      return picked.length ? picked : variantPoints(seg, list[0].variant);
    }
    var out = [];
    var cached = pathCache[seg.key];
    if (cached) {
      cached.forEach(function (p) { out.push(toPoint(p.lat, p.lng)); });
    } else {
      out.push(toPoint(seg.from.lat, seg.from.lng), toPoint(seg.to.lat, seg.to.lng));
    }
    return out;
  }

  function pathPoints() {
    if (st.points.length) {
      return st.points.map(function (p) { return toPoint(p.lat, p.lng); });
    }
    var pts = [];
    st.segs.forEach(function (seg, i) {
      // 多方案时只框当前选中的那一组：把几套方案一起框进来会缩成一小团
      if (isPlanFar(i)) return;
      segPointsOf(seg, i).forEach(function (p) { pts.push(p); });
    });
    return pts;
  }

  /** 某一套方案自己的点（不含同段的其他方案）。切方案时用它框视野。 */
  function variantPoints(seg, variant) {
    var out = [];
    var list = variantList(seg);
    for (var k = 0; k < list.length; k++) {
      if (list[k].variant !== variant) continue;
      ((list[k].legs) || []).forEach(function (leg) {
        (leg.points || []).forEach(function (p) {
          if (isFinite(p.lat) && isFinite(p.lng)) out.push(toPoint(p.lat, p.lng));
        });
      });
      break;
    }
    return out;
  }

  /** 某一套方案在**卡片侧**的步骤表（来自产物 payload）。
   *
   *  编号认 ``variant`` 字段，**认不出来就按下标** —— 卡片这套 opts 的顺序
   *  本来就等于几何 ``options`` 的顺序（同一个 direction 响应，tabs 的
   *  ``optList`` 依次编号），下标是一层合理的退路。
   *
   *  2026-12-07 的坑：``optList`` 当初漏了 ``variant``，于是
   *  ``Number(opts[k].variant) === Number(v)`` 永远不成立，落到最后一行
   *  **静默取第一套**的步骤。用户选了方案 2（13 号线→9 号线→12 号线）、
   *  地图也画对了，可比对时拿方案 1（13 号线→2 号线）的名字去线里找 9 号线，
   *  当然找不到 —— 界面上就成了"这一版排的是 13 号线、2 号线"这种自相矛盾的提示。
   *
   *  所以：**有 opts 就一定落在某一套上，落空返回 null，绝不悄悄退回第一套**。
   *  退回第一套会让"找不到线"看起来像地图缺数据，实际是拿错了方案。
   */
  function stepPoolOf(seg, v) {
    var opts = (seg && seg.opts) || [];
    if (!opts.length) return (seg && seg.steps) || null;
    for (var k = 0; k < opts.length; k++) {
      var ov = opts[k] && opts[k].variant != null ? Number(opts[k].variant) : k;
      if (ov === Number(v)) return opts[k].steps || null;
    }
    return null;
  }

  /** 某一套方案在**地图侧**的腿（来自几何）。 */
  function variantLegs(seg, v) {
    var list = variantList(seg);
    for (var k = 0; k < list.length; k++) {
      if (Number(list[k].variant) === Number(v)) return list[k].legs || [];
    }
    return [];
  }

  /** 卡片这套走法与图上这套走法**是不是同一套**。
   *
   *  只比"乘车段的线路名序列"：步行段没有名字，数量在不同方案里本来就不一样；
   *  线路名是用户唯一能对上号的东西（卡片写"地铁9号线"、图上画 13 号线，
   *  就是这个病最直观的样子）。
   *
   *  返回 ``null`` = 比不出来（任一侧没有名字，比如老几何缺 ``line``）——
   *  不当成不匹配，否则老会话会天天弹"不同源"。
   *  返回 ``{ok:false, card:[...], map:[...]}`` 时调用方要把差异说出来：
   *  **静默的错误最贵** —— 用户点了没反应，只会以为功能坏了。
   */
  function cardMapFit(seg, v) {
    var steps = stepPoolOf(seg, v);
    var legs = variantLegs(seg, v);
    if (!steps || !steps.length || !legs.length) return null;

    var card = [];
    for (var j = 0; j < steps.length; j++) {
      var s = steps[j];
      if (!s || s.kind === "walk") continue;
      var name = String(s.line || "").trim();
      if (name) card.push(name);
    }
    var map = [];
    for (var m = 0; m < legs.length; m++) {
      var leg = legs[m];
      if (!leg || leg.kind !== "ride") continue;
      var line = String(leg.line || "").trim();
      if (line) map.push(line);
    }
    if (!card.length || !map.length) return null;

    return { ok: card.join(">") === map.join(">"), card: card, map: map };
  }

  /** 这一步的"身份证"：方式 + 线路名。来自卡片（产物 payload），不是几何。
   *
   *  ``steps``（卡片明细）与 ``legs``（地图几何）**可能是两次不同请求的结果**：
   *  几何缓存按"起终点"存，同一条路先后规划两次会共用一份，而两次的换乘方案
   *  未必相同。实测「P6 验收」会话里卡片写「地铁13号线」、图上画的是
   *  「地铁2号线」直达 —— 只看 step 编号的话，点"13号线"会把视野框到 2 号线
   *  那一段上，比不框更糟。
   */
  function stepMetaOf(seg, v, step) {
    var pool = stepPoolOf(seg, v);
    if (!pool || !pool.length) return null;
    for (var j = 0; j < pool.length; j++) {
      if (pool[j] && Number(pool[j].step) === Number(step)) return pool[j];
    }
    return pool[Number(step)] || null;
  }

  /** 这条腿能不能代表这一步：方式要对；乘车段还要线路名对得上。
   *  名字缺失时不当成"不匹配" —— 老几何没有 ``line``，那已经是最好的线索了。
   *
   *  **两侧的 kind 不是一套词**：卡片把乘车细分成 ``subway`` / ``bus`` / ``rail``
   *  （见 tabs 的 ``legKind``），几何只有 ``walk`` / ``ride``。所以这里只能用
   *  "是不是步行"来判，拿 ``=== "ride"`` 比会一次也命中不了。
   */
  function legFitsStep(leg, meta) {
    if (!leg) return false;
    if (!meta) return true;
    var wantRide = meta.kind !== "walk";
    if ((leg.kind === "ride") !== wantRide) return false;
    if (!wantRide) return true;
    var a = String(leg.line || "").trim();
    var b = String(meta.line || "").trim();
    return !a || !b || a === b;
  }

  /** 这一步是**第几个**步行段（从 0 数）；不是步行步就返回 -1。
   *  步行段没有名字，两份响应错位时只能按出现次序对。 */
  function walkOrdinalOf(seg, v, step) {
    var pool = stepPoolOf(seg, v);
    if (!pool) return -1;
    var nth = 0;
    for (var j = 0; j < pool.length; j++) {
      if (!pool[j]) continue;
      if (Number(pool[j].step) === Number(step)) {
        return pool[j].kind === "walk" ? nth : -1;
      }
      if (pool[j].kind === "walk") nth += 1;
    }
    return -1;
  }

  /** 某一段、某套方案里**第 step 步**的折线点（空数组 = 这一步没有几何）。
   *
   *  一个 step 在地图上就是一根线（步行/地铁各一根）。匹配分四层，越往后越宽，
   *  但**任何一层对不上就返回空** —— 卡片据此不高亮。框到错误的那一步，比
   *  "点了没反应"更让人困惑（用户会以为地图坏了）。
   *
   *  1. ``step`` 编号 + 线路名都对得上：明细与几何同一次请求，正常情况；
   *  2. 只按线路名找：两次请求错位时唯一可靠的东西；
   *  3. 步行段按"第几个步行"找：它没有名字；
   *  4. 完全没有明细（老产物）才退回下标 —— 这时没有别的线索了。
   */
  function stepPointsOf(seg, v, step) {
    var list = variantList(seg);
    var item = null;
    for (var k = 0; k < list.length; k++) {
      if (Number(list[k].variant) === Number(v)) { item = list[k]; break; }
    }
    // 编号对不上就**不框**：以前退回第一套，会把视野框到另一个方案上。
    if (!item) return [];

    var legs = item.legs || [];
    var meta = stepMetaOf(seg, v, step);
    var leg = null;

    for (var j = 0; j < legs.length; j++) {
      if (legs[j] && Number(legs[j].step) === Number(step) && legFitsStep(legs[j], meta)) {
        leg = legs[j];
        break;
      }
    }

    if (!leg && meta && meta.kind !== "walk" && meta.line) {
      var want = String(meta.line).trim();
      for (var m = 0; m < legs.length; m++) {
        if (legs[m] && legs[m].kind === "ride" &&
            String(legs[m].line || "").trim() === want) {
          leg = legs[m];
          break;
        }
      }
    }

    if (!leg && meta && meta.kind === "walk") {
      var nth = walkOrdinalOf(seg, v, step);
      var seen = 0;
      for (var n = 0; nth >= 0 && n < legs.length; n++) {
        if (!legs[n] || legs[n].kind === "ride") continue;
        if (seen === nth) { leg = legs[n]; break; }
        seen += 1;
      }
    }

    if (!leg && !meta) leg = legs[Number(step)] || null;
    if (!leg) return [];

    var pts = legPoints(leg);
    if (pts.length < 2) pts = straightLeg(leg);
    return pts.length >= 2 ? pts : [];
  }

  /** 点「地铁 9 号线 … N 站」这一行：框到那一步。
   *
   *  **不换方案** —— 用户点的是一步，不是"换一条走法"；但这一段要进入选中态，
   *  否则其他段还是满色，看不出自己在看哪一段。
   *
   *  返回 ``false`` = 这一步没有可用几何（腿被清洗丢了 / 老产物缺 points），
   *  卡片据此**不高亮**：点了没框过去却显示选中，比没反应更让人困惑。
   */
  function focusStep(i, v, step) {
    var seg = st.segs[i];
    if (!map || !seg) return false;
    var opt = v == null ? activeOptOf(i) : Number(v);
    var pk = segPlanKey(seg);
    var changed = st.active !== i || activeOptOf(i) !== opt ||
      (!!pk && planKeysOf(st.segs).indexOf(pk) >= 0 && st.activePlan !== pk);
    if (pk && planKeysOf(st.segs).indexOf(pk) >= 0) st.activePlan = pk;
    st.active = i;
    if (v != null) st.activeOpt[i] = opt;
    if (changed) drawAll();

    var pts = stepPointsOf(seg, opt, step);
    if (!pts.length) {
      // **说清楚为什么不动**：以前这里是静默返回 false，用户点了没反应，
      // 只能以为"点击坏了"。2026-12-07 之前的历史产物里，卡片与地图的
      // 明细/折线本来就是两次不同请求的结果，这种对不上是常有的事。
      var miss = cardMapFit(seg, opt);
      emit(
        "warn",
        miss && miss.ok === false
          ? "这一步在图上找不到对应的线（卡片排的是 " + miss.card.join("、") +
              "，地图画的是 " + miss.map.join("、") + "）"
          : "这一步没有可用的路线几何，已跳过定位",
        "focus-" + i
      );
      return false;
    }
    retract("focus-" + i);
    autoFit = false;
    // 0 米换乘这种退化步段不能 fitBounds（见 focusPoints）
    focusPoints(pts);
    return true;
  }

  /** 切某一段的第几套方案（卡片上的「方案 2」之类）。
   *
   *  **不重新请求**：三套几何在第一次取几何时就一起回来了（P3），这里只换
   *  高亮并重画 —— 重画是因为站点环、换乘点只标选中的那套，靠 updateGeometries
   *  改透明度不够。
   */
  function selectOption(i, v) {
    var seg = st.segs[i];
    if (!seg) return;
    var n = variantList(seg).length;
    if (!n) return;
    v = Math.max(0, Math.min(n - 1, Number(v) || 0));
    if (activeOptOf(i) === v) return;

    st.activeOpt[i] = v;
    var pk = segPlanKey(seg);
    if (pk && planKeysOf(st.segs).indexOf(pk) >= 0) st.activePlan = pk;
    // 与 focusSegment 同理：样式在 pushLine 里定，重画才生效
    drawAll();
    // 这一段正被选中时，把视野跟到这套方案上：另一套可能远出屏幕，
    // 不跟过去就等于"点了没反应"。
    if (st.active === i) {
      var pts = variantPoints(seg, v);
      if (pts.length) { autoFit = false; fitVisible(pts); }
    }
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
      try { px = map.projectToContainer(p); } catch (e) { px = null; }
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
   *  腾讯 GL 的 `fitBounds(bounds, {padding})` **原生支持四边独立留白**
   *  （`{top,bottom,left,right}`，见 FitBoundsOptions），所以百度那套"把留白折成
   *  经纬度再加进取景框"的绕法整段删掉了：那时 `setViewport` 的 `margins` 不生效，
   *  才不得不自己算墨卡托包围盒。现在一次说清四边各让开多少即可 ——
   *  上边让开状态条、下边让开抽屉、左右各 24，剩下的交给 SDK。 */
  /** 一组点里最大的经纬跨度（度）；点不够就是 ``null``。 */
  function spanOf(pts) {
    var minLat = Infinity, maxLat = -Infinity;
    var minLng = Infinity, maxLng = -Infinity;
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i];
      var lat = Number(p && p.lat), lng = Number(p && p.lng);
      if (!isFinite(lat) || !isFinite(lng)) continue;
      if (lat < minLat) minLat = lat;
      if (lat > maxLat) maxLat = lat;
      if (lng < minLng) minLng = lng;
      if (lng > maxLng) maxLng = lng;
    }
    if (!isFinite(minLat) || !isFinite(minLng)) return null;
    return Math.max(maxLat - minLat, maxLng - minLng);
  }

  /** 这些点的中点（退化成一个点时就是那个点）。 */
  function midpointOf(pts) {
    var minLat = Infinity, maxLat = -Infinity;
    var minLng = Infinity, maxLng = -Infinity;
    for (var i = 0; i < pts.length; i++) {
      var p = pts[i];
      var lat = Number(p && p.lat), lng = Number(p && p.lng);
      if (!isFinite(lat) || !isFinite(lng)) continue;
      if (lat < minLat) minLat = lat;
      if (lat > maxLat) maxLat = lat;
      if (lng < minLng) minLng = lng;
      if (lng > maxLng) maxLng = lng;
    }
    if (!isFinite(minLat)) return null;
    return toPoint((minLat + maxLat) / 2, (minLng + maxLng) / 2);
  }

  /** 聚焦一组点：正常就框住它；**退化成一个点**时居中定级，见 NEAR_ZERO_SPAN。
   *
   *  为什么不能直接 ``fitBounds``：跨度 0 的边界框没有"最小可见范围"，
   *  SDK 只会一直放大到最大级别。用户点的是"站内换乘"这种 0 米步行，
   *  期望看到"在南油站里换乘"，而不是被扔进街道图里对着一个路口发呆。
   */
  function focusPoints(pts) {
    var span = spanOf(pts);
    if (span != null && span < NEAR_ZERO_SPAN) {
      var mid = midpointOf(pts);
      if (mid) { centerOn(mid, NEAR_ZERO_ZOOM); return; }
    }
    fitVisible(pts);
  }

  function fitVisible(pts) {
    if (!map || !pts.length) return;
    var bounds = boundsOf(pts);
    if (!bounds) return;

    var el = container();
    var W = el ? el.clientWidth : 0;
    var H = el ? el.clientHeight : 0;
    if (!W || !H) {
      try { map.fitBounds(bounds, { padding: 24 }); } catch (e) { /* ignore */ }
      return;
    }

    var box = visibleBox(W, H);
    var padding = {
      top: box.top,
      left: box.left,
      right: Math.max(24, W - box.right),
      bottom: Math.max(24, H - box.bottom)
    };
    try {
      map.fitBounds(bounds, { padding: padding });
    } catch (e) {
      try { map.fitBounds(bounds, { padding: 24 }); } catch (e2) { /* ignore */ }
    }
  }

  /** 一组点的经纬度包围盒。`null` = 没有可用的点。
   *  直接用 `LatLngBounds.extend()` 累积，不再自己算墨卡托 —— 边界框交给 SDK 判。 */
  function boundsOf(pts) {
    var bounds = null;
    pts.forEach(function (p) {
      var lat = Number(p && p.lat), lng = Number(p && p.lng);
      if (!isFinite(lat) || !isFinite(lng)) return;
      if (!bounds) bounds = new TMap.LatLngBounds(new TMap.LatLng(lat, lng), new TMap.LatLng(lat, lng));
      else bounds.extend(new TMap.LatLng(lat, lng));
    });
    return bounds;
  }

  function fitAll() {
    if (!map) return;
    var pts = pathPoints();
    if (st.points.length) {
      autoFit = true;
      focusPoints(pts);
      return;
    }
    if (!pts.length) {
      if (me.bd) { centerOn(me.bd, 15); }
      return;
    }
    autoFit = true;
    fitVisible(pts);
  }

  /** 退出选中：这一组方案的全部段按常规样式同时显示，其他方案组退到背景，
   *  并把这一组的路线框回视野（「查看全程」按钮，按组触发；不传 planKey 时
   *  沿用当前组）。 */
  function showAll(planKey) {
    if (!map) return;
    if (planKey && planKeysOf(st.segs).indexOf(planKey) >= 0) st.activePlan = planKey;
    st.active = -1;
    st.activePoint = -1;
    drawAll();
    fitAll();
  }

  /** 点位置卡片里的某一条：选中该标记、跳到它并放大（与 focusSegment 同理）。
   *  路线段用整段折线框视野，位置只有一个点，所以直接 centerOn + 近景级别。 */
  function focusPoint(i) {
    var p = st.points[i];
    if (!map || !p) return false;
    st.activePoint = i;
    drawAll();
    autoFit = false;
    centerOn(toPoint(p.lat, p.lng), NEAR_ZERO_ZOOM);
    return true;
  }

  function focusSegment(i) {
    var seg = st.segs[i];
    if (!map || !seg) return;
    var pk = segPlanKey(seg);
    if (pk && planKeysOf(st.segs).indexOf(pk) >= 0) st.activePlan = pk;
    st.active = i;
    // 整层重画：pushLine 会按新的选中态直接给出加粗/压淡后的样式。
    // 只改 styleId 再 updateGeometries 实测不生效（rec 是 8px、画面还是 5px），
    // 所以这里走"重建"这条唯一可靠的路径。切段是低频操作，几十条线重建无感。
    drawAll();
    autoFit = false;
    // 公交一段可能是"步行 + 地铁 + 步行"三根线，取整段的所有点，
    // 否则点第二张卡片只会框住其中一小截。只取**当前那套**（见 segPointsOf），
    // 三套并联一起框会把视野拉远到看不见。
    var pts = segPointsOf(seg, i);
    if (!pts.length) return;
    fitVisible(pts);
  }

  /* ------------------------------------------------------------------ */
  /* 真实折线                                                            */
  /* ------------------------------------------------------------------ */
  /** 几何请求带上"谁在看"。服务端只拿它记归属（删会话时一并清几何），
   *  不参与取数 —— 传空也照常画。 */
  function convQuery() {
    return st.conv ? "&conv=" + encodeURIComponent(st.conv) : "";
  }

  /** 一段几何的缓存键。
   *
   *  以前一律用 ``seg.key``（``mode|from|to``）—— 那只能区分"哪两个点之间"，
   *  区分不了"哪一版走法"：同起终点重排一次（换成地铁 / 换推荐方案）就会共用
   *  一格缓存，后取到的那份把先取到的盖掉。产物自带几何时用
   *  ``geometryKey``（键里带方案指纹），一份产物一份几何，天然不打架。 */
  function cacheKeyOf(seg) {
    return (seg && seg.geometryKey) || (seg && seg.key) || "";
  }

  /** 取一段折线。返回 `{points, reason}`。
   *  失败也把 `reason` 带出来 —— 外层既要知道"重试有没有用"，也要能把真实
   *  原因报给用户；只返回 `null` 的话这两件事都做不到。 */
  function fetchPath(seg) {
    var url =
      "/api/route_path?mode=" + encodeURIComponent(seg.mode) +
      "&from=" + encodeURIComponent(fix(seg.from.lat) + "," + fix(seg.from.lng)) +
      "&to=" + encodeURIComponent(fix(seg.to.lat) + "," + fix(seg.to.lng)) +
      convQuery();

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
    // 产物自带几何优先（P8）：那份折线和卡片明细是**同一次**上游响应的两个
    // 投影，所以不可能出现"卡片 9 号线、图上 13 号线"。
    // 读不到（老产物 / 库里被清 / 键失效）再按起终点现取 —— 老行为不变。
    if (seg.geometryKey) {
      return fetchStoredGeom(seg).then(function (out) {
        if (out.legs) return out;
        return fetchTransitLive(seg);
      });
    }
    return fetchTransitLive(seg);
  }

  /** 按产物里的键取那份折线。返回形状与 ``fetchTransitLive`` 完全一致。 */
  function fetchStoredGeom(seg) {
    var url = "/api/geometry?key=" + encodeURIComponent(seg.geometryKey) + convQuery();

    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) return { legs: null, reason: "http_" + res.status };
        return res.json();
      })
      .then(function (data) {
        if (data && data.ok && Array.isArray(data.legs) && data.legs.length) {
          return {
            legs: data.legs,
            options: Array.isArray(data.options) ? data.options : null,
            reason: ""
          };
        }
        // missing / 结构不对：交给调用方退回现取，不报错也不重试
        return { legs: null, reason: (data && data.reason) || "missing" };
      })
      .catch(function () { return { legs: null, reason: "network_error" }; });
  }

  /** 按起终点**现取**（P8 之前的唯一通路，老产物与失效键走这里）。 */
  function fetchTransitLive(seg) {
    var url =
      "/api/transit_path?from=" +
      encodeURIComponent(fix(seg.from.lat) + "," + fix(seg.from.lng)) +
      "&to=" +
      encodeURIComponent(fix(seg.to.lat) + "," + fix(seg.to.lng)) +
      convQuery();

    return fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        if (!res.ok) return { legs: null, reason: "http_" + res.status };
        return res.json();
      })
      .then(function (data) {
        if (!data) return { legs: null, reason: "unexpected_response" };
        if (data.ok && Array.isArray(data.legs) && data.legs.length) {
          // options 是同一个响应里带回来的 2~3 套走法（P3）。**不是额外请求** ——
          // 前端拿它同画多条，选中哪套由 st.activeOpt 决定。
          return {
            legs: data.legs,
            options: Array.isArray(data.options) ? data.options : null,
            reason: ""
          };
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
      (seg.date ? "&date=" + encodeURIComponent(seg.date) : "") +
      (seg.trainCode ? "&train=" + encodeURIComponent(seg.trainCode) : "") +
      (seg.departAfter ? "&depart_after=" + encodeURIComponent(seg.departAfter) : "") +
      (seg.seatType ? "&seat=" + encodeURIComponent(seg.seatType) : "") +
      (seg.allowCity ? "&city=1" : "");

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
   *  退避 900ms 是因为上游按**秒**计限流窗口 —— 立刻重试等于在同一个窗口里再撞一次。 */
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
      if (pathCache[seg.key] || transitCache[cacheKeyOf(seg)]) return;
      // 跨城段也要取：它取的不是折线，而是"车站 + 两端接驳"，
      // 取不到才退回原来的两端直线（drawSegLine 的默认行为）。
      todo.push(seg);
    });
    todo = todo.slice(0, MAX_PATH_FETCH);
    if (!todo.length) return;

    var failed = [];

    // 串行 **+ 定间隔**：先画出来的段先显示，且真的压住上游的每秒限流。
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
          // 存成 `{variants:[...]}`：一套方案一组线，由 drawTransitSeg 分色。
          // 老接口/老缓存只给 legs，也包成"只有一套"，下游不用分支。
          transitCache[cacheKeyOf(seg)] = {
            variants: (out.options && out.options.length)
              ? out.options
              : [{ variant: 0, legs: out.legs }]
          };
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
        "offline",
        "底图瓦片没加载出来：点与线是正常的，缺的只是腾讯底图。" +
          "去腾讯位置服务控制台看这把 Key ① 有没有勾「JavaScript API GL」，② 域名白名单是否放行本站。"
      );
    }, TILES_TIMEOUT_MS);
  }

  /** 把 show 传进来的标记统一成点数组（兼容老 payload.point 与新的 payload.points）。 */
  function shownPoints(payload) {
    var raw = [];
    if (payload && Array.isArray(payload.points)) raw = payload.points;
    else if (payload && payload.point) raw = [payload.point];
    return raw.filter(function (p) {
      return p && isFinite(Number(p.lat)) && isFinite(Number(p.lng));
    }).map(function (p) {
      return {
        lat: Number(p.lat), lng: Number(p.lng),
        name: p.name || "", address: p.address || "",
        region: !!p.region, note: p.note || ""
      };
    });
  }

  function show(payload) {
    var segs = (payload && payload.segments) || [];
    var dataKey = (payload && payload.dataKey) || "";
    var points = shownPoints(payload);

    // 归属跟着会话走。同一批数据重绘（切 tab/改宽度）也要更新，所以放在
    // "同 dataKey 直接复用"之前 —— 两个会话理论上 dataKey 不同，但别赌。
    st.conv = String((payload && payload.conv) || "");

    // 面板重绘会把 overlay 整块换掉，选点的那层 DOM 也随之消失。
    // 先收掉状态，免得遗留一个"on=true 但看不见"的选点模式继续吃 idle 事件。
    stopPick();

    if (payload && payload.city) cityName = String(payload.city).trim();

    if (!key) key = readKey();
    if (!key) {
      emit("offline", "地图未配置（缺少腾讯地图 Key）。分段信息仍可查看。");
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
          // 再点同一条聊天按钮时，抽屉重建会连同标记 DOM 一起替换。
          if (st.points.length && (!PINS.length || PINS[0].el.parentNode !== pinHost())) {
            drawAll();
            fitAll();
          }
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
        st.points = points;
        st.active = -1;
        st.activePoint = -1;
        // 多方案时默认只选中一组（路由页传入的当前组，否则第一组）；
        // 其余方案组压到背景，不再"两套大方案同时满色"。
        st.activePlan = String((payload && payload.activePlan) || "") ||
          (planKeysOf(segs)[0] || "");
        // 跨城拆段自带几何（/api/intercity 的 legs 子集）：直接进缓存，不再重复请求
        segs.forEach(function (seg) {
          if (seg && seg.preloaded && seg.preloaded.length) {
            transitCache[cacheKeyOf(seg)] = {
              variants: [{ variant: 0, legs: seg.preloaded }]
            };
          }
        });
        // 换一批数据（切版本/重新规划）→ 方案选择回到第一套。
        // 留着上一批的下标，新数据段数更少时会指向不存在的方案。
        st.activeOpt = [];
        st.fitWarn = {};
        st.seq += 1;

        drawAll();
        if (segs.length || st.points.length) fitAll();

        // 拆出来的城际段把 trip 直接挂在段上：补一次状态条提示（班次、须几点出发）
        segs.forEach(function (seg, i) {
          if (seg && seg.trip) storeTrip(i, seg.trip);
        });

        // 蓝点在后台补，不抢视野。
        // **空路线时定位失败不提示**：面板本来就是空的，一条"定位不可用"只会被
        // 读成"这功能坏了"。有路线时才提一句 —— 那时的位置缺失才真的影响看图。
        locate(false).then(function (p) {
          if (!p && segs.length) {
            emit("info", "没能获取你的位置，可点左上角「定位」重试", "locate");
          }
        });
        watchTiles();
        upgradePaths(st.seq);
        return { ok: true };
      })
      .catch(function () {
        emit("offline", "地图脚本加载失败：可能是断网，或腾讯 Key 的域名白名单没放行本页。");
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
    focusPoint: focusPoint,
    focusStep: focusStep,
    selectOption: selectOption,
    showAll: showAll,
    fitAll: fitAll,

    locate: function () {
      return locate(true).then(function (p) {
        if (p && map) { autoFit = false; centerOn(p, me.manual ? 16 : zoomFor()); }
        return p;
      });
    },

    /** 进入选点模式：图钉钉在正中央，拖地图，松手识别地址。
     *
     *  底栏的「设位置」按钮直接调它。**不依赖 geolocation**，所以非 HTTPS
     *  的局域网地址也能用 —— 这正是手机上调试期唯一能落位的办法。 */
    startPick: startPick,
    stopPick: stopPick,
    isPicking: function () { return !!pick.on; },
    /** 用户手点的位置（没设过就是 null）。将来若要把"我的位置"当规划起点，
     *  取这里；目前只用于画蓝点和定初始视野。 */
    myPos: function () {
      return me.manual && me.bd
        ? { lat: me.bd.lat, lng: me.bd.lng, label: me.label || "" }
        : null;
    },

    /** 「更新当前位置」按钮：拿到真实位置（浏览器定位或手动选点）才返回，拿不到 null。 */
    ensurePos: ensurePos,

    /** 给「我的」页地址选点用：按需加载腾讯地图 SDK。 */
    loadSdk: function () { return loadSdk(); },

    /** 只要浏览器这一下定位（WGS-84 转 GCJ-02），不读缓存、不回落城市；
     *  拿不到返回 null。与路线页「定位」同一套。 */
    locateFresh: geoOnly,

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
      stopPick();
      st.dataKey = "";
      st.conv = "";
      st.segs = [];
      st.points = [];
      st.lines = [];
      st.active = -1;
      st.activePoint = -1;
      st.activePlan = "";
      st.activeOpt = [];
      clearPins();
      st.seq += 1;
      st.pending = null;
      pathCache = {};
      transitCache = {};
      tripCache = {};
      autoFit = true;
      if (map) {
        // 换会话时连"我的位置"一起清掉：下一个会话重新定位，避免旧点留着
        if (me.circle) { try { me.circle.setMap(null); } catch (e) { /* ignore */ } }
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
      var el = container();
      var W = el ? el.clientWidth : 0;
      var H = el ? el.clientHeight : 0;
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
    /** 供调试/用例看：**每段实际画出来的线**是什么颜色、几根、什么样式。
     *
     *  "颜色对不上"这类反馈光靠截图猜会绕很久：把「卡片想表达的颜色」和
     *  「真正画到图上的颜色」两张表并排一放，是卡片错了还是线错了立刻分明。
     *  公交一段会画多根（步行 / 公交 / 地铁各一根），所以返回的是二维数组。 */
    lineInfo: function () {
      // 图层里**实际**有多少条：与 st.lines（"打算画的清单"）对不上，
      // 就说明这一轮没交上去 —— 用户看到的就是"那段没有线"。
      var inLayer = -1;
      try {
        if (lineLayer && typeof lineLayer.getGeometries === "function") {
          inLayer = (lineLayer.getGeometries() || []).length;
        }
      } catch (e) { /* ignore */ }
      return {
        segments: (st.segs || []).length,
        layerCount: inLayer,
        planned: (st.lines || []).reduce(function (n, ids) { return n + (ids || []).length; }, 0),
        lines: (st.lines || []).map(function (ids) {
          return (ids || []).map(function (id) {
            var rec = lineRecById[id];
            var geom = lineGeomById[id];
            return rec
              ? {
                  seg: rec.seg,
                  color: rec.color,
                  weight: rec.weight,
                  opacity: rec.opacity,
                  opt: rec.opt,
                  dashed: !!rec.dashed,
                  // 真正下发给图层的值：与上面的 rec 不一致就说明"状态改了、画面没改"
                  styleId: geom && geom.styleId
                }
              : null;
          }).filter(Boolean);
        })
      };
    },
    wgs84ToGcj02: wgs84ToGcj02
  };
})();
