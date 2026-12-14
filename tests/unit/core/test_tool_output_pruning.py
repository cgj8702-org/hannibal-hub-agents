"""Unit tests for deterministic tool-output pruning."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from webhook_agent.core.tool_output_pruning import PRUNE_MARKER, prune_tool_outputs

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def _user_event(text: str = "next") -> SimpleNamespace:
    return SimpleNamespace(
        content=SimpleNamespace(
            parts=[SimpleNamespace(text=text, function_response=None, function_call=None)]
        )
    )


def _tool_event(name: str, payload: str) -> SimpleNamespace:
    return SimpleNamespace(
        content=SimpleNamespace(
            parts=[
                SimpleNamespace(
                    text=None,
                    function_call=None,
                    function_response=SimpleNamespace(name=name, response={"result": payload}),
                )
            ]
        )
    )


def test_prune_tool_outputs_reclaims_old_large_results() -> None:
    """Stale non-protected tool outputs beyond recent turns are pruned when reclaim meets floor."""
    old_read = _tool_event("read_file", "x" * 10_000)
    old_review = _tool_event("submit_initial_review", "y" * 10_000)
    recent_read = _tool_event("read_file", "z" * 4_000)
    events = [
        _user_event("turn 1"),
        old_read,
        old_review,
        _user_event("turn 2"),
        recent_read,
        _user_event("turn 3"),
    ]

    result = prune_tool_outputs(
        events,
        protect_recent_turns=1,
        protect_token_budget=500,
        min_part_tokens=500,
        min_reclaim_tokens=1_000,
    )
    assert result.pruned_count == 1
    assert result.reclaimed_tokens >= 2_500
    assert old_read.content.parts[0].function_response.response == {"pruned": PRUNE_MARKER}
    assert old_review.content.parts[0].function_response.response == {"result": "y" * 10_000}
    assert recent_read.content.parts[0].function_response.response == {"result": "z" * 4_000}


def test_prune_tool_outputs_skips_below_reclaim_threshold() -> None:
    """History is left untouched when total reclaimable tokens are below min_reclaim_tokens."""
    old_read = _tool_event("read_file", "x" * 3_000)
    events = [_user_event("turn 1"), old_read, _user_event("turn 2"), _user_event("turn 3")]

    result = prune_tool_outputs(
        events,
        protect_recent_turns=1,
        protect_token_budget=0,
        min_part_tokens=500,
        min_reclaim_tokens=5_000,
    )
    assert result.pruned_count == 0
    assert old_read.content.parts[0].function_response.response == {"result": "x" * 3_000}


def test_prune_session_tool_outputs_env_and_missing_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prune_session_tool_outputs respects env disable flag and handles missing session safely."""
    from webhook_agent.core.tool_output_pruning import (
        PRUNE_ENABLED_ENV,
        prune_session_tool_outputs,
    )

    assert prune_session_tool_outputs(SimpleNamespace()) is None
    assert prune_session_tool_outputs(SimpleNamespace(_invocation_context=None)) is None

    events = [
        _user_event("turn 1"),
        _tool_event("read_file", "x" * 40_000),
        _user_event("turn 2"),
        _tool_event("read_file", "y" * 105_000),
        _user_event("turn 3"),
        _user_event("turn 4"),
    ]
    ctx = SimpleNamespace(
        _invocation_context=SimpleNamespace(session=SimpleNamespace(events=events))
    )

    monkeypatch.setenv(PRUNE_ENABLED_ENV, "0")
    assert prune_session_tool_outputs(ctx) is None

    monkeypatch.delenv(PRUNE_ENABLED_ENV, raising=False)
    res = prune_session_tool_outputs(ctx)
    assert res is not None
    assert res.pruned_count == 1
