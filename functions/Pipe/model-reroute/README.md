# Model Reroute (OpenWebUI Pipe)

**Give selected models an automatic fallback chain: when the upstream provider returns a whitelisted error code, the request is retried against the next model, and the user is told about the switch.**

## How it works

- One manifold pipe. Every entry in `primary_models` (plus the optional mirrored connection) appears as a sub-model `<function_id>.<model_id>` in the model selector.
- Each request first goes to the primary model through OpenWebUI's native chat-completion routing — connection config, target model params and streaming are all reused, so behavior stays close to a plain connection model.
- If the result is an error whose HTTP status is in `error_codes` (or whose error text matches `error_patterns`), the next model in the chain is tried, until one succeeds or the chain is exhausted.
- On a rerouted success, a configurable notice is prepended to the reply and the message status pill shows the switch.

## How to use

1. In OpenWebUI, go to `Admin Panel` -> `Functions`, create a new Function, paste `model_reroute_pipe.py` and name it e.g. `model_reroute` (the function id becomes the sub-model prefix).
2. Set the valves:
   - `primary_models` — one model per line, `model_id | display name` (display name optional). Use the full model id as shown in `Admin Panel` -> `Models`.
   - `fallback_chains` — one line per primary model: `primary_id -> fallback1, fallback2`.
   - `error_codes` — the HTTP status whitelist (default `429, 500, 502, 503, 504`).
3. The sub-models appear in the model selector. Recommended: create a workspace model wrapping a sub-model (`Admin Panel` -> `Models`) to give end users a proper display name, capability flags, description and access control.
4. Optional: set `mirror_base_url` + `mirror_api_key` to dynamically mirror one OpenAI-compatible connection's `/models` list; filter with `mirror_include` / `mirror_exclude`.

## Valves

| Valve | Default | Meaning |
|---|---|---|
| `primary_models` | (empty) | Models to protect, `model_id \| display name`, one per line |
| `name_suffix` | ` (fallback)` | Name suffix when no display name is given |
| `fallback_chains` | (empty) | `primary_id -> fallback1, fallback2`, one line per primary |
| `error_codes` | `429, 500, 502, 503, 504` | HTTP status codes that trigger a switch |
| `error_patterns` | (empty) | Extra triggers: case-insensitive substring match on the error text |
| `notice_in_message` | `true` | Prepend a switch notice to the reply |
| `notice_template` | see file | Notice text; placeholders `{primary}` `{status}` `{fallback}` |
| `show_status` | `true` | Show switch progress on the message status pill |
| `mirror_base_url` | (empty) | Optional base URL of an OpenAI-compatible connection to mirror |
| `mirror_api_key` | (empty) | API key for the mirrored connection |
| `mirror_include` | (empty) | Mirror filter: keep ids containing these substrings |
| `mirror_exclude` | (empty) | Mirror filter: drop ids containing these substrings |

## Notes

- Fallback targets must be accessible to the user; the internal call enforces model access control unless `BYPASS_MODEL_ACCESS_CONTROL` is enabled on the server.
- The reroute calls the target model's connection directly: the target workspace model's own filters and attached knowledge are not applied (its params are).
- Only errors returned before the stream starts are retried; a failure in the middle of an already-streaming response is not.
- Direct API callers (`/api/chat/completions`) get the same reroute behavior; the status pill is a WebUI-only surface and is skipped there.
