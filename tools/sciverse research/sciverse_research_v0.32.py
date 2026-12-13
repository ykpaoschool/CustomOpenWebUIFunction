"""
title: Sciverse Research
author: Open WebUI Admin
description: Search Sciverse evidence/metadata, read paper text, inspect citation links, and attach paper figures.
version: 0.3.2
license: MIT
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlencode
from urllib.request import Request, urlopen

from pydantic import BaseModel, Field


class Tools:
    """Sciverse research functions for an existing Open WebUI tool-capable model."""

    class Valves(BaseModel):
        SCIVERSE_API_KEY: str = Field(
            default="",
            description="Administrator-managed Sciverse API key (Bearer token).",
        )
        MAX_IMAGE_BYTES: int = Field(
            default=5 * 1024 * 1024,
            ge=256 * 1024,
            le=20 * 1024 * 1024,
            description="Maximum image download size before returning an error.",
        )

    def __init__(self) -> None:
        self.valves = self.Valves()
        self._catalog_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
        self._chat_image_files: Dict[Tuple[str, str, str], Tuple[float, List[Dict[str, Any]]]] = {}
        self._chat_image_event_lock = asyncio.Lock()

    _BASE_URL = "https://api.sciverse.space"
    _TIMEOUT_SECONDS = 30
    _MAX_QUERY_CHARS = 4096
    _CATALOG_TTL_SECONDS = 300
    _CHAT_IMAGE_EVENT_TTL_SECONDS = 900
    _MAX_CHAT_IMAGE_EVENT_CONTEXTS = 128
    _MAX_IMAGES_PER_CHAT_EVENT = 50

    def _request(
        self,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        api_key = (self.valves.SCIVERSE_API_KEY or "").strip()
        if not api_key:
            raise RuntimeError(
                "Sciverse API key is not configured. Ask an Open WebUI administrator "
                "to set SCIVERSE_API_KEY in the Sciverse Research tool settings."
            )

        url = self._BASE_URL + path
        if params:
            url += "?" + urlencode(params)
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"

        request = Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
        try:
            with urlopen(request, timeout=self._TIMEOUT_SECONDS) as response:
                raw = response.read()
        except HTTPError as exc:
            try:
                error_body = json.loads(exc.read().decode("utf-8", "replace"))
            except (ValueError, AttributeError):
                error_body = {}
            if not isinstance(error_body, dict):
                error_body = {}
            message = error_body.get("message") or error_body.get("error") or ""
            message = str(message).replace(api_key, "[redacted]")
            biz_code = error_body.get("biz_code") or error_body.get("code") or ""
            detail = f": {message}" if message else ""
            code_detail = f" ({biz_code})" if biz_code else ""
            raise RuntimeError(
                f"Sciverse API returned HTTP {exc.code}{code_detail}{detail}. "
                "Check the API key, account permissions, request parameters, or rate limits."
            ) from None
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None)
            safe_reason = str(reason or "network error")[:240]
            raise RuntimeError(f"Could not reach Sciverse API: {safe_reason}") from None

        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise RuntimeError("Sciverse returned a non-JSON response.") from None
        if not isinstance(result, dict):
            raise RuntimeError("Sciverse returned an unexpected response format.")
        return result

    def _request_binary(
        self,
        path: str,
        *,
        params: Dict[str, Any],
        max_bytes: int,
    ) -> Tuple[bytes, str]:
        """GET a bounded binary response and return (body, MIME type)."""
        api_key = (self.valves.SCIVERSE_API_KEY or "").strip()
        if not api_key:
            raise RuntimeError(
                "Sciverse API key is not configured. Ask an Open WebUI administrator "
                "to set SCIVERSE_API_KEY in the Sciverse Research tool settings."
            )
        url = self._BASE_URL + path + "?" + urlencode(params)
        request = Request(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "image/*, application/pdf, application/octet-stream"},
            method="GET",
        )
        try:
            with urlopen(request, timeout=self._TIMEOUT_SECONDS) as response:
                headers = getattr(response, "headers", {})
                content_type = (headers.get("Content-Type", "application/octet-stream") or "application/octet-stream")
                mime_type = content_type.split(";", 1)[0].strip().lower()
                content_length = headers.get("Content-Length")
                if content_length:
                    try:
                        if int(content_length) > max_bytes:
                            raise RuntimeError(
                                f"Resource is larger than the configured {max_bytes} byte download limit."
                            )
                    except ValueError:
                        pass
                body = response.read(max_bytes + 1)
                if len(body) > max_bytes:
                    raise RuntimeError(
                        f"Resource is larger than the configured {max_bytes} byte download limit."
                    )
                return body, mime_type
        except HTTPError as exc:
            try:
                error_body = json.loads(exc.read().decode("utf-8", "replace"))
            except (ValueError, AttributeError):
                error_body = {}
            message = error_body.get("message") or error_body.get("error") or ""
            message = str(message).replace(api_key, "[redacted]")
            code = error_body.get("code") or error_body.get("biz_code") or ""
            detail = f" ({code})" if code else ""
            text = f": {message}" if message else ""
            raise RuntimeError(f"Sciverse resource API returned HTTP {exc.code}{detail}{text}.") from None
        except (URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", None)
            raise RuntimeError(f"Could not download the Sciverse resource: {str(reason or 'network error')[:240]}") from None

    @staticmethod
    def _normalize_resource_path(file_name: str) -> str:
        """Normalize one Sciverse relative path and reject traversal/URL inputs."""
        if not isinstance(file_name, str):
            raise ValueError("file_name must be a string")
        candidate = html.unescape(file_name).strip().strip("<>")
        if not candidate or len(candidate) > 2048:
            raise ValueError("file_name is empty or too long")
        # Decode once for paths copied from Markdown; reject nested encodings that could hide traversal.
        decoded = unquote(candidate)
        if unquote(decoded) != decoded:
            raise ValueError("file_name contains nested URL encoding")
        if (
            decoded.startswith("/")
            or decoded.startswith("\\")
            or "\\" in decoded
            or ".." in decoded
            or "\x00" in decoded
            or any(ord(ch) < 32 for ch in decoded)
            or "?" in decoded
            or "#" in decoded
            or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", decoded)
            or "://" in decoded
        ):
            raise ValueError("file_name must be a safe relative Sciverse path, not a URL or absolute path")
        parts = decoded.split("/")
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError("file_name contains an unsafe path segment")
        return decoded

    @staticmethod
    def _resource_candidates(text: str, base_offset: int) -> List[Dict[str, Any]]:
        """Extract Markdown/HTML image references plus explicit links to common attachments."""
        # Preserve character offsets while ignoring fenced code examples.
        fenced = re.compile(r"(?ms)^[ \t]*(```|~~~)[^\n]*\n.*?^[ \t]*\1[ \t]*$")
        scan_text = fenced.sub(lambda match: re.sub(r"[^\n]", " ", match.group(0)), text)
        found: List[Dict[str, Any]] = []
        image_pattern = re.compile(
            r"!\[(?P<alt>[^\]]*)\]\(\s*(?:<(?P<angle>[^>]+)>|(?P<target>[^)\s]+))[^)]*\)"
        )
        for match in image_pattern.finditer(scan_text):
            target = match.group("angle") or match.group("target")
            found.append({
                "raw": target, "label": match.group("alt") or "",
                "position": match.start(), "end_position": match.end(),
            })

        img_tag_pattern = re.compile(r"<img\b(?P<attrs>[^>]*)>", re.IGNORECASE)
        src_pattern = re.compile(r"\bsrc\s*=\s*(['\"])(.*?)\1", re.IGNORECASE)
        alt_pattern = re.compile(r"\balt\s*=\s*(['\"])(.*?)\1", re.IGNORECASE)
        for match in img_tag_pattern.finditer(scan_text):
            src = src_pattern.search(match.group("attrs"))
            if src:
                alt = alt_pattern.search(match.group("attrs"))
                found.append({
                    "raw": src.group(2),
                    "label": alt.group(2) if alt else "",
                    "position": match.start(),
                    "end_position": match.end(),
                })

        attachment_ext = re.compile(r"\.(?:png|jpe?g|webp|gif|tiff?|pdf)(?:$|[?#])", re.IGNORECASE)
        link_pattern = re.compile(
            r"(?<!!)\[(?P<label>[^\]]*)\]\(\s*(?:<(?P<angle>[^>]+)>|(?P<target>[^)\s]+))[^)]*\)"
        )
        for match in link_pattern.finditer(scan_text):
            target = match.group("angle") or match.group("target")
            if attachment_ext.search(target):
                found.append({
                    "raw": target, "label": match.group("label") or "",
                    "position": match.start(), "end_position": match.end(),
                })
        found.sort(key=lambda item: int(item["position"]))

        assets: List[Dict[str, Any]] = []
        seen = set()
        for candidate in found:
            try:
                path = Tools._normalize_resource_path(candidate["raw"])
            except ValueError:
                continue
            if path in seen:
                continue
            seen.add(path)
            pos = int(candidate["position"])
            start = max(0, text.rfind("\n", 0, pos - 1))
            end = text.find("\n", pos)
            if end < 0:
                end = len(text)
            context_start = max(0, start - 180)
            context_end = min(len(text), end + 180)
            context = re.sub(r"\s+", " ", text[context_start:context_end]).strip()
            suffix = path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
            kind = "image" if suffix in {"png", "jpg", "jpeg", "webp", "gif", "tif", "tiff"} else (
                "pdf" if suffix == "pdf" else "resource"
            )
            assets.append({
                "file_name": path,
                "label": Tools._clip(candidate.get("label", ""), 240),
                "kind_hint": kind,
                "context": Tools._clip(context, 500),
                "offset": base_offset + pos,
                "_next_offset": base_offset + int(candidate.get("end_position", pos + 1)),
            })
        return assets

    @staticmethod
    def _image_mime_from_signature(data: bytes) -> Optional[str]:
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "image/png"
        if data.startswith(b"\xff\xd8\xff"):
            return "image/jpeg"
        if data.startswith((b"GIF87a", b"GIF89a")):
            return "image/gif"
        if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return "image/webp"
        return None

    @staticmethod
    def _validate_query(query: str, *, required: bool = True) -> str:
        query = (query or "").strip()
        if required and not query:
            raise ValueError("query cannot be empty")
        if len(query) > Tools._MAX_QUERY_CHARS:
            raise ValueError(f"query cannot exceed {Tools._MAX_QUERY_CHARS} characters")
        return query

    @staticmethod
    def _year_bounds(year_from: Optional[int], year_to: Optional[int]) -> Dict[str, int]:
        if year_from is not None and year_to is not None and year_from > year_to:
            raise ValueError("year_from must be less than or equal to year_to")
        bounds: Dict[str, int] = {}
        if year_from is not None:
            bounds["gte"] = int(year_from)
        if year_to is not None:
            bounds["lte"] = int(year_to)
        return bounds

    @staticmethod
    def _clip(value: Any, limit: int) -> Any:
        if isinstance(value, str) and len(value) > limit:
            return value[:limit] + "…[truncated]"
        return value

    @staticmethod
    def _parse_json_arg(raw: str, *, name: str, expected: type, default: Any) -> Any:
        if raw is None or not str(raw).strip():
            return default
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be valid JSON") from None
        if not isinstance(parsed, expected):
            kind = "array" if expected is list else "object"
            raise ValueError(f"{name} must be a JSON {kind}")
        return parsed

    def _fetch_catalog(self, collection: str, *, include_samples: bool = False) -> Dict[str, Any]:
        if collection not in {"papers", "authors", "sources"}:
            raise ValueError("collection must be papers, authors, or sources")
        api_key = (self.valves.SCIVERSE_API_KEY or "").strip()
        key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest() if api_key else ""
        cache_key = (collection + (":samples" if include_samples else ""), key_hash)
        cached = self._catalog_cache.get(cache_key)
        now = time.monotonic()
        if cached and cached[0] > now:
            return cached[1]

        payload = self._request(
            "/meta-catalog",
            params={
                "collection": collection,
                "include_sample_values": "true" if include_samples else "false",
            },
        )
        if not isinstance(payload.get("fields"), list):
            raise RuntimeError("Sciverse meta-catalog returned an unexpected response format.")
        self._catalog_cache[cache_key] = (now + self._CATALOG_TTL_SECONDS, payload)
        return payload

    @staticmethod
    def _catalog_field_map(catalog: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        return {
            item["name"]: item
            for item in catalog.get("fields", [])
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        }

    def _validate_meta_options(
        self,
        collection: str,
        filters: List[Dict[str, Any]],
        sorts: List[Dict[str, Any]],
        fields: List[str],
        facets: List[Dict[str, Any]],
    ) -> None:
        if not (filters or sorts or fields or facets):
            return
        catalog = self._fetch_catalog(collection)
        field_map = self._catalog_field_map(catalog)
        for item in filters:
            name = item.get("field")
            field = field_map.get(name)
            if not field or not field.get("filterable"):
                raise ValueError(f"Field {name!r} is not filterable for collection {collection!r}")
            operator = item.get("operator", "FILTER_OP_EQ").upper()
            short_operator = operator.removeprefix("FILTER_OP_")
            allowed = field.get("operators", [])
            if short_operator not in allowed:
                raise ValueError(f"Operator {operator!r} is not allowed for field {name!r}")
            item["operator"] = "FILTER_OP_" + short_operator
            if "value" not in item or item["value"] is None:
                raise ValueError(f"Filter for {name!r} must include a non-null value")

        for item in sorts:
            name = item.get("field")
            field = field_map.get(name)
            if not field or not field.get("sortable"):
                raise ValueError(f"Field {name!r} is not sortable for collection {collection!r}")
            order = str(item.get("order", "SORT_ORDER_DESC")).upper()
            if order in {"ASC", "DESC"}:
                order = "SORT_ORDER_" + order
            if order not in {"SORT_ORDER_ASC", "SORT_ORDER_DESC"}:
                raise ValueError("sort order must be ASC or DESC")
            item["order"] = order

        for name in fields:
            field = field_map.get(name)
            if not field or not field.get("projectable"):
                raise ValueError(f"Field {name!r} is not projectable for collection {collection!r}")

        for item in facets:
            name = item.get("field")
            field = field_map.get(name)
            if not field or not field.get("filterable"):
                raise ValueError(f"Facet field {name!r} must be filterable for collection {collection!r}")
            size = int(item.get("size", 10))
            if not 1 <= size <= 50:
                raise ValueError("facet size must be between 1 and 50")
            item["size"] = size

    @staticmethod
    def _bounded_value(value: Any, depth: int = 0) -> Any:
        if isinstance(value, str):
            return Tools._clip(value, 1000)
        if depth >= 3:
            return Tools._clip(json.dumps(value, ensure_ascii=False), 800)
        if isinstance(value, list):
            return [Tools._bounded_value(v, depth + 1) for v in value[:12]]
        if isinstance(value, dict):
            return {
                str(k): Tools._bounded_value(v, depth + 1)
                for k, v in list(value.items())[:24]
            }
        return value

    @staticmethod
    def _compact_facet_results(facets: Any) -> List[Dict[str, Any]]:
        if not isinstance(facets, list):
            return []
        output = []
        for facet in facets[:5]:
            if not isinstance(facet, dict):
                continue
            buckets = facet.get("buckets", [])
            output.append({
                "field": facet.get("field"),
                "buckets": [Tools._bounded_value(b) for b in buckets[:15]]
                if isinstance(buckets, list)
                else [],
            })
        return output

    def get_metadata_catalog(
        self,
        collection: str = "papers",
        include_sample_values: bool = False,
    ) -> str:
        """Inspect fields available for metadata filters, sorting, and projection.

        Call this when you need to discover valid fields or example values. Each field
        includes its type, filterable/sortable/projectable permissions, and allowed
        operators for the current Sciverse API key.
        """
        payload = self._fetch_catalog(collection, include_samples=include_sample_values)
        fields = []
        for field in payload.get("fields", []):
            if not isinstance(field, dict):
                continue
            item = {
                key: field[key]
                for key in (
                    "name", "type", "filterable", "sortable", "searchable",
                    "projectable", "default_returned", "description", "operators",
                )
                if key in field
            }
            if include_sample_values and "sample_values" in field:
                item["sample_values"] = self._bounded_value(field["sample_values"])
            fields.append(item)
        return json.dumps(
            {
                "collection": collection,
                "fields": fields,
                "default_fields": payload.get("default_fields", []),
                "filter_operators": payload.get("filter_operators", []),
                "note": "Use only fields marked filterable/sortable/projectable as appropriate.",
            },
            ensure_ascii=False,
            indent=2,
        )

    def search_evidence(
        self,
        query: str,
        max_results: int = 8,
        year_from: Optional[int] = None,
        year_to: Optional[int] = None,
        language: str = "",
        author: str = "",
        venue: str = "",
        venue_type: str = "",
        citation_count_min: Optional[int] = None,
        sub_queries: int = 0,
    ) -> str:
        """Find citable evidence passages for a scientific question.

        Use for open-ended research questions. Optional filters include years,
        language, author, venue, venue type, and a minimum citation count. Returns
        evidence chunks plus title, paper ID, DOI when available, and page/offset.
        It does not generate the final synthesis. Cite the supplied source metadata
        and report disagreement or missing evidence honestly.
        """
        query = self._validate_query(query)
        if not 1 <= int(max_results) <= 20:
            raise ValueError("max_results must be between 1 and 20")
        if not 0 <= int(sub_queries) <= 5:
            raise ValueError("sub_queries must be between 0 and 5")
        filters: Dict[str, Any] = {}
        year_bounds = self._year_bounds(year_from, year_to)
        if year_bounds:
            filters["publication_published_year"] = year_bounds
        if language.strip():
            filters["lang"] = language.strip()[:16]
        if author.strip():
            filters["author"] = author.strip()[:200]
        if venue.strip():
            filters["publication_venue_name_unified"] = venue.strip()[:200]
        if venue_type.strip():
            allowed_venue_types = {
                "journal", "conference", "repository", "book series",
                "ebook platform", "metadata", "raidRegistry", "igsnCatalog", "other",
            }
            if venue_type not in allowed_venue_types:
                raise ValueError("venue_type is not a supported Sciverse venue type")
            filters["publication_venue_type"] = venue_type
        if citation_count_min is not None:
            if int(citation_count_min) < 0:
                raise ValueError("citation_count_min must be >= 0")
            filters["citation_count"] = {"gte": int(citation_count_min)}

        payload = self._request(
            "/agentic-search",
            body={
                "query": query,
                "top_k": int(max_results),
                "sub_queries": int(sub_queries),
                "filters": filters,
            },
        )
        hits = payload.get("hits")
        if hits is None and isinstance(payload.get("data"), dict):
            hits = payload["data"].get("hits", [])
        if not isinstance(hits, list):
            hits = []

        fields = (
            "chunk_id", "doc_id", "unique_id", "title", "doi", "abstract", "chunk",
            "score", "source_type", "offset", "page_no", "author", "lang",
            "publication_venue_name_unified", "publication_venue_type",
            "publication_published_date", "publication_published_year",
            "citation_count", "influential_citation_count", "primary_topic",
            "primary_topic_domain",
        )
        compact_hits: List[Dict[str, Any]] = []
        for hit in hits[: int(max_results)]:
            if not isinstance(hit, dict):
                continue
            item = {key: hit[key] for key in fields if key in hit and hit[key] is not None}
            if "chunk" in item:
                item["chunk"] = self._clip(item["chunk"], 1800)
            if "abstract" in item:
                item["abstract"] = self._clip(item["abstract"], 900)
            compact_hits.append(item)
        return json.dumps(
            {
                "query": query,
                "returned": len(compact_hits),
                "hits": compact_hits,
                "citation_guidance": (
                    "Use only supplied evidence. Cite paper title/year and DOI when present; "
                    "retain doc_id and page_no/offset as verification pointers."
                ),
            },
            ensure_ascii=False,
            indent=2,
        )

    def search_metadata(
        self,
        query: str = "",
        max_results: int = 10,
        year_from: Optional[int] = None,
        year_to: Optional[int] = None,
        language: str = "",
        author: str = "",
        venue: str = "",
        doi: str = "",
        collection: str = "papers",
        filters_json: str = "[]",
        sort_json: str = "[]",
        fields_json: str = "[]",
        facets_json: str = "[]",
        page: int = 1,
        cursor: str = "",
        freshness: str = "MILD",
        impact: str = "NONE",
    ) -> str:
        """Search structured Sciverse metadata with validated filters and pagination.

        Supports papers/authors/sources collections, free-text query, convenience
        filters (year, language, author, venue, DOI), plus advanced JSON arrays:
        filters_json=[{"field":"type","operator":"FILTER_OP_EQ","value":"article"}],
        sort_json=[{"field":"publication_published_year","order":"DESC"}],
        fields_json=["title","doi","unique_id"], and facets_json=[{"field":"type","size":10}].
        Call get_metadata_catalog first to discover permitted fields; submitted fields
        are checked against that live catalogue. Use page for shallow paging or the
        returned next_cursor as cursor for continued/deep paging.
        """
        query = self._validate_query(query, required=False)
        if not 1 <= int(max_results) <= 50:
            raise ValueError("max_results (page_size) must be between 1 and 50")
        if not 1 <= int(page):
            raise ValueError("page must be >= 1")
        cursor = (cursor or "").strip()
        if cursor and int(page) > 1:
            raise ValueError("cursor and page > 1 cannot be used together")
        if not cursor and int(page) * int(max_results) > 10000:
            raise ValueError("page * page_size cannot exceed 10000; use cursor pagination")
        if collection not in {"papers", "authors", "sources"}:
            raise ValueError("collection must be papers, authors, or sources")

        filters = self._parse_json_arg(filters_json, name="filters_json", expected=list, default=[])
        sorts = self._parse_json_arg(sort_json, name="sort_json", expected=list, default=[])
        fields = self._parse_json_arg(fields_json, name="fields_json", expected=list, default=[])
        facets = self._parse_json_arg(facets_json, name="facets_json", expected=list, default=[])
        if any(not isinstance(x, dict) for x in filters + sorts + facets):
            raise ValueError("filters_json, sort_json, and facets_json must contain JSON objects")
        if any(not isinstance(x, str) for x in fields):
            raise ValueError("fields_json must contain field-name strings")
        if len(filters) > 20 or len(sorts) > 5 or len(fields) > 30 or len(facets) > 5:
            raise ValueError("Too many filters, sorts, fields, or facets")

        year_bounds = self._year_bounds(year_from, year_to)
        if "gte" in year_bounds:
            filters.append({
                "field": "publication_published_year",
                "operator": "FILTER_OP_GTE",
                "value": year_bounds["gte"],
            })
        if "lte" in year_bounds:
            filters.append({
                "field": "publication_published_year",
                "operator": "FILTER_OP_LTE",
                "value": year_bounds["lte"],
            })
        convenience = []
        if language.strip():
            convenience.append({"field": "language", "operator": "FILTER_OP_EQ", "value": language.strip()})
        if author.strip():
            convenience.append({"field": "author", "operator": "FILTER_OP_MATCH", "value": author.strip()})
        if venue.strip():
            convenience.append({
                "field": "publication_venue_name_unified",
                "operator": "FILTER_OP_MATCH",
                "value": venue.strip(),
            })
        if doi.strip():
            convenience.append({"field": "doi", "operator": "FILTER_OP_EQ", "value": doi.strip()})
        filters.extend(convenience)

        if not query and not filters and not cursor:
            raise ValueError("Provide a query, filters, or a cursor")
        if query and sorts:
            raise ValueError("Sciverse meta-search does not allow query and explicit sort together")
        if cursor and (freshness.upper() != "NONE" or impact.upper() != "NONE"):
            # Boosted searches are shallow-page operations; turn boosts off for cursor pagination.
            freshness, impact = "NONE", "NONE"
        freshness = (freshness or "NONE").upper()
        impact = (impact or "NONE").upper()
        if freshness not in {"NONE", "MILD", "STRONG"}:
            raise ValueError("freshness must be NONE, MILD, or STRONG")
        if impact not in {"NONE", "MILD", "STRONG"}:
            raise ValueError("impact must be NONE, MILD, or STRONG")

        self._validate_meta_options(collection, filters, sorts, fields, facets)
        body: Dict[str, Any] = {
            "collection": collection,
            "query": query,
            "filters": filters,
            "page_size": int(max_results),
        }
        if cursor:
            body["cursor"] = cursor
            body["page"] = 1
        else:
            body["page"] = int(page)
        if sorts:
            body["sort"] = sorts
        if fields:
            body["fields"] = fields
        if facets:
            body["facets"] = facets
        if query and not sorts and not cursor:
            body["freshness_boost"] = freshness
            body["impact_boost"] = impact
        payload = self._request("/meta-search", body=body)

        results = payload.get("results", [])
        if not isinstance(results, list):
            results = []
        projection = set(fields)
        keep_fields = {
            "doc_id", "unique_id", "title", "abstract", "doi", "author", "language",
            "publication_published_year", "publication_published_date",
            "publication_venue_name_unified", "publication_venue_type",
            "citation_count", "influential_citation_count", "fwci", "type",
            "access_is_oa", "access_oa_status", "access_oa_url",
        }
        keep_fields.update(projection)
        if collection != "papers" and not projection:
            # Other collections have different default columns (for example author ORCID or source ISSN).
            keep_fields.update(
                key for result in results if isinstance(result, dict) for key in result.keys()
            )
        compact_results = []
        for result in results[: int(max_results)]:
            if not isinstance(result, dict):
                continue
            item = {
                key: self._bounded_value(value)
                for key, value in result.items()
                if key in keep_fields and value is not None
            }
            if "abstract" in item:
                item["abstract"] = self._clip(item["abstract"], 900)
            compact_results.append(item)
        next_cursor = payload.get("next_cursor") or ""
        total_pages = payload.get("total_pages")
        current_page = payload.get("page", int(page))
        return json.dumps(
            {
                "collection": collection,
                "query": query,
                "results": compact_results,
                "total_count": payload.get("total_count"),
                "page": current_page,
                "page_size": payload.get("page_size", int(max_results)),
                "total_pages": total_pages,
                "next_cursor": next_cursor,
                "has_more": bool(next_cursor) or (
                    isinstance(total_pages, int) and isinstance(current_page, int)
                    and current_page < total_pages
                ),
                "facets": self._compact_facet_results(payload.get("facets", [])),
                "search_time_ms": payload.get("search_time_ms"),
                "pagination_note": "Pass next_cursor as cursor to continue; do not increment page when using cursor.",
            },
            ensure_ascii=False,
            indent=2,
        )

    def _find_paper_resources_sync(
        self,
        doc_id: str,
        offset: int = 0,
        max_chars: int = 15000,
        max_items: int = 20,
    ) -> str:
        doc_id = (doc_id or "").strip()
        if not doc_id:
            raise ValueError("doc_id cannot be empty")
        if int(offset) < 0:
            raise ValueError("offset must be >= 0")
        if not 1000 <= int(max_chars) <= 50000:
            raise ValueError("max_chars must be between 1000 and 50000")
        if not 1 <= int(max_items) <= 30:
            raise ValueError("max_items must be between 1 and 30")

        current_offset = int(offset)
        remaining = int(max_chars)
        scanned = 0
        resources: List[Dict[str, Any]] = []
        seen = set()
        has_more = False
        limit_reached = False
        while remaining > 0 and len(resources) < int(max_items):
            page_limit = min(5000, remaining)
            page = self._request(
                "/content",
                params={"doc_id": doc_id, "offset": current_offset, "limit": page_limit},
            )
            text = page.get("text", "")
            if not isinstance(text, str) or not text:
                has_more = bool(page.get("more", False))
                break
            for asset in self._resource_candidates(text, current_offset):
                if asset["file_name"] in seen:
                    continue
                seen.add(asset["file_name"])
                resources.append(asset)
                if len(resources) >= int(max_items):
                    current_offset = int(asset["_next_offset"])
                    has_more = True
                    limit_reached = True
                    break
            returned = len(text)
            scanned += returned
            remaining -= returned
            if limit_reached:
                break
            next_offset = page.get("next_offset")
            if not page.get("more", False) or not isinstance(next_offset, int) or next_offset <= current_offset:
                has_more = False
                break
            current_offset = next_offset
            has_more = True

        return json.dumps(
            {
                "doc_id": doc_id,
                "scanned_from": int(offset),
                "scanned_chars": scanned,
                "next_offset": current_offset if has_more else None,
                "more": has_more,
                "resources": [
                    {key: value for key, value in asset.items() if not key.startswith("_")}
                    for asset in resources
                ],
                "note": (
                    "Only paths found in standard Markdown image/HTML img references or common attachment links are listed. "
                    "No result does not prove the paper has no figures; scan another offset or inspect source text."
                ),
            },
            ensure_ascii=False,
            indent=2,
        )

    async def find_paper_resources(
        self,
        doc_id: str,
        offset: int = 0,
        max_chars: int = 15000,
        max_items: int = 20,
    ) -> str:
        """Find image/attachment paths in a bounded section of a paper's Markdown.

        Run this after literature search when the user asks to inspect figures. It
        pages through content up to max_chars and returns only safe relative paths
        parsed from Markdown image references, HTML img tags, or common attachment
        links. Then pass an exact returned file_name to get_paper_resource; never
        invent a path or pass a web URL. Each result retains doc_id and source offset.
        """
        return await asyncio.to_thread(
            self._find_paper_resources_sync, doc_id, offset, max_chars, max_items
        )

    def _get_paper_resource_sync(
        self,
        file_name: str,
        doc_id: str = "",
        paper_title: str = "",
        source_offset: Optional[int] = None,
    ) -> str:
        safe_name = self._normalize_resource_path(file_name)
        max_bytes = int(self.valves.MAX_IMAGE_BYTES)
        data, mime_type = self._request_binary(
            "/resource",
            params={"file_name": safe_name},
            max_bytes=max_bytes,
        )
        if mime_type == "image/jpg":
            mime_type = "image/jpeg"
        sniffed = self._image_mime_from_signature(data)
        allowed = {"image/png", "image/jpeg", "image/webp", "image/gif"}
        if mime_type == "application/octet-stream" and sniffed:
            mime_type = sniffed
        if mime_type not in allowed:
            return json.dumps({
                "status": "not_attached_in_image_first_version",
                "file_name": safe_name,
                "content_type": mime_type,
                "size_bytes": len(data),
                "doc_id": doc_id,
                "paper_title": self._clip(paper_title, 240),
                "source_offset": source_offset,
                "message": "This version attaches PNG/JPEG/WebP/GIF only. PDF and other binary downloads are deferred.",
            }, ensure_ascii=False, indent=2)
        if sniffed != mime_type:
            raise RuntimeError("Resource MIME type does not match its image signature; it was not attached.")
        if not data:
            raise RuntimeError("Sciverse returned an empty image resource.")
        # Keep a data-URI fallback for Open WebUI builds where the native image
        # storage/event integration below is unavailable.
        return f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"

    async def _save_image_to_openwebui(
        self,
        data_uri: str,
        *,
        file_name: str,
        doc_id: str,
        paper_title: str,
        source_offset: Optional[int],
        request: Any,
        user: Any,
        metadata: Optional[Dict[str, Any]],
        event_emitter: Any,
    ) -> Dict[str, Any]:
        """Store a Sciverse image using Open WebUI's v0.11.4 image upload path."""
        header, encoded = data_uri.split(",", 1)
        mime_type = header[5:].split(";", 1)[0]
        image_data = base64.b64decode(encoded, validate=True)

        # Open WebUI injects __user__ as a dictionary into local Tool functions,
        # while upload_image expects its UserModel object.
        from open_webui.models.users import UserModel
        from open_webui.routers.images import upload_image

        if isinstance(user, dict):
            user = UserModel.model_validate(user)

        metadata = metadata if isinstance(metadata, dict) else {}
        file_metadata = {
            key: metadata[key]
            for key in ("chat_id", "message_id", "session_id")
            if metadata.get(key)
        }
        file_metadata.update({
            "source": "sciverse",
            "sciverse_doc_id": doc_id,
            "sciverse_file_name": file_name,
            "sciverse_paper_title": self._clip(paper_title, 240),
            "sciverse_source_offset": source_offset,
        })

        _, image_file = await upload_image(
            request,
            image_data,
            mime_type,
            file_metadata,
            user,
        )
        image_file = dict(image_file)
        if image_file.get("url") is not None:
            image_file["url"] = str(image_file["url"])

        await self._emit_accumulated_chat_images(
            image_file,
            user=user,
            metadata=metadata,
            event_emitter=event_emitter,
        )
        return image_file

    async def _emit_accumulated_chat_images(
        self,
        image_file: Dict[str, Any],
        *,
        user: Any,
        metadata: Optional[Dict[str, Any]],
        event_emitter: Any,
    ) -> None:
        """Emit the full attachment list because v0.11.4 `files` events replace it."""
        metadata = metadata if isinstance(metadata, dict) else {}
        user_id = user.get("id") if isinstance(user, dict) else getattr(user, "id", None)
        chat_id = metadata.get("chat_id")
        message_id = metadata.get("message_id")
        session_id = metadata.get("session_id")
        conversation_id = chat_id or session_id

        # If this isn't a chat-scoped call, preserve normal single-file behavior.
        if not user_id or not conversation_id or not message_id:
            await event_emitter({
                "type": "files",
                "data": {"files": [{"type": "image", **image_file}]},
            })
            return

        scope = (str(user_id), str(conversation_id), str(message_id))
        async with self._chat_image_event_lock:
            now = time.monotonic()
            expired = [
                key for key, (updated, _) in self._chat_image_files.items()
                if now - updated > self._CHAT_IMAGE_EVENT_TTL_SECONDS
            ]
            for key in expired:
                self._chat_image_files.pop(key, None)

            _, files = self._chat_image_files.get(scope, (now, []))
            identity = image_file.get("id") or image_file.get("url")
            if not any((item.get("id") or item.get("url")) == identity for item in files):
                files = [*files, {"type": "image", **image_file}]
            files = files[-self._MAX_IMAGES_PER_CHAT_EVENT:]
            self._chat_image_files[scope] = (now, files)

            if len(self._chat_image_files) > self._MAX_CHAT_IMAGE_EVENT_CONTEXTS:
                oldest = sorted(self._chat_image_files.items(), key=lambda item: item[1][0])
                for key, _ in oldest[: len(self._chat_image_files) - self._MAX_CHAT_IMAGE_EVENT_CONTEXTS]:
                    self._chat_image_files.pop(key, None)

            # Open WebUI v0.11.4 treats each `files` event as the complete list,
            # not an append. Re-send all figures accumulated for this message.
            await event_emitter({
                "type": "files",
                "data": {"files": [dict(item) for item in files]},
            })

    async def get_paper_resource(
        self,
        file_name: str,
        doc_id: str = "",
        paper_title: str = "",
        source_offset: Optional[int] = None,
        __request__: Any = None,
        __user__: Any = None,
        __metadata__: Optional[Dict[str, Any]] = None,
        __event_emitter__: Any = None,
    ) -> str:
        """Download and attach one Sciverse image resource to the current chat.

        Use only a file_name returned by find_paper_resources or Sciverse content.
        In Open WebUI v0.11.4, save the downloaded image through its native image
        upload helper and emit a `files` event, matching image-generation behavior.
        Outside that runtime, retain the data-URI return path. PDFs and other binary
        files are reported but not attached in this image-first release.
        """
        result = await asyncio.to_thread(
            self._get_paper_resource_sync, file_name, doc_id, paper_title, source_offset
        )
        if not result.startswith("data:image/"):
            return result

        # Open WebUI's native upload/event route ensures the attachment is both
        # persisted and rendered in the chat. If invoked outside that runtime (or
        # if its internal helper is unavailable), let its generic data-URI handler
        # process the result instead.
        if __request__ is not None and __user__ is not None and __event_emitter__ is not None:
            try:
                image_file = await self._save_image_to_openwebui(
                    result,
                    file_name=self._normalize_resource_path(file_name),
                    doc_id=doc_id,
                    paper_title=paper_title,
                    source_offset=source_offset,
                    request=__request__,
                    user=__user__,
                    metadata=__metadata__,
                    event_emitter=__event_emitter__,
                )
                return json.dumps({
                    "status": "image_attached_to_chat",
                    "name": image_file.get("name"),
                    "content_type": image_file.get("content_type"),
                    "doc_id": doc_id,
                    "paper_title": self._clip(paper_title, 240),
                    "source_offset": source_offset,
                    "message": "The image was saved to Open WebUI and attached to this chat.",
                }, ensure_ascii=False)
            except Exception:
                # Do not lose the image if this Open WebUI build changes its
                # private upload helper; the v0.11.4 core handler can still accept
                # the original data URI as a fallback.
                pass
        return result

    def get_paper_context(self, doc_id: str, offset: int = 0, limit: int = 5000) -> str:
        """Read a section of a paper's source text by doc_id.

        doc_id must come from Sciverse search results. Use next_offset to request a
        later section; attribute evidence to doc_id and the returned offset range.
        """
        doc_id = (doc_id or "").strip()
        if not doc_id:
            raise ValueError("doc_id cannot be empty")
        if int(offset) < 0:
            raise ValueError("offset must be >= 0")
        if not 1 <= int(limit) <= 8000:
            raise ValueError("limit must be between 1 and 8000 characters")
        payload = self._request(
            "/content",
            params={"doc_id": doc_id, "offset": int(offset), "limit": int(limit)},
        )
        text = payload.get("text", "")
        if not isinstance(text, str):
            text = str(text)
        return json.dumps(
            {
                "doc_id": doc_id,
                "offset": int(offset),
                "chars_returned": len(text),
                "text_length": payload.get("text_length"),
                "next_offset": payload.get("next_offset"),
                "more": payload.get("more", False),
                "text": self._clip(text, 8000),
                "citation_guidance": "Attribute any evidence to this doc_id and text offset.",
            },
            ensure_ascii=False,
            indent=2,
        )

    def get_paper_relations(
        self,
        unique_id: str,
        relation: str = "REFERENCES",
        page: int = 1,
        page_size: int = 10,
    ) -> str:
        """List a page of a paper's references, citing papers, or related works.

        unique_id must come from Sciverse metadata; do not pass doc_id. Continue
        through pages using page/page_size until page equals total_pages.
        """
        unique_id = (unique_id or "").strip()
        if not unique_id:
            raise ValueError("unique_id cannot be empty")
        relation = (relation or "REFERENCES").upper()
        if relation not in {"REFERENCES", "CITATIONS", "RELATED_WORKS"}:
            raise ValueError("relation must be REFERENCES, CITATIONS, or RELATED_WORKS")
        if int(page) < 1:
            raise ValueError("page must be >= 1")
        if not 1 <= int(page_size) <= 50:
            raise ValueError("page_size must be between 1 and 50")
        payload = self._request(
            "/meta-paper-relations",
            body={
                "unique_id": unique_id,
                "relation": relation,
                "page": int(page),
                "page_size": int(page_size),
            },
        )
        items = payload.get("items", [])
        if not isinstance(items, list):
            items = []
        current_page = payload.get("page", int(page))
        total_pages = payload.get("total_pages")
        return json.dumps(
            {
                "unique_id": unique_id,
                "relation": relation,
                "items": items[: int(page_size)],
                "total_count": payload.get("total_count"),
                "page": current_page,
                "page_size": payload.get("page_size", int(page_size)),
                "total_pages": total_pages,
                "has_more": isinstance(total_pages, int) and current_page < total_pages,
            },
            ensure_ascii=False,
            indent=2,
        )

    def research_literature(
        self,
        query: str,
        max_papers: int = 5,
        year_from: Optional[int] = None,
        year_to: Optional[int] = None,
        language: str = "",
        author: str = "",
        venue: str = "",
        context_papers: int = 3,
        context_chars: int = 2400,
        sub_queries: int = 1,
    ) -> str:
        """Run a guided first-pass literature workflow in one tool call.

        Searches semantic evidence and bibliographic metadata, joins records by
        doc_id, then reads source text around the top evidence offsets for a few
        unique papers. The host chat model should compare studies, distinguish
        evidence from inference, and cite DOI/title plus doc_id/page or offset.
        This is a bounded fast pass, not an exhaustive systematic review.
        """
        query = self._validate_query(query)
        if not 1 <= int(max_papers) <= 10:
            raise ValueError("max_papers must be between 1 and 10")
        if not 0 <= int(context_papers) <= min(5, int(max_papers)):
            raise ValueError("context_papers must be between 0 and min(5, max_papers)")
        if not 500 <= int(context_chars) <= 5000:
            raise ValueError("context_chars must be between 500 and 5000")

        evidence_result = json.loads(self.search_evidence(
            query=query,
            max_results=min(20, max(8, int(max_papers) * 2)),
            year_from=year_from,
            year_to=year_to,
            language=language,
            author=author,
            venue=venue,
            sub_queries=sub_queries,
        ))
        warnings: List[str] = []
        try:
            metadata_result = json.loads(self.search_metadata(
                query=query,
                max_results=int(max_papers),
                year_from=year_from,
                year_to=year_to,
                language=language,
                author=author,
                venue=venue,
                freshness="MILD",
                impact="NONE",
            ))
        except (RuntimeError, ValueError) as exc:
            metadata_result = {"results": [], "total_count": None}
            warnings.append(f"Metadata lookup unavailable: {str(exc)[:240]}")

        metadata_by_doc = {
            str(item.get("doc_id")): item
            for item in metadata_result.get("results", [])
            if isinstance(item, dict) and item.get("doc_id")
        }
        papers: Dict[str, Dict[str, Any]] = {}
        for hit in evidence_result.get("hits", []):
            if not isinstance(hit, dict) or not hit.get("doc_id"):
                continue
            doc_id = str(hit["doc_id"])
            paper = papers.setdefault(doc_id, {
                "doc_id": doc_id,
                "metadata": metadata_by_doc.get(doc_id, {}),
                "evidence": [],
            })
            paper["evidence"].append(hit)
        for doc_id, metadata in metadata_by_doc.items():
            papers.setdefault(doc_id, {"doc_id": doc_id, "metadata": metadata, "evidence": []})

        for paper in list(papers.values())[: int(context_papers)]:
            if not paper["evidence"]:
                paper["context_note"] = "No semantic evidence offset was returned; use get_paper_context manually if needed."
                continue
            first_hit = paper["evidence"][0]
            offset = first_hit.get("offset")
            if not isinstance(offset, int) or offset < 0:
                offset = 0
            try:
                context_payload = self._request(
                    "/content",
                    params={
                        "doc_id": paper["doc_id"],
                        "offset": offset,
                        "limit": int(context_chars),
                    },
                )
                paper["context"] = {
                    "offset": offset,
                    "text": self._clip(context_payload.get("text", ""), int(context_chars)),
                    "next_offset": context_payload.get("next_offset"),
                    "more": context_payload.get("more", False),
                }
            except RuntimeError as exc:
                paper["context_note"] = f"Full-text context unavailable: {str(exc)[:200]}"

        return json.dumps(
            {
                "query": query,
                "workflow": "bounded first-pass: semantic evidence + metadata join + selected source contexts",
                "papers": list(papers.values())[: max(int(max_papers), int(context_papers))],
                "metadata_total_count": metadata_result.get("total_count"),
                "warnings": warnings,
                "synthesis_guidance": (
                    "Synthesize only from returned evidence; compare methods/populations/results, "
                    "separate inference from reported findings, note disagreements and coverage limits, "
                    "and cite title/year/DOI plus doc_id and page_no/offset."
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
