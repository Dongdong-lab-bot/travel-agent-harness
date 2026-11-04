/* 旅游 LLM Agent Harness —— Service Worker（6C.12 PWA）
 *
 * 目标只有一个：**把这个页面变成能装到手机主屏、断网也能打开的东西**。
 * 它不参与任何业务逻辑 —— 删掉这个文件，页面照样完整可用（只是不能离线打开）。
 *
 * 三条硬规矩
 * ----------
 * 1. **`/api/` 一律不经手**。`/api/events` 是 SSE 长连接，被 SW 接管后
 *    要么被缓冲、要么被当成一次性响应缓存下来 —— 事件流会直接断掉。
 *    所以 `fetch` 监听里第一件事就是：路径以 `/api/` 开头 -> 直接 return，
 *    连 `respondWith` 都不调，交还给浏览器原生处理。
 * 2. **跨域请求一律不经手**。百度地图的 SDK 与瓦片在别的域上，
 *    它们的缓存策略由对方决定，我们插一脚只会拿到过期的图。
 * 3. **只缓存 GET**。POST（提问 / 重置 / 地理编码）永远走网络，
 *    离线时宁可失败，也不能给用户一个"假装成功"的响应。
 */

const CACHE = 'travel-agent-v1';

/* 预缓存的骨架。**只放页面自己会用到的东西**：三个脚本 + 清单 + 图标。
   地图 SDK 不放 —— 它在百度的域上，而且没有 Key 时本来就不加载。 */
const SHELL = [
  '/',
  '/index.html',
  '/app.js',
  '/cards.js',
  '/map.js',
  '/manifest.webmanifest',
  '/icon-180.png',
  '/icon-192.png',
  '/icon-512.png',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE);
      // 逐个 add 而不是 addAll：addAll 只要有一个 404 就整批失败，
      // 结果是"什么都没缓存、但 service worker 装好了"这种最难查的状态。
      await Promise.all(
        SHELL.map((path) => cache.add(path).catch(() => undefined))
      );
      await self.skipWaiting();
    })()
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    (async () => {
      const keys = await caches.keys();
      await Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)));
      await self.clients.claim();
    })()
  );
});

self.addEventListener('fetch', (event) => {
  const request = event.request;

  if (request.method !== 'GET') return;

  let url;
  try {
    url = new URL(request.url);
  } catch (_err) {
    return;
  }
  if (url.origin !== self.location.origin) return; // 规矩 2
  if (url.pathname.startsWith('/api/')) return; // 规矩 1：SSE 与接口都不碰

  if (request.mode === 'navigate') {
    event.respondWith(networkFirst(request));
    return;
  }
  event.respondWith(cacheFirst(request));
});

/** 导航请求：先联网（保证拿到最新的页面），失败再吃缓存。 */
async function networkFirst(request) {
  const cache = await caches.open(CACHE);
  try {
    const response = await fetch(request);
    if (response && response.ok) cache.put('/index.html', response.clone());
    return response;
  } catch (_err) {
    const cached = (await cache.match(request)) || (await cache.match('/index.html'));
    if (cached) return cached;
    return new Response(
      '<!DOCTYPE html><meta charset="utf-8"><title>离线</title>' +
        '<body style="font-family:sans-serif;padding:32px;line-height:1.7">' +
        '<h2>当前离线，且本地还没有缓存页面</h2>' +
        '<p>连上网络刷新一次，之后就可以离线打开了。</p>',
      { status: 200, headers: { 'Content-Type': 'text/html; charset=utf-8' } }
    );
  }
}

/** 静态资源：缓存优先，顺手在后台更新（stale-while-revalidate）。 */
async function cacheFirst(request) {
  const cache = await caches.open(CACHE);
  const cached = await cache.match(request);
  if (cached) {
    fetch(request)
      .then((fresh) => {
        if (fresh && fresh.ok) cache.put(request, fresh.clone());
      })
      .catch(() => undefined);
    return cached;
  }
  try {
    const response = await fetch(request);
    if (response && response.ok) cache.put(request, response.clone());
    return response;
  } catch (_err) {
    return new Response('', { status: 504, statusText: 'Offline' });
  }
}
