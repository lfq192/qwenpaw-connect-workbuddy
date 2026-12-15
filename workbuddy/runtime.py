# -*- coding: utf-8 -*-
"""Process-wide runtime state shared by plugin, provider and shim."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .auth import CredentialUnavailable, credential_for_region, device_salt as _device_salt
from .models import WorkBuddyCredential
from .upstream import WorkBuddyClient


@dataclass
class RuntimeState:
    plugin_id: str = "qwenpaw-connect-workbuddy"
    data_dir: Path = field(default_factory=lambda: Path.cwd())
    config: Dict[str, Any] = field(default_factory=dict)
    shim: Any = None
    catalogs: Dict[str, Any] = field(default_factory=dict)

    def client(self) -> WorkBuddyClient:
        return WorkBuddyClient(self.config)

    def salt(self) -> str:
        return _device_salt(self.data_dir)

    def candidate_credentials(self, region: str) -> List[WorkBuddyCredential]:
        selected, all_credentials = credential_for_region(
            region, self.data_dir, self.config
        )
        if selected is None:
            raise CredentialUnavailable(
                f"未找到 WorkBuddy {'国内版' if region == 'cn' else '国际版'}登录凭据。"
                "请先在 WorkBuddy 桌面端登录，或在插件配置中提供 access_token / accounts。"
            )
        pool_enabled = bool(self.config.get("pool_enabled", False))
        if not pool_enabled:
            return [selected]
        ordered = [selected]
        for credential in all_credentials:
            if credential.account_id != selected.account_id:
                ordered.append(credential)
        return ordered


_state = RuntimeState()


def configure(plugin_id: str, config: Dict[str, Any], data_dir: Path) -> RuntimeState:
    global _state
    _state = RuntimeState(
        plugin_id=plugin_id,
        data_dir=Path(data_dir),
        config=dict(config or {}),
    )
    return _state


def get_state() -> RuntimeState:
    return _state
