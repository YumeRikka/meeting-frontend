"""扫码登录账号（无 password）建会回归测试。

线上账号都是扫码登录，靠 profile + cookies 登录态建会，accounts.json 里没有 password。
历史 bug：tencent_meeting._create_via_web 强制检查 password，导致无密码账号直接被
「未配置网页登录密码」拦下，换遍所有账号全部失败。本测试锁死：无密码也能正常建会。
"""
import os
import sys
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("h5", "python"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import tencent_meeting as tm


class TestNoPasswordCreate(unittest.TestCase):
    UID = "admin1797396447"

    def _fake_cw(self, accounts):
        """造一个假的 create_via_web 模块：load_accounts 返回给定账号表，create_meeting 记录调用。"""
        cw = mock.Mock()
        cw.load_accounts.return_value = accounts
        cw.create_meeting.return_value = {"code": "123456789", "url": "https://meeting.tencent.com/dm/FAKE"}
        return cw

    def test_create_without_password(self):
        """账号存在但无 password（扫码登录）时，仍能调用 create_meeting 建会。"""
        cw = self._fake_cw({self.UID: {"userid": self.UID, "name": "管理员"}})  # 无 password 字段
        with mock.patch.object(tm, "_get_create_via_web", return_value=cw):
            res = tm._create_via_web("管理员", self.UID, "测试会议", 1800000000, 60)
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], "123456789")
        cw.create_meeting.assert_called_once()

    def test_create_with_empty_accounts_entry(self):
        """账号甚至不在 accounts.json（creds 为空）时也不因密码被拦，靠登录态建会。"""
        cw = self._fake_cw({})
        with mock.patch.object(tm, "_get_create_via_web", return_value=cw):
            res = tm._create_via_web("扫码账号", self.UID, "测试会议", 1800000000, 30)
        self.assertTrue(res["ok"])
        cw.create_meeting.assert_called_once()

    def test_host_key_still_read_from_account(self):
        """去掉密码检查后，host_key 仍从账号配置读取并传给建会。"""
        cw = self._fake_cw({self.UID: {"userid": self.UID, "host_key": "225800"}})
        with mock.patch.object(tm, "_get_create_via_web", return_value=cw):
            tm._create_via_web("管理员", self.UID, "测试会议", 1800000000, 60)
        kwargs = cw.create_meeting.call_args[1]
        self.assertEqual(kwargs["host_key"], "225800")


if __name__ == "__main__":
    unittest.main(verbosity=2)
