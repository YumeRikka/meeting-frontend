/* 会议创建 PWA · Service Worker 过渡版（一次性迁移）
   历史：旧版 sw.js 用「缓存优先」且文件名固定，手机端被缓存的旧 index.html 卡住，
        线上更新后仍一直显示老版本，新页面里的自动更新逻辑也没机会加载。
   本版作用：
     1. 浏览器检查 sw.js 更新时会装到本文件（固定文件名是唯一能被旧 SW 检测到的入口）；
     2. activate 清掉本项目所有旧缓存并让页面重新导航；
     3. fetch 对页面请求改为网络优先，保证能拿到最新 index.html；
     4. 新版 index.html 加载 pwa-update.js 后，会自动注销本 SW 并注册版本化的 sw-22.js。
   本文件保留为迁移入口，后续发版不要再改它，只改 version.js + 新建 sw-NN.js。 */

const CACHE = "meeting-bot-v1";

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k.indexOf("meeting-bot-") === 0).map((k) => caches.delete(k))
      ))
      .then(() => self.clients.claim())
      .then(() => self.clients.matchAll({ type: "window" }))
      .then((clients) => clients.forEach((c) => c.navigate(c.url).catch(() => {})))
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.pathname.startsWith("/api/")) return;   // API 永不缓存
  if (url.origin !== self.location.origin) return;

  // 页面请求：网络优先，失败才回缓存
  if (req.mode === "navigate" || url.pathname.endsWith(".html") || url.pathname === "/") {
    event.respondWith(
      fetch(req).catch(() => caches.match(req))
    );
  }
  // 其他资源不拦截，直接走网络
});
