# -*- coding: utf-8 -*-
import asyncio
import base64
import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from aiohttp import web

from workbuddy import runtime, upstream
from workbuddy.tools import (
    run_benefits,
    run_checkin,
    run_claim_benefit,
    workbuddy_draw_image,
    workbuddy_draw_video,
    workbuddy_web_search,
)

PNG_BYTES = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


class FakeFeatureServer:
    def __init__(self):
        self.calls = []
        self.port = None
        self._thread = None
        self._loop = None
        self._stop = None
        self._ready = threading.Event()
        self.video_polls = 0
        self.claim_called = False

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
        app.router.add_post("/v2/images/generations", self._image_generate)
        app.router.add_post("/v2/images/edits", self._image_edit)
        app.router.add_post("/v2/videos/generations", self._video_submit)
        app.router.add_post("/v2/videos/tasks", self._video_task)
        app.router.add_get("/video.mp4", self._video_file)
        app.router.add_post("/agenttool/v1/search", self._search)
        app.router.add_post("/v2/chat/busy", self._busy)
        app.router.add_post("/v2/chat/completions", self._chat_completions)
        app.router.add_post("/v2/billing/meter/checkin-activity-status", self._checkin_status)
        app.router.add_post("/v2/billing/meter/daily-checkin", self._checkin_claim)
        app.router.add_post("/billing/meter/compensation-status", self._benefit_compensation)
        app.router.add_post("/billing/meter/check-gift-claimed", self._benefit_gift)
        app.router.add_post("/billing/meter/claim-compensation", self._claim_compensation)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.port = site._server.sockets[0].getsockname()[1]
        self._stop = asyncio.Event()
        self._ready.set()
        await self._stop.wait()
        await runner.cleanup()

    async def _config(self, request):
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "models": [
                        {
                            "id": "hunyuan-image-alpha",
                            "name": "Hunyuan Image Alpha",
                            "tags": ["text-to-image"],
                        },
                        {
                            "id": "hunyuan-image-alpha-edit",
                            "name": "Hunyuan Image Alpha Edit",
                            "tags": ["image-to-image"],
                        },
                        {
                            "id": "minimax-video-h3",
                            "name": "MiniMax Video H3",
                            "tags": ["text-to-video", "image-to-video"],
                            "videoGeneration": {
                                "resolutions": ["720P", "1080P"],
                                "defaultResolution": "720P",
                                "defaultSeconds": 5,
                                "minSeconds": 4,
                                "maxSeconds": 10,
                                "aspectRatios": ["16:9", "9:16", "1:1"],
                                "maxReferenceImages": 3,
                                "supportsFirstFrame": True,
                                "supportsFirstLastFrame": True,
                            },
                        },
                    ],
                    "agents": [
                        {"name": "cli", "models": ["glm-5.3"]}
                    ],
                },
            }
        )

    async def _image_generate(self, request):
        body = await request.json()
        self.calls.append(("image_generate", body))
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "created": 123,
                    "data": [{"url": "https://example.test/generated.png"}],
                    "usage": {"credit": 5.71},
                },
            }
        )

    async def _image_edit(self, request):
        body = await request.json()
        self.calls.append(("image_edit", body))
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "created": 123,
                    "data": [{"b64_json": base64.b64encode(PNG_BYTES).decode()}],
                    "usage": {"credit": 5.5},
                },
            }
        )

    async def _video_submit(self, request):
        body = await request.json()
        self.calls.append(("video_submit", body))
        return web.json_response({"code": 0, "data": {"id": "task-1"}})

    async def _video_task(self, request):
        self.video_polls += 1
        if self.video_polls == 1:
            return web.json_response({"code": 0, "data": {"status": "processing"}})
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "status": "completed",
                    "data": [{"url": f"http://127.0.0.1:{self.port}/video.mp4"}],
                    "usage": {"credit": 57.0},
                },
            }
        )

    async def _video_file(self, request):
        return web.Response(body=b"fake-mp4-bytes", content_type="video/mp4")

    async def _search(self, request):
        body = await request.json()
        self.calls.append(("search", body))
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "results": [
                        {"title": "Result One", "url": "https://example.test/1", "snippet": "first", "date": "2026-12-15"},
                        {"title": "Result Two", "url": "https://example.test/2", "snippet": "second"},
                    ]
                },
            }
        )

    async def _chat_completions(self, request):
        body = await request.json()
        self.calls.append(("chat", body))
        if body.get("model") == "busy-model":
            return web.json_response(
                {
                    "code": 6004,
                    "msg": "您的使用量已超出频率限制，将在 2026-12-31 02:30:30 UTC+8 重置，您也可以切换其他模型继续使用。",
                },
                status=429,
            )
        response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(b'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n')
        await response.write(b'data: {"choices":[],"usage":{"prompt_tokens":25023,"completion_tokens":1,"credit":0.72}}\n\n')
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response

    async def _busy(self, request):
        body = await request.json()
        self.calls.append(("busy", body))
        return web.json_response(
            {
                "code": 0,
                "data": [
                    {"model": "glm-5.3", "busy_level": "idle"},
                    {"model": "deepseek-v4.1-flash", "busy_level": "congested"},
                ],
            }
        )

    async def _checkin_status(self, request):
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "active": True,
                    "today_checked_in": False,
                    "streak_days": 3,
                    "daily_credit": 5,
                    "today_credit": 5,
                },
            }
        )

    async def _checkin_claim(self, request):
        self.calls.append(("checkin_claim", await request.json()))
        return web.json_response(
            {"code": 0, "data": {"credit": 5, "streak_days": 4, "is_streak_day": False}}
        )

    async def _benefit_compensation(self, request):
        return web.json_response(
            {
                "code": 0,
                "data": {
                    "active": True,
                    "claimed": False,
                    "credit_num": 20,
                    "end_time": "2026-12-31 00:00:00",
                },
            }
        )

    async def _benefit_gift(self, request):
        return web.json_response({"code": 0, "data": {"active": False, "claimed": False}})

    async def _claim_compensation(self, request):
        self.claim_called = True
        return web.json_response({"code": 0, "data": {}})

    def stop(self):
        if self._loop and self._stop:
            self._loop.call_soon_threadsafe(self._stop.set)
        if self._thread:
            self._thread.join(timeout=5)


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.fake = FakeFeatureServer()
        self.fake.start()
        self.old_chat_base = upstream.chat_base
        self.old_billing_base = upstream.billing_base
        upstream.chat_base = lambda credential, cn_base="": f"http://127.0.0.1:{self.fake.port}"
        upstream.billing_base = lambda credential, cn_base="": f"http://127.0.0.1:{self.fake.port}"
        self.tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmp.name)
        config = {
            "video_poll_interval": 0.01,
            "video_poll_timeout": 5,
            "accounts": [
                {
                    "access_token": "test-token",
                    "domain": "www.workbuddy.cn",
                    "uid": "u1",
                    "uin": "10001",
                    "expires_at_ms": int(time.time() * 1000) + 3600 * 1000,
                }
            ],
        }
        self.state = runtime.configure("qwenpaw-connect-workbuddy", config, self.data_dir)

    def tearDown(self):
        upstream.chat_base = self.old_chat_base
        upstream.billing_base = self.old_billing_base
        self.fake.stop()
        self.tmp.cleanup()

    def test_image_generate_tool(self):
        text = asyncio.run(workbuddy_draw_image("a cat on a chair", size="1024x1024"))
        self.assertIn("hunyuan-image-alpha", text)
        self.assertIn("5.71", text)
        self.assertIn("https://example.test/generated.png", text)
        call = [c for c in self.fake.calls if c[0] == "image_generate"][0][1]
        self.assertEqual(call["model"], "hunyuan-image-alpha")
        self.assertEqual(call["prompt"], "a cat on a chair")
        self.assertEqual(call["size"], "1024x1024")

    def test_image_edit_tool_and_file_save(self):
        image_path = self.data_dir / "input.png"
        image_path.write_bytes(PNG_BYTES)
        text = asyncio.run(
            workbuddy_draw_image("make it blue", image=[str(image_path)], size="auto")
        )
        self.assertIn("hunyuan-image-alpha-edit", text)
        self.assertIn("本地路径:", text)
        call = [c for c in self.fake.calls if c[0] == "image_edit"][0][1]
        self.assertEqual(len(call["image"]), 1)
        self.assertTrue(call["image"][0].startswith("data:image/png;base64,"))
        saved = list((self.data_dir / "generated" / "images").glob("*"))
        self.assertEqual(len(saved), 1)

    def test_video_tool(self):
        text = asyncio.run(
            workbuddy_draw_video(
                "a dog running",
                seconds=5,
                resolution="720P",
                aspect_ratio="16:9",
            )
        )
        self.assertIn("minimax-video-h3", text)
        self.assertIn("task-1", text)
        self.assertIn("本地视频:", text)
        call = [c for c in self.fake.calls if c[0] == "video_submit"][0][1]
        self.assertEqual(call["model"], "minimax-video-h3")
        self.assertEqual(call["seconds"], 5)
        self.assertTrue(call["watermark"])
        extra = call["extra_parameters"]
        self.assertEqual(extra["resolution"], "720P")
        self.assertEqual(extra["aspect_ratio"], "16:9")
        self.assertTrue(extra["enable_audio"])
        saved = list((self.data_dir / "generated" / "videos").glob("*.mp4"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_bytes(), b"fake-mp4-bytes")

    def test_web_search_tool(self):
        text = asyncio.run(workbuddy_web_search("hello world", max_results=2))
        self.assertIn("Result One", text)
        self.assertIn("https://example.test/1", text)
        self.assertIn("first", text)
        call = [c for c in self.fake.calls if c[0] == "search"][0][1]
        self.assertEqual(call, {"query": "hello world", "max_results": 2})

    def test_model_probe_success_and_rate_limit(self):
        from workbuddy.auth import credential_for_region
        from workbuddy.probe import parse_upstream_reset_at, probe_model

        credential, _ = credential_for_region("cn", self.data_dir, self.state.config)
        ok = asyncio.run(probe_model(credential, "glm-5.3", device_salt=self.state.salt()))
        self.assertEqual(ok["outcome"], "ok")
        self.assertEqual(ok["credit"], 0.72)
        self.assertEqual(ok["input_tokens"], 25000)
        chat_call = [c for c in self.fake.calls if c[0] == "chat"][-1][1]
        self.assertEqual(chat_call["max_tokens"], 1)
        self.assertEqual(chat_call["messages"][0]["role"], "system")
        self.assertGreater(len(chat_call["messages"][1]["content"]), 100000)

        limited = asyncio.run(probe_model(credential, "busy-model", device_salt=self.state.salt()))
        self.assertEqual(limited["outcome"], "rate-limited")
        self.assertIsNotNone(limited["reset_at_ms"])
        self.assertEqual(
            limited["reset_at_ms"],
            int(__import__("datetime").datetime(2026, 12, 30, 18, 30, 30, tzinfo=__import__("datetime").timezone.utc).timestamp() * 1000),
        )
        self.assertEqual(
            parse_upstream_reset_at("usage will reset at 2026-12-31 02:30:30 UTC+8"),
            limited["reset_at_ms"],
        )

    def test_model_busy_probe(self):
        from workbuddy.auth import credential_for_region

        credential, _ = credential_for_region("cn", self.data_dir, self.state.config)
        client = self.state.client()
        levels = asyncio.run(
            client.fetch_model_busy(credential, ["glm-5.3", "deepseek-v4.1-flash"])
        )
        self.assertEqual(levels["glm-5.3"], "idle")
        self.assertEqual(levels["deepseek-v4.1-flash"], "congested")
        call = [c for c in self.fake.calls if c[0] == "busy"][0][1]
        self.assertEqual(call["models"], ["glm-5.3", "deepseek-v4.1-flash"])

    def test_checkin_and_benefits(self):
        text = asyncio.run(run_checkin("cn"))
        self.assertIn("签到成功", text)
        self.assertIn("5", text)
        benefits = asyncio.run(run_benefits("cn"))
        self.assertIn("待领取", benefits)
        self.assertIn("20", benefits)
        claimed = asyncio.run(run_claim_benefit("compensation", "cn"))
        self.assertIn("已领取", claimed)
        self.assertTrue(self.fake.claim_called)


if __name__ == "__main__":
    unittest.main()
