"""Unit tests for webhook_agent.review.writeback_policy."""

from __future__ import annotations

import pytest

from webhook_agent.review.writeback_policy import (
    CommentRateLimiter,
    _is_formal_review_eligible,
    _review_lock,
    evaluate_writeback_policy,
    is_automatic_pr_review_enabled,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_comment_rate_limiter_enforces_window() -> None:
    """CommentRateLimiter blocks after max_comments within the window."""
    limiter = CommentRateLimiter(max_comments=2, window_seconds=60.0)
    assert limiter.is_allowed("owner/repo#1") is True
    limiter.record("owner/repo#1")
    assert limiter.is_allowed("owner/repo#1") is True
    limiter.record("owner/repo#1")
    assert limiter.is_allowed("owner/repo#1") is False


def test_is_automatic_pr_review_enabled_and_formal_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Formal review eligibility respects env toggle and third-party bot comments."""
    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "true")
    assert is_automatic_pr_review_enabled() is True
    assert _is_formal_review_eligible("pull_request.opened") is True
    assert _is_formal_review_eligible("issue_comment.created", "/review") is True
    assert _is_formal_review_eligible("issue_comment.created", "@coderabbitai /review") is False

    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "false")
    assert is_automatic_pr_review_enabled() is False
    assert _is_formal_review_eligible("pull_request.opened") is False


def test_review_lock_returns_same_lock_per_target() -> None:
    """_review_lock returns a stable lock per target_key."""
    lock1 = _review_lock("owner/repo#99")
    lock2 = _review_lock("owner/repo#99")
    lock3 = _review_lock("owner/repo#100")
    assert lock1 is lock2
    assert lock1 is not lock3


def test_evaluate_writeback_policy_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """evaluate_writeback_policy delegates Mode.IGNORE and checks closed PR / mutations / dry_run."""
    monkeypatch.setenv("ALLOW_AUTOMATED_MUTATIONS", "1")

    res_bot = evaluate_writeback_policy(
        {
            "canonical": "pull_request.opened",
            "sender": {"login": "hannibal-hub-agents[bot]"},
        },
        dry_run=True,
        trace_id="abcd",
    )
    assert res_bot is not None and res_bot[0].success is False

    res_ping = evaluate_writeback_policy(
        {"canonical": "ping", "sender": {"login": "human"}},
        dry_run=True,
        trace_id="abcd",
    )
    assert res_ping is not None and "read-only" in res_ping[0].detail

    res_closed = evaluate_writeback_policy(
        {
            "canonical": "pull_request.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "human"},
            "raw_payload": {"pull_request": {"number": 1, "state": "closed"}},
        },
        dry_run=False,
        trace_id="abcd",
    )
    assert res_closed is not None and res_closed[0].tool == "skip_closed_pr"

    monkeypatch.setenv("ALLOW_AUTOMATED_MUTATIONS", "0")
    res_disabled = evaluate_writeback_policy(
        {
            "canonical": "pull_request.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "human"},
            "raw_payload": {"pull_request": {"number": 1, "state": "open"}},
        },
        dry_run=False,
        trace_id="abcd",
    )
    assert res_disabled is not None and res_disabled[0].success is False

    monkeypatch.setenv("ALLOW_AUTOMATED_MUTATIONS", "1")
    assert (
        evaluate_writeback_policy(
            {
                "canonical": "pull_request.opened",
                "repository": {"full_name": "owner/repo"},
                "sender": {"login": "human"},
                "raw_payload": {"pull_request": {"number": 1, "state": "open"}},
            },
            dry_run=False,
            trace_id="abcd",
        )
        is None
    )
