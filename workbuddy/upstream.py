# -*- coding: utf-8 -*-
"""Async WorkBuddy upstream client: catalog, chat stream, credits, refresh."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx

from .catalog import merge_model_rosters, select_cli_models
from .constants import (
    APP_CHANNEL_UA,
    BILLING_ENTERPRISE_PATH,
    BILLING_RESOURCE_PATH,
    CATALOG_CLI_UA,
    CHAT_PATH,
    CONFIG_PATH,
    LEGACY_MODELS_PATH,
    PRODUCT_UA,
)
from .models import (
    UpstreamError,
    WorkBuddyCatalogRead,
    WorkBuddyCreditPackage,
    WorkBuddyCredential,
    WorkBuddyCredits,
    region_of,
)
from .wire import (
    billing_base,
    billing_headers,
    catalog_headers,
    chat_base,
    chat_headers,
    resolve_cn_gateway,
)

DEFAULT_TIMEOUT = httpx.Timeout(20.0, connect=15.0)
CHAT_TIMEOUT = httpx.Timeout(None, connect=20.0, read=600.0, write=120.0, pool=20.0)
ERROR_BODY_LIMIT = 8192

HARD_CREDIT_MARKERS = (
    "insufficient credit",
    "no credit",
    "credit exhausted",
    "credits exhausted",
    "out of credit",
    "quota exceeded",
    "quota exhaust",
    "payment required",
    "credit not enough",
    "not enough credit",
    "credits not enough",
    "积分不足",
    "额度不足",
    "余额不足",
    "积分用完",
    "额度用尽",
    "没有积分",
)
SESSION_DEAD_MARKERS = ("Offline user session not found", "12153")


def _parse_json(text: str) -> Optional[Any]:
    try:
        return json.loads(text)
    except Exception:
        return None


def _business_code(parsed: Any, text: str) -> Optional[int]:
    def as_code(value: Any) -> Optional[int]:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.strip().isdigit() and 4 <= len(value.strip()) <= 6:
            return int(value.strip())
        return None

    if isinstance(parsed, dict):
        direct = as_code(parsed.get("code"))
        if direct is not None:
            return direct
        error = parsed.get("error")
        if isinstance(error, dict):
            data = error.get("data")
            if isinstance(data, dict):
                nested = as_code(data.get("code"))
                if nested is not None:
                    return nested
            nested = as_code(error.get("code"))
            if nested is not None:
                return nested
    import re

    match = re.search(r'"code"\s*:\s*"?(\d{4,6})(?!\d)', text)
    return int(match.group(1)) if match else None


def _localized(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("zh", "zh-CN", "en", "en-US"):
            item = value.get(key)
            if isinstance(item, str) and item:
                return item
        for item in value.values():
            if isinstance(item, str) and item:
                return item
    return ""


def parse_error_detail(body: str) -> Dict[str, Any]:
    parsed = _parse_json(body)
    detail: Dict[str, Any] = {"code": _business_code(parsed, body)}
    if isinstance(parsed, dict):
        if isinstance(parsed.get("requestId"), str):
            detail["request_id"] = parsed["requestId"]
        msg = parsed.get("msg")
        if isinstance(msg, str) and msg:
            detail["msg"] = msg
        display_msg = _localized(parsed.get("displayMsg"))
        if display_msg:
            detail["display_msg"] = display_msg
        tips = _localized(parsed.get("displayTips"))
        if tips:
            detail["tips"] = tips
        error = parsed.get("error")
        if isinstance(error, dict):
            nested_msg = error.get("message")
            if isinstance(nested_msg, str) and nested_msg and "msg" not in detail:
                detail["msg"] = nested_msg
            data = error.get("data")
            if isinstance(data, dict):
                nested_msg = data.get("msg")
                if isinstance(nested_msg, str) and nested_msg and "msg" not in detail:
                    detail["msg"] = nested_msg
    return detail


def classify_upstream_error(status: int, body: str) -> str:
    parsed = _parse_json(body)
    code = _business_code(parsed, body)
    lower = body.lower()
    if status == 402:
        return "hard_credit"
    if any(marker in lower for marker in HARD_CREDIT_MARKERS) or code == 14018:
        return "hard_credit"
    if any(marker in body for marker in SESSION_DEAD_MARKERS) or code == 12153:
        return "session_dead"
    if code == 11128:
        return "channel_reject"
    if code == 11115 or "prompt is too long" in lower or "context length" in lower and "exceed" in lower:
        return "context_too_long"
    if code == 11129 or code == 11133:
        return "client"
    if code == 11140:
        if "限制使用" in body or "异常行为" in body or "restricted" in lower:
            return "account_restricted"
        return "policy_reject"
    if code == 14003 or ("负载较高" in body) or ("too busy" in lower):
        return "model_busy"
    if code == 11102 or "model not found" in lower or "模型不存在" in body:
        return "model_not_found"
    if code in (6020, 6021, 6022):
        return "model_queue"
    if status == 429:
        return "soft_rate"
    if status == 404:
        return "not_found"
    if status in (401, 403):
        if "html" in lower or "<html" in lower:
            return "gateway_auth"
        return "session_dead"
    if status >= 500:
        return "server"
    if status >= 400:
        return "client"
    return "server"


def _error_message(status: int, kind: str, body: str) -> str:
    detail = parse_error_detail(body)
    lead = (
        detail.get("display_msg")
        or detail.get("tips")
        or detail.get("msg")
        or body.strip()[:300]
        or f"HTTP {status}"
    )
    meta: List[str] = []
    if detail.get("code") is not None:
        meta.append(f"code {detail['code']}")
    if detail.get("request_id"):
        meta.append(f"requestId {detail['request_id']}")
    prefix = {
        "hard_credit": "WorkBuddy 积分不足",
        "session_dead": "WorkBuddy 登录已失效",
        "account_restricted": "WorkBuddy 账号被上游限制",
        "policy_reject": "WorkBuddy 服务端策略拒绝",
        "context_too_long": "WorkBuddy 上下文过长",
        "model_busy": "WorkBuddy 模型繁忙",
        "model_queue": "WorkBuddy 模型排队",
        "model_not_found": "WorkBuddy 模型不存在",
        "channel_reject": "WorkBuddy 网关渠道校验拒绝",
        "gateway_auth": "WorkBuddy 网关边缘鉴权失败",
        "soft_rate": "WorkBuddy 请求频率受限",
    }.get(kind, "WorkBuddy 上游失败")
    stamp = f"（{'，'.join(meta)}）" if meta else ""
    return f"{prefix}{stamp}: {lead}"


def upstream_error_from_response(status: int, body: str) -> UpstreamError:
    body = (body or "")[:ERROR_BODY_LIMIT]
    kind = classify_upstream_error(status, body)
    detail = parse_error_detail(body)
    return UpstreamError(
        status=status,
        kind=kind,
        message=_error_message(status, kind, body),
        raw_body=body,
        code=detail.get("code"),
        request_id=detail.get("request_id"),
    )


class ChatStream:
    """Owns one streaming httpx response."""

    def __init__(self, client: httpx.AsyncClient, response: httpx.Response):
        self._client = client
        self._response = response

    async def aiter_raw(self):
        async for chunk in self._response.aiter_raw():
            if chunk:
                yield chunk

    async def aclose(self) -> None:
        try:
            await self._response.aclose()
        finally:
            await self._client.aclose()


@dataclass
class _CreditsResponse:
    total: float
    packages: List[WorkBuddyCreditPackage]
    expiring_soon: float = 0.0
    nearest_expiry_ms: Optional[int] = None


class WorkBuddyClient:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or {}
        raw_cn = (
            os.environ.get("WORKBUDDY_CN_BASE")
            or self.config.get("cn_base")
            or ""
        )
        self.cn_base = resolve_cn_gateway(raw_cn) if raw_cn else "https://copilot.tencent.com"
        profile = self.config.get("wire_profile")
        self.profile = "conservative" if profile == "conservative" else "balanced"
        private = self.config.get("private_data")
        if isinstance(private, bool):
            self.private_data = "false" if private else "true"
        else:
            env_pd = (os.environ.get("DSH_WORKBUDDY_PRIVATE_DATA") or "").strip().lower()
            if env_pd in ("on", "1", "true"):
                self.private_data = "true"
            elif env_pd in ("off", "0", "false"):
                self.private_data = "false"
            else:
                self.private_data = "true"

    # ------------------------------------------------------------------
    # Catalog
    # ------------------------------------------------------------------
    async def _read_catalog(
        self,
        credential: WorkBuddyCredential,
        path: str,
        user_agent: str,
        *,
        timeout: float,
        keep_ids: Sequence[str] = (),
    ) -> List[Any]:
        global_region = region_of(credential.domain) == "global"
        base = chat_base(credential, self.cn_base)
        url = f"{base}{path}"
        headers = catalog_headers(credential, user_agent, global_region)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url, headers=headers)
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        parsed = _parse_json(text)
        if not isinstance(parsed, dict):
            raise UpstreamError(response.status_code, "server", "WorkBuddy 目录返回了无法解析的响应")
        code = parsed.get("code")
        if code not in (0, None):
            raise upstream_error_from_response(200, text)
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        models = select_cli_models(data.get("models"), data.get("agents"), list(keep_ids))
        return models

    async def fetch_catalog(
        self,
        credential: WorkBuddyCredential,
        timeout: float = 20.0,
        keep_ids: Sequence[str] = (),
    ) -> WorkBuddyCatalogRead:
        if region_of(credential.domain) == "global":
            try:
                cli_models = await self._read_catalog(
                    credential, CONFIG_PATH, CATALOG_CLI_UA, timeout=timeout, keep_ids=keep_ids
                )
            except Exception as cli_error:
                try:
                    app_models = await self._read_catalog(
                        credential, CONFIG_PATH, APP_CHANNEL_UA, timeout=timeout, keep_ids=keep_ids
                    )
                except Exception:
                    raise cli_error
                return WorkBuddyCatalogRead(app_models, degraded="global cli catalog failed; using app document")
            try:
                app_models = await self._read_catalog(
                    credential, CONFIG_PATH, APP_CHANNEL_UA, timeout=timeout, keep_ids=keep_ids
                )
            except Exception:
                return WorkBuddyCatalogRead(cli_models, degraded="global app catalog failed; using cli document")
            return WorkBuddyCatalogRead(merge_model_rosters(cli_models, app_models))
        try:
            models = await self._read_catalog(
                credential, CONFIG_PATH, PRODUCT_UA, timeout=timeout, keep_ids=keep_ids
            )
            return WorkBuddyCatalogRead(models)
        except Exception as primary_error:
            try:
                models = await self._read_catalog(
                    credential, LEGACY_MODELS_PATH, PRODUCT_UA, timeout=timeout, keep_ids=keep_ids
                )
            except Exception:
                raise primary_error
            return WorkBuddyCatalogRead(models, degraded="CN /v3/config failed; using legacy catalog")

    # ------------------------------------------------------------------
    # Chat
    # ------------------------------------------------------------------
    def build_chat_request(
        self,
        credential: WorkBuddyCredential,
        body: Dict[str, Any],
        *,
        device_salt: str = "",
        stable_id: Optional[str] = None,
    ) -> Tuple[str, Dict[str, str]]:
        url = f"{chat_base(credential, self.cn_base)}{CHAT_PATH}"
        headers = chat_headers(
            credential,
            device_salt=device_salt,
            stable_id=stable_id,
            profile=self.profile,
            private_data=self.private_data,
        )
        headers["Authorization"] = f"Bearer {credential.access_token}"
        return url, headers

    async def chat_stream(
        self,
        credential: WorkBuddyCredential,
        body: Dict[str, Any],
        *,
        device_salt: str = "",
        stable_id: Optional[str] = None,
        timeout: float = 600.0,
    ) -> ChatStream:
        url, headers = self.build_chat_request(
            credential, body, device_salt=device_salt, stable_id=stable_id
        )
        client = httpx.AsyncClient(timeout=CHAT_TIMEOUT)
        request = client.build_request(
            "POST",
            url,
            headers=headers,
            content=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        )
        try:
            response = await client.send(request, stream=True)
        except Exception:
            await client.aclose()
            raise
        if response.status_code >= 400:
            body_bytes = await response.aread()
            await response.aclose()
            await client.aclose()
            raise upstream_error_from_response(
                response.status_code, body_bytes.decode("utf-8", errors="replace")
            )
        return ChatStream(client, response)

    # ------------------------------------------------------------------
    # Credits
    # ------------------------------------------------------------------
    async def fetch_credits(
        self,
        credential: WorkBuddyCredential,
        *,
        device_salt: str = "",
        timeout: float = 20.0,
    ) -> WorkBuddyCredits:
        base = billing_base(credential, self.cn_base)
        headers = billing_headers(
            credential, device_salt=device_salt, profile=self.profile
        )
        if credential.enterprise_id:
            credits = await self._fetch_enterprise_credits(credential, base, headers, timeout)
            if credits is not None:
                return credits
            raise UpstreamError(200, "server", "WorkBuddy 企业积分响应中没有可读余额")
        return await self._fetch_personal_credits(credential, base, headers, timeout)

    async def _fetch_enterprise_credits(
        self,
        credential: WorkBuddyCredential,
        base: str,
        headers: Dict[str, str],
        timeout: float,
    ) -> Optional[WorkBuddyCredits]:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(f"{base}{BILLING_ENTERPRISE_PATH}", headers=headers, json={})
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        parsed = _parse_json(text)
        if not isinstance(parsed, dict) or parsed.get("code") not in (0, None):
            raise upstream_error_from_response(200, text)
        wrapper = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        inner = wrapper.get("Data") if isinstance(wrapper.get("Data"), dict) else wrapper
        limit = inner.get("limitNum")
        used = inner.get("credit")
        if not isinstance(limit, (int, float)) or not isinstance(used, (int, float)):
            return None
        remain = max(0.0, float(limit) - float(used))
        return WorkBuddyCredits(
            total=remain,
            packages=[
                WorkBuddyCreditPackage(
                    package_name="企业积分",
                    remain=remain,
                    size=float(limit),
                    monthly=True,
                )
            ],
            enterprise=True,
        )

    async def _fetch_personal_credits(
        self,
        credential: WorkBuddyCredential,
        base: str,
        headers: Dict[str, str],
        timeout: float,
    ) -> WorkBuddyCredits:
        now = datetime.now()
        payload = {
            "PageNumber": 1,
            "PageSize": 100,
            "ProductCode": "p_tcaca",
            "Status": [0, 3],
            "PackageEndTimeRangeBegin": now.strftime("%Y-%m-%d %H:%M:%S"),
            "PackageEndTimeRangeEnd": (now + timedelta(days=365 * 101)).strftime("%Y-%m-%d %H:%M:%S"),
        }
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{base}{BILLING_RESOURCE_PATH}", headers=headers, json=payload
            )
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        parsed = _parse_json(text)
        if not isinstance(parsed, dict) or parsed.get("code") not in (0, None):
            raise upstream_error_from_response(200, text)
        wrapper = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        response_obj = wrapper.get("Response") if isinstance(wrapper.get("Response"), dict) else {}
        inner = response_obj.get("Data") if isinstance(response_obj.get("Data"), dict) else {}
        rows = inner.get("Accounts") if isinstance(inner.get("Accounts"), list) else []

        def precise(account: Dict[str, Any], key: str) -> float:
            raw = account.get(f"{key}Precise")
            if isinstance(raw, str) and raw:
                try:
                    return float(raw)
                except ValueError:
                    pass
            value = account.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                return float(value)
            return 0.0

        def parse_date(value: Any) -> Optional[int]:
            if isinstance(value, (int, float)) and value > 1_000_000_000_000:
                return int(value)
            if isinstance(value, str) and value:
                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                    try:
                        return int(datetime.strptime(value, fmt).timestamp() * 1000)
                    except ValueError:
                        continue
            return None

        now_ms = int(time.time() * 1000)
        total = 0.0
        packages: List[WorkBuddyCreditPackage] = []
        nearest_expiry: Optional[int] = None
        expiring_soon = 0.0
        for row in rows:
            if not isinstance(row, dict):
                continue
            monthly = row.get("CapacityType") == 4
            has_cycle = "CycleCapacityRemain" in row or "CycleCapacityRemainPrecise" in row
            remain = precise(row, "CycleCapacityRemain") if has_cycle else precise(row, "CapacityRemain")
            remain = max(0.0, remain)
            size = precise(row, "CycleCapacitySize") or precise(row, "CapacitySize")
            cycle_end = parse_date(row.get("CycleEndTime"))
            expires = None if monthly else (parse_date(row.get("ExpiredTime")) or cycle_end)
            refresh_at = cycle_end + 1000 if monthly and cycle_end else None
            if remain <= 0:
                continue
            if not monthly and expires is not None and expires <= now_ms:
                continue
            total += remain
            if not monthly and expires is not None:
                if nearest_expiry is None or expires < nearest_expiry:
                    nearest_expiry = expires
                if expires <= now_ms + 3 * 24 * 3600 * 1000:
                    expiring_soon += remain
            packages.append(
                WorkBuddyCreditPackage(
                    package_name=str(row.get("PackageName") or row.get("PackageCode") or "积分包"),
                    remain=remain,
                    size=size,
                    monthly=monthly,
                    refresh_at_ms=refresh_at,
                    expires_at_ms=expires,
                )
            )
        return WorkBuddyCredits(
            total=total,
            packages=packages,
            expiring_soon=expiring_soon,
            nearest_expiry_ms=nearest_expiry,
        )


    # ------------------------------------------------------------------
    # Media models / image / video
    # ------------------------------------------------------------------
    async def fetch_media_models(
        self,
        credential: WorkBuddyCredential,
        *,
        timeout: float = 20.0,
    ) -> List[Any]:
        from .catalog import parse_media_models
        from .constants import APP_CHANNEL_UA, GLOBAL_BASE, MEDIA_TAGS

        global_region = region_of(credential.domain) == "global"
        user_agent = APP_CHANNEL_UA if global_region else PRODUCT_UA
        paths = [CONFIG_PATH] if global_region else [CONFIG_PATH, LEGACY_MODELS_PATH]
        last_error: Optional[Exception] = None
        for path in paths:
            headers = catalog_headers(credential, user_agent, False)
            headers["Origin"] = ("https://www.workbuddy.ai" if global_region else "https://www.codebuddy.cn")
            headers["Referer"] = headers["Origin"] + "/"
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(f"{chat_base(credential, self.cn_base)}{path}", headers=headers)
            text = response.text[:ERROR_BODY_LIMIT]
            if response.status_code >= 400:
                last_error = upstream_error_from_response(response.status_code, text)
                continue
            parsed = _parse_json(text)
            if not isinstance(parsed, dict) or parsed.get("code") not in (0, None):
                last_error = upstream_error_from_response(200, text)
                continue
            data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
            models = parse_media_models(data.get("models"))
            return [model for model in models if set(model.tags).intersection(MEDIA_TAGS)]
        if last_error is not None:
            raise last_error
        return []

    def _image_body(self, model: str, prompt: str, size: str) -> Dict[str, Any]:
        body: Dict[str, Any] = {"model": model, "prompt": prompt, "size": size}
        if model.startswith("hunyuan-"):
            body["n"] = 1
            return body
        if model.startswith("gemini-"):
            return body
        body["response_format"] = "b64_json"
        return body

    @staticmethod
    def _parse_image_response(payload: Any) -> Any:
        from .models import WorkBuddyImageOutcome, UpstreamError

        if not isinstance(payload, dict):
            raise UpstreamError(200, "server", "workbuddy image: upstream returned non-object JSON")
        code = payload.get("code")
        if isinstance(code, int) and code != 0:
            msg = payload.get("msg") or "unknown error"
            raise UpstreamError(200, "server", f"workbuddy image: 上游拒绝（code {code}）: {msg}")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        items = data.get("data") if isinstance(data.get("data"), list) else []
        first = items[0] if items and isinstance(items[0], dict) else {}
        url = first.get("url") if isinstance(first.get("url"), str) else None
        b64 = first.get("b64_json") if isinstance(first.get("b64_json"), str) else None
        if not url and not b64:
            raise UpstreamError(200, "server", "workbuddy image: 上游返回成功但没有 url 或 b64_json")
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        credit = usage.get("credit") if isinstance(usage.get("credit"), (int, float)) else None
        created = data.get("created") if isinstance(data.get("created"), int) else None
        return WorkBuddyImageOutcome(url=url, b64=b64, credit=float(credit) if credit is not None else None, created=created)

    async def generate_image(
        self,
        credential: WorkBuddyCredential,
        *,
        model: str,
        prompt: str,
        size: str,
        device_salt: str = "",
        timeout: float = 180.0,
    ) -> Any:
        from .constants import IMAGE_GENERATIONS_PATH
        from .wire import image_headers

        headers = image_headers(credential, device_salt=device_salt, profile=self.profile, private_data=self.private_data)
        body = self._image_body(model, prompt, size)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{chat_base(credential, self.cn_base)}{IMAGE_GENERATIONS_PATH}",
                headers=headers,
                json=body,
            )
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        payload = _parse_json(text)
        if payload is None:
            raise UpstreamError(response.status_code, "server", "workbuddy image: 上游返回的不是 JSON")
        return self._parse_image_response(payload)

    async def edit_image(
        self,
        credential: WorkBuddyCredential,
        *,
        model: str,
        prompt: str,
        size: str,
        images: Sequence[str],
        device_salt: str = "",
        timeout: float = 180.0,
    ) -> Any:
        from .constants import IMAGE_EDITS_PATH
        from .wire import image_headers

        if not images:
            raise ValueError("workbuddy image: edit requires at least one input image")
        headers = image_headers(credential, device_salt=device_salt, profile=self.profile, private_data=self.private_data)
        body = self._image_body(model, prompt, size)
        body["image"] = list(images)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{chat_base(credential, self.cn_base)}{IMAGE_EDITS_PATH}",
                headers=headers,
                json=body,
            )
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        payload = _parse_json(text)
        if payload is None:
            raise UpstreamError(response.status_code, "server", "workbuddy image: 上游返回的不是 JSON")
        return self._parse_image_response(payload)

    async def submit_video(
        self,
        credential: WorkBuddyCredential,
        *,
        body: Dict[str, Any],
        device_salt: str = "",
        timeout: float = 600.0,
    ) -> str:
        from .constants import VIDEO_GENERATIONS_PATH
        from .wire import image_headers

        headers = image_headers(credential, device_salt=device_salt, profile=self.profile, private_data=self.private_data)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{chat_base(credential, self.cn_base)}{VIDEO_GENERATIONS_PATH}",
                headers=headers,
                json=body,
            )
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        payload = _parse_json(text)
        if not isinstance(payload, dict):
            raise UpstreamError(response.status_code, "server", "workbuddy video: 上游返回的不是 JSON")
        code = payload.get("code")
        if isinstance(code, int) and code != 0:
            raise UpstreamError(200, "server", f"workbuddy video: 提交失败（code {code}）: {payload.get('msg') or 'unknown'}")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        task_id = data.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise UpstreamError(200, "server", "workbuddy video: 上游没有返回 task id")
        return task_id

    async def poll_video_task(
        self,
        credential: WorkBuddyCredential,
        task_id: str,
        *,
        device_salt: str = "",
        poll_interval: float = 5.0,
        timeout: float = 540.0,
    ) -> Dict[str, Any]:
        import asyncio
        from .constants import VIDEO_TASKS_PATH
        from .wire import image_headers

        headers = image_headers(credential, device_salt=device_salt, profile=self.profile, private_data=self.private_data)
        started = time.time()
        transient_failures = 0
        while True:
            if time.time() - started > timeout:
                raise UpstreamError(200, "server", f"workbuddy video: 轮询超过 {int(timeout)} 秒仍未完成（task {task_id}）")
            try:
                async with httpx.AsyncClient(timeout=30.0) as client:
                    response = await client.post(
                        f"{chat_base(credential, self.cn_base)}{VIDEO_TASKS_PATH}",
                        headers=headers,
                        json={"task_id": task_id},
                    )
                text = response.text[:ERROR_BODY_LIMIT]
                if response.status_code >= 400:
                    raise upstream_error_from_response(response.status_code, text)
                payload = _parse_json(text)
                if not isinstance(payload, dict):
                    raise UpstreamError(response.status_code, "server", f"workbuddy video: 轮询响应不是 JSON（task {task_id}）")
                code = payload.get("code")
                if isinstance(code, int) and code != 0:
                    raise UpstreamError(200, "server", f"workbuddy video: 轮询失败（code {code}）: {payload.get('msg') or 'unknown'}")
            except UpstreamError as exc:
                if exc.kind == "server" and transient_failures < 3:
                    await asyncio.sleep([1, 2, 4][transient_failures])
                    transient_failures += 1
                    continue
                raise
            except Exception as exc:
                if transient_failures < 3:
                    await asyncio.sleep([1, 2, 4][transient_failures])
                    transient_failures += 1
                    continue
                raise UpstreamError(200, "server", f"workbuddy video: 轮询请求失败（task {task_id}）: {exc}") from exc
            data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            status = str(data.get("status") or "unknown")
            if status == "completed":
                items = data.get("data") if isinstance(data.get("data"), list) else []
                videos = [item["url"] for item in items if isinstance(item, dict) and isinstance(item.get("url"), str)]
                if not videos:
                    raise UpstreamError(200, "server", f"workbuddy video: 任务完成但没有视频 URL（task {task_id}）")
                usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
                credit = usage.get("credit") if isinstance(usage.get("credit"), (int, float)) else None
                return {"videos": videos, "credit": float(credit) if credit is not None else None}
            if status == "failed":
                extra = {k: v for k, v in data.items() if k not in ("status", "data", "usage") and v not in (None, "")}
                detail = json.dumps(extra, ensure_ascii=False)[:400] if extra else ""
                raise UpstreamError(200, "server", f"workbuddy video: 生视频任务失败（task {task_id}）" + (f" {detail}" if detail else ""))
            await asyncio.sleep(poll_interval)

    async def download_file(self, url: str, dest_path: Path, *, timeout: float = 120.0) -> Path:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
            response = await client.get(url)
        if response.status_code >= 400:
            raise UpstreamError(response.status_code, "server", f"workbuddy: 下载失败 HTTP {response.status_code}")
        dest_path = Path(dest_path)
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(response.content)
        return dest_path

    # ------------------------------------------------------------------
    # Web search
    # ------------------------------------------------------------------
    async def web_search(
        self,
        credential: WorkBuddyCredential,
        query: str,
        *,
        max_results: int = 5,
        timeout: float = 30.0,
    ) -> List[Dict[str, str]]:
        from .constants import SEARCH_PATH

        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {credential.access_token}",
            "Accept": "application/json",
        }
        body: Dict[str, Any] = {"query": query}
        if max_results and max_results > 0:
            body["max_results"] = int(max_results)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{chat_base(credential, self.cn_base)}{SEARCH_PATH}",
                headers=headers,
                json=body,
            )
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        payload = _parse_json(text)
        if not isinstance(payload, dict):
            raise UpstreamError(response.status_code, "server", "workbuddy search returned non-JSON response")
        code = payload.get("code")
        if isinstance(code, int) and code != 0:
            raise UpstreamError(200, "server", f"WorkBuddy search failed (code {code}): {payload.get('msg') or ''}")
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        raw = data.get("results") if isinstance(data, dict) else None
        if not isinstance(raw, list):
            raise UpstreamError(200, "server", "WorkBuddy search returned no results array")
        results: List[Dict[str, str]] = []
        seen = set()
        for item in raw:
            if not isinstance(item, dict):
                continue
            url = item.get("url") if isinstance(item.get("url"), str) else ""
            url = url.strip()
            if not url.startswith(("http://", "https://")) or url in seen:
                continue
            seen.add(url)
            entry: Dict[str, str] = {"url": url}
            for key in ("title", "snippet", "date"):
                value = item.get(key)
                if isinstance(value, str) and value.strip():
                    entry[key] = value.strip()
            results.append(entry)
            if max_results and len(results) >= max_results:
                break
        return results

    # ------------------------------------------------------------------
    # Check-in / benefits
    # ------------------------------------------------------------------
    async def _billing_post(
        self,
        credential: WorkBuddyCredential,
        path: str,
        *,
        device_salt: str = "",
        timeout: float = 20.0,
    ) -> Dict[str, Any]:
        base = billing_base(credential, self.cn_base)
        headers = billing_headers(credential, device_salt=device_salt, profile=self.profile)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(f"{base}{path}", headers=headers, json={})
        text = response.text[:ERROR_BODY_LIMIT]
        if response.status_code >= 400:
            raise upstream_error_from_response(response.status_code, text)
        payload = _parse_json(text)
        if not isinstance(payload, dict):
            raise UpstreamError(response.status_code, "server", "WorkBuddy billing returned non-JSON response")
        code = payload.get("code")
        if isinstance(code, int) and code != 0:
            raise UpstreamError(200, "server", f"WorkBuddy billing failed (code {code}): {payload.get('msg') or ''}")
        return payload.get("data") if isinstance(payload.get("data"), dict) else {}

    @staticmethod
    def _num(data: Dict[str, Any], key: str) -> float:
        value = data.get(key)
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    async def fetch_checkin_status(
        self, credential: WorkBuddyCredential, *, device_salt: str = ""
    ) -> Any:
        from .models import WorkBuddyCheckinStatus

        data = await self._billing_post(
            credential, "/v2/billing/meter/checkin-activity-status", device_salt=device_salt
        )
        return WorkBuddyCheckinStatus(
            active=data.get("active") is True,
            today_checked_in=data.get("today_checked_in") is True,
            streak_days=int(self._num(data, "streak_days")),
            daily_credit=self._num(data, "daily_credit"),
            today_credit=self._num(data, "today_credit"),
            is_streak_day=data.get("is_streak_day") is True,
            next_streak_day=int(self._num(data, "next_streak_day")),
            streak_bonus_days=int(self._num(data, "streak_bonus_days")),
            streak_bonus_credit=self._num(data, "streak_bonus_credit"),
            claim_button_text=str(data.get("claim_button_text") or ""),
        )

    async def claim_daily_checkin(
        self, credential: WorkBuddyCredential, *, device_salt: str = ""
    ) -> Dict[str, Any]:
        data = await self._billing_post(
            credential, "/v2/billing/meter/daily-checkin", device_salt=device_salt
        )
        return {
            "credit": self._num(data, "credit"),
            "streak_days": int(self._num(data, "streak_days")),
            "is_streak_day": data.get("is_streak_day") is True,
        }

    async def fetch_benefits(
        self, credential: WorkBuddyCredential, *, device_salt: str = ""
    ) -> List[Any]:
        from .models import WorkBuddyBenefit

        result: List[WorkBuddyBenefit] = []
        for kind, path in (
            ("compensation", "/billing/meter/compensation-status"),
            ("gift", "/billing/meter/check-gift-claimed"),
        ):
            try:
                data = await self._billing_post(credential, path, device_salt=device_salt)
            except Exception:
                continue
            result.append(
                WorkBuddyBenefit(
                    kind=kind,
                    active=data.get("active") is True,
                    claimed=data.get("claimed") is True,
                    credit_num=self._num(data, "credit_num"),
                    ends_at=data.get("end_time") if isinstance(data.get("end_time"), str) else None,
                    starts_at=data.get("start_time") if isinstance(data.get("start_time"), str) else None,
                    claimed_at=data.get("claimed_at") if isinstance(data.get("claimed_at"), str) else None,
                )
            )
        return result

    async def claim_benefit(
        self, credential: WorkBuddyCredential, kind: str, *, device_salt: str = ""
    ) -> None:
        paths = {
            "compensation": "/billing/meter/claim-compensation",
            "gift": "/billing/meter/claim-gift",
        }
        if kind not in paths:
            raise ValueError(f"unknown benefit kind: {kind}")
        await self._billing_post(credential, paths[kind], device_salt=device_salt)


    async def fetch_model_busy(
        self,
        credential: WorkBuddyCredential,
        model_ids: Sequence[str],
        *,
        timeout: float = 10.0,
    ) -> Dict[str, str]:
        """Read-only model load probe (CN gateway only; global answers 404)."""
        from .constants import CLIENT_UA

        unique = [model_id for model_id in dict.fromkeys(model_ids) if model_id]
        levels: Dict[str, str] = {}
        if not unique:
            return levels
        base = chat_base(credential, self.cn_base)
        origin = "https://www.codebuddy.cn" if region_of(credential.domain) == "cn" else base
        headers = {
            "Authorization": f"Bearer {credential.access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": origin,
            "Referer": origin + "/",
            "User-Agent": CLIENT_UA,
        }
        allowed = {"idle", "normal", "busy", "congested", "unavailable", "unknown"}
        for start in range(0, len(unique), 50):
            batch = unique[start : start + 50]
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    f"{base}/v2/chat/busy", headers=headers, json={"models": batch}
                )
            text = response.text[:ERROR_BODY_LIMIT]
            if response.status_code >= 400:
                raise upstream_error_from_response(response.status_code, text)
            parsed = _parse_json(text)
            if not isinstance(parsed, dict) or parsed.get("code") not in (0, None):
                raise upstream_error_from_response(200, text)
            entries = parsed.get("data")
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, dict):
                        continue
                    model_id = entry.get("model") if isinstance(entry.get("model"), str) else ""
                    if not model_id:
                        continue
                    level = entry.get("busy_level")
                    levels[model_id] = level if isinstance(level, str) and level in allowed else "unknown"
        return levels


def resolve_catalog_config(config: Optional[Dict[str, Any]]) -> WorkBuddyClient:
    return WorkBuddyClient(config)
