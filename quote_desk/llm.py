"""Claude client: one structured-output call, pinned to US inference.

Note on temperature: Claude Sonnet 5.5 (and the API version this SDK sends,
2026-10-21) rejects `temperature`, so it is not set. Consistency comes from
structured outputs (the reply must match the JSON schema), a precise prompt,
and the code-side checks in extraction.py, which are deterministic.
"""

from __future__ import annotations

import logging
from typing import TypeVar

import anthropic
from pydantic import BaseModel

from .config import get_settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_client: anthropic.Anthropic | None = None


class LLMError(RuntimeError):
    pass


def _get_client() -> anthropic.Anthropic:
    global _client
    settings = get_settings()
    if settings.provider != "anthropic":
        raise LLMError(f"LLM_PROVIDER={settings.provider!r} is not supported yet; use 'anthropic'.")
    if _client is None:
        _client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY from the environment
    return _client


def structured_call(*, system: str, user: str, schema: type[T], max_tokens: int = 16000) -> tuple[T, str]:
    """Send one request and return (validated object, model that answered)."""
    settings = get_settings()
    client = _get_client()
    try:
        response = client.beta.messages.create(
            model=settings.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={
                "effort": settings.effort,
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(schema.model_json_schema())},
            },
            inference_geo=settings.inference_geo,
            # If a safety classifier declines, the API retries on a fallback model in the same call.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.APIStatusError as exc:
        raise LLMError(f"Claude API error {exc.status_code}: {exc.message}") from exc
    except anthropic.APIConnectionError as exc:
        raise LLMError(f"Could not reach the Claude API: {exc}") from exc

    log.info(
        "model=%s stop=%s in=%s out=%s geo=%s request=%s",
        response.model, response.stop_reason, response.usage.input_tokens,
        response.usage.output_tokens, getattr(response.usage, "inference_geo", None), response._request_id,
    )
    if response.stop_reason == "refusal":
        raise LLMError("Claude declined the request (refusal).")
    if response.stop_reason == "max_tokens":
        raise LLMError("Reply was cut off at max_tokens; the document is too long for one call.")

    text = next((b.text for b in response.content if b.type == "text"), None)
    if text is None:
        raise LLMError("Reply had no text block.")
    return schema.model_validate_json(text), response.model
