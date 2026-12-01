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
    # 只认登录弹窗/二维码容器内的元素，且排除 footer 与公众号图
    selectors = [
        "iframe canvas",
        '[class*="login"] iframe', '[class*="login"] canvas',
        '[class*="qrcode"] canvas', '[class*="qr-code"] canvas',
        ".qrcode img", ".qr-code img", ".qrcode", ".qr-code",
        'img[src*="qrcode"]:not([src*="footer"])',
        'img[alt*="二维码"]',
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
    # 找不到可靠的登录二维码：返回整页截图（用户至少能看到真实页面自己判断），
    # 绝不再返回页脚微信码误导用户。
    try:
        buf = login_page.screenshot()
        if buf:
            return base64.b64encode(buf).decode("ascii")
    except Exception:
        return None
    return None


def _wait_logged_poll(task_id, ctx, login_page, timeout_ms):
    """轮询登录成功；期间每 2s 刷新二维码到 TASKS[task_id]['qr']。成功返回 True。"""
    deadline = time.time() + timeout_ms / 1000.0
    last_qr = None
    while time.time() < deadline:
        sched = cw._pick_scheduler_page(ctx)
        if sched is not None and sched.query_selector(cw._SUBJECT_SEL):
            return True
        # 刷新二维码（腾讯二维码会过期）
        try:
            qr = _qr_b64(login_page)
            if qr and qr != last_qr:
                last_qr = qr
                with TASK_LOCK:
                    TASKS[task_id]["qr"] = qr
        except Exception:
            pass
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

                # 触发登录弹窗（腾讯会议网页端通常弹出 passport 窗口）
                login_page = page
                try:
                    with ctx.expect_popup(timeout=8000) as pop:
                        try:
                            page.get_by_text("登录", exact=True).first.click(timeout=15000)
                        except Exception:
                            pass
                    login_page = pop.value
                    _log.info("[login-task] 检测到登录弹窗，切换至弹窗页")
                except Exception:
                    _log.info("[login-task] 未检测到弹窗，使用当前页登录")
                    login_page = page

                # 初始二维码
                try:
                    qr = _qr_b64(login_page)
                    if qr:
                        with TASK_LOCK:
                            TASKS[task_id]["qr"] = qr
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
