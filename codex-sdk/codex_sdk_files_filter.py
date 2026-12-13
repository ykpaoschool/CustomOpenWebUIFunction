"""
title: Codex SDK Files Filter
id: codex_sdk_files_filter
author: Fu-Jie
author_url: https://github.com/Fu-Jie/openwebui-extensions
funding_url: https://github.com/open-webui
version: 0.1.0
description: A filter that bypasses OpenWebUI's default RAG for Codex SDK
    models. In its inlet (which runs BEFORE RAG) it stashes uploaded files
    into body['codex_files'] and clears both body['files'] and
    body['metadata']['files'] — the locations chat_completion_files_handler
    reads for RAG — so the files never get embedded/retrieved/injected.
    The Codex SDK Pipe reads body['codex_files'] and stages the raw files
    into the per-chat workspace, letting the agent read them directly.
"""

from pydantic import BaseModel, Field
from typing import Optional, Callable, Awaitable
import logging
import json


logger = logging.getLogger(__name__)


class Filter:
    class Valves(BaseModel):
        priority: int = Field(
            default=0,
            description="Priority level. Must be lower than RAG processors to intercept files effectively.",
        )
        target_model_keyword: str = Field(
            default="codex_sdk",
            description="Keyword to identify Codex SDK models (e.g., 'codex_sdk').",
        )
        target_model_prefixes: str = Field(
            default="codex_sdk.",
            description="Comma-separated model id prefixes to identify Codex SDK "
            "models. The Codex SDK Pipe publishes manifold ids of the form "
            "'codex_sdk.<model_id>', so 'codex_sdk.' matches every sub-model.",
        )
        show_debug_log: bool = Field(
            default=False,
            description="Whether to print model matching debug logs in backend console.",
        )

    def __init__(self):
        self.valves = self.Valves()

    def _is_codex_model(self, model_id: str) -> bool:
        if not isinstance(model_id, str) or not model_id:
            return False

        current = model_id.strip().lower()
        if not current:
            return False

        # 1) Prefix match (most reliable for OpenWebUI model id formats)
        raw_prefixes = self.valves.target_model_prefixes or ""
        prefixes = [p.strip().lower() for p in raw_prefixes.split(",") if p.strip()]
        for prefix in prefixes:
            if current.startswith(prefix):
                return True
            # Match exact string without trailing dot for single-pipe endpoints
            if prefix.endswith(".") and current == prefix[:-1]:
                return True

        # 2) Keyword fallback for backward compatibility
        keyword = (self.valves.target_model_keyword or "").strip().lower()
        return bool(keyword and keyword in current)

    async def _emit_debug_log(
        self,
        __event_emitter__: Optional[Callable[[dict], Awaitable[None]]],
        title: str,
        data: dict,
    ):
        if not self.valves.show_debug_log:
            return

        logger.info("[Codex Files Filter] %s: %s", title, data)

        if not __event_emitter__:
            return

        try:
            js_code = f"""
                (async function() {{
                    console.group('🧩 Codex Files Filter: {title}');
                    console.log({json.dumps(data, ensure_ascii=False)});
                    console.groupEnd();
                }})();
            """
            await __event_emitter__({"type": "execute", "data": {"code": js_code}})
        except Exception as e:
            logger.debug("[Codex Files Filter] frontend debug emit failed: %s", e)

    async def inlet(
        self,
        body: dict,
        __user__: Optional[dict] = None,
        __model__: Optional[dict] = None,
        __metadata__: Optional[dict] = None,
        __event_emitter__: Callable[[dict], Awaitable[None]] = None,
    ) -> dict:
        # Determine the actual model ID
        base_model_id = None
        if __model__:
            if "openai" in __model__:
                base_model_id = __model__["openai"].get("id")
            else:
                base_model_id = __model__.get("info", {}).get("base_model_id")

        current_model = base_model_id if base_model_id else body.get("model", "")

        await self._emit_debug_log(
            __event_emitter__,
            "model-debug",
            {
                "body_model": body.get("model", ""),
                "base_model_id": base_model_id,
                "current_model": current_model,
            },
        )

        is_codex_model = self._is_codex_model(current_model)

        await self._emit_debug_log(
            __event_emitter__,
            "match-result",
            {
                "is_codex_model": is_codex_model,
                "prefixes": self.valves.target_model_prefixes,
                "keyword": self.valves.target_model_keyword,
            },
        )

        if is_codex_model:
            # Gather files from BOTH locations OpenWebUI may put them, dedup
            # (same dict object may appear in both), and stash into a key the
            # Codex SDK Pipe reads. Then clear BOTH locations: RAG's
            # chat_completion_files_handler reads body['metadata']['files'],
            # so clearing only body['files'] (as some filters do) is NOT
            # enough to bypass RAG.
            top_files = body.get("files") or []
            meta = body.get("metadata")
            if not isinstance(meta, dict):
                meta = {}
            meta_files = meta.get("files") or []

            merged = list(top_files)
            for f in meta_files:
                if f not in merged:
                    merged.append(f)

            if merged:
                file_count = len(merged)
                if __event_emitter__:
                    try:
                        await __event_emitter__(
                            {
                                "type": "status",
                                "data": {
                                    "description": f"Managed {file_count} files for Codex (RAG Bypassed)",
                                    "done": True,
                                },
                            }
                        )
                    except Exception as e:
                        logger.debug("[Codex Files Filter] status emit failed: %s", e)

                body["codex_files"] = merged
                body["files"] = []
                meta["files"] = []
                body["metadata"] = meta

                await self._emit_debug_log(
                    __event_emitter__,
                    "stash",
                    {"stashed": file_count, "keys_cleared": ["body.files", "body.metadata.files"]},
                )

        return body
