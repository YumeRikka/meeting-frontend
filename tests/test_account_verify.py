"""账号验证状态持久化与接口测试：mock 掉真实浏览器检测，秒级跑完。"""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _d in ("h5", "python"):
    _p = os.path.join(ROOT, _d)
    if _p not in sys.path:
        sys.path.insert(0, _p)

import tencent_meeting as tm
import app as flask_app

ADMIN_TOKEN = "TESTADMINTOKEN123"


class TestAccountVerify(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="verify_test_")
        cls.accounts_path = os.path.join(cls.tmp, "accounts.json")
        with open(cls.accounts_path, "w", encoding="utf-8") as f:
            json.dump({"accounts": [
                {"userid": "user_a", "name": "A", "enabled": True},
                {"userid": "user_b", "name": "B", "enabled": True},
            ]}, f)
        flask_app.ACCOUNTS_PATH = flask_app.Path(cls.accounts_path)
        flask_app.ADMIN_TOKEN = ADMIN_TOKEN
        flask_app.VERIFY_TASKS.clear()
        cls.client = flask_app.app.test_client()
        cls._orig_check = tm.check_login_status

    @classmethod
    def tearDownClass(cls):
        tm.check_login_status = cls._orig_check
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _read(self):
        with open(self.accounts_path, encoding="utf-8") as f:
            return json.load(f)

    def test_single_verify_persists_status_and_time(self):
        tm.check_login_status = lambda uid: uid == "user_a"
        before = int(time.time())
        r = self.client.post(
            "/api/admin/accounts/verify",
            json={"token": ADMIN_TOKEN, "userid": "user_a"},
        )
        self.assertTrue(r.get_json()["ok"])
        self.assertTrue(r.get_json()["logged_in"])
        accs = {a["userid"]: a for a in self._read()["accounts"]}
        self.assertEqual(accs["user_a"]["verify_status"], "ok")
        self.assertGreaterEqual(accs["user_a"]["verified_at"], before)
        self.assertNotIn("verify_status", accs["user_b"])

        # 列表接口要返回这些字段
        lr = self.client.get(f"/api/admin/accounts?token={ADMIN_TOKEN}").get_json()
        a = next(x for x in lr["accounts"] if x["userid"] == "user_a")
        self.assertEqual(a["verify_status"], "ok")
        self.assertGreater(a["verified_at"], 0)

    def test_verify_failure_persists_failed(self):
        def _boom(uid):
            raise RuntimeError("浏览器启动失败")
        tm.check_login_status = _boom
        r = self.client.post(
            "/api/admin/accounts/verify",
            json={"token": ADMIN_TOKEN, "userid": "user_b"},
        )
        self.assertTrue(r.get_json()["ok"])
        self.assertFalse(r.get_json()["logged_in"])
        accs = {a["userid"]: a for a in self._read()["accounts"]}
        self.assertEqual(accs["user_b"]["verify_status"], "failed")
        self.assertIn("浏览器启动失败", accs["user_b"]["verify_detail"])


if __name__ == "__main__":
    unittest.main()
