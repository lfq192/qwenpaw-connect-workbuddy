# -*- coding: utf-8 -*-
"""QwenPaw provider classes for WorkBuddy CN and Global."""

from __future__ import annotations

import logging
from typing import Any, ClassVar, Dict, List, Optional

from qwenpaw.providers.openai_provider import OpenAIProvider

from .auth import CredentialUnavailable, credential_for_region, ensure_fresh_credential
from .catalog import catalog_to_model_infos, seed_models
from .constants import CN_CHAT_BASE, GLOBAL_BASE
from .models import UpstreamError
from .runtime import get_state

logger = logging.getLogger("qwenpaw.plugins.qwenpaw-connect-workbuddy")


def _active_shim_base_url(region: str) -> str:
    state = get_state()
    shim = state.shim
    if shim is None:
        raise RuntimeError(
            "WorkBuddy loopback shim is not running; plugin may still be loading"
        )
    return shim.base_url_for(region)


class WorkBuddyProviderBase(OpenAIProvider):
    REGION: ClassVar[str] = "cn"
    PROVIDER_ID: ClassVar[str] = "workbuddy"
    LABEL: ClassVar[str] = "WorkBuddy 国内版"
    DEFAULT_BASE_URL: ClassVar[str] = CN_CHAT_BASE

    def model_post_init(self, __context: Any = None) -> None:
        self.require_api_key = False
        self.chat_model = "OpenAIChatModel"

    @classmethod
    def get_default_models(cls):
        return seed_models(cls.REGION)

    def get_chat_model_instance(self, model_id: str):
        """Build an OpenAI-compatible model pointed at the loopback shim."""
        from agentscope.credential._openai import OpenAICredential
        from qwenpaw.providers.capping_formatter import _CappingOpenAIFormatter
        from qwenpaw.providers.openai_chat_model_compat import OpenAIChatModelCompat
        from .shim import SHIM_API_KEY

        base_url = _active_shim_base_url(self.REGION)
        credential = OpenAICredential(
            id=f"qwenpaw-{self.id}",
            api_key=SHIM_API_KEY,
            base_url=base_url,
        )
        gen_kwargs = self.get_effective_generate_kwargs(model_id)
        parameters = OpenAIChatModelCompat.Parameters(
            temperature=gen_kwargs.pop("temperature", None),
            top_p=gen_kwargs.pop("top_p", None),
        )
        disable_kwargs = self.get_agent_thinking_kwargs(model_id, "off")
        disable_kwargs.pop("disable_thinking", None)
        return OpenAIChatModelCompat(
            credential=credential,
            provider_id=self.id,
            disable_thinking_kwargs=disable_kwargs,
            usage_guard=lambda: self.check_model_billing(model_id),
            model=model_id,
            parameters=parameters,
            stream=True,
            default_headers=None,
            extra_generate_kwargs=gen_kwargs or None,
            output_token_param="max_tokens",
            context_size=self._get_context_size(model_id),
            formatter=_CappingOpenAIFormatter(
                max_bytes=self.max_inline_media_bytes,
                relay_reasoning_content=self._get_relay_reasoning(model_id),
            ),
        )

    async def _resolve_credential(self):
        state = get_state()
        selected, _all = credential_for_region(
            self.REGION, state.data_dir, state.config
        )
        if selected is None:
            raise CredentialUnavailable(
                f"未找到 WorkBuddy {'国内版' if self.REGION == 'cn' else '国际版'}登录凭据"
            )
        client = state.client()
        return await ensure_fresh_credential(
            selected, state.data_dir, cn_base=client.cn_base
        )

    async def _fetch_catalog(self, timeout: float):
        state = get_state()
        client = state.client()
        credential = await self._resolve_credential()
        try:
            catalog = await client.fetch_catalog(credential, timeout=timeout)
        except UpstreamError as exc:
            if exc.kind != "session_dead":
                raise
            refreshed = await ensure_fresh_credential(
                credential,
                state.data_dir,
                cn_base=client.cn_base,
                force=True,
            )
            catalog = await client.fetch_catalog(refreshed, timeout=timeout)
        state.catalogs[self.REGION] = catalog.models
        return catalog

    async def fetch_models(self, timeout: float = 10):
        catalog = await self._fetch_catalog(max(1.0, float(timeout)))
        models = catalog_to_model_infos(catalog.models)
        if not models:
            raise ValueError("WorkBuddy catalog returned no usable models")
        return models

    async def check_connection(self, timeout: float = 5):
        try:
            catalog = await self._fetch_catalog(max(1.0, float(timeout)))
            note = f"（目录降级：{catalog.degraded}）" if catalog.degraded else ""
            return (
                True,
                f"{self.LABEL}: 已连接，读取到 {len(catalog.models)} 个模型{note}",
            )
        except Exception as exc:
            return False, f"{self.LABEL}: {exc}"


class WorkBuddyCNProvider(WorkBuddyProviderBase):
    REGION: ClassVar[str] = "cn"
    PROVIDER_ID: ClassVar[str] = "workbuddy"
    LABEL: ClassVar[str] = "WorkBuddy 国内版"
    DEFAULT_BASE_URL: ClassVar[str] = CN_CHAT_BASE


class WorkBuddyGlobalProvider(WorkBuddyProviderBase):
    REGION: ClassVar[str] = "global"
    PROVIDER_ID: ClassVar[str] = "workbuddy-global"
    LABEL: ClassVar[str] = "WorkBuddy 国际版"
    DEFAULT_BASE_URL: ClassVar[str] = GLOBAL_BASE
