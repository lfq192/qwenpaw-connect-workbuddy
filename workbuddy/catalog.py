# -*- coding: utf-8 -*-
"""Parse WorkBuddy catalog documents and map models to QwenPaw ModelInfo."""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from .constants import REFUSES_OFF_MODEL_IDS, ROUTER_MODEL_IDS
from .models import WorkBuddyReasoning, WorkBuddyUpstreamModel

_EFFORT_LADDER = ("low", "medium", "high", "xhigh", "max")
_ALLOWED_THINKING_EFFORTS = ("minimal", "low", "medium", "high", "xhigh", "max")


def parse_credit_multiplier(value: Any) -> Optional[float]:
    if not isinstance(value, str):
        return None
    match = re.search(r"x\s*([0-9]*\.?[0-9]+)", value, re.IGNORECASE)
    if not match:
        return None
    try:
        parsed = float(match.group(1))
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _is_singular_effort_form(raw: Dict[str, Any]) -> bool:
    return (
        isinstance(raw.get("effort"), str)
        and not isinstance(raw.get("supportedEfforts"), list)
        and not isinstance(raw.get("defaultEffort"), str)
        and not isinstance(raw.get("canDisableThinking"), bool)
    )


def parse_reasoning(value: Any) -> Optional[WorkBuddyReasoning]:
    if not isinstance(value, dict):
        return None
    effort = value.get("effort") if isinstance(value.get("effort"), str) else None
    if isinstance(value.get("supportedEfforts"), list):
        supported = [str(item) for item in value["supportedEfforts"] if isinstance(item, str)]
    elif effort is not None:
        supported = list(_EFFORT_LADDER) if effort in _EFFORT_LADDER else [effort]
    else:
        supported = []
    default_effort = value.get("defaultEffort") if isinstance(value.get("defaultEffort"), str) else effort
    if isinstance(value.get("canDisableThinking"), bool):
        can_disable: Optional[bool] = bool(value["canDisableThinking"])
    elif _is_singular_effort_form(value):
        can_disable = True
    else:
        can_disable = None
    if not supported and default_effort is None and can_disable is None:
        return None
    return WorkBuddyReasoning(
        supported_efforts=supported,
        default_effort=default_effort,
        can_disable_thinking=can_disable,
    )


def parse_upstream_model(value: Any) -> Optional[WorkBuddyUpstreamModel]:
    if not isinstance(value, dict):
        return None
    model_id = value.get("id") if isinstance(value.get("id"), str) else ""
    if not model_id or value.get("disabled") is True:
        return None
    input_tokens = value.get("maxInputTokens")
    output_tokens = value.get("maxOutputTokens")
    if not isinstance(input_tokens, (int, float)) or isinstance(input_tokens, bool) or input_tokens <= 0:
        return None
    if not isinstance(output_tokens, (int, float)) or isinstance(output_tokens, bool) or output_tokens <= 0:
        return None
    name = value.get("name") if isinstance(value.get("name"), str) and value.get("name") else model_id
    if value.get("disabledMultimodal") is True:
        supports_images = False
    elif isinstance(value.get("supportsImages"), bool):
        supports_images = bool(value["supportsImages"])
    else:
        supports_images = None
    supports_tool = value.get("supportsToolCall") if isinstance(value.get("supportsToolCall"), bool) else None
    return WorkBuddyUpstreamModel(
        id=model_id,
        name=str(name),
        context_window=int(input_tokens),
        max_tokens=int(output_tokens),
        credit_multiplier=parse_credit_multiplier(value.get("credits")),
        supports_images=supports_images,
        reasoning=parse_reasoning(value.get("reasoning")),
        supports_tool_call=supports_tool,
        description_zh=value.get("descriptionZh") if isinstance(value.get("descriptionZh"), str) else None,
        description_en=value.get("descriptionEn") if isinstance(value.get("descriptionEn"), str) else None,
    )


def is_router_model_id(model_id: str) -> bool:
    return model_id in ROUTER_MODEL_IDS


def select_cli_models(
    raw_models: Any,
    agents: Any,
    keep_ids: Sequence[str] = (),
) -> List[WorkBuddyUpstreamModel]:
    by_id: Dict[str, WorkBuddyUpstreamModel] = {}
    if isinstance(raw_models, list):
        for raw in raw_models:
            parsed = parse_upstream_model(raw)
            if parsed is not None:
                by_id[parsed.id] = parsed
    cli_ids: Optional[List[str]] = None
    if isinstance(agents, list):
        for agent in agents:
            if isinstance(agent, dict) and agent.get("name") == "cli" and isinstance(agent.get("models"), list):
                cli_ids = [item for item in agent["models"] if isinstance(item, str)]
                break
    ids = cli_ids if cli_ids else list(by_id.keys())
    models = [
        by_id[model_id]
        for model_id in ids
        if not is_router_model_id(model_id) and model_id in by_id
    ]
    kept = [
        by_id[model_id]
        for model_id in keep_ids
        if model_id not in ids
        and not is_router_model_id(model_id)
        and model_id in by_id
    ]
    resolved = models + kept
    if not resolved:
        raise ValueError("workbuddy model catalog resolved to an empty list")
    return resolved


def merge_model_rosters(
    primary: Sequence[WorkBuddyUpstreamModel],
    secondary: Sequence[WorkBuddyUpstreamModel],
) -> List[WorkBuddyUpstreamModel]:
    seen = {model.id for model in primary}
    merged = list(primary)
    for model in secondary:
        if model.id not in seen:
            seen.add(model.id)
            merged.append(model)
    return merged


def model_info_from_upstream(model: WorkBuddyUpstreamModel):
    """Convert one upstream model to QwenPaw's rich Provider ModelInfo."""
    from qwenpaw.providers.model_info import ModelInfo
    from qwenpaw.providers.thinking import ThinkingControl

    thinking_control = None
    if model.reasoning is not None:
        efforts = [
            effort
            for effort in model.reasoning.supported_efforts
            if effort in _ALLOWED_THINKING_EFFORTS
        ]
        if efforts:
            supports_off = bool(model.reasoning.can_disable_thinking) and model.id not in REFUSES_OFF_MODEL_IDS
            thinking_control = ThinkingControl(
                kind="effort",
                efforts=efforts,  # type: ignore[arg-type]
                supports_off=supports_off,
                wire="native",
            )

    is_free = model.credit_multiplier == 0
    max_input = max(1000, int(model.context_window or 128000))
    max_output = max(1, int(model.max_tokens or 8192))
    supports_image = bool(model.supports_images)
    supports_tool = True if model.supports_tool_call is None else bool(model.supports_tool_call)
    return ModelInfo(
        id=model.id,
        name=model.display_name(),
        max_input_length=max_input,
        max_input_length_auto_detected=max_input,
        max_output_length=max_output,
        max_output_length_source="api",
        supports_multimodal=supports_image,
        supports_image=supports_image,
        supports_video=False,
        supports_tool_calling=supports_tool,
        is_free=is_free,
        billing="free" if is_free else "paid",
        billing_source="catalog",
        relay_reasoning=True,
        thinking_control=thinking_control,
        discovery_origin="api",
    )


def catalog_to_model_infos(models: Iterable[WorkBuddyUpstreamModel]) -> List[Any]:
    result = []
    for model in models:
        try:
            result.append(model_info_from_upstream(model))
        except Exception:
            continue
    return result


def _seed(region: str) -> List[Any]:
    specs_cn: List[Tuple[str, str, int, int, Optional[float], bool]] = [
        ("glm-5.3", "GLM-5.3", 1_000_000, 48_000, None, True),
        ("deepseek-v4.1-flash", "Deepseek-V4.1-Flash", 1_000_000, 128_000, 0.0, True),
        ("deepseek-v4-pro", "Deepseek-V4-Pro", 1_000_000, 128_000, None, True),
        ("kimi-k3", "Kimi-K3", 256_000, 32_000, None, True),
        ("minimax-m3", "MiniMax-M3", 256_000, 32_000, None, True),
    ]
    specs_global: List[Tuple[str, str, int, int, Optional[float], bool]] = [
        ("gpt-5.6", "GPT-5.6", 400_000, 128_000, None, True),
        ("gemini-3.5-flash", "Gemini-3.5-Flash", 1_000_000, 64_000, None, True),
        ("glm-5.3", "GLM-5.3", 1_000_000, 48_000, None, True),
        ("kimi-k3", "Kimi-K3", 256_000, 32_000, None, True),
        ("deepseek-v4.1-flash", "Deepseek-V4.1-Flash", 1_000_000, 128_000, 0.0, True),
    ]
    specs = specs_cn if region == "cn" else specs_global
    infos = []
    for model_id, name, ctx, out, mult, images in specs:
        model = WorkBuddyUpstreamModel(
            id=model_id,
            name=name,
            context_window=ctx,
            max_tokens=out,
            credit_multiplier=mult,
            supports_images=images,
            supports_tool_call=True,
        )
        try:
            infos.append(model_info_from_upstream(model))
        except Exception:
            pass
    return infos


def seed_models(region: str) -> List[Any]:
    """Small static roster so a fresh install shows models before sync."""
    return _seed(region)


def parse_media_models(raw_models: Any) -> List[Any]:
    """Parse the media entries (image/video) from a /v3/config models array."""
    from .models import WorkBuddyMediaModel

    result: List[WorkBuddyMediaModel] = []
    if not isinstance(raw_models, list):
        return result
    for raw in raw_models:
        if not isinstance(raw, dict):
            continue
        model_id = raw.get("id") if isinstance(raw.get("id"), str) else ""
        if not model_id or raw.get("disabled") is True:
            continue
        tags = raw.get("tags")
        tag_list = [str(tag) for tag in tags if isinstance(tag, str)] if isinstance(tags, list) else []
        if not tag_list:
            continue
        name = raw.get("name") if isinstance(raw.get("name"), str) and raw.get("name") else model_id
        video_config = raw.get("videoGeneration") if isinstance(raw.get("videoGeneration"), dict) else None
        result.append(
            WorkBuddyMediaModel(
                id=model_id,
                name=str(name),
                tags=tag_list,
                video_generation=video_config,
            )
        )
    return result


def select_media_models(models: Sequence[Any], tags: Sequence[str]) -> List[Any]:
    wanted = set(tags)
    return [model for model in models if wanted.intersection(model.tags)]


def image_model_choices(models: Sequence[Any], tag: str, region: str = "cn") -> List[Any]:
    """Choices for one image tag, adding the CN watermark-free model."""
    from .constants import IMAGE_MODEL_NO_WATERMARK, IMAGE_TAG_TEXT_TO_IMAGE
    from .models import WorkBuddyMediaModel

    group = [model for model in models if tag in model.tags]
    if not group or region != "cn" or tag != IMAGE_TAG_TEXT_TO_IMAGE:
        return group
    if any(model.id == IMAGE_MODEL_NO_WATERMARK for model in group):
        return group
    return group + [
        WorkBuddyMediaModel(
            id=IMAGE_MODEL_NO_WATERMARK,
            name="Hunyuan Image v3.0（无水印）",
            tags=[IMAGE_TAG_TEXT_TO_IMAGE],
        )
    ]


def pick_media_model(models: Sequence[Any], requested: Optional[str], tag: str) -> Any:
    choices = [model for model in models if tag in model.tags]
    if not choices:
        raise ValueError(f"No WorkBuddy media model supports tag {tag}")
    if requested:
        for model in choices:
            if model.id == requested:
                return model
        available = ", ".join(model.id for model in choices)
        raise ValueError(f"Model {requested} is not available for {tag}; available: {available}")
    return choices[0]
