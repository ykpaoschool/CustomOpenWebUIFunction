# Sciverse Research for Open WebUI

An Open WebUI **Tool** (not a standalone model) that exposes Sciverse's text-first research workflow to an existing tool-capable chat model. The chat model remains responsible for planning, comparing evidence, and writing the final synthesis; Sciverse supplies retrieval and paper data.

## Included Sciverse APIs

- `agentic-search` via `search_evidence`: semantic evidence chunks with paper metadata and citation-location pointers.
- `meta-search` via `search_metadata`: bibliographic discovery/filters and identifiers.
- `content` via `get_paper_context`: read full-text sections by `doc_id` and offset.
- `meta-paper-relations` via `get_paper_relations`: references, citing papers, and related works by `unique_id`.

Figure/resource downloads and the beta `paper-schema` API are intentionally left for a later iteration, consistent with the initial text-only scope.

## Install

1. In Open WebUI, open **Workspace → Tools** (label/location can vary by release), create/import a tool, and paste or upload `sciverse_research.py`.
2. Review the source, enable the tool, and set `SCIVERSE_API_KEY` in the tool's administrator-controlled Valves/settings.
3. Enable this Tool for a chat or attach it to a model. Use a model that supports native tool/function calling.
4. Ask a literature question. The model can call evidence search, metadata search, full-text context, and relation lookup, then synthesize the results with source identifiers.

The API key is sent only in the `Authorization: Bearer ...` header to the fixed host `api.sciverse.space`; the host is not user-configurable. Do not put the key in chat prompts or source control.

## Secret storage

Open WebUI documents that Valve values may be stored as plaintext unless Valve encryption is enabled. For an internal deployment, set `ENABLE_VALVE_ENCRYPTION=true` and configure a persistent, protected `WEBUI_SECRET_KEY` before entering the Sciverse key. Restrict who can create/import Tools and who can edit their Valves.

## Limits and behavior

- `search_evidence` returns up to 20 chunks (default 8), clips large chunk/abstract fields, and supports optional year/language filters.
- `search_metadata` returns up to 30 metadata rows (default 10) and supports year bounds plus freshness/impact ranking.
- `get_paper_context` reads up to 8,000 characters per call. Use `next_offset` to continue.
- `get_paper_relations` supports `REFERENCES`, `CITATIONS`, and `RELATED_WORKS`.
- Errors from Sciverse are surfaced without returning the API key. No live API test is performed because this package does not include an API credential.

## Local checks

```sh
python -m unittest -v test_sciverse_research.py
```
