# -*- coding: utf-8 -*-
"""WorkBuddy credential discovery, parsing, refresh and per-account vault."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .at_rest import is_encrypted_field_wrapper, open_encrypted_field, read_at_rest_key
from .constants import REFRESH_PATH
from .models import (
    WorkBuddyCredential,
    _expiry_to_ms,
    credential_from_mapping,
    region_of,
)
from .wire import chat_base, refresh_headers

LIVE_FILENAMES = ("workbuddy-desktop.info", "workbuddy-desktop-ai.info")
AUTH_FILE_ENV = "WORKBUDDY_AUTH_FILE"
REFRESH_MARGIN_MS = 5 * 60 * 1000


class CredentialUnavailable(RuntimeError):
    """No usable credential for the requested region."""


def _home() -> Path:
    return Path.home()


def default_auth_dirs() -> List[Path]:
    home = _home()
    env_dir = (os.environ.get(AUTH_FILE_ENV) or "").strip()
    dirs: List[Path] = []
    if env_dir:
        path = Path(env_dir).expanduser()
        dirs.append(path if path.is_dir() else path.parent)
    dirs.append(home / ".workbuddy" / "auth")
    if sys.platform == "darwin":
        dirs.append(home / "Library" / "Application Support" / "CodeBuddyExtension" / "Data" / "Public" / "auth")
    elif sys.platform.startswith("win"):
        local = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        roaming = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        dirs.append(local / "CodeBuddyExtension" / "Data" / "Public" / "auth")
        dirs.append(roaming / "CodeBuddyExtension" / "Data" / "Public" / "auth")
    else:
        config = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
        data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local" / "share"))
        dirs.append(config / "CodeBuddyExtension" / "Data" / "Public" / "auth")
        dirs.append(data / "CodeBuddyExtension" / "Data" / "Public" / "auth")
    # Dedupe while preserving order.
    seen = set()
    result = []
    for directory in dirs:
        key = str(directory)
        if key not in seen:
            seen.add(key)
            result.append(directory)
    return result


def _resolve_field(value: Any, key: Optional[bytes]) -> Optional[str]:
    if isinstance(value, str):
        return value
    if is_encrypted_field_wrapper(value):
        if key is None:
            return None
        try:
            return open_encrypted_field(value, key)
        except Exception:
            return None
    return None


def _resolve_optional(value: Any, key: Optional[bytes]) -> Optional[str]:
    resolved = _resolve_field(value, key)
    return resolved if resolved else None


def _has_encrypted_fields(document: Dict[str, Any]) -> bool:
    auth = document.get("auth") if isinstance(document.get("auth"), dict) else document
    account = document.get("account") if isinstance(document.get("account"), dict) else document
    return (
        is_encrypted_field_wrapper(auth.get("accessToken"))
        or is_encrypted_field_wrapper(auth.get("refreshToken"))
        or is_encrypted_field_wrapper(auth.get("domain"))
        or is_encrypted_field_wrapper(account.get("nickname"))
        or is_encrypted_field_wrapper(account.get("uin"))
        or is_encrypted_field_wrapper(account.get("uid"))
        or is_encrypted_field_wrapper(account.get("enterpriseId"))
    )


def parse_credential_document(
    document: Dict[str, Any],
    *,
    file_path: str,
    source: str = "desktop",
    is_live: bool = False,
    key: Optional[bytes] = None,
) -> Optional[WorkBuddyCredential]:
    if not isinstance(document, dict):
        return None
    auth = document.get("auth") if isinstance(document.get("auth"), dict) else document
    account = document.get("account") if isinstance(document.get("account"), dict) else document

    access = _resolve_field(auth.get("accessToken"), key)
    refresh = _resolve_field(auth.get("refreshToken"), key)
    if not access:
        return None
    uid = _resolve_optional(account.get("uid"), key) or ""
    domain = _resolve_optional(auth.get("domain"), key) or _resolve_optional(account.get("domain"), key) or ""
    last_refresh = auth.get("lastRefreshTime", auth.get("last_refresh_at_ms"))
    expires = auth.get("expiresAt", auth.get("expiresAtMs"))
    refresh_expires = auth.get("refreshExpiresAt", auth.get("refreshExpiresAtMs"))
    return WorkBuddyCredential(
        access_token=access,
        refresh_token=refresh or "",
        expires_at_ms=_expiry_to_ms(expires),
        refresh_expires_at_ms=(
            _expiry_to_ms(refresh_expires) if refresh_expires is not None else None
        ),
        domain=domain,
        uid=uid,
        enterprise_id=_resolve_optional(account.get("enterpriseId"), key),
        nickname=_resolve_optional(account.get("nickname"), key),
        display_name=_resolve_optional(account.get("displayName"), key),
        enterprise_user_name=_resolve_optional(account.get("enterpriseUserName"), key),
        uin=_resolve_optional(account.get("uin"), key),
        source=source,
        file_path=file_path,
        is_live=is_live,
        last_refresh_at_ms=_expiry_to_ms(last_refresh) if last_refresh is not None else None,
    )


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return parsed if isinstance(parsed, dict) else None


def _scan_desktop_files() -> Tuple[List[WorkBuddyCredential], bool]:
    """Return parsed desktop credentials and whether an encrypted one failed."""
    candidates: List[Path] = []
    env_file = (os.environ.get(AUTH_FILE_ENV) or "").strip()
    if env_file:
        path = Path(env_file).expanduser()
        if path.is_file():
            candidates.append(path)
    for directory in default_auth_dirs():
        try:
            if not directory.is_dir():
                continue
            for entry in sorted(directory.iterdir()):
                if not entry.is_file():
                    continue
                name = entry.name
                if name in LIVE_FILENAMES or (
                    name.startswith("workbuddy-desktop") and ".info" in name
                ):
                    candidates.append(entry)
        except OSError:
            continue

    credentials: List[WorkBuddyCredential] = []
    encrypted_failure = False
    seen_paths = set()
    for path in candidates:
        key = str(path.resolve())
        if key in seen_paths:
            continue
        seen_paths.add(key)
        document = _read_json(path)
        if document is None:
            continue
        at_rest_key = None
        if _has_encrypted_fields(document):
            at_rest_key = read_at_rest_key()
            if at_rest_key is None:
                encrypted_failure = True
                continue
        credential = parse_credential_document(
            document,
            file_path=str(path),
            source="desktop",
            is_live=path.name in LIVE_FILENAMES,
            key=at_rest_key,
        )
        if credential is not None:
            credentials.append(credential)
    return credentials, encrypted_failure


def _scan_vault_files(data_dir: Path) -> List[WorkBuddyCredential]:
    credentials: List[WorkBuddyCredential] = []
    vault_root = data_dir / "vault"
    if not vault_root.is_dir():
        return credentials
    for path in sorted(vault_root.glob("*/*.json")):
        document = _read_json(path)
        if not document or document.get("version") != 1:
            continue
        credential = parse_credential_document(
            document,
            file_path=str(path),
            source="vault",
            is_live=False,
            key=None,
        )
        if credential is None:
            continue
        credential.refreshed_at_ms = (
            int(document["refreshedAtMs"])
            if isinstance(document.get("refreshedAtMs"), (int, float))
            else None
        )
        credential.refreshed_from = document.get("refreshedFrom") if isinstance(document.get("refreshedFrom"), str) else None
        credentials.append(credential)
    return credentials


def _config_credentials(config: Optional[Dict[str, Any]]) -> List[WorkBuddyCredential]:
    if not isinstance(config, dict):
        return []
    result: List[WorkBuddyCredential] = []
    accounts = config.get("accounts")
    if isinstance(accounts, list):
        for item in accounts:
            credential = credential_from_mapping(item, source="config")
            if credential is not None:
                result.append(credential)
    if isinstance(config.get("access_token"), str) and config.get("access_token"):
        credential = credential_from_mapping(config, source="config")
        if credential is not None:
            result.append(credential)
    return result


def _desktop_mtime_ms(credential: WorkBuddyCredential) -> int:
    if not credential.file_path:
        return 0
    try:
        return int(Path(credential.file_path).stat().st_mtime * 1000)
    except OSError:
        return 0


def _better(candidate: WorkBuddyCredential, incumbent: WorkBuddyCredential) -> bool:
    # A vault entry that refreshed this exact desktop file after its last
    # modification is newer than the desktop copy.
    if candidate.source == "vault" and incumbent.source == "desktop":
        if candidate.refreshed_at_ms and candidate.refreshed_from == Path(incumbent.file_path).name:
            if candidate.refreshed_at_ms > _desktop_mtime_ms(incumbent):
                return True
    if incumbent.source == "vault" and candidate.source == "desktop":
        if incumbent.refreshed_at_ms and incumbent.refreshed_from == Path(candidate.file_path).name:
            if incumbent.refreshed_at_ms > _desktop_mtime_ms(candidate):
                return False
    if candidate.source == "config":
        return True
    if incumbent.source == "config":
        return False
    if candidate.is_live != incumbent.is_live:
        return bool(candidate.is_live)
    cand_refresh = candidate.last_refresh_at_ms or candidate.refreshed_at_ms or 0
    inc_refresh = incumbent.last_refresh_at_ms or incumbent.refreshed_at_ms or 0
    if cand_refresh != inc_refresh:
        return cand_refresh > inc_refresh
    return candidate.expires_at_ms > incumbent.expires_at_ms


def load_credentials(
    data_dir: Path,
    config: Optional[Dict[str, Any]] = None,
    region: Optional[str] = None,
) -> Tuple[List[WorkBuddyCredential], bool]:
    """Load all credentials, deduped per account and optionally per region."""
    desktop, encrypted_failure = _scan_desktop_files()
    vault = _scan_vault_files(Path(data_dir))
    configured = _config_credentials(config)

    best: Dict[str, WorkBuddyCredential] = {}
    for credential in [*configured, *vault, *desktop]:
        if region is not None and credential.region != region:
            continue
        current = best.get(credential.account_id)
        if current is None or _better(credential, current):
            best[credential.account_id] = credential

    ordered = sorted(
        best.values(),
        key=lambda item: (
            0 if item.source == "config" else 1,
            0 if item.is_live else 1,
            -(item.last_refresh_at_ms or item.refreshed_at_ms or 0),
            -item.expires_at_ms,
        ),
    )
    return ordered, encrypted_failure


def select_credential(
    credentials: List[WorkBuddyCredential],
    preferred_account_id: Optional[str] = None,
) -> Optional[WorkBuddyCredential]:
    if not credentials:
        return None
    if preferred_account_id:
        for credential in credentials:
            if credential.account_id == preferred_account_id:
                return credential
    return credentials[0]


def credential_for_region(
    region: str,
    data_dir: Path,
    config: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[WorkBuddyCredential], List[WorkBuddyCredential]]:
    credentials, encrypted_failure = load_credentials(data_dir, config, region=region)
    if not credentials and encrypted_failure:
        raise CredentialUnavailable(
            "检测到 WorkBuddy 登录文件，但凭据字段已加密且无法从桌面端取回密钥；"
            "请安装桌面端或设置 WORKBUDDY_APP_EXECUTABLE 后重试。"
        )
    preferred = None
    if isinstance(config, dict):
        key = "account_id" if region == "cn" else "global_account_id"
        preferred = config.get(key) or config.get("account_id")
        if not isinstance(preferred, str):
            preferred = None
    return select_credential(credentials, preferred), credentials


def save_vault_credential(data_dir: Path, credential: WorkBuddyCredential) -> None:
    region = credential.region or "cn"
    directory = Path(data_dir) / "vault" / region
    directory.mkdir(parents=True, exist_ok=True)
    document = {
        "version": 1,
        "accountId": credential.account_id,
        "refreshedAtMs": int(credential.refreshed_at_ms or time.time() * 1000),
        "auth": {
            "accessToken": credential.access_token,
            "refreshToken": credential.refresh_token,
            "expiresAt": int(credential.expires_at_ms / 1000) if credential.expires_at_ms > 0 else 0,
            "domain": credential.domain,
        },
        "account": {
            "uid": credential.uid,
            **({"enterpriseId": credential.enterprise_id} if credential.enterprise_id else {}),
            **({"nickname": credential.nickname} if credential.nickname else {}),
            **({"displayName": credential.display_name} if credential.display_name else {}),
            **({"enterpriseUserName": credential.enterprise_user_name} if credential.enterprise_user_name else {}),
            **({"uin": credential.uin} if credential.uin else {}),
        },
    }
    if credential.refresh_expires_at_ms:
        document["auth"]["refreshExpiresAt"] = int(credential.refresh_expires_at_ms / 1000)
    if credential.last_refresh_at_ms:
        document["auth"]["lastRefreshTime"] = int(credential.last_refresh_at_ms / 1000)
    if credential.source == "desktop" and credential.file_path:
        document["refreshedFrom"] = Path(credential.file_path).name
    elif credential.refreshed_from:
        document["refreshedFrom"] = credential.refreshed_from

    path = directory / f"{credential.account_id}.json"
    fd, temporary = tempfile.mkstemp(dir=str(directory))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


async def refresh_credential(
    credential: WorkBuddyCredential,
    *,
    cn_base: str = "",
    timeout: float = 20.0,
) -> WorkBuddyCredential:
    import httpx

    if not credential.refresh_token:
        raise RuntimeError("workbuddy: credential has no refresh token")
    url = f"{chat_base(credential, cn_base)}{REFRESH_PATH}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.post(url, headers=refresh_headers(credential))
    try:
        envelope = response.json()
    except Exception as exc:
        raise RuntimeError(
            f"workbuddy token refresh failed: HTTP {response.status_code}"
        ) from exc
    if response.status_code >= 400 or not isinstance(envelope, dict) or envelope.get("code") not in (0, None):
        code = envelope.get("code") if isinstance(envelope, dict) else None
        msg = envelope.get("msg") if isinstance(envelope, dict) else ""
        raise RuntimeError(
            f"workbuddy token refresh rejected: HTTP {response.status_code} code={code} {msg}"
        )
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    access = data.get("accessToken")
    if not isinstance(access, str) or not access:
        raise RuntimeError("workbuddy token refresh returned no accessToken")
    now_ms = int(time.time() * 1000)
    updated = WorkBuddyCredential(
        access_token=access,
        refresh_token=(
            data.get("refreshToken")
            if isinstance(data.get("refreshToken"), str) and data.get("refreshToken")
            else credential.refresh_token
        ),
        expires_at_ms=(
            now_ms + int(data["expiresIn"]) * 1000
            if isinstance(data.get("expiresIn"), (int, float)) and data.get("expiresIn") > 0
            else credential.expires_at_ms
        ),
        refresh_expires_at_ms=(
            now_ms + int(data["refreshExpiresIn"]) * 1000
            if isinstance(data.get("refreshExpiresIn"), (int, float)) and data.get("refreshExpiresIn") > 0
            else credential.refresh_expires_at_ms
        ),
        domain=(
            data.get("domain")
            if isinstance(data.get("domain"), str) and data.get("domain")
            else credential.domain
        ),
        uid=credential.uid,
        enterprise_id=credential.enterprise_id,
        nickname=credential.nickname,
        display_name=credential.display_name,
        enterprise_user_name=credential.enterprise_user_name,
        uin=credential.uin,
        source="vault",
        file_path=credential.file_path,
        is_live=False,
        last_refresh_at_ms=now_ms,
        refreshed_from=(
            Path(credential.file_path).name if credential.source == "desktop" and credential.file_path else credential.refreshed_from
        ),
        refreshed_at_ms=now_ms,
    )
    return updated


async def ensure_fresh_credential(
    credential: WorkBuddyCredential,
    data_dir: Path,
    *,
    cn_base: str = "",
    force: bool = False,
) -> WorkBuddyCredential:
    now_ms = int(time.time() * 1000)
    still_valid = credential.expires_at_ms == 0 or now_ms < credential.expires_at_ms - REFRESH_MARGIN_MS
    if still_valid and not force:
        return credential
    if not credential.refresh_token:
        if credential.expires_at_ms and now_ms >= credential.expires_at_ms:
            raise CredentialUnavailable("WorkBuddy 登录已过期，请重新登录桌面端或提供新的 access_token。")
        return credential
    try:
        updated = await refresh_credential(credential, cn_base=cn_base)
        save_vault_credential(data_dir, updated)
        return updated
    except Exception:
        if credential.expires_at_ms == 0 or now_ms < credential.expires_at_ms:
            return credential
        raise


def device_salt(data_dir: Path) -> str:
    path = Path(data_dir) / "device-salt.json"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        salt = parsed.get("salt") if isinstance(parsed, dict) else None
        if isinstance(salt, str) and len(salt) == 64 and all(c in "0123456789abcdef" for c in salt):
            return salt
    except Exception:
        pass
    salt = secrets.token_hex(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"salt": salt}, handle)
        os.replace(temporary, path)
    except Exception:
        pass
    return salt


def delete_vault_credential(
    data_dir: Path,
    region: str = "",
    account_id: str = "",
) -> int:
    """Remove plugin-owned vault credential file(s). Desktop auth is untouched."""
    import re

    vault_root = Path(data_dir) / "vault"
    if not vault_root.is_dir():
        return 0
    removed = 0
    regions = [region] if region in ("cn", "global") else ["cn", "global"]
    for item in regions:
        directory = vault_root / item
        if not directory.is_dir():
            continue
        if account_id:
            if not re.fullmatch(r"[0-9a-f]{24}", account_id):
                continue
            path = directory / f"{account_id}.json"
            if path.is_file():
                path.unlink()
                removed += 1
        else:
            for path in directory.glob("*.json"):
                path.unlink()
                removed += 1
    return removed
