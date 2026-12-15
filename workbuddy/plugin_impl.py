# -*- coding: utf-8 -*-
"""Plugin entry point: registers shim, providers, command and tool."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List

from .auth import CredentialUnavailable, load_credentials
from .constants import CN_CHAT_BASE, GLOBAL_BASE
from .models import WorkBuddyCredential
from .provider import WorkBuddyCNProvider, WorkBuddyGlobalProvider
from .runtime import configure, get_state
from .shim import WorkBuddyShim
from .tools import (
    run_benefits,
    run_checkin,
    run_claim_benefit,
    workbuddy_draw_image,
    workbuddy_draw_video,
    workbuddy_web_search,
)

logger = logging.getLogger("qwenpaw.plugins.qwenpaw-connect-workbuddy")


def _fmt_cred(credential: WorkBuddyCredential, region: str) -> str:
    parts = [credential.label, credential.account_id]
    if credential.is_enterprise:
        parts.append("企业版")
    if credential.expires_at_ms:
        import datetime

        dt = datetime.datetime.fromtimestamp(credential.expires_at_ms / 1000)
        parts.append(f"到期 {dt.strftime('%Y-%m-%d %H:%M')}")
    parts.append("live" if credential.is_live else credential.source)
    return " | ".join(parts)


async def _credits_text(region_arg: str) -> str:
    state = get_state()
    client = state.client()
    regions: List[str]
    arg = (region_arg or "").strip().lower()
    if arg in ("cn", "国内", "国内版"):
        regions = ["cn"]
    elif arg in ("global", "国际", "国际版"):
        regions = ["global"]
    else:
        regions = ["cn", "global"]
    lines: List[str] = []
    for region in regions:
        try:
            all_credentials, _encrypted = load_credentials(
                state.data_dir, state.config, region=region
            )
        except Exception as exc:  # pragma: no cover - defensive
            lines.append(f"[{region}] 读取凭据失败: {exc}")
            continue
        if not all_credentials:
            lines.append(f"[{region}] 未找到登录凭据")
            continue
        salt = state.salt()
        for credential in all_credentials:
            try:
                credits = await client.fetch_credits(
                    credential, device_salt=salt, timeout=15.0
                )
                extra = ""
                if credits.nearest_expiry_ms:
                    import datetime

                    dt = datetime.datetime.fromtimestamp(credits.nearest_expiry_ms / 1000)
                    extra = f"，最近到期 {dt.strftime('%Y-%m-%d')}"
                if credits.expiring_soon > 0:
                    extra += f"，3 天内到期 {credits.expiring_soon:,.2f}"
                lines.append(
                    f"[{region}] {credential.label} ({credential.account_id}): "
                    f"{credits.format_total()} 积分{extra}"
                )
            except Exception as exc:
                lines.append(
                    f"[{region}] {credential.label} ({credential.account_id}): 查询失败: {exc}"
                )
    return "\n".join(lines) if lines else "没有可查询的 WorkBuddy 账号"


async def _models_text(region_arg: str) -> str:
    state = get_state()
    client = state.client()
    arg = (region_arg or "").strip().lower()
    regions = ["cn", "global"] if arg not in ("cn", "global") else [arg]
    lines: List[str] = []
    for region in regions:
        try:
            selected_list, _encrypted = load_credentials(state.data_dir, state.config, region=region)
        except Exception as exc:
            lines.append(f"[{region}] 读取凭据失败: {exc}")
            continue
        if not selected_list:
            lines.append(f"[{region}] 未找到登录凭据")
            continue
        try:
            from .auth import ensure_fresh_credential

            credential = await ensure_fresh_credential(
                selected_list[0], state.data_dir, cn_base=client.cn_base
            )
            catalog = await client.fetch_catalog(credential, timeout=20.0)
            state.catalogs[region] = catalog.models
            lines.append(f"[{region}] {len(catalog.models)} 个模型:")
            for model in catalog.models[:80]:
                lines.append(f"  - {model.display_name()} ({model.id})")
            if catalog.degraded:
                lines.append(f"  （目录降级：{catalog.degraded}）")
        except Exception as exc:
            lines.append(f"[{region}] 获取模型目录失败: {exc}")
    return "\n".join(lines) if lines else "没有可用的 WorkBuddy 区域"


async def _status_text() -> str:
    state = get_state()
    lines = ["WorkBuddy 插件状态", f"数据目录: {state.data_dir}"]
    for region in ("cn", "global"):
        try:
            all_credentials, _encrypted = load_credentials(
                state.data_dir, state.config, region=region
            )
        except Exception as exc:
            lines.append(f"[{region}] 读取失败: {exc}")
            continue
        if not all_credentials:
            lines.append(f"[{region}] 未登录")
            continue
        lines.append(f"[{region}] {len(all_credentials)} 个账号:")
        for credential in all_credentials:
            lines.append("  " + _fmt_cred(credential, region))
    lines.append(
        "配置项: account_id / global_account_id / pool_enabled / cn_base / wire_profile"
    )
    return "\n".join(lines)


def _msg(text: str):
    from agentscope.message import Msg, TextBlock

    return Msg(name="WorkBuddy", role="assistant", content=[TextBlock(text=text)])


async def _workbuddy_command(ctx: Any, args: str):
    raw = (args or "").strip()
    parts = raw.split()
    command = parts[0].lower() if parts else "status"
    rest = " ".join(parts[1:])
    try:
        if command in ("status", "状态", ""):
            text = await _status_text()
        elif command in ("accounts", "账号"):
            text = await _status_text()
        elif command in ("credits", "credit", "积分", "余额"):
            text = await _credits_text(rest)
        elif command in ("models", "模型", "目录"):
            text = await _models_text(rest)
        elif command in ("checkin", "签到"):
            text = await run_checkin(rest)
        elif command in ("benefits", "福利", "活动"):
            text = await run_benefits(rest)
        elif command in ("claim", "领取"):
            claim_parts = rest.split()
            kind = claim_parts[0] if claim_parts else ""
            region_arg = " ".join(claim_parts[1:])
            text = await run_claim_benefit(kind, region_arg)
        elif command in ("search", "搜索"):
            text = await workbuddy_web_search(rest)
        else:
            text = (
                "用法: /workbuddy [status|accounts|credits [cn|global]|"
                "models [cn|global]|checkin [cn|global]|benefits [cn|global]|"
                "claim <compensation|gift> [cn|global]|search <query>]"
            )
    except Exception as exc:
        text = f"WorkBuddy 命令失败: {exc}"
    return _msg(text)


async def workbuddy_credits(region: str = "auto") -> str:
    """查询 WorkBuddy（国内版/国际版）账号的只读剩余积分。

    Args:
        region: 区域，可选 auto / cn / global，默认 auto（所有区域）。
    """
    return await _credits_text(region if region != "auto" else "")


class WorkBuddyPlugin:
    """QwenPaw plugin entry."""

    def register(self, api: Any) -> None:
        from qwenpaw.constant import WORKING_DIR

        plugin_id = getattr(api, "plugin_id", "qwenpaw-connect-workbuddy")
        data_dir = Path(WORKING_DIR) / "plugin-data" / plugin_id
        config = dict(getattr(api, "config", None) or {})
        state = configure(plugin_id, config, data_dir)

        shim = WorkBuddyShim(plugin_id)

        def _setup_shim() -> None:
            shim.start()
            state.shim = shim

        api.effect("workbuddy-shim", _setup_shim, shim.stop)

        api.register_provider(
            provider_id="workbuddy",
            provider_class=WorkBuddyCNProvider,
            label="WorkBuddy 国内版",
            base_url=CN_CHAT_BASE,
            chat_model="OpenAIChatModel",
            require_api_key=False,
        )
        api.register_provider(
            provider_id="workbuddy-global",
            provider_class=WorkBuddyGlobalProvider,
            label="WorkBuddy 国际版",
            base_url=GLOBAL_BASE,
            chat_model="OpenAIChatModel",
            require_api_key=False,
        )

        api.register_slash_command(
            "workbuddy",
            _workbuddy_command,
            category="plugin",
            help_text="查看/管理 WorkBuddy 登录、模型目录与积分",
        )

        api.register_tool(
            tool_name="workbuddy_credits",
            tool_func=workbuddy_credits,
            description="查询 WorkBuddy（国内版/国际版）账号的只读剩余积分",
            icon="💳",
            enabled=True,
            tool_type="network",
        )
        api.register_tool(
            tool_name="workbuddy_web_search",
            tool_func=workbuddy_web_search,
            description="使用 WorkBuddy 登录态进行联网搜索（结构化摘要，只读）",
            icon="🔎",
            enabled=True,
            tool_type="network",
        )
        api.register_tool(
            tool_name="workbuddy_draw_image",
            tool_func=workbuddy_draw_image,
            description="使用 WorkBuddy 生成或修改图片（会真实扣除积分，默认关闭，请在工具配置中开启）",
            icon="🎨",
            enabled=False,
            tool_type="network",
        )
        api.register_tool(
            tool_name="workbuddy_draw_video",
            tool_func=workbuddy_draw_video,
            description="使用 WorkBuddy 生成视频（会真实扣除积分，默认关闭，请在工具配置中开启）",
            icon="🎬",
            enabled=False,
            tool_type="network",
        )

        async def _warm_models() -> None:
            try:
                from qwenpaw.providers.provider_manager import ProviderManager

                manager = ProviderManager.get_instance()
                for provider_id in ("workbuddy", "workbuddy-global"):
                    try:
                        result = await manager.discover_provider_models(
                            provider_id, save=True, timeout=15
                        )
                        if getattr(result, "success", False):
                            logger.info(
                                "workbuddy: synced %s models for %s",
                                len(getattr(result, "models", []) or []),
                                provider_id,
                            )
                        else:
                            logger.info(
                                "workbuddy: model sync for %s: %s",
                                provider_id,
                                getattr(result, "error", "") or "not available",
                            )
                    except Exception as exc:
                        logger.warning(
                            "workbuddy: model sync for %s failed: %s",
                            provider_id,
                            exc,
                        )
            except Exception as exc:
                logger.warning("workbuddy: startup model sync skipped: %s", exc)
            try:
                if state.config.get("auto_checkin"):
                    result = await run_checkin("")
                    logger.info("workbuddy auto check-in: %s", result)
            except Exception as exc:
                logger.warning("workbuddy auto check-in failed: %s", exc)

        async def _startup_sync() -> None:
            api.spawn_task(_warm_models(), desc="workbuddy-model-sync")

        api.register_startup_hook(
            "workbuddy_model_sync", _startup_sync, priority=150
        )


plugin = WorkBuddyPlugin()
