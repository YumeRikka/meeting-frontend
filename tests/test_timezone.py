"""时区回归测试：确保后端文字建会与时间戳展示按北京时间处理。

关键场景：容器/进程 TZ=UTC 时，旧的 naive datetime.timestamp() 会把
“8月16日 18:00”解释成 18:00 UTC（北京时间次日 02:00），导致晚 8 小时。
本测试用固定 UTC+8 的黄金值断言，确保修复不依赖操作系统时区。
"""
import os
import sys
import time
import unittest
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("h5", "python"):
    _p = os.path.join(ROOT, _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import parse_meeting
import timeutil


class TestBeijingTimezone(unittest.TestCase):
    def setUp(self):
        self._old_tz = os.environ.get("TZ")
        self._had_tz = "TZ" in os.environ
        if hasattr(time, "tzset"):
            os.environ["TZ"] = "UTC"
            time.tzset()

    def tearDown(self):
        if hasattr(time, "tzset"):
            if self._had_tz:
                os.environ["TZ"] = self._old_tz
            else:
                os.environ.pop("TZ", None)
            time.tzset()

    def test_labeled_time_uses_beijing(self):
        year = timeutil.now_cn().year
        r = parse_meeting.parse_meeting_text("会议名称：周会\n会议时间：8月16日 18:00-19:00")
        expected = timeutil.naive_cn_to_ts(datetime(year, 8, 16, 18, 0))
        self.assertEqual(r["start"], expected)
        self.assertEqual(r["duration"], 60)
        self.assertEqual(timeutil.fmt_cn(r["start"], "%Y-%m-%d %H:%M"), f"{year}-08-16 18:00")
        self.assertEqual(timeutil.fmt_cn(r["start"] + r["duration"] * 60, "%Y-%m-%d %H:%M"), f"{year}-08-16 19:00")

    def test_freeform_tomorrow_uses_beijing(self):
        tomorrow = timeutil.now_cn().date() + timedelta(days=1)
        r = parse_meeting.parse_meeting_text("英语课 明天 15:00 1小时")
        expected = timeutil.naive_cn_to_ts(datetime(tomorrow.year, tomorrow.month, tomorrow.day, 15, 0))
        self.assertEqual(r["start"], expected)
        self.assertEqual(r["duration"], 60)
        self.assertEqual(timeutil.fmt_cn(r["start"], "%H:%M"), "15:00")

    def test_naive_cn_to_ts_ignores_process_tz(self):
        ts = timeutil.naive_cn_to_ts(datetime(2026, 8, 16, 18, 0))
        self.assertEqual(ts, int(datetime(2026, 8, 16, 18, 0, tzinfo=timeutil.BEIJING_TZ).timestamp()))

    def test_fmt_cn_ignores_process_tz(self):
        ts = timeutil.naive_cn_to_ts(datetime(2026, 8, 16, 18, 0))
        self.assertEqual(timeutil.fmt_cn(ts, "%Y-%m-%d %H:%M"), "2026-08-16 18:00")


if __name__ == "__main__":
    unittest.main()
