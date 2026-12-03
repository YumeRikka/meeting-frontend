/* 会议创建 PWA 更新模块 —— 参照知期 pwaUpdate.ts 的机制
   1. 启动时注销历史 SW（sw.js / sw-数字.js，保留当前版本）+ 清空全部 Cache Storage；
   2. 注册版本化 SW；发现新版本自动 SKIP_WAITING，接管后自动刷新一次；
   3. forceUpdate() 兜底：清缓存 + 注销所有 SW + 带随机参数重载，绕过任何 HTTP 缓存。 */
(function () {
  var SW_URL = window.MKB_SW_URL || "sw.js";
  // 从 sw-22.js 推导当前缓存名 meeting-bot-v22，只清本项目旧版本缓存，不动别的应用
  var SW_NUM = (SW_URL.match(/sw-(\d+)\.js/) || [])[1] || "";
  var CURRENT_CACHE = "meeting-bot-v" + SW_NUM;

  function clearCaches() {
    if (!("caches" in window)) return Promise.resolve();
    return caches.keys().then(function (keys) {
      var stale = keys.filter(function (k) {
        return k.indexOf("meeting-bot-") === 0 && k !== CURRENT_CACHE;
      });
      return Promise.all(stale.map(function (k) { return caches.delete(k); }));
    }).catch(function () {});
  }

  function unregisterAll() {
    if (!("serviceWorker" in navigator)) return Promise.resolve();
    return navigator.serviceWorker.getRegistrations().then(function (regs) {
      return Promise.all(regs.map(function (r) { return r.unregister(); }));
    }).catch(function () {});
  }

  // 只清理老版本 SW，不碰当前版本，避免自己把自己注销掉
  function cleanupOldWorkers() {
    if (!("serviceWorker" in navigator)) return Promise.resolve();
    return navigator.serviceWorker.getRegistrations().then(function (regs) {
      regs.forEach(function (r) {
        var u = (r.active && r.active.scriptURL) ||
                (r.waiting && r.waiting.scriptURL) ||
                (r.installing && r.installing.scriptURL) || "";
        var isOld = !!u && u.indexOf(SW_URL) < 0 &&
                    (/\/(sw\.js|sw-\d+\.js)$/.test(u));
        if (isOld) r.unregister();
      });
    }).catch(function () {});
  }

  function initUserPWA() {
    if (!("serviceWorker" in navigator)) return;

    // 新 SW 接管后自动刷新一次；refreshed 防抖，避免死循环
    var refreshed = false;
    navigator.serviceWorker.addEventListener("controllerchange", function () {
      if (refreshed) return;
      refreshed = true;
      window.location.reload();
    });

    // 关键顺序：先清掉旧版本 SW 和旧缓存（旧 index.html 就藏在里面），再注册新 SW。
    // 若放在 load 事件里清，会把刚装好的新缓存也一起清掉，导致离线壳丢失。
    cleanupOldWorkers()
      .then(clearCaches)
      .catch(function () {})
      .then(function () { return navigator.serviceWorker.register(SW_URL, { scope: "./" }); })
      .then(function (reg) {
      function notify() {
        if (reg.waiting) reg.waiting.postMessage({ type: "SKIP_WAITING" });
      }
      if (reg.waiting) notify();
      reg.addEventListener("updatefound", function () {
        var installing = reg.installing;
        if (!installing) return;
        installing.addEventListener("statechange", function () {
          if (installing.state === "installed" && navigator.serviceWorker.controller) notify();
        });
      });
      // 每次打开都主动问一次服务器有没有新版 SW
      reg.update().catch(function () {});
    }).catch(function () {});
  }

  // 手动检查更新：连当前版本的缓存一起清干净，确保重新拉到最新页面
  function clearAllProjectCaches() {
    if (!("caches" in window)) return Promise.resolve();
    return caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) {
        return k.indexOf("meeting-bot-") === 0;
      }).map(function (k) { return caches.delete(k); }));
    }).catch(function () {});
  }

  function forceUpdate() {
    return clearAllProjectCaches()
      .then(unregisterAll)
      .catch(function () {})
      .then(function () {
        var url = new URL(window.location.href);
        url.searchParams.set("_fv", String(Date.now()));
        window.location.href = url.toString();
      });
  }

  function bindCheckButton(id) {
    var btn = document.getElementById(id);
    if (!btn) return;
    btn.onclick = function () {
      var old = btn.textContent;
      btn.textContent = "正在更新…";
      btn.disabled = true;
      forceUpdate();
      setTimeout(function () { btn.textContent = old; btn.disabled = false; }, 3000);
    };
  }

  // 把版本条里的 vX.Y.Z 替换成 version.js 的真实值，避免多处手工同步
  function renderVersion(barId, version) {
    var bar = document.getElementById(barId);
    if (!bar) return;
    bar.setAttribute("data-version", version);
    var b = bar.querySelector("b");
    if (b) b.textContent = b.textContent.replace(/v\d+\.\d+\.\d+/, "v" + version);
  }

  window.MKBUpdate = {
    version: window.MKB_VERSION,
    adminVersion: window.MKB_ADMIN_VERSION,
    swUrl: SW_URL,
    clearCaches: clearCaches,
    unregisterAll: unregisterAll,
    forceUpdate: forceUpdate,
    bindCheckButton: bindCheckButton,
    renderVersion: renderVersion,
    initUserPWA: initUserPWA
  };
})();
