# -*- coding: utf-8 -*-
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi import FastAPI
from fastapi.testclient import TestClient

from workbuddy import api as api_module
from workbuddy import auth, runtime
from workbuddy.models import WorkBuddyCatalogRead, WorkBuddyCredits, WorkBuddyUpstreamModel


class FakeClient:
    cn_base = "https://copilot.tencent.com"

    def __init__(self):
        self.credit_calls = []
        self.catalog_calls = []
        self.fail_credits = False

    async def fetch_credits(self, credential, *, device_salt="", timeout=20.0):
        self.credit_calls.append(credential.account_id)
        if self.fail_credits:
            raise RuntimeError("upstream unavailable")
        return WorkBuddyCredits(
            total=123.45,
            nearest_expiry_ms=1767225600000,
            expiring_soon=0.5,
        )

    async def fetch_catalog(self, credential, *, timeout=20.0):
        self.catalog_calls.append(credential.account_id)
        return WorkBuddyCatalogRead(
            models=[
                WorkBuddyUpstreamModel(
                    id="glm-5.3",
                    name="GLM-5.3",
                    context_window=128000,
                    max_tokens=8192,
                    credit_multiplier=0.79,
                    supports_images=True,
                    reasoning=None,
                    supports_tool_call=True,
                )
            ]
        )


class ApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        self.config = {
            "accounts": [
                {
                    "access_token": "tok-cn",
                    "domain": "www.workbuddy.cn",
                    "uid": "u1",
                    "uin": "10001",
                    "nickname": "Alice",
                    "expires_at_ms": 0,
                },
                {
                    "access_token": "tok-gl",
                    "domain": "www.workbuddy.ai",
                    "uid": "u2",
                    "uin": "20002",
                    "nickname": "Bob",
                    "expires_at_ms": 0,
                },
            ]
        }
        self.state = runtime.configure(
            "qwenpaw-connect-workbuddy", self.config, self.data_dir
        )
        self.fake_client = FakeClient()
        self.client_patcher = mock.patch.object(
            runtime.RuntimeState, "client", lambda _state: self.fake_client
        )
        self.client_patcher.start()
        self.addCleanup(self.client_patcher.stop)
        api_module.clear_credits_cache()
        self.addCleanup(api_module.clear_credits_cache)

        app = FastAPI()
        app.include_router(api_module.router, prefix="/api/workbuddy")
        self.http = TestClient(app)

    def tearDown(self):
        self.tmp.cleanup()

    def test_summary_caches_credits_and_hides_tokens(self):
        first = self.http.get("/api/workbuddy/summary")
        self.assertEqual(first.status_code, 200)
        data = first.json()
        self.assertEqual(data["version"], "1.5.0")
        self.assertEqual(data["plugin_id"], "qwenpaw-connect-workbuddy")
        for region in ("cn", "global"):
            info = data["regions"][region]
            self.assertTrue(info["logged_in"])
            self.assertEqual(info["accounts"], 1)
            self.assertEqual(info["credits"]["total"], 123.45)
            self.assertEqual(info["credits"]["total_text"], "123.45")
            self.assertFalse(info["cached"])
        self.assertEqual(len(self.fake_client.credit_calls), 2)
        self.assertNotIn("tok-cn", first.text)
        self.assertNotIn("tok-gl", first.text)
        self.assertNotIn("access_token", first.text)

        second = self.http.get("/api/workbuddy/summary")
        self.assertEqual(second.status_code, 200)
        self.assertTrue(second.json()["regions"]["cn"]["cached"])
        self.assertEqual(len(self.fake_client.credit_calls), 2)

        refreshed = self.http.get("/api/workbuddy/summary?refresh=1")
        self.assertEqual(refreshed.status_code, 200)
        self.assertFalse(refreshed.json()["regions"]["cn"]["cached"])
        self.assertEqual(len(self.fake_client.credit_calls), 4)

    def test_summary_records_credit_failure_without_crashing(self):
        self.fake_client.fail_credits = True
        response = self.http.get("/api/workbuddy/summary")
        self.assertEqual(response.status_code, 200)
        info = response.json()["regions"]["cn"]
        self.assertTrue(info["logged_in"])
        self.assertIsNone(info["credits"])
        self.assertIn("upstream unavailable", info["error"])
        # Error snapshots are cached only briefly and refreshed on demand.
        self.http.get("/api/workbuddy/summary?refresh=1")
        self.assertEqual(len(self.fake_client.credit_calls), 4)

    def test_summary_without_credentials(self):
        runtime.configure("qwenpaw-connect-workbuddy", {}, self.data_dir)
        with mock.patch.object(auth, "_scan_desktop_files", return_value=([], False)):
            response = self.http.get("/api/workbuddy/summary")
        self.assertEqual(response.status_code, 200)
        for region in ("cn", "global"):
            info = response.json()["regions"][region]
            self.assertFalse(info["logged_in"])
            self.assertIsNone(info["selected"])
        self.assertEqual(len(self.fake_client.credit_calls), 0)

    def test_accounts_and_select(self):
        response = self.http.get("/api/workbuddy/accounts?region=cn")
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["accounts"]), 1)
        account = payload["accounts"][0]
        self.assertEqual(account["label"], "Alice")
        self.assertTrue(account["selected"])
        self.assertNotIn("access_token", response.text)
        account_id = account["account_id"]

        selected = self.http.post(
            "/api/workbuddy/select",
            json={"region": "cn", "account_id": account_id},
        )
        self.assertEqual(selected.status_code, 200)
        self.assertEqual(self.state.config["account_id"], account_id)
        saved = json.loads((self.data_dir / "settings.json").read_text())
        self.assertEqual(saved["account_id"], account_id)

        missing = self.http.post(
            "/api/workbuddy/select",
            json={"region": "cn", "account_id": "0" * 24},
        )
        self.assertEqual(missing.status_code, 404)
        bad_region = self.http.get("/api/workbuddy/accounts?region=xx")
        self.assertEqual(bad_region.status_code, 400)

        auto = self.http.post(
            "/api/workbuddy/select", json={"region": "cn", "account_id": ""}
        )
        self.assertEqual(auto.status_code, 200)
        self.assertNotIn("account_id", self.state.config)

    def test_settings_roundtrip(self):
        response = self.http.post(
            "/api/workbuddy/settings",
            json={
                "pool_enabled": True,
                "auto_checkin": True,
                "account_id": None,
                "ignored": "value",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.state.config["pool_enabled"])
        self.assertTrue(self.state.config["auto_checkin"])
        settings = self.http.get("/api/workbuddy/settings").json()
        self.assertTrue(settings["pool_enabled"])
        self.assertTrue(settings["auto_checkin"])
        self.assertEqual(len(settings["accounts_cn"]), 1)
        self.assertEqual(len(settings["accounts_global"]), 1)

    def test_models_endpoint_and_errors(self):
        response = self.http.get("/api/workbuddy/models?region=cn")
        self.assertEqual(response.status_code, 200)
        models = response.json()["models"]
        self.assertEqual(models[0]["id"], "glm-5.3")
        self.assertEqual(models[0]["credit_multiplier"], 0.79)
        # Cached catalog avoids a second upstream call.
        self.http.get("/api/workbuddy/models?region=cn")
        self.assertEqual(len(self.fake_client.catalog_calls), 1)
        self.http.get("/api/workbuddy/models?region=cn&refresh=1")
        self.assertEqual(len(self.fake_client.catalog_calls), 2)
        self.assertEqual(
            self.http.get("/api/workbuddy/models?region=bad").status_code, 400
        )

    def test_frontend_bundle_is_declared_and_present(self):
        root = Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["entry"]["frontend"], "frontend/index.js")
        source = (root / "frontend" / "index.js").read_text(encoding="utf-8")
        for needle in (
            "/api/workbuddy/summary",
            "sender.addPrefix",
            "sider.bottom",
            "registerRoutes",
        ):
            self.assertIn(needle, source)


if __name__ == "__main__":
    unittest.main()
