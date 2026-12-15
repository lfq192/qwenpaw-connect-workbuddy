# -*- coding: utf-8 -*-
"""Optional decryption of WorkBuddy desktop encrypted credential fields.

WorkBuddy desktop builds may wrap accessToken/refreshToken in an AES-256-GCM
envelope. The field key is derived by asking the installed app's Electron
native binding for its payload, exactly as the original DSH plugin does.
Without the desktop app present, encrypted credentials are reported as
unreadable instead of being misreported as "signed out".
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional

AAD_DOMAIN = b"WB-AAD\0"
STANDARD_FORMAT_ID = {"file": "WBEF1", "field": "WBEV1", "record": "WBER1", "stream": "WBES1"}
FRAMING_CODE = {"file": 1, "field": 2, "record": 3, "stream": 4}
SYMMETRIC_SCHEME = "sym-v1"

_cached_key: Optional[bytes] = None
_failed_at: float = 0.0
_FAILURE_TTL = 60.0


def is_encrypted_field_wrapper(value: Any) -> bool:
    if not isinstance(value, dict):
        return False
    return (
        set(value.keys()) == {"$wbEncrypted", "envelope"}
        and value.get("$wbEncrypted") == 1
        and isinstance(value.get("envelope"), str)
    )


def _uint32(value: int) -> bytes:
    return value.to_bytes(4, "big")


def _len_prefixed(value: str) -> bytes:
    raw = value.encode("utf-8")
    return _uint32(len(raw)) + raw


def _field_aad(key_id: str, suite: int) -> bytes:
    return b"".join(
        [
            AAD_DOMAIN,
            bytes([1]),
            _len_prefixed(STANDARD_FORMAT_ID["field"]),
            _len_prefixed(SYMMETRIC_SCHEME),
            _uint32(int(suite)),
            _len_prefixed(key_id),
            bytes([FRAMING_CODE["field"]]),
            bytes([0]),
            bytes([0]),
        ]
    )


def derive_key_id(key: bytes) -> str:
    return hashlib.sha256(key).hexdigest()[:16]


def derive_key(payload_json: str) -> bytes:
    payload = json.loads(payload_json)
    if not isinstance(payload, dict):
        raise ValueError("workbuddy at-rest key payload is not an object")
    secret = payload.get("atRestSecretKey")
    if not isinstance(secret, str) or not secret:
        raise ValueError("workbuddy at-rest key payload has no atRestSecretKey")
    return hashlib.sha256(secret.encode("utf-8")).digest()


def open_encrypted_field(field: Dict[str, Any], key: bytes) -> str:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    envelope = json.loads(base64.b64decode(field["envelope"]).decode("utf-8"))
    if not isinstance(envelope, dict):
        raise ValueError("workbuddy encrypted field envelope is not an object")
    suite = envelope.get("suite")
    key_id = envelope.get("keyId")
    nonce = envelope.get("nonce")
    auth_tag = envelope.get("authTag")
    ciphertext = envelope.get("ciphertext")
    if not isinstance(suite, int) or not isinstance(key_id, str):
        raise ValueError("workbuddy encrypted field envelope is missing suite or keyId")
    if not all(isinstance(v, str) for v in (nonce, auth_tag, ciphertext)):
        raise ValueError("workbuddy encrypted field envelope is incomplete")
    if key_id != derive_key_id(key):
        raise ValueError("workbuddy encrypted field belongs to another key")
    aad = _field_aad(key_id, suite)
    raw = base64.b64decode(ciphertext) + base64.b64decode(auth_tag)
    plaintext = AESGCM(key).decrypt(base64.b64decode(nonce), raw, aad)
    return plaintext.decode("utf-8")


def _macos_executable(bundle: Path) -> Optional[Path]:
    plist = bundle / "Contents" / "Info.plist"
    try:
        text = plist.read_text(encoding="utf-8")
    except OSError:
        return None
    import re

    match = re.search(r"<key>\s*CFBundleExecutable\s*</key>\s*<string>([^<]*)</string>", text)
    if not match:
        return None
    name = match.group(1).strip()
    if not name or "/" in name or "\\" in name:
        return None
    exe = bundle / "Contents" / "MacOS" / name
    return exe if exe.exists() else None


def find_app_executable() -> Optional[str]:
    override = (os.environ.get("WORKBUDDY_APP_EXECUTABLE") or "").strip()
    if override and Path(override).exists():
        return override
    candidates: list[Path] = []
    home = Path.home()
    if sys.platform == "darwin":
        for bundle_name in ("WorkBuddy.app", "WorkBuddy AI.app"):
            for base in (Path("/Applications"), home / "Applications"):
                candidates.append(base / bundle_name)
        for bundle in candidates:
            exe = _macos_executable(bundle)
            if exe:
                return str(exe)
    elif sys.platform.startswith("win"):
        local = Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local"))
        roaming = Path(os.environ.get("APPDATA") or (home / "AppData" / "Roaming"))
        for base in (
            home / ".workbuddy" / "auth",
            local / "Programs" / "WorkBuddy",
            local / "WorkBuddy",
            roaming / "WorkBuddy",
        ):
            for name in ("WorkBuddy.exe", "workbuddy.exe"):
                candidates.append(base / name)
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
    return None


def read_at_rest_key() -> Optional[bytes]:
    global _cached_key, _failed_at
    if _cached_key is not None:
        return _cached_key
    now = time.time()
    if _failed_at and now - _failed_at < _FAILURE_TTL:
        return None
    executable = find_app_executable()
    if not executable:
        _failed_at = now
        return None
    source = (
        "try{process.stdout.write(process._linkedBinding("
        "'electron_browser_workbuddy_storage').loggerGet())}"
        "catch(e){process.exitCode=3;process.stderr.write(String(e&&e.message||e))}"
    )
    env = dict(os.environ)
    env["ELECTRON_RUN_AS_NODE"] = "1"
    try:
        completed = subprocess.run(
            [executable, "-e", source],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except Exception:
        _failed_at = now
        return None
    payload = (completed.stdout or "").strip()
    if completed.returncode != 0 or not payload:
        _failed_at = now
        return None
    try:
        _cached_key = derive_key(payload)
    except Exception:
        _failed_at = now
        return None
    return _cached_key
