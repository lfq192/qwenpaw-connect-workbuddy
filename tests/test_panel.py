# -*- coding: utf-8 -*-
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from workbuddy import panel as panel_module
from workbuddy import runtime


class PanelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        config = {
            "panel_host": "127.0.0.1",
            "panel_port": 0,
            "accounts": [
                {
                    "access_token": "tok-cn",
                    "domain": "www.workbuddy.cn",
                    "uid": "u1",
                    "uin": "10001",
                    "nickname": "Alice",
                    "expires_at_ms": int(time.time() * 1000) + 3600 * 1000,
                }
            ],
        }
        self.state = runtime.configure("qwenpaw-connect-workbuddy", config, self.data_dir)
        self.server = panel_module.WorkBuddyPanelServer("qwenpaw-connect-workbuddy")
        self.server.start()
        self.state.panel = self.server
        self.base = f"http://127.0.0.1:{self.server.port}"
        self.token = self.server.token
        self.headers = {"X-WorkBuddy-Panel-Token": self.token}

    def tearDown(self):
        self.server.stop()
        self.tmp.cleanup()

    def test_health_and_token_auth(self):
        with httpx.Client(timeout=10) as client:
            health = client.get(self.base + "/healthz")
            self.assertEqual(health.status_code, 200)
            no_token = client.get(self.base + "/api/status")
            self.assertEqual(no_token.status_code, 401)
            with_token = client.get(self.base + "/api/status", headers=self.headers)
            self.assertEqual(with_token.status_code, 200)
            data = with_token.json()
            self.assertEqual(data["plugin_id"], "qwenpaw-connect-workbuddy")
            self.assertEqual(data["regions"]["cn"]["accounts"], 1)
            page = client.get(self.base + "/", headers=self.headers)
            self.assertEqual(page.status_code, 200)
            self.assertIn("WorkBuddy 设置面板", page.text)

    def test_accounts_select_and_settings(self):
        with httpx.Client(timeout=10) as client:
            accounts = client.get(
                self.base + "/api/accounts?region=cn", headers=self.headers
            ).json()
            self.assertEqual(len(accounts["accounts"]), 1)
            account_id = accounts["accounts"][0]["account_id"]
            self.assertTrue(accounts["accounts"][0]["selected"])

            selected = client.post(
                self.base + "/api/select",
                headers=self.headers,
                json={"region": "cn", "account_id": account_id},
            )
            self.assertEqual(selected.status_code, 200)
            saved = json.loads((self.data_dir / "settings.json").read_text())
            self.assertEqual(saved["account_id"], account_id)

            settings = client.post(
                self.base + "/api/settings",
                headers=self.headers,
                json={"pool_enabled": True, "auto_checkin": True,
                      "account_id": account_id, "global_account_id": None},
            )
            self.assertEqual(settings.status_code, 200)
            self.assertTrue(self.state.config["pool_enabled"])
            self.assertTrue(self.state.config["auto_checkin"])
            self.assertEqual(self.state.config["account_id"], account_id)
            self.assertNotIn("global_account_id", self.state.config)

            reloaded = client.get(self.base + "/api/settings", headers=self.headers).json()
            self.assertTrue(reloaded["pool_enabled"])
            self.assertTrue(reloaded["auto_checkin"])
            self.assertEqual(reloaded["account_id"], account_id)
            self.assertEqual(len(reloaded["accounts_cn"]), 1)

    def test_add_account(self):
        with httpx.Client(timeout=10) as client:
            response = client.post(
                self.base + "/api/accounts/add",
                headers=self.headers,
                json={
                    "region": "global",
                    "access_token": "tok-gl",
                    "refresh_token": "ref-gl",
                    "uid": "u2",
                    "uin": "20002",
                    "nickname": "Bob",
                },
            )
            self.assertEqual(response.status_code, 200)
            data = response.json()
            self.assertEqual(data["region"], "global")
            vault_files = list((self.data_dir / "vault" / "global").glob("*.json"))
            self.assertEqual(len(vault_files), 1)
            accounts = client.get(
                self.base + "/api/accounts?region=global", headers=self.headers
            ).json()
            self.assertEqual(len(accounts["accounts"]), 1)
            self.assertEqual(accounts["accounts"][0]["label"], "Bob")

    def test_panel_settings_loaded_on_configure(self):
        runtime.save_settings(self.data_dir, {"pool_enabled": True})
        state = runtime.configure("qwenpaw-connect-workbuddy", {"pool_enabled": False}, self.data_dir)
        self.assertTrue(state.config["pool_enabled"])


if __name__ == "__main__":
    unittest.main()
