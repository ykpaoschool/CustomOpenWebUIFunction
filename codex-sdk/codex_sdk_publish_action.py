"""
title: Codex SDK File Download
author: openai/codex community
author_url: https://github.com/openai/codex
openwebui_id: codex-sdk-publish-action
description: Scan the codex-sdk per-chat workspace and publish its artifact
    files as downloadable / HTML-previewable links via lightweight Files DB
    registration (no file copy). Manually triggered from the assistant message
    toolbar. Pipe (openai_codex_sdk.py) is not modified.
version: 0.2.1
requirements:
"""

import asyncio
import fnmatch
import logging
import mimetypes
import os
import re
import time
import uuid
from typing import Any, Iterator, List, Optional, Tuple

from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

# Module-level action metadata. OpenWebUI reads `module.actions` to render the
# toolbar buttons; `__id__` injected into action() is the sub-action id
# ("publish_all"). MVP ships a single button; a `publish_recent` button can be
# added later by extending this list and branching on __id__.
actions = [
    {
        "id": "publish_all",
        "name": "下载 workspace 文件",
        "icon_url": (
            "data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' "
            "viewBox='0 0 24 24' fill='none' stroke='currentColor' stroke-width='2' "
            "stroke-linecap='round' stroke-linejoin='round'>"
            "<path d='M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4'/>"
            "<polyline points='7 10 12 15 17 10'/>"
            "<line x1='12' y1='15' x2='12' y2='3'/>"
            "</svg>"
        ),
    }
]


class Action:
    """Manually-triggered Action that publishes codex-sdk workspace artifacts.

    PR2.2 (this file): lightweight Files DB registration — each discovered
    workspace file is registered as a Files DB row whose ``path`` points
    directly at the workspace file (no copy, no RAG), yielding a
    ``/api/v1/files/{id}/content`` download link (HTML gets a ``/html``
    preview, PDF gets ``?download=1``). Dedup via uuid5 so repeated clicks
    don't create duplicate rows. The Pipe (openai_codex_sdk.py) is untouched.
    """

    def __init__(self):
        self.valves = self.Valves()

    class Valves(BaseModel):
        # ── Workspace ──
        WORKSPACE_BASE_DIR: str = Field(
            default="/app/backend/data/codex",
            description="Base directory for per-chat isolated workspaces. Must "
            "match the codex-sdk Pipe's WORKSPACE_BASE_DIR. Each chat lives "
            "under <BASE>/<user_id>/<chat_id>/. Falls back to "
            "os.getcwd()/codex_workspace if /app/backend/data is absent.",
        )
        # ── Filtering ──
        IGNORE_PATTERNS: str = Field(
            default=".git,__pycache__,*.pyc,node_modules,.venv,imagegen,tmp",
            description="Comma-separated glob patterns to ignore. Matched "
            "against each path component (directory and file basenames). "
            "'imagegen' and 'tmp' keep the Pipe's generated images and its "
            "imagegen CLI intermediates (tmp/imagegen/*.jsonl) out of the "
            "publish list: those already reach the user inline via the chat, so "
            "listing them again is just noise. Note this valve is per-component, "
            "not a path — it cannot express 'output/imagegen' exactly, and "
            "changing the default does not update an already-saved value.",
        )
        MAX_FILE_SIZE_MB: int = Field(
            default=50,
            description="Per-file size ceiling in MB; larger files are skipped "
            "with a note (lightweight registration has no upload cost, but "
            "giant-file links make for a poor download experience).",
        )
        RECENT_WINDOW_MIN: int = Field(
            default=0,
            description="When > 0, only register files modified within the "
            "last N minutes. 0 = register all files.",
        )

    # ── Workspace location (mirrors openai_codex_sdk.py _get_workspace_dir) ──

    def _workspace_base(self) -> str:
        """Resolve the workspace base dir.

        Inside the OpenWebUI container (/app/backend/data exists) the configured
        WORKSPACE_BASE_DIR is used; otherwise fall back to cwd/codex_workspace
        for local development. Mirrors the Pipe so both resolve the same paths.
        """
        configured = (self.valves.WORKSPACE_BASE_DIR or "").strip()
        if configured and os.path.exists("/app/backend/data"):
            return configured
        return os.path.join(os.getcwd(), "codex_workspace")

    def _get_workspace_dir(
        self, user_id: Optional[str], chat_id: Optional[str]
    ) -> str:
        """Compute the per-chat workspace path WITHOUT creating it.

        Unlike the Pipe's namesake, this does not makedirs: a missing workspace
        is a legitimate "nothing to publish" state we want to surface, not
        silently create.
        """
        cwd = self._workspace_base()
        if user_id:
            # Sanitize to prevent path traversal (same regex as the Pipe).
            cwd = os.path.join(cwd, re.sub(r"[^a-zA-Z0-9_-]", "_", str(user_id)))
        if chat_id:
            cwd = os.path.join(cwd, re.sub(r"[^a-zA-Z0-9_-]", "_", str(chat_id)))
        return cwd

    # ── File discovery ──────────────────────────────────────

    def _ignore_globs(self) -> List[str]:
        return [
            p.strip()
            for p in (self.valves.IGNORE_PATTERNS or "").split(",")
            if p.strip()
        ]

    @staticmethod
    def _matches_any(name: str, patterns: List[str]) -> bool:
        return any(fnmatch.fnmatch(name, pat) for pat in patterns)

    def _iter_workspace_files(
        self,
        workspace_dir: str,
        oversize_sink: Optional[List[Tuple[str, int]]] = None,
    ) -> Iterator[Tuple[str, str, int, float]]:
        """Yield (relative_path, abs_path, size_bytes, mtime) for publishable files.

        Applies ignore-pattern, size, and recent-window filtering. Directories
        matching an ignore pattern are pruned in place so their subtrees are
        never descended into. Files excluded solely by the size cap are appended
        to `oversize_sink` (as (rel_path, size)) when provided, so the caller
        can report them without a second walk.
        """
        patterns = self._ignore_globs()
        max_bytes = self.valves.MAX_FILE_SIZE_MB * 1024 * 1024
        window = self.valves.RECENT_WINDOW_MIN
        cutoff = (time.time() - window * 60) if window > 0 else None

        for root, dirs, files in os.walk(workspace_dir):
            # Prune ignored directories in place.
            dirs[:] = [d for d in dirs if not self._matches_any(d, patterns)]
            for fname in files:
                if self._matches_any(fname, patterns):
                    continue
                abs_path = os.path.join(root, fname)
                try:
                    if not os.path.isfile(abs_path):
                        continue
                    st = os.stat(abs_path)
                except OSError as e:
                    logger.warning("stat failed for %s: %s", abs_path, e)
                    continue
                rel_path = os.path.relpath(abs_path, workspace_dir)
                if st.st_size > max_bytes:
                    if oversize_sink is not None:
                        oversize_sink.append((rel_path, st.st_size))
                    continue
                if cutoff is not None and st.st_mtime < cutoff:
                    continue
                yield rel_path, abs_path, st.st_size, st.st_mtime

    # ── Helpers ─────────────────────────────────────────────

    @staticmethod
    def _format_size(size_bytes: int) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if size_bytes < 1024 or unit == "GB":
                return f"{size_bytes:.1f} {unit}" if unit != "B" else f"{size_bytes} B"
            size_bytes /= 1024
        return f"{size_bytes:.1f} GB"

    # ── Output rendering ────────────────────────────────────
    #
    # OpenWebUI Action return contract (verified against main):
    #   - Returning ``{"content": markdown}`` does NOT render — the frontend
    #     ``chatActionHandler`` only honours ``res.messages`` (which can only
    #     overwrite existing messages, not append), and ``process_tool_result``
    #     only builds embeds from an ``HTMLResponse`` with
    #     ``Content-Disposition: inline``.
    #   - So every output path returns such an HTMLResponse. The backend turns
    #     it into an ``embeds`` socket event; the frontend renders the HTML via
    #     ``FullHeightIframe`` (auto-detected as non-URL → srcdoc in a sandboxed
    #     iframe with scripts/forms/popups/downloads allowed).
    #   - ``fastapi`` is available in-container; the import is deferred so the
    #     module stays importable in environments without it.

    @staticmethod
    def _esc(s: Any) -> str:
        """Escape a value for safe insertion into HTML text/attribute context."""
        if not isinstance(s, str):
            s = str(s) if s is not None else ""
        return (
            s.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    @staticmethod
    def _html_document(body_inner: str) -> str:
        """Wrap inner HTML in a minimal styled document for iframe srcdoc.

        The embed renders inside a sandboxed iframe via srcdoc. We force a
        light theme (explicit white background + ``color-scheme:light``) so the
        card stays readable when OpenWebUI runs in dark mode — without a set
        background the iframe is transparent and dark text lands on the dark
        page behind it. The whole card is designed light, so mirroring it in
        dark would mean duplicating every colour; forcing light is simpler.
        """
        return (
            "<!DOCTYPE html><html><head><meta charset='utf-8'>"
            "<style>"
            ":root{color-scheme:light;}"
            "html,body{background:#ffffff;}"
            "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',"
            "Roboto,Helvetica,Arial,sans-serif;font-size:13px;color:#111827;"
            "margin:12px;line-height:1.5;}"
            "a{color:#1d4ed8;}"
            "h3{margin:0 0 8px;font-size:14px;}"
            ".muted{color:#6b7280;font-size:12px;word-break:break-all;}"
            "table{width:100%;border-collapse:collapse;margin-top:6px;}"
            "th,td{text-align:left;padding:4px 8px;border-bottom:1px solid #e5e7eb;"
            "vertical-align:top;word-break:break-all;}"
            "th{font-weight:600;color:#374151;background:#f9fafb;}"
            ".pill{display:inline-block;padding:2px 8px;border-radius:9999px;"
            "background:#eef2ff;color:#3730a3;font-size:11px;margin-bottom:8px;}"
            ".note{margin-top:8px;color:#6b7280;font-size:12px;}"
            "</style></head><body>" + body_inner + "</body></html>"
        )

    def _embed(self, body_inner: str):
        """Return an inline-HTMLResponse embed (renders under the message)."""
        try:
            from fastapi.responses import HTMLResponse
        except Exception as e:
            logger.warning("HTMLResponse unavailable; returning plain dict: %s", e)
            return {"content": body_inner}
        return HTMLResponse(
            content=self._html_document(body_inner),
            headers={"Content-Disposition": "inline"},
        )


    @staticmethod
    def _extract_ids(body: dict, __user__: Optional[dict]) -> Tuple[str, str]:
        """Return (chat_id, user_id).

        Per OpenWebUI's chat_action (backend/open_webui/utils/actions.py), the
        Action receives `body = form_data` with `chat_id` at the root
        (form_data['chat_id']); __metadata__ is NOT injected for actions (only
        for pipes). body['metadata']['chat_id'] is kept as a defensive
        fallback.
        """
        chat_id = ""
        if isinstance(body, dict):
            chat_id = body.get("chat_id", "") or ""
            if not chat_id:
                meta = body.get("metadata", {})
                if isinstance(meta, dict):
                    chat_id = meta.get("chat_id", "") or ""
        user_id = ""
        if isinstance(__user__, dict):
            user_id = __user__.get("id", "") or ""
        return chat_id, user_id

    # ── Lightweight registration (PR2.2) ────────────────────
    #
    # A Files DB row is inserted whose `path` is the workspace file's absolute
    # path — no `Storage.upload_file`, no second copy, no RAG indexing. The
    # download endpoint (`/api/v1/files/{id}/content`) calls
    # `LocalStorageProvider.get_file`, which returns `file.path` verbatim
    # without checking it lives under UPLOAD_DIR, so the workspace file is
    # served as-is. This ONLY works for local storage; S3/GCS/Azure would try
    # to fetch the path from the cloud and 404. `_check_storage_local` guards
    # that up front.
    #
    # `open_webui` imports are deferred: the module must stay importable in
    # environments without it (e.g. local syntax checks), and only the
    # container runtime actually has the package.
    #
    # The generated URLs carry a `?v=<mtime>-<size>` cache-buster, which is
    # load-bearing rather than cosmetic. The link is a pure function of the
    # row's id (uuid5 over user:workspace:rel_path), so it does NOT change when
    # the agent rewrites the file — but OpenWebUI's `/api/v1/files/{id}/content`
    # streams the row's path from disk with no `Cache-Control` header. An
    # unchanged URL therefore lets the browser (or an intermediary proxy) replay
    # the previously downloaded body from its own cache without revalidating,
    # via heuristic freshness (~10% of the file's age since Last-Modified).
    # Observed live: the embed's size column showed the new size while the
    # downloaded bytes were the pre-edit ones. Folding mtime+size into the query
    # makes every rewrite a distinct URL, so there is nothing stale to replay.
    # Caveat: embeds already rendered into the chat history keep the old `?v=`,
    # but a given `?v=` is only ever fetched against one file state, so the
    # worst case is a re-download of the same stale URL within that browser's
    # freshness window — clicking the Action again always yields the new URL.

    @staticmethod
    def _storage_provider() -> str:
        """Read OpenWebUI's configured storage provider ("" or "local" = local)."""
        try:
            from open_webui import config as owui_config

            return str(getattr(owui_config, "STORAGE_PROVIDER", "") or "")
        except Exception as e:
            logger.warning("Could not read STORAGE_PROVIDER, assuming local: %s", e)
            return ""

    def _check_storage_local(self) -> bool:
        """True iff the deployment uses local file storage.

        Non-local providers (s3/gcs/azure) cannot serve a workspace path
        verbatim, so lightweight registration would silently 404 — refuse
        up front instead.
        """
        return self._storage_provider() in ("", "local")

    @staticmethod
    async def _call_files(func, *args):
        """Invoke a ``Files`` method that may be sync OR async.

        Current OpenWebUI (async-session migration) makes ``get_file_by_id``
        and ``insert_new_file`` ``async def``; older releases are sync. Calling
        an ``async def`` via ``asyncio.to_thread`` would return an un-awaited
        coroutine (always truthy) — which silently skips the insert and yields
        a link to a non-existent DB row (404 on click). Detect the coroutine
        and await it; run sync calls in a thread so they don't block the loop.
        """
        result = func(*args)
        if asyncio.iscoroutine(result):
            return await result
        return result

    @staticmethod
    def _resolve_base_url(__request__) -> str:
        """Best-effort absolute base URL for link construction.

        Prefers ``__request__.base_url`` (e.g. ``http://host:8080/``); falls
        back to parsing ``__request__.url``; finally "" (relative links, which
        the OpenWebUI frontend resolves same-origin).
        """
        if not __request__:
            return ""
        if hasattr(__request__, "base_url"):
            return str(__request__.base_url).rstrip("/")
        if hasattr(__request__, "url"):
            try:
                from urllib.parse import urlparse

                parsed = urlparse(str(__request__.url))
                if parsed.scheme and parsed.netloc:
                    return f"{parsed.scheme}://{parsed.netloc}"
            except Exception:
                pass
        return ""

    @staticmethod
    def _strings(user_lang: str) -> dict:
        """Bilingual (zh / en) UI strings, selected by user language."""
        zh = (user_lang or "").lower().startswith("zh")
        if zh:
            return {
                "title": "Codex File Download",
                "published": "✅ 已发布 {count} 个文件",
                "reused": "（链接已存在，复用）",
                "download": "Download",
                "preview": "Preview",
                "error": "注册失败",
                "no_context": "缺少 chat_id 或 user_id，无法扫描 workspace。",
                "no_workspace": "ℹ️ 该会话的 workspace 尚不存在",
                "storage_err_title": "⚠️ 仅支持本地存储",
                "storage_err_body": (
                    "本 Action 通过轻量注册（不复制文件）生成下载链接，仅当 "
                    "OpenWebUI 使用本地存储时生效。当前存储后端为 "
                    "「{provider}」，请改用 local 存储或联系管理员。"
                ),
                "no_files": "ℹ️ 无可发布文件",
                "no_files_hint": "先用 codex-sdk Pipe 让 Agent 创建/修改文件，再来下载。",
                "partial": "其中 {n} 个文件注册失败，已跳过。",
                "col_file": "文件",
                "col_size": "大小",
                "col_link": "链接",
                "oversize_note": "{n} 个文件超过 {mb} MB，已跳过：",
            }
        return {
            "title": "Codex file download",
            "published": "✅ Published {count} file(s)",
            "reused": "(link already exists, reused)",
            "download": "Download",
            "preview": "Preview",
            "error": "register failed",
            "no_context": "Missing chat_id or user_id; cannot scan workspace.",
            "no_workspace": "ℹ️ Workspace for this chat does not exist yet",
            "storage_err_title": "⚠️ Local storage only",
            "storage_err_body": (
                "This Action publishes links via lightweight Files DB "
                "registration (no file copy), which only works when OpenWebUI "
                "uses local storage. Current storage backend is "
                "“{provider}”; switch to local storage or contact your admin."
            ),
            "no_files": "ℹ️ No publishable files",
            "no_files_hint": "Have the codex-sdk Pipe agent create/modify files first.",
            "partial": "{n} file(s) failed to register and were skipped.",
            "col_file": "File",
            "col_size": "Size",
            "col_link": "Link",
            "oversize_note": "{n} file(s) over {mb} MB (skipped):",
        }

    @staticmethod
    def _content_version(mtime: float, size_bytes: int) -> str:
        """Opaque token that changes whenever the file's bytes do.

        mtime (milliseconds) + size — the same two fields the Pipe's image
        snapshot diffs on, since either one moving is enough to mean "rewritten"
        (some filesystems only give whole-second mtime resolution, and a
        same-second rewrite can repeat the size).
        """
        return f"{int(mtime * 1000)}-{size_bytes}"

    @staticmethod
    def _with_version(url: str, version: str) -> str:
        """Append the cache-buster, preserving any query already on the URL."""
        return f"{url}{'&' if '?' in url else '?'}v={version}"

    async def _register_file(
        self,
        workspace_dir: str,
        rel_path: str,
        abs_path: str,
        size_bytes: int,
        mtime: float,
        user_id: str,
        base_url: str,
    ) -> dict:
        """Register one workspace file as a downloadable Files DB row.

        Returns a result dict:
          status: "reused" | "registered" | "error"
          basename, download_url, view_url (optional), is_html, is_pdf, error
        Dedup via uuid5 over ``user_id:workspace_dir:rel_path`` so repeated
        clicks reuse the existing row/link. DB calls go through ``_call_files``
        which awaits async OpenWebUI methods and threads sync ones.

        ``mtime``/``size_bytes`` only feed the cache-buster on the URLs (see the
        note in the "Lightweight registration" section above); the row itself is
        never rewritten on reuse.
        """
        basename = os.path.basename(abs_path)
        lower = basename.lower()
        is_html = lower.endswith((".html", ".htm"))
        is_pdf = lower.endswith(".pdf")

        try:
            from open_webui.models.files import FileForm, Files
        except Exception as e:
            return {
                "status": "error",
                "basename": basename,
                "is_html": is_html,
                "is_pdf": is_pdf,
                "error": f"open_webui 不可导入: {e}",
            }

        # Deterministic id; rel_path (not basename) keeps subdir collisions
        # distinct. Falls back to uuid4 if uuid5 ever throws.
        try:
            file_key = f"{user_id}:{workspace_dir}:{rel_path}"
            file_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, file_key))
        except Exception:
            file_id = str(uuid.uuid4())

        # Dedup: an existing row for this id is reused as-is (link still
        # points at the workspace file, content follows whatever Codex wrote).
        existing = await self._call_files(Files.get_file_by_id, file_id)
        if not existing:
            content_type = mimetypes.guess_type(basename)[0] or "application/octet-stream"
            file_form = FileForm(
                id=file_id,
                filename=basename,
                path=abs_path,
                data={"status": "completed", "skip_rag": True},
                meta={
                    "name": basename,
                    "content_type": content_type,
                    "size": size_bytes,
                    "source": "codex_workspace_download",
                    "skip_rag": True,
                },
            )
            try:
                await self._call_files(Files.insert_new_file, user_id, file_form)
            except Exception as e:
                logger.error("insert_new_file failed for %s: %s", abs_path, e)
                return {
                    "status": "error",
                    "basename": basename,
                    "is_html": is_html,
                    "is_pdf": is_pdf,
                    "error": str(e),
                }

        # Build URLs. The raw_id split is defensive: file_id has no '/', but
        # the split keeps this safe if that ever changes.
        raw_id = str(file_id).split("/")[-1]
        rel_download = f"/api/v1/files/{raw_id}/content"
        download_url = f"{base_url}{rel_download}" if base_url else rel_download

        view_url = None
        if is_html:
            view_url = f"{download_url}/html"
        elif is_pdf:
            view_url = download_url
            sep = "&" if "?" in download_url else "?"
            download_url = f"{download_url}{sep}download=1"

        # Applied last, so the `/html` suffix and the PDF flag land on the path
        # before the cache-buster goes onto the query.
        version = self._content_version(mtime, size_bytes)
        download_url = self._with_version(download_url, version)
        if view_url:
            view_url = self._with_version(view_url, version)

        return {
            "status": "reused" if existing else "registered",
            "basename": basename,
            "rel_path": rel_path,
            "size": size_bytes,
            "download_url": download_url,
            "view_url": view_url,
            "is_html": is_html,
            "is_pdf": is_pdf,
            "error": None,
        }

    # ── Entry point ─────────────────────────────────────────

    async def action(
        self,
        body: dict,
        __user__=None,
        __model__=None,
        __id__=None,
        __event_emitter__=None,
        __event_call__=None,
        __request__=None,
    ) -> dict:
        """Publish this chat's workspace artifacts as download/preview links.

        Registers each discovered file as a lightweight Files DB row (no copy,
        no RAG), then returns an inline-HTML embed of localized links. Output
        is an ``HTMLResponse`` with ``Content-Disposition: inline`` so OpenWebUI
        renders it as an embed under the assistant message (returning
        ``{"content": ...}`` would be silently dropped by the frontend).
        """
        chat_id, user_id = self._extract_ids(body, __user__)
        user_lang = (__user__ or {}).get("language", "") if isinstance(__user__, dict) else ""
        s = self._strings(user_lang)

        if not chat_id or not user_id:
            return self._embed(
                f"<span class='pill'>{self._esc(s['title'])}</span>"
                "<h3>⚠️ 无法定位会话上下文</h3>"
                f"<p class='muted'>{self._esc(s['no_context'])}</p>"
            )

        # Refuse non-local storage up front: lightweight registration points
        # the DB row at a workspace path, which only local storage can serve.
        if not self._check_storage_local():
            provider = self._storage_provider() or "(empty)"
            return self._embed(
                f"<span class='pill'>{self._esc(s['title'])}</span>"
                f"<h3>{self._esc(s['storage_err_title'])}</h3>"
                f"<p class='muted'>{self._esc(s['storage_err_body'].format(provider=provider))}</p>"
            )

        workspace_dir = self._get_workspace_dir(user_id, chat_id)

        if not os.path.isdir(workspace_dir):
            return self._embed(
                f"<span class='pill'>{self._esc(s['title'])}</span>"
                f"<h3>{self._esc(s['no_workspace'])}</h3>"
                f"<p class='muted'>{self._esc(workspace_dir)}</p>"
                f"<p class='note'>{self._esc(s['no_files_hint'])}</p>"
            )

        # Collect publishable files in a single walk; oversized files land in
        # skipped_large via the oversize_sink hook (no second walk).
        skipped_large: List[Tuple[str, int]] = []
        found: List[Tuple[str, str, int, float]] = list(
            self._iter_workspace_files(workspace_dir, oversize_sink=skipped_large)
        )

        if not found:
            rows = f"<p class='muted'>{self._esc(s['no_files'])}</p>"
            if skipped_large:
                items = "".join(
                    f"<tr><td><code>{self._esc(rel)}</code></td>"
                    f"<td>{self._esc(self._format_size(size))}</td></tr>"
                    for rel, size in skipped_large[:10]
                )
                more = (
                    f"<tr><td colspan='2' class='muted'>…+{len(skipped_large) - 10}</td></tr>"
                    if len(skipped_large) > 10
                    else ""
                )
                rows += (
                    f"<p class='note'>{self._esc(s['oversize_note'].format(n=len(skipped_large), mb=self.valves.MAX_FILE_SIZE_MB))}</p>"
                    f"<table><thead><tr><th>{self._esc(s['col_file'])}</th>"
                    f"<th>{self._esc(s['col_size'])}</th></tr></thead>"
                    f"<tbody>{items}{more}</tbody></table>"
                )
            return self._embed(
                f"<span class='pill'>{self._esc(s['title'])}</span>"
                f"<h3>ℹ️ {self._esc(s['no_files'])}</h3>" + rows
            )

        # Register each file independently: a failure on one (DB exception,
        # open_webui hiccup) is logged and surfaced inline but does NOT abort
        # the rest.
        base_url = self._resolve_base_url(__request__)
        results: List[dict] = []
        for rel, abs_path, size, mtime in sorted(found):
            try:
                res = await self._register_file(
                    workspace_dir, rel, abs_path, size, mtime, user_id, base_url
                )
            except Exception as e:
                logger.exception("register_file failed for %s", abs_path)
                res = {
                    "status": "error",
                    "basename": os.path.basename(abs_path),
                    "rel_path": rel,
                    "size": size,
                    "download_url": None,
                    "view_url": None,
                    "is_html": False,
                    "is_pdf": False,
                    "error": str(e),
                }
            results.append(res)

        ok = [r for r in results if r["status"] != "error"]
        failed = [r for r in results if r["status"] == "error"]

        rows = ""
        for r in results:
            if r["status"] == "error":
                rows += (
                    f"<tr><td><code>{self._esc(r.get('rel_path') or r['basename'])}</code></td>"
                    f"<td><span class='muted'>{self._esc(self._format_size(r.get('size', 0)))}</span></td>"
                    f"<td><span class='muted'>⚠️ {self._esc(s['error'])}: "
                    f"{self._esc(r['error'])}</span></td></tr>"
                )
                continue
            link = (
                f"<a href='{self._esc(r['download_url'])}' target='_blank' rel='noopener'>"
                f"{self._esc(s['download'])} {self._esc(r['basename'])}</a>"
            )
            if r.get("view_url"):
                link += (
                    f" · <a href='{self._esc(r['view_url'])}' target='_blank' rel='noopener'>"
                    f"{self._esc(s['preview'])}</a>"
                )
            if r["status"] == "reused":
                link += f" <span class='muted'>{self._esc(s['reused'])}</span>"
            rows += (
                f"<tr><td><code>{self._esc(r.get('rel_path') or r['basename'])}</code></td>"
                f"<td><span class='muted'>{self._esc(self._format_size(r.get('size', 0)))}</span></td>"
                f"<td>{link}</td></tr>"
            )

        partial_note = (
            f"<p class='note'>{self._esc(s['partial'].format(n=len(failed)))}</p>"
            if failed
            else ""
        )
        skipped_note = ""
        if skipped_large:
            skipped_note = (
                f"<p class='note'>{self._esc(s['oversize_note'].format(n=len(skipped_large), mb=self.valves.MAX_FILE_SIZE_MB))}</p>"
            )

        return self._embed(
            f"<span class='pill'>{self._esc(s['title'])}</span>"
            f"<h3>{self._esc(s['published'].format(count=len(ok)))}</h3>"
            f"<p class='muted'>{self._esc(workspace_dir)}</p>"
            f"<table><thead><tr><th>{self._esc(s['col_file'])}</th>"
            f"<th>{self._esc(s['col_size'])}</th>"
            f"<th>{self._esc(s['col_link'])}</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
            + partial_note
            + skipped_note
        )
