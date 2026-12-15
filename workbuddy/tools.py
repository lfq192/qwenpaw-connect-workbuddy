# -*- coding: utf-8 -*-
"""QwenPaw tool functions: image, video, web search, credits helpers."""

from __future__ import annotations

import base64
import mimetypes
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from .auth import CredentialUnavailable, ensure_fresh_credential, load_credentials
from .catalog import image_model_choices, pick_media_model
from .constants import (
    DEFAULT_IMAGE_SIZE,
    DEFAULT_VIDEO_ASPECT_RATIO,
    DEFAULT_VIDEO_ENABLE_AUDIO,
    DEFAULT_VIDEO_SECONDS,
    IMAGE_TAG_IMAGE_TO_IMAGE,
    IMAGE_TAG_TEXT_TO_IMAGE,
)
from .models import WorkBuddyCredential, WorkBuddyMediaModel
from .runtime import get_state

# Local constants (kept here to avoid import cycles).
MAX_INPUT_IMAGE_BYTES = 8 * 1024 * 1024
IMAGE_TIMEOUT = 180.0
VIDEO_TIMEOUT = 600.0
VIDEO_POLL_INTERVAL = 5.0
VIDEO_POLL_TIMEOUT = 540.0

_IMAGE_MIME_BY_EXTENSION = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
}


def _sniff_image_mime(data: bytes) -> str:
    if data[:4] == b"\x89PNG":
        return "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:4] == b"GIF8":
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:2] == b"BM":
        return "image/bmp"
    return "image/png"


def _is_bare_base64(value: str) -> bool:
    text = value.strip()
    if len(text) < 100 or "/" in text or "\\" in text:
        return False
    return re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", text) is not None


def _file_to_data_url(path: Path, default_mime: str = "image/png") -> str:
    data = path.read_bytes()
    if len(data) > MAX_INPUT_IMAGE_BYTES:
        raise ValueError(f"input image exceeds 8 MB: {path}")
    mime = _IMAGE_MIME_BY_EXTENSION.get(path.suffix.lower()) or _sniff_image_mime(data)
    if path.suffix.lower() in (".mp4", ".mov", ".webm", ".mkv"):
        mime = mimetypes.guess_type(str(path))[0] or "video/mp4"
    elif path.suffix.lower() in (".mp3", ".wav", ".m4a", ".aac", ".ogg"):
        mime = mimetypes.guess_type(str(path))[0] or "audio/mpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


async def _to_data_url(value: str, *, max_bytes: int = MAX_INPUT_IMAGE_BYTES) -> str:
    text = (value or "").strip()
    if not text:
        raise ValueError("empty input image reference")
    if text.startswith("data:") and ";base64," in text:
        return text
    if text.startswith(("http://", "https://")):
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            response = await client.get(text)
        if response.status_code >= 400:
            raise ValueError(f"failed to download input image: HTTP {response.status_code}")
        data = response.content
        if len(data) > max_bytes:
            raise ValueError("input image exceeds 8 MB")
        mime = response.headers.get("content-type", "").split(";")[0] or _sniff_image_mime(data)
        if not mime.startswith("image/"):
            mime = _sniff_image_mime(data)
        return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
    if text.startswith("file://"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(text)
        path = Path(unquote(parsed.path))
        return _file_to_data_url(path)
    if _is_bare_base64(text):
        raw = base64.b64decode(text)
        mime = _sniff_image_mime(raw)
        return f"data:{mime};base64,{text}"
    path = Path(text).expanduser()
    if not path.is_file():
        raise ValueError(f"input image not found: {text}")
    return _file_to_data_url(path)


async def _to_media_url(value: str, kind: str = "image") -> str:
    """Normalize reference media: http(s)/data URL kept, local file -> data URL."""
    text = (value or "").strip()
    if not text:
        raise ValueError(f"empty {kind} reference")
    if text.startswith(("data:", "http://", "https://")):
        return text
    if text.startswith("file://"):
        from urllib.parse import unquote, urlparse

        path = Path(unquote(urlparse(text).path))
        return _file_to_data_url(path)
    if _is_bare_base64(text):
        raw = base64.b64decode(text)
        mime = _sniff_image_mime(raw)
        return f"data:{mime};base64,{text}"
    path = Path(text).expanduser()
    if not path.is_file():
        raise ValueError(f"{kind} reference not found: {text}")
    return _file_to_data_url(path)


def _normalize_size(size: str) -> str:
    raw = (size or "").strip().lower().replace("*", "x").replace("×", "x")
    if raw in ("", "auto"):
        return DEFAULT_IMAGE_SIZE
    match = re.fullmatch(r"(\d+)\s*x\s*(\d+)", raw)
    if not match:
        raise ValueError(f"invalid size {size!r}; use WIDTHxHEIGHT or auto")
    width = max(512, min(2560, int(match.group(1))))
    height = max(512, min(2560, int(match.group(2))))
    max_pixels = 4_194_304
    if width * height > max_pixels:
        scale = (max_pixels / (width * height)) ** 0.5
        width = max(512, int(width * scale))
        height = max(512, int(height * scale))
        while width * height > max_pixels and (width > 512 or height > 512):
            if width >= height and width > 512:
                width -= 1
            elif height > 512:
                height -= 1
    return f"{width}x{height}"


async def _resolve_region(region: str) -> Tuple[str, WorkBuddyCredential]:
    state = get_state()
    arg = (region or "auto").strip().lower()
    if arg in ("cn", "国内", "国内版"):
        candidates = ["cn"]
    elif arg in ("global", "国际", "国际版"):
        candidates = ["global"]
    else:
        candidates = ["cn", "global"]
    last_error: Optional[Exception] = None
    for candidate in candidates:
        try:
            selected_list, _encrypted = load_credentials(
                state.data_dir, state.config, region=candidate
            )
            if not selected_list:
                continue
            credential = selected_list[0]
            client = state.client()
            credential = await ensure_fresh_credential(
                credential, state.data_dir, cn_base=client.cn_base
            )
            return candidate, credential
        except Exception as exc:
            last_error = exc
            continue
    if last_error is not None:
        raise last_error
    raise CredentialUnavailable(
        f"未找到 WorkBuddy {'/'.join(candidates)} 登录凭据，请先登录桌面端或配置 access_token"
    )


async def workbuddy_draw_image(
    prompt: str,
    image: Optional[List[str]] = None,
    size: str = DEFAULT_IMAGE_SIZE,
    model: str = "",
    region: str = "auto",
) -> str:
    """使用 WorkBuddy 账号生成图片（文生图）或修改图片（图生图）。会真实扣除 WorkBuddy 积分。

    Args:
        prompt: 画面描述或改图指令。
        image: 可选输入图片数组，每项可为本地路径、file:// URL、http(s) URL、data URL 或裸 base64；给出后走改图。
        size: 输出尺寸，写成 "宽x高"（如 1024x1024）或 auto。
        model: 可选模型 id；留空则使用该区默认图片模型。
        region: 区域，可选 auto / cn / global，默认 auto（优先国内版）。
    """
    prompt = (prompt or "").strip()
    if not prompt:
        return "错误：prompt 不能为空。"
    state = get_state()
    region_name, credential = await _resolve_region(region)
    client = state.client()
    media_models = await client.fetch_media_models(credential)
    editing = bool(image)
    tag = IMAGE_TAG_IMAGE_TO_IMAGE if editing else IMAGE_TAG_TEXT_TO_IMAGE
    choices = image_model_choices(media_models, tag, region_name)
    try:
        chosen = pick_media_model(choices, model or None, tag)
    except ValueError as exc:
        return f"错误：{exc}"
    normalized_size = _normalize_size(size)
    data_urls: List[str] = []
    if editing:
        for item in image or []:
            try:
                data_urls.append(await _to_data_url(item))
            except Exception as exc:
                return f"错误：读取输入图片失败：{exc}"
    try:
        if editing:
            outcome = await client.edit_image(
                credential,
                model=chosen.id,
                prompt=prompt,
                size=normalized_size,
                images=data_urls,
                device_salt=state.salt(),
            )
        else:
            outcome = await client.generate_image(
                credential,
                model=chosen.id,
                prompt=prompt,
                size=normalized_size,
                device_salt=state.salt(),
            )
    except Exception as exc:
        return f"WorkBuddy 生图失败：{exc}"

    lines = [
        "WorkBuddy 生图完成",
        f"区域: {region_name}",
        f"模式: {'edit' if editing else 'generate'}",
        f"模型: {chosen.id}",
        f"尺寸: {normalized_size}",
    ]
    if outcome.credit is not None:
        lines.append(f"实扣积分: {outcome.credit:g}")
    local_path = ""
    if outcome.b64:
        try:
            ext = ".png"
            raw = base64.b64decode(outcome.b64)
            if raw[:3] == b"\xff\xd8\xff":
                ext = ".jpg"
            elif raw[:4] == b"GIF8":
                ext = ".gif"
            elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
                ext = ".webp"
            directory = state.data_dir / "generated" / "images"
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / f"workbuddy-image-{int(time.time() * 1000)}{ext}"
            path.write_bytes(raw)
            local_path = str(path)
            lines.append(f"本地路径: {local_path}")
        except Exception as exc:
            lines.append(f"本地保存失败: {exc}")
    if outcome.url:
        lines.append(f"图片 URL: {outcome.url}")
        lines.append("提示：上游 URL 约 24 小时后失效，请尽快转存。")
    return "\n".join(lines)


def _video_extra_urls(value: Any, kind: str) -> List[str]:
    if value is None:
        return []
    if isinstance(value, str):
        values = [value] if value.strip() else []
    elif isinstance(value, list):
        values = [str(item) for item in value if isinstance(item, str) and item.strip()]
    else:
        raise ValueError(f"{kind} 必须是字符串数组")
    return values


async def workbuddy_draw_video(
    prompt: str,
    image: str = "",
    last_image: str = "",
    reference_images: Optional[List[str]] = None,
    reference_videos: Optional[List[str]] = None,
    reference_audios: Optional[List[str]] = None,
    model: str = "",
    seconds: int = 0,
    resolution: str = "",
    aspect_ratio: str = "",
    negative_prompt: str = "",
    enable_audio: bool = True,
    region: str = "auto",
) -> str:
    """使用 WorkBuddy 账号生成视频（文生视频 / 首尾帧图生视频 / 参考素材模式）。会真实扣除积分，耗时较长。

    Args:
        prompt: 视频画面描述。
        image: 首帧图片（本地路径、file://、http(s)、data URL 或裸 base64）。
        last_image: 尾帧图片；可与 image 配合。
        reference_images: 参考图列表（角色/场景/道具，数量受模型目录限制）。
        reference_videos: 参考视频列表。
        reference_audios: 参考音频列表。
        model: 可选视频模型 id；留空使用该区默认模型。
        seconds: 视频时长（秒）；0 表示使用模型默认值。
        resolution: 分辨率（如 720P / 1080P）；留空使用模型默认值。
        aspect_ratio: 宽高比（16:9 / 9:16 / 1:1），仅文生视频或参考模式生效。
        negative_prompt: 负向提示词。
        enable_audio: 是否启用音频。
        region: 区域，可选 auto / cn / global。
    """
    prompt = (prompt or "").strip()
    if not prompt:
        return "错误：prompt 不能为空。"
    if len(prompt) > 2500:
        return "错误：prompt 不能超过 2500 字符。"
    if len(negative_prompt or "") > 2500:
        return "错误：negative_prompt 不能超过 2500 字符。"

    state = get_state()
    region_name, credential = await _resolve_region(region)
    client = state.client()
    try:
        media_models = await client.fetch_media_models(credential)
    except Exception as exc:
        return f"WorkBuddy 视频失败：读取媒体目录失败：{exc}"

    ref_images_raw = _video_extra_urls(reference_images, "reference_images")
    ref_videos_raw = _video_extra_urls(reference_videos, "reference_videos")
    ref_audios_raw = _video_extra_urls(reference_audios, "reference_audios")
    has_visual = bool(image or last_image or ref_images_raw or ref_videos_raw)
    tag = "image-to-video" if has_visual else "text-to-video"
    choices = [m for m in media_models if tag in m.tags]
    try:
        chosen = pick_media_model(choices, model or None, tag)
    except ValueError as exc:
        return f"错误：{exc}"

    config: Dict[str, Any] = chosen.video_generation or {}
    # Reference-count validation (mirrors the original plugin's conservative rules).
    limits = (
        ("参考图", len(ref_images_raw), config.get("maxReferenceImages")),
        ("参考视频", len(ref_videos_raw), config.get("maxReferenceVideos")),
        ("参考音频", len(ref_audios_raw), config.get("maxReferenceAudios")),
    )
    for label, count, limit in limits:
        if count <= 0:
            continue
        allowed = int(limit) if isinstance(limit, (int, float)) else 0
        if allowed <= 0:
            return f"错误：模型 {chosen.id} 未声明支持{label}。"
        if count > allowed:
            return f"错误：模型 {chosen.id} 最多收 {allowed} 个{label}，收到 {count} 个。"
    if config.get("framesExclusiveWithReferenceMaterials") is True and (image or last_image) and (ref_images_raw or ref_videos_raw or ref_audios_raw):
        return "错误：该模型的首尾帧与参考素材不能同时使用。"
    if last_image and not image and config.get("lastFrameRequiresFirstFrame") is True:
        return "错误：该模型给尾帧时必须同时给首帧 image。"

    # Convert inputs.
    try:
        image_url = await _to_data_url(image) if image else ""
        last_image_url = await _to_data_url(last_image) if last_image else ""
        ref_images = [await _to_media_url(item, "image") for item in ref_images_raw]
        ref_videos = [await _to_media_url(item, "video") for item in ref_videos_raw]
        ref_audios = [await _to_media_url(item, "audio") for item in ref_audios_raw]
    except Exception as exc:
        return f"错误：读取输入素材失败：{exc}"

    # Seconds / resolution / aspect ratio.
    min_seconds = config.get("minSeconds") if isinstance(config.get("minSeconds"), (int, float)) else None
    max_seconds = config.get("maxSeconds") if isinstance(config.get("maxSeconds"), (int, float)) else None
    if seconds and seconds > 0:
        final_seconds = int(seconds)
        if min_seconds is not None and max_seconds is not None and not (min_seconds <= final_seconds <= max_seconds):
            return f"错误：时长必须在 {min_seconds} 到 {max_seconds} 秒之间（给定 {final_seconds}）。"
    else:
        final_seconds = int(config.get("defaultSeconds") or DEFAULT_VIDEO_SECONDS)

    resolutions = config.get("resolutions") if isinstance(config.get("resolutions"), list) else []
    default_resolution = config.get("defaultResolution") if isinstance(config.get("defaultResolution"), str) else ""
    warnings: List[str] = []
    if resolution:
        if resolutions:
            matched = next((r for r in resolutions if str(r).lower() == resolution.lower()), None)
            if matched is None:
                warnings.append(f"resolution {resolution} 不被模型 {chosen.id} 支持；改用 {default_resolution or '上游默认'}")
                final_resolution = default_resolution or resolution
            else:
                final_resolution = str(matched)
        else:
            final_resolution = resolution
    else:
        final_resolution = default_resolution
    if not final_resolution:
        final_resolution = "720P"

    has_frames = bool(image_url or last_image_url)
    reference_only = (not has_frames) and bool(ref_images or ref_videos)
    final_aspect = ""
    if reference_only:
        if aspect_ratio:
            allowed = config.get("aspectRatios") if isinstance(config.get("aspectRatios"), list) else list(("16:9", "9:16", "1:1"))
            if aspect_ratio not in allowed:
                return f"错误：aspect_ratio 只能是 {('、'.join(str(x) for x in allowed))} 之一。"
            final_aspect = aspect_ratio
    elif not has_frames and not ref_images and not ref_videos:
        final_aspect = aspect_ratio or DEFAULT_VIDEO_ASPECT_RATIO
        if final_aspect not in ("16:9", "9:16", "1:1"):
            return "错误：aspect_ratio 只能是 16:9、9:16、1:1 之一。"
    elif aspect_ratio and not has_frames:
        final_aspect = aspect_ratio

    body: Dict[str, Any] = {
        "prompt": prompt,
        "model": chosen.id,
        "seconds": final_seconds,
        "negative_prompt": negative_prompt or "",
        "watermark": True,
    }
    if image_url:
        body["image_url"] = image_url
    if last_image_url:
        body["last_image_url"] = last_image_url
    if ref_images:
        body["reference_images"] = [{"image_url": u} for u in ref_images]
    if ref_videos:
        body["reference_videos"] = [{"video_url": u} for u in ref_videos]
    if ref_audios:
        body["reference_audios"] = [{"audio_url": u} for u in ref_audios]
    extra: Dict[str, Any] = {
        "resolution": final_resolution,
        "enable_audio": bool(enable_audio) if enable_audio is not None else DEFAULT_VIDEO_ENABLE_AUDIO,
    }
    if final_aspect:
        extra["aspect_ratio"] = final_aspect
    body["extra_parameters"] = extra

    try:
        task_id = await client.submit_video(
            credential, body=body, device_salt=state.salt(), timeout=VIDEO_TIMEOUT
        )
        poll_interval = float(state.config.get("video_poll_interval", VIDEO_POLL_INTERVAL) or VIDEO_POLL_INTERVAL)
        poll_timeout = float(state.config.get("video_poll_timeout", VIDEO_POLL_TIMEOUT) or VIDEO_POLL_TIMEOUT)
        result = await client.poll_video_task(
            credential,
            task_id,
            device_salt=state.salt(),
            poll_interval=max(0.01, poll_interval),
            timeout=poll_timeout,
        )
    except Exception as exc:
        return f"WorkBuddy 视频失败：{exc}"

    lines = [
        "WorkBuddy 生视频完成",
        f"区域: {region_name}",
        f"模型: {chosen.id}",
        f"task_id: {task_id}",
        f"时长: {final_seconds}s",
        f"分辨率: {final_resolution}",
    ]
    if result.get("credit") is not None:
        lines.append(f"实扣积分: {result['credit']:g}")
    if warnings:
        lines.extend(f"提示: {w}" for w in warnings)
    directory = state.data_dir / "generated" / "videos"
    for index, url in enumerate(result.get("videos", [])):
        try:
            path = directory / f"workbuddy-video-{int(time.time() * 1000)}-{index}.mp4"
            await client.download_file(url, path)
            lines.append(f"本地视频: {path}")
        except Exception as exc:
            lines.append(f"视频 URL: {url}（下载失败：{exc}）")
    lines.append("提示：视频已下载到本地，可用本地路径打开或转存。")
    return "\n".join(lines)


async def workbuddy_web_search(
    query: str,
    max_results: int = 5,
    region: str = "auto",
) -> str:
    """使用 WorkBuddy 登录态进行联网搜索（结构化摘要，只读）。

    Args:
        query: 搜索关键词。
        max_results: 返回结果数量上限，默认 5。
        region: 区域，可选 auto / cn / global。
    """
    query = (query or "").strip()
    if not query:
        return "错误：query 不能为空。"
    state = get_state()
    try:
        region_name, credential = await _resolve_region(region)
        client = state.client()
        results = await client.web_search(
            credential, query, max_results=max(1, min(20, int(max_results or 5)))
        )
        if not results:
            return f"WorkBuddy 联网搜索（{region_name}）未找到结果：{query}"
    except Exception as exc:
        return f"WorkBuddy 联网搜索失败：{exc}"
    lines = [f"WorkBuddy 联网搜索（{region_name}）：{query}", ""]
    for index, item in enumerate(results, 1):
        lines.append(f"{index}. {item.get('title', '(无标题)')}")
        lines.append(f"   {item['url']}")
        if item.get("snippet"):
            lines.append(f"   {item['snippet']}")
        if item.get("date"):
            lines.append(f"   日期: {item['date']}")
    return "\n".join(lines)


def _iter_region_credentials(region_arg: str):
    state = get_state()
    arg = (region_arg or "").strip().lower()
    regions = ["cn", "global"]
    if arg in ("cn", "国内", "国内版"):
        regions = ["cn"]
    elif arg in ("global", "国际", "国际版"):
        regions = ["global"]
    for region in regions:
        try:
            credentials, _encrypted = load_credentials(
                state.data_dir, state.config, region=region
            )
        except Exception:
            credentials = []
        for credential in credentials:
            yield region, credential


async def run_checkin(region_arg: str = "") -> str:
    state = get_state()
    client = state.client()
    lines: List[str] = []
    found = False
    for region, credential in _iter_region_credentials(region_arg):
        found = True
        label = f"[{region}] {credential.label} ({credential.account_id})"
        try:
            credential = await ensure_fresh_credential(
                credential, state.data_dir, cn_base=client.cn_base
            )
            if credential.is_enterprise:
                lines.append(f"{label}: 企业账号不参与个人签到")
                continue
            status = await client.fetch_checkin_status(
                credential, device_salt=state.salt()
            )
            if not status.active:
                lines.append(f"{label}: 当前无签到活动")
                continue
            if status.today_checked_in:
                lines.append(
                    f"{label}: 今日已签到（连续 {status.streak_days} 天）"
                )
                continue
            claimed = await client.claim_daily_checkin(
                credential, device_salt=state.salt()
            )
            lines.append(
                f"{label}: 签到成功，获得 {claimed.get('credit', 0):g} 积分"
                f"（连续 {claimed.get('streak_days', status.streak_days)} 天）"
            )
        except Exception as exc:
            lines.append(f"{label}: 签到失败: {exc}")
    if not found:
        return "没有找到 WorkBuddy 登录凭据"
    return "\n".join(lines)


async def run_benefits(region_arg: str = "") -> str:
    state = get_state()
    client = state.client()
    lines: List[str] = []
    found = False
    for region, credential in _iter_region_credentials(region_arg):
        found = True
        label = f"[{region}] {credential.label} ({credential.account_id})"
        try:
            credential = await ensure_fresh_credential(
                credential, state.data_dir, cn_base=client.cn_base
            )
            benefits = await client.fetch_benefits(
                credential, device_salt=state.salt()
            )
            if not benefits:
                lines.append(f"{label}: 未读取到活动信息")
                continue
            for benefit in benefits:
                state_text = (
                    "待领取"
                    if benefit.claimable
                    else ("已领取" if benefit.claimed else "不可领取")
                )
                name = "补偿" if benefit.kind == "compensation" else "礼品"
                extra = f"，{benefit.credit_num:g} 积分"
                if benefit.ends_at:
                    extra += f"，截止 {benefit.ends_at}"
                lines.append(f"{label}: {name} - {state_text}{extra}")
        except Exception as exc:
            lines.append(f"{label}: 查询活动失败: {exc}")
    if not found:
        return "没有找到 WorkBuddy 登录凭据"
    return "\n".join(lines)


async def run_claim_benefit(kind: str, region_arg: str = "") -> str:
    kind = (kind or "").strip().lower()
    if kind not in ("compensation", "gift"):
        return "用法: /workbuddy claim <compensation|gift> [cn|global]"
    state = get_state()
    client = state.client()
    lines: List[str] = []
    found = False
    for region, credential in _iter_region_credentials(region_arg):
        found = True
        label = f"[{region}] {credential.label} ({credential.account_id})"
        try:
            credential = await ensure_fresh_credential(
                credential, state.data_dir, cn_base=client.cn_base
            )
            benefits = await client.fetch_benefits(
                credential, device_salt=state.salt()
            )
            target = next((b for b in benefits if b.kind == kind), None)
            if target is None:
                lines.append(f"{label}: 未读取到该活动状态")
                continue
            if not target.claimable:
                lines.append(
                    f"{label}: 该活动不可领取"
                    f"（active={target.active}, claimed={target.claimed}）"
                )
                continue
            await client.claim_benefit(
                credential, kind, device_salt=state.salt()
            )
            lines.append(f"{label}: 已领取 {kind} 权益")
        except Exception as exc:
            lines.append(f"{label}: 领取失败: {exc}")
    if not found:
        return "没有找到 WorkBuddy 登录凭据"
    return "\n".join(lines)
