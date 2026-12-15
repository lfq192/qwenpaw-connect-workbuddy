# -*- coding: utf-8 -*-
"""Real-volume WorkBuddy model availability probe."""

from __future__ import annotations

import datetime as _dt
import json
import re
import time
from typing import Any, Dict, Optional

from .models import UpstreamError, WorkBuddyCredential
from .wire import prepare_chat_body

PROBE_SYSTEM_PROMPT = "You are a connectivity check. Reply with a single word."
DEFAULT_PROBE_INPUT_TOKENS = 25_000
PROBE_INPUT_TOKEN_CHOICES = (10_000, 20_000, 30_000, 50_000, 100_000)
FILLER_LINE = "The quick brown fox jumps over the lazy dog. "

_RESET_STAMP = (
    r"(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})"
    r"\s*UTC\s*([+-])(\d{1,2})(?::?(\d{2}))?"
)
_ZH_RESET = re.compile(r"将在?\s*" + _RESET_STAMP + r"[\s\S]*?重置", re.UNICODE)
_EN_RESET = re.compile(
    r"(?:reset|resets|refresh|refreshes)\s+(?:at|on)\s+" + _RESET_STAMP,
    re.IGNORECASE,
)


def resolve_probe_input_tokens(requested: Any) -> int:
    try:
        value = int(requested)
    except (TypeError, ValueError):
        return DEFAULT_PROBE_INPUT_TOKENS
    return value if value in PROBE_INPUT_TOKEN_CHOICES else DEFAULT_PROBE_INPUT_TOKENS


def build_probe_body(model_id: str, input_tokens: int = DEFAULT_PROBE_INPUT_TOKENS) -> Dict[str, Any]:
    tokens = resolve_probe_input_tokens(input_tokens)
    target_chars = int(tokens * 4.5) + 1
    filler = FILLER_LINE * (target_chars // len(FILLER_LINE) + 1)
    return {
        "model": model_id,
        "messages": [
            {"role": "system", "content": PROBE_SYSTEM_PROMPT},
            {"role": "user", "content": filler + "Reply with a single word."},
        ],
        "max_tokens": 1,
        "stream": True,
    }


def parse_upstream_reset_at(message: str) -> Optional[int]:
    if not isinstance(message, str) or not message:
        return None
    match = _ZH_RESET.search(message) or _EN_RESET.search(message)
    if not match:
        return None
    (
        year,
        month,
        day,
        hour,
        minute,
        second,
        sign,
        offset_hours,
        offset_minutes,
    ) = match.groups()
    try:
        offset = _dt.timedelta(
            hours=int(offset_hours),
            minutes=int(offset_minutes or 0),
        )
        if sign == "-":
            offset = -offset
        tz = _dt.timezone(offset)
        dt = _dt.datetime(
            int(year), int(month), int(day), int(hour), int(minute), int(second),
            tzinfo=tz,
        )
    except Exception:
        return None
    return int(dt.timestamp() * 1000)


def _credit_from_stream(text: str) -> Optional[float]:
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:") :].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            chunk = json.loads(payload)
        except Exception:
            continue
        if not isinstance(chunk, dict):
            continue
        usage = chunk.get("usage")
        if isinstance(usage, dict) and isinstance(usage.get("credit"), (int, float)):
            return float(usage["credit"])
    return None


def _outcome_for_kind(kind: str) -> str:
    return {
        "soft_rate": "rate-limited",
        "model_busy": "model-busy",
        "model_queue": "rate-limited",
        "hard_credit": "out-of-credit",
        "session_dead": "credential-rejected",
        "account_restricted": "policy-rejected",
        "policy_reject": "policy-rejected",
        "channel_reject": "channel-rejected",
        "model_not_found": "model-not-found",
        "context_too_long": "failed",
        "client": "failed",
        "gateway_auth": "credential-rejected",
        "server": "failed",
    }.get(kind, "failed")


async def probe_model(
    credential: WorkBuddyCredential,
    model_id: str,
    *,
    device_salt: str = "",
    input_tokens: int = DEFAULT_PROBE_INPUT_TOKENS,
) -> Dict[str, Any]:
    from .runtime import get_state

    state = get_state()
    client = state.client()
    body = build_probe_body(model_id, input_tokens)
    prepared = prepare_chat_body(body, model_id=model_id)
    started = time.monotonic()
    try:
        stream = await client.chat_stream(
            credential,
            prepared,
            device_salt=device_salt,
            stable_id=None,
            timeout=180,
        )
        chunks = []
        try:
            async for raw in stream.aiter_raw():
                chunks.append(raw)
                if sum(len(c) for c in chunks) > 256 * 1024:
                    break
        finally:
            await stream.aclose()
        elapsed_ms = int((time.monotonic() - started) * 1000)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        return {
            "outcome": "ok",
            "status": 200,
            "model_id": model_id,
            "elapsed_ms": elapsed_ms,
            "credit": _credit_from_stream(text),
            "input_tokens": resolve_probe_input_tokens(input_tokens),
        }
    except UpstreamError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        reset_at = parse_upstream_reset_at(exc.message) or parse_upstream_reset_at(exc.raw_body)
        return {
            "outcome": _outcome_for_kind(exc.kind),
            "status": exc.status,
            "model_id": model_id,
            "elapsed_ms": elapsed_ms,
            "kind": exc.kind,
            "code": exc.code,
            "message": exc.message,
            "reset_at_ms": reset_at,
            "input_tokens": resolve_probe_input_tokens(input_tokens),
        }
    except Exception as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return {
            "outcome": "unavailable",
            "status": 0,
            "model_id": model_id,
            "elapsed_ms": elapsed_ms,
            "message": str(exc),
            "input_tokens": resolve_probe_input_tokens(input_tokens),
        }


def format_probe_result(result: Dict[str, Any]) -> str:
    outcome = result.get("outcome", "failed")
    labels = {
        "ok": "可用",
        "rate-limited": "已限流",
        "model-busy": "模型繁忙",
        "out-of-credit": "积分不足",
        "credential-rejected": "凭据被拒绝",
        "policy-rejected": "账号/内容被拒",
        "channel-rejected": "渠道校验拒绝",
        "model-not-found": "模型不存在",
        "unavailable": "不可用",
        "failed": "失败",
    }
    lines = [
        f"模型: {result.get('model_id', '')}",
        f"结果: {labels.get(outcome, outcome)} (`{outcome}`)",
        f"HTTP: {result.get('status', 0)} · 耗时 {result.get('elapsed_ms', 0)} ms · 探测输入约 {result.get('input_tokens', 0)} tokens",
    ]
    if result.get("credit") is not None:
        lines.append(f"本次探测扣费: {result['credit']:g} 积分")
    if result.get("code") is not None:
        lines.append(f"业务码: {result['code']}")
    if result.get("message"):
        lines.append(f"说明: {result['message']}")
    reset_at = result.get("reset_at_ms")
    if isinstance(reset_at, (int, float)) and reset_at > 0:
        dt = _dt.datetime.fromtimestamp(reset_at / 1000)
        lines.append(f"上游给出的恢复时间: {dt.strftime('%Y-%m-%d %H:%M:%S')}（本地时区）")
    return "\n".join(lines)
