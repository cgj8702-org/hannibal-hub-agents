"""Model chain routing, capacity ordering, dynamic event selection, and transient error detection.

Extracted from webhook_agent.py as Phase 1 of codebase modularization.
"""

from __future__ import annotations

import logging
import os
from typing import Any

from google.genai.errors import ClientError as GenAIClientError
from google.genai.errors import ServerError as GenAIServerError

from webhook_agent.models.depleted_registry import (
    FirestoreDepletedModelRegistry as DepletedModelRegistry,
)
from webhook_agent.models.depleted_registry import (
    firestore_depleted_registry as _DEPLETED_MODEL_REGISTRY,
)
from webhook_agent.models.rate_limiter import (
    _resolve_tier,
    get_active_api_key,
)

logger = logging.getLogger("webhook_agent.models.model_chain")

__all__ = [
    "_DEPLETED_MODEL_REGISTRY",
    "DepletedModelRegistry",
    "_is_non_retryable_client_error",
    "_is_transient_error",
    "get_active_model",
    "get_model_chain",
    "get_review_model_chain",
    "is_gemini_3_plus",
]

# ---------------------------------------------------------------------------
# Chain Resolution & Event Selection
# ---------------------------------------------------------------------------

FREE_TIER_REVIEW_CHAIN: list[str] = [
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]

FREE_TIER_DEFAULT_CHAIN: list[str] = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.7-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash",
]

_DOCS_ONLY_EXTENSIONS: tuple[str, ...] = (
    ".md",
    ".markdown",
    ".txt",
    ".rst",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
)

_FORMAL_REVIEW_CANONICALS: frozenset[str] = frozenset(
    {
        "pull_request.opened",
        "pull_request.synchronize",
        "pull_request.reopened",
        "pull_request.ready_for_review",
        "pull_request_review_requested",
    }
)

PAID_TIER_DEFAULT_CHAIN: list[str] = [
    "gemini-3.1-flash-lite",
    "gemini-3.5-flash-lite",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.7-flash",
    "gemini-3.5-flash",
]

# Heavy payload threshold for 4M TPM high-throughput routing
PAYLOAD_HEAVY_THRESHOLD_TOKENS = 50000

# Gemma Free Tier input tokens ceiling (hard quota: 16k TPM; 10k gives a safety buffer)
GEMMA_FREE_TIER_MAX_INPUT_TOKENS = 10000

# Escalation keywords for deep reasoning / audit fallback
DEEP_REASONING_KEYWORDS: tuple[str, ...] = (
    "/deep",
    "/audit",
    "/reason",
)


def _resolve_chain_for_mode(
    estimated_tokens: int | None = None,
    *,
    for_review: bool = False,
) -> list[str]:
    """Resolve candidate model fallback chain for general or formal-review execution."""
    active_tier = _resolve_tier()
    if active_tier == "paid":
        default_primary = "gemini-3.5-flash" if for_review else "gemini-3.1-flash-lite"
        default_chain = list(PAID_TIER_DEFAULT_CHAIN)
    else:
        default_primary = "gemini-3.7-flash" if for_review else "gemini-3.1-flash-lite"
        default_chain = list(FREE_TIER_REVIEW_CHAIN if for_review else FREE_TIER_DEFAULT_CHAIN)
        if estimated_tokens is None or estimated_tokens <= GEMMA_FREE_TIER_MAX_INPUT_TOKENS:
            default_chain.extend(
                [
                    os.environ.get("GEMMA_HEAVY_MODEL", "gemma-4-31b-it"),
                    os.environ.get("GEMMA_FALLBACK_MODEL", "gemma-4-26b-a4b-it"),
                ]
            )

    # Support PRIMARY_MODEL with fallback to legacy GEMMA_MODEL
    raw_primary = os.environ.get(
        "PRIMARY_MODEL",
        os.environ.get("GEMMA_MODEL", default_primary),
    )
    clean_primary = raw_primary.strip() if raw_primary else ""
    if clean_primary.startswith("models/"):
        clean_primary = clean_primary.removeprefix("models/").strip()
    primary = clean_primary or default_primary

    # 3.8 is EXCLUSIVELY for deep reasoning; remove from general chain
    chain = [primary] + [m for m in default_chain if m != primary and m != "gemini-3.8-flash"]
    deduped = list(dict.fromkeys(chain))

    # Strict token-aware filter: if on free tier and payload > 10k tokens, never include Gemma
    if (
        active_tier == "free"
        and estimated_tokens is not None
        and estimated_tokens > GEMMA_FREE_TIER_MAX_INPUT_TOKENS
    ):
        deduped = [m for m in deduped if "gemma" not in m.lower()]

    # On paid tier with heavy payloads, guarantee 4M TPM models lead the chain
    if (
        active_tier == "paid"
        and estimated_tokens is not None
        and estimated_tokens > PAYLOAD_HEAVY_THRESHOLD_TOKENS
    ):
        # These are the specific models known to have 4M TPM on Paid Tier
        high_tpm_models = {"gemini-3.1-flash-lite", "gemini-3.5-flash-lite"}
        high_tpm_leaders = [m for m in deduped if m in high_tpm_models]
        rest = [m for m in deduped if m not in high_tpm_leaders]
        deduped = high_tpm_leaders + rest

    available = _DEPLETED_MODEL_REGISTRY.filter_chain(deduped)
    final_chain = available if available else deduped
    logger.debug(
        "Resolved %s%s model chain (tokens=%s): %s",
        active_tier,
        " [review]" if for_review else "",
        estimated_tokens,
        final_chain,
    )
    return final_chain


def get_model_chain(
    estimated_tokens: int | None = None,
    *,
    for_review: bool = False,
) -> list[str]:
    """Build ordered list of fallback models sorted by capacity, TPM bandwidth, and tier."""
    return _resolve_chain_for_mode(estimated_tokens=estimated_tokens, for_review=for_review)


def get_review_model_chain(estimated_tokens: int | None = None) -> list[str]:
    """Build ordered fallback chain prioritizing reasoning-capable Flash models for code reviews."""
    return _resolve_chain_for_mode(estimated_tokens=estimated_tokens, for_review=True)


def _is_docs_only_payload(raw: Any) -> bool:
    """Return True when changed_files is non-empty and all modified files are docs or binary assets."""
    if not isinstance(raw, dict):
        return False
    changed = raw.get("changed_files")
    if not isinstance(changed, list) or not changed:
        return False
    return all(str(path).lower().endswith(_DOCS_ONLY_EXTENSIONS) for path in changed)


def _select_model_for_event(event_data: dict[str, Any]) -> str:
    """Select appropriate model based on event type, active tier, and content commands.

    On Free Tier, formal code reviews default to gemini-3.7-flash (cascading through
    3.6-flash and 3.5-flash) while docs-only PRs, plain mentions, and lifecycle events
    stay on gemini-3.5-flash-lite to conserve Flash RPD quota.
    On Paid Tier, formal code reviews use gemini-3.5-flash (or 3.8-flash on heavy diffs),
    and routine events default to gemini-3.5-flash-lite.
    """
    active_tier = _resolve_tier()
    raw = event_data.get("raw_payload", {})
    docs_only = _is_docs_only_payload(raw)
    explicit_primary = os.environ.get("PRIMARY_MODEL") or os.environ.get("GEMMA_MODEL")

    default_primary = "gemini-3.5-flash" if active_tier == "paid" else "gemini-3.5-flash-lite"
    default_review_primary = (
        "gemini-3.5-flash"
        if active_tier == "paid"
        else ("gemini-3.5-flash-lite" if docs_only else "gemini-3.7-flash")
    )
    default_lightweight = "gemini-3.5-flash-lite"

    primary = explicit_primary or default_primary
    review_primary = explicit_primary or default_review_primary
    lightweight = os.environ.get(
        "LIGHTWEIGHT_MODEL",
        os.environ.get("GEMMA_LIGHTWEIGHT_MODEL", default_lightweight),
    )

    from webhook_agent.constants import ENABLE_DYNAMIC_MODEL_ROUTING as DEFAULT_ROUTING

    is_formal_review = False
    routing_enabled = os.environ.get("ENABLE_DYNAMIC_MODEL_ROUTING", DEFAULT_ROUTING)
    if routing_enabled not in ("1", "true", "True"):
        target = primary
    else:
        canonical = event_data.get("canonical", "")
        pr_diff_text = str(raw.get("pr_diff") or "") if isinstance(raw, dict) else ""
        est_diff_tokens = len(pr_diff_text) // 4 if pr_diff_text else 0

        if canonical in _FORMAL_REVIEW_CANONICALS:
            is_formal_review = not docs_only
            if active_tier == "paid" and est_diff_tokens > PAYLOAD_HEAVY_THRESHOLD_TOKENS:
                target = "gemini-3.8-flash"
            else:
                target = review_primary
        elif canonical.startswith(("issue_comment.", "pull_request_review_comment.")):
            comment_body = ""
            if isinstance(raw, dict) and isinstance(raw.get("comment"), dict):
                comment_body = raw["comment"].get("body") or ""

            from webhook_agent.core.commands import has_review_slash_command

            cb_lower = comment_body.lower()
            if any(kw in cb_lower for kw in DEEP_REASONING_KEYWORDS):
                deep_primary = "gemini-2.5-pro" if active_tier == "paid" else "gemini-3.8-flash"
                target = os.environ.get("DEEP_REASONING_MODEL", deep_primary)
            elif has_review_slash_command(comment_body):
                is_formal_review = not docs_only
                target = review_primary
            elif "@hannibal-hub-agents" in cb_lower:
                target = primary
            else:
                target = lightweight
        else:
            target = lightweight

    if _DEPLETED_MODEL_REGISTRY.is_depleted(target):
        if is_formal_review:
            try:
                chain = get_model_chain(for_review=True)
            except TypeError:
                chain = get_model_chain()
        else:
            chain = get_model_chain()
        target = chain[0] if chain else target

    return target


def get_active_model(event_data: dict[str, Any] | None = None) -> str:
    """Return default active model name for the agent, using dynamic model routing and depletion registry."""
    if event_data is not None:
        return _select_model_for_event(event_data)
    chain = get_model_chain()
    if chain:
        return chain[0]
    default_primary = "gemini-3.5-flash" if _resolve_tier() == "paid" else "gemini-3.5-flash-lite"
    return os.environ.get(
        "PRIMARY_MODEL",
        os.environ.get("GEMMA_MODEL", default_primary),
    )


def _get_model_tpm_limit(model: str = "default", tier: str | None = None) -> int:
    """Reads TPM limit for model and tier from gemini_models.json."""
    active_tier = tier or _resolve_tier()
    target_model = model if model and model != "default" else get_active_model()
    try:
        import json
        from pathlib import Path

        candidates = [
            Path(__file__).resolve().parents[1] / "assets" / "registries" / "gemini_models.json",
            Path(__file__).resolve().parents[2] / "assets" / "registries" / "gemini_models.json",
            Path(__file__).resolve().parents[3] / "assets" / "registries" / "gemini_models.json",
        ]
        registry_path = next((p for p in candidates if p.exists()), candidates[0])
        if registry_path.exists():
            data = json.loads(registry_path.read_text(encoding="utf-8"))
            full_key = (
                target_model if target_model.startswith("models/") else f"models/{target_model}"
            )
            for m in data.get("models", []):
                if isinstance(m, dict) and m.get("name") in (target_model, full_key):
                    rate_limits = m.get("rate_limits", {})
                    tier_data = rate_limits.get(active_tier, {})
                    if isinstance(tier_data, dict):
                        tpm_val = tier_data.get("tpm", 0)
                        if isinstance(tpm_val, (int, float)) and tpm_val > 0:
                            return int(tpm_val)
    except Exception as err:
        logger.debug("Failed reading registry TPM limits, using fallback: %s", err)
    return 15000 if active_tier == "free" else 100000


def _count_tokens_exact(text: str, model: str | None = None) -> int:
    """Uses Google GenAI free count_tokens API method with proper active key, model, and tier."""
    if not text:
        return 0
    active_key = get_active_api_key()
    if not active_key:
        return len(text) // 4

    target_model = model if model and model != "default" else get_active_model()
    try:
        from google import genai

        client = genai.Client(api_key=active_key)
        resp = client.models.count_tokens(model=target_model, contents=text)
        if resp is not None and resp.total_tokens is not None:
            return int(resp.total_tokens)
    except Exception as err:
        logger.debug("count_tokens API call failed, using heuristic: %s", err)
    return max(1, len(text) // 4)


_NON_RETRYABLE_CLIENT_MSG_MARKERS: tuple[str, ...] = (
    "spend cap",
    "permission_denied",
    "api_key_invalid",
    "api key not valid",
)


def _is_non_retryable_client_error(error: BaseException) -> bool:
    """Return True for 4xx client/billing/permission errors that must not trigger failover or depletion."""
    curr: BaseException | None = error
    visited: set[int] = set()
    while curr is not None and id(curr) not in visited:
        visited.add(id(curr))
        err_type = type(curr).__name__.lower()
        code = getattr(curr, "code", None)
        if not isinstance(code, int):
            code = getattr(curr, "status_code", None)
        if isinstance(curr, GenAIClientError) or "clienterror" in err_type:
            if isinstance(code, int) and 400 <= code < 500 and code not in (408, 429):
                return True
        elif (
            isinstance(curr, GenAIServerError)
            and isinstance(code, int)
            and 400 <= code < 500
            and code not in (408, 429)
        ):
            return True

        err_str = str(curr).lower()
        if any(marker in err_str for marker in _NON_RETRYABLE_CLIENT_MSG_MARKERS):
            return True
        curr = getattr(curr, "__cause__", None) or getattr(curr, "__context__", None)
    return False


def _is_transient_error(error: Exception) -> bool:
    """Check if an error is transient and should be retried.

    Transient errors include server unavailability (503), rate limiting (429),
    RESOURCE_EXHAUSTED errors, TPM/quota limit fast-fails, per-call timeouts,
    and other temporary issues. Non-retryable 4xx client/billing errors (such
    as 400 BAD_REQUEST or 403 PERMISSION_DENIED / spend cap) return False.
    """
    if _is_non_retryable_client_error(error):
        return False
    if isinstance(error, TimeoutError):
        return True
    if isinstance(error, GenAIServerError):
        error_code = getattr(error, "code", None)
        return error_code in (503, 500, 429, 502, 504)
    if isinstance(error, GenAIClientError):
        client_code = getattr(error, "code", None)
        if isinstance(client_code, int):
            return client_code in (429, 408)
    err_str = str(error).lower()
    err_type = type(error).__name__.lower()
    return (
        "429" in err_str
        or "503" in err_str
        or "unavailable" in err_str
        or "high demand" in err_str
        or "resource_exhausted" in err_str
        or "resourceexhausted" in err_type
        or "tpm limit" in err_str
        or "quota" in err_str
        or "rate limit" in err_str
        or "servererror" in err_type
        or "ratelimitexceedederror" in err_type
    )


def is_gemini_3_plus(model_name: str | None) -> bool:
    """Check if a model is Gemini 3+ and supports explicit context caching.

    Gemma models (e.g. gemma-4-31b-it) and pre-Gemini-3 models do not support
    context caching. Context caching must only be enabled for Gemini 3+ models.
    """
    if not model_name:
        return False
    clean = model_name.replace("models/", "").strip().lower()
    if "gemma" in clean:
        return False
    import re

    match = re.search(r"gemini-(\d+(?:\.\d+)?)", clean)
    if match:
        try:
            version = float(match.group(1))
            return version >= 3.0
        except ValueError:
            return False
    return False
