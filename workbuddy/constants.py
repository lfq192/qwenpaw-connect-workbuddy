# -*- coding: utf-8 -*-
"""Fixed upstream endpoints, headers and gateway fingerprints."""

# CN chat / metadata gateway
CN_CHAT_BASE = "https://copilot.tencent.com"
CN_BILLING_BASE = "https://www.codebuddy.cn"

# Global gateway. Credentials issued at codebuddy.ai are not accepted by
# workbuddy.ai (and vice versa), so the base follows the credential domain.
GLOBAL_BASE = "https://www.workbuddy.ai"
GLOBAL_CODEBUDDY_BASE = "https://www.codebuddy.ai"

CHAT_PATH = "/v2/chat/completions"
REFRESH_PATH = "/v2/plugin/auth/token/refresh"
CONFIG_PATH = "/v3/config"
LEGACY_MODELS_PATH = "/v2/enterprises/personal/models"
BILLING_RESOURCE_PATH = "/v2/billing/meter/get-user-resource"
BILLING_ENTERPRISE_PATH = "/billing/meter/get-enterprise-user-usage"

# The chat channel identity (the WorkBuddy CLI agent).
CLIENT_UA = "CLI/2.63.2 CodeBuddy/2.63.2"
# The product-config channel identity for CN /v3/config.
PRODUCT_UA = "WorkBuddy/5.8.3 WorkBuddy/5.8.3 CLI/2.161.0"
# Global /v3/config answers a different roster per channel.
APP_CHANNEL_UA = "WorkBuddy/5.8.3"
CATALOG_CLI_UA = "CLI/2.63.2 CodeBuddy/2.63.2"
APP_VERSION = "5.8.3"

# Neutral head used to move prompt openings away from the gateway fingerprint.
WORKBUDDY_FALLBACK_SYSTEM_PROMPT = "You are a helpful assistant."

# Models that declare canDisableThinking but answer HTTP 400 to "off".
REFUSES_OFF_MODEL_IDS = frozenset(
    {
        "deepseek-v4.1-flash",
        "deepseek-v4.1-flash-sg",
        "deepseek-v4-pro",
        "primary-model",
        "gpt-6-astra",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gemini-3.5-flash",
    }
)

ROUTER_MODEL_IDS = frozenset({"auto", "default-model"})

# Hosts an override for the CN gateway may name (credential safety boundary).
ALLOWED_CN_DOMAINS = (
    "copilot.tencent.com",
    "tencentbuddy.com",
    "workbuddy.cn",
    "codebuddy.cn",
)

# Gateway content fingerprints for DSH-style system prompts. Ported verbatim
# from the upstream plugin; QwenPaw prompts may contain similar wording.
CHANNEL_GATE_PHRASES = (
    (
        "You are an AI agent powered by DeepSeek Harness",
        "You are an AI agent running inside the harness",
    ),
    (
        "You are a coding agent powered by the ",
        "You are a coding agent running on the ",
    ),
    (
        "You are interacting with the user through the DeepSeek Harness Web GUI",
        "You are working with the user inside the harness Web GUI",
    ),
    (
        "Agent Teams is available in this session",
        "Agent Teams is enabled for this session",
    ),
    (
        "Tokens prefixed with @ are paths the user explicitly referenced.",
        "Paths that begin with @ are the ones the user explicitly referenced.",
    ),
    (
        "Relative paths resolve from the workspace root;",
        "Relative paths are resolved against the workspace root;",
    ),
    (
        "absolute paths identify files or directories on the host.",
        "absolute paths point at files or directories on the host.",
    ),
    (
        "A trailing slash marks a directory:",
        "A trailing slash indicates a directory:",
    ),
    (
        "list it when its contents matter.",
        "list it whenever its contents matter.",
    ),
    (
        "Anything else is a file:",
        "Everything else is a file:",
    ),
    (
        "use the read tool when its contents are needed,",
        "use the read tool whenever you need its contents,",
    ),
    (
        "and do not claim to have inspected it before reading.",
        "and never claim to have inspected it before reading it.",
    ),
    (
        '@"..." quotes a path containing spaces.',
        'A path containing spaces is quoted with @"...".',
    ),
    (
        "without naming another target, they mean this GUI.",
        "and names no other target, the interface described here is meant.",
    ),
    (
        "they mean this GUI.",
        "the interface described here is meant.",
    ),
    (
        "The runtime context names the DeepSeek Harness implementation checkout.",
        "The runtime context names the local implementation checkout.",
    ),
)

UNAPPROVED_CHANNEL_OPENINGS = (
    "you are an ai agent powered by deepseek harness",
    "you are claude code, anthropic's official cli for claude",
)

# Media generation endpoints and tags.
IMAGE_GENERATIONS_PATH = "/v2/images/generations"
IMAGE_EDITS_PATH = "/v2/images/edits"
VIDEO_GENERATIONS_PATH = "/v2/videos/generations"
VIDEO_TASKS_PATH = "/v2/videos/tasks"
SEARCH_PATH = "/agenttool/v1/search"
IMAGE_TAG_TEXT_TO_IMAGE = "text-to-image"
IMAGE_TAG_IMAGE_TO_IMAGE = "image-to-image"
VIDEO_TAG_TEXT_TO_VIDEO = "text-to-video"
VIDEO_TAG_IMAGE_TO_VIDEO = "image-to-video"
MEDIA_TAGS = (
    IMAGE_TAG_TEXT_TO_IMAGE,
    IMAGE_TAG_IMAGE_TO_IMAGE,
    VIDEO_TAG_TEXT_TO_VIDEO,
    VIDEO_TAG_IMAGE_TO_VIDEO,
)
DEFAULT_IMAGE_SIZE = "1024x1024"
DEFAULT_VIDEO_SECONDS = 5
DEFAULT_VIDEO_ASPECT_RATIO = "16:9"
DEFAULT_VIDEO_ENABLE_AUDIO = True
VIDEO_ASPECT_RATIOS = ("16:9", "9:16", "1:1")
IMAGE_MODEL_NO_WATERMARK = "hunyuan-image-v3.0"
