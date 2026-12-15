# -*- coding: utf-8 -*-
"""Process-wide runtime state shared by plugin, provider and shim."""

from __future__ import annotations

import json
import os
import tempfile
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
    panel: Any = None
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


PERSISTED_SETTINGS_KEYS = (
    "account_id",
    "global_account_id",
    "pool_enabled",
    "auto_checkin",
    "wire_profile",
    "private_data",
    "wire_profile",
    "video_poll_interval",
    "video_poll_timeout",
    "panel_host",
    "panel_port",
)


def settings_path(data_dir: Path) -> Path:
    return Path(data_dir) / "settings.json"


def load_settings(data_dir: Path) -> Dict[str, Any]:
    path = settings_path(data_dir)
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {key: value for key, value in parsed.items() if key in PERSISTED_SETTINGS_KEYS}


def save_settings(data_dir: Path, patch: Dict[str, Any]) -> Dict[str, Any]:
    current = load_settings(data_dir)
    for key, value in patch.items():
        if key in PERSISTED_SETTINGS_KEYS:
            if value is None:
                current.pop(key, None)
            else:
                current[key] = value
    path = settings_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(current, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return current


def configure(plugin_id: str, config: Dict[str, Any], data_dir: Path) -> RuntimeState:
    global _state
    merged = dict(config or {})
    settings = load_settings(Path(data_dir))
    if settings:
        # Panel-saved settings override the QwenPaw plugin config without
        # rewriting QwenPaw's own config.json.
        merged.update(settings)
    _state = RuntimeState(
        plugin_id=plugin_id,
        data_dir=Path(data_dir),
        config=merged,
    )
    return _state


def get_state() -> RuntimeState:
    return _state
