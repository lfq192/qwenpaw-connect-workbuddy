# -*- coding: utf-8 -*-
"""Local OpenAI-compatible loopback shim in front of WorkBuddy gateways.

QwenPaw's standard OpenAI provider talks to this server; the shim injects the
WorkBuddy credential, request-shaping transforms and conversation identity
headers, then forwards the raw SSE stream back unchanged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any, Dict, List, Optional

from aiohttp import web

from .auth import CredentialUnavailable, ensure_fresh_credential
from .models import UpstreamError, WorkBuddyCredential
from .runtime import get_state
from .upstream import WorkBuddyClient
from .wire import (
    force_head_in_body,
    prepare_chat_body,
    stable_conversation_id,
)

logger = logging.getLogger("qwenpaw.plugins.qwenpaw-connect-workbuddy")

SHIM_API_KEY = "qwenpaw-workbuddy-shim"
_SHARED_SECRET = SHIM_API_KEY


def _openai_error(status: int, kind: str, message: str, code: Any = None) -> web.Response:
    payload: Dict[str, Any] = {
        "error": {
            "message": message,
            "type": kind,
            "param": None,
            "code": code,
        }
    }
    return web.json_response(payload, status=status)


class WorkBuddyShim:
    """Runs the loopback aiohttp server in a dedicated daemon thread."""

    def __init__(self, plugin_id: str = "qwenpaw-connect-workbuddy"):
        self.plugin_id = plugin_id
        self.port: Optional[int] = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._ready = threading.Event()
        self._error: Optional[BaseException] = None
        self._runner: Any = None
        self._started = False

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._started and self.port:
            return
        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(
            target=self._thread_main,
            name=f"{self.plugin_id}-shim",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(10.0):
            raise RuntimeError("WorkBuddy loopback shim did not start in time")
        if self._error is not None:
            raise self._error
        if not self.port:
            raise RuntimeError("WorkBuddy loopback shim failed to bind a port")
        self._started = True

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        loop = self._loop
        event = self._stop_event
        if loop is not None and event is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        self._thread = None
        self._loop = None
        self.port = None

    def base_url_for(self, region: str) -> str:
        if not self.port:
            raise RuntimeError("WorkBuddy loopback shim is not running")
        return f"http://127.0.0.1:{self.port}/{region}/v1"

    # ------------------------------------------------------------------
    # thread / event loop
    # ------------------------------------------------------------------
    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._serve())
        except BaseException as exc:  # pragma: no cover - defensive
            self._error = exc
            self._ready.set()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _serve(self) -> None:
        app = web.Application()
        app.router.add_get("/healthz", self._handle_health)
        app.router.add_get("/{region}/v1/models", self._handle_models)
        app.router.add_post(
            "/{region}/v1/chat/completions", self._handle_chat
        )
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        server = getattr(site, "_server", None)
        sockets = getattr(server, "sockets", None) or []
        if not sockets:
            await runner.cleanup()
            raise RuntimeError("WorkBuddy shim could not determine listening port")
        self.port = int(sockets[0].getsockname()[1])
        self._runner = runner
        self._stop_event = asyncio.Event()
        self._ready.set()
        try:
            await self._stop_event.wait()
        finally:
            await runner.cleanup()
            self._runner = None

    # ------------------------------------------------------------------
    # handlers
    # ------------------------------------------------------------------
    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True})

    async def _handle_models(self, request: web.Request) -> web.Response:
        region = request.match_info.get("region", "cn")
        if region not in ("cn", "global"):
            return _openai_error(404, "not_found", "unknown WorkBuddy region")
        state = get_state()
        cached = state.catalogs.get(region)
        models = []
        if cached is not None:
            models = [{"id": model.id, "object": "model", "owned_by": "workbuddy"} for model in cached]
        return web.json_response({"object": "list", "data": models})

    async def _handle_chat(self, request: web.Request) -> web.StreamResponse:
        region = request.match_info.get("region", "cn")
        if region not in ("cn", "global"):
            return _openai_error(404, "not_found", "unknown WorkBuddy region")
        if request.content_type not in ("application/json", "application/json; charset=utf-8"):
            try:
                body = await request.json()
            except Exception:
                return _openai_error(
                    415, "invalid_request_error", "Content-Type must be application/json"
                )
        else:
            try:
                body = await request.json()
            except Exception as exc:
                return _openai_error(
                    400, "invalid_request_error", f"invalid JSON body: {exc}"
                )
        if not isinstance(body, dict):
            return _openai_error(400, "invalid_request_error", "body must be a JSON object")

        state = get_state()
        client = state.client()
        try:
            candidates = state.candidate_credentials(region)
        except CredentialUnavailable as exc:
            return _openai_error(401, "not_signed_in", str(exc))

        model_id = str(body.get("model") or "")
        prepared = prepare_chat_body(body, model_id=model_id)
        stable_id = stable_conversation_id(prepared)
        salt = state.salt()

        last_error: Optional[UpstreamError] = None
        last_generic: Optional[str] = None
        for index, raw_credential in enumerate(candidates):
            try:
                credential = await ensure_fresh_credential(
                    raw_credential,
                    state.data_dir,
                    cn_base=client.cn_base,
                )
                stream = None
                attempts: List[Dict[str, Any]] = [prepared]
                # 11128 rescue ladder: system neutral head, then all messages.
                system_forced = force_head_in_body(prepared, "system")
                if system_forced is not None:
                    attempts.append(system_forced)
                blind_forced = force_head_in_body(prepared, "all")
                if blind_forced is not None and blind_forced not in attempts:
                    attempts.append(blind_forced)
                rescue_error: Optional[UpstreamError] = None
                for attempt_index, attempt_body in enumerate(attempts):
                    try:
                        stream = await client.chat_stream(
                            credential,
                            attempt_body,
                            device_salt=salt,
                            stable_id=stable_id,
                        )
                        last_error = None
                        break
                    except UpstreamError as exc:
                        last_error = exc
                        if exc.kind != "channel_reject":
                            break
                        rescue_error = exc
                        continue
                if stream is None:
                    assert last_error is not None
                    if (
                        index == len(candidates) - 1
                        or not last_error.retryable_for_another_account()
                    ):
                        break
                    continue

                response = web.StreamResponse(
                    status=200,
                    headers={
                        "Content-Type": "text/event-stream",
                        "Cache-Control": "no-cache",
                        "Connection": "keep-alive",
                        "X-Accel-Buffering": "no",
                    },
                )
                await response.prepare(request)
                try:
                    async for chunk in stream.aiter_raw():
                        await response.write(chunk)
                    await response.write_eof()
                except (ConnectionResetError, asyncio.CancelledError):
                    pass
                except Exception as exc:  # pragma: no cover - transport race
                    logger.warning("workbuddy stream interrupted: %s", exc)
                finally:
                    await stream.aclose()
                return response
            except CredentialUnavailable as exc:
                last_generic = str(exc)
                last_error = None
                break
            except UpstreamError as exc:
                last_error = exc
                if (
                    index == len(candidates) - 1
                    or not exc.retryable_for_another_account()
                ):
                    break
                continue
            except Exception as exc:
                last_generic = f"workbuddy: {exc}"
                logger.warning("workbuddy request failed: %s", exc)
                break

        if last_error is not None:
            status = last_error.http_status_for_client()
            return _openai_error(
                status,
                last_error.kind,
                last_error.message,
                code=last_error.code,
            )
        return _openai_error(
            502,
            "upstream_error",
            last_generic or "WorkBuddy request failed",
        )
