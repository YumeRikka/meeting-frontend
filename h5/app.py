"""
会议卡密 H5 后端（Flask）

架构：
  客户在 H5 输入卡密 → /api/card/verify 校验额度与有效期
                → /api/meeting/create 建会（走 tencent_meeting.create_meeting_smart 额度池自动挑空闲账号）
                → /api/meeting/cancel 取消（按会议号定位并取消）
  管理员 → /api/admin/cards 批量生成卡密（ADMIN_TOKEN 保护）

部署：本文件 + static/ 由同一 Flask 服务托管（同源，无需 CORS）。
      若后续把静态前端放 EdgeOne Makers、后端另托管，已开启宽松 CORS 头。
"""

import os
import sys
import re
import logging
import time
import threading
import uuid
import json
import shutil
from pathlib import Path

from flask import Flask, request, jsonify, send_from_directory

BASE = Path(__file__).resolve().parent
PY = BASE.parent / "python"
sys.path.insert(0, str(PY))

import cards
import tencent_meeting as tm
import login_task
import parse_meeting
import timeutil
from dotenv import load_dotenv

# 载入配置：优先 h5/.env，再回退 python/.env（复用腾讯会议凭证与多账号配置）
load_dotenv(str(PY / ".env"))
load_dotenv(str(BASE / ".env"))


# ---------- 日志：控制台 + 文件双写，建会卡住时可据此定位 ----------
def _setup_logging():
    # debug 重载会重复 import，避免重复挂 handler
    if getattr(_setup_logging, "_done", False):
        return logging.getLogger("app")
    _setup_logging._done = True
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    # 保存原始 stdout/stderr，供 StreamHandler 与 print 重定向使用，避免递归
    real_stdout = sys.stdout
    real_stderr = sys.stderr

    sh = logging.StreamHandler(real_stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    try:
        fh = logging.FileHandler(str(BASE / "app.log"), encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except Exception:
        fh = None
    # werkzeug 默认把每个请求（含每秒轮询）都打印到控制台，降噪为 WARNING
    logging.getLogger("werkzeug").setLevel(logging.WARNING)

    # 仅作为主程序运行（而非被测 import）时，把 print 也写入 app.log。
    # 这样 create_via_web.py 内部的 print 既能实时显示在控制台，也会落盘到文件。
    if __name__ == "__main__":
        _install_print_tee(real_stdout, real_stderr, fh)
    return logging.getLogger("app")


def _install_print_tee(real_stdout, real_stderr, fh):
    """把 sys.stdout/stderr 重定向：原始内容照常打印到控制台，同时把每一行也写进 app.log。
    用独立的 fileonly logger（只挂 FileHandler、不向 root 冒泡），避免与上方 StreamHandler 重复打印到控制台。"""
    fileonly = logging.getLogger("__print__")
    fileonly.propagate = False
    fileonly.setLevel(logging.INFO)
    if fh is not None:
        fileonly.addHandler(fh)

    class _Tee:
        def __init__(self, real, lvl):
            self.real = real
            self.lvl = lvl

        def write(self, data):
            self.real.write(data)  # 实时控制台
            if data and not data.isspace():
                fileonly.log(self.lvl, data.rstrip("\r\n"))  # 仅落盘 app.log

        def flush(self):
            self.real.flush()

    sys.stdout = _Tee(real_stdout, logging.INFO)
    sys.stderr = _Tee(real_stderr, logging.ERROR)


logger = _setup_logging()

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN", "").strip()

app = Flask(__name__, static_folder=str(BASE / "static"), static_url_path="")
cards.init_db()

try:
    _accts = tm.get_candidate_accounts()
except Exception:
    _accts = []
logger.info("会议卡密后端启动：port=%s 账号数=%d db=%s",
            os.getenv("PORT", "5000"), len(_accts), cards.DB_PATH)


@app.after_request
def _cors(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
    resp.headers["Access-Control-Allow-Methods"] = "GET,POST,OPTIONS"
    return resp


@app.before_request
def _log_request():
    p = request.path
    # 进度轮询 / 静态资源高频，降噪
    if p == "/api/meeting/progress" or p.startswith("/static"):
        return
    logger.info("→ %s %s", request.method, p)


def _err(reason, status=400, **extra):
    return jsonify({"ok": False, "reason": reason, **extra}), status


def _json():
    """兼容读取请求体 JSON：优先标准 application/json；
    前端为绕开跨域 OPTIONS 预检改用 text/plain 时也正确解析。"""
    d = request.get_json(silent=True)
    if isinstance(d, dict):
        return d
    raw = request.get_data(as_text=True)
    if raw:
        try:
            v = json.loads(raw)
            if isinstance(v, dict):
                return v
        except Exception:
            pass
    return {}


# ---------- 卡密 ----------
@app.route("/api/card/verify", methods=["POST", "OPTIONS"])
def card_verify():
    if request.method == "OPTIONS":
        return "", 204
    code = (_json().get("code") or "").strip().upper()
    # 管理员密钥：放行作为万能卡，额度/有效期视作无限，时长上限取 ADMIN_MAX_DURATION_MIN
    if _is_admin_code(code):
        return jsonify({
            "ok": True,
            "remaining": 999999,
            "quota": 999999,
            "expires_at": None,
            "max_duration_min": int(os.getenv("ADMIN_MAX_DURATION_MIN", "1440")),
        })
    if not cards.exists(code):
        return _err("not_found")
    res = cards.verify(code)
    if not res["ok"]:
        return _err(res["reason"])
    return jsonify({
        "ok": True,
        "remaining": res["remaining"],
        "quota": res["quota"],
        "expires_at": res["expires_at"],
    })


# ---------- 创建会议（异步任务 + 进度条）----------
TASKS = {}
TASK_LOCK = threading.Lock()


def _emit_progress(task_id, index, message):
    with TASK_LOCK:
        s = TASKS.get(task_id)
        if s:
            s["step"] = index
            s["message"] = message


def _fmt_ts(ts):
    try:
        return timeutil.fmt_cn(ts, "%m-%d %H:%M")
    except Exception:
        return str(ts)


def _run_create(task_id, code, subject, start, duration):
    short = task_id[:8]
    logger.info("[建会 %s] 开始：卡密=%s 主题=%r 时间=%s 时长=%d分",
                short, code, subject, _fmt_ts(start), duration)
    try:
        def _on_prog(i, m):
            _emit_progress(task_id, i, m)
            logger.info("[建会 %s] 进度%d: %s", short, i, m)

        res = tm.create_meeting_smart(
            subject, start, duration,
            on_progress=_on_prog,
        )
    except Exception as e:
        logger.exception("[建会 %s] 建会异常：%s", short, e)
        with TASK_LOCK:
            TASKS[task_id].update({"done": True, "ok": False,
                                   "error": {"reason": "create_failed", "detail": str(e)}})
        return
    if not res["ok"]:
        logger.warning("[建会 %s] 建会未成功：reason=%s", short, res.get("reason"))
        with TASK_LOCK:
            TASKS[task_id].update({"done": True, "ok": False,
                                   "error": {"reason": res.get("reason"),
                                             "details": res.get("details"),
                                             "buffer": res.get("buffer")}})
        return
    # 管理员密钥不扣额度（免额度、免有效期）；其它卡正常消耗一次
    if not _is_admin_code(code):
        cards.consume(code)
        logger.info("[建会 %s] 已扣减卡密 %s 额度", short, code)
    end_ts = start + duration * 60
    # 记录本次会议（管理员密钥也记录，code 记为 ADMIN_TOKEN，便于全局会议记录里可见）
    cards.record_meeting(
        code, res["code"], subject, res["url"], res["account"],
        res.get("host_key", ""), start, end_ts,
    )
    logger.info("[建会 %s] 成功：会议号=%s 账号=%s 方式=%s 链接=%s",
                short, res["code"], res["account"], res.get("method"), res["url"])
    invite = {
        "account": res["account"],
        "url": res["url"],
        "code": res["code"],
        "host_key": res.get("host_key", ""),
        "subject": subject,
        "start": start,
        "end": end_ts,
        "duration": duration,
        "buffer": res.get("buffer"),
    }
    with TASK_LOCK:
        TASKS[task_id].update({"done": True, "ok": True, "invite": invite})


@app.route("/api/meeting/create", methods=["POST", "OPTIONS"])
def meeting_create():
    if request.method == "OPTIONS":
        return "", 204
    data = _json()
    code = (data.get("code") or "").strip().upper()
    subject = (data.get("subject") or "").strip()
    try:
        start = int(data.get("start") or 0)
        end = int(data.get("end") or 0)
    except (TypeError, ValueError):
        return _err("invalid_params")

    if not subject or not start or not end:
        return _err("invalid_params")
    if end <= start:
        return _err("invalid_params", detail="结束时间需晚于开始时间")

    is_admin = _is_admin_code(code)
    if is_admin:
        # 管理员密钥：免校验、免额度、免有效期，时长上限由环境变量控制（默认 24 小时）
        max_min = int(os.getenv("ADMIN_MAX_DURATION_MIN", "1440"))
    else:
        v = cards.verify(code)
        if not v["ok"]:
            return _err(v["reason"])
        max_min = int(v.get("max_duration_min") or 180)
    duration = int(round((end - start) / 60))
    if duration <= 0:
        return _err("invalid_params", detail="会议时长需大于 0")
    if duration > max_min:
        return _err("too_long", status=400, max_min=max_min,
                    detail=f"会议时长不可超过 {max_min} 分钟（{max_min // 60} 小时）")

    # 校验通过后立即返回 task_id；真正的建会（驱动浏览器，耗时较长）在后台线程进行，
    # 前端用 /api/meeting/progress 轮询进度，避免请求长时间挂起。
    task_id = uuid.uuid4().hex
    with TASK_LOCK:
        TASKS[task_id] = {"step": 0, "message": "正在准备…", "done": False,
                          "ok": None, "invite": None, "error": None}
    threading.Thread(target=_run_create, args=(task_id, code, subject, start, duration),
                     daemon=True).start()
    return jsonify({"ok": True, "task_id": task_id})


@app.route("/api/meeting/create_from_text", methods=["POST", "OPTIONS"])
def meeting_create_from_text():
    """文字建会：粘贴「会议名称/会议时间」文本，复用与微信 bot 一致的解析器。"""
    if request.method == "OPTIONS":
        return "", 204
    data = _json()
    code = (data.get("code") or "").strip().upper()
    text = (data.get("text") or "").strip()
    if not code:
        return _err("invalid_params", detail="请先验证卡密")
    if not text:
        return _err("invalid_params", detail="请粘贴会议信息文本")

    parsed = parse_meeting.parse_meeting_text(text)
    if parsed is None:
        return _err("invalid_params", detail="文本为空")
    if not parsed["time_found"]:
        return _err("invalid_params",
                    detail="未识别到会议时间，请按「会议时间：x月x日 HH:MM-HH:MM」格式填写，例如：8月16日 18:00-19:00")

    subject = parsed["subject"]
    start = int(parsed["start"])
    duration = int(parsed["duration"])
    logger.info("[文字建会] 解析时间=%s 时长=%d分", timeutil.fmt_cn(start), duration)

    is_admin = _is_admin_code(code)
    if is_admin:
        # 管理员密钥：免校验、免额度、免有效期，时长上限由环境变量控制（默认 24 小时）
        max_min = int(os.getenv("ADMIN_MAX_DURATION_MIN", "1440"))
    else:
        v = cards.verify(code)
        if not v["ok"]:
            return _err(v["reason"])
        max_min = int(v.get("max_duration_min") or 180)
    if duration <= 0:
        return _err("invalid_params", detail="会议时长需大于 0")
    if duration > max_min:
        return _err("too_long", status=400, max_min=max_min,
                    detail=f"会议时长不可超过 {max_min} 分钟（{max_min // 60} 小时）")

    task_id = uuid.uuid4().hex
    with TASK_LOCK:
        TASKS[task_id] = {"step": 0, "message": "正在准备…", "done": False,
                          "ok": None, "invite": None, "error": None}
    threading.Thread(target=_run_create, args=(task_id, code, subject, start, duration),
                     daemon=True).start()
    return jsonify({"ok": True, "task_id": task_id})


@app.route("/api/meeting/progress", methods=["GET"])
def meeting_progress():
    task = (request.args.get("task") or "").strip()
    with TASK_LOCK:
        s = TASKS.get(task)
        if not s:
            return _err("not_found", status=404)
        snap = dict(s)
    total = 7
    idx = int(snap.get("step", 0))
    snap["percent"] = int((idx + 1) / total * 100)
    snap["total"] = total
    return jsonify(snap)


# ---------- 取消会议 ----------
@app.route("/api/meeting/cancel", methods=["POST", "OPTIONS"])
def meeting_cancel():
    if request.method == "OPTIONS":
        return "", 204
    data = _json()
    code = (data.get("code") or "").strip().upper()
    meeting_code = (data.get("meeting_code") or "").strip()

    # 取消只需卡密存在；管理员密钥（ADMIN_TOKEN）也允许取消自己建的会
    if not cards.exists(code) and not _is_admin_code(code):
        return _err("not_found")

    if not meeting_code:
        return _err("invalid_params")

    try:
        found = tm.find_meeting_by_code(meeting_code)
    except Exception as e:
        return _err("query_failed", status=500, detail=str(e))

    if not found:
        return _err("meeting_not_found",
                    detail="在已配置账号中未找到该会议号，可能已取消/已结束/不属于这些账号")

    name, uid, m = found
    try:
        tm.cancel_meeting(uid, m["meeting_id"])
    except Exception as e:
        return _err("cancel_failed", status=500, detail=str(e))

    cards.mark_cancelled(meeting_code)

    return jsonify({
        "ok": True,
        "subject": m.get("subject", ""),
        "meeting_code": meeting_code,
        "account": name,
    })


# ---------- 管理员：生成卡密 ----------
def _admin_ok():
    token = _json().get("token") or request.args.get("token") or ""
    return bool(ADMIN_TOKEN) and token == ADMIN_TOKEN


def _is_admin_code(code):
    """管理员密钥：等于 ADMIN_TOKEN 即为真，可作为万能卡开会（免额度/免有效期）。
    大小写不敏感：传入 code 与 ADMIN_TOKEN 均转大写比对，避免令牌含小写字母时永远匹配不上。"""
    code = (code or "").strip().upper()
    return bool(ADMIN_TOKEN) and code == ADMIN_TOKEN.upper()


@app.route("/api/admin/cards", methods=["POST", "OPTIONS"])
def admin_create():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    data = _json()
    try:
        count = int(data.get("count") or 1)
        quota = int(data.get("quota") or 1)
    except (TypeError, ValueError):
        return _err("invalid_params")
    days = data.get("days")
    if days not in (None, "", 0):
        try:
            days = int(days)
        except (TypeError, ValueError):
            return _err("invalid_params")
    else:
        days = None
    note = (data.get("note") or "").strip()
    max_dur = data.get("max_duration_min")
    if max_dur in (None, "", 0):
        max_dur = 180
    else:
        try:
            max_dur = int(max_dur)
        except (TypeError, ValueError):
            return _err("invalid_params")
    codes = cards.create_cards(count, quota, days, note, max_dur)
    return jsonify({"ok": True, "codes": codes})


@app.route("/api/admin/cards", methods=["GET"])
def admin_list():
    if not _admin_ok():
        return _err("forbidden", status=403)
    rows = cards.list_cards()
    return jsonify({"ok": True, "cards": rows})


@app.route("/api/admin/card/delete", methods=["POST", "OPTIONS"])
def admin_delete_card():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    data = _json()
    code = (data.get("code") or "").strip().upper()
    if not code:
        return _err("invalid_params", detail="缺少卡密")
    if cards.delete_card(code):
        return jsonify({"ok": True})
    return _err("not_found", detail="卡密不存在")


# ---------- 会议记录（历史 / 取消）----------
@app.route("/api/admin/meetings", methods=["GET"])
def admin_meetings():
    if not _admin_ok():
        return _err("forbidden", status=403)
    code = (request.args.get("code") or "").strip().upper()
    rows = cards.list_meetings(code or None)
    return jsonify({"ok": True, "meetings": rows})


@app.route("/api/admin/meeting/cancel", methods=["POST", "OPTIONS"])
def admin_meeting_cancel():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    data = _json()
    meeting_code = (data.get("meeting_code") or "").strip()
    if not meeting_code:
        return _err("invalid_params")
    try:
        found = tm.find_meeting_by_code(meeting_code)
    except Exception as e:
        return _err("query_failed", status=500, detail=str(e))
    if not found:
        return _err("meeting_not_found",
                    detail="在已配置账号中未找到该会议号，可能已取消/已结束/不属于这些账号")
    name, uid, m = found
    try:
        tm.cancel_meeting(uid, m["meeting_id"])
    except Exception as e:
        return _err("cancel_failed", status=500, detail=str(e))
    cards.mark_cancelled(meeting_code)
    return jsonify({
        "ok": True,
        "subject": m.get("subject", ""),
        "meeting_code": meeting_code,
        "account": name,
    })


@app.route("/api/meetings", methods=["GET"])
def user_meetings():
    """持卡人查自己这张卡建的会议（卡存在即可，不限状态）。"""
    code = (request.args.get("code") or "").strip().upper()
    if not code:
        return _err("invalid_params", detail="缺少卡密")

    # 可选时间过滤：from / to 为会议开始时间的 unix 秒（含端点）
    def _ts_arg(name):
        raw = (request.args.get(name) or "").strip()
        if not raw:
            return None
        try:
            return int(raw)
        except ValueError:
            return None
    from_ts, to_ts = _ts_arg("from"), _ts_arg("to")

    # 管理员密钥：直接列出其建过的会议（无需在 cards 表中存在）
    if _is_admin_code(code):
        rows = cards.list_meetings(code, from_ts, to_ts)
        return jsonify({"ok": True, "meetings": rows})
    if not cards.exists(code):
        return _err("not_found")
    rows = cards.list_meetings(code, from_ts, to_ts)
    return jsonify({"ok": True, "meetings": rows})


# ---------- 账号 / 策略 配置（accounts.json / settings.json）----------
# 容器部署时可指向挂载的可写数据卷（网页端账号/策略管理需写这两个文件）；本机默认仍读原位置。
ACCOUNTS_PATH = Path(os.getenv("ACCOUNTS_PATH")) if os.getenv("ACCOUNTS_PATH") else (PY / "accounts.json")
SETTINGS_PATH = Path(os.getenv("SETTINGS_PATH")) if os.getenv("SETTINGS_PATH") else (BASE / "settings.json")
CREDENTIALS_PATH = Path(os.getenv("CREDENTIALS_PATH")) if os.getenv("CREDENTIALS_PATH") else (PY / "credentials.json")


def _read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def _write_json(path, data):
    """原子写：先写 .tmp 再 rename，避免半截文件。"""
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    shutil.move(str(tmp), str(path))


def _reload_accounts():
    try:
        tm.get_account_map(reload=True)
    except Exception:
        pass


# ---------- 管理员：会议账号管理 ----------
@app.route("/api/admin/accounts", methods=["GET", "OPTIONS"])
def admin_accounts_list():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    data = _read_json(ACCOUNTS_PATH, {"accounts": []})
    out = []
    for a in data.get("accounts", []):
        out.append({
            "name": a.get("name", ""),
            "userid": a.get("userid", ""),
            "account": a.get("account", ""),
            "enabled": a.get("enabled", True),
            "order": a.get("order", 999),
            "capacity": int(a.get("capacity", 300) or 300),
            "has_host_key": bool(a.get("host_key")),
            "has_password": bool(a.get("password")),
            "source": a.get("source", "manual"),
            "phone": a.get("phone", ""),
            "verify_status": a.get("verify_status", ""),   # ok / failed / ""
            "verified_at": a.get("verified_at") or 0,      # unix 秒，0=从未验证
            "verify_detail": a.get("verify_detail", ""),
        })
    enabled = sum(1 for a in out if a["enabled"])
    return jsonify({"ok": True, "accounts": out, "enabled": enabled, "total": len(out)})


@app.route("/api/admin/accounts", methods=["POST", "OPTIONS"])
def admin_accounts_upsert():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    userid = (d.get("userid") or "").strip()
    if not userid:
        return _err("invalid_params", detail="userid 必填")
    capacity = int(d.get("capacity", 300) or 300)
    host_key = (d.get("host_key") or "").strip()
    if capacity not in (300, 500):
        return _err("invalid_params", detail="capacity 只能是 300 或 500")
    if capacity == 500 and not host_key:
        return _err("invalid_params", detail="设为 500 人会议需先填写主持人密钥(host_key)")
    if host_key and not re.fullmatch(r"\d{6}", host_key):
        return _err("invalid_params", detail="host_key 应为 6 位数字")
    data = _read_json(ACCOUNTS_PATH, {"accounts": []})
    accs = data.setdefault("accounts", [])
    rec = next((a for a in accs if a.get("userid") == userid), None)
    if rec is None:
        rec = {"userid": userid, "source": "manual"}
        accs.append(rec)
    rec["name"] = d.get("name", rec.get("name", ""))
    rec["account"] = d.get("account", rec.get("account", ""))
    if d.get("password") not in (None, ""):
        rec["password"] = d["password"]
    rec["enabled"] = d.get("enabled", rec.get("enabled", True))
    rec["order"] = int(d.get("order", rec.get("order", 999)) or 999)
    rec["capacity"] = capacity
    # host_key 留空表示不改（编辑账号时前端传空或 ******，不能把已有密钥冲掉）
    if host_key and host_key != "******":
        rec["host_key"] = host_key
    elif "host_key" not in rec:
        rec["host_key"] = ""
    if d.get("phone") is not None:
        rec["phone"] = d.get("phone", "")
    if d.get("email") is not None:
        rec["email"] = d.get("email", "")
    if d.get("uuid") is not None:
        rec["uuid"] = d.get("uuid", "")
    _write_json(ACCOUNTS_PATH, data)
    _reload_accounts()
    logger.info("[admin] 账号 %s 已保存（capacity=%s, has_host_key=%s）", userid, capacity, bool(host_key))
    return jsonify({"ok": True, "account": {"userid": userid, "capacity": capacity, "has_host_key": bool(host_key)}})


@app.route("/api/admin/account/delete", methods=["POST", "OPTIONS"])
def admin_account_delete():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    userid = (d.get("userid") or "").strip()
    if not userid:
        return _err("invalid_params")
    data = _read_json(ACCOUNTS_PATH, {"accounts": []})
    before = len(data.get("accounts", []))
    data["accounts"] = [a for a in data.get("accounts", []) if a.get("userid") != userid]
    if len(data["accounts"]) == before:
        return _err("not_found", detail="账号不存在")
    _write_json(ACCOUNTS_PATH, data)
    _reload_accounts()
    return jsonify({"ok": True})


@app.route("/api/admin/account/toggle", methods=["POST", "OPTIONS"])
def admin_account_toggle():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    userid = (d.get("userid") or "").strip()
    if not userid:
        return _err("invalid_params")
    data = _read_json(ACCOUNTS_PATH, {"accounts": []})
    rec = next((a for a in data.get("accounts", []) if a.get("userid") == userid), None)
    if not rec:
        return _err("not_found")
    rec["enabled"] = not rec.get("enabled", True)
    _write_json(ACCOUNTS_PATH, data)
    _reload_accounts()
    return jsonify({"ok": True, "enabled": rec["enabled"]})


# ---------- 管理员：建会策略 ----------
@app.route("/api/admin/settings", methods=["GET", "OPTIONS"])
def admin_settings_get():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    data = _read_json(SETTINGS_PATH, {})
    defaults = {
        "precheck_source": "rest", "precheck_timeout": 10, "conflict_buffer_min": 30,
        "precheck_on_fail": "fallthrough", "account_discovery": "api",
        "admin_userid": "", "discovery_operator_id": "", "discovery_auto_import": False,
    }
    defaults.update(data)
    return jsonify({"ok": True, "settings": defaults})


@app.route("/api/admin/settings", methods=["POST", "OPTIONS"])
def admin_settings_post():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    data = _read_json(SETTINGS_PATH, {})
    for k in ["precheck_source", "precheck_timeout", "conflict_buffer_min",
              "precheck_on_fail", "account_discovery", "admin_userid",
              "discovery_operator_id", "discovery_auto_import"]:
        if k in d:
            data[k] = d[k]
    _write_json(SETTINGS_PATH, data)
    return jsonify({"ok": True, "settings": data})


# ---------- 管理员：登录任务（扫码 / 密码）----------
@app.route("/api/admin/accounts/login/start", methods=["POST", "OPTIONS"])
def admin_login_start():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    userid = (d.get("userid") or "").strip()
    mode = (d.get("mode") or "qr")
    if mode not in ("qr", "password"):
        mode = "qr"
    if not userid:
        return _err("invalid_params")
    tid, err = login_task.start_login(userid, mode)
    if err:
        return _err("busy", status=409, detail=err)
    return jsonify({"ok": True, "task_id": tid})


@app.route("/api/admin/accounts/login/status", methods=["GET"])
def admin_login_status():
    if not _admin_ok():
        return _err("forbidden", status=403)
    tid = (request.args.get("task") or "").strip()
    s = login_task.get_status(tid)
    if not s:
        return _err("not_found", status=404)
    return jsonify({"ok": True, **s})


@app.route("/api/admin/accounts/login/cancel", methods=["POST", "OPTIONS"])
def admin_login_cancel():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    tid = (d.get("task") or "").strip()
    ok = login_task.cancel_login(tid)
    return jsonify({"ok": ok})


def _save_verify_result(userid, ok, detail=""):
    """把单个账号的验证结果写回 accounts.json（原子写），供列表展示状态与最后验证时间。"""
    data = _read_json(ACCOUNTS_PATH, {"accounts": []})
    hit = False
    for a in data.get("accounts", []):
        if a.get("userid") == userid:
            a["verify_status"] = "ok" if ok else "failed"
            a["verified_at"] = int(time.time())
            a["verify_detail"] = str(detail or "")[:200]
            hit = True
            break
    if hit:
        _write_json(ACCOUNTS_PATH, data)
        _reload_accounts()
    return hit


@app.route("/api/admin/accounts/verify", methods=["POST", "OPTIONS"])
def admin_login_verify():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    userid = (d.get("userid") or "").strip()
    if not userid:
        return _err("invalid_params")
    try:
        ok = bool(tm.check_login_status(userid))
    except Exception as e:
        _save_verify_result(userid, False, f"验证异常：{e}")
        return jsonify({"ok": True, "logged_in": False, "detail": str(e)})
    _save_verify_result(userid, ok)
    return jsonify({"ok": True, "logged_in": ok})


VERIFY_TASKS = {}
VERIFY_LOCK = threading.Lock()


def _run_verify_all(task_id, userids):
    """后台逐个验证账号登录态，每个结果即时落盘并更新任务进度。"""
    total = len(userids)
    ok_n = fail_n = 0
    with VERIFY_LOCK:
        VERIFY_TASKS[task_id].update({"total": total, "done_count": 0, "message": "开始验证…"})
    for i, uid in enumerate(userids, 1):
        with VERIFY_LOCK:
            VERIFY_TASKS[task_id]["message"] = f"正在验证 {i}/{total}：{uid}"
        try:
            ok = bool(tm.check_login_status(uid))
            detail = ""
        except Exception as e:
            ok, detail = False, f"验证异常：{e}"
        _save_verify_result(uid, ok, detail)
        if ok:
            ok_n += 1
        else:
            fail_n += 1
        with VERIFY_LOCK:
            VERIFY_TASKS[task_id].update({"done_count": i, "ok_count": ok_n, "fail_count": fail_n})
        logger.info("[一键验证 %s] %d/%d %s -> %s", task_id[:8], i, total, uid, "有效" if ok else "失效")
    with VERIFY_LOCK:
        VERIFY_TASKS[task_id].update({
            "done": True, "message": f"验证完成：{ok_n} 个有效，{fail_n} 个失效",
            "ok_count": ok_n, "fail_count": fail_n,
        })


@app.route("/api/admin/accounts/verify-all", methods=["POST", "OPTIONS"])
def admin_accounts_verify_all():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json() or {}
    enabled_only = bool(d.get("enabled_only", False))
    data = _read_json(ACCOUNTS_PATH, {"accounts": []})
    userids = [
        a.get("userid") for a in data.get("accounts", [])
        if a.get("userid") and (not enabled_only or a.get("enabled", True))
    ]
    if not userids:
        return _err("invalid_params", detail="没有可验证的账号")
    with VERIFY_LOCK:
        if any(not t.get("done") for t in VERIFY_TASKS.values()):
            return _err("busy", detail="已有验证任务进行中")
        task_id = uuid.uuid4().hex
        VERIFY_TASKS[task_id] = {
            "total": len(userids), "done_count": 0, "ok_count": 0, "fail_count": 0,
            "message": "准备中…", "done": False,
        }
    threading.Thread(target=_run_verify_all, args=(task_id, userids), daemon=True).start()
    return jsonify({"ok": True, "task_id": task_id})


@app.route("/api/admin/accounts/verify-progress", methods=["GET"])
def admin_accounts_verify_progress():
    if not _admin_ok():
        return _err("forbidden", status=403)
    task_id = (request.args.get("task") or "").strip()
    with VERIFY_LOCK:
        s = VERIFY_TASKS.get(task_id)
        return jsonify(dict(s)) if s else _err("not_found")


# ---------- 管理员：企业通讯录自动发现 ----------
@app.route("/api/admin/accounts/discover", methods=["POST", "OPTIONS"])
def admin_discover():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    data = _read_json(SETTINGS_PATH, {})
    operator_id = (data.get("discovery_operator_id") or "").strip()
    if not operator_id:
        operator_id = (data.get("admin_userid") or "").strip()
    if not operator_id:
        return _err("invalid_params",
                    detail="未配置管理员 UserID / discovery_operator_id（需有『查看企业通讯录』权限的 userid）")
    try:
        users = tm.list_corp_users(operator_id)
    except Exception as e:
        return _err("discover_failed", detail=str(e))
    amap = tm.get_account_map()
    for u in users:
        u["exists"] = u["userid"] in amap
    return jsonify({"ok": True, "users": users})


@app.route("/api/admin/accounts/import", methods=["POST", "OPTIONS"])
def admin_import():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    picks = d.get("users") or []
    if not isinstance(picks, list) or not picks:
        return _err("invalid_params", detail="users 为空")
    data = _read_json(ACCOUNTS_PATH, {"accounts": []})
    accs = data.setdefault("accounts", [])
    added = 0
    for u in picks:
        uid = (u.get("userid") or "").strip()
        if not uid:
            continue
        rec = next((a for a in accs if a.get("userid") == uid), None)
        if rec is None:
            accs.append({
                "userid": uid,
                "name": u.get("name") or uid,
                "account": u.get("phone") or "",
                "password": "",
                "enabled": True,
                "order": 999,
                "capacity": 300,
                "host_key": "",
                "source": "discovered",
                "phone": u.get("phone") or "",
                "uuid": u.get("uuid") or "",
                "email": u.get("email") or "",
            })
            added += 1
        else:
            # 幂等：已存在只补字段，不覆盖密码/host_key/capacity/enabled
            if u.get("name"):
                rec["name"] = u["name"]
            if u.get("phone"):
                rec["phone"] = u["phone"]
            if u.get("uuid"):
                rec["uuid"] = u["uuid"]
            if u.get("email"):
                rec["email"] = u["email"]
            rec["source"] = "discovered"
    _write_json(ACCOUNTS_PATH, data)
    _reload_accounts()
    logger.info("[admin] 通讯录导入：新增 %d 个账号", added)
    return jsonify({"ok": True, "added": added})


# ---------- 管理员：腾讯会议 API 凭证（网页可改 + 热重载） ----------
def _mask(s):
    """脱敏显示：只露前 3 后 2 位，中间用 * 代替；空则返回空。仅用于 SECRET_KEY。"""
    s = str(s or "")
    if not s:
        return ""
    if len(s) <= 5:
        return s[:1] + "*" * (len(s) - 1)
    return s[:3] + "*" * (len(s) - 5) + s[-2:]


def _cred_display(creds):
    """凭证展示：APPID/SDKID/SECRET_ID 明文，仅 SECRET_KEY 脱敏。"""
    out = {}
    for k, v in creds.items():
        out[k] = _mask(v) if k == "SECRET_KEY" else v
    return out


@app.route("/api/admin/credentials", methods=["GET", "OPTIONS"])
def admin_credentials_get():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    creds = tm.read_credentials()
    masked = _cred_display(creds)
    configured = {k: bool(v) for k, v in creds.items()}
    # 诊断：凭证来源必须看 json 里是否真有值，不能只看文件是否存在（空 {} 会误导）
    jp = os.getenv("CREDENTIALS_PATH") or str(PY / "credentials.json")
    ep = str(PY / ".env")
    has_json_creds = False
    if Path(jp).exists():
        try:
            jd = _read_json(Path(jp), {})
            has_json_creds = any(str(jd.get(k, "")).strip() for k in ("APPID", "SDKID", "SECRET_ID", "SECRET_KEY"))
        except Exception:
            has_json_creds = False
    return jsonify({
        "ok": True,
        "credentials": masked,
        "configured": configured,
        "source": "json" if has_json_creds else "env",
        "paths": {"credentials_json": jp, "env": ep},
    })


@app.route("/api/admin/credentials", methods=["POST", "OPTIONS"])
def admin_credentials_post():
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    d = _json()
    keys = ("APPID", "SDKID", "SECRET_ID", "SECRET_KEY", "HOST_KEY")
    # 只覆盖本次明确传入、非空、且不含 * 的字段（脱敏回显值不写回）
    data = _read_json(CREDENTIALS_PATH, {})
    saved = []
    skipped_masked = []
    for k in keys:
        if k in d:
            v = str(d.get(k) or "").strip()
            if v == "__CLEAR__":
                data[k] = ""
                saved.append(k + "(清空)")
            elif v:
                if "*" not in v:
                    data[k] = v
                    saved.append(k)
                else:
                    skipped_masked.append(k)
    _write_json(CREDENTIALS_PATH, data)
    creds = tm.reload_credentials()  # 立即生效，无需重启
    has_json = any(str(data.get(k, "")).strip() for k in ("APPID", "SDKID", "SECRET_ID", "SECRET_KEY"))
    logger.info("[admin] API 凭证保存：字段=%s 忽略脱敏=%s 生效来源=%s APPID=%s",
                saved, skipped_masked, "json" if has_json else "env", _mask(creds.get("APPID")))
    return jsonify({
        "ok": True,
        "saved": saved,
        "skipped_masked": skipped_masked,
        "source": "json" if has_json else "env",
        "credentials": _cred_display(creds),
        "configured": {k: bool(v) for k, v in creds.items()},
    })


@app.route("/api/admin/credentials/test", methods=["POST", "OPTIONS"])
def admin_credentials_test():
    """用当前生效凭证调一次腾讯接口（查一个账号的会议列表），验证凭证是否有效。"""
    if request.method == "OPTIONS":
        return "", 204
    if not _admin_ok():
        return _err("forbidden", status=403)
    creds = tm.reload_credentials()
    if not all([creds.get("APPID"), creds.get("SDKID"), creds.get("SECRET_ID"), creds.get("SECRET_KEY")]):
        return jsonify({"ok": False, "reason": "missing_credentials", "detail": "四个凭证尚未填全"})
    # 优先用「管理员 UserID」（settings.json admin_userid），因为只有管理员账号有调用接口的权限；
    # 没配置时才回退到会议账号列表的第一个，避免继续用到旧 userid。
    settings = _read_json(SETTINGS_PATH, {})
    uid = (settings.get("admin_userid") or "").strip()
    uid_source = "admin_userid"
    if not uid:
        uid = (tm.get_candidate_accounts() or [("", "")])[0][1]
        uid_source = "first_account"
    if not uid:
        return jsonify({"ok": False, "reason": "no_account",
                        "detail": "请先在「策略设置」里填写管理员 UserID，或在「会议账号」里配置至少一个 userid"})
    try:
        # 必须直接用 _request（遇错误码会抛异常），不能用 get_meetings——后者把错误吞掉当成「0 场会议」，
        # 会导致白名单未加/凭证错误时误报「凭证有效」。
        tm._request("GET", f"/v1/meetings?userid={uid}&instanceid=1&page_size=1", "")
        return jsonify({"ok": True, "detail": "凭证有效，成功调用腾讯会议接口", "test_userid": uid,
                        "test_userid_source": uid_source,
                        "source": "json" if any(str(_read_json(CREDENTIALS_PATH, {}).get(k, "")).strip()
                                                for k in ("APPID", "SDKID", "SECRET_ID", "SECRET_KEY")) else "env"})
    except Exception as e:
        return jsonify({"ok": False, "reason": "api_error", "detail": str(e)[:300],
                        "test_userid": uid, "test_userid_source": uid_source})


# ---------- 静态前端 ----------
@app.route("/")
def index():
    return send_from_directory(str(BASE / "static"), "index.html")


@app.route("/admin")
def admin_page():
    return send_from_directory(str(BASE / "static"), "admin.html")


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    # use_reloader=False：避免 debug 重载器另起子进程吞掉控制台输出（「看不到任何日志」的主因）
    app.run(host="0.0.0.0", port=port, debug=True, use_reloader=False)
