# -*- coding: utf-8 -*-
"""Plain data records shared by auth, catalog, upstream and provider code."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple


def _to_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return int(value)
    return default


def _expiry_to_ms(value: Any) -> int:
    """Normalize seconds/milliseconds timestamps to epoch milliseconds."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return 0
    if value <= 0:
        return 0
    return int(value if value > 1_000_000_000_000 else value * 1000)


def region_of(domain: str) -> str:
    """Map a WorkBuddy credential domain to ``cn`` or ``global``."""
    lowered = (domain or "").strip().lower()
    if lowered in ("workbuddy.ai", "codebuddy.ai"):
        return "global"
    if lowered.endswith(".workbuddy.ai") or lowered.endswith(".codebuddy.ai"):
        return "global"
    return "cn"


@dataclass
class WorkBuddyCredential:
    access_token: str
    refresh_token: str = ""
    expires_at_ms: int = 0
    refresh_expires_at_ms: Optional[int] = None
    domain: str = ""
    uid: str = ""
    enterprise_id: Optional[str] = None
    nickname: Optional[str] = None
    display_name: Optional[str] = None
    enterprise_user_name: Optional[str] = None
    uin: Optional[str] = None
    source: str = "desktop"  # desktop | vault | config
    file_path: str = ""
    is_live: bool = False
    last_refresh_at_ms: Optional[int] = None
    refreshed_from: Optional[str] = None
    refreshed_at_ms: Optional[int] = None

    @property
    def region(self) -> str:
        return region_of(self.domain)

    @property
    def account_id(self) -> str:
        import hashlib

        stable = self.uin or self.uid or self.nickname or "unknown"
        raw = f"workbuddy\0{stable}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:24]

    @property
    def label(self) -> str:
        name = self.display_name or self.enterprise_user_name or self.nickname
        if name:
            return str(name)
        if self.uin:
            return f"uin:{self.uin}"
        if self.uid:
            return f"uid:{self.uid[:8]}"
        return self.account_id[:8]

    @property
    def is_enterprise(self) -> bool:
        return bool(self.enterprise_id)

    def mask(self) -> str:
        token = self.access_token or ""
        tail = token[-4:] if len(token) >= 4 else ""
        return f"***{tail}"


@dataclass
class WorkBuddyReasoning:
    supported_efforts: List[str] = field(default_factory=list)
    default_effort: Optional[str] = None
    can_disable_thinking: Optional[bool] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "supported_efforts": list(self.supported_efforts),
            "default_effort": self.default_effort,
            "can_disable_thinking": self.can_disable_thinking,
        }


@dataclass
class WorkBuddyUpstreamModel:
    id: str
    name: str
    context_window: int
    max_tokens: int
    credit_multiplier: Optional[float] = None
    supports_images: Optional[bool] = None
    reasoning: Optional[WorkBuddyReasoning] = None
    supports_tool_call: Optional[bool] = None
    description_zh: Optional[str] = None
    description_en: Optional[str] = None

    def display_name(self) -> str:
        if self.credit_multiplier is None:
            return self.name
        return f"{self.name} · x{self.credit_multiplier:.2f}"


@dataclass
class WorkBuddyCatalogRead:
    models: List[WorkBuddyUpstreamModel]
    degraded: Optional[str] = None


@dataclass
class WorkBuddyCreditPackage:
    package_name: str
    remain: float
    size: float
    monthly: bool = False
    refresh_at_ms: Optional[int] = None
    expires_at_ms: Optional[int] = None


@dataclass
class WorkBuddyCredits:
    total: float
    packages: List[WorkBuddyCreditPackage] = field(default_factory=list)
    expiring_soon: float = 0.0
    nearest_expiry_ms: Optional[int] = None
    enterprise: bool = False

    def format_total(self) -> str:
        return f"{self.total:,.2f}"


@dataclass
class UpstreamError(Exception):
    """Classified non-2xx answer from the WorkBuddy gateway."""

    status: int
    kind: str
    message: str
    raw_body: str = ""
    code: Optional[int] = None
    request_id: Optional[str] = None

    def __str__(self) -> str:  # pragma: no cover - trivial
        return self.message

    def retryable_for_another_account(self) -> bool:
        return self.kind not in {
            "client",
            "model_busy",
            "channel_reject",
            "model_queue",
            "gateway_auth",
            "model_not_found",
            "context_too_long",
        }

    def http_status_for_client(self) -> int:
        return {
            "hard_credit": 402,
            "session_dead": 401,
            "account_restricted": 403,
            "policy_reject": 403,
            "context_too_long": 400,
            "model_busy": 429,
            "model_queue": 429,
            "model_not_found": 404,
            "channel_reject": 400,
            "gateway_auth": 401,
            "soft_rate": 429,
        }.get(self.kind, self.status if 400 <= self.status < 600 else 502)


def credential_from_mapping(data: Dict[str, Any], source: str = "config") -> Optional[WorkBuddyCredential]:
    """Build a credential from a config-style mapping (flat or nested)."""
    if not isinstance(data, dict):
        return None
    auth = data.get("auth") if isinstance(data.get("auth"), dict) else data
    account = data.get("account") if isinstance(data.get("account"), dict) else data

    def pick(mapping: Dict[str, Any], *keys: str) -> Any:
        for key in keys:
            value = mapping.get(key)
            if value is not None and value != "":
                return value
        return None

    access = pick(auth, "accessToken", "access_token")
    if not isinstance(access, str) or not access:
        return None
    refresh = pick(auth, "refreshToken", "refresh_token")
    expires = auth.get("expiresAt", auth.get("expires_at_ms", auth.get("expiresAtMs")))
    refresh_expires = auth.get("refreshExpiresAt", auth.get("refresh_expires_at_ms"))
    last_refresh = auth.get("lastRefreshTime", auth.get("last_refresh_at_ms"))
    return WorkBuddyCredential(
        access_token=access,
        refresh_token=refresh if isinstance(refresh, str) else "",
        expires_at_ms=_expiry_to_ms(expires),
        refresh_expires_at_ms=(
            _expiry_to_ms(refresh_expires) if refresh_expires is not None else None
        ),
        domain=str(pick(auth, "domain") or ""),
        uid=str(pick(account, "uid") or ""),
        enterprise_id=(
            str(pick(account, "enterpriseId", "enterprise_id"))
            if pick(account, "enterpriseId", "enterprise_id") is not None
            else None
        ),
        nickname=(
            str(pick(account, "nickname")) if pick(account, "nickname") is not None else None
        ),
        display_name=(
            str(pick(account, "displayName", "display_name"))
            if pick(account, "displayName", "display_name") is not None
            else None
        ),
        enterprise_user_name=(
            str(pick(account, "enterpriseUserName", "enterprise_user_name"))
            if pick(account, "enterpriseUserName", "enterprise_user_name") is not None
            else None
        ),
        uin=str(pick(account, "uin")) if pick(account, "uin") is not None else None,
        source=source,
        file_path=str(data.get("_file_path") or ""),
        is_live=bool(data.get("_is_live", False)),
        last_refresh_at_ms=_expiry_to_ms(last_refresh) if last_refresh is not None else None,
        refreshed_from=data.get("refreshedFrom") or data.get("refreshed_from"),
        refreshed_at_ms=_to_int(data.get("refreshedAtMs") or data.get("refreshed_at_ms"), 0) or None,
    )


@dataclass
class WorkBuddyMediaModel:
    """One media model entry from /v3/config (image or video)."""

    id: str
    name: str
    tags: List[str] = field(default_factory=list)
    video_generation: Optional[Dict[str, Any]] = None


@dataclass
class WorkBuddyImageOutcome:
    url: Optional[str] = None
    b64: Optional[str] = None
    credit: Optional[float] = None
    created: Optional[int] = None


@dataclass
class WorkBuddyCheckinStatus:
    active: bool = False
    today_checked_in: bool = False
    streak_days: int = 0
    daily_credit: float = 0
    today_credit: float = 0
    is_streak_day: bool = False
    next_streak_day: int = 0
    streak_bonus_days: int = 0
    streak_bonus_credit: float = 0
    claim_button_text: str = ""


@dataclass
class WorkBuddyBenefit:
    kind: str
    active: bool = False
    claimed: bool = False
    credit_num: float = 0
    ends_at: Optional[str] = None
    starts_at: Optional[str] = None
    claimed_at: Optional[str] = None

    @property
    def claimable(self) -> bool:
        return self.active and not self.claimed
