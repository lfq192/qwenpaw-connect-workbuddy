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
from .panel import WorkBuddyPanelServer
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


async def _export_text(path_arg: str, region_arg: str = "") -> str:
    from .auth import save_vault_credential

    path_text = (path_arg or "").strip()
    if not path_text:
        return "用法: /workbuddy export <绝对文件路径> [cn|global]"
    target = Path(path_text).expanduser()
    if not target.is_absolute():
        return "错误：导出路径必须是绝对路径。"
    state = get_state()
    regions = ["cn", "global"]
    arg = (region_arg or "").strip().lower()
    if arg in ("cn", "国内", "国内版"):
        regions = ["cn"]
    elif arg in ("global", "国际", "国际版"):
        regions = ["global"]
    accounts = []
    seen = set()
    for region in regions:
        credentials, _encrypted = load_credentials(state.data_dir, state.config, region=region)
        for credential in credentials:
            if credential.account_id in seen:
                continue
            seen.add(credential.account_id)
            accounts.append(
                {
                    "auth": {
                        "accessToken": credential.access_token,
                        "refreshToken": credential.refresh_token,
                        "expiresAt": int(credential.expires_at_ms / 1000) if credential.expires_at_ms else 0,
                        "domain": credential.domain,
                    },
                    "account": {
                        "uid": credential.uid,
                        **({"uin": credential.uin} if credential.uin else {}),
                        **({"nickname": credential.nickname} if credential.nickname else {}),
                        **({"displayName": credential.display_name} if credential.display_name else {}),
                        **({"enterpriseId": credential.enterprise_id} if credential.enterprise_id else {}),
                    },
                }
            )
    if not accounts:
        return "没有可导出的 WorkBuddy 凭据。"
    target.parent.mkdir(parents=True, exist_ok=True)
    import os as _os
    import json as _json

    fd = _os.open(str(target), _os.O_WRONLY | _os.O_CREAT | _os.O_TRUNC, 0o600)
    with _os.fdopen(fd, "w", encoding="utf-8") as handle:
        _json.dump({"format": "qwenpaw-connect-workbuddy/credentials/1", "accounts": accounts}, handle, ensure_ascii=False, indent=2)
    return f"已导出 {len(accounts)} 个账号到 {target}（文件含敏感凭据，请妥善保管）。"


async def _import_text(path_arg: str) -> str:
    from .auth import save_vault_credential
    from .models import credential_from_mapping

    path_text = (path_arg or "").strip()
    if not path_text:
        return "用法: /workbuddy import <绝对文件路径>"
    source = Path(path_text).expanduser()
    if not source.is_file():
        return f"错误：导入文件不存在：{source}"
    import json as _json

    try:
        payload = _json.loads(source.read_text(encoding="utf-8"))
    except Exception as exc:
        return f"错误：无法解析导入文件：{exc}"
    if isinstance(payload, dict) and isinstance(payload.get("accounts"), list):
        items = payload["accounts"]
    elif isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = [payload]
    else:
        return "错误：导入文件格式无法识别。"
    state = get_state()
    imported = []
    skipped = 0
    for item in items:
        credential = credential_from_mapping(item, source="vault")
        if credential is None or not credential.access_token:
            skipped += 1
            continue
        credential.source = "vault"
        credential.refreshed_at_ms = credential.refreshed_at_ms or int(__import__("time").time() * 1000)
        save_vault_credential(state.data_dir, credential)
        imported.append(f"{credential.label} ({credential.account_id}, {credential.region})")
    lines = [f"已导入 {len(imported)} 个账号，跳过 {skipped} 条。"]
    lines.extend(f"  - {item}" for item in imported)
    return "\n".join(lines)


async def _doctor_text() -> str:
    from . import __version__
    from .auth import ensure_fresh_credential, load_credentials
    from .cli_bridge import _bridge_config, resolve_cli_entry

    state = get_state()
    client = state.client()
    lines = ["WorkBuddy Doctor", f"版本: {__version__}", f"数据目录: {state.data_dir}"]
    panel = getattr(state, "panel", None)
    if panel is not None and getattr(panel, "port", None):
        lines.append(f"设置面板: http://{panel.host}:{panel.port}/ (token 已生成)")
    else:
        lines.append("设置面板: 未运行")
    lines.append(f"Shim: {'running' if state.shim is not None and getattr(state.shim, 'port', None) else 'stopped'}")
    bridge = _bridge_config()
    if bridge.get("enabled"):
        entry, err = resolve_cli_entry(str(bridge.get("binary") or ""))
        lines.append(f"CLI bridge: enabled, entry={entry or ('不可用: ' + err)}")
    else:
        lines.append("CLI bridge: disabled")
    for region in ("cn", "global"):
        try:
            credentials, encrypted = load_credentials(state.data_dir, state.config, region=region)
        except Exception as exc:
            lines.append(f"[{region}] 读取凭据失败: {exc}")
            continue
        if not credentials:
            lines.append(f"[{region}] 未登录" + ("（检测到加密凭据但无法解密）" if encrypted else ""))
            continue
        selected = credentials[0]
        lines.append(
            f"[{region}] 账号数 {len(credentials)}，当前 {selected.label} ({selected.account_id})，"
            f"来源 {selected.source}{' / live' if selected.is_live else ''}"
        )
        try:
            fresh = await ensure_fresh_credential(
                selected, state.data_dir, cn_base=client.cn_base
            )
            catalog = await client.fetch_catalog(fresh, timeout=8.0)
            lines.append(
                f"[{region}] 目录: {len(catalog.models)} 个模型"
                + (f"（降级：{catalog.degraded}）" if catalog.degraded else "")
            )
        except Exception as exc:
            lines.append(f"[{region}] 目录探测失败: {exc}")
    return "\n".join(lines)


async def _logout_text(args: str = "") -> str:
    from .auth import delete_vault_credential

    state = get_state()
    parts = (args or "").split()
    region = ""
    account_id = ""
    for item in parts:
        lowered = item.lower()
        if lowered in ("cn", "国内", "国内版"):
            region = "cn"
        elif lowered in ("global", "国际", "国际版"):
            region = "global"
        elif not account_id:
            account_id = item.strip()
    removed = delete_vault_credential(state.data_dir, region=region, account_id=account_id)
    return (
        f"已从插件 vault 删除 {removed} 个凭据文件（桌面端登录文件不受影响）。"
        if removed
        else "没有找到可删除的 vault 凭据。"
    )


async def _probe_text(args: str = "") -> str:
    from .probe import (
        DEFAULT_PROBE_INPUT_TOKENS,
        format_probe_result,
        probe_model,
        resolve_probe_input_tokens,
    )
    from .tools import _resolve_region

    parts = (args or "").split()
    if not parts:
        return "用法: /workbuddy probe <model_id> [cn|global] [input_tokens]"
    model_id = parts[0]
    region_arg = "auto"
    tokens = state_probe_tokens = None
    for item in parts[1:]:
        lowered = item.lower()
        if lowered in ("cn", "global", "国内", "国际", "国内版", "国际版") and region_arg == "auto":
            region_arg = item
        else:
            try:
                tokens = int(item)
            except ValueError:
                pass
    state = get_state()
    config_tokens = state.config.get("probe_input_tokens", DEFAULT_PROBE_INPUT_TOKENS)
    input_tokens = resolve_probe_input_tokens(tokens if tokens is not None else config_tokens)
    try:
        region_name, credential = await _resolve_region(region_arg)
        result = await probe_model(
            credential,
            model_id,
            device_salt=state.salt(),
            input_tokens=input_tokens,
        )
        result["region"] = region_name
        return f"区域: {region_name}\n" + format_probe_result(result)
    except Exception as exc:
        return f"WorkBuddy 模型探测失败：{exc}"


async def _busy_text(region_arg: str = "") -> str:
    state = get_state()
    client = state.client()
    arg = (region_arg or "").strip().lower()
    regions = ["cn", "global"] if arg not in ("cn", "global") else [arg]
    labels = {
        "idle": "空闲",
        "normal": "正常",
        "busy": "轻微拥堵",
        "congested": "极度拥堵",
        "unavailable": "不可用",
        "unknown": "未知",
    }
    from .auth import ensure_fresh_credential

    lines: List[str] = []
    for region in regions:
        try:
            credentials, _encrypted = load_credentials(
                state.data_dir, state.config, region=region
            )
        except Exception as exc:
            lines.append(f"[{region}] 读取凭据失败: {exc}")
            continue
        if not credentials:
            lines.append(f"[{region}] 未找到登录凭据")
            continue
        credential = credentials[0]
        try:
            credential = await ensure_fresh_credential(
                credential, state.data_dir, cn_base=client.cn_base
            )
            catalog = await client.fetch_catalog(credential, timeout=20.0)
            levels = await client.fetch_model_busy(
                credential, [model.id for model in catalog.models]
            )
            shown = []
            for model in catalog.models:
                level = levels.get(model.id, "unknown")
                if level in ("unknown", "normal"):
                    continue
                shown.append(f"  - {model.id}: {labels.get(level, level)}")
            lines.append(f"[{region}] 模型繁忙程度（{len(shown)} 条异常）:")
            lines.extend(shown or ["  - 全部正常/未报告"])
        except Exception as exc:
            lines.append(f"[{region}] 繁忙探针失败: {exc}")
    return "\n".join(lines) if lines else "没有可查询的区域"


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
    panel = getattr(state, "panel", None)
    if panel is not None and getattr(panel, "port", None):
        lines.append(f"设置面板: {panel.panel_url()}")
    lines.append(
        "配置项: account_id / global_account_id / pool_enabled / auto_checkin / cn_base / wire_profile"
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
        elif command in ("busy", "繁忙"):
            text = await _busy_text(rest)
        elif command in ("login", "登录"):
            from .oauth import login_start_text

            text = await login_start_text(rest or "cn")
        elif command in ("login-status", "login_status", "登录状态"):
            from .oauth import login_status_text

            text = await login_status_text(rest)
        elif command in ("export", "导出"):
            export_parts = rest.split()
            export_path = export_parts[0] if export_parts else ""
            export_region = " ".join(export_parts[1:])
            text = await _export_text(export_path, export_region)
        elif command in ("import", "导入"):
            text = await _import_text(rest)
        elif command in ("probe", "test", "测试", "可用性"):
            text = await _probe_text(rest)
        elif command in ("doctor", "诊断"):
            text = await _doctor_text()
        elif command in ("logout", "登出"):
            text = await _logout_text(rest)
        elif command in ("panel", "面板", "设置"):
            state = get_state()
            panel = getattr(state, "panel", None)
            if panel is None or not getattr(panel, "port", None):
                text = "WorkBuddy 设置面板未运行。"
            else:
                text = (
                    "WorkBuddy 本地设置面板已启动，可在浏览器打开：\n"
                    + panel.panel_url()
                    + "\n（仅监听配置的 panel_host/panel_port，URL 含访问 token，请勿外传）"
                )
        else:
            text = (
                "用法: /workbuddy [status|accounts|credits [cn|global]|"
                "models [cn|global]|checkin [cn|global]|benefits [cn|global]|"
                "claim <compensation|gift> [cn|global]|search <query>|busy [cn|global]|"
                "login [cn|global]|login-status <login_id>|export <path> [cn|global]|import <path>|panel|"
                "probe <model> [cn|global] [tokens]|doctor|logout [cn|global] [account_id]]"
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

        try:
            from .api import clear_credits_cache, router as workbuddy_api_router

            clear_credits_cache()
            register_router = getattr(api, "register_http_router", None)
            if callable(register_router):
                register_router(
                    workbuddy_api_router,
                    prefix="/workbuddy",
                    tags=["workbuddy"],
                )
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("workbuddy: native API registration failed: %s", exc)

        shim = WorkBuddyShim(plugin_id)

        def _setup_shim() -> None:
            shim.start()
            state.shim = shim

        api.effect("workbuddy-shim", _setup_shim, shim.stop)

        panel = WorkBuddyPanelServer(plugin_id)

        def _setup_panel() -> None:
            panel.start()
            state.panel = panel
            logger.info("workbuddy: settings panel at %s", panel.panel_url())

        api.effect("workbuddy-panel", _setup_panel, panel.stop)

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

        bridge_config = state.config.get("cli_bridge")
        if not isinstance(bridge_config, dict):
            bridge_config = state.config.get("cliBridge")
        cli_enabled = isinstance(bridge_config, dict) and bool(bridge_config.get("enabled"))
        if cli_enabled:
            from .cli_bridge import codebuddy_ask

            api.register_tool(
                tool_name="codebuddy_ask",
                tool_func=codebuddy_ask,
                description="调用本机 CodeBuddy CLI 执行真实任务（读文件/跑 git/改代码）并返回结论",
                icon="🤖",
                enabled=True,
                tool_type="shell",
            )

            async def _codebuddy_command(ctx: Any, args: str):
                from .cli_bridge import parse_codebuddy_command, run_codebuddy

                prompt, mode, label = parse_codebuddy_command(args)
                text = await run_codebuddy(prompt=prompt, permission_mode=mode)
                return _msg(text)

            api.register_slash_command(
                "codebuddy",
                _codebuddy_command,
                category="plugin",
                help_text="让本机 CodeBuddy CLI 执行一轮任务（/codebuddy 空=评审未提交改动，--edit 允许写）",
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
