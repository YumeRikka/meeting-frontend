// 版本号单一真源 —— 每次发版只改这里，并新建对应编号的 SW 文件。
// 参照知期：SW 文件名带编号，换名即可彻底绕开手机浏览器/CDN 对 sw.js 的旧缓存。
window.MKB_VERSION = "2.2.0";        // 用户端「会议创建」页面版本
window.MKB_ADMIN_VERSION = "2.4.1";  // 管理后台版本
window.MKB_SW_URL = "sw-22.js";      // 版本化 Service Worker 文件名（每次发版递增）
