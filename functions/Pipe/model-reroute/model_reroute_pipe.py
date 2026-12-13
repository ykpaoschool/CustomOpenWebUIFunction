"""
title: Model Reroute
author: Colin Chen
version: 0.1.0
requirements: httpx
description: Wraps selected models with a fallback chain. When the upstream provider returns a whitelisted error code, the request is retried against the next model in the chain and the user is notified of the switch. Reuses OpenWebUI's native routing (connections, params, streaming) so behavior stays close to a plain connection model.
"""

import json
import logging
from typing import Any, Optional

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
from starlette.responses import Response, StreamingResponse

from open_webui.models.users import Users
from open_webui.utils.chat import generate_chat_completion

log = logging.getLogger(__name__)


def _error_message(err: Any) -> str:
    """Flatten an upstream error payload into one human-readable string."""
    if isinstance(err, dict):
        for key in ("message", "detail"):
            value = err.get(key)
            if isinstance(value, str) and value:
                return value
        nested = err.get("error")
        if nested is not None:
            return _error_message(nested)
        return json.dumps(err, ensure_ascii=False)
    if isinstance(err, str):
        return err
    return str(err)


def _error_code(err: Any) -> Optional[int]:
    """Extract a numeric status from an error payload like {"error": {"code": 429}}."""
    if isinstance(err, dict):
        for key in ("code", "status", "status_code"):
            value = err.get(key)
            if isinstance(value, int):
                return value
            if isinstance(value, str) and value.isdigit():
                return int(value)
    return None


class Pipe:
    class Valves(BaseModel):
        primary_models: str = Field(
            default="",
            description=(
                "Models to protect, one per line: 'model_id | display name' "
                "(display name optional). Use the full model id as shown in "
                "Admin Panel -> Models."
            ),
        )
        name_suffix: str = Field(
            default=" (fallback)",
            description="Appended to sub-model names when no display name is given.",
        )
        fallback_chains: str = Field(
            default="",
            description=(
                "Fallback chain per primary model, one line each: "
                "'primary_id -> fallback1, fallback2'. Tried in order on "
                "whitelisted errors."
            ),
        )
        error_codes: str = Field(
            default="429, 500, 502, 503, 504",
            description="HTTP status codes that trigger a switch, comma separated.",
        )
        error_patterns: str = Field(
            default="",
            description=(
                "Extra trigger keywords matched (case-insensitive substring) "
                "against the error text, comma separated. e.g. 'insufficient_quota, Connection error'"
            ),
        )
        notice_in_message: bool = Field(
            default=True,
            description="Prepend a short notice to the reply when a switch happened (persisted in chat).",
        )
        notice_template: str = Field(
            default="> ⚠️ Primary model {primary} returned HTTP {status}; rerouted to {fallback}.\n\n",
            description="Notice template; placeholders {primary} {status} {fallback}.",
        )
        show_status: bool = Field(
            default=True,
            description="Show the switch progress on the message status pill (WebUI only).",
        )
        mirror_base_url: str = Field(
            default="",
            description=(
                "Optional: mirror the model list of one OpenAI-compatible "
                "connection (/models). Leave empty to use primary_models only."
            ),
        )
        mirror_api_key: str = Field(
            default="",
            description="API key for the mirrored connection.",
        )
        mirror_include: str = Field(
            default="",
            description="Mirror filter: keep only model ids containing these substrings, comma separated. Empty = keep all.",
        )
        mirror_exclude: str = Field(
            default="",
            description="Mirror filter: drop model ids containing these substrings, comma separated.",
        )

    def __init__(self):
        self.valves = self.Valves()

    async def pipes(self):
        entries = self._primary_entries()
        models = [
            {"id": model_id, "name": name or f"{model_id}{self.valves.name_suffix}"}
            for model_id, name in entries.items()
        ]
        existing = {m["id"] for m in models}
        for model_id in await self._mirror_models():
            if model_id not in existing:
                models.append({"id": model_id, "name": f"{model_id}{self.valves.name_suffix}"})
        return models

    async def pipe(
        self,
        body: dict,
        __user__: dict,
        __request__: Request,
        __event_emitter__: Optional[Any] = None,
    ):
        selected = body.get("model", "")
        # Selected id looks like "<function_id>.<primary>" (split on the FIRST dot,
        # so primary ids containing dots stay intact).
        primary = selected.split(".", 1)[1] if "." in selected else selected

        chain = [primary]
        for fallback in self._fallback_chains().get(primary, []):
            # Guard against self-loops and duplicates.
            if fallback in (primary, selected) or fallback in chain:
                continue
            chain.append(fallback)

        user = await Users.get_user_by_id(__user__["id"])
        if user is None:
            raise Exception("Model Reroute: unable to resolve the current user record.")

        last_exc: Optional[BaseException] = None
        first_error_status: Optional[int] = None

        for index, target in enumerate(chain):
            attempt = {**body, "model": target}
            log.info("model reroute: attempt %d/%d -> %s", index + 1, len(chain), target)

            result: Any = None
            status: Optional[int] = None
            message: Optional[str] = None
            try:
                result = await generate_chat_completion(__request__, attempt, user)
                status, message = self._inspect(result)
            except HTTPException as exc:
                # Ollama router raises HTTPException with the upstream status.
                status, message, last_exc = exc.status_code, str(exc.detail), exc
            except Exception as exc:
                status, message, last_exc = None, f"{type(exc).__name__}: {exc}", exc

            if status is None and message is None:
                # Success.
                if index > 0:
                    if self.valves.notice_in_message:
                        result = self._prepend_notice(result, primary, first_error_status, target)
                    await self._emit_status(
                        __event_emitter__,
                        f"Rerouted from {primary} to {target}",
                        done=True,
                    )
                return result

            if first_error_status is None:
                first_error_status = status
            matched = self._should_fallback(status, message)
            log.warning(
                "model reroute: %s failed (status=%s, fallback_matched=%s): %s",
                target,
                status,
                matched,
                message,
            )

            has_next = index + 1 < len(chain)
            if matched and has_next:
                await self._emit_status(
                    __event_emitter__,
                    f"Model {target} failed (HTTP {status if status is not None else 'unknown'}), retrying with {chain[index + 1]}…",
                    done=False,
                )
                last_exc = None  # superseded by the next attempt
                continue

            # Terminal: error not whitelisted, or the chain is exhausted.
            if last_exc is not None:
                raise last_exc
            raise Exception(
                f"Model {target} call failed (HTTP {status if status is not None else 'unknown'}): {message or 'unknown error'}"
            )

        raise Exception(
            f"Model {primary} and all fallbacks failed: {first_error_status}"
        )

    # ------------------------------------------------------------------
    # Valve parsing
    # ------------------------------------------------------------------

    def _primary_entries(self) -> dict:
        entries: dict = {}
        for line in self.valves.primary_models.splitlines():
            line = line.strip()
            if not line:
                continue
            if "|" in line:
                model_id, _, name = line.partition("|")
                entries[model_id.strip()] = name.strip() or None
            else:
                entries[line] = None
        return entries

    def _fallback_chains(self) -> dict:
        chains: dict = {}
        for line in self.valves.fallback_chains.splitlines():
            line = line.strip()
            if not line or "->" not in line:
                continue
            head, _, tail = line.partition("->")
            primary = head.strip()
            fallbacks = [item.strip() for item in tail.split(",") if item.strip()]
            if primary and fallbacks:
                chains[primary] = fallbacks
        return chains

    def _error_codes(self) -> set:
        codes = set()
        for part in self.valves.error_codes.split(","):
            part = part.strip()
            if part.isdigit():
                codes.add(int(part))
        return codes

    def _patterns(self) -> list:
        return [p.strip().lower() for p in self.valves.error_patterns.split(",") if p.strip()]

    def _should_fallback(self, status: Optional[int], message: Optional[str]) -> bool:
        if status is not None and status in self._error_codes():
            return True
        patterns = self._patterns()
        if not patterns:
            return False
        haystack = f"{status if status is not None else ''} {message or ''}".lower()
        return any(pattern in haystack for pattern in patterns)

    # ------------------------------------------------------------------
    # Error inspection
    # ------------------------------------------------------------------

    @staticmethod
    def _inspect(result: Any):
        """Return (status_code, message) for a generate_chat_completion result.

        Success returns (None, None). generate_chat_completion does NOT raise for
        upstream HTTP >= 400: it returns a JSONResponse/PlainTextResponse carrying
        the upstream status, a JSON SSE error wrapped as {"error": {"message", "code"}},
        or (Ollama path) raises HTTPException — handled by the caller.
        """
        if result is None:
            return None, "upstream returned an empty response"
        if isinstance(result, StreamingResponse):
            return None, None
        if isinstance(result, Response):
            status = result.status_code
            payload: Any = None
            raw = getattr(result, "body", None)
            if raw:
                try:
                    payload = json.loads(bytes(raw))
                except Exception:
                    payload = None
            if isinstance(payload, dict) and "error" in payload:
                # Some gateways return 200 with an error body; treat it as an error too.
                err = payload["error"]
                return _error_code(err) or status, _error_message(err)
            if status >= 400:
                text = (
                    payload
                    if isinstance(payload, str)
                    else json.dumps(payload, ensure_ascii=False) if payload is not None else ""
                )
                return status, text or f"HTTP {status}"
            return None, None
        if isinstance(result, dict):
            if "error" in result:
                err = result["error"]
                return _error_code(err), _error_message(err)
            return None, None
        return None, None

    # ------------------------------------------------------------------
    # User notification
    # ------------------------------------------------------------------

    async def _emit_status(self, emitter: Any, description: str, done: bool) -> None:
        if not self.valves.show_status or emitter is None:
            return
        try:
            await emitter(
                {
                    "type": "status",
                    "data": {"done": done, "hidden": False, "description": description},
                }
            )
        except Exception as exc:
            log.warning("model reroute: failed to emit status: %s", exc)

    def _prepend_notice(self, result: Any, primary: str, status: Optional[int], fallback: str) -> Any:
        try:
            notice = self.valves.notice_template.format(
                primary=primary,
                status=status if status is not None else "unknown",
                fallback=fallback,
            )
        except (KeyError, IndexError):
            notice = f"Primary model {primary} failed; rerouted to {fallback}.\n\n"

        if isinstance(result, StreamingResponse):
            upstream = result.body_iterator

            async def _with_notice():
                chunk = {
                    "id": "reroute.notice",
                    "object": "chat.completion.chunk",
                    "model": fallback,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": notice},
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                async for item in upstream:
                    yield item

            return StreamingResponse(_with_notice(), media_type="text/event-stream")

        if isinstance(result, dict):
            try:
                message = result["choices"][0]["message"]
                content = message.get("content")
                if isinstance(content, str):
                    message["content"] = notice + content
            except (KeyError, IndexError, TypeError):
                log.debug("model reroute: notice prepend skipped, unexpected dict shape")
            return result

        return result

    # ------------------------------------------------------------------
    # Optional mirror of an OpenAI-compatible connection
    # ------------------------------------------------------------------

    async def _mirror_models(self) -> list:
        base_url = self.valves.mirror_base_url.strip()
        api_key = self.valves.mirror_api_key.strip()
        if not base_url or not api_key:
            return []
        include = [s.strip().lower() for s in self.valves.mirror_include.split(",") if s.strip()]
        exclude = [s.strip().lower() for s in self.valves.mirror_exclude.split(",") if s.strip()]
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(
                    f"{base_url.rstrip('/')}/models",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                resp.raise_for_status()
                data = resp.json().get("data", [])
        except Exception as exc:
            log.warning("model reroute: mirror fetch failed: %s", exc)
            return []
        ids = []
        for item in data:
            model_id = item.get("id") if isinstance(item, dict) else None
            if not model_id:
                continue
            lowered = model_id.lower()
            if include and not any(s in lowered for s in include):
                continue
            if exclude and any(s in lowered for s in exclude):
                continue
            ids.append(model_id)
        return ids
