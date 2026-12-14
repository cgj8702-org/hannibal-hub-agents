"""Deterministic, no-LLM pruning of stale tool-result bodies."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("webhook_agent.core.tool_output_pruning")

PRUNE_MARKER = "[output pruned to reclaim context - re-run the tool if needed]"
PRUNE_ENABLED_ENV = "WEBHOOK_PRUNE_TOOL_OUTPUTS"
PROTECTED_TOOLS = frozenset({"review", "submit_initial_review", "submit_sync_review"})

DEFAULT_PROTECT_RECENT_TURNS = 2
DEFAULT_PROTECT_TOKEN_BUDGET = 25_000
DEFAULT_MIN_PART_TOKENS = 500
DEFAULT_MIN_RECLAIM_TOKENS = 8_000


@dataclass(frozen=True)
class PruneResult:
    """Summary of a tool-output pruning pass."""

    pruned_count: int
    reclaimed_tokens: int


def _estimate_tokens(value: object) -> int:
    return len(str(value)) // 4


def _is_user_turn(event: Any) -> bool:
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None)
    if not parts:
        return False
    return any(getattr(p, "text", None) for p in parts) and not any(
        getattr(p, "function_response", None) or getattr(p, "function_call", None) for p in parts
    )


def _already_pruned(response: object) -> bool:
    return isinstance(response, dict) and response.get("pruned") == PRUNE_MARKER


def prune_tool_outputs(
    events: list[Any],
    *,
    protect_recent_turns: int = DEFAULT_PROTECT_RECENT_TURNS,
    protect_token_budget: int = DEFAULT_PROTECT_TOKEN_BUDGET,
    min_part_tokens: int = DEFAULT_MIN_PART_TOKENS,
    min_reclaim_tokens: int = DEFAULT_MIN_RECLAIM_TOKENS,
) -> PruneResult:
    """Zero large, stale tool-result bodies in place when reclaim meets threshold."""
    candidates: list[tuple[Any, int, int]] = []
    turns_seen = 0
    protected_tokens = 0

    for event in reversed(events):
        if _is_user_turn(event):
            turns_seen += 1
        content = getattr(event, "content", None)
        parts = getattr(content, "parts", None)
        if not parts:
            continue
        for idx, part in enumerate(parts):
            fr = getattr(part, "function_response", None)
            if fr is None:
                continue
            response = getattr(fr, "response", None)
            if response is None or _already_pruned(response):
                continue
            tokens = _estimate_tokens(response)
            if turns_seen <= protect_recent_turns:
                protected_tokens += tokens
                continue
            if protected_tokens < protect_token_budget:
                protected_tokens += tokens
                continue
            if (getattr(fr, "name", None) or "") in PROTECTED_TOOLS:
                continue
            if tokens < min_part_tokens:
                continue
            candidates.append((event, idx, tokens))

    reclaimable = sum(t for _, _, t in candidates)
    if reclaimable < min_reclaim_tokens:
        return PruneResult(pruned_count=0, reclaimed_tokens=0)

    for event, idx, _ in candidates:
        part = event.content.parts[idx]
        part.function_response.response = {"pruned": PRUNE_MARKER}

    return PruneResult(pruned_count=len(candidates), reclaimed_tokens=reclaimable)


def prune_session_tool_outputs(callback_context: Any) -> PruneResult | None:
    """Prune stale tool outputs from the active session if enabled."""
    if os.environ.get(PRUNE_ENABLED_ENV, "1") == "0":
        return None
    try:
        inv = getattr(callback_context, "_invocation_context", None)
        session = getattr(inv, "session", None)
        events = getattr(session, "events", None)
        if not events:
            return None
        result = prune_tool_outputs(events)
        if result.pruned_count:
            logger.info(
                "Pruned %d stale tool output(s), ~%d tokens reclaimed",
                result.pruned_count,
                result.reclaimed_tokens,
            )
        return result
    except Exception as exc:
        logger.warning("Non-fatal error during tool-output pruning: %s", exc)
        return None
