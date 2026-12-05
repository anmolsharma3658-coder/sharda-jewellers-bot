"""Shared Gemini client helpers — model selection + sanitized error classification."""

from __future__ import annotations

import logging
import re

from google import genai
from google.genai import types

from app.config import GEMINI_API_KEY, GEMINI_MODEL, GEMINI_MODEL_FALLBACKS

logger = logging.getLogger(__name__)

_client: genai.Client | None = None
_active_model: str | None = None


def get_client() -> genai.Client | None:
    """Return a shared Gemini client, or None if GEMINI_API_KEY is missing."""
    global _client
    if not (GEMINI_API_KEY or "").strip():
        return None
    if _client is None:
        _client = genai.Client(api_key=GEMINI_API_KEY)
    return _client


def model_candidates() -> list[str]:
    """Primary model first, then unique fallbacks."""
    ordered: list[str] = []
    for name in [GEMINI_MODEL, *GEMINI_MODEL_FALLBACKS]:
        n = (name or "").strip()
        if n and n not in ordered:
            ordered.append(n)
    return ordered or ["gemini-2.5-flash", "gemini-2.0-flash"]


def classify_gemini_error(exc: BaseException) -> str:
    """Map SDK/HTTP errors to a short class safe to expose in health checks."""
    msg = str(exc) or ""
    low = msg.lower()
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if status is None:
        m = re.search(r"\b(401|402|403|404|429|500|503)\b", msg)
        status = int(m.group(1)) if m else None

    if not (GEMINI_API_KEY or "").strip():
        return "missing_api_key"
    if status in (401, 403) or "api key" in low or "permission" in low or "unauth" in low:
        return "auth_error"
    # 402 prepaid depletion must be checked before generic RESOURCE_EXHAUSTED → 429.
    if (
        status == 402
        or "prepayment credits are depleted" in low
        or "credits are depleted" in low
        or ("billing" in low and ("deplet" in low or "quota" in low or "exceed" in low))
    ):
        return "credits_depleted"
    if status == 404 or "not found" in low or "no longer available" in low:
        return "model_not_found"
    if status == 429 or "resource_exhausted" in low or ("rate" in low and "limit" in low):
        return "rate_limited"
    if status in (500, 503) or "unavailable" in low or "internal" in low:
        return "upstream_error"
    return "unknown_error"


def is_retryable_model_error(exc: BaseException) -> bool:
    """True when another model candidate might succeed.

    Prepaid depletion is often model/tier-specific — free-tier flash models can
    still work on the same key after a paid/lite model returns 402.
    """
    return classify_gemini_error(exc) in ("model_not_found", "rate_limited", "credits_depleted")


def sanitized_error_detail(exc: BaseException, limit: int = 220) -> str:
    """Short error text safe for health JSON (never includes the API key)."""
    raw = str(exc) or type(exc).__name__
    raw = re.sub(r"(?i)(api[_-]?key|Bearer)\s*[:=]\s*\S+", r"\1=***", raw)
    if GEMINI_API_KEY:
        raw = raw.replace(GEMINI_API_KEY, "***")
    raw = re.sub(r"\s+", " ", raw).strip()
    return raw[:limit]


def generate_text(
    *,
    contents: list[types.Content],
    system_instruction: str | None = None,
    temperature: float = 0.7,
    max_output_tokens: int = 1024,
) -> tuple[str, str]:
    """Call Gemini with model fallbacks.

    Returns (text, model_used). Raises the last exception if every candidate fails.
    """
    global _active_model
    client = get_client()
    if client is None:
        raise RuntimeError("GEMINI_API_KEY is not configured")

    candidates = model_candidates()
    # Prefer a model that already worked in this process
    if _active_model and _active_model in candidates:
        candidates = [_active_model] + [m for m in candidates if m != _active_model]

    last_exc: BaseException | None = None
    for model in candidates:
        try:
            response = client.models.generate_content(
                model=model,
                contents=contents,
                config=types.GenerateContentConfig(
                    system_instruction=system_instruction,
                    temperature=temperature,
                    max_output_tokens=max_output_tokens,
                ),
            )
            text = (response.text or "").strip()
            _active_model = model
            if model != GEMINI_MODEL:
                logger.info("Gemini using fallback model %s (primary was %s)", model, GEMINI_MODEL)
            return text, model
        except Exception as exc:
            last_exc = exc
            kind = classify_gemini_error(exc)
            logger.warning(
                "Gemini model %s failed (%s): %s",
                model,
                kind,
                sanitized_error_detail(exc),
            )
            if is_retryable_model_error(exc):
                continue
            raise

    assert last_exc is not None
    raise last_exc


def probe_gemini() -> dict:
    """Non-secret health probe used by /health/gemini."""
    global _active_model
    client = get_client()
    if client is None:
        return {
            "ok": False,
            "error_class": "missing_api_key",
            "api_key_configured": False,
            "primary_model": GEMINI_MODEL,
            "tried_models": [],
            "active_model": _active_model,
        }

    tried: list[str] = []
    last_class = "unknown_error"
    last_detail: str | None = None
    for model in model_candidates():
        tried.append(model)
        try:
            response = client.models.generate_content(
                model=model,
                contents=[types.Content(role="user", parts=[types.Part(text="Reply with OK")])],
                config=types.GenerateContentConfig(
                    temperature=0,
                    max_output_tokens=8,
                ),
            )
            text = (response.text or "").strip()
            _active_model = model
            return {
                "ok": bool(text),
                "error_class": None if text else "empty_response",
                "api_key_configured": True,
                "primary_model": GEMINI_MODEL,
                "tried_models": tried,
                "active_model": model,
                "sample": (text[:40] if text else None),
            }
        except Exception as exc:
            last_class = classify_gemini_error(exc)
            last_detail = sanitized_error_detail(exc)
            logger.warning("Gemini probe failed on %s (%s): %s", model, last_class, last_detail)
            if is_retryable_model_error(exc):
                continue
            break

    return {
        "ok": False,
        "error_class": last_class,
        "error_detail": last_detail,
        "api_key_configured": True,
        "primary_model": GEMINI_MODEL,
        "tried_models": tried,
        "active_model": _active_model,
    }
