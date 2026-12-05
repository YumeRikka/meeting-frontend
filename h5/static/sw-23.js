/* 会议创建 PWA · Service Worker v23
   每次发版必须换文件名（sw-22.js -> sw-23.js ...）并递增 CACHE 版本号。
   换名是为了绕开手机浏览器/CDN 对 sw.js 的旧缓存，这是解决"一直显示老版本"的根本手段。
   - 页面/导航请求：网络优先，保证每次都拿到最新版；断网才回缓存
   - 静态资源：缓存优先
   - /api/ 永远走网络，不缓存 */
const CACHE = "meeting-bot-v23";
const SHELL = [
  "./",
  "index.html",
  "config.js",
  "config.prod.js",
  "version.js",
  "pwa-update.js",
  "manifest.webmanifest",
  "icon-192.png",
  "icon-512.png",
  "sw-23.js"
];

// 前端检测到新版本后发消息，让等待中的 SW 立即接管
self.addEventListener("message", (event) => {
  if (event.data && event.data.type === "SKIP_WAITING") self.skipWaiting();
});

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((c) => c.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  const url = new URL(req.url);
  if (url.pathname.startsWith("/api/")) return;
  if (url.origin !== self.location.origin) return;

  // 页面/导航：网络优先，未命中或断网才回缓存（关键：不再缓存优先卡住旧版 index.html）
  if (req.mode === "navigate" || url.pathname.endsWith(".html") || url.pathname === "/") {
    event.respondWith(
      fetch(req).then((resp) => {
        const copy = resp.clone();
        caches.open(CACHE).then((c) => c.put(req, copy));
        return resp;
      }).catch(() => caches.match(req).then((cached) => cached || caches.match("./index.html")))
    );
    return;
  }

  // 静态资源：缓存优先，未命中再走网络并回填
  event.respondWith(
    caches.match(req).then((cached) => {
      if (cached) return cached;
      return fetch(req).then((resp) => {
        const copy = resp.clone();
        caches.open(CACHE).then((c) => c.put(req, copy));
        return resp;
      });
    })
  );
});
