"""Best-effort discovery of a model's context window from the inference endpoint.

The demo's local `omlx` server lists each model's context window in the non-standard
`max_model_len` field of the OpenAI-shape `GET /v1/models` response. This probe reads it
so the history compactor's budget follows the real window.

The probe returns the configured fallback on any failure: endpoint down, model not
listed, or the window field absent or null. It assumes the server is `omlx`, which
serves only the OpenAI-shape models list. The candidate keys also include Anthropic's
`max_input_tokens` and other local servers' spellings. A stock OpenAI endpoint omits the
field, so it always uses the fallback `AIVFS_CONTEXT_TOKENS`.
"""

from __future__ import annotations

import logging

import httpx

logger = logging.getLogger(__name__)

#: Context-window field names seen across API families and local servers, most
#: authoritative first. `omlx` uses `max_model_len`; Anthropic's Models API uses
#: `max_input_tokens`.
_WINDOW_KEYS = ("max_input_tokens", "max_model_len", "max_context_length", "context_length", "context_window")


def resolve_context_window(
    model: str,
    *,
    base_url: str,
    api_key: str,
    fallback: int,
) -> tuple[int, str]:
    """Return `(window_tokens, source)` for `model`, falling back to `fallback` on any failure.

    Probes the OpenAI-shape `GET {base_url}/models` list -- retrieve-by-id is not assumed,
    since the demo's server serves only the list -- and reads the first positive integer
    among `_WINDOW_KEYS` on the matching entry. `source` labels the origin for startup
    logging: `"endpoint:<key>"` on a hit, or `"fallback:<reason>"` otherwise.
    """
    try:
        response = httpx.get(
            f"{base_url.rstrip('/')}/models",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=5.0,
        )
        response.raise_for_status()
        entries = response.json().get("data", [])
    except (httpx.HTTPError, ValueError) as exc:  # network error, non-2xx, or non-JSON body
        logger.info("context_window.probe_failed error=%r fallback=%d", exc, fallback)
        return fallback, f"fallback:{type(exc).__name__}"

    entry = next((e for e in entries if e.get("id") == model), None)
    if entry is None:
        return fallback, "fallback:model-not-listed"
    for key in _WINDOW_KEYS:
        value = entry.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return value, f"endpoint:{key}"
    return fallback, "fallback:no-window-field"
