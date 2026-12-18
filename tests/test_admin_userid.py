"""管理员 UserID（admin_userid）相关测试：

- 凭证测试接口必须用 settings.json 的管理员 UserID，而不是会议账号列表第一个（老 userid）
- 未配置管理员 UserID 时才回退到会议账号第一个
- settings 接口能读写 admin_userid
- 通讯录发现 operator_id 为空时回退到管理员 UserID
"""
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("h5", "python"):
    sys.path.insert(0, os.path.join(ROOT, _d))

import app as flask_app
import tencent_meeting as tm

ADMIN_TOKEN = "TESTADMINTOKEN123"


class TestAdminUserid(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="admin_userid_")
        flask_app.ADMIN_TOKEN = ADMIN_TOKEN
        cls.settings = Path(cls.tmp) / "settings.json"
        cls._orig_settings = flask_app.SETTINGS_PATH
        flask_app.SETTINGS_PATH = cls.settings
        cls.client = flask_app.app.test_client()

    @classmethod
    def tearDownClass(cls):
        flask_app.SETTINGS_PATH = cls._orig_settings
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _write_settings(self, data):
        flask_app._write_json(self.settings, data)

    # ---- 凭证测试：优先用管理员 UserID ----
    def test_credentials_test_uses_admin_userid(self):
        self._write_settings({"admin_userid": "admin1797396447"})
        fake_creds = {"APPID": "a", "SDKID": "s", "SECRET_ID": "si", "SECRET_KEY": "sk", "HOST_KEY": ""}
        with mock.patch.object(tm, "reload_credentials", return_value=fake_creds), \
             mock.patch.object(tm, "get_candidate_accounts",
                               return_value=[("老账号", "admin1695123760")]), \
             mock.patch.object(tm, "_request", return_value={}) as req:
            r = self.client.post(f"/api/admin/credentials/test?token={ADMIN_TOKEN}", json={})
        body = r.get_json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["test_userid"], "admin1797396447")
        self.assertEqual(body["test_userid_source"], "admin_userid")
        self.assertIn("userid=admin1797396447", req.call_args[0][1])

    def test_credentials_test_falls_back_to_first_account(self):
        self._write_settings({})
        fake_creds = {"APPID": "a", "SDKID": "s", "SECRET_ID": "si", "SECRET_KEY": "sk", "HOST_KEY": ""}
        with mock.patch.object(tm, "reload_credentials", return_value=fake_creds), \
             mock.patch.object(tm, "get_candidate_accounts",
                               return_value=[("老账号", "admin1695123760")]), \
             mock.patch.object(tm, "_request", return_value={}):
            r = self.client.post(f"/api/admin/credentials/test?token={ADMIN_TOKEN}", json={})
        body = r.get_json()
        self.assertEqual(body["test_userid"], "admin1695123760")
        self.assertEqual(body["test_userid_source"], "first_account")

    # ---- settings 读写 admin_userid ----
    def test_settings_roundtrip_admin_userid(self):
        r = self.client.post(
            f"/api/admin/settings?token={ADMIN_TOKEN}",
            json={"admin_userid": "admin1797396447", "discovery_operator_id": ""},
        )
        self.assertTrue(r.get_json()["ok"])
        r2 = self.client.get(f"/api/admin/settings?token={ADMIN_TOKEN}")
        self.assertEqual(r2.get_json()["settings"]["admin_userid"], "admin1797396447")

    # ---- 通讯录发现：operator_id 空时回退管理员 UserID ----
    def test_discover_falls_back_to_admin_userid(self):
        self._write_settings({"admin_userid": "admin1797396447", "discovery_operator_id": ""})
        with mock.patch.object(tm, "list_corp_users", return_value=[]) as lu, \
             mock.patch.object(tm, "get_account_map", return_value={}):
            r = self.client.post(f"/api/admin/accounts/discover?token={ADMIN_TOKEN}", json={})
        self.assertTrue(r.get_json()["ok"])
        lu.assert_called_once_with("admin1797396447")


if __name__ == "__main__":
    unittest.main(verbosity=2)
