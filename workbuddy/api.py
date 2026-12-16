# -*- coding: utf-8 -*-
"""QwenPaw-native JSON API for the WorkBuddy sidebar page and credits capsule.

Mounted under ``/api/workbuddy`` through ``PluginApi.register_http_router``.
The endpoints only expose non-secret account metadata and aggregate credits;
credential tokens never leave the backend.  Credit reads are cached briefly so
the composer capsule and sidebar page can refresh freely without hammering the
upstream billing endpoint.  Like every other WorkBuddy integration point these
calls are read-only with respect to credits; refreshing an expired login still
writes only to the plugin's own vault (never to the desktop client files).
"""

from __future__ import annotations

import asyncio
import copy
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException

from . import __version__
from .auth import (
    credential_for_region,
    ensure_fresh_credential,
    load_credentials,
)
from .runtime import get_state, save_settings

CREDITS_CACHE_TTL_SECONDS = 300.0
CREDITS_ERROR_TTL_SECONDS = 30.0
_credits_cache: Dict[str, Dict[str, Any]] = {}

_ALLOWED_SETTINGS = {
    "account_id",
    "global_account_id",
    "pool_enabled",
    "auto_checkin",
    "wire_profile",
    "private_data",
}

_REGIONS = ("cn", "global")
router = APIRouter()


def clear_credits_cache() -> None:
    """Drop cached credit snapshots (called on plugin reload / tests)."""

    _credits_cache.clear()


def _credential_public(credential: Any) -> Dict[str, Any]:
    return {
        "account_id": credential.account_id,
        "label": credential.label,
        "source": credential.source,
        "live": bool(credential.is_live),
        "enterprise": bool(credential.is_enterprise),
        "expires_at_ms": credential.expires_at_ms or None,
    }


def _cached_payload(region: str, account_id: str, refresh: bool) -> Optional[Dict[str, Any]]:
    cached = _credits_cache.get(f"{region}:{account_id}")
    if cached is None or refresh:
        return None
    ttl = CREDITS_CACHE_TTL_SECONDS if cached.get("ok") else CREDITS_ERROR_TTL_SECONDS
    if time.time() - float(cached.get("stored_at", 0.0)) >= ttl:
        return None
    payload = copy.deepcopy(cached["payload"])
    payload["cached"] = True
    return payload


async def region_snapshot(
    region: str,
    *,
    refresh: bool = False,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """Return non-secret status plus the selected account's cached credits."""

    state = get_state()
    try:
        selected, all_credentials = credential_for_region(
            region, state.data_dir, state.config
        )
    except Exception as exc:  # encrypted-only credentials, unreadable files...
        return {
            "region": region,
            "logged_in": False,
            "accounts": 0,
            "selected": None,
            "credits": None,
            "error": str(exc),
            "fetched_at_ms": int(time.time() * 1000),
            "cached": False,
        }
    if selected is None:
        return {
            "region": region,
            "logged_in": False,
            "accounts": len(all_credentials),
            "selected": None,
            "credits": None,
            "error": None,
            "fetched_at_ms": int(time.time() * 1000),
            "cached": False,
        }

    cached = _cached_payload(region, selected.account_id, refresh)
    if cached is not None:
        cached["accounts"] = len(all_credentials)
        cached["selected"] = _credential_public(selected)
        return cached

    started_ms = int(time.time() * 1000)
    try:
        client = state.client()
        credential = await ensure_fresh_credential(
            selected, state.data_dir, cn_base=client.cn_base
        )
        credits = await client.fetch_credits(
            credential, device_salt=state.salt(), timeout=timeout
        )
        payload = {
            "region": region,
            "logged_in": True,
            "accounts": len(all_credentials),
            "selected": _credential_public(selected),
            "credits": {
                "total": credits.total,
                "total_text": credits.format_total(),
                "nearest_expiry_ms": credits.nearest_expiry_ms,
                "expiring_soon": credits.expiring_soon,
                "enterprise": bool(credits.enterprise),
            },
            "error": None,
            "fetched_at_ms": int(time.time() * 1000),
            "cached": False,
        }
        ok = True
    except Exception as exc:
        payload = {
            "region": region,
            "logged_in": True,
            "accounts": len(all_credentials),
            "selected": _credential_public(selected),
            "credits": None,
            "error": str(exc),
            "fetched_at_ms": started_ms,
            "cached": False,
        }
        ok = False

    _credits_cache[f"{region}:{selected.account_id}"] = {
        "stored_at": time.time(),
        "ok": ok,
        "payload": payload,
    }
    return copy.deepcopy(payload)


def _accounts_payload(region: str) -> Dict[str, Any]:
    state = get_state()
    try:
        selected, all_credentials = credential_for_region(
            region, state.data_dir, state.config
        )
    except Exception as exc:
        return {
            "region": region,
            "selected_account_id": None,
            "accounts": [],
            "error": str(exc),
        }
    return {
        "region": region,
        "selected_account_id": selected.account_id if selected else None,
        "accounts": [
            {
                **_credential_public(credential),
                "refreshed_at_ms": credential.refreshed_at_ms,
                "selected": bool(
                    selected and selected.account_id == credential.account_id
                ),
            }
            for credential in all_credentials
        ],
    }


def _apply_settings(patch: Dict[str, Any]) -> Dict[str, Any]:
    state = get_state()
    clean: Dict[str, Any] = {}
    for key, value in patch.items():
        if key not in _ALLOWED_SETTINGS:
            continue
        if key in ("account_id", "global_account_id"):
            if value in (None, "", "auto"):
                clean[key] = None
            elif isinstance(value, str):
                clean[key] = value.strip()
        elif key in ("pool_enabled", "auto_checkin"):
            if isinstance(value, bool):
                clean[key] = value
        elif key in ("wire_profile", "private_data"):
            if isinstance(value, (str, bool)):
                clean[key] = value
    saved = save_settings(state.data_dir, clean)
    for key, value in clean.items():
        if value is None:
            state.config.pop(key, None)
        else:
            state.config[key] = value
    return saved


@router.get("/summary")
async def summary(refresh: bool = False) -> Dict[str, Any]:
    """Snapshot for the sidebar page and composer capsule."""

    state = get_state()
    snapshots = await asyncio.gather(
        *(
            region_snapshot(region, refresh=refresh)
            for region in _REGIONS
        )
    )
    panel = getattr(state, "panel", None)
    panel_running = bool(panel is not None and getattr(panel, "port", None))
    return {
        "version": __version__,
        "plugin_id": state.plugin_id,
        "panel_running": panel_running,
        "panel_url": panel.panel_url() if panel_running else "",
        "shim_running": bool(
            state.shim is not None and getattr(state.shim, "port", None)
        ),
        "config": {
            "pool_enabled": bool(state.config.get("pool_enabled", False)),
            "auto_checkin": bool(state.config.get("auto_checkin", False)),
            "account_id": state.config.get("account_id") or "",
            "global_account_id": state.config.get("global_account_id") or "",
        },
        "regions": {
            region: snapshot
            for region, snapshot in zip(_REGIONS, snapshots)
        },
        "time": int(time.time() * 1000),
    }


@router.get("/accounts")
async def accounts(region: str = "cn") -> Dict[str, Any]:
    if region not in _REGIONS:
        raise HTTPException(status_code=400, detail="unknown region")
    return _accounts_payload(region)


@router.post("/select")
async def select(payload: Dict[str, Any]) -> Dict[str, Any]:
    region = str(payload.get("region") or "cn")
    if region not in _REGIONS:
        raise HTTPException(status_code=400, detail="unknown region")
    account_id = str(payload.get("account_id") or "").strip()
    key = "account_id" if region == "cn" else "global_account_id"
    if not account_id:
        _apply_settings({key: None})
        clear_credits_cache()
        return {"ok": True, "region": region, "account_id": None}
    state = get_state()
    try:
        _selected, all_credentials = credential_for_region(
            region, state.data_dir, state.config
        )
        known = {credential.account_id for credential in all_credentials}
    except Exception:
        known = set()
    if known and account_id not in known:
        raise HTTPException(status_code=404, detail="account not found")
    _apply_settings({key: account_id})
    clear_credits_cache()
    return {"ok": True, "region": region, "account_id": account_id}


@router.get("/settings")
async def get_settings() -> Dict[str, Any]:
    state = get_state()
    cn_accounts: List[Any] = []
    global_accounts: List[Any] = []
    try:
        cn_accounts, _ = load_credentials(
            state.data_dir, state.config, region="cn"
        )
    except Exception:
        pass
    try:
        global_accounts, _ = load_credentials(
            state.data_dir, state.config, region="global"
        )
    except Exception:
        pass
    return {
        "pool_enabled": bool(state.config.get("pool_enabled", False)),
        "auto_checkin": bool(state.config.get("auto_checkin", False)),
        "account_id": state.config.get("account_id") or "",
        "global_account_id": state.config.get("global_account_id") or "",
        "accounts_cn": [
            {"account_id": credential.account_id, "label": credential.label}
            for credential in cn_accounts
        ],
        "accounts_global": [
            {"account_id": credential.account_id, "label": credential.label}
            for credential in global_accounts
        ],
    }


@router.post("/settings")
async def set_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="invalid body")
    saved = _apply_settings(payload)
    clear_credits_cache()
    return {"ok": True, "settings": saved}


@router.get("/models")
async def models(region: str = "cn", refresh: bool = False) -> Dict[str, Any]:
    if region not in _REGIONS:
        raise HTTPException(status_code=400, detail="unknown region")
    state = get_state()
    cached = state.catalogs.get(region)
    if cached is not None and not refresh:
        catalog_models = cached
    else:
        try:
            selected, _all = credential_for_region(
                region, state.data_dir, state.config
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if selected is None:
            raise HTTPException(
                status_code=400, detail="未找到该区域登录凭据"
            )
        try:
            client = state.client()
            credential = await ensure_fresh_credential(
                selected, state.data_dir, cn_base=client.cn_base
            )
            catalog = await client.fetch_catalog(credential, timeout=20.0)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        catalog_models = catalog.models
        state.catalogs[region] = catalog_models
    return {
        "region": region,
        "models": [
            {
                "id": model.id,
                "name": model.display_name(),
                "credit_multiplier": model.credit_multiplier,
                "supports_image": model.supports_images,
                "supports_tool_call": model.supports_tool_call,
                "reasoning": (
                    {
                        "supported_efforts": model.reasoning.supported_efforts,
                        "default_effort": model.reasoning.default_effort,
                        "can_disable_thinking": model.reasoning.can_disable_thinking,
                    }
                    if model.reasoning
                    else None
                ),
            }
            for model in catalog_models
        ],
    }
