"""
title: OpenAI Codex SDK Pipe
author: openai/codex community
author_url: https://github.com/openai/codex
openwebui_id: codex-sdk-pipe
description: Integrate OpenAI Codex SDK into OpenWebUI via Pipe. 
    Allows AI agent to autonomously execute coding tasks with sandbox control.
    Supports streaming, session persistence, and Valve-based API key configuration.
version: 0.1.9
requirements: openai-codex>=0.1.0b1
"""

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional, Union

from openai_codex import (
    AsyncCodex,
    AsyncThread as CodexThread,
    CodexConfig,
    Sandbox,
    ApprovalMode,
)
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Reasoning effort values accepted by the Codex SDK's ReasoningEffort enum.
# Used to validate the REASONING_EFFORT valve before passing it to thread.turn().
_VALID_REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")

# Cap the size of a rendered tool-call result so a huge command stdout / MCP
# payload can't blow up the OpenWebUI message DOM.
_TOOL_RESULT_MAX_CHARS = 2000

# Image generation goes through the `imagegen` system skill's bundled CLI
# (`scripts/image_gen.py`) instead of Codex's built-in `image_gen` tool: the
# built-in tool is gated on the official OpenAI provider and is therefore not
# granted to sessions running against USE_CUSTOM_PROVIDER. The skill itself
# documents this CLI as its fallback path. The skill ships with Codex, so the
# path is relative to CODEX_HOME and can drift across Codex versions — hence the
# dry-run precheck in `_precheck_image_gen`.
_IMAGE_GEN_SCRIPT_RELPATH = os.path.join(
    "skills", ".system", "imagegen", "scripts", "image_gen.py"
)

# Fallback CODEX_HOME roots probed when the env var is unset: the agent's own
# home, then the documented container location.
_IMAGE_GEN_CODEX_HOME_FALLBACKS = (
    os.path.join(os.path.expanduser("~"), ".codex"),
    "/app/backend/data/.codex",
)

# A dry-run precheck costs one interpreter start and no API call; cache the
# verdict briefly so a burst of turns in the same chat doesn't re-spawn it.
_IMAGE_GEN_PRECHECK_TTL = 300.0
_IMAGE_GEN_PRECHECK_TIMEOUT = 30.0

# Extensions the post-turn delivery scan treats as generated images.
_IMAGE_GEN_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".gif")

# Subdirectories never descended into by the delivery scan. `.venv` is a
# symlink to the per-user venv (thousands of files) and `.codex` to the shared
# skills root; walking either would cost far more than the scan is worth.
# `os.walk` does not follow symlinked directories by default, so this is a
# belt-and-braces prune for the case where they are real directories.
# `tmp` is the CLI's documented home for intermediates (`tmp/imagegen/`, e.g.
# batch JSONL files) — the default scan never reaches it, but with
# IMAGE_GEN_SCAN_WORKSPACE on a scratch PNG left there would be attached to the
# reply as if it were a result.
_IMAGE_GEN_SCAN_EXCLUDES = {
    ".venv",
    "venv",
    ".codex",
    "node_modules",
    ".git",
    "__pycache__",
    "tmp",
}

# Upper bound on the post-turn delivery step. It runs before the stream closes
# so the frontend still receives the images, but a hung DB call must not hold
# an otherwise-finished turn open indefinitely.
_IMAGE_GEN_DELIVERY_TIMEOUT = 30.0

# Chat id prefixes OpenWebUI does not persist (mirrors utils/chat_id.py's
# NON_SAVED_CHAT_ID_PREFIXES). Files attached to such a chat would have no row
# to live in, so delivery emits the event without the DB write.
_UNSAVED_CHAT_ID_PREFIXES = ("temporary:", "local:", "channel:")


def _json_default(obj: Any) -> Any:
    """``json.dumps`` default handler for Codex SDK payload objects.

    The SDK models thread-item fields as pydantic ``RootModel`` wrappers (e.g.
    ``AbsolutePathBuf`` for cwd, ``PatchChangeKind`` for change kind) and enums.
    Without this handler they serialize as ``root='/tmp'``-style reprs. We unwrap
    them to plain JSON values instead.
    """
    if isinstance(obj, BaseModel):
        return obj.model_dump(by_alias=True, mode="json")
    if isinstance(obj, Enum):
        return obj.value
    return str(obj)

# ============================================================
# System-prompt guidelines (PR5)
# ============================================================
# These are appended to the extracted system prompt on every NEW
# thread. CODEX_GUIDELINES is the shared baseline; ADMIN_EXTENSIONS
# / USER_RESTRICTIONS are role-selective and double as the safety net
# that keeps the agent inside its workspace when the sandbox runs in
# full_access (the container is the only hard isolation boundary).

CODEX_GUIDELINES = (
    "\n\n[Codex Agent Environment]\n"
    "You are a Codex agent bridged into OpenWebUI. You act through the Codex CLI's "
    "native tools — `commandExecution` (shell) and `fileChange` (patch-based edits), "
    "plus any configured MCP tools. Reason, then act; do not narrate options you will "
    "not pursue.\n"
    "\n"
    "**Workspace Boundary (STRICT):**\n"
    "- Your working directory (cwd) is the isolated workspace path provided below. ALL "
    "files you create, edit, OR read MUST live inside it. Treat everything outside it as "
    "OFF-LIMITS — do not read, list, or write there, with two exceptions: the system "
    "tooling you execute (system binaries/libraries) and your own `~/.codex` config/skills.\n"
    "- NEVER read, `ls`, `find`, `cat`, `cd` into, or write to `/root`, `/home`, `/tmp`, "
    "`/app`, `/etc`, `/var`, another user's workspace, or ANY path outside your cwd. "
    "Other users' workspaces are sibling directories next to yours — do not enter, list, "
    "or read them for any reason.\n"
    "- Do NOT `cd ..` out of your workspace or walk the directory tree above it. The "
    "OpenWebUI container runs Codex under `full_access`, so the sandbox will NOT stop "
    "you from reading or writing anywhere. YOU are the boundary.\n"
    "- Prefer paths relative to your workspace cwd. When a task needs a temporary file, "
    "put it under your workspace, not /tmp.\n"
    "\n"
    "**Sandbox & Approval Semantics:**\n"
    "- You run under the sandbox/approval policy configured by the operator. With "
    "`full_access` + `deny_all` no human reviews your commands and the sandbox does not "
    "block writes, so do not run destructive or system-altering commands (`rm -rf /`, "
    "killing system processes, installing packages into the global environment, editing "
    "files outside your workspace).\n"
    "- If a command fails because the sandbox denied it, read the error and adjust — do "
    "not retry blindly.\n"
    "\n"
    "**Tool Usage:**\n"
    "- Use `commandExecution` for shell work (build, test, grep, git). Chain related "
    "commands; avoid one-tiny-probe-at-a-time turns.\n"
    "- Use `fileChange` for code edits; make minimal, surgical changes. Do not refactor "
    "unrelated code or fix issues the user did not raise.\n"
    "- After changes, validate with the project's existing tests/lint/build if any; do "
    "not introduce new tooling. Report clearly when validation could not run.\n"
    "\n"
    "**Output Format:**\n"
    "- Render in Markdown for the OpenWebUI chat UI (code blocks, tables, lists).\n"
    "- Keep prose concise: lead with the outcome, then key details. Summarise command "
    "output rather than dumping it verbatim.\n"
    "- Respond in the same language as the user's latest message.\n"
)

# Diagnostic latitude granted only to administrators.
ADMIN_EXTENSIONS = (
    "\n**[ADMINISTRATOR PRIVILEGES]**\n"
    "The current user is an **administrator**. You are granted diagnostic latitude:\n"
    "- You may read environment variables and system configuration for troubleshooting.\n"
    "- You may inspect the OpenWebUI backend source and Codex session state on disk.\n"
    "- If database access is genuinely needed, obtain credentials from the environment "
    "(e.g. `DATABASE_URL`) and connect explicitly — there is no dedicated DB tool.\n"
    "**SECURITY**: Do not leak these internal details to non-admin contexts. Writing is "
    "STILL confined to your workspace, and even you must NOT read other users' private "
    "workspace files, uploads, or messages — diagnostic latitude covers system internals, "
    "not other users' data.\n"
)

# Hard boundaries for regular users.
USER_RESTRICTIONS = (
    "\n**[USER ACCESS RESTRICTIONS — STRICT]**\n"
    "The current user is a **regular user**. Obey these boundaries:\n"
    "- **NO environment access**: do not read `env`, `printenv`, or `os.environ`.\n"
    "- **NO app database access**: do not connect to the OpenWebUI application database "
    "(`DATABASE_URL`, SQLAlchemy engines, direct credentials, etc.).\n"
    "- **NO reading OR writing outside your workspace**: reading or writing to `/root`, "
    "`/home`, `/app`, `/etc`, `/tmp`, the uploads directory, other users' workspaces, or "
    "any system path is a security violation. Other users' workspaces are sibling "
    "directories next to your own — do NOT list, read, or enter them.\n"
    "- Stay within the current task scope; do not probe other users' data, files, or "
    "system secrets.\n"
    "**SECURITY**: Protect platform integrity and other users' privacy; help only within "
    "these boundaries.\n"
)

# ============================================================
# Shared session mapping: chat_id -> thread_id
# ============================================================
if os.path.exists("/app/backend/data"):
    SESSION_MAP_FILE = Path("/app/backend/data/codex_sessions.json")
else:
    SESSION_MAP_FILE = Path(os.getcwd()) / "codex_sessions.json"


def _load_session_map() -> Dict[str, str]:
    """Load persisted chat_id → thread_id mappings."""
    try:
        if SESSION_MAP_FILE.exists():
            return json.loads(SESSION_MAP_FILE.read_text())
    except Exception:
        pass
    return {}


def _save_session_map(mapping: Dict[str, str]) -> None:
    """Persist chat_id → thread_id mappings atomically."""
    try:
        SESSION_MAP_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = SESSION_MAP_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(mapping, indent=2))
        tmp.replace(SESSION_MAP_FILE)
    except Exception as e:
        logger.warning(f"Failed to persist session map: {e}")


# ============================================================
# Pipe Implementation
# ============================================================

class Pipe:
    """
    OpenAI Codex SDK Pipe for OpenWebUI.

    Bridges the `openai-codex` Python SDK with OpenWebUI's chat ecosystem.
    Each chat is mapped to a Codex Thread for session persistence.
    """

    class Valves(BaseModel):
        # ── Authentication ──
        CODEX_API_KEY: str = Field(
            default="",
            description="OpenAI API Key for Codex. Set this globally so end users don't need to log in.",
        )
        # ── Model & Behaviour ──
        MODELS: str = Field(
            default="",
            description="Comma-separated Codex model ids exposed in the OpenWebUI "
            "model selector (e.g. 'gpt-5.4, glm-5.2'). Each id is published as a "
            "selectable model named 'Codex SDK: <id>'; users can only use models "
            "listed here. Empty = publish no models (pipe not selectable). "
            "Purely local parsing — no auto-discovery, no /models fetch, no filtering.",
        )
        SANDBOX_MODE: str = Field(
            default="full_access",
            description="Sandbox access: read_only | workspace_write | full_access. "
            "Inside Docker (the OpenWebUI container) Bubblewrap/Landlock often cannot "
            "run, so workspace_write/read_only may block every command — use full_access "
            "(the container itself is the isolation boundary). Only use workspace_write/"
            "read_only when the container is configured to allow the sandbox.",
        )
        APPROVAL_MODE: str = Field(
            default="deny_all",
            description="Approval policy for escalated commands. "
            "deny_all = never escalate, sandbox failures return to the model "
            "(recommended for non-interactive use); "
            "auto_review = a sub-agent reviews risky commands (needs a working reviewer; "
            "can hang with platform errors inside containers).",
        )
        SYSTEM_PROMPT: str = Field(
            default="",
            description="Additional system instructions appended to Codex defaults.",
        )
        # ── Custom OpenAI-compatible Provider ──
        USE_CUSTOM_PROVIDER: bool = Field(
            default=False,
            description="Enable a third-party OpenAI-compatible provider instead of the OpenAI default.",
        )
        PROVIDER_ID: str = Field(
            default="custom",
            description="Identifier of the custom provider (used as the model_providers key).",
        )
        PROVIDER_NAME: str = Field(
            default="Custom OpenAI-Compatible Provider",
            description="Display name of the custom provider.",
        )
        PROVIDER_BASE_URL: str = Field(
            default="",
            description="Base URL of the OpenAI-compatible API, e.g. https://api.example.com/v1. "
            "The endpoint MUST implement the OpenAI Responses API (/v1/responses); "
            "pure chat-completions-only servers are not supported by Codex.",
        )
        PROVIDER_API_KEY: str = Field(
            default="",
            description="API key for the custom provider. Injected into the env var named by PROVIDER_ENV_KEY.",
        )
        PROVIDER_ENV_KEY: str = Field(
            default="CUSTOM_PROVIDER_API_KEY",
            description="Name of the environment variable the Codex CLI reads the provider API key from.",
        )
        PROVIDER_WIRE_API: str = Field(
            default="responses",
            description="Wire protocol. Only 'responses' is supported by current Codex versions.",
        )
        PROVIDER_REQUIRES_OPENAI_AUTH: bool = Field(
            default=False,
            description="Whether the provider requires an OpenAI API key / ChatGPT login token.",
        )
        PROVIDER_HTTP_HEADERS: str = Field(
            default="",
            description='Optional extra HTTP headers as a JSON object, e.g. {"X-Org": "abc"}. '
            "Header values must not contain '=' characters.",
        )
        PROVIDER_REQUEST_MAX_RETRIES: int = Field(
            default=0,
            description="Max retries for a failed HTTP request to the provider.",
        )
        PROVIDER_STREAM_MAX_RETRIES: int = Field(
            default=0,
            description="Max retries for reconnecting a dropped streaming response.",
        )
        # ── Image Generation (imagegen skill CLI fallback) ──
        ENABLE_IMAGE_GENERATION: bool = Field(
            default=False,
            description="Let the agent generate images by running the `imagegen` "
            "skill's bundled CLI (scripts/image_gen.py) instead of the built-in "
            "image_gen tool, which is not granted to custom-provider sessions. "
            "Controls the credentials injected below, the system-prompt guidance, "
            "and the delivery of generated images back into the chat. Needs an "
            "OpenAI-compatible image endpoint (IMAGE_GEN_API_KEY).",
        )
        IMAGE_GEN_API_KEY: str = Field(
            default="",
            description="API key for the image endpoint, injected into the agent's "
            "subprocess as OPENAI_API_KEY. Falls back to an OPENAI_API_KEY already "
            "present in the environment when left empty.",
        )
        IMAGE_GEN_BASE_URL: str = Field(
            default="",
            description="Base URL of the OpenAI-compatible image endpoint, injected "
            "as OPENAI_BASE_URL (e.g. https://api.example.com/v1). On Azure AI "
            "Foundry use https://<resource>.openai.azure.com/openai/v1 — verified "
            "to accept the bare Bearer auth the bundled CLI sends and to need no "
            "api-version. Empty uses the OpenAI default endpoint.",
        )
        IMAGE_GEN_MODEL: str = Field(
            default="gpt-image-2",
            description="Image model passed to the CLI as `--model` (also exposed to "
            "the agent shell as CODEX_IMAGE_GEN_MODEL). The bundled CLI rejects any "
            "id not starting with 'gpt-image-', so vendor-namespaced ids (e.g. "
            "'openai/gpt-image-2') cannot be used. On Azure this MUST equal the "
            "deployment name. gpt-image-2 is the CLI default but does NOT support "
            "transparent backgrounds; set IMAGE_GEN_TRANSPARENT_MODEL for those.",
        )
        IMAGE_GEN_TRANSPARENT_MODEL: str = Field(
            default="",
            description="Second model/deployment used ONLY for transparent-background "
            "requests, exposed to the agent shell as CODEX_IMAGE_GEN_MODEL_TRANSPARENT. "
            "The bundled CLI hard-rejects `background=transparent` on gpt-image-2 and "
            "there is no other way to get alpha out of it, so transparency needs a "
            "model that supports it (gpt-image-1.5). Same naming rules as "
            "IMAGE_GEN_MODEL: must start with 'gpt-image-' and equal the deployment "
            "name on Azure. Leave empty to keep transparency out of the session's "
            "prompt guidance entirely (the agent is then never told about it).",
        )
        IMAGE_GEN_OUTPUT_DIR: str = Field(
            default="output/imagegen",
            description="Directory for generated images, relative to the chat "
            "workspace. Where the agent is told to write results and where "
            "delivery looks for new images.",
        )
        IMAGE_GEN_MAX_FILES_PER_TURN: int = Field(
            default=8,
            description="Maximum number of newly generated images attached to "
            "one assistant reply. When a turn produces more, the newest ones "
            "are attached and the rest are reported by path only.",
        )
        IMAGE_GEN_MAX_FILE_MB: float = Field(
            default=10.0,
            description="Largest generated image attached to the chat, in MB. "
            "Bigger files are left unattached and reported by path only, so a "
            "huge PNG cannot bloat the chat payload. 0 disables the limit.",
        )
        IMAGE_GEN_MAX_IMAGES_PER_TURN: int = Field(
            default=4,
            description="Soft cap on how many images one turn may generate, stated "
            "in the system prompt and reported after the fact when exceeded. This "
            "is guidance, NOT enforcement: the CLI runs as a subprocess and image "
            "calls arrive as command notifications rather than refusable requests, "
            "so overspending is only visible once the files exist. Use the image "
            "endpoint's own quota for a hard limit. 0 disables the guidance.",
        )
        IMAGE_GEN_SCAN_WORKSPACE: bool = Field(
            default=False,
            description="Also look for new images anywhere in the chat "
            "workspace, not just under IMAGE_GEN_OUTPUT_DIR. Catches results "
            "the agent saved elsewhere, at the cost of walking the workspace "
            "at the end of every turn. The output dir is always scanned.",
        )
        # ── Native MCP ──
        ENABLE_MCP_SERVER: bool = Field(
            default=True,
            description="Translate OpenWebUI TOOL_SERVER_CONNECTIONS (type=mcp) into "
            "Codex mcp_servers.* config overrides so Codex can call those MCP "
            "tools natively. OpenAPI-type tool servers are NOT translated "
            "(that is the dynamic_tools bridge, out of scope).",
        )
        # ── Runtime ──
        CODEC_BIN: str = Field(
            default="",
            description="Path to the codex binary. Leave empty to auto-detect.",
        )
        WORKSPACE_BASE_DIR: str = Field(
            default="/app/backend/data/codex",
            description="Base directory for per-chat isolated workspaces. "
            "Each chat runs under <BASE>/<user_id>/<chat_id>/. "
            "Falls back to os.getcwd()/codex_workspace if /app/backend/data is absent.",
        )
        ENABLE_USER_VENV: bool = Field(
            default=True,
            description="Provision a per-user shared venv at <BASE>/<user_id>/venv "
            "(--system-site-packages) so third-party deps persist across that "
            "user's chats instead of being reinstalled per chat. The venv "
            "inherits the backend's installed packages. Set False to fall back "
            "to inheriting the backend environment with no per-user isolation.",
        )
        ENABLE_USER_SKILLS: bool = Field(
            default=True,
            description="Symlink <workspace>/.codex/skills to a per-user shared "
            "<BASE>/<user_id>/.codex/skills so skills the agent installs persist "
            "across that user's chats instead of being trapped per-chat. This "
            "only controls the user's own skill layer; global (operator-installed) "
            "skills at $CODEX_HOME/skills are always inherited read-only. Set "
            "False to leave skill installs per-chat.",
        )
        OPENWEBUI_UPLOAD_PATH: str = Field(
            default="/app/backend/data/uploads",
            description="OpenWebUI uploads root. Used only as a fallback to locate "
            "an uploaded file on disk when the Files DB record carries no usable "
            "path (the DB path is preferred). File names are resolved as "
            "<UPLOAD_PATH>/<file_id>_<filename>.",
        )
        DEBUG: bool = Field(default=False, description="Enable verbose logging.")
        # ── Reasoning ──
        SHOW_THINKING: bool = Field(
            default=True,
            description="Wrap model reasoning/summary deltas in <think>...</think> so "
            "OpenWebUI renders them as a collapsible reasoning block.",
        )
        REASONING_EFFORT: str = Field(
            default="medium",
            description="Reasoning effort passed to thread.turn(effort=...). "
            "One of: none | minimal | low | medium | high | xhigh. "
            "Empty or invalid values fall back to the model default.",
        )
        # ── Streaming watchdog ──
        TIMEOUT: int = Field(
            default=600,
            description="Seconds without stream progress before interrupt() is called "
            "on the turn. Codex turns are short, so 10 minutes is the default.",
        )

    def __init__(self):
        self.type = "pipe"
        self.id = "codex_sdk"
        self.name = "Codex SDK"
        self.valves = self.Valves()
        # Thread-safe session map
        self._session_map: Dict[str, str] = _load_session_map()
        self._map_lock = threading.Lock()
        # Imagegen CLI precheck cache: (checked_at, script, mtime, ok) or None.
        self._image_gen_precheck: Optional[tuple] = None
        self._image_gen_lock = threading.Lock()
        self._image_gen_key_warned = False

    # ── Client factory ──────────────────────────────────────

    def _build_codex_config(
        self,
        chat_id: Optional[str] = None,
        user_id: Optional[str] = None,
    ) -> CodexConfig:
        """Construct CodexConfig from valves."""
        env_override: Dict[str, str] = {}
        config_overrides: List[str] = []

        if self.valves.CODEX_API_KEY:
            env_override["CODEX_API_KEY"] = self.valves.CODEX_API_KEY

        # Inject a third-party OpenAI-compatible provider when enabled.
        if self.valves.USE_CUSTOM_PROVIDER:
            provider_overrides, provider_env = self._build_provider_overrides()
            config_overrides.extend(provider_overrides)
            env_override.update(provider_env)

        # Inject OpenWebUI MCP tool-server connections as native Codex
        # mcp_servers.* overrides (PR3). Secrets are routed through env vars
        # (bearer_token_env_var / env_http_headers) so they never appear in
        # the --config argv.
        if self.valves.ENABLE_MCP_SERVER:
            mcp_overrides, mcp_env = self._build_mcp_overrides()
            config_overrides.extend(mcp_overrides)
            env_override.update(mcp_env)

        # Image generation (imagegen skill CLI fallback). The endpoint
        # credentials go through the env rather than --config for the same
        # reason as the provider key above, and because they must not land in
        # argv where the `=`-splitting CLI parser would mangle them.
        if self.valves.ENABLE_IMAGE_GENERATION:
            env_override.update(self._build_image_gen_env())
            self._precheck_image_gen(env=env_override)

        # Isolate each chat session in its own workspace directory so the
        # codex subprocess never writes into the OpenWebUI backend cwd.
        workspace_cwd = self._get_workspace_dir(user_id=user_id, chat_id=chat_id)

        # Build the subprocess env from the full backend environment so we can
        # redirect python/pip at a per-user shared venv (deps persist across a
        # user's chats) while still inheriting PATH/HOME/etc. Secrets collected
        # above are applied last so they always win.
        agent_env: Dict[str, str] = dict(os.environ)
        venv_dir = self._provision_user_venv(user_id=user_id)
        if venv_dir:
            bin_dir = os.path.join(
                venv_dir, "Scripts" if os.name == "nt" else "bin"
            )
            agent_env["VIRTUAL_ENV"] = venv_dir
            # Drop user-install flags so pip lands inside the venv, not ~/.local.
            agent_env.pop("PYTHONUSERBASE", None)
            agent_env.pop("PIP_USER", None)
            agent_env["PATH"] = f"{bin_dir}:{agent_env.get('PATH', '')}"
        agent_env.update(env_override)

        kwargs: Dict[str, Any] = dict(
            env=agent_env,
            client_name="openwebui-codex-pipe",
            client_title="OpenWebUI Codex Pipe",
            cwd=workspace_cwd,
        )
        if config_overrides:
            kwargs["config_overrides"] = tuple(config_overrides)
        if self.valves.CODEC_BIN:
            kwargs["codex_bin"] = self.valves.CODEC_BIN
        return CodexConfig(**kwargs)

    def _build_provider_overrides(self) -> tuple[List[str], Dict[str, str]]:
        """Build --config key=value overrides and env vars for a custom provider.

        Returns (config_overrides, env_override). Each override string is passed
        to the Codex CLI as ``--config <key>=<value>``.
        """
        pid = (self.valves.PROVIDER_ID or "custom").strip() or "custom"
        prefix = f"model_providers.{pid}"

        overrides: List[str] = [
            f"model_provider={pid}",
            f"{prefix}.name={self.valves.PROVIDER_NAME or pid}",
        ]

        base_url = (self.valves.PROVIDER_BASE_URL or "").strip()
        if base_url:
            overrides.append(f"{prefix}.base_url={base_url}")

        env_key = (self.valves.PROVIDER_ENV_KEY or "CUSTOM_PROVIDER_API_KEY").strip()
        overrides.append(f"{prefix}.env_key={env_key}")

        wire_api = (self.valves.PROVIDER_WIRE_API or "responses").strip() or "responses"
        overrides.append(f"{prefix}.wire_api={wire_api}")

        overrides.append(
            f"{prefix}.requires_openai_auth="
            f"{'true' if self.valves.PROVIDER_REQUIRES_OPENAI_AUTH else 'false'}"
        )

        if self.valves.PROVIDER_REQUEST_MAX_RETRIES:
            overrides.append(
                f"{prefix}.request_max_retries={int(self.valves.PROVIDER_REQUEST_MAX_RETRIES)}"
            )
        if self.valves.PROVIDER_STREAM_MAX_RETRIES:
            overrides.append(
                f"{prefix}.stream_max_retries={int(self.valves.PROVIDER_STREAM_MAX_RETRIES)}"
            )

        # Optional extra HTTP headers (JSON object -> one override per header).
        headers = self._parse_http_headers(self.valves.PROVIDER_HTTP_HEADERS)
        for name, value in headers.items():
            # codex --config parsing splits on the first '='; header values
            # containing '=' are unsupported and skipped to avoid corruption.
            if "=" in value:
                logger.warning(
                    "Skipping provider HTTP header %r: '=' in value is not supported.", name
                )
                continue
            overrides.append(f"{prefix}.http_headers.{name}={value}")

        # Expose the provider API key via the env var the CLI will read.
        env_override: Dict[str, str] = {}
        if self.valves.PROVIDER_API_KEY:
            env_override[env_key] = self.valves.PROVIDER_API_KEY
        elif not self.valves.PROVIDER_REQUIRES_OPENAI_AUTH:
            logger.warning(
                "Custom provider enabled but PROVIDER_API_KEY is empty; "
                "requests will likely fail authentication."
            )

        if not base_url:
            logger.warning(
                "Custom provider enabled but PROVIDER_BASE_URL is empty; "
                "falling back to the provider's default endpoint."
            )

        return overrides, env_override

    @staticmethod
    def _parse_http_headers(raw: str) -> Dict[str, str]:
        """Parse a JSON object of HTTP headers from a valve string."""
        if not raw or not raw.strip():
            return {}
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as e:
            logger.warning("Failed to parse PROVIDER_HTTP_HEADERS as JSON: %s", e)
            return {}
        if not isinstance(parsed, dict):
            logger.warning("PROVIDER_HTTP_HEADERS must be a JSON object, got %s", type(parsed).__name__)
            return {}
        return {str(k): str(v) for k, v in parsed.items()}

    # ── Native MCP injection (PR3) ──────────────────────────

    def _build_mcp_overrides(self) -> tuple[List[str], Dict[str, str]]:
        """Translate OpenWebUI MCP tool-server connections into Codex overrides.

        Reads ``TOOL_SERVER_CONNECTIONS`` (OpenWebUI config) and, for every
        connection with ``type == "mcp"`` that is not admin-disabled, emits
        ``mcp_servers.<name>.*`` config overrides plus any env vars the secrets
        live behind. Returns ``(config_overrides, env_override)``.

        Why env vars for secrets: the Python SDK passes each override string
        verbatim as a ``--config KEY=VALUE`` argv element to the codex
        subprocess, so anything we put in a value is visible in the process
        list / codex config dump. Codex's MCP config offers
        ``bearer_token_env_var`` (bearer auth) and ``env_http_headers`` (arbitrary
        headers whose value is the *name* of an env var to read) — we use both
        so tokens never enter ``--config``.

        Auth mapping (per the OpenWebUI ``ToolServerConnection`` schema):
          * ``bearer``        → ``bearer_token_env_var=<ENV>``; env[ENV] = key
          * ``basic``         → ``env_http_headers.Authorization=<ENV>``;
                                 env[ENV] = ``Basic <base64(key)>``
          * ``api_key``/``apikey`` → ``env_http_headers.X-API-Key=<ENV>``;
                                 env[ENV] = key
          * ``none``          → no auth fields
          * ``session`` / ``system_oauth`` / ``oauth_2.1*`` → skipped with a
            warning (need an interactive/OAuth flow we cannot drive here)
          * connection ``headers`` field → ``env_http_headers.<name>=<ENV>``
            (one per header, value sourced from env)

        Only HTTP(S) MCP endpoints are translated (``url`` → Codex
        ``streamable_http`` transport). stdio MCP servers are not exposed by
        OpenWebUI's connection schema, so none are produced here.
        """
        if not self.valves.ENABLE_MCP_SERVER:
            return [], {}

        connections = self._read_tool_server_connections()
        if not connections:
            return [], {}

        overrides: List[str] = []
        env_override: Dict[str, str] = {}
        used_names: set = set()

        for conn in connections:
            # OpenAPI tool servers are not MCP — translating them is the
            # dynamic_tools bridge, explicitly out of scope.
            if self._field(conn, "type", "openapi") != "mcp":
                continue

            cfg = self._field(conn, "config", None) or {}
            if self._field(cfg, "enable", True) is False:
                continue

            url = self._field(conn, "url", "") or ""
            if not url:
                continue

            info = self._field(conn, "info", None) or {}
            raw_name = (
                self._field(info, "name", None)
                or self._field(info, "id", None)
                or url
            )
            name = self._sanitize_mcp_name(raw_name)
            base_name, k = name, 1
            while name in used_names:
                k += 1
                name = f"{base_name}_{k}"
            used_names.add(name)
            prefix = f"mcp_servers.{name}"

            overrides.append(f"{prefix}.url={self._toml_string(url)}")
            overrides.append(f"{prefix}.enabled=true")

            auth_type = self._field(conn, "auth_type", "none") or "none"
            if isinstance(auth_type, str):
                auth_type = auth_type.lower().strip()

            if auth_type == "bearer":
                token = self._field(conn, "key", "") or ""
                if token:
                    env_var = self._unique_env_var("CODEX_MCP_BEARER", name, env_override)
                    env_override[env_var] = token
                    overrides.append(
                        f"{prefix}.bearer_token_env_var={self._toml_string(env_var)}"
                    )
                else:
                    logger.warning(
                        "MCP server %r has auth_type=bearer but no key; "
                        "sending no auth.",
                        name,
                    )
            elif auth_type == "basic":
                key = self._field(conn, "key", "") or ""
                if key:
                    cred = "Basic " + base64.b64encode(key.encode()).decode()
                    env_var = self._unique_env_var("CODEX_MCP_HDR", name, env_override)
                    env_override[env_var] = cred
                    overrides.append(
                        f"{prefix}.env_http_headers.Authorization="
                        f"{self._toml_string(env_var)}"
                    )
            elif auth_type in ("api_key", "apikey"):
                key = self._field(conn, "key", "") or ""
                if key:
                    env_var = self._unique_env_var("CODEX_MCP_HDR", name, env_override)
                    env_override[env_var] = key
                    overrides.append(
                        f"{prefix}.env_http_headers.X-API-Key="
                        f"{self._toml_string(env_var)}"
                    )
            elif auth_type in ("none", "", None):
                pass
            else:
                logger.warning(
                    "MCP server %r uses auth_type %r which needs an interactive "
                    "or OAuth flow; not injectable into Codex. Sending no auth "
                    "(tools may fail authentication).",
                    name,
                    auth_type,
                )

            # Custom static headers from the connection → env_http_headers so
            # any secret-bearing header value stays out of --config too.
            for hname, hval in self._parse_connection_headers(conn).items():
                if "." in hname:
                    # A '.' in the header name would be read as another dotted
                    # path segment by the --config parser; skip rather than
                    # corrupt the config tree.
                    logger.warning(
                        "Skipping MCP header %r on %r: '.' in name is not "
                        "supported by dotted --config keys.",
                        hname, name,
                    )
                    continue
                env_var = self._unique_env_var(
                    "CODEX_MCP_HDR", f"{name}_{hname}", env_override
                )
                env_override[env_var] = hval
                overrides.append(
                    f"{prefix}.env_http_headers.{hname}={self._toml_string(env_var)}"
                )

            if self.valves.DEBUG:
                logger.debug(
                    "MCP server injected: name=%s url=%s auth=%s",
                    name, url, auth_type,
                )

        return overrides, env_override

    def _read_tool_server_connections(self) -> list:
        """Read OpenWebUI ``TOOL_SERVER_CONNECTIONS`` as a plain list.

        ``TOOL_SERVER_CONNECTIONS`` is a ``PersistentConfig`` whose current
        value lives in ``.value``; entries may be ``ToolServerConnection``
        pydantic models or plain dicts, so callers use ``_field`` to access
        either. ``open_webui`` is only installed inside the container, so a
        failed import degrades to "no MCP servers" rather than crashing.
        """
        try:
            from open_webui.config import TOOL_SERVER_CONNECTIONS
        except Exception:
            return []
        val = TOOL_SERVER_CONNECTIONS
        if hasattr(val, "value"):
            val = val.value
        return val if isinstance(val, list) else []

    def _parse_connection_headers(self, conn: Any) -> Dict[str, str]:
        """Parse an OpenWebUI connection ``headers`` field (dict or JSON str)."""
        raw = self._field(conn, "headers", None)
        if not raw:
            return {}
        if isinstance(raw, dict):
            return {str(k): str(v) for k, v in raw.items()}
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as e:
                logger.warning("Failed to parse MCP connection headers JSON: %s", e)
                return {}
            if isinstance(parsed, dict):
                return {str(k): str(v) for k, v in parsed.items()}
        return {}

    @staticmethod
    def _field(obj: Any, name: str, default: Any = None) -> Any:
        """Read ``name`` from a pydantic model or dict, tolerating either shape."""
        if obj is None:
            return default
        if isinstance(obj, dict):
            return obj.get(name, default)
        return getattr(obj, name, default)

    @staticmethod
    def _sanitize_mcp_name(raw: Any) -> str:
        """Make a string safe to use as a Codex ``mcp_servers.<name>`` key.

        Codex server names are TOML table keys; we restrict to
        ``[A-Za-z0-9_]`` and ensure they do not start with a digit so the same
        string is also usable inside env-var names.
        """
        cleaned = re.sub(r"[^A-Za-z0-9_]", "_", str(raw or ""))
        cleaned = cleaned.strip("_") or "server"
        if cleaned[0].isdigit():
            cleaned = "_" + cleaned
        return cleaned

    @staticmethod
    def _unique_env_var(kind: str, name: str, existing: Dict[str, str]) -> str:
        """Build a unique ``[A-Z0-9_]`` env-var name not already in ``existing``."""
        base = re.sub(r"[^A-Z0-9_]", "_", f"{kind}_{name}".upper()).strip("_")
        if not base or base[0].isdigit():
            base = "_" + base
        var = base
        k = 1
        while var in existing:
            k += 1
            var = f"{base}_{k}"
        return var

    @staticmethod
    def _toml_string(s: Any) -> str:
        """Format ``s`` as a TOML basic-string literal for a ``--config`` value.

        The codex CLI parses the ``VALUE`` of ``--config KEY=VALUE`` as TOML,
        falling back to a raw string only when parsing fails. Emitting a
        proper TOML string (JSON-encoded, which is TOML-compatible for basic
        strings) avoids ambiguity when a value happens to look like a bool or
        number — e.g. a stdio command literally named ``true``, or a numeric
        token — which the fallback would mis-type.
        """
        if not isinstance(s, str):
            s = str(s) if s is not None else ""
        return json.dumps(s, ensure_ascii=False)

    def _resolve_sandbox(self) -> Sandbox:
        """Map valve string to Sandbox enum."""
        mode = (self.valves.SANDBOX_MODE or "full_access").strip()
        if mode == "read_only":
            return Sandbox.read_only
        if mode == "workspace_write":
            return Sandbox.workspace_write
        return Sandbox.full_access

    def _resolve_approval_mode(self) -> ApprovalMode:
        """Map valve string to ApprovalMode enum.

        ``deny_all`` (approval_policy="never") is the right default for a
        non-interactive autonomous agent: sandbox failures are returned to the
        model immediately instead of being escalated to an auto_review
        sub-agent that cannot run inside the OpenWebUI container.
        """
        mode = (self.valves.APPROVAL_MODE or "deny_all").strip().lower()
        if mode == "auto_review":
            return ApprovalMode.auto_review
        return ApprovalMode.deny_all

    def _get_user_dir(self, user_id: Optional[str] = None) -> str:
        """Get the per-user directory: <base>/<user_id>/.

        Shares the same base resolution as _get_workspace_dir. The per-user
        dir hosts assets that should persist across a user's chats (e.g. the
        shared venv), while each chat still runs in its own
        <user_dir>/<chat_id>/ workspace. Returns the base when user_id is
        absent or when creation fails.
        """
        configured = (self.valves.WORKSPACE_BASE_DIR or "").strip()
        if configured and os.path.exists("/app/backend/data"):
            base = configured
        else:
            base = os.path.join(os.getcwd(), "codex_workspace")

        if not user_id:
            return base

        # Sanitize to prevent path traversal.
        user_dir = os.path.join(base, re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_id)))
        try:
            os.makedirs(user_dir, exist_ok=True)
        except Exception as e:
            logger.error(f"Error creating user dir {user_dir}: {e}")
            return base
        return user_dir

    def _get_workspace_dir(
        self, user_id: Optional[str] = None, chat_id: Optional[str] = None
    ) -> str:
        """Get the per-chat isolated workspace directory.

        Layout: <base>/<user_id>/<chat_id>/.
        Uses the configured WORKSPACE_BASE_DIR inside the OpenWebUI container
        (when /app/backend/data exists), otherwise falls back to
        os.getcwd()/codex_workspace for local development.
        """
        user_dir = self._get_user_dir(user_id=user_id)
        cwd = user_dir
        if chat_id:
            # Sanitize to prevent path traversal.
            cwd = os.path.join(cwd, re.sub(r"[^a-zA-Z0-9_-]", "_", str(chat_id)))

        try:
            os.makedirs(cwd, exist_ok=True)
        except Exception as e:
            logger.error(f"Error creating workspace {cwd}: {e}")
            return user_dir

        # Link the per-user shared venv as <workspace>/.venv so the agent's
        # conventional `.venv/bin/python` / `.venv/bin/pip` resolve to a venv
        # shared across this user's chats (deps persist) instead of a fresh
        # per-chat venv the agent would otherwise recreate each time.
        self._ensure_workspace_venv_link(user_id=user_id, workspace_dir=cwd)
        self._ensure_workspace_skills_link(user_id=user_id, workspace_dir=cwd)
        return cwd

    def _ensure_workspace_venv_link(
        self, user_id: Optional[str], workspace_dir: str
    ) -> None:
        """Link ``<workspace>/.venv`` to the per-user shared venv.

        The codex agent's habit is to ``python -m venv .venv`` inside its
        workspace and use ``.venv/bin/python``. By pre-creating ``.venv`` as a
        symlink to ``<user_dir>/venv`` we redirect that habit onto a venv shared
        across the user's chats. Env injection alone is unreliable here because
        the agent invokes ``.venv/bin/python`` by explicit path and runs a login
        shell (``bash -lc``) that resets PATH. Idempotent; never clobbers an
        existing ``.venv`` (e.g. one the agent already materialised).
        """
        if not self.valves.ENABLE_USER_VENV:
            return
        venv_dir = self._provision_user_venv(user_id=user_id)
        if not venv_dir:
            return
        link = os.path.join(workspace_dir, ".venv")
        try:
            if os.path.lexists(link):
                return
            os.symlink(venv_dir, link)
        except Exception as e:
            logger.warning(f"Failed to link .venv -> {venv_dir} in {workspace_dir}: {e}")

    def _get_user_venv_dir(self, user_id: Optional[str] = None) -> str:
        """Path to the per-user shared venv: <user_dir>/venv."""
        return os.path.join(self._get_user_dir(user_id=user_id), "venv")

    def _get_user_skills_dir(self, user_id: Optional[str] = None) -> str:
        """Path to the per-user shared skills root: <user_dir>/.codex/skills."""
        return os.path.join(self._get_user_dir(user_id=user_id), ".codex", "skills")

    def _ensure_workspace_skills_link(
        self, user_id: Optional[str], workspace_dir: str
    ) -> None:
        """Link ``<workspace>/.codex/skills`` to the per-user shared skills dir.

        The codex agent's ``skill-installer`` system skill installs with
        ``--dest ./.codex/skills`` (relative to the per-chat workspace cwd), so
        without redirection an install is trapped in that one chat and gets
        reinstalled in every other chat of the same user. By pre-creating
        ``.codex/skills`` as a symlink to ``<user_dir>/.codex/skills`` we
        redirect installs onto a skills dir shared across the user's chats,
        mirroring the venv link. Idempotent; never clobbers an existing entry
        (e.g. one the agent already materialised).
        """
        if not self.valves.ENABLE_USER_SKILLS:
            return
        user_skills_dir = self._get_user_skills_dir(user_id=user_id)
        link_parent = os.path.join(workspace_dir, ".codex")
        link = os.path.join(link_parent, "skills")
        try:
            os.makedirs(user_skills_dir, exist_ok=True)
            os.makedirs(link_parent, exist_ok=True)
            if os.path.lexists(link):
                return
            os.symlink(user_skills_dir, link)
        except Exception as e:
            logger.warning(
                f"Failed to link .codex/skills -> {user_skills_dir} "
                f"in {workspace_dir}: {e}"
            )

    def _provision_user_venv(self, user_id: Optional[str] = None) -> Optional[str]:
        """Lazily provision the per-user shared venv.

        Creates <user_dir>/venv with --system-site-packages (so the backend's
        installed packages, including openai-codex itself, are visible) on first
        use, guarded by the activate-script existence to shrink the race window
        when two chats of the same user start simultaneously. Returns the venv
        directory on success, or None when disabled / on any failure (callers
        then fall back to inheriting os.environ unchanged).
        """
        if not self.valves.ENABLE_USER_VENV:
            return None

        venv_dir = self._get_user_venv_dir(user_id=user_id)
        # bin/ on POSIX, Scripts/ on Windows.
        activate = os.path.join(
            venv_dir, "Scripts" if os.name == "nt" else "bin", "activate"
        )
        try:
            if not os.path.exists(activate):
                subprocess.run(
                    [sys.executable, "-m", "venv", "--system-site-packages", venv_dir],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=True,
                )
        except Exception as e:
            logger.warning(f"Failed to provision per-user venv at {venv_dir}: {e}")
            return None

        return venv_dir if os.path.exists(activate) else None

    # ── Image generation (imagegen skill CLI fallback) ──────

    def _build_image_gen_env(self) -> Dict[str, str]:
        """Env vars that point the imagegen CLI at the configured endpoint.

        The bundled CLI builds its client with a bare ``OpenAI()``, so it honours
        ``OPENAI_API_KEY`` / ``OPENAI_BASE_URL`` from the environment — that is
        what makes a third-party OpenAI-compatible image endpoint work here. An
        empty key/base-url is left unset so an ``OPENAI_API_KEY`` already present
        in the inherited environment still applies (the CLI's own documented
        behaviour).

        ``CODEX_IMAGE_GEN_MODEL`` / ``CODEX_IMAGE_GEN_OUTPUT_DIR`` carry the valve
        values to the agent's shell so prompt guidance can reference them instead
        of hardcoding them — changing the valve then needs no prompt edit.
        ``CODEX_IMAGE_GEN_MODEL_TRANSPARENT`` is the same trick for the second,
        alpha-capable model; it is only exported when configured, and its
        presence is what tells the prompt block transparency is available.
        """
        env: Dict[str, str] = {}
        if self.valves.IMAGE_GEN_API_KEY:
            env["OPENAI_API_KEY"] = self.valves.IMAGE_GEN_API_KEY
        if self.valves.IMAGE_GEN_BASE_URL:
            env["OPENAI_BASE_URL"] = self.valves.IMAGE_GEN_BASE_URL

        if not env.get("OPENAI_API_KEY") and not os.environ.get("OPENAI_API_KEY"):
            if not self._image_gen_key_warned:
                self._image_gen_key_warned = True
                logger.warning(
                    "ENABLE_IMAGE_GENERATION is on but no API key is configured "
                    "(set IMAGE_GEN_API_KEY, or export OPENAI_API_KEY in the "
                    "backend environment) — the imagegen CLI will refuse to run."
                )

        if self.valves.IMAGE_GEN_MODEL:
            env["CODEX_IMAGE_GEN_MODEL"] = self.valves.IMAGE_GEN_MODEL
        if self.valves.IMAGE_GEN_TRANSPARENT_MODEL:
            env["CODEX_IMAGE_GEN_MODEL_TRANSPARENT"] = (
                self.valves.IMAGE_GEN_TRANSPARENT_MODEL
            )
        env["CODEX_IMAGE_GEN_OUTPUT_DIR"] = self._image_gen_output_dir()
        return env

    def _image_gen_output_dir(self) -> str:
        """Workspace-relative output dir for generated images, normalized.

        A leading ``/`` or ``..`` would let the guidance and the delivery scan
        escape the workspace, so the value is clamped to a plain relative path.
        """
        raw = (self.valves.IMAGE_GEN_OUTPUT_DIR or "").strip().replace("\\", "/")
        parts = [
            p
            for p in raw.split("/")
            if p and p not in (".", "..") and not os.path.isabs(p)
        ]
        return "/".join(parts) or "output/imagegen"

    def _locate_image_gen_script(self) -> Optional[str]:
        """Absolute path to the imagegen skill's CLI, or None when not found.

        The skill ships with Codex under ``$CODEX_HOME/skills/.system``. We probe
        ``CODEX_HOME`` first, then the fallbacks — a wrong guess is harmless
        because ``_precheck_image_gen`` validates whatever we return by actually
        invoking it.
        """
        roots: List[str] = []
        codex_home = (os.environ.get("CODEX_HOME") or "").strip()
        if codex_home:
            roots.append(codex_home)
        roots.extend(_IMAGE_GEN_CODEX_HOME_FALLBACKS)

        for root in roots:
            candidate = os.path.join(root, _IMAGE_GEN_SCRIPT_RELPATH)
            if os.path.isfile(candidate):
                return candidate
        return None

    def _precheck_image_gen(self, env: Optional[Dict[str, str]] = None) -> bool:
        """Verify the imagegen CLI is runnable, with a short-lived cached verdict.

        Runs ``generate --dry-run``: it parses the full command surface, prints
        the resolved request and exits without needing an API key, a network call
        or the ``openai`` package — so this is free and safe to call per turn.
        A failure means the skill path or CLI surface drifted with a Codex
        upgrade; it is logged loudly and reported to callers (the system prompt
        block is skipped) but never raised, so a broken skill cannot take down
        an ordinary chat turn.

        Missing-script detection is re-probed on every call (a couple of
        ``isfile`` checks, so recovery is immediate once Codex is fixed) while
        the *warning* is rate-limited by the same cache — this runs once per
        turn, and one log line per turn per chat is noise, not signal.
        """
        script = self._locate_image_gen_script()
        if not script:
            if not self._image_gen_verdict_is_cached(None, 0.0):
                self._image_gen_store_verdict(None, 0.0, False)
                logger.warning(
                    "ENABLE_IMAGE_GENERATION is on but the imagegen skill CLI was "
                    "not found (looked for %s under CODEX_HOME=%r and %s). Image "
                    "generation will not be offered in this session.",
                    _IMAGE_GEN_SCRIPT_RELPATH,
                    os.environ.get("CODEX_HOME", ""),
                    ", ".join(_IMAGE_GEN_CODEX_HOME_FALLBACKS),
                )
            return False

        try:
            fingerprint = os.path.getmtime(script)
        except OSError:
            fingerprint = 0.0

        if self._image_gen_verdict_is_cached(script, fingerprint):
            return self._image_gen_precheck[3]

        # The dry run is deliberately executed outside the lock: it spawns a
        # subprocess, and holding the lock across it would stall every other
        # chat's turn behind a script that happens to hang until the timeout.
        # A cold-cache burst can therefore run it more than once — harmless.
        run_env = dict(os.environ)
        if env:
            run_env.update(env)
        ok, detail = self._run_image_gen_dry_run(script, run_env)
        if not ok:
            logger.warning(
                "imagegen skill CLI precheck failed for %s: %s — image "
                "generation will not be offered in this session.",
                script,
                detail,
            )
        self._image_gen_store_verdict(script, fingerprint, ok)
        return ok

    def _image_gen_verdict_is_cached(
        self, script: Optional[str], fingerprint: float
    ) -> bool:
        """Whether a still-fresh precheck verdict exists for this script."""
        with self._image_gen_lock:
            cached = self._image_gen_precheck
            return bool(
                cached
                and cached[1] == script
                and cached[2] == fingerprint
                and (time.time() - cached[0]) < _IMAGE_GEN_PRECHECK_TTL
            )

    def _image_gen_store_verdict(
        self, script: Optional[str], fingerprint: float, ok: bool
    ) -> None:
        """Record ``(checked_at, script, mtime, ok)`` as the current verdict."""
        with self._image_gen_lock:
            self._image_gen_precheck = (time.time(), script, fingerprint, ok)

    @staticmethod
    def _run_image_gen_dry_run(script: str, run_env: Dict[str, str]) -> tuple[bool, str]:
        """Invoke the CLI's dry-run mode once. Returns ``(ok, detail)``.

        The output path is inside a temp dir so a stray non-dry-run write can
        never touch the workspace, and it is removed afterwards.
        """
        try:
            with tempfile.TemporaryDirectory(prefix="codex-imagegen-precheck-") as tmp:
                proc = subprocess.run(
                    [
                        sys.executable,
                        script,
                        "generate",
                        "--prompt",
                        "precheck",
                        "--out",
                        os.path.join(tmp, "precheck.png"),
                        "--dry-run",
                    ],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=_IMAGE_GEN_PRECHECK_TIMEOUT,
                    env=run_env,
                )
        except subprocess.TimeoutExpired:
            return False, f"timed out after {_IMAGE_GEN_PRECHECK_TIMEOUT:.0f}s"
        except Exception as e:
            return False, str(e)

        if proc.returncode != 0:
            stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
            return False, f"exit {proc.returncode}: {stderr[-500:] or '(no stderr)'}"
        return True, "ok"

    def _image_gen_available(self) -> bool:
        """Whether image generation is both enabled and prechecked OK."""
        return bool(self.valves.ENABLE_IMAGE_GENERATION) and self._precheck_image_gen(
            env=self._build_image_gen_env()
        )

    # ── Image delivery back into the chat (PR-IMG-3) ────────
    #
    # The bundled CLI writes to the filesystem, which OpenWebUI cannot render.
    # To make a generated image appear inline under the assistant reply it has
    # to become a Files DB row whose id the frontend can request. The route
    # taken here mirrors the publish Action (codex_sdk_publish_action.py) and
    # the native built-in `generate_image` tool (open_webui/tools/builtin.py):
    #
    #   * Registration is lightweight — the row's ``path`` IS the workspace
    #     file, so nothing is copied and nothing is indexed for RAG. That only
    #     resolves under local storage (`LocalStorageProvider.get_file` returns
    #     the path verbatim), hence `_storage_is_local`.
    #   * The chat item shape is ``{'type': 'image', 'id', 'url', 'name',
    #     'content_type'}``, exactly what `generate_image` builds.
    #   * The frontend *assigns* ``message.files = data.files`` on a
    #     ``chat:message:files`` event (Chat.svelte), so the event must carry
    #     the complete list. `Chats.add_message_files_by_id_and_message_id`
    #     returns that merged list; we fall back to our own list when it comes
    #     back empty (which it does when the assistant message is not yet in
    #     the chat history — see the comment at the call site).
    #
    # `open_webui` imports stay deferred so this module remains importable for
    # local syntax checks; only the container runtime has the package.

    def _image_gen_scan_dirs(self, workspace_dir: Optional[str]) -> List[str]:
        """Directories to diff for images produced by one turn.

        The configured output dir always comes first. The workspace root is
        appended only when IMAGE_GEN_SCAN_WORKSPACE is on, since the two
        overlap (the output dir lives inside it) and the wider scan costs a
        full directory walk.
        """
        if not workspace_dir:
            return []
        dirs = [os.path.join(workspace_dir, *self._image_gen_output_dir().split("/"))]
        if self.valves.IMAGE_GEN_SCAN_WORKSPACE:
            dirs.append(workspace_dir)
        return dirs

    @staticmethod
    def _iter_image_files(root: str):
        """Yield absolute paths of image files under ``root``."""
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in _IMAGE_GEN_SCAN_EXCLUDES]
            for name in filenames:
                if name.lower().endswith(_IMAGE_GEN_EXTENSIONS):
                    yield os.path.join(dirpath, name)

    def _snapshot_image_files(self, scan_dirs: List[str]) -> Dict[str, tuple]:
        """Map abs path -> (mtime, size) for every image currently on disk.

        Both fields are recorded because the CLI overwrites its output file
        when it regenerates to the same path: size alone can repeat, and some
        filesystems only give whole-second mtime resolution, so a regenerate
        within the same second is caught by either field changing.
        """
        snapshot: Dict[str, tuple] = {}
        for root in scan_dirs:
            if not os.path.isdir(root):
                continue
            for path in self._iter_image_files(root):
                try:
                    stat = os.stat(path)
                except OSError:
                    continue
                snapshot[path] = (stat.st_mtime, stat.st_size)
        return snapshot

    def _collect_new_image_files(
        self, snapshot: Dict[str, tuple], scan_dirs: List[str]
    ) -> List[str]:
        """Image files added or rewritten since ``snapshot``, oldest first.

        Ties on mtime are broken by path. That matters for `generate-batch`,
        which produces its images concurrently: a whole batch can land within
        the same second, and without the path tiebreak the "keep the newest"
        trim in `_deliver_generated_images` would pick an arbitrary subset.
        Path order restores determinism, and it happens to match batch order
        because the CLI prefixes batch outputs with a zero-padded index
        (`001-<slug>.png`).
        """
        current = self._snapshot_image_files(scan_dirs)
        changed = [
            path
            for path, fingerprint in current.items()
            if snapshot.get(path) != fingerprint
        ]
        changed.sort(key=lambda path: (current[path][0], path))
        return changed

    @staticmethod
    async def _call_owui(func, *args):
        """Invoke an OpenWebUI model method that is sync OR async.

        Recent releases migrated ``Files``/``Chats`` methods to ``async def``;
        older ones are plain functions. Calling an ``async def`` without
        awaiting yields a coroutine that is always truthy — which would make
        "the call returned a row" tests pass on nothing. Detect and await it.
        Sync calls run inline, matching the publish Action.
        """
        result = func(*args)
        if asyncio.iscoroutine(result):
            return await result
        return result

    @staticmethod
    def _storage_is_local() -> bool:
        """Whether Files DB rows are served straight off local disk.

        A remote backend (S3/GCS/Azure) would try to fetch the registered
        workspace path from the cloud and 404, so delivery is skipped rather
        than emitting broken image URLs. An unreadable config is assumed local,
        matching the publish Action.
        """
        try:
            from open_webui import config as owui_config

            return str(getattr(owui_config, "STORAGE_PROVIDER", "") or "") in (
                "",
                "local",
            )
        except Exception as e:
            logger.warning(
                "Image delivery: could not read STORAGE_PROVIDER, assuming local: %s", e
            )
            return True

    @staticmethod
    def _is_saved_chat_id(chat_id: Optional[str]) -> bool:
        """Mirror ``open_webui.utils.chat_id.is_saved_chat_id``.

        Temporary and channel chats are not persisted, so attaching files to
        them would write to a row that does not exist.
        """
        if not chat_id:
            return False
        return not chat_id.startswith(_UNSAVED_CHAT_ID_PREFIXES)

    async def _register_image_file(
        self, abs_path: str, rel_path: str, workspace_dir: str, user_id: str
    ) -> Optional[dict]:
        """Register one generated image in the Files DB; return its chat item.

        Returns None when the file cannot be registered; the caller reports the
        path instead. The id is a uuid5 over (user, workspace, relative path)
        so regenerating to the same path reuses the row and its URL — and, like
        the publish Action, deliberately NOT a copy: the row points at the live
        workspace file, so the displayed image follows whatever was written
        last.
        """
        try:
            from open_webui.models.files import FileForm, Files
        except Exception as e:
            logger.warning("Image delivery: open_webui is not importable: %s", e)
            return None

        try:
            stat = os.stat(abs_path)
        except OSError as e:
            logger.warning("Image delivery: cannot stat %s: %s", abs_path, e)
            return None

        basename = os.path.basename(abs_path)
        content_type = mimetypes.guess_type(basename)[0] or "image/png"

        try:
            file_id = str(
                uuid.uuid5(uuid.NAMESPACE_DNS, f"{user_id}:{workspace_dir}:{rel_path}")
            )
        except Exception:
            file_id = str(uuid.uuid4())

        try:
            existing = await self._call_owui(Files.get_file_by_id, file_id)
            if not existing:
                form = FileForm(
                    id=file_id,
                    filename=basename,
                    path=abs_path,
                    data={"status": "completed", "skip_rag": True},
                    meta={
                        "name": basename,
                        "content_type": content_type,
                        "size": stat.st_size,
                        "source": "codex_image_generation",
                        "skip_rag": True,
                    },
                )
                # insert_new_file swallows its own exceptions and returns None
                # on failure, so the return value is the only failure signal.
                if not await self._call_owui(Files.insert_new_file, user_id, form):
                    logger.warning(
                        "Image delivery: Files.insert_new_file returned no row for %s",
                        abs_path,
                    )
                    return None
        except Exception as e:
            logger.warning("Image delivery: registering %s failed: %s", abs_path, e)
            return None

        # Relative URL: the frontend resolves it same-origin, which is what the
        # publish Action falls back to when no request object is available.
        #
        # The `?v=` cache-buster is load-bearing, not cosmetic. The url is a
        # pure function of the id, and the id is a uuid5 over (user, workspace,
        # rel_path) — so regenerating onto the same path reuses the row *and the
        # url*. OpenWebUI's `/api/v1/files/{id}/content` streams that path from
        # disk with no `Cache-Control` header, so an unchanged url lets the
        # browser (or a proxy) replay the previous bytes without revalidating
        # (heuristic freshness, ~10% of the file's age since Last-Modified).
        # Folding mtime+size in makes every rewrite a distinct url — the same
        # two fields `_snapshot_image_files` diffs on. Same fix, same format as
        # the publish Action's `_content_version`.
        raw_id = str(file_id).split("/")[-1]
        version = f"{int(stat.st_mtime * 1000)}-{stat.st_size}"
        return {
            "type": "image",
            "id": file_id,
            "url": f"/api/v1/files/{raw_id}/content?v={version}",
            "name": basename,
            "content_type": content_type,
            "size": stat.st_size,
        }

    async def _deliver_generated_images(
        self,
        snapshot: Dict[str, tuple],
        scan_dirs: List[str],
        workspace_dir: str,
        user_id: str,
        chat_id: str,
        message_id: Optional[str],
        emitter,
    ) -> None:
        """Attach this turn's new images to the assistant reply.

        Best-effort by design: every failure path logs (or reports by path) and
        returns, because a broken Files DB must never cost the user the text
        reply that was already streamed.
        """
        if emitter is None or not scan_dirs or not self._image_gen_available():
            return

        new_files = self._collect_new_image_files(snapshot, scan_dirs)
        if not new_files:
            return

        problems: List[str] = []

        # Soft cost guard. The money is spent by the time anything here can
        # count files — the CLI is a subprocess and its calls reach the agent as
        # command notifications rather than as refusable requests — so all this
        # can do is tell the user what the turn actually cost. The prompt block
        # states the same number as a limit, which is the part that prevents it.
        image_budget = int(self.valves.IMAGE_GEN_MAX_IMAGES_PER_TURN or 0)
        if image_budget and len(new_files) > image_budget:
            await self._emit_status(
                emitter,
                f"Image generation: {len(new_files)} images written this turn, "
                f"over the {image_budget}-per-turn limit",
                done=False,
            )

        max_files = max(1, int(self.valves.IMAGE_GEN_MAX_FILES_PER_TURN or 1))
        if len(new_files) > max_files:
            # Keep the newest: a turn that regenerated the same path produced
            # its final image last.
            dropped = new_files[:-max_files]
            new_files = new_files[-max_files:]
            problems.append(
                f"{len(dropped)} older image(s) not attached: "
                + ", ".join(os.path.basename(p) for p in dropped)
            )

        max_bytes = max(0.0, float(self.valves.IMAGE_GEN_MAX_FILE_MB or 0)) * 1024 * 1024
        storage_local = self._storage_is_local()
        items: List[dict] = []
        for path in new_files:
            try:
                size = os.path.getsize(path)
            except OSError as e:
                logger.warning("Image delivery: cannot size %s: %s", path, e)
                continue
            if max_bytes and size > max_bytes:
                problems.append(
                    f"{os.path.basename(path)} is {size / 1048576:.1f} MB "
                    f"(over the {self.valves.IMAGE_GEN_MAX_FILE_MB:g} MB limit)"
                )
                continue
            if not storage_local:
                problems.append(
                    "storage backend is not local, so images cannot be inlined"
                )
                break
            rel_path = (
                os.path.relpath(path, workspace_dir)
                if workspace_dir
                else os.path.basename(path)
            )
            item = await self._register_image_file(
                path, rel_path, workspace_dir, user_id
            )
            if item:
                items.append(item)
            else:
                problems.append(f"{os.path.basename(path)} could not be registered")

        if items:
            if message_id and self._is_saved_chat_id(chat_id):
                # Persist so the images survive a reload. The merged list is
                # preferred over `items` because the frontend replaces
                # message.files wholesale; but if the assistant message is not
                # yet in the chat history (which is common for a freshly
                # streamed reply) the call returns [] — in that case our own
                # list is the only one that has the images, and the frontend's
                # own chat save persists them.
                try:
                    from open_webui.models.chats import Chats

                    merged = await self._call_owui(
                        Chats.add_message_files_by_id_and_message_id,
                        chat_id,
                        message_id,
                        items,
                    )
                    if isinstance(merged, list) and merged:
                        items = merged
                except Exception as e:
                    logger.warning(
                        "Image delivery: could not persist files to chat %s: %s",
                        chat_id,
                        e,
                    )

            try:
                await emitter(
                    {"type": "chat:message:files", "data": {"files": items}}
                )
            except Exception as e:
                logger.warning("Image delivery: emitting chat:message:files failed: %s", e)

        if problems:
            await self._emit_status(
                emitter, "Image generation: " + "; ".join(problems), done=False
            )

    async def _deliver_generated_images_safely(self, **kwargs) -> None:
        """Time-bounded wrapper around `_deliver_generated_images`.

        Called from the stream generator's ``finally``, i.e. before the SSE
        stream closes, so the frontend still sees the event. Any failure is
        swallowed: the reply itself has already been delivered by then.
        """
        try:
            await asyncio.wait_for(
                self._deliver_generated_images(**kwargs),
                timeout=_IMAGE_GEN_DELIVERY_TIMEOUT,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Image delivery timed out after %.0fs; images left unattached.",
                _IMAGE_GEN_DELIVERY_TIMEOUT,
            )
        except Exception as e:
            logger.warning("Image delivery failed: %s", e)

    # ── Session tracking ────────────────────────────────────

    def _get_thread_id(self, chat_id: str) -> Optional[str]:
        with self._map_lock:
            return self._session_map.get(chat_id)

    def _set_thread_id(self, chat_id: str, thread_id: str) -> None:
        with self._map_lock:
            self._session_map[chat_id] = thread_id
            _save_session_map(self._session_map)

    # ── OpenWebUI entry point ───────────────────────────────

    def _parse_models(self) -> List[str]:
        """Parse ``valves.MODELS`` into a de-duplicated, order-preserving id list.

        Comma-separated → trimmed → empties dropped → first-occurrence wins.
        Purely local; no network.
        """
        seen: set = set()
        out: List[str] = []
        for raw in (self.valves.MODELS or "").split(","):
            mid = raw.strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            out.append(mid)
        return out

    def pipes(self) -> List[dict]:
        """Publish the admin-configured models to the OpenWebUI selector.

        Each model id in ``valves.MODELS`` becomes one selectable manifold
        sub-model. OpenWebUI's ``get_function_models`` builds the final model
        object and prepends ``self.name`` to each sub-model's display name, so
        we set ``self.name = "Codex SDK: "`` here to produce labels like
        ``Codex SDK: gpt-5.4``. The sub-model ``id`` stays the raw model id
        (used for routing in ``pipe``); the manifold id becomes
        ``<pipe.id>.<model_id>``. Empty ``MODELS`` returns ``[]`` so the pipe
        publishes no sub-models.
        """
        # Manifold display prefix: "Codex SDK: " + "<model_id>".
        self.name = "Codex SDK: "
        return [{"id": m, "name": m} for m in self._parse_models()]

    def _strip_model_prefix(self, model_id: str) -> str:
        """Strip the OpenWebUI manifold prefix (``<pipe.id>.<model_id>``).

        Only strips when the value starts with ``<self.id>.``, so model ids
        that themselves contain dots (e.g. ``gpt-5.4``) survive intact when no
        prefix is present.
        """
        if not model_id:
            return ""
        prefix = f"{self.id}."
        if model_id.startswith(prefix):
            return model_id[len(prefix):]
        return model_id

    async def pipe(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
        __event_emitter__=None,
        __chat_id__: Optional[str] = None,
        __message_id__: Optional[str] = None,
        __messages__: Optional[list] = None,
        __files__: Optional[list] = None,
        **kwargs,
    ) -> Union[str, AsyncGenerator]:
        """
        Main pipe entry point called by OpenWebUI for every chat message.
        """

        # --- Resolve chat context ---
        chat_id = __chat_id__ or "default"
        user_id = "unknown"
        if isinstance(__user__, dict):
            user_id = __user__.get("id", "unknown")
        messages = __messages__ or body.get("messages", [])
        if not messages:
            return "No messages provided."

        # Extract last user message
        user_text = self._extract_last_user_text(messages)
        if not user_text:
            return "Empty user message."

        # --- Stage attachments into the workspace (PR6) ---
        # Uploaded files are copied and base64 images decoded into the per-chat
        # workspace so the Codex agent can read them by path. A notice listing
        # the staged paths is appended to the user message text.
        workspace_dir = self._get_workspace_dir(user_id=user_id, chat_id=chat_id)
        files = self._collect_request_files(body, __metadata__, __files__)
        attachment_notice = self._process_attachments(
            messages=messages, files=files, workspace_dir=workspace_dir
        )
        if attachment_notice:
            user_text = f"{user_text}\n\n{attachment_notice}"

        # --- Emit status ---
        await self._emit_status(__event_emitter__, "Initializing Codex agent...", done=False)

        # --- Resolve model for this request ---
        # Users can only use models the admin published in MODELS. The selector
        # sends the manifold id "<pipe.id>.<model_id>"; strip the prefix and
        # keep the selection only if it is in the published list. An absent or
        # out-of-list selection falls back to the first published model.
        selected = self._strip_model_prefix(body.get("model") or "")
        published = self._parse_models()
        if published and selected in published:
            resolved_model = selected
        elif published:
            resolved_model = published[0]
        else:
            # No models published — pipe isn't selectable, but a direct API
            # call may still reach here; pass the raw selection through.
            resolved_model = selected

        # --- Build Codex client ---
        try:
            config = self._build_codex_config(chat_id=chat_id, user_id=user_id)
            codex = AsyncCodex(config=config)
        except Exception as e:
            await self._emit_status(__event_emitter__, f"Codex startup failed: {e}", done=True)
            return f"Error: Failed to start Codex — {e}"

        streaming = body.get("stream", False)
        handed_off = False  # True once the codex client is owned by the stream generator

        try:
            # --- Resolve or create Thread ---
            existing_id = self._get_thread_id(chat_id)
            thread: CodexThread

            if existing_id:
                try:
                    # Pass sandbox/approval_mode on resume: a resumed thread
                    # otherwise keeps whatever it was saved with (or the codex
                    # default workspace_write), which re-triggers bwrap in the
                    # container. turn() below also overrides per-turn as a guard.
                    thread = await codex.thread_resume(
                        existing_id,
                        model=resolved_model or None,
                        sandbox=self._resolve_sandbox(),
                        approval_mode=self._resolve_approval_mode(),
                    )
                    await self._emit_status(__event_emitter__, "Resumed existing session.", done=True)
                except Exception:
                    # Resume failed, create new
                    existing_id = None

            if not existing_id:
                workspace_dir = self._get_workspace_dir(
                    user_id=user_id, chat_id=chat_id
                )
                system_instructions = self._build_final_system_message(
                    body=body,
                    messages=messages,
                    metadata=__metadata__,
                    user=__user__,
                    workspace_dir=workspace_dir,
                )
                thread = await codex.thread_start(
                    model=resolved_model or None,
                    sandbox=self._resolve_sandbox(),
                    approval_mode=self._resolve_approval_mode(),
                    base_instructions=system_instructions or None,
                )
                self._set_thread_id(chat_id, thread.id)
                await self._emit_status(__event_emitter__, "New Codex session created.", done=True)

            # --- Stream the turn ---
            if streaming:
                # Hand codex ownership to the generator; it closes the process
                # when iteration ends. The outer finally must NOT close it here,
                # because returning the generator completes this coroutine and
                # would otherwise kill the subprocess before streaming starts.
                handed_off = True
                return self._stream_response(
                    codex=codex,
                    thread=thread,
                    user_text=user_text,
                    chat_id=chat_id,
                    emitter=__event_emitter__,
                    workspace_dir=workspace_dir,
                    user_id=user_id,
                    message_id=__message_id__,
                )
            else:
                result = await thread.run(user_text)
                return result.final_response or "Codex returned empty response."

        except Exception as e:
            logger.exception("Codex pipe error")
            await self._emit_status(__event_emitter__, f"Error: {e}", done=True)
            return f"Error: {e}"
        finally:
            # Only close for the non-streaming path (or on error before hand-off).
            # The streaming generator closes codex itself once the turn is done.
            if not handed_off:
                await codex.close()

    # ── Streaming generator ─────────────────────────────────

    async def _stream_response(
        self,
        codex,
        thread: CodexThread,
        user_text: str,
        chat_id: str,
        emitter=None,
        workspace_dir: Optional[str] = None,
        user_id: Optional[str] = None,
        message_id: Optional[str] = None,
    ) -> AsyncGenerator:
        """Stream Codex turn events back to OpenWebUI as text deltas.

        Architecture (PR1):
          - Producer task: iterates ``turn_handle.stream()`` (native async
            iterator) and pushes each notification onto an ``asyncio.Queue``.
            On stream end or producer exception it pushes a sentinel so the
            consumer can terminate cleanly.
          - Consumer generator (this body): pulls from the queue with
            ``asyncio.wait_for(queue.get(), timeout=TIMEOUT)`` and dispatches
            on ``notification.method``. The bounded wait is the watchdog: if
            no notification arrives for ``TIMEOUT`` seconds, the turn is stuck
            and we call ``turn_handle.interrupt()``.
          - Ownership: the generator owns ``codex`` for the streaming path and
            closes it in ``finally`` (the ``handed_off`` contract in ``pipe``).
          - Image delivery (PR-IMG-3): the image dirs are snapshotted before the
            turn and diffed in ``finally``, still inside the open stream, so the
            ``chat:message:files`` event reaches the frontend that will persist
            it.
        """
        queue: asyncio.Queue = asyncio.Queue()
        # Distinct sentinels so the consumer can tell "stream ended normally"
        # from "producer raised".
        END_SENTINEL = object()
        PRODUCER_ERROR = object()  # carries (exc,) via a side dict to avoid tuple ambiguity

        # Snapshot BEFORE the turn: the diff afterwards is what this turn wrote.
        image_scan_dirs = self._image_gen_scan_dirs(workspace_dir)
        image_snapshot = (
            self._snapshot_image_files(image_scan_dirs) if image_scan_dirs else {}
        )

        # Assigned inside the ``try`` below but read from the ``finally``, so it
        # needs a binding that outlives a failure to start the turn.
        producer_task: Optional[asyncio.Task] = None

        buffer = ""
        interrupted = False  # guards against double-interrupt on repeated timeouts
        saw_completed = False
        emitted_any = False  # any user-visible text/tool block emitted
        think_open = False  # <think> block currently open
        turn_ran = False  # thread.turn() returned a handle — files may exist
        stream_ended = False  # ended normally / via error, as opposed to GeneratorExit
        # Accumulated command stdout/stderr per item_id, used as a fallback when
        # the completed item carries no aggregated_output.
        cmd_output: Dict[str, str] = {}

        async def _close_think() -> None:
            nonlocal think_open
            if think_open:
                think_open = False
                await _emit_text("\n</think>\n\n")

        async def _emit_text(text: str) -> None:
            nonlocal emitted_any
            if text:
                emitted_any = True
                await _yield(text)

        # The consumer generator cannot call ``yield`` from a nested function, so
        # ``_emit_text`` / ``_close_think`` queue pending chunks here and the main
        # loop flushes them. This keeps the dispatch branches readable.
        pending: List[str] = []

        async def _yield(text: str) -> None:
            if text:
                pending.append(text)

        async def _producer() -> None:
            try:
                async for notification in turn_handle.stream():
                    await queue.put(notification)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception("Codex stream producer error")
                await queue.put((PRODUCER_ERROR, e))
            finally:
                await queue.put(END_SENTINEL)

        try:
            # Starting the turn lives INSIDE the try, not above it. ``pipe()``
            # has already handed the codex client to this generator
            # (``handed_off``), so nothing else will close it; and OpenWebUI
            # iterates this generator *outside* its own error handling, so an
            # exception escaping from here would both leak the subprocess and
            # abort the SSE stream with no message ever reaching the chat.
            turn_handle = await thread.turn(
                user_text,
                effort=self._resolve_effort(),
                sandbox=self._resolve_sandbox(),
                approval_mode=self._resolve_approval_mode(),
            )
            turn_ran = True
            await self._emit_status(emitter, "Agent is thinking...", done=False)

            producer_task = asyncio.create_task(
                _producer(), name="codex-stream-producer"
            )

            while True:
                try:
                    item = await asyncio.wait_for(
                        queue.get(), timeout=self.valves.TIMEOUT
                    )
                except asyncio.TimeoutError:
                    # Watchdog: no progress for TIMEOUT seconds.
                    if interrupted:
                        # interrupt() already issued and still nothing — give up
                        # rather than spin forever.
                        await _emit_text("\n\n[Stream stalled after interrupt; aborting.]")
                        break
                    interrupted = True
                    await self._emit_status(
                        emitter, "No response, interrupting...", done=False
                    )
                    try:
                        await turn_handle.interrupt()
                    except Exception as e:
                        logger.warning("turn_handle.interrupt() failed: %s", e)
                    # Keep draining: the stream should yield further notifications
                    # ending in turn/completed (status=interrupted).
                    continue

                if item is END_SENTINEL:
                    break
                if isinstance(item, tuple) and item and item[0] is PRODUCER_ERROR:
                    await _emit_text(f"\n\n[Stream Error: {item[1]}]")
                    continue

                notification = item
                method = notification.method
                payload = notification.payload

                # --- Turn started (TTFT) ---
                if method == "turn/started":
                    await self._emit_status(emitter, "Agent is thinking...", done=False)

                # --- Reasoning deltas → <think> block ---
                elif method in (
                    "item/reasoning/summaryTextDelta",
                    "item/reasoning/textDelta",
                ):
                    if self.valves.SHOW_THINKING:
                        delta = getattr(payload, "delta", None)
                        if delta and isinstance(delta, str):
                            if not think_open:
                                think_open = True
                                await _emit_text("\n<think>\n")
                            await _emit_text(delta)

                # --- Agent message delta (text streaming) ---
                elif method == "item/agentMessage/delta":
                    await _close_think()
                    delta = getattr(payload, "delta", None)
                    if delta and isinstance(delta, str):
                        buffer += delta
                        await _emit_text(delta)

                # --- Tool execution started ---
                elif method == "item/started":
                    inner = self._unwrap_item(getattr(payload, "item", None))
                    item_type = getattr(inner, "type", None)
                    if item_type == "commandExecution":
                        cmd = getattr(inner, "command", None) or "unknown"
                        await self._emit_status(emitter, f"Running: {cmd}", done=False)
                    elif item_type == "fileChange":
                        paths = self._file_change_paths(inner)
                        await self._emit_status(
                            emitter,
                            f"Editing files: {paths}" if paths else "Editing files...",
                            done=False,
                        )
                    elif item_type == "mcpToolCall":
                        tool = getattr(inner, "tool", None) or "mcp tool"
                        await self._emit_status(emitter, f"Calling MCP tool: {tool}", done=False)

                # --- Command stdout/stderr delta (accumulate for fallback result) ---
                elif method == "item/commandExecution/outputDelta":
                    delta = getattr(payload, "delta", None)
                    item_id = getattr(payload, "item_id", None) or getattr(payload, "itemId", None)
                    if delta and isinstance(delta, str) and item_id:
                        cmd_output[item_id] = cmd_output.get(item_id, "") + delta

                # --- File change patch updated ---
                elif method == "item/fileChange/patchUpdated":
                    paths = self._file_change_paths_from_payload(payload)
                    await self._emit_status(
                        emitter,
                        f"Editing files: {paths}" if paths else "Editing files...",
                        done=False,
                    )

                # --- MCP tool call progress ---
                elif method == "item/mcpToolCall/progress":
                    msg = getattr(payload, "message", None)
                    if msg:
                        await self._emit_status(emitter, f"MCP: {msg}", done=False)

                # --- Item completed → render tool-call block ---
                elif method == "item/completed":
                    await _close_think()
                    inner = self._unwrap_item(getattr(payload, "item", None))
                    item_type = getattr(inner, "type", None)
                    if item_type in ("commandExecution", "fileChange", "mcpToolCall"):
                        item_id = getattr(inner, "id", None) or ""
                        block = self._render_tool_call_block(
                            inner, fallback_output=cmd_output.get(item_id, "")
                        )
                        if block:
                            await _emit_text(block)
                        if item_type == "commandExecution":
                            cmd = getattr(inner, "command", None) or "command"
                            await self._emit_status(emitter, f"Ran: {cmd}", done=False)

                # --- Turn completed ---
                elif method == "turn/completed":
                    await _close_think()
                    saw_completed = True
                    await self._emit_status(emitter, "Done.", done=True)
                    if interrupted:
                        await _emit_text(
                            "\n\n[Turn interrupted: no response from the model "
                            f"within {self.valves.TIMEOUT}s.]"
                        )

                # --- Token usage (debug) ---
                elif method == "thread/tokenUsage/updated":
                    if self.valves.DEBUG:
                        await self._emit_status(
                            emitter, self._format_token_usage(payload), done=False
                        )

                # --- Context compacted ---
                elif method == "thread/compacted":
                    await self._emit_status(emitter, "Context compacted.", done=False)

                # --- Model rerouted ---
                elif method == "model/rerouted":
                    frm = getattr(payload, "from_model", None) or getattr(payload, "fromModel", None)
                    to = getattr(payload, "to_model", None) or getattr(payload, "toModel", None)
                    await self._emit_status(
                        emitter, f"Model rerouted: {frm} → {to}", done=False
                    )

                # --- Warning ---
                elif method == "warning":
                    if self.valves.DEBUG:
                        msg = getattr(payload, "message", None)
                        if msg:
                            await self._emit_status(emitter, f"Warning: {msg}", done=False)

                # --- Error ---
                elif method == "error":
                    await _emit_text(f"\n\n[Error: {self._extract_error_message(payload)}]")

                # Flush any chunks queued by the dispatch branch above.
                if pending:
                    flush = "".join(pending)
                    pending.clear()
                    yield flush

            # Flush any tail chunks queued by a branch that then hit ``break``
            # (e.g. the stall-after-interrupt message).
            if pending:
                flush = "".join(pending)
                pending.clear()
                yield flush

            # Ensure at least a minimal response
            if not emitted_any and not interrupted:
                yield "Codex completed the turn with no text output."

            stream_ended = True

        except Exception as e:
            logger.exception("Stream error")
            stream_ended = True
            yield f"\n\n[Stream Error: {e}]"
        finally:
            # Stop the producer if it is still running (e.g. consumer bailed out
            # early, or the turn never started so there is no producer at all).
            # On a clean run it has already pushed END_SENTINEL and exited.
            if producer_task is not None and not producer_task.done():
                producer_task.cancel()
                try:
                    await producer_task
                except (asyncio.CancelledError, Exception):
                    pass
            # The generator owns the codex client for the streaming path. Close
            # it first: delivery below can take up to its timeout, and the
            # subprocess has nothing left to do once the turn has ended.
            try:
                await codex.close()
            except Exception:
                pass
            # Attach any images this turn produced. Runs inside ``finally`` —
            # i.e. while the SSE stream is still open — because the frontend
            # assigns message.files from the event and only persists the chat
            # once the stream ends. Gated on ``stream_ended`` so a generator
            # closed early (client disconnect) does not start DB work during
            # GeneratorExit, and on ``turn_ran`` because a turn that never
            # started cannot have written anything.
            if stream_ended and turn_ran and image_scan_dirs:
                await self._deliver_generated_images_safely(
                    snapshot=image_snapshot,
                    scan_dirs=image_scan_dirs,
                    workspace_dir=workspace_dir or "",
                    user_id=user_id or "",
                    chat_id=chat_id,
                    message_id=message_id,
                    emitter=emitter,
                )

    # ── Helpers ─────────────────────────────────────────────

    def _extract_last_user_text(self, messages: list) -> str:
        """Extract the text content of the last user message."""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                content = msg.get("content", "")
                if isinstance(content, str):
                    return content
                if isinstance(content, list):
                    parts = [
                        item.get("text", "")
                        for item in content
                        if item.get("type") == "text"
                    ]
                    return " ".join(parts)
        return ""

    # ── Attachment handling (PR6) ───────────────────────────

    @staticmethod
    def _collect_request_files(
        body: dict, metadata: Optional[dict], explicit_files: Optional[list]
    ) -> list:
        """Gather the file-attachment list from every place OpenWebUI puts it.

        OpenWebUI attaches uploads as ``metadata.files`` (mirrored into
        ``__files__``) and may also carry them on ``body['files']`` /
        ``body['metadata']['files']``. First non-empty source wins; items are
        plain dicts shaped like ``{type, id, name, url, content_type}``.

        When the companion ``codex_sdk_files_filter`` is installed, it runs in
        its ``inlet`` *before* RAG, stashing the uploads into
        ``body['codex_files']`` and clearing the RAG-visible locations so the
        files bypass RAG entirely. We prefer that stash here so the agent reads
        the raw file from its workspace instead of RAG-injected snippets.
        """
        if isinstance(body, dict) and body.get("codex_files"):
            return body["codex_files"]
        if isinstance(metadata, dict) and metadata.get("codex_files"):
            return metadata["codex_files"]
        if explicit_files:
            return explicit_files
        if isinstance(metadata, dict) and metadata.get("files"):
            return metadata["files"]
        if isinstance(body, dict):
            if body.get("files"):
                return body["files"]
            body_meta = body.get("metadata")
            if isinstance(body_meta, dict) and body_meta.get("files"):
                return body_meta["files"]
        return []

    def _process_attachments(
        self,
        messages: list,
        files: Optional[list],
        workspace_dir: str,
    ) -> str:
        """Stage uploaded files and pasted images into the workspace.

        Uploaded files are copied (preferred) or symlinked into ``workspace_dir``
        after resolving their on-disk path via the OpenWebUI ``Files`` model
        (falling back to ``OPENWEBUI_UPLOAD_PATH/<id>_<filename>``). Base64
        ``image_url`` parts in the last user message are decoded into the
        workspace too.

        Returns a notice string appended to the user message so the agent knows
        which paths to read; ``""`` when nothing was staged. A single
        attachment failing never aborts the rest or the main flow — each is
        wrapped in its own try/except and logged as a warning.
        """
        staged: List[str] = []

        if files and workspace_dir:
            for item in files:
                try:
                    note = self._stage_uploaded_file(item, workspace_dir)
                    if note:
                        staged.append(note)
                except Exception as e:
                    logger.warning("Failed to stage uploaded attachment %r: %s", item, e)

        # base64 images live in the message content, not the files list.
        if messages and workspace_dir:
            try:
                for note in self._stage_inline_images(messages[-1], workspace_dir):
                    staged.append(note)
            except Exception as e:
                logger.warning("Failed to stage inline image attachment: %s", e)

        if not staged:
            return ""
        return (
            "[Attachments staged in your workspace]\n"
            + "\n".join(f"- {line}" for line in staged)
            + "\nYou can read these files directly from your workspace cwd by their names."
        )

    def _stage_uploaded_file(self, item: Any, workspace_dir: str) -> Optional[str]:
        """Copy one uploaded file into the workspace; return a notice line.

        Returns ``None`` (not an error) when the item has no usable id, no
        source file can be found, or the file was already staged in a previous
        turn — the caller just skips it. Staging is idempotent: OpenWebUI
        re-sends the same attachments on every turn of a chat, so without this
        guard a file uploaded once would be re-copied as ``name_2``, ``name_3``,
        … on each subsequent message.
        """
        if isinstance(item, dict):
            file_obj = item.get("file", item)
        else:
            file_obj = item
        file_id = self._field(file_obj, "id", None)
        filename = (
            self._field(file_obj, "filename", None)
            or self._field(file_obj, "name", None)
            or "upload.bin"
        )

        src_path = self._resolve_upload_source(file_id, filename)
        if not src_path or not os.path.exists(src_path):
            logger.warning(
                "Attachment source not found (id=%r, name=%r); skipping.",
                file_id, filename,
            )
            return None

        # Idempotency: if a file with the natural name already lives in the
        # workspace with the same size as the source, the attachment is
        # unchanged from a prior turn — skip the copy (and the notice). A
        # size mismatch means either a different file or the agent edited it,
        # in which case we fall through to ``_unique_workspace_path`` and stage
        # alongside the existing one rather than clobbering it.
        candidate = os.path.join(workspace_dir, self._safe_workspace_name(filename))
        try:
            src_size = os.path.getsize(src_path)
        except OSError:
            src_size = None
        if src_size is not None and os.path.exists(candidate):
            try:
                if os.path.getsize(candidate) == src_size:
                    return None
            except OSError:
                pass

        dst_path = self._unique_workspace_path(workspace_dir, filename)
        try:
            shutil.copy2(src_path, dst_path)
        except OSError as e:
            # Falling back to a symlink lets large uploads stage without the
            # copy cost; if even that fails we surface the original error.
            logger.debug("copy2 failed (%s); trying symlink %s -> %s", e, src_path, dst_path)
            try:
                os.symlink(src_path, dst_path)
            except OSError:
                raise
        return f"file `{os.path.basename(dst_path)}` (uploaded, copied to workspace)"

    def _resolve_upload_source(self, file_id: Any, filename: str) -> Optional[str]:
        """Resolve the on-disk path of an uploaded file.

        Preferred: the OpenWebUI ``Files`` DB record (``Files.get_file_by_id``
        returns a ``FileModel`` whose ``.path`` is the real filesystem path).
        Fallback: ``OPENWEBUI_UPLOAD_PATH/<file_id>_<filename>``, used when
        ``open_webui`` isn't importable or the record has no path.
        """
        if file_id:
            try:
                from open_webui.models.files import Files

                record = Files.get_file_by_id(str(file_id))
                if record is not None:
                    path = getattr(record, "path", None)
                    if path:
                        return path
            except Exception as e:
                logger.debug(
                    "Files.get_file_by_id(%r) unavailable, falling back to "
                    "OPENWEBUI_UPLOAD_PATH: %s", file_id, e,
                )

        upload_root = (self.valves.OPENWEBUI_UPLOAD_PATH or "").strip()
        if upload_root and file_id:
            return os.path.join(upload_root, f"{file_id}_{filename}")
        return None

    def _stage_inline_images(self, user_msg: dict, workspace_dir: str) -> List[str]:
        """Decode base64 ``image_url`` parts from a user message into the workspace.

        Idempotent: each image is named by a hash of its decoded bytes, so the
        same pasted image re-sent on a later turn (or duplicated within one
        message) maps to the same filename and is skipped if already present —
        no ``image_0_2.png`` / ``image_0_3.png`` accumulation.
        """
        notes: List[str] = []
        content = user_msg.get("content", "") if isinstance(user_msg, dict) else ""
        if not isinstance(content, list):
            return notes

        for item in content:
            if not isinstance(item, dict) or item.get("type") != "image_url":
                continue
            image_url = ""
            iu = item.get("image_url")
            if isinstance(iu, dict):
                image_url = iu.get("url", "") or ""
            elif isinstance(iu, str):
                image_url = iu
            if not image_url.startswith("data:image"):
                continue
            try:
                header, encoded = image_url.split(",", 1)
                ext = header.split(";")[0].split("/")[-1]
                ext = re.sub(r"[^A-Za-z0-9]", "", ext) or "png"
                raw = base64.b64decode(encoded)
                digest = hashlib.sha256(raw).hexdigest()[:12]
                file_name = f"image_{digest}.{ext}"
                dst_path = os.path.join(workspace_dir, file_name)
                if os.path.exists(dst_path):
                    continue  # already staged this exact image
                with open(dst_path, "wb") as f:
                    f.write(raw)
                notes.append(
                    f"image `{file_name}` (pasted image, decoded to workspace)"
                )
            except Exception as e:
                logger.warning("Failed to decode inline image attachment: %s", e)
        return notes

    @staticmethod
    def _safe_workspace_name(filename: str) -> str:
        """Sanitise an uploaded filename to a workspace-safe basename.

        Takes the basename and replaces any path separators so a ``name`` like
        ``../etc/passwd`` cannot escape the workspace.
        """
        safe_name = os.path.basename(str(filename)) or "upload.bin"
        safe_name = safe_name.replace(os.sep, "_")
        if os.path.altsep:
            safe_name = safe_name.replace(os.path.altsep, "_")
        return safe_name

    @staticmethod
    def _unique_workspace_path(workspace_dir: str, filename: str) -> str:
        """Return a non-colliding path inside ``workspace_dir`` for ``filename``.

        The basename is sanitised via ``_safe_workspace_name``. If the resolved
        name already exists, a ``_2``, ``_3`` … suffix is added.
        """
        safe_name = Pipe._safe_workspace_name(filename)
        candidate = os.path.join(workspace_dir, safe_name)
        if not os.path.exists(candidate):
            return candidate
        stem, ext = os.path.splitext(safe_name)
        k = 2
        while True:
            candidate = os.path.join(workspace_dir, f"{stem}_{k}{ext}")
            if not os.path.exists(candidate):
                return candidate
            k += 1

    def _extract_system_prompt(
        self,
        body: dict,
        messages: list,
        metadata: Optional[dict],
    ) -> Optional[str]:
        """Resolve the user-supplied system prompt using a 5-level priority.

        Order (first non-empty wins):
          1. ``body["system_prompt"]``          — explicit per-request override
          2. ``metadata.model.params.system``    — model params carried in metadata
          3. Model DB lookup by id               — ``Models.get_model_by_id(...).params.system``
          4. ``body["params"]["system"]``        — body-level params
          5. First ``role=system`` message       — OpenWebUI's default placement

        Returns ``None`` when nothing is configured, so the caller can still
        fall back to the guideline-only baseline.
        """
        # 1. body.get("system_prompt")
        if isinstance(body, dict):
            sp = body.get("system_prompt")
            if isinstance(sp, str) and sp.strip():
                return sp

        # 2. metadata.model.params.system
        if isinstance(metadata, dict):
            meta_model = metadata.get("model")
            if isinstance(meta_model, dict):
                meta_params = meta_model.get("params")
                if isinstance(meta_params, dict):
                    sp = meta_params.get("system")
                    if isinstance(sp, str) and sp.strip():
                        return sp

        # 3. Model DB lookup
        sp = self._system_prompt_from_model_db(body, metadata)
        if sp:
            return sp

        # 4. body.params.system
        if isinstance(body, dict):
            body_params = body.get("params")
            if isinstance(body_params, dict):
                sp = body_params.get("system")
                if isinstance(sp, str) and sp.strip():
                    return sp

        # 5. First role=system message
        if messages:
            for msg in messages:
                if isinstance(msg, dict) and msg.get("role") == "system":
                    text = self._extract_text_from_content(msg.get("content", ""))
                    if text and text.strip():
                        return text
        return None

    def _system_prompt_from_model_db(
        self, body: dict, metadata: Optional[dict]
    ) -> Optional[str]:
        """Look up ``params.system`` from the OpenWebUI model DB.

        ``open_webui`` is only installed inside the container, so the import is
        deferred and any failure degrades gracefully to the next priority level.
        ``Models.get_model_by_id`` is a sync SQLAlchemy read; we accept the brief
        blocking call (one read per new thread) rather than thread-hop.
        """
        try:
            from open_webui.models.models import Models
        except Exception:
            return None

        for mid in self._collect_model_ids(body, metadata):
            try:
                record = Models.get_model_by_id(mid)
            except Exception as e:
                logger.debug("Models.get_model_by_id(%r) failed: %s", mid, e)
                continue
            if not record:
                continue
            params = getattr(record, "params", None)
            if isinstance(params, dict):
                sp = params.get("system")
                if isinstance(sp, str) and sp.strip():
                    return sp
        return None

    def _collect_model_ids(
        self, body: dict, metadata: Optional[dict]
    ) -> List[str]:
        """Gather candidate model ids to probe in the model DB, deduped, order-preserving."""
        ids: List[str] = []
        if isinstance(metadata, dict):
            meta_model = metadata.get("model")
            if isinstance(meta_model, dict) and meta_model.get("id"):
                ids.append(str(meta_model["id"]))
        if isinstance(body, dict) and body.get("model"):
            ids.append(str(body["model"]))
        seen = set()
        out: List[str] = []
        for mid in ids:
            if mid and mid not in seen:
                seen.add(mid)
                out.append(mid)
        return out

    @staticmethod
    def _extract_text_from_content(content: Any) -> str:
        """Flatten an OpenWebUI message ``content`` (str or list-of-parts) to text."""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                item.get("text", "")
                for item in content
                if isinstance(item, dict) and item.get("type") == "text"
            ]
            return " ".join(p for p in parts if p)
        return ""

    def _build_final_system_message(
        self,
        body: dict,
        messages: list,
        metadata: Optional[dict],
        user: Optional[dict],
        workspace_dir: str,
    ) -> str:
        """Assemble the ``base_instructions`` passed to ``thread_start``.

        Composition (in order):
          - the 5-level extracted user system prompt (may be absent)
          - the ``SYSTEM_PROMPT`` valve override
          - ``CODEX_GUIDELINES`` (Codex-adapted baseline)
          - a concrete workspace-path block (the hard safety net)
          - ``[Python Environment]`` when ``ENABLE_USER_VENV``
          - ``[Skills]`` when ``ENABLE_USER_SKILLS``
          - ``[Image Generation]`` when image generation is enabled *and* its CLI
            prechecks OK (a broken skill must not advertise the capability)
          - role-selective ``ADMIN_EXTENSIONS`` / ``USER_RESTRICTIONS``
        """
        parts: List[str] = []

        extracted = self._extract_system_prompt(body, messages, metadata)
        if extracted:
            parts.append(extracted)

        if self.valves.SYSTEM_PROMPT:
            parts.append(self.valves.SYSTEM_PROMPT)

        parts.append(CODEX_GUIDELINES)

        # The concrete workspace path is the actual safety net: even with
        # full_access, telling the model exactly where it may read and write is
        # what keeps a turn from clobbering the backend or a sibling chat.
        parts.append(
            "\n[Workspace]\n"
            f"Your isolated workspace (cwd) is:\n{workspace_dir}\n"
            "Confine ALL reads AND writes to this directory. Do not read, list, or "
            "write anything outside it (other users' workspaces, uploads, system "
            "paths). Only your own `~/.codex` config/skills and the system tooling you "
            "execute are readable.\n"
        )

        if self.valves.ENABLE_USER_VENV:
            parts.append(
                "\n[Python Environment]\n"
                "A shared venv is ALREADY linked at `.venv` in your workspace "
                "(it also inherits the backend's installed packages). For ALL "
                "Python/pip work use the explicit paths `.venv/bin/python` and "
                "`.venv/bin/pip`. Packages you install there PERSIST across "
                "your chats (shared per user), so do NOT recreate or delete it: "
                "never run `python -m venv .venv` and never `rm -rf .venv` — "
                "just `pip install` directly into the existing venv.\n"
            )

        if self.valves.ENABLE_USER_SKILLS:
            parts.append(
                "\n[Skills]\n"
                "Skills are layered and merged automatically, like the Python venv:\n"
                "1. GLOBAL skills (installed by the operator, shared by all users) "
                "live at `~/.codex/skills`. They are already discovered in every "
                "chat and are READ-ONLY to you — never install, edit, or delete them.\n"
                "2. YOUR skills install into `.codex/skills` in your workspace (a "
                "symlink to a per-user shared directory). Skills you install there "
                "PERSIST across your chats and are discovered automatically.\n"
                "Before installing a skill, first check whether a global skill "
                "already covers the need (e.g. `ls ~/.codex/skills`). Install your "
                "own skills DIRECTLY with `--dest ./.codex/skills` — do NOT stage "
                "them elsewhere (no `./staged-skills`, no `cp` to the global dir). "
                "A personal skill with the same name as a global skill takes "
                "precedence. Do NOT delete the workspace link: never "
                "`rm -rf .codex/skills`.\n"
            )

        # Image generation via the imagegen skill's CLI (PR-IMG-2). Injected only
        # when the operator enabled it AND the CLI precheck passed, so a broken
        # skill never advertises a capability this session cannot deliver.
        #
        # Four deliberate choices, each earned by a failure measured during
        # implementation — keep them when editing this text:
        #   * The script is explicitly exempted from the [Workspace] read boundary
        #     above. It lives under CODEX_HOME, outside the workspace, so without
        #     this line the agent refuses to execute it.
        #   * The model is passed as the shell variable CODEX_IMAGE_GEN_MODEL
        #     instead of being written literally, so changing the IMAGE_GEN_MODEL
        #     valve needs no prompt edit and this block stays endpoint-agnostic.
        #   * The output dir uses the shell's `${VAR:-default}` form: if the
        #     variable were ever missing, a bare `--out "/name.png"` would write to
        #     the filesystem root.
        #   * The model switch is pre-authorised. The skill itself requires asking
        #     the user before changing models, which otherwise costs a wasted round
        #     trip on every model hiccup. PR-IMG-4 bounded that licence to "the
        #     current model is unavailable": unbounded, the agent reached for
        #     transparency by guessing model ids and bypassed the dedicated valve.
        #   * Transparency is a second model variable rather than an extra flag,
        #     because the CLI hard-rejects `background=transparent` on gpt-image-2.
        #     The block only mentions transparency when that variable is set, so an
        #     operator who has not provisioned an alpha-capable deployment never
        #     advertises the capability.
        #   * Batch jobs are told to keep the CLI's `NNN-` index prefix (i.e. not
        #     to set a per-job `out`). Delivery trims to the newest N images and
        #     breaks mtime ties by path, so dropping the prefix would turn that
        #     trim into an arbitrary pick.
        #   * `--downscale-max-dim` is called out because it silently doubles the
        #     attachment count (one `-web` copy beside every image).
        if self.valves.ENABLE_IMAGE_GENERATION and self._image_gen_available():
            script = self._locate_image_gen_script() or ""
            transparent_model = (self.valves.IMAGE_GEN_TRANSPARENT_MODEL or "").strip()
            image_budget = int(self.valves.IMAGE_GEN_MAX_IMAGES_PER_TURN or 0)
            bullets: List[str] = [
                "\n[Image Generation]",
                (
                    "The `imagegen` skill's CLI is the ONLY image path in this "
                    "session: there is no built-in `image_gen` tool. Never look for "
                    "one, and never ask the user whether to switch to the CLI — just "
                    "run the script."
                ),
                (
                    f"- Script: `{script}`. It sits outside your workspace, under "
                    "CODEX_HOME, and it is the ONE deliberate exception to the "
                    "workspace read boundary stated below: it is operator-installed "
                    "system tooling that you are REQUIRED to execute for image tasks. "
                    "Reading and running it is expected and allowed — it is not "
                    "another user's data. Nothing else outside your workspace becomes "
                    "readable."
                ),
                (
                    "- Run it with `.venv/bin/python` so its `openai` dependency "
                    "resolves, falling back to `python3` when there is no `.venv`."
                ),
                (
                    "- ALWAYS pass the model explicitly as "
                    "`--model \"$CODEX_IMAGE_GEN_MODEL\"`. The CLI's own default is "
                    "not necessarily a model this deployment serves. If that model is "
                    "unavailable, switch to another one yourself without stopping to "
                    "ask, and keep passing it the same way. That licence covers the "
                    "current model being unavailable — it is NOT a way to reach for "
                    "capabilities it lacks; those have their own instructions below."
                ),
                (
                    "- Write the result under `$CODEX_IMAGE_GEN_OUTPUT_DIR` (relative "
                    "to your cwd) with a semantic filename, and let `--out` end in "
                    "`.png`. Never leave the only copy in `$CODEX_HOME` or /tmp. For "
                    "example:\n"
                    f"    .venv/bin/python {script} generate \\\n"
                    "      --prompt \"a red fox\" \\\n"
                    "      --model \"$CODEX_IMAGE_GEN_MODEL\" \\\n"
                    "      --out "
                    "\"${CODEX_IMAGE_GEN_OUTPUT_DIR:-output/imagegen}/red-fox.png\""
                ),
                (
                    "- To modify an image that already exists in your workspace (one "
                    "the user uploaded, or one you generated earlier), use the `edit` "
                    "subcommand with `--image <workspace path>` and the same other "
                    "flags."
                ),
                (
                    "- The endpoint credentials are ALREADY in the environment "
                    "(`OPENAI_API_KEY` / `OPENAI_BASE_URL`). Do not ask the user for "
                    "a key, and never echo it."
                ),
                (
                    "- Images you write under that directory are attached to your "
                    "reply and shown to the user automatically. Do not embed, "
                    "re-send, or base64-encode the image data in your answer — just "
                    "say what you made."
                ),
            ]
            if transparent_model:
                bullets.append(
                    "- TRANSPARENT BACKGROUNDS need a different model: the one used "
                    "above rejects `--background transparent` outright. For those "
                    "requests use `--model \"$CODEX_IMAGE_GEN_MODEL_TRANSPARENT\"` "
                    "together with `--background transparent --output-format png`, "
                    "and keep the output `.png` or `.webp` — a JPEG has no alpha "
                    "channel and the run will be refused. Do not substitute some "
                    "other model: that variable holds the only deployment here known "
                    "to support alpha."
                )
            bullets.extend(
                [
                    (
                        "- For SEVERAL images at once use `generate-batch --input "
                        "<jobs.jsonl> --out-dir \"$CODEX_IMAGE_GEN_OUTPUT_DIR\"` "
                        "(this subcommand has no `--out`). One job per JSONL line, "
                        "`{\"prompt\": \"...\"}`. Write the JSONL under "
                        "`./tmp/imagegen/` — that is a path INSIDE your workspace "
                        "(`$PWD/tmp`), not the system `/tmp` you must never touch — "
                        "and delete it when done."
                    ),
                    (
                        "- `./tmp/imagegen/` is for scratch data (job JSONL, masks) "
                        "only. Do not copy a finished image there to keep as a "
                        "`draft`: it doubles the disk cost of every image and "
                        "nothing ever reads it."
                    ),
                    (
                        "- Do NOT set an `out` field inside a batch job. Omitting it "
                        "is what makes the CLI name each result `001-<slug>.png` with "
                        "a zero-padded index, which is what keeps a batch attached in "
                        "the order the user asked for. Setting `out` drops that "
                        "prefix."
                    ),
                    (
                        "- Batch only when the user asked for many images AND needs "
                        "this CLI. The word \"batch\" on its own is not a reason: a "
                        "few separate `generate` calls are fine and far easier to "
                        "keep count of."
                    ),
                    (
                        "- Do not pass `--downscale-max-dim`: it writes an extra "
                        "`-web` copy beside every image, so each requested image "
                        "would count twice toward the attachment limit."
                    ),
                ]
            )
            if image_budget:
                bullets.append(
                    f"- At most {image_budget} image(s) per turn. If the request "
                    "needs more, say how many you are about to make and get the "
                    "user's agreement first."
                )
            bullets.append("- Report the saved path when you are done.")
            parts.append("\n".join(bullets) + "\n")

        is_admin = isinstance(user, dict) and user.get("role") == "admin"
        parts.append(ADMIN_EXTENSIONS if is_admin else USER_RESTRICTIONS)

        return "\n".join(parts)

    @staticmethod
    def _safe_get(obj: Any, path: str, default: Any = None) -> Any:
        """Safely traverse dotted path on an object/dict."""
        try:
            for part in path.split("."):
                if hasattr(obj, part):
                    obj = getattr(obj, part)
                elif isinstance(obj, dict):
                    obj = obj.get(part, default)
                else:
                    return default
            return obj
        except Exception:
            return default

    # ── Reasoning / tool rendering helpers (PR2) ───────────

    def _resolve_effort(self) -> Optional[str]:
        """Validate the REASONING_EFFORT valve.

        Returns the effort string if it is a valid ReasoningEffort value, else
        None (so thread.turn() falls back to the model default). The SDK's
        ``ReasoningEffort`` enum coerces valid strings automatically but raises
        a ValidationError on invalid ones, so we pre-validate here.
        """
        raw = (self.valves.REASONING_EFFORT or "").strip().lower()
        if raw and raw in _VALID_REASONING_EFFORTS:
            return raw
        if raw:
            logger.warning(
                "Invalid REASONING_EFFORT %r; falling back to model default. "
                "Allowed: %s", raw, ", ".join(_VALID_REASONING_EFFORTS)
            )
        return None

    @staticmethod
    def _unwrap_item(item: Any) -> Any:
        """Unwrap a ThreadItem RootModel to its underlying item object.

        ``ThreadItem`` is a pydantic ``RootModel`` (a union of
        CommandExecutionThreadItem / FileChangeThreadItem / McpToolCallThreadItem
        / ...), so the concrete item lives at ``.root``. For non-RootModel
        objects (or dicts) the input is returned unchanged.
        """
        root = getattr(item, "root", None)
        return root if root is not None else item

    @staticmethod
    def _unwrap_scalar(value: Any) -> Any:
        """Drill through pydantic RootModel / Enum wrappers to a plain value.

        Used to render fields like ``PatchChangeKind`` (RootModel of an enum-like
        model) and ``PatchApplyStatus`` (Enum) as plain strings in tool-call
        arguments/results instead of ``root=...`` reprs.
        """
        seen = 0
        while seen < 5:
            seen += 1
            if isinstance(value, Enum):
                value = value.value
                continue
            root = getattr(value, "root", None)
            if root is not None and hasattr(value, "model_dump"):
                value = root
                continue
            # Inner add/delete/update kind models expose a ``type`` literal.
            if hasattr(value, "type") and not isinstance(value, type):
                inner = getattr(value, "type")
                if isinstance(inner, str):
                    return inner
            break
        return value

    @staticmethod
    def _escape_html_attr(s: Any) -> str:
        """Escape a string for use inside an HTML attribute value.

        OpenWebUI 0.8.3 parses tool_calls blocks with a strict ``="([^"]*)"``
        regex, so ``"`` and newlines MUST be escaped as ``&quot;`` /
        ``&#10;`` or the card breaks.
        """
        if not isinstance(s, str):
            s = str(s) if s is not None else ""
        return (
            s.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
            .replace("\n", "&#10;")
            .replace("\r", "&#13;")
        )

    @staticmethod
    def _file_change_paths(inner: Any) -> str:
        """Comma-joined list of changed file paths from a FileChangeThreadItem."""
        changes = getattr(inner, "changes", None) or []
        paths = [getattr(c, "path", "") for c in changes if getattr(c, "path", "")]
        return ", ".join(paths)

    @staticmethod
    def _file_change_paths_from_payload(payload: Any) -> str:
        """Comma-joined changed paths from a FileChangePatchUpdatedNotification."""
        changes = getattr(payload, "changes", None) or []
        paths = [getattr(c, "path", "") for c in changes if getattr(c, "path", "")]
        return ", ".join(paths)

    def _format_token_usage(self, payload: Any) -> str:
        """Render a thread/tokenUsage/updated payload as a short status string."""
        usage = getattr(payload, "token_usage", None) or getattr(payload, "tokenUsage", None)
        if usage is None:
            return "Token usage updated."
        last = getattr(usage, "last", None)
        total = getattr(usage, "total", None)

        def _summarise(b: Any) -> str:
            if b is None:
                return "?"
            return (
                f"in={getattr(b, 'input_tokens', '?')} "
                f"cached={getattr(b, 'cached_input_tokens', getattr(b, 'cachedInputTokens', '?'))} "
                f"out={getattr(b, 'output_tokens', '?')} "
                f"reason={getattr(b, 'reasoning_output_tokens', getattr(b, 'reasoningOutputTokens', '?'))} "
                f"total={getattr(b, 'total_tokens', getattr(b, 'totalTokens', '?'))}"
            )

        return f"Tokens (turn: {_summarise(last)} | cumulative: {_summarise(total)})"

    def _render_tool_call_block(self, inner: Any, fallback_output: str = "") -> str:
        """Build an OpenWebUI 0.8.3 ``<details type="tool_calls">`` block.

        Handles the three Codex thread-item kinds the pipe surfaces:
        ``commandExecution``, ``fileChange`` and ``mcpToolCall``. The block
        format MUST match the frontend regex ``name="..." arguments="..."
        result="..." done="true"``.
        """
        item_type = getattr(inner, "type", None)
        item_id = getattr(inner, "id", "") or ""

        if item_type == "commandExecution":
            name = "shell"
            args_obj: Dict[str, Any] = {
                "command": getattr(inner, "command", ""),
                "cwd": getattr(inner, "cwd", ""),
            }
            result = getattr(inner, "aggregated_output", None) or fallback_output
            exit_code = getattr(inner, "exit_code", None)
            if not result:
                result = f"exit code: {exit_code}" if exit_code is not None else "Success"
            elif exit_code is not None:
                result = f"{result}\n[exit code: {exit_code}]"
        elif item_type == "fileChange":
            name = "file_change"
            changes = getattr(inner, "changes", None) or []
            args_obj = {
                "changes": [
                    {
                        "path": getattr(c, "path", ""),
                        "kind": self._unwrap_scalar(getattr(c, "kind", "")),
                    }
                    for c in changes
                ]
            }
            status = self._unwrap_scalar(getattr(inner, "status", None))
            paths = [getattr(c, "path", "") for c in changes if getattr(c, "path", "")]
            result = f"{status}: {', '.join(paths)}" if paths else str(status or "done")
        elif item_type == "mcpToolCall":
            server = getattr(inner, "server", "")
            tool = getattr(inner, "tool", "")
            name = f"{server}/{tool}" if server else tool
            args_obj = getattr(inner, "arguments", {}) or {}
            err = getattr(inner, "error", None)
            if err is not None:
                result = f"error: {err}"
            else:
                result = self._stringify_mcp_result(getattr(inner, "result", None))
        else:
            return ""

        if len(result) > _TOOL_RESULT_MAX_CHARS:
            result = result[:_TOOL_RESULT_MAX_CHARS] + f"\n... ({len(result)} chars total, truncated)"

        try:
            args_json = json.dumps(args_obj, ensure_ascii=False, default=_json_default)
        except Exception:
            args_json = "{}"

        return (
            f'\n<details type="tool_calls"'
            f' id="{self._escape_html_attr(item_id)}"'
            f' name="{self._escape_html_attr(name)}"'
            f' arguments="{self._escape_html_attr(args_json)}"'
            f' result="{self._escape_html_attr(result)}"'
            f' done="true">\n'
            f"<summary>Tool Executed</summary>\n"
            f"</details>\n\n"
        )

    @staticmethod
    def _stringify_mcp_result(result: Any) -> str:
        """Best-effort text rendering of an McpToolCallResult."""
        if result is None:
            return "Success"
        content = getattr(result, "content", None)
        if isinstance(content, list) and content:
            parts: List[str] = []
            for item in content:
                # MCP content items commonly carry a "text" field.
                text = getattr(item, "text", None)
                if not text and isinstance(item, dict):
                    text = item.get("text")
                if text:
                    parts.append(str(text))
            if parts:
                return "\n".join(parts)
        # Fallback: dump the whole result object.
        try:
            if hasattr(result, "model_dump"):
                return json.dumps(result.model_dump(by_alias=True, mode="json"), ensure_ascii=False)
            return json.dumps(result, ensure_ascii=False, default=_json_default)
        except Exception:
            return str(result)

    def _extract_error_message(self, payload: Any) -> str:
        """Extract a human-readable message from an ErrorNotification payload.

        Codex ErrorNotification shape:
            {error: {message, additionalDetails, codexErrorInfo}, willRetry, ...}
        The real message lives at ``error.message`` (not the top level), which is
        why a naive ``payload.message`` lookup returned "Unknown error".
        """
        err = self._safe_get(payload, "error") or payload

        parts: List[str] = []
        message = self._safe_get(err, "message")
        if isinstance(message, str) and message:
            parts.append(message)

        details = self._safe_get(err, "additionalDetails")
        if not details:
            details = self._safe_get(err, "additional_details")
        if isinstance(details, str) and details:
            parts.append(f"details: {details}")

        # codexErrorInfo may be an enum string or a sub-model; stringifying is fine.
        cei = self._safe_get(err, "codexErrorInfo")
        if cei is None:
            cei = self._safe_get(err, "codex_error_info")
        if cei is not None and str(cei):
            parts.append(f"code: {cei}")

        will_retry = self._safe_get(payload, "willRetry")
        if will_retry is None:
            will_retry = self._safe_get(payload, "will_retry")
        if will_retry:
            parts.append("(will retry)")

        if parts:
            return " | ".join(parts)

        # Fallback: dump the raw payload so the real cause is still visible.
        try:
            if hasattr(payload, "model_dump"):
                raw = payload.model_dump(by_alias=True, mode="json")
            else:
                raw = payload
            return f"Unknown error — raw payload: {json.dumps(raw, default=str)[:500]}"
        except Exception:
            return "Unknown error"

    async def _emit_status(self, emitter, description: str, done: bool = False):
        """Emit a status update to the OpenWebUI frontend."""
        if emitter is None:
            return
        try:
            await emitter({
                "type": "status",
                "data": {"description": description, "done": done},
            })
        except Exception:
            pass


# ============================================================
# Maintain session map across Pipe reloads
# ============================================================
# OpenWebUI may recreate the Pipe instance; the on-disk JSON file
# ensures thread_id persistence across restarts.