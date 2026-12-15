# -*- coding: utf-8 -*-
"""WorkBuddy OAuth/QR sign-in helper (start + poll), ported from DSH plugin."""

from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any, Dict, Optional

import httpx

from .auth import save_vault_credential
from .constants import CN_BILLING_BASE, GLOBAL_BASE
from .models import WorkBuddyCredential
from .runtime import get_state

API_PREFIX = "/v2/plugin"
OAUTH_LOGIN_TIMEOUT_SECONDS = 600

_sessions: Dict[str, Dict[str, Any]] = {}


def oauth_billing_base(region: str, explicit_base: str = "") -> str:
    if region == "global":
        return (explicit_base or "").strip().rstrip("/") or GLOBAL_BASE
    return CN_BILLING_BASE


def _first_string(data: Any, keys: tuple) -> str:
    if not isinstance(data, dict):
        return ""
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _optional_string(data: Any, keys: tuple) -> Optional[str]:
    value = _first_string(data, keys)
    return value or None


def _envelope_data(document: Any) -> Dict[str, Any]:
    if not isinstance(document, dict):
        return {}
    data = document.get("data")
    if isinstance(data, dict):
        return data
    return document


def _jwt_identity(token: str) -> Dict[str, str]:
    empty = {"sub": "", "nickname": "", "uin": "", "preferred_username": ""}
    parts = (token or "").split(".")
    if len(parts) < 2:
        return empty
    try:
        payload = parts[1] + "=" * (-len(parts[1]) % 4)
        decoded = base64.urlsafe_b64decode(payload.encode("ascii")).decode("utf-8")
        parsed = json.loads(decoded)
    except Exception:
        return empty
    if not isinstance(parsed, dict):
        return empty
    return {
        "sub": _first_string(parsed, ("sub", "Sub")),
        "nickname": _first_string(parsed, ("nickname", "NickName")),
        "uin": _first_string(parsed, ("uin", "Uin")),
        "preferred_username": _first_string(
            parsed, ("preferred_username", "preferredUsername", "PreferredUsername")
        ),
    }


def _expiry_ms(data: Dict[str, Any], absolute_keys: tuple, relative_keys: tuple) -> Optional[int]:
    for key in absolute_keys:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(value if value > 1_000_000_000_000 else value * 1000)
    for key in relative_keys:
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return int(time.time() * 1000) + int(value * 1000)
    return None


async def start_login(region: str = "cn", explicit_base: str = "") -> Dict[str, Any]:
    base = oauth_billing_base(region, explicit_base)
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                f"{base}{API_PREFIX}/auth/state?platform=workbuddy",
                headers={"Content-Type": "application/json", "Accept": "application/json"},
                json={},
            )
    except Exception as exc:
        return {"error": f"无法连接 {base} 发起登录：{exc}"}
    try:
        document = response.json()
    except Exception:
        return {"error": f"登录服务返回了非 JSON 响应（HTTP {response.status_code}）"}
    data = _envelope_data(document)
    state = _first_string(data, ("state", "State"))
    if not state:
        return {"error": f"登录服务没有下发 state（HTTP {response.status_code}）"}
    from urllib.parse import quote

    auth_url = _first_string(data, ("authUrl", "auth_url", "url", "Url")) or (
        f"{base}/login?state={quote(state, safe='')}"
    )
    login_id = "wbo_" + uuid.uuid4().hex
    _sessions[login_id] = {
        "region": region,
        "base": base,
        "state": state,
        "expires_at": time.time() + OAUTH_LOGIN_TIMEOUT_SECONDS,
        "done": False,
        "account": None,
        "error": None,
    }
    return {
        "login_id": login_id,
        "verification_uri": auth_url,
        "expires_in": OAUTH_LOGIN_TIMEOUT_SECONDS,
        "region": region,
    }


async def _collect_account(
    base: str,
    access_token: str,
    token_data: Dict[str, Any],
) -> WorkBuddyCredential:
    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    domain_hint = _first_string(token_data, ("domain", "Domain"))
    if domain_hint:
        headers["X-Domain"] = domain_hint
    profile: Dict[str, Any] = {}
    async with httpx.AsyncClient(timeout=30.0) as client:
        for path in (f"{API_PREFIX}/account", f"{API_PREFIX}/login/account"):
            try:
                response = await client.get(f"{base}{path}", headers=headers)
                document = response.json()
            except Exception:
                continue
            candidate = _envelope_data(document)
            uid = _first_string(candidate, ("uid", "Uid", "userId", "UserID"))
            if uid:
                profile = candidate
                break
    jwt = _jwt_identity(access_token)
    uid = _first_string(profile, ("uid", "Uid", "userId", "UserID")) or jwt["sub"]
    if not uid:
        raise RuntimeError(
            "无法识别这个账号：上游没有返回账号资料，登录令牌里也没有可用身份信息。"
        )
    domain = domain_hint or _first_string(profile, ("domain", "Domain"))
    nickname = (
        _optional_string(profile, ("nickname", "NickName", "ScreenName"))
        or (jwt["nickname"] or None)
        or (jwt["preferred_username"] or None)
    )
    uin = _optional_string(profile, ("uin", "Uin")) or (jwt["uin"] or None)
    enterprise_id = _optional_string(profile, ("enterpriseId", "EnterpriseId"))
    refresh_token = _first_string(token_data, ("refreshToken", "refresh_token", "RefreshToken"))
    expires_at = _expiry_ms(token_data, ("expiresAt", "expires_at"), ("expiresIn", "expires_in")) or 0
    refresh_expires = _expiry_ms(
        token_data,
        ("refreshExpiresAt", "refresh_expires_at"),
        ("refreshExpiresIn", "refresh_expires_in"),
    )
    now_ms = int(time.time() * 1000)
    return WorkBuddyCredential(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at_ms=expires_at,
        refresh_expires_at_ms=refresh_expires,
        domain=domain,
        uid=uid,
        enterprise_id=enterprise_id,
        nickname=nickname,
        uin=uin,
        source="vault",
        refreshed_at_ms=now_ms,
    )


async def poll_login(login_id: str) -> Dict[str, Any]:
    session = _sessions.get(login_id)
    if session is None:
        return {"done": True, "error": "登录会话不存在；请重新执行 /workbuddy login 启动登录。"}
    if session["done"]:
        if session.get("account") is not None:
            return {"done": True, "account": session["account"]}
        return {"done": True, "error": session.get("error") or "登录已结束"}
    if time.time() > session["expires_at"]:
        session["done"] = True
        session["error"] = "登录已超时；请重新启动登录。"
        return {"done": True, "error": session["error"]}
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.get(
                f"{session['base']}{API_PREFIX}/auth/token",
                params={"state": session["state"]},
                headers={"Accept": "application/json"},
            )
        document = response.json()
    except Exception:
        return {"done": False, "pending": True}
    if not isinstance(document, dict):
        return {"done": False, "pending": True}
    code = document.get("code")
    if isinstance(code, int) and code not in (0, 200):
        return {"done": False, "pending": True}
    data = _envelope_data(document)
    access_token = _first_string(data, ("accessToken", "access_token", "AccessToken"))
    if not access_token:
        return {"done": False, "pending": True}
    try:
        credential = await _collect_account(session["base"], access_token, data)
    except Exception as exc:
        session["done"] = True
        session["error"] = str(exc)
        return {"done": True, "error": session["error"]}
    state = get_state()
    save_vault_credential(state.data_dir, credential)
    session["done"] = True
    session["account"] = credential
    return {"done": True, "account": credential}


async def login_start_text(region: str = "cn") -> str:
    region = "global" if (region or "").strip().lower() in ("global", "国际", "国际版") else "cn"
    result = await start_login(region)
    if result.get("error"):
        return f"WorkBuddy 登录启动失败：{result['error']}"
    return (
        f"已创建 WorkBuddy {'国际版' if region == 'global' else '国内版'}登录（{result['login_id']}）。\n"
        f"请在浏览器打开以下地址完成登录/扫码：\n{result['verification_uri']}\n"
        f"完成后执行：/workbuddy login-status {result['login_id']}\n"
        f"（登录会话 {result['expires_in']} 秒内有效）"
    )


async def login_status_text(login_id: str) -> str:
    login_id = (login_id or "").strip()
    if not login_id:
        return "用法: /workbuddy login-status <login_id>"
    result = await poll_login(login_id)
    if result.get("done") and result.get("account") is not None:
        account: WorkBuddyCredential = result["account"]
        return (
            f"WorkBuddy 登录成功：{account.label}（{account.account_id}，区域 {account.region}）。"
            "凭据已保存到插件 vault。"
        )
    if result.get("done"):
        return f"WorkBuddy 登录失败：{result.get('error')}"
    return "尚未完成登录，请先在浏览器完成授权后再次执行 login-status。"
