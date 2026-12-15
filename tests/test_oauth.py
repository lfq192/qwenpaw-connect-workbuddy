# -*- coding: utf-8 -*-
import asyncio
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp import web

from workbuddy import oauth, runtime


class FakeOAuthServer:
    def __init__(self):
        self.polls = 0
        self.port = None
        self._thread = None
        self._loop = None
        self._stop = None
        self._ready = threading.Event()

    def start(self):
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(10)

    def _run(self):
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        finally:
            loop.close()

    async def _serve(self):
        app = web.Application()
        app.router.add_post("/v2/plugin/auth/state", self._state)
        app.router.add_get("/v2/plugin/auth/token", self._token)
        app.router.add_get("/v2/plugin/account", self._account)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self._stop = asyncio.Event()
        self._ready.set()
        await self._stop.wait()
        await runner.cleanup()

    async def _state(self, request):
        return web.json_response(
            {
                "code": 0,
                "data": {"state": "state-123", "authUrl": "https://login.example/auth?state=state-123"},
            }
        )

    async def _token(self, request):
        assert request.query.get("state") == "state-123"
        self.polls += 1
        if self.polls == 1:
            return web.json_response({"code": 1, "msg": "pending"})
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "accessToken": "oauth-access",
                    "refreshToken": "oauth-refresh",
                    "expiresIn": 3600,
                    "domain": "www.workbuddy.cn",
                },
            }
        )

    async def _account(self, request):
        assert request.headers.get("Authorization") == "Bearer oauth-access"
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "uid": "u-oauth",
                    "uin": "20002",
                    "nickname": "OAuth User",
                    "enterpriseId": "ent-1",
                },
            }
        )

    def stop(self):
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(timeout=5)


class OAuthTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOAuthServer()
        self.fake.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.state = runtime.configure(
            "qwenpaw-connect-workbuddy", {}, Path(self.tmp.name)
        )
        self.old_base = oauth.oauth_billing_base
        oauth.oauth_billing_base = lambda region, explicit="": f"http://127.0.0.1:{self.fake.port}"

    def tearDown(self):
        oauth.oauth_billing_base = self.old_base
        self.fake.stop()
        self.tmp.cleanup()

    def test_start_poll_and_save_vault(self):
        started = asyncio.run(oauth.start_login("cn"))
        self.assertIn("login_id", started)
        self.assertIn("login.example", started["verification_uri"])
        login_id = started["login_id"]

        first = asyncio.run(oauth.poll_login(login_id))
        self.assertFalse(first.get("done"))
        second = asyncio.run(oauth.poll_login(login_id))
        self.assertTrue(second.get("done"))
        account = second["account"]
        self.assertEqual(account.access_token, "oauth-access")
        self.assertEqual(account.uid, "u-oauth")
        self.assertEqual(account.enterprise_id, "ent-1")
        self.assertEqual(account.domain, "www.workbuddy.cn")
        vault_files = list((Path(self.tmp.name) / "vault" / "cn").glob("*.json"))
        self.assertEqual(len(vault_files), 1)

    def test_text_helpers(self):
        text = asyncio.run(oauth.login_start_text("cn"))
        self.assertIn("login-status", text)
        login_id = text.split("（")[1].split("）")[0]
        status = asyncio.run(oauth.login_status_text(login_id))
        self.assertIn("尚未完成", status)


if __name__ == "__main__":
    unittest.main()
