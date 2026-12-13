"""
title: Sciverse Research
author: Open WebUI Admin
description: Search Sciverse evidence and metadata, read paper text, and inspect citation relationships.
version: 0.1.0
license: MIT
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from pydantic import BaseModel, Field


class Tools:
    """Open WebUI tools that let an existing tool-capable model research with Sciverse."""

    class Valves(BaseModel):
        SCIVERSE_API_KEY: str = Field(
            default="",
            description="Administrator-managed Sciverse API key (Bearer token).",
        )

    def __init__(self) -> None:
        self.valves = self.Valves()

    _BASE_URL = "https://api.sciverse.space"
    _TIMEOUT_SECONDS = 30
    _MAX_QUERY_CHARS = 4096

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
        data = (
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            if body is not None
            else None
        )
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"

        request = Request(
            url,
            data=data,
            headers=headers,
            method="POST" if data is not None else "GET",
        )
        try:
            with urlopen(request, timeout=self._TIMEOUT_SECONDS) as response:
                raw = response.read()
        except HTTPError as exc:
            # Never return request headers or the API key to the model/user.
            try:
                error_body = json.loads(exc.read().decode("utf-8", "replace"))
            except (ValueError, AttributeError):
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

    @staticmethod
    def _validate_query(query: str) -> str:
        query = (query or "").strip()
        if not query:
            raise ValueError("query cannot be empty")
        if len(query) > Tools._MAX_QUERY_CHARS:
            raise ValueError(f"query cannot exceed {Tools._MAX_QUERY_CHARS} characters")
        return query

    @staticmethod
    def _year_filters(
        year_from: Optional[int], year_to: Optional[int]
    ) -> Dict[str, Any]:
        if year_from is not None and year_to is not None and year_from > year_to:
            raise ValueError("year_from must be less than or equal to year_to")
        if year_from is None and year_to is None:
            return {}
        bounds: Dict[str, int] = {}
        if year_from is not None:
            bounds["gte"] = int(year_from)
        if year_to is not None:
            bounds["lte"] = int(year_to)
        return {"publication_published_year": bounds}

    @staticmethod
    def _clip(value: Any, limit: int) -> Any:
        if isinstance(value, str) and len(value) > limit:
            return value[:limit] + "…[truncated]"
        return value

    def search_evidence(
        self,
        query: str,
        max_results: int = 8,
        year_from: Optional[int] = None,
        year_to: Optional[int] = None,
        language: str = "",
        sub_queries: int = 0,
    ) -> str:
        """Find citable evidence passages for a research question.

        Use this for open-ended scientific questions. Results include paper metadata,
        doc_id, chunk_id, page/offset, and passage text. This endpoint retrieves
        evidence; it does not write the final synthesis. In your answer, cite the
        supplied title/year and DOI when available, and preserve doc_id plus page or
        offset for verification. Clearly flag missing or conflicting evidence.
        Optional year and language filters narrow semantic retrieval.
        """
        query = self._validate_query(query)
        if not 1 <= int(max_results) <= 20:
            raise ValueError("max_results must be between 1 and 20")
        if not 0 <= int(sub_queries) <= 2:
            raise ValueError(
                "sub_queries must be between 0 and 2 in this initial version"
            )
        filters = self._year_filters(year_from, year_to)
        if language and language.strip():
            filters["lang"] = language.strip()[:16]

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
            "chunk_id",
            "doc_id",
            "unique_id",
            "title",
            "doi",
            "abstract",
            "chunk",
            "score",
            "source_type",
            "offset",
            "page_no",
            "author",
            "lang",
            "publication_venue_name_unified",
            "publication_venue_type",
            "publication_published_date",
            "publication_published_year",
            "citation_count",
            "influential_citation_count",
            "primary_topic",
            "primary_topic_domain",
        )
        compact_hits: List[Dict[str, Any]] = []
        for hit in hits[: int(max_results)]:
            if not isinstance(hit, dict):
                continue
            item = {
                key: hit[key] for key in fields if key in hit and hit[key] is not None
            }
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
        query: str,
        max_results: int = 10,
        year_from: Optional[int] = None,
        year_to: Optional[int] = None,
        freshness: str = "MILD",
        impact: str = "NONE",
    ) -> str:
        """Search paper-level metadata for title/DOI lookup and structured filtering.

        Use this for exact-title or DOI discovery, publication/year filters, or when
        you need unique_id for a citation/reference lookup. For text evidence, follow
        with search_evidence using the same question and (when useful) the returned
        doc_id values.
        """
        query = self._validate_query(query)
        if not 1 <= int(max_results) <= 30:
            raise ValueError("max_results must be between 1 and 30")
        filters = []
        bounds = self._year_filters(year_from, year_to).get(
            "publication_published_year", {}
        )
        if "gte" in bounds:
            filters.append(
                {
                    "field": "publication_published_year",
                    "operator": "FILTER_OP_GTE",
                    "value": bounds["gte"],
                }
            )
        if "lte" in bounds:
            filters.append(
                {
                    "field": "publication_published_year",
                    "operator": "FILTER_OP_LTE",
                    "value": bounds["lte"],
                }
            )
        freshness = (freshness or "NONE").upper()
        impact = (impact or "NONE").upper()
        if freshness not in {"NONE", "MILD", "STRONG"}:
            raise ValueError("freshness must be NONE, MILD, or STRONG")
        if impact not in {"NONE", "MILD", "STRONG"}:
            raise ValueError("impact must be NONE, MILD, or STRONG")
        payload = self._request(
            "/meta-search",
            body={
                "collection": "papers",
                "query": query,
                "filters": filters,
                "page": 1,
                "page_size": int(max_results),
                "freshness_boost": freshness,
                "impact_boost": impact,
            },
        )
        results = payload.get("results", [])
        if not isinstance(results, list):
            results = []
        fields = (
            "doc_id",
            "unique_id",
            "title",
            "abstract",
            "doi",
            "author",
            "language",
            "publication_published_year",
            "publication_published_date",
            "publication_venue_name_unified",
            "publication_venue_type",
            "citation_count",
            "influential_citation_count",
            "fwci",
            "type",
            "access_is_oa",
            "access_oa_status",
            "access_oa_url",
        )
        compact_results: List[Dict[str, Any]] = []
        for result in results[: int(max_results)]:
            if not isinstance(result, dict):
                continue
            item = {
                key: result[key]
                for key in fields
                if key in result and result[key] is not None
            }
            if "abstract" in item:
                item["abstract"] = self._clip(item["abstract"], 900)
            if isinstance(item.get("author"), list) and len(item["author"]) > 8:
                item["author"] = item["author"][:8] + ["…"]
            compact_results.append(item)
        return json.dumps(
            {
                "query": query,
                "total_count": payload.get("total_count"),
                "results": compact_results,
                "citation_guidance": (
                    "Use unique_id for meta-paper-relations; use doc_id for content. "
                    "Do not confuse these identifiers."
                ),
            },
            ensure_ascii=False,
            indent=2,
        )

    def get_paper_context(self, doc_id: str, offset: int = 0, limit: int = 5000) -> str:
        """Read a section of a paper's source text by doc_id.

        doc_id must come from Sciverse search results. Use the returned next_offset
        to request a later section; cite the doc_id and offset range in the answer.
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
                "chars_returned": payload.get("chars_returned", len(text)),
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
        page_size: int = 10,
    ) -> str:
        """List a paper's references, citing papers, or related works.

        unique_id must come from meta-search/Sciverse metadata (for DOI records it
        commonly looks like paper:10.xxxx/...). Do not pass doc_id here.
        relation is REFERENCES, CITATIONS, or RELATED_WORKS.
        """
        unique_id = (unique_id or "").strip()
        if not unique_id:
            raise ValueError("unique_id cannot be empty")
        relation = (relation or "REFERENCES").upper()
        if relation not in {"REFERENCES", "CITATIONS", "RELATED_WORKS"}:
            raise ValueError("relation must be REFERENCES, CITATIONS, or RELATED_WORKS")
        if not 1 <= int(page_size) <= 30:
            raise ValueError("page_size must be between 1 and 30")
        payload = self._request(
            "/meta-paper-relations",
            body={
                "unique_id": unique_id,
                "relation": relation,
                "page": 1,
                "page_size": int(page_size),
            },
        )
        return json.dumps(
            {
                "unique_id": unique_id,
                "relation": relation,
                "items": (
                    payload.get("items", [])[: int(page_size)]
                    if isinstance(payload.get("items", []), list)
                    else []
                ),
                "total_count": payload.get("total_count"),
            },
            ensure_ascii=False,
            indent=2,
        )
