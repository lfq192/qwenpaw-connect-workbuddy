# -*- coding: utf-8 -*-
import asyncio
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from aiohttp import web

from workbuddy import auth, runtime, upstream
from workbuddy.provider import WorkBuddyCNProvider
from workbuddy.shim import WorkBuddyShim


class FakeUpstream:
    def __init__(self):
        self.captured = []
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
        app.router.add_get("/v3/config", self._config)
        app.router.add_post("/v2/chat/completions", self._chat)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        sockets = site._server.sockets
        self.port = sockets[0].getsockname()[1]
        self._stop = asyncio.Event()
        self._ready.set()
        await self._stop.wait()
        await runner.cleanup()

    async def _config(self, request):
        assert request.headers.get("Authorization") == "Bearer test-token"
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "models": [
                        {
                            "id": "glm-5.3",
                            "name": "GLM-5.3",
                            "maxInputTokens": 200000,
                            "maxOutputTokens": 48000,
                            "credits": "x0.79",
                            "supportsImages": True,
                            "supportsToolCall": True,
                            "reasoning": {
                                "supportedEfforts": ["low", "high", "max"],
                                "canDisableThinking": True,
                            },
                        },
                        {
                            "id": "auto",
                            "name": "Auto",
                            "maxInputTokens": 100000,
                            "maxOutputTokens": 8000,
                        },
                    ],
                    "agents": [{"name": "cli", "models": ["glm-5.3", "auto"]}],
                },
            }
        )

    async def _chat(self, request):
        body = await request.json()
        self.captured.append({"headers": dict(request.headers), "body": body})
        response = web.StreamResponse(
            status=200, headers={"Content-Type": "text/event-stream"}
        )
        await response.prepare(request)
        chunks = [
            {"choices": [{"index": 0, "delta": {"content": "hello"}, "finish_reason": ""}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        for chunk in chunks:
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response

    def stop(self):
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(timeout=5)


class ShimTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeUpstream()
        self.fake.start()
        self.old_chat_base = upstream.chat_base
        upstream.chat_base = lambda credential, cn_base="": f"http://127.0.0.1:{self.fake.port}"
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        config = {
            "accounts": [
                {
                    "access_token": "test-token",
                    "refresh_token": "",
                    "domain": "www.workbuddy.cn",
                    "uid": "u1",
                    "uin": "10001",
                    "expires_at_ms": int(time.time() * 1000) + 3600 * 1000,
                }
            ]
        }
        self.state = runtime.configure("qwenpaw-connect-workbuddy", config, self.data_dir)
        self.shim = WorkBuddyShim("qwenpaw-connect-workbuddy")
        self.shim.start()
        self.state.shim = self.shim

    def tearDown(self):
        self.shim.stop()
        upstream.chat_base = self.old_chat_base
        self.fake.stop()
        self.tmp.cleanup()

    def test_chat_stream_through_shim(self):
        url = self.shim.base_url_for("cn") + "/chat/completions"
        body = {
            "model": "glm-5.3",
            "messages": [
                {"role": "developer", "content": "You are a coding agent."},
                {"role": "user", "content": "hi"},
            ],
            "stream": True,
        }
        with httpx.Client(timeout=15) as client:
            response = client.post(url, json=body)
        self.assertEqual(response.status_code, 200)
        self.assertIn("hello", response.text)
        self.assertEqual(len(self.fake.captured), 1)
        captured = self.fake.captured[0]
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(captured["headers"]["X-User-Id"], "u1")
        self.assertEqual(captured["headers"]["User-Agent"], "CLI/2.63.2 CodeBuddy/2.63.2")
        self.assertIn("X-Conversation-ID", captured["headers"])
        self.assertTrue(captured["body"]["stream"])
        self.assertEqual(captured["body"]["messages"][0]["role"], "system")

    def test_provider_fetch_models_and_check_connection(self):
        provider = WorkBuddyCNProvider(
            id="workbuddy", name="WorkBuddy 国内版", base_url="https://copilot.tencent.com"
        )
        models = asyncio.run(provider.fetch_models(timeout=5))
        self.assertEqual([m.id for m in models], ["glm-5.3"])
        model = models[0]
        self.assertIn("x0.79", model.name)
        self.assertTrue(model.supports_tool_calling)
        self.assertTrue(model.supports_image)
        self.assertIsNotNone(model.thinking_control)
        ok, message = asyncio.run(provider.check_connection(timeout=5))
        self.assertTrue(ok)
        self.assertIn("1 个模型", message)

    def test_models_endpoint_after_catalog_sync(self):
        provider = WorkBuddyCNProvider(
            id="workbuddy", name="WorkBuddy 国内版", base_url="https://copilot.tencent.com"
        )
        asyncio.run(provider.fetch_models(timeout=5))
        with httpx.Client(timeout=10) as client:
            response = client.get(self.shim.base_url_for("cn") + "/models")
        self.assertEqual(response.status_code, 200)
        data = response.json()["data"]
        self.assertEqual([row["id"] for row in data], ["glm-5.3"])

    def test_missing_credentials_returns_401(self):
        # Remove config accounts and use an empty auth file.
        self.state.config = {"accounts": []}
        self.state.data_dir = self.data_dir / "empty"
        self.state.data_dir.mkdir()
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"WORKBUDDY_AUTH_FILE": ""}):
            with httpx.Client(timeout=15) as client:
                response = client.post(
                    self.shim.base_url_for("cn") + "/chat/completions",
                    json={"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]},
                )
        self.assertEqual(response.status_code, 401)
        self.assertIn("未找到", response.json()["error"]["message"])


if __name__ == "__main__":
    unittest.main()
