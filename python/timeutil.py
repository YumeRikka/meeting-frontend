# timeutil.py
# 后端统一北京时间工具。
#
# 约定：
#   - Unix 秒（start/end）是绝对时刻，本身没有时区，不做 ±8 小时加减；
#   - “用户写的 18:00”按北京时间墙钟解释；
#   - “把时间戳给人看 / 填进腾讯会议网页表单”也按北京时间还原。
#
# 中国自 1991 年起无夏令时，这里用固定 UTC+8，避免依赖 Windows/容器 zoneinfo。

from datetime import datetime, timedelta, timezone

BEIJING_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def now_cn():
    """当前北京时间的 aware datetime。"""
    return datetime.now(BEIJING_TZ)


def naive_cn_to_ts(dt):
    """把北京时间墙钟 datetime 转成 Unix 秒。

    naive datetime 视为北京时间；aware datetime 保留其绝对时刻。
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BEIJING_TZ)
    return int(dt.timestamp())


def ts_to_cn_dt(ts):
    """Unix 秒 -> 北京时间的 aware datetime。"""
    return datetime.fromtimestamp(int(ts), BEIJING_TZ)


def fmt_cn(ts, fmt="%Y-%m-%d %H:%M"):
    """Unix 秒 -> 北京时间字符串。"""
    return ts_to_cn_dt(ts).strftime(fmt)


__all__ = [
    "BEIJING_TZ",
    "now_cn",
    "naive_cn_to_ts",
    "ts_to_cn_dt",
    "fmt_cn",
]
