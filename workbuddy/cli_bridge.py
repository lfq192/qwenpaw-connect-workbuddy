# -*- coding: utf-8 -*-
"""CodeBuddy CLI bridge: run the local CodeBuddy CLI as an agent tool.

Ported from dsh-connect-workbuddy's cli-bridge (MIT). The CLI runs one
stream-json turn per call with a WorkBuddy vault token supplied through
``CODEBUDDY_AUTH_TOKEN``. Default permission mode is read-only ``dontAsk``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .auth import ensure_fresh_credential, load_credentials
from .models import WorkBuddyCredential
from .runtime import get_state

CLI_PACKAGE_PATH = ("@tencent-ai", "codebuddy-code", "bin", "codebuddy")
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_ASSISTANT_CHARS = 2_000_000
EXIT_GRACE_SECONDS = 3.0
DEFAULT_TIMEOUT_SECS = 900
DEFAULT_MAX_TURNS = 10
DEFAULT_MAX_REPLY_CHARS = 60000
MAX_REPLY_CHARS_CAP = 400000

DENY_REASON = "该操作需要用户交互授权，当前为非交互会话，已自动拒绝。"
REVIEW_BRIEF = (
    "请评审当前工作区未提交的改动。先运行 git diff 查看变更，只报告你确实看到的问题"
    "（按严重程度排序，注明文件与行号）；不要修改任何文件。"
)
REVIEW_PERMISSION_MODE = "dontAsk"
EDIT_PERMISSION_MODE = "acceptEdits"

AUTH_FAILURE_RE = re.compile(
    r"\b401\b|Authentication required|/login command|invalid[_-]?api[_-]?key",
    re.IGNORECASE,
)


def _bridge_config() -> Dict[str, Any]:
    state = get_state()
    raw = state.config.get("cli_bridge")
    if not isinstance(raw, dict):
        raw = state.config.get("cliBridge")
    return dict(raw) if isinstance(raw, dict) else {}


def _cfg_bool(config: Dict[str, Any], key: str, default: bool) -> bool:
    value = config.get(key)
    return value if isinstance(value, bool) else default


def _cfg_str(config: Dict[str, Any], key: str, default: str = "") -> str:
    value = config.get(key)
    return value.strip() if isinstance(value, str) else default


def _cfg_int(config: Dict[str, Any], key: str, default: int, cap: int) -> int:
    value = config.get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    return max(1, min(cap, int(value)))


def bridge_enabled() -> bool:
    return _cfg_bool(_bridge_config(), "enabled", False)


def _cli_roots() -> List[Path]:
    home = Path.home()
    roots: List[Path] = []
    # `npm root -g` is the most reliable location when npm is installed.
    try:
        completed = subprocess.run(
            ["npm", "root", "-g"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        root = (completed.stdout or "").strip()
        if completed.returncode == 0 and root:
            roots.append(Path(root))
    except Exception:
        pass
    roots.extend(
        [
            home / ".npm-global" / "lib" / "node_modules",
            Path("/usr/local/lib/node_modules"),
            Path("/usr/lib/node_modules"),
            home / "AppData" / "Roaming" / "npm" / "node_modules",
        ]
    )
    nvm = home / ".nvm" / "versions" / "node"
    if nvm.is_dir():
        roots.extend(sorted(nvm.glob("*/lib/node_modules"), reverse=True))
    volta = home / ".volta" / "tools" / "image" / "node"
    if volta.is_dir():
        roots.extend(sorted(volta.glob("*/lib/node_modules"), reverse=True))
    pnpm = home / ".local" / "share" / "pnpm" / "global"
    if pnpm.is_dir():
        roots.extend(sorted(pnpm.glob("*/node_modules"), reverse=True))
    return roots


def resolve_cli_entry(binary: str = "") -> Tuple[Optional[str], str]:
    """Return (entry_path, error_message)."""
    if binary:
        path = Path(binary).expanduser()
        if sys.platform.startswith("win") and path.suffix.lower() in (".cmd", ".bat"):
            return None, (
                f"cli_bridge.binary 指向了批处理包装 {binary}；请改成包内的 JS 入口 "
                f"node_modules/@tencent-ai/codebuddy-code/bin/codebuddy。"
            )
        if not path.is_file():
            return None, f"cli_bridge.binary 指定的路径不存在：{binary}"
        return str(path), ""
    for root in _cli_roots():
        candidate = root.joinpath(*CLI_PACKAGE_PATH)
        if candidate.is_file():
            return str(candidate), ""
    return None, (
        "没有找到本机安装的 CodeBuddy CLI（@tencent-ai/codebuddy-code）。"
        "请先安装，或在插件配置 cli_bridge.binary 指定包内的 bin/codebuddy 绝对路径。"
    )


def _node_binary() -> Optional[str]:
    return shutil.which("node") or shutil.which("nodejs")


def _token_redact(text: str, token: str) -> str:
    if token and token in text:
        return text.replace(token, "***")
    return text


def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    try:
        if sys.platform.startswith("win"):
            subprocess.run(
                ["taskkill", "/pid", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


@dataclass
class CliTurnOutcome:
    text: str = ""
    session_id: str = ""
    is_error: bool = False
    errors: List[str] = field(default_factory=list)
    subtype: str = ""
    tool_counts: Dict[str, int] = field(default_factory=dict)
    denied_tools: List[str] = field(default_factory=list)
    num_turns: int = 0
    stderr: str = ""
    exit_code: Optional[int] = None

    @property
    def auth_failed(self) -> bool:
        if not self.is_error:
            return False
        channel = "\n".join(self.errors) + "\n" + (self.subtype or "")
        return bool(AUTH_FAILURE_RE.search(channel))


async def _run_one_turn(
    *,
    entry: str,
    cwd: str,
    token: str,
    prompt: str,
    permission_mode: str,
    max_turns: int,
    timeout_secs: int,
    model: str = "",
    effort: str = "",
    append_system_prompt: str = "",
    session_id: str = "",
    continue_session: bool = False,
) -> CliTurnOutcome:
    node = _node_binary()
    if not node:
        raise RuntimeError("未找到 node 可执行文件，无法启动 CodeBuddy CLI")
    args = [
        node,
        entry,
        "-p",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        str(max_turns),
        "--permission-mode",
        permission_mode,
    ]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    if append_system_prompt:
        args += ["--append-system-prompt", append_system_prompt]
    if session_id:
        args += ["--session-id", session_id]
    if continue_session:
        args.append("--continue")

    env = dict(os.environ)
    env["CODEBUDDY_AUTH_TOKEN"] = token
    env["CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS"] = "1"

    proc = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=not sys.platform.startswith("win"),
    )

    outcome = CliTurnOutcome()
    assistant_chunks: List[str] = []
    assistant_chars = 0
    stderr_chunks: List[str] = []
    stderr_task: Optional[asyncio.Task] = None

    async def _read_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(4096)
            if not chunk:
                break
            stderr_chunks.append(chunk.decode("utf-8", errors="replace"))
            if sum(len(c) for c in stderr_chunks) > 32768:
                stderr_chunks[:] = stderr_chunks[-8:]

    stderr_task = asyncio.create_task(_read_stderr())

    async def _send(frame: Dict[str, Any]) -> None:
        if proc.stdin is None:
            return
        try:
            proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
        except Exception:
            pass

    await _send(
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": prompt}],
            },
        }
    )

    deadline = time.monotonic() + timeout_secs
    settled = False
    buffer = b""
    assert proc.stdout is not None

    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"codebuddy exceeded its {timeout_secs}s budget")
            try:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=remaining)
            except asyncio.TimeoutError as exc:
                raise TimeoutError(f"codebuddy exceeded its {timeout_secs}s budget") from exc
            if not line:
                break
            if len(line) > MAX_FRAME_BYTES:
                raise RuntimeError("codebuddy emitted a single line longer than 8 MiB")
            text_line = line.decode("utf-8", errors="replace").strip()
            if not text_line:
                continue
            try:
                frame = json.loads(text_line)
            except Exception:
                continue
            if not isinstance(frame, dict):
                continue
            if frame.get("type") == "control_request":
                request = frame.get("request") if isinstance(frame.get("request"), dict) else {}
                tool_name = request.get("tool_name") if isinstance(request.get("tool_name"), str) else ""
                if tool_name:
                    outcome.denied_tools.append(tool_name)
                request_id = frame.get("request_id") if isinstance(frame.get("request_id"), str) else ""
                if request_id:
                    response: Dict[str, Any] = {"allowed": False, "reason": DENY_REASON}
                    if tool_name == "ExitPlanMode":
                        response["interrupt"] = True
                    await _send(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": request_id,
                                "response": response,
                            },
                        }
                    )
                continue
            if frame.get("type") == "assistant":
                message = frame.get("message") if isinstance(frame.get("message"), dict) else {}
                blocks = message.get("content") if isinstance(message.get("content"), list) else frame.get("content")
                if isinstance(blocks, list):
                    for block in blocks:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") == "text" and isinstance(block.get("text"), str):
                            assistant_chars += len(block["text"])
                            if assistant_chars > MAX_ASSISTANT_CHARS:
                                raise RuntimeError("codebuddy produced too much assistant text in one turn")
                            assistant_chunks.append(block["text"])
                        elif block.get("type") == "tool_use" and isinstance(block.get("name"), str):
                            name = block["name"]
                            outcome.tool_counts[name] = outcome.tool_counts.get(name, 0) + 1
                continue
            if frame.get("type") == "result":
                settled = True
                outcome.text = _token_redact("\n".join(assistant_chunks).strip(), token)
                outcome.session_id = frame.get("session_id") if isinstance(frame.get("session_id"), str) else ""
                outcome.is_error = frame.get("is_error") is True
                errors = frame.get("errors")
                if isinstance(errors, list):
                    outcome.errors = [
                        _token_redact(str(item), token)
                        for item in errors
                        if isinstance(item, str)
                    ]
                outcome.subtype = frame.get("subtype") if isinstance(frame.get("subtype"), str) else ""
                num_turns = frame.get("num_turns")
                if isinstance(num_turns, int):
                    outcome.num_turns = num_turns
                break
        if not settled:
            await asyncio.sleep(0.05)
            returncode = proc.returncode
            if returncode is None:
                try:
                    returncode = await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    returncode = None
            stderr_text = _token_redact("".join(stderr_chunks)[-4000:].strip(), token)
            raise RuntimeError(
                f"codebuddy exited with code {returncode} and emitted no result frame"
                + (f"\n{stderr_text}" if stderr_text else "")
            )
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=EXIT_GRACE_SECONDS)
                except asyncio.TimeoutError:
                    _kill_process_tree(proc)
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except Exception:
                        pass
        except Exception:
            _kill_process_tree(proc)
        if stderr_task is not None:
            try:
                await asyncio.wait_for(stderr_task, timeout=1.0)
            except Exception:
                stderr_task.cancel()
        if outcome.exit_code is None:
            outcome.exit_code = proc.returncode
        if outcome.stderr == "" and stderr_chunks:
            outcome.stderr = _token_redact("".join(stderr_chunks)[-4000:], token)
    return outcome


def _candidate_tokens(region_order: str):
    state = get_state()
    order = [item.strip().lower() for item in (region_order or "cn,global").split(",") if item.strip()]
    if not order:
        order = ["cn", "global"]
    candidates: List[WorkBuddyCredential] = []
    for region in order:
        if region not in ("cn", "global"):
            continue
        try:
            credentials, _encrypted = load_credentials(
                state.data_dir, state.config, region=region
            )
        except Exception:
            credentials = []
        candidates.extend(credentials)
    return candidates


def _resolve_working_dir(working_dir: str, config: Dict[str, Any]) -> Tuple[str, str]:
    """Return (cwd, error). Relative paths are rejected like the DSH bridge."""
    state = get_state()
    explicit = (working_dir or "").strip()
    configured = _cfg_str(config, "working_dir")
    session_dir: Optional[Path] = None
    try:
        from qwenpaw.config.context import get_current_workspace_dir

        session_dir = get_current_workspace_dir()
    except Exception:
        session_dir = None

    if explicit:
        selected = Path(explicit).expanduser()
    elif configured:
        selected = Path(configured).expanduser()
    elif session_dir is not None:
        selected = Path(session_dir)
    elif _cfg_bool(config, "allow_unattended", False):
        selected = state.data_dir / "codebuddy-scratch"
        selected.mkdir(parents=True, exist_ok=True)
    else:
        return "", (
            "未指定工作目录：请传 working_dir 参数，或在 cli_bridge.working_dir 配置默认目录"
            "（或开启 cli_bridge.allow_unattended 使用临时目录）。"
        )
    if not selected.is_absolute():
        return "", f"工作目录必须是绝对路径：{selected}"
    try:
        selected = selected.resolve()
    except Exception:
        return "", f"工作目录无效：{selected}"
    if not selected.is_dir():
        return "", f"工作目录不存在或不是目录：{selected}"

    allowed_roots: List[Path] = []
    if session_dir is not None:
        allowed_roots.append(Path(session_dir).resolve())
    if configured:
        allowed_roots.append(Path(configured).expanduser().resolve())
    allowed_dirs = _cfg_str(config, "allowed_dirs")
    for item in allowed_dirs.split(","):
        item = item.strip()
        if item:
            allowed_roots.append(Path(item).expanduser().resolve())
    if explicit and allowed_roots:
        inside = False
        for root in allowed_roots:
            try:
                selected.relative_to(root)
                inside = True
                break
            except ValueError:
                continue
        if not inside:
            return "", (
                "working_dir 不在允许的目录根内；请将其加入 cli_bridge.allowed_dirs，"
                "或使用当前会话工作区。"
            )
    return str(selected), ""


def _parse_permission_mode(value: str, config: Dict[str, Any]) -> str:
    allowed = {"default", "acceptEdits", "bypassPermissions", "plan", "dontAsk", "auto"}
    mode = (value or "").strip()
    if mode:
        return mode if mode in allowed else "dontAsk"
    configured = _cfg_str(config, "permission_mode") or _cfg_str(config, "permissionMode") or "dontAsk"
    return configured if configured in allowed else "dontAsk"


async def run_codebuddy(
    *,
    prompt: str,
    working_dir: str = "",
    permission_mode: str = "",
    max_turns: int = 0,
    timeout_secs: int = 0,
    effort: str = "",
    model: str = "",
    session_id: str = "",
    continue_session: bool = False,
) -> str:
    prompt = (prompt or "").strip()
    if not prompt:
        return "错误：prompt 不能为空。"
    config = _bridge_config()
    if not config.get("enabled"):
        return "CodeBuddy CLI 路线未开启；请在插件配置中设置 cli_bridge.enabled=true 并重载插件。"
    binary = _cfg_str(config, "binary")
    entry, error = resolve_cli_entry(binary)
    if entry is None:
        return f"CodeBuddy CLI 不可用：{error}"
    cwd, error = _resolve_working_dir(working_dir, config)
    if error:
        return f"错误：{error}"

    max_turns_value = max_turns if max_turns and max_turns > 0 else _cfg_int(config, "max_turns", DEFAULT_MAX_TURNS, 100)
    timeout_value = timeout_secs if timeout_secs and timeout_secs > 0 else _cfg_int(config, "timeout_secs", DEFAULT_TIMEOUT_SECS, 1800)
    max_turns_value = max(1, min(100, max_turns_value))
    timeout_value = max(5, min(1800, timeout_value))
    mode = _parse_permission_mode(permission_mode, config)
    effort_value = (effort or _cfg_str(config, "effort")).strip()
    model_value = (model or _cfg_str(config, "model")).strip()
    append_prompt = _cfg_str(config, "append_system_prompt")
    session_continuity = _cfg_str(config, "session_continuity") or _cfg_str(config, "sessionContinuity") or "auto"
    effective_session = session_id or ""
    use_continue = False
    if not effective_session and session_continuity == "auto":
        # QwenPaw session ids are not exposed to legacy tool functions; use a
        # stable digest of the working dir when continuity is enabled.
        import hashlib

        digest = hashlib.sha256(cwd.encode("utf-8")).hexdigest()[:24]
        effective_session = f"qwenpaw-{digest}"

    state = get_state()
    client = state.client()
    last_error = ""
    candidates = _candidate_tokens(_cfg_str(config, "region_order") or _cfg_str(config, "regionOrder") or "cn,global")
    if not candidates:
        return "没有可用的 WorkBuddy 登录凭据；请先登录桌面端或配置 access_token。"
    for credential in candidates:
        try:
            credential = await ensure_fresh_credential(
                credential, state.data_dir, cn_base=client.cn_base
            )
            outcome = await _run_one_turn(
                entry=entry,
                cwd=cwd,
                token=credential.access_token,
                prompt=prompt,
                permission_mode=mode,
                max_turns=max_turns_value,
                timeout_secs=timeout_value,
                model=model_value,
                effort=effort_value,
                append_system_prompt=append_prompt,
                session_id=effective_session,
                continue_session=use_continue,
            )
            if outcome.auth_failed:
                last_error = f"凭据被 CLI 拒绝（{outcome.subtype or '401'}）"
                continue
            return _format_outcome(outcome, credential, cwd, config)
        except Exception as exc:
            last_error = str(exc)
            if isinstance(exc, TimeoutError):
                break
            continue
    return f"CodeBuddy CLI 执行失败：{last_error or '未知错误'}"


def _format_outcome(
    outcome: CliTurnOutcome,
    credential: WorkBuddyCredential,
    cwd: str,
    config: Dict[str, Any],
) -> str:
    max_chars = _cfg_int(config, "max_reply_chars", DEFAULT_MAX_REPLY_CHARS, MAX_REPLY_CHARS_CAP)
    text = outcome.text or ""
    truncated = False
    if max_chars and len(text) > max_chars:
        text = text[:max_chars] + "\n…（回复已截断）"
        truncated = True
    lines = ["CodeBuddy CLI 结果", f"账号: {credential.label}", f"工作目录: {cwd}"]
    if outcome.is_error:
        lines.append("状态: 失败")
        if outcome.errors:
            lines.append("错误: " + "; ".join(outcome.errors))
    else:
        lines.append("状态: 完成")
    if outcome.session_id:
        lines.append(f"session_id: {outcome.session_id}")
    if outcome.tool_counts:
        tools = ", ".join(f"{name} x{count}" for name, count in sorted(outcome.tool_counts.items()))
        lines.append(f"工具调用: {tools}")
    if outcome.denied_tools:
        lines.append("已拒绝的工具请求: " + ", ".join(sorted(set(outcome.denied_tools))))
    if truncated:
        lines.append("（回复已按 max_reply_chars 截断）")
    lines.append("")
    lines.append(text or "（无正文输出）")
    return "\n".join(lines)


def parse_codebuddy_command(raw: str) -> Tuple[str, str, str]:
    """Parse /codebuddy arguments into (prompt, permission_mode, label)."""
    text = (raw or "").strip()
    if not text:
        return REVIEW_BRIEF, REVIEW_PERMISSION_MODE, "未提交改动评审（只读）"
    if text.startswith("--edit"):
        rest = text[len("--edit") :].strip()
        return (rest or REVIEW_BRIEF), EDIT_PERMISSION_MODE, "允许编辑"
    return text, "dontAsk", "自定义指令"


async def codebuddy_ask(
    message: str,
    working_dir: str = "",
    permission_mode: str = "",
    max_turns: int = 0,
    timeout_secs: int = 0,
    effort: str = "",
    model: str = "",
) -> str:
    """调用本机 CodeBuddy CLI 执行一轮真实任务（读文件、跑 git、改代码），返回结论。

    Args:
        message: 交给 CodeBuddy CLI 的任务描述。
        working_dir: 工作目录绝对路径；留空使用当前会话工作区或配置的默认目录。
        permission_mode: 权限模式，默认 dontAsk（只读）；acceptEdits / bypassPermissions 可写。
        max_turns: 最大轮数，0 表示使用配置默认值（默认 10，上限 100）。
        timeout_secs: 超时秒数，0 表示使用配置默认值（默认 900，上限 1800）。
        effort: 推理档位（minimal/low/medium/high/xhigh/max）。
        model: 传给 CLI 的 --model，留空使用 CLI 默认。
    """
    return await run_codebuddy(
        prompt=message,
        working_dir=working_dir,
        permission_mode=permission_mode,
        max_turns=max_turns,
        timeout_secs=timeout_secs,
        effort=effort,
        model=model,
    )
