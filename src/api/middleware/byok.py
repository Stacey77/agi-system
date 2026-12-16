"""Bring-Your-Own-Key (BYOK) middleware.

Customers may supply their own LLM API key on any request via HTTP headers:

    X-OpenAI-Key: sk-...           → uses OpenAI with this key
    X-Anthropic-Key: sk-ant-...    → uses Anthropic with this key

When a key is present the middleware creates a request-scoped LLM instance and
stores it in a ContextVar so that BaseAgent._invoke_llm() picks it up
automatically.  The app-wide key (app.state.llm) is used as the fallback when
no per-request key is supplied, keeping full backwards-compatibility.

No key is ever logged or stored beyond the lifetime of the request.
"""

from __future__ import annotations

import contextvars
import logging

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp

logger = logging.getLogger(__name__)

# Request-scoped LLM instance; None means "use the app-level fallback".
_byok_llm_var: contextvars.ContextVar[object | None] = contextvars.ContextVar(
    "byok_llm", default=None
)


def get_byok_llm() -> object | None:
    """Return the per-request BYOK LLM, or None if not set for this request."""
    return _byok_llm_var.get()


class BYOKMiddleware(BaseHTTPMiddleware):
    """Extract customer-supplied LLM API keys and create a per-request LLM."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app)

    async def dispatch(self, request: Request, call_next: object) -> Response:
        openai_key = request.headers.get("X-OpenAI-Key", "").strip()
        anthropic_key = request.headers.get("X-Anthropic-Key", "").strip()

        token = None
        if openai_key or anthropic_key:
            try:
                from src.llm.provider import create_llm

                if anthropic_key:
                    llm = create_llm(provider="anthropic", api_key=anthropic_key)
                    provider_label = "anthropic"
                else:
                    llm = create_llm(provider="openai", api_key=openai_key)
                    provider_label = "openai"

                if llm is not None:
                    token = _byok_llm_var.set(llm)
                    request.state.byok_llm = llm
                    logger.debug(
                        "BYOK: request-scoped %s LLM activated", provider_label
                    )
                else:
                    logger.warning(
                        "BYOK: supplied key for %s did not produce a valid LLM "
                        "(check that the provider package is installed)",
                        provider_label,
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning("BYOK: failed to create per-request LLM: %s", exc)

        try:
            response = await call_next(request)  # type: ignore[call-arg]
        finally:
            if token is not None:
                _byok_llm_var.reset(token)

        return response
