/* 地图层：百度 JS API GL（BMapGL）的**懒加载 + 降级**。
 *
 * 三条硬要求（对应 6C.8 / 6C.11）：
 *
 * 1. **不在页面加载时就拉 SDK**：没有行程就不该有地图，更不该为了一张空地图
 *    去下载几百 KB 的脚本。
 * 2. **没有 Key / 断网 / SDK 超时都必须能降级**：页面照样能打开、行程卡片照样能看，
 *    只是地图位置换成一句说明。地图是"加分项"，不能成为打开页面的前提。
 * 3. **坐标系在最后一步转换**：后端全程 GCJ-02（百度接口用 ret_coordtype=gcj02
 *    保证这一点），而**百度底图要的是 BD-09**。两者差 500 米上下，
 *    不转的话所有点会整体往西北偏 —— 地图上看起来像"数据错了"，其实是没转坐标。
 * 4. **线先画直的，再换成真的**：真实路径从 /api/route 逐段取（后端已经把
 *    steps[].path 解析好了）。取不到就**留着虚线示意**，而不是留一片空白 ——
 *    地图能画多少画多少，一段失败不影响其他段。
 *
 * 合规：只使用百度地图（国内持证地图源），不引入 Google / Mapbox / OSM。
 * Key 是**浏览器端 AK**，由后端通过 /api/state 下发，代码里不出现任何可用 Key。
 */
(function () {
  "use strict";

  var SDK_URL = "https://api.map.baidu.com/api";
  var LOAD_TIMEOUT_MS = 10000;

  // 等底图瓦片的上限。`tilesloaded` 是百度地图"本轮瓦片加载完成"的官方事件；
  // 关键事实（2026-11-02 实测）：**瓦片被 403 拒绝时这个事件根本不会触发**
  // （7 秒内零事件、12 次 403）。所以"等不到它"就是"底图没出来"的可靠信号，
  // 而点位与折线是画在 GL 画布上的，照样显示 —— 用户看到的就是"有红点有蓝线、
  // 底下一片空白网格"。这种画面必须自己解释一句，否则看起来像我们画错了。
  var TILES_TIMEOUT_MS = 8000;

  // 按天分配的连线颜色。第 1 天蓝、第 2 天绿、第 3 天橙 …… 循环使用。
  var DAY_COLORS = ["#0969da", "#1a7f37", "#bc4c00", "#8250df", "#cf222e", "#bf8700"];

  // 一段真实路线要打一次 /api/route。一次行程十几段，全取也就十几二十次调用；
  // 但如果哪天的行程特别长（一天排七八个点），就会成倍放大。设一个硬上限，
  // 超出的段保持虚线示意 —— "少画几段"比"把当天配额磨光"划算得多。
  var MAX_ROUTE_SEGMENTS = 12;

  // 折线用哪种出行方式取。行程数据里**没有**每段的交通方式（plan_itinerary
  // 只管时间与地点），所以这里统一按驾车取：城市内景点之间最常见的走法，
  // 折线形状也对"看看大致怎么走"够用。要按天区分就得先给行程加字段。
  var ROUTE_MODE = "driving";

  var sdkPromise = null;
  var sdkFailed = false;
  var map = null;
  var key = "";
  var lastPoints = [];
  var onPick = null;
  var pendingDraw = false;

  // 底图瓦片状态：`tilesOk` 一旦翻真就不再回头（地图只初始化一次）。
  var tilesOk = false;
  var tilesTimer = null;
  var onTilesFail = null;

  // 当前这次绘制的状态。**每次 update 都换一个新的 seq**，旧请求回来时对不上
  // 就整批丢弃 —— 否则"行程已经改了，地图上又补上上一份的几段路"。
  var routeState = null;

  /* ------------------------------------------------------------------ */
  /* 坐标转换：GCJ-02 -> BD-09                                           */
  /* ------------------------------------------------------------------ */
  //
  // 这是国内两套加密坐标之间的**已知固定偏移算法**（百度官方与社区都用这一份）。
  // 写成纯函数而不是内联，是为了让它能被单独读懂、单独验：
  // 成都天府广场 (104.0633, 30.6598) 转换后应当落在 (104.0697, 30.6662) 附近。
  //
  // **方向不能反**：GCJ-02 -> BD-09 是"加偏"，BD-09 -> GCJ-02 是另一套公式。
  // 用反了不会报错，只会让点偏移到隔壁街区。
  var X_PI = (Math.PI * 3000) / 180;

  function gcj02ToBd09(lng, lat) {
    var z = Math.sqrt(lng * lng + lat * lat) + 0.00002 * Math.sin(lat * X_PI);
    var theta = Math.atan2(lat, lng) + 0.000003 * Math.cos(lng * X_PI);
    return {
      lng: z * Math.cos(theta) + 0.0065,
      lat: z * Math.sin(theta) + 0.006
    };
  }

  /* ------------------------------------------------------------------ */
  /* SDK 加载                                                            */
  /* ------------------------------------------------------------------ */

  function loadSdk() {
    if (window.BMapGL) return Promise.resolve();
    if (sdkPromise) return sdkPromise;
    if (!key) return Promise.reject(new Error("no-key"));

    sdkPromise = new Promise(function (resolve, reject) {
      var settled = false;
      var timer = setTimeout(function () {
        if (settled) return;
        settled = true;
        sdkFailed = true;
        reject(new Error("timeout"));
      }, LOAD_TIMEOUT_MS);

      // BMapGL 的异步加载：URL 带 callback，脚本到位后回调这个全局函数。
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
        sdkFailed = true;
        reject(new Error("load-error"));
      };
      document.head.appendChild(script);
    });

    return sdkPromise;
  }

  /* ------------------------------------------------------------------ */
  /* 地图实例                                                            */
  /* ------------------------------------------------------------------ */

  function container() {
    return document.getElementById("mapbox");
  }

  /**
   * 容器在 display:none 的 pane 里时宽度是 0，此时初始化地图会得到一张空白图
   * （GL 画布拿不到尺寸）。所以这里先量一下，不可见就返回 null，
   * 等切到"行程"页时由 refresh() 再试。
   */
  function ensureMap() {
    var el = container();
    if (!el || !el.offsetWidth) return null;
    if (map) return map;

    map = new BMapGL.Map(el, { enableMapClick: false });

    var first = lastPoints.length ? lastPoints[0] : { lat: 30.6598, lng: 104.0633 };
    var c = gcj02ToBd09(first.lng, first.lat);
    map.centerAndZoom(new BMapGL.Point(c.lng, c.lat), 12);

    // 拖动/缩放是地图的基本预期；不开也没错，但开了更像"能用"。
    try { map.enableScrollWheelZoom(true); } catch (_) { /* ignore */ }

    // 底图出来了就把"没加载"的告警撤掉（用户可能只是网络慢，8 秒后才到）。
    try {
      map.addEventListener("tilesloaded", function () {
        tilesOk = true;
        if (tilesTimer) { clearTimeout(tilesTimer); tilesTimer = null; }
      });
    } catch (_) { /* 事件名在个别版本上没有：退化成"不告警"，不影响画图 */ }

    window.addEventListener("resize", function () {
      // 部分版本没有 resize()，调不到也不能把页面弄崩。
      try { if (map) map.resize(); } catch (_) { /* ignore */ }
    });

    return map;
  }

  /* ------------------------------------------------------------------ */
  /* 绘制                                                                */
  /* ------------------------------------------------------------------ */

  function fitZoom(points) {
    if (points.length <= 1) return 14;
    var minLat = 90, maxLat = -90, minLng = 180, maxLng = -180;
    points.forEach(function (p) {
      minLat = Math.min(minLat, p.lat); maxLat = Math.max(maxLat, p.lat);
      minLng = Math.min(minLng, p.lng); maxLng = Math.max(maxLng, p.lng);
    });
    var span = Math.max(maxLat - minLat, maxLng - minLng);
    if (span <= 0.02) return 14;
    if (span <= 0.05) return 13;
    if (span <= 0.12) return 12;
    if (span <= 0.3) return 11;
    return 10;
  }

  /** GCJ-02 的 {lat,lng} -> BMapGL 能吃的点（**先转 BD-09，再按 (经度,纬度) 放**）。 */
  function toPoint(p) {
    var c = gcj02ToBd09(p.lng, p.lat);
    return new BMapGL.Point(c.lng, c.lat);
  }

  /**
   * 全量重画：标记 + 每天的线。
   *
   * 为什么每段折线回来都要全量重画，而不是只加一条线：一段从"直线"变成
   * "真实路径"时，那条旧直线**必须摘掉**，否则新线旁边会挂着一条旧斜线
   * （只在偏离路段看得见，很容易被当成"路线算错了"）。全量重画点数是
   * 个位数到二十几个、一天最多几次，开销可以忽略，代码却只有一份。
   */
  function renderAll() {
    if (!map || !routeState) return;
    try { map.clearOverlays(); } catch (_) { /* ignore */ }

    // 打点。**BMapGL.Point 是 (经度, 纬度)**，与腾讯 LatLng(纬度, 经度)
    // 的顺序相反 —— 弄反了地图会飞到南半球，是"一眼可见"的那种错。
    lastPoints.forEach(function (p) {
      var marker = new BMapGL.Marker(toPoint(p));
      if (typeof onPick === "function") {
        marker.addEventListener("click", function () {
          onPick({ name: p.name, day: p.day, slot: p.slot, order: p.order });
        });
      }
      map.addOverlay(marker);
    });

    // 按天画线：同一天的点按顺序连，跨天不连
    // （跨天连会画出"第 1 天晚上飞回酒店再接第 2 天景点"这种并不存在的路径）。
    Object.keys(routeState.days).forEach(function (dayKey) {
      var st = routeState.days[dayKey];
      st.pairs.forEach(function (pair, index) {
        var real = st.paths[index];
        var line;
        if (real && real.length >= 2) {
          line = new BMapGL.Polyline(real.map(toPoint), {
            strokeColor: st.color,
            strokeWeight: 5,
            strokeOpacity: 0.9
          });
        } else {
          // 虚线 = **示意**，不是实际路径。和真路线在视觉上分得开，
          // 用户就不会把"两点之间直着画"当成"这条路能走"。
          line = new BMapGL.Polyline([toPoint(pair[0]), toPoint(pair[1])], {
            strokeColor: st.color,
            strokeWeight: 3,
            strokeOpacity: 0.45,
            strokeStyle: "dashed"
          });
        }
        map.addOverlay(line);
      });
    });
  }

  /** 取一段折线。**任何失败都 resolve(null)**，让调用方退回虚线，不打断整轮。 */
  function fetchRoute(a, b) {
    function fix(value) {
      // 6 位小数 ≈ 0.1 米，够了；不加这一步浮点长尾会让缓存键几乎永不命中
      return Number(value).toFixed(6);
    }
    var url =
      "/api/route?mode=" + encodeURIComponent(ROUTE_MODE) +
      "&from=" + encodeURIComponent(fix(a.lat) + "," + fix(a.lng)) +
      "&to=" + encodeURIComponent(fix(b.lat) + "," + fix(b.lng));

    return fetch(url, { headers: { Accept: "application/json" } })
      .then(function (res) {
        return res.ok ? res.json() : null;
      })
      .then(function (data) {
        if (!data || !data.ok || !Array.isArray(data.points)) return null;
        return data.points;
      })
      .catch(function () { return null; });
  }

  /**
   * 逐段把虚线换成真实路径。
   *
   * **串行**而不是并发：百度 Web 服务的并发上限是按 AK 算的（3 次/秒），
   * 一次铺开十几段很容易撞上 401/402；串行虽然慢约一倍，但整轮不会因为
   * 一次限流就全线失败。而且先画出来的段可以先显示，用户不会白等。
   */
  function upgradeRoutes(seq) {
    if (!routeState || !routeState.queue.length) return;

    (function step(index) {
      if (!routeState || routeState.seq !== seq) return;   // 行程变了，整批作废
      if (index >= routeState.queue.length) return;

      var item = routeState.queue[index];
      fetchRoute(item.pair[0], item.pair[1]).then(function (points) {
        if (!routeState || routeState.seq !== seq) return;
        if (points && points.length >= 2) {
          var st = routeState.days[item.day];
          if (st) {
            st.paths[item.index] = points;
            renderAll();          // 只重画，**不重新定位** —— 视野跳动很烦人
          }
        }
        step(index + 1);
      });
    })(0);
  }

  /**
   * 盯着底图：`TILES_TIMEOUT_MS` 内没等到 `tilesloaded` 就通知一次。
   *
   * 只报一次（`tilesTimer` 非空期间不重复排），而且**只在真没加载出来时**报 ——
   * 事件一到就清计时器并置 `tilesOk`，所以正常网络下不会闪出这句话。
   */
  function watchTiles() {
    if (tilesOk || tilesTimer) return;
    tilesTimer = setTimeout(function () {
      tilesTimer = null;
      if (tilesOk) return;
      if (typeof onTilesFail === "function") onTilesFail();
    }, TILES_TIMEOUT_MS);
  }

  function draw() {
    if (!lastPoints.length) return;
    if (!ensureMap()) { pendingDraw = true; return; }
    pendingDraw = false;

    // 按天分组 + 拆成"相邻两点"的段。段的顺序就是访玩顺序。
    var byDay = {};
    lastPoints.forEach(function (p) {
      (byDay[p.day] = byDay[p.day] || []).push(p);
    });

    var days = {};
    var queue = [];
    Object.keys(byDay).forEach(function (dayKey, index) {
      var pts = byDay[dayKey];
      if (pts.length < 2) return;
      var pairs = [];
      for (var i = 0; i + 1 < pts.length; i += 1) pairs.push([pts[i], pts[i + 1]]);
      days[dayKey] = {
        color: DAY_COLORS[index % DAY_COLORS.length],
        pairs: pairs,
        paths: pairs.map(function () { return null; })   // null = 还没取到，先画虚线
      };
      pairs.forEach(function (pair, pairIndex) {
        queue.push({ day: dayKey, index: pairIndex, pair: pair });
      });
    });

    var seq = (routeState ? routeState.seq : 0) + 1;
    routeState = { seq: seq, days: days, queue: queue.slice(0, MAX_ROUTE_SEGMENTS) };

    renderAll();

    var firstPoint = lastPoints[0];
    map.centerAndZoom(toPoint(firstPoint), fitZoom(lastPoints));

    // 画完再看底图有没有回来（此时才真正开始请求瓦片）
    watchTiles();

    upgradeRoutes(seq);
  }

  /* ------------------------------------------------------------------ */
  /* 对外接口                                                            */
  /* ------------------------------------------------------------------ */

  window.PlanMap = {
    setKey: function (k) {
      key = String(k || "");
      return !!key;
    },

    hasKey: function () { return !!key; },

    failed: function () { return sdkFailed; },

    /** 底图瓦片没加载出来时回调一次（点位与折线仍然正常）。 */
    onTilesFail: function (cb) { onTilesFail = cb; },

    /** 供调试/用例看：底图是否真的加载过。 */
    tilesLoaded: function () { return tilesOk; },

    onPick: function (cb) { onPick = cb; },

    /** 供离线/调试用：把内部的 GCJ-02 -> BD-09 暴露出来。 */
    toBd09: gcj02ToBd09,

    /** 传入 [{name,lat,lng,day,slot,order}]，按天分组打点并连线。 */
    update: function (points) {
      lastPoints = (points || []).slice();
      if (!lastPoints.length) { this.clear(); return Promise.resolve(false); }
      return loadSdk().then(function () {
        draw();
        return true;
      }).catch(function () {
        return false;
      });
    },

    /** 容器刚从隐藏变为可见时调用（手机端从别的 tab 切过来）。 */
    refresh: function () {
      if (!lastPoints.length) return;
      if (pendingDraw || !map) {
        loadSdk().then(draw).catch(function () { /* 已降级 */ });
      } else {
        try { map.resize(); } catch (_) { /* ignore */ }
      }
    },

    clear: function () {
      lastPoints = [];
      pendingDraw = false;
      routeState = null;
      if (map) {
        try { map.clearOverlays(); } catch (_) { /* ignore */ }
      }
    }
  };
})();
