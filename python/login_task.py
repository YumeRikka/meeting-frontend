# login_task.py
# 网页登录任务管理器：把 create_via_web.login_once 的「阻塞式 + 末尾 input()」改造为
# 可在 Flask 中异步驱动的任务：发起 -> 返回 task_id -> 前端轮询状态(含二维码 base64) -> 后端后台推进。
# 复用 create_via_web 的浏览器原语（launch_persistent_context / 登录判定 / save_state / 强杀）。
import os
import time
import threading
import base64
import logging

_log = logging.getLogger("tm")

try:
    import create_via_web as cw
except Exception as e:  # pragma: no cover
    cw = None
    _log.warning("import create_via_web 失败: %s", e)


# 全局任务表与单飞锁
TASKS = {}
TASK_LOCK = threading.Lock()
_ACTIVE = {"id": None}       # 全局单飞：同一时刻仅允许 1 个登录任务
DEFAULT_TIMEOUT_MS = 180000  # 登录等待上限 3 分钟


def _qr_b64(login_page):
    """抓登录二维码，返回 PNG base64 或 None。

    重要：腾讯会议官网页脚有一张微信二维码 <img src=".../footer-website/qr_code_wx.png">，
    它始终可见，扫出来会跳 weixin.qq.com（公众号），不是登录码。必须硬性排除，
    否则登录任务一启动就把页脚微信码当成登录码发给用户。
    """
    if cw is None:
        return None
    # 腾讯会议登录页(login.html)的真实二维码：168x168 canvas，父容器 class 含 "qr-code-wrapper"/"UnifiedCode"。
    # 其他所有 img/canvas 都是装饰图或页脚微信码，必须排除。
    selectors = [
        '[class*="qr-code-wrapper"] canvas',
        '[class*="qrcode-wrapper"] canvas',
        '[class*="UnifiedCode"] canvas',
        '[class*="qr-code"] canvas',
        '[class*="qrcode"] canvas',
    ]

    def _bad(el):
        """判断是否是要排除的页脚/公众号二维码。"""
        try:
            src = (el.get_attribute("src") or "") if el.evaluate("e=>e.tagName") == "IMG" else ""
            if "footer" in src or "qr_code_wx" in src or "weixin" in src or "wechat" in src:
                return True
            # 祖先在 footer 里也排除
            in_footer = el.evaluate("e=>{let p=e;while(p){const c=(p.className||'')+'';if(/footer|foot-/i.test(c))return true;p=p.parentElement;}return false;}")
            if in_footer:
                return True
            # 二维码至少 80x80，太小的是图标
            bb = el.bounding_box()
            if bb and (bb["width"] < 80 or bb["height"] < 80):
                return True
        except Exception:
            pass
        return False

    for sel in selectors:
        try:
            loc = login_page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                if not el.is_visible(timeout=300):
                    continue
                if _bad(el):
                    continue
                buf = el.screenshot()
                if buf:
                    return base64.b64encode(buf).decode("ascii")
        except Exception:
            continue
    # 找不到登录二维码就返回 None，让前端显示"等待二维码"而不是拿整页截图/页脚微信码误导用户。
    return None


def _wait_logged_poll(task_id, ctx, login_page, timeout_ms):
    """轮询登录成功；期间刷新二维码到 TASKS[task_id]['qr']。成功返回 True。

    关键：扫码成功后腾讯会议默认落在首页，不会自动打开「预定会议」表单页。
    所以不能只被动等主题输入框出现——必须主动点「发起会议 → 预定会议」打开表单确认登录态。

    两个历史坑：
      1. 旧二维码 tab 可能残留，导致「还有登录页」被误判成还没扫码；
      2. 只尝试打开一次表单，遇到 React 渲染慢就会超时。
    因此这里按 URL 找首页，并每 6 秒重试一次打开表单，直到表单出现或整体超时。
    """
    deadline = time.time() + timeout_ms / 1000.0
    last_qr = None
    last_scheduler_try = 0.0
    while time.time() < deadline:
        sched = cw._pick_scheduler_page(ctx)
        if sched is not None and sched.query_selector(cw._SUBJECT_SEL):
            _log.info("[login-task] 已确认登录成功（预定会议表单已出现）")
            return True

        # 刷新二维码：从任意真正还在登录页的 tab 抓，避免旧 login_page 被关闭/跳转后抓不到。
        qr_page = None
        for pg in ctx.pages:
            try:
                if "about:blank" in (pg.url or ""):
                    continue
                if cw._is_login_page(pg):
                    qr_page = pg
                    break
            except Exception:
                pass
        if qr_page is not None:
            try:
                qr = _qr_b64(qr_page)
                if qr and qr != last_qr and len(qr) < 100000:
                    last_qr = qr
                    with TASK_LOCK:
                        TASKS[task_id]["qr"] = qr
            except Exception:
                pass

        # 找扫码后落到的首页/非登录页。只看 URL，避免残留登录文案把首页误判成登录页。
        home = None
        for pg in ctx.pages:
            try:
                u = pg.url or ""
                if "about:blank" in u or "login.html" in u or "/login" in u:
                    continue
                home = pg
                break
            except Exception:
                pass

        now = time.time()
        if home is not None and now - last_scheduler_try >= 6:
            last_scheduler_try = now
            with TASK_LOCK:
                if TASKS[task_id].get("message") != "已扫码，正在确认登录态…":
                    TASKS[task_id]["message"] = "已扫码，正在确认登录态…"
            try:
                cw._open_scheduler(ctx, home)
                _log.info("[login-task] 已主动打开预定会议表单确认登录态")
            except Exception as e:
                _log.warning("[login-task] 主动打开表单失败（下轮重试）：%s", str(e)[:150])
        time.sleep(2)
    return False


def _run(task_id, userid, mode):
    with TASK_LOCK:
        TASKS[task_id]["status"] = "starting"
        TASKS[task_id]["message"] = "正在启动浏览器…"
    try:
        if cw is None:
            raise RuntimeError("create_via_web 未加载（可能缺少 playwright）")
        creds = cw.load_accounts().get(userid, {})
        account = creds.get("account") or userid
        password = creds.get("password")
        if mode == "password" and not (account and password):
            raise RuntimeError(f"账号 {userid} 缺少登录账号/密码（请在 accounts.json 填 account 与 password）")

        profile = str(cw.PROFILE_DIR / userid)
        try:
            cw._force_kill_browser_for_profile(profile)
        except Exception:
            pass

        with cw.sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(profile, headless=True, args=cw.CHROME_ARGS)
            try:
                page = ctx.new_page()
                page.goto(cw.WEB_URL, wait_until="domcontentloaded", timeout=60000)
                with TASK_LOCK:
                    TASKS[task_id]["status"] = "waiting_qr"
                    TASKS[task_id]["message"] = "请在手机上扫码登录"

                # 直接导航到登录页——比点首页「登录」按钮可靠得多。
                # 原因：若 profile 里有半失效 cookie，首页登录按钮可能 hidden，点了没反应；
                # 而点按钮新开 login.html 也不一定触发 popup 事件，导致抓不到登录页、二维码一直为空。
                # 登录页 URL 是固定的，直接 goto 最稳。
                login_page = page
                login_url = "https://meeting.tencent.com/login.html?redirect_link=https%3A%2F%2Fmeeting.tencent.com%2F"
                try:
                    page.goto(login_url, wait_until="domcontentloaded", timeout=60000)
                    login_page = page
                    _log.info("[login-task] 直接打开登录页：%s", login_page.url)
                except Exception as e:
                    _log.warning("[login-task] 直接打开登录页失败：%s，回退点按钮", str(e)[:120])
                    # 兜底：从已有页面找 login.html
                    for pg in ctx.pages:
                        if "login.html" in pg.url or "/login" in pg.url:
                            login_page = pg
                            break

                # 初始二维码：canvas 渲染需要时间，重试最多 8 次（~8 秒）
                try:
                    for _ in range(8):
                        qr = _qr_b64(login_page)
                        if qr and len(qr) < 100000:  # 真二维码小图；大图说明是整页截图兜底，继续等
                            with TASK_LOCK:
                                TASKS[task_id]["qr"] = qr
                            break
                        login_page.wait_for_timeout(1000)
                except Exception:
                    pass

                if mode == "qr":
                    for label in ["扫码登录", "二维码登录", "微信扫码", "二维码"]:
                        try:
                            login_page.get_by_text(label, exact=False).first.click(timeout=4000)
                            break
                        except Exception:
                            continue
                else:
                    for label in ["账号密码登录", "使用账号密码登录", "密码登录", "使用密码登录"]:
                        try:
                            login_page.get_by_text(label, exact=False).first.click(timeout=5000)
                            break
                        except Exception:
                            continue
                    account_sel = ('input[placeholder*="手机号"], input[placeholder*="邮箱"], '
                                   'input[placeholder*="账号"], input[name="account"], input[name="u"], '
                                   'input[type="text"]')
                    login_page.locator(account_sel).first.wait_for(timeout=10000)
                    login_page.fill(account_sel, account)
                    login_page.fill('input[type="password"]', password)
                    login_page.get_by_text("登录", exact=True).first.click(timeout=8000)

                with TASK_LOCK:
                    TASKS[task_id]["status"] = "scanning"
                    TASKS[task_id]["message"] = "已提交登录，等待进入会议主页…"

                ok = _wait_logged_poll(task_id, ctx, login_page, DEFAULT_TIMEOUT_MS)
                if not ok:
                    raise RuntimeError("等待登录成功超时（始终未能进入预定会议表单）")

                cw.save_state(ctx, userid)
                with TASK_LOCK:
                    TASKS[task_id].update({"status": "success", "done": True,
                                           "message": "登录成功，登录态已保存"})
                _log.info("[login-task] 账号 %s 登录成功", userid)
            finally:
                try:
                    ctx.close()
                except Exception:
                    pass
                try:
                    cw._force_kill_browser_for_profile(profile)
                except Exception:
                    pass
    except Exception as e:
        _log.exception("[login-task] 账号 %s 登录失败: %s", userid, e)
        with TASK_LOCK:
            TASKS[task_id].update({"status": "error", "done": True, "message": str(e)})
    finally:
        with TASK_LOCK:
            if _ACTIVE["id"] == task_id:
                _ACTIVE["id"] = None


def start_login(userid, mode="qr"):
    with TASK_LOCK:
        if _ACTIVE["id"] is not None:
            return None, "已有登录任务进行中，请先等待或取消"
        task_id = os.urandom(8).hex()
        TASKS[task_id] = {
            "userid": userid, "mode": mode, "status": "starting",
            "qr": None, "message": "正在启动…", "done": False,
            "started_at": time.time(),
        }
        _ACTIVE["id"] = task_id
    threading.Thread(target=_run, args=(task_id, userid, mode), daemon=True).start()
    return task_id, None


def get_status(task_id):
    with TASK_LOCK:
        s = TASKS.get(task_id)
        if not s:
            return None
        snap = dict(s)
        # 计算已用时
        snap["elapsed"] = int(time.time() - snap.get("started_at", time.time()))
        return snap


def cancel_login(task_id):
    with TASK_LOCK:
        s = TASKS.get(task_id)
        if not s or s.get("done"):
            return False
        userid = s.get("userid")
        s.update({"status": "cancelled", "done": True, "message": "已取消"})
        _ACTIVE["id"] = None
    if userid and cw is not None:
        try:
            cw._force_kill_browser_for_profile(str(cw.PROFILE_DIR / userid))
        except Exception:
            pass
    return True


def has_active():
    with TASK_LOCK:
        return _ACTIVE["id"] is not None
