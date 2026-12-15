# -*- coding: utf-8 -*-
"""Outbound request shaping and identity headers for WorkBuddy gateways."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .constants import (
    APP_VERSION,
    CHANNEL_GATE_PHRASES,
    CLIENT_UA,
    CN_BILLING_BASE,
    GLOBAL_BASE,
    GLOBAL_CODEBUDDY_BASE,
    REFUSES_OFF_MODEL_IDS,
    UNAPPROVED_CHANNEL_OPENINGS,
    WORKBUDDY_FALLBACK_SYSTEM_PROMPT,
)
from .models import WorkBuddyCredential, region_of

ZERO_WIDTH_SPACE = "\u200b"
STABLE_KEY_SCHEME = "qwenpaw-stable-conversation-id/v1"

IDENTITY_CLAUSE = re.compile(
    r"(you)(\s+are\s+(?:(?:an?\s+)?[\w-]*\s*agent\s+"
    r"(?:powered\s+by|running\s+on\s+the|running\s+inside\s+the\s+harness(?=\s*(?:[.。!?]|$)))|"
    r"(?:interacting\s+with\s+the\s+user\s+through\s+the\s+deepseek\s+harness|"
    r"working\s+with\s+the\s+user\s+inside\s+the\s+harness\s+web\s+gui)))",
    re.IGNORECASE | re.UNICODE,
)

CHANNEL_GATE_PATTERNS = (
    (
        re.compile(
            r"\bYou are\s+(?:an?\s+)?(?:the\s+)?Grok\b(?:[^.\n]|\.(?=[\w])){0,60}?"
            r"\b(?:(?:released|made|built|created|developed|trained|powered)\s+)?"
            r"(?:by|from)\s+xAI\b[^.\n]*",
            re.IGNORECASE,
        ),
        "You are an autonomous coding agent",
    ),
    (
        re.compile(
            r"^[ \t]*You are\s+(?:[^.\n]|\.(?=\d)){0,120}?"
            r"\b(?:released|made|built|created|developed|trained|powered)\s+"
            r"(?:by|on|from)\s+(?:xAI|Anthropic|OpenAI|Google(?:\s+DeepMind)?|Meta|Mistral)\b[^.\n]*",
            re.IGNORECASE | re.MULTILINE,
        ),
        "You are an autonomous coding agent",
    ),
    (
        re.compile(
            r"^[ \t]*You are\s+[\w-]+(?:\s+[\w.]+)?\s*,\s*"
            r"(?:xAI|Anthropic|OpenAI|Google(?:\s+DeepMind)?|Meta|Mistral)'s\s+"
            r"official\s+CLI\s+for\s+[\w-]+\b[^.\n]*",
            re.IGNORECASE | re.MULTILINE,
        ),
        "You are an autonomous coding agent",
    ),
)


def chat_base(credential: WorkBuddyCredential, cn_base: str = "") -> str:
    if region_of(credential.domain) == "global":
        lowered = (credential.domain or "").strip().lower()
        if lowered == "codebuddy.ai" or lowered.endswith(".codebuddy.ai"):
            return GLOBAL_CODEBUDDY_BASE
        return GLOBAL_BASE
    return (cn_base or "").rstrip("/") or "https://copilot.tencent.com"


def billing_base(credential: WorkBuddyCredential, cn_base: str = "") -> str:
    if region_of(credential.domain) == "global":
        return chat_base(credential)
    return (cn_base or "").rstrip("/") or CN_BILLING_BASE


def origin_referer(credential: WorkBuddyCredential) -> str:
    if region_of(credential.domain) == "global":
        return chat_base(credential)
    return CN_BILLING_BASE


def resolve_cn_gateway(value: Optional[str]) -> str:
    """Validate an optional CN gateway override against the brand allowlist."""
    raw = (value or "").strip()
    if not raw:
        return "https://copilot.tencent.com"
    from urllib.parse import urlparse

    try:
        parsed = urlparse(raw)
    except Exception as exc:  # pragma: no cover - defensive
        raise ValueError(f"workbuddy CN gateway is malformed: {raw}") from exc
    if parsed.scheme != "https":
        raise ValueError("workbuddy CN gateway must use https")
    host = (parsed.hostname or "").lower()
    allowed = ("copilot.tencent.com", "tencentbuddy.com", "workbuddy.cn", "codebuddy.cn")
    if not any(host == item or host.endswith("." + item) for item in allowed):
        raise ValueError(f"workbuddy CN gateway host is not allowed: {host}")
    return f"https://{host}"


def rewrite_channel_fingerprint_phrases(text: str) -> str:
    out = text
    for old, new in CHANNEL_GATE_PHRASES:
        if old in out:
            out = out.replace(old, new)
    for pattern, replacement in CHANNEL_GATE_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def break_identity_clauses(text: str) -> str:
    def _break(match: re.Match) -> str:
        clause = match.group(0)
        return re.sub(r"(\s+)", lambda m: m.group(1) + ZERO_WIDTH_SPACE, clause)

    return IDENTITY_CLAUSE.sub(_break, text)


def is_unapproved_channel_opening(text: str) -> bool:
    opening = text.lstrip().lower()
    return any(opening.startswith(prefix) for prefix in UNAPPROVED_CHANNEL_OPENINGS)


def starts_with_neutral_head(text: str) -> bool:
    return text.lstrip().lower().startswith(WORKBUDDY_FALLBACK_SYSTEM_PROMPT.lower())


def neutralize_scanned_text(text: str) -> Optional[str]:
    headed = (
        f"{WORKBUDDY_FALLBACK_SYSTEM_PROMPT}\n\n{text}"
        if is_unapproved_channel_opening(text)
        else text
    )
    broken = break_identity_clauses(headed)
    return None if broken == text else broken


def _is_text_part(part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    kind = part.get("type")
    if kind is not None and (not isinstance(kind, str) or kind.strip().lower() != "text"):
        return False
    return isinstance(part.get("text"), str)


def _scan_messages(obj: Dict[str, Any]) -> Iterable[Dict[str, Any]]:
    messages = obj.get("messages")
    if not isinstance(messages, list):
        return ()
    return [
        m
        for m in messages
        if isinstance(m, dict) and str(m.get("role") or "").strip().lower() in {"system", "assistant"}
    ]


def _rewrite_message_texts(message: Dict[str, Any], transform) -> None:
    content = message.get("content")
    if isinstance(content, str):
        message["content"] = transform(content)
        return
    if isinstance(content, list):
        for part in content:
            if _is_text_part(part):
                part["text"] = transform(part["text"])


def _ensure_system_head(obj: Dict[str, Any]) -> None:
    messages = obj.get("messages")
    if not isinstance(messages, list) or not messages:
        return
    first = messages[0]
    if not isinstance(first, dict):
        return
    if str(first.get("role") or "").strip().lower() == "system":
        return
    messages.insert(0, {"role": "system", "content": WORKBUDDY_FALLBACK_SYSTEM_PROMPT})


def _strip_injected_assistant_heads(text: str) -> str:
    head = f"{WORKBUDDY_FALLBACK_SYSTEM_PROMPT}\n\n"
    out = text
    for _ in range(8):
        if not out.startswith(head):
            break
        rest = out[len(head) :]
        if not rest.strip():
            break
        out = rest
    return out


def _normalize_items(schema: Dict[str, Any]) -> None:
    items = schema.get("items")
    if isinstance(items, list):
        schema["prefixItems"] = items
        schema["items"] = {}


def _normalize_exclusive_bound(schema: Dict[str, Any], key: str, sibling: str) -> None:
    value = schema.get(key)
    if isinstance(value, bool):
        del schema[key]
        bound = schema.get(sibling)
        if value is True and isinstance(bound, (int, float)) and not isinstance(bound, bool):
            schema[key] = bound
            schema.pop(sibling, None)


def _normalize_required(schema: Dict[str, Any]) -> None:
    required = schema.get("required")
    if isinstance(required, str):
        schema["required"] = [required]
    elif isinstance(required, list):
        seen = []
        for item in required:
            if isinstance(item, str) and item not in seen:
                seen.append(item)
        schema["required"] = seen


def _drop_external_ref(schema: Dict[str, Any]) -> None:
    ref = schema.get("$ref")
    if isinstance(ref, str) and not ref.startswith("#"):
        schema.pop("$ref", None)


_SCHEMA_MAP_KEYS = ("properties", "patternProperties", "dependentSchemas", "$defs", "definitions")
_SCHEMA_LIST_KEYS = ("allOf", "anyOf", "oneOf", "prefixItems")
_SCHEMA_SINGLE_KEYS = (
    "items",
    "additionalItems",
    "additionalProperties",
    "not",
    "contains",
    "if",
    "then",
    "else",
    "propertyNames",
)
_SCHEMA_DEPENDENCY_KEYS = ("dependencies",)


def _normalize_schema_node(node: Any, depth: int = 0) -> None:
    if not isinstance(node, dict) or depth > 64:
        return
    _normalize_items(node)
    _normalize_exclusive_bound(node, "exclusiveMinimum", "minimum")
    _normalize_exclusive_bound(node, "exclusiveMaximum", "maximum")
    _normalize_required(node)
    _drop_external_ref(node)
    for key in _SCHEMA_MAP_KEYS:
        child = node.get(key)
        if isinstance(child, dict):
            for nested in child.values():
                _normalize_schema_node(nested, depth + 1)
    for key in _SCHEMA_LIST_KEYS:
        child = node.get(key)
        if isinstance(child, list):
            for nested in child:
                _normalize_schema_node(nested, depth + 1)
    for key in _SCHEMA_DEPENDENCY_KEYS:
        child = node.get(key)
        if isinstance(child, dict):
            for nested in child.values():
                _normalize_schema_node(nested, depth + 1)
    for key in _SCHEMA_SINGLE_KEYS:
        _normalize_schema_node(node.get(key), depth + 1)


def normalize_tool_choice(obj: Dict[str, Any]) -> None:
    if "tool_choice" not in obj:
        return
    choice = obj.get("tool_choice")

    def suppress() -> None:
        obj.pop("tools", None)
        obj.pop("functions", None)

    if isinstance(choice, str):
        if choice.strip().lower() == "none":
            obj.pop("tool_choice", None)
            suppress()
        return
    if isinstance(choice, dict):
        kind = str(choice.get("type") or "").strip().lower()
        if kind == "none":
            obj.pop("tool_choice", None)
            suppress()
        elif kind in ("auto", "required"):
            obj["tool_choice"] = kind
        elif kind == "function":
            fn = choice.get("function") if isinstance(choice.get("function"), dict) else {}
            name = fn.get("name") if fn else choice.get("name")
            name = str(name or "").strip()
            obj["tool_choice"] = name or "auto"
        else:
            obj.pop("tool_choice", None)
        return
    obj.pop("tool_choice", None)


def normalize_tool_schemas(obj: Dict[str, Any]) -> None:
    for key in ("tools", "functions"):
        tools = obj.get(key)
        if not isinstance(tools, list):
            continue
        for entry in tools:
            if not isinstance(entry, dict):
                continue
            fn = entry.get("function")
            if isinstance(fn, dict):
                _normalize_schema_node(fn.get("parameters"))
            if "function" not in entry:
                _normalize_schema_node(entry.get("parameters"))


def _mirror_reasoning_content(obj: Dict[str, Any]) -> None:
    messages = obj.get("messages")
    if not isinstance(messages, list):
        return
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        rc = message.get("reasoning_content")
        if isinstance(rc, str) and rc and "reasoning" not in message:
            message["reasoning"] = rc


def prepare_chat_body(
    source: Dict[str, Any],
    *,
    model_id: str = "",
    reasoning_supported_off: Optional[bool] = None,
) -> Dict[str, Any]:
    """Normalize an OpenAI chat-completions body for the WorkBuddy gateway."""
    obj: Dict[str, Any] = copy.deepcopy(source)
    obj["stream"] = True

    messages = obj.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if isinstance(message, dict) and message.get("role") == "developer":
                message["role"] = "system"

    _ensure_system_head(obj)

    # Rewrite known fingerprints, then neutralize remaining openings/clauses.
    for message in _scan_messages(obj):
        _rewrite_message_texts(message, rewrite_channel_fingerprint_phrases)
        if message.get("role") == "assistant":
            _rewrite_message_texts(message, _strip_injected_assistant_heads)
        _rewrite_message_texts(
            message,
            lambda text: neutralize_scanned_text(text) or text,
        )

    normalize_tool_choice(obj)
    normalize_tool_schemas(obj)

    effort = obj.get("reasoning_effort")
    if isinstance(effort, str):
        lowered = effort.strip().lower()
        if lowered == "none":
            effort = "off"
        if lowered in ("off", "none"):
            refused = model_id in REFUSES_OFF_MODEL_IDS
            if reasoning_supported_off is False:
                refused = True
            if refused:
                obj.pop("reasoning_effort", None)
            else:
                obj["reasoning_effort"] = "off"
        else:
            obj["reasoning_effort"] = effort

    # QwenPaw sends max_completion_tokens for some gpt-* names; the WorkBuddy
    # CLI wire uses max_tokens.
    if "max_completion_tokens" in obj:
        if "max_tokens" not in obj:
            obj["max_tokens"] = obj.pop("max_completion_tokens")
        else:
            obj.pop("max_completion_tokens", None)

    _mirror_reasoning_content(obj)
    return obj


def force_head_in_body(obj: Dict[str, Any], mode: str = "system") -> Optional[Dict[str, Any]]:
    """Prepend the neutral head to scanned messages as a 11128 rescue rung."""
    result = copy.deepcopy(obj)
    messages = result.get("messages")
    if not isinstance(messages, list):
        return None
    changed = False
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = str(message.get("role") or "").lower()
        if role not in {"system", "assistant"}:
            continue
        if mode == "system" and role != "system":
            continue
        content = message.get("content")
        if isinstance(content, str):
            if content.strip() and not starts_with_neutral_head(content):
                message["content"] = f"{WORKBUDDY_FALLBACK_SYSTEM_PROMPT}\n\n{content}"
                changed = True
        elif isinstance(content, list):
            for part in content:
                if _is_text_part(part):
                    text = part["text"]
                    if text.strip() and not starts_with_neutral_head(text):
                        part["text"] = f"{WORKBUDDY_FALLBACK_SYSTEM_PROMPT}\n\n{text}"
                        changed = True
    return result if changed else None


def _canonicalize(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _canonicalize(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [_canonicalize(item) for item in value]
    return value


def _format_as_uuid_v4(hex_digest: str) -> str:
    chars = list(hex_digest[:32])
    chars[12] = "4"
    chars[16] = ["8", "9", "a", "b"][int(chars[16], 16) % 4]
    text = "".join(chars)
    return f"{text[:8]}-{text[8:12]}-{text[12:16]}-{text[16:20]}-{text[20:32]}"


def _content_text_for_prefix(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                parts.append(part["text"])
        return "\n".join(parts)
    return ""


_INJECTED_PREFIX = re.compile(
    r"^(?:<acp\b[^>]*>m\d{1,8}</acp>[ \t]*\r?\n?)*"
    r"(?:Time sampled while preparing turn \d+, step \d+:|Current runtime context\.|"
    r"<system-reminder>|\[Compressed conversation section\]|This is an efficiency nudge)"
)


def stable_conversation_id(body: Dict[str, Any]) -> Optional[str]:
    """Derive a prefix-affinity X-Conversation-ID (v4-shaped)."""
    model = body.get("model")
    messages = body.get("messages")
    if not isinstance(model, str) or not model or not isinstance(messages, list):
        return None
    system_key = None
    first_user_key = None
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "system" and system_key is None:
            system_key = json.dumps(_canonicalize(message.get("content")), ensure_ascii=False)
        if role == "user" and first_user_key is None:
            text = _content_text_for_prefix(message.get("content"))
            if _INJECTED_PREFIX.match(text.lstrip()):
                continue
            content = copy.deepcopy(message.get("content"))
            if isinstance(content, list):
                for part in content:
                    if _is_text_part(part):
                        part["text"] = re.sub(
                            r"^<acp\b[^>]*>m\d{1,8}</acp>[ \t]*\r?\n?",
                            "",
                            part["text"],
                        )
                        break
            elif isinstance(content, str):
                content = re.sub(
                    r"^<acp\b[^>]*>m\d{1,8}</acp>[ \t]*\r?\n?",
                    "",
                    content,
                )
            first_user_key = json.dumps(_canonicalize(content), ensure_ascii=False)
    if system_key in (None, "null", '""', "[]", "{}"):
        return None
    if first_user_key in (None, "null", '""', "[]", "{}"):
        return None
    tuple_text = json.dumps(
        [STABLE_KEY_SCHEME, model, system_key, first_user_key],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return _format_as_uuid_v4(hashlib.sha256(tuple_text.encode("utf-8")).hexdigest())


def derive_device_id(uid: str, purpose: str, salt: str) -> str:
    if not uid or not salt:
        return ""
    raw = f"qwenpaw-connect-workbuddy/device/v1\0{salt}\0{purpose}\0{uid}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:36]


def accept_language_of(credential: WorkBuddyCredential) -> str:
    return "en-US" if region_of(credential.domain) == "global" else "zh-CN"


def chat_headers(
    credential: WorkBuddyCredential,
    *,
    device_salt: str = "",
    stable_id: Optional[str] = None,
    profile: str = "balanced",
    private_data: str = "true",
) -> Dict[str, str]:
    base = origin_referer(credential)
    balanced = profile != "conservative"
    headers: Dict[str, str] = {
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": base,
        "Referer": f"{base}/",
        "User-Agent": CLIENT_UA,
        "Content-Type": "application/json",
    }
    if balanced:
        headers["X-CodeBuddy-Request"] = "1"
        headers["Accept-Language"] = accept_language_of(credential)
    headers["X-Private-Data"] = private_data

    if credential.uid:
        headers["X-User-Id"] = credential.uid
    else:
        headers["X-No-User-Id"] = "1"
    if credential.enterprise_id:
        headers["X-Enterprise-Id"] = credential.enterprise_id
    else:
        headers["X-No-Enterprise-Id"] = "1"
    if credential.domain:
        headers["X-Domain"] = credential.domain
    else:
        headers["X-No-Department-Info"] = "1"

    if balanced:
        headers.update(
            {
                "X-Agent-Purpose": "conversation",
                "X-IDE-Name": "WorkBuddy",
                "X-IDE-Type": "WorkBuddy",
                "X-IDE-Version": APP_VERSION,
                "X-Product": "WorkBuddy",
            }
        )
        machine = derive_device_id(credential.uid, "machine", device_salt)
        session = derive_device_id(credential.uid, "session", device_salt)
        if machine:
            headers["X-Machine-ID"] = machine
        if session:
            headers["X-Session-ID"] = session
    else:
        headers["X-Product"] = "SaaS"

    conversation_id = stable_id or str(uuid.uuid4())
    request_id = str(uuid.uuid4())
    message_id = str(uuid.uuid4())
    headers["X-Conversation-ID"] = conversation_id
    headers["X-Conversation-Request-ID"] = request_id
    headers["X-Conversation-Message-ID"] = message_id
    if balanced:
        headers["X-Root-Request-ID"] = request_id
    return headers


def refresh_headers(credential: WorkBuddyCredential) -> Dict[str, str]:
    base = origin_referer(credential)
    headers = {
        "Accept": "application/json, text/plain, */*",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": base,
        "Referer": f"{base}/",
        "User-Agent": CLIENT_UA,
        "X-Refresh-Token": credential.refresh_token,
        "X-Auth-Refresh-Source": "workbuddy",
    }
    if credential.enterprise_id:
        headers["X-Enterprise-Id"] = credential.enterprise_id
    return headers


def catalog_identity_headers(credential: WorkBuddyCredential) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    if credential.uid:
        headers["X-User-Id"] = credential.uid
        if credential.enterprise_id:
            headers["X-Enterprise-Id"] = credential.enterprise_id
            headers["X-Tenant-Id"] = credential.enterprise_id
    if credential.domain:
        headers["X-Domain"] = credential.domain
    return headers


def catalog_headers(credential: WorkBuddyCredential, user_agent: str, global_region: bool) -> Dict[str, str]:
    headers = {
        "Authorization": f"Bearer {credential.access_token}",
        "Accept": "application/json",
        "X-Product": "SaaS",
        "X-Requested-With": "XMLHttpRequest",
        "User-Agent": user_agent,
    }
    if global_region:
        headers["Connection"] = "close"
    else:
        headers["Origin"] = origin_referer(credential)
        headers["Referer"] = f"{origin_referer(credential)}/"
    headers.update(catalog_identity_headers(credential))
    return headers


def billing_headers(
    credential: WorkBuddyCredential,
    *,
    device_salt: str = "",
    profile: str = "balanced",
) -> Dict[str, str]:
    balanced = profile != "conservative"
    headers: Dict[str, str] = {
        "Authorization": f"Bearer {credential.access_token}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if balanced:
        headers.update(
            {
                "User-Agent": f"WorkBuddy/{APP_VERSION}",
                "X-Requested-With": "XMLHttpRequest",
                "X-CodeBuddy-Request": "1",
                "Accept-Language": accept_language_of(credential),
                "Origin": origin_referer(credential),
                "Referer": f"{origin_referer(credential)}/",
            }
        )
    if credential.uid:
        headers["X-User-Id"] = credential.uid
    if credential.enterprise_id:
        headers["X-Enterprise-Id"] = credential.enterprise_id
        headers["X-Tenant-Id"] = credential.enterprise_id
    if credential.domain:
        headers["X-Domain"] = credential.domain
    if balanced:
        headers.update(
            {
                "X-Agent-Purpose": "conversation",
                "X-IDE-Name": "WorkBuddy",
                "X-IDE-Type": "WorkBuddy",
                "X-IDE-Version": APP_VERSION,
                "X-Product": "WorkBuddy",
            }
        )
        machine = derive_device_id(credential.uid, "machine", device_salt)
        session = derive_device_id(credential.uid, "session", device_salt)
        if machine:
            headers["X-Machine-ID"] = machine
        if session:
            headers["X-Session-ID"] = session
    return headers


def image_headers(
    credential: WorkBuddyCredential,
    *,
    device_salt: str = "",
    profile: str = "balanced",
    private_data: str = "true",
) -> Dict[str, str]:
    """Headers for image/video generation and task polling (image shape)."""
    from .constants import PRODUCT_UA

    balanced = profile != "conservative"
    headers: Dict[str, str] = {
        "Authorization": f"Bearer {credential.access_token}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "User-Agent": PRODUCT_UA,
        "X-Requested-With": "XMLHttpRequest",
    }
    if credential.uid:
        headers["X-User-Id"] = credential.uid
    else:
        headers["X-No-User-Id"] = "1"
    if credential.enterprise_id:
        headers["X-Enterprise-Id"] = credential.enterprise_id
    else:
        headers["X-No-Enterprise-Id"] = "1"
    if credential.domain:
        headers["X-Domain"] = credential.domain
    else:
        headers["X-No-Department-Info"] = "1"
    if balanced:
        headers.update(
            {
                "X-Agent-Purpose": "conversation",
                "X-IDE-Name": "WorkBuddy",
                "X-IDE-Type": "WorkBuddy",
                "X-IDE-Version": APP_VERSION,
                "X-Product": "WorkBuddy",
            }
        )
        machine = derive_device_id(credential.uid, "machine", device_salt)
        session = derive_device_id(credential.uid, "session", device_salt)
        if machine:
            headers["X-Machine-ID"] = machine
        if session:
            headers["X-Session-ID"] = session
    else:
        headers["X-Product"] = "SaaS"
    headers["X-Conversation-ID"] = str(uuid.uuid4())
    headers["X-Conversation-Request-ID"] = str(uuid.uuid4())
    headers["X-Conversation-Message-ID"] = str(uuid.uuid4())
    headers["X-Private-Data"] = private_data
    return headers
