"""Unit tests for the webhook_agent.events package (event_filter and tier1_router)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from webhook_agent.events import (
    SUPPRESSED_EVENT_NAMES,
    SUPPRESSED_PR_METADATA_ACTIONS,
    Tier1Status,
    filter_tier_0,
    handle_ci_completed,
    handle_tier_1_programmatic,
    is_actionable_issue_opened,
    review_if_ci_green,
    route_event,
    should_process_event,
)
from webhook_agent.review.ci_gate import CIState

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_events_reexports():
    """Verify webhook_agent.events cleanly re-exports all filter and router symbols."""
    assert "check_suite" in SUPPRESSED_EVENT_NAMES
    assert "labeled" in SUPPRESSED_PR_METADATA_ACTIONS
    assert Tier1Status.TERMINAL.value == "terminal"
    assert Tier1Status.ADVANCE.value == "advance"


def test_route_event_canonical_mappings():
    """Verify route_event maps GitHub event tuples to canonical strings."""
    assert route_event({"event_name": "ping"}) == "ping"
    assert route_event({"event_name": "push"}) == "push"
    assert route_event({"event_name": "pull_request", "action": "opened"}) == "pull_request.opened"
    assert (
        route_event({"event_name": "pull_request", "action": "synchronize"})
        == "pull_request.synchronize"
    )
    assert route_event({"event_name": "pull_request", "action": "closed"}) == "pull_request.closed"
    assert (
        route_event({"event_name": "pull_request", "action": "ready_for_review"})
        == "pull_request.ready_for_review"
    )
    assert (
        route_event({"event_name": "issue_comment", "action": "created"}) == "issue_comment.created"
    )
    assert (
        route_event({"event_name": "pull_request_review_comment", "action": "created"})
        == "pull_request_review_comment.created"
    )
    assert (
        route_event({"event_name": "pull_request", "action": "review_requested"})
        == "pull_request_review_requested"
    )
    assert route_event({"event_name": "custom", "action": "fired"}) == "custom.fired"
    assert route_event({"event_name": "custom"}) == "unknown"


def test_is_actionable_issue_opened_rules():
    """Verify is_actionable_issue_opened only accepts targeted or command-driven issues."""
    # Partner bot
    assert is_actionable_issue_opened({"sender": {"login": "cline-cloud"}}) is True

    # Bot mention
    assert (
        is_actionable_issue_opened(
            {"raw_payload": {"issue": {"title": "Help", "body": "cc @hannibal-hub-agents"}}}
        )
        is True
    )

    # Slash command
    assert (
        is_actionable_issue_opened(
            {"raw_payload": {"issue": {"title": "Triage request", "body": "/triage please"}}}
        )
        is True
    )

    # Untargeted bug report (should drop)
    assert (
        is_actionable_issue_opened(
            {"raw_payload": {"issue": {"title": "Bug in parser", "body": "Parser crashed on EOF"}}}
        )
        is False
    )


def test_filter_tier_0_duplicate_and_bot_events():
    """Verify filter_tier_0 drops duplicate deliveries and bot loops."""
    # Duplicate delivery
    drop, reason = filter_tier_0({"delivery_id": "del-123"}, processed_deliveries={"del-123": None})
    assert drop is True
    assert "duplicate" in reason

    # Bot sender
    drop, reason = filter_tier_0(
        {"delivery_id": "del-456", "sender": {"login": "hannibal-hub-agents[bot]"}}
    )
    assert drop is True
    assert "bot event" in reason

    # Push event
    drop, reason = filter_tier_0({"delivery_id": "del-789", "event_name": "push"})
    assert drop is True
    assert "push" in reason

    # Suppressed metadata action
    drop, reason = filter_tier_0(
        {
            "delivery_id": "del-999",
            "event_name": "pull_request",
            "action": "labeled",
            "sender": {"login": "developer"},
        }
    )
    assert drop is True
    assert "metadata" in reason


def test_tier1_router_base_branch_sync():
    """Verify handle_tier_1_programmatic terminates on base branch merge syncs."""
    gh = MagicMock()
    payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "pull_request": {
                "number": 101,
                "base": {"ref": "main"},
                "head": {"sha": "abc1234"},
            }
        },
    }
    with patch("webhook_agent.events.tier1_router.is_base_branch_merge_sync", return_value=True):
        status = handle_tier_1_programmatic(gh, payload, "pull_request.synchronize", "del-101")
        assert status == Tier1Status.TERMINAL


def test_tier1_router_ci_completed_dispatch():
    """Verify handle_tier_1_programmatic invokes CI completed handler on check_suite.completed."""
    gh = MagicMock()
    payload = {
        "repository": {"full_name": "owner/repo"},
        "raw_payload": {
            "repository": {"full_name": "owner/repo"},
            "check_suite": {"head_sha": "abc1234", "conclusion": "success"},
        },
    }
    mock_ci_handler = MagicMock()
    status = handle_tier_1_programmatic(
        gh,
        payload,
        "check_suite.completed",
        "del-202",
        handle_ci_completed_fn=mock_ci_handler,
    )
    assert status == Tier1Status.TERMINAL
    assert mock_ci_handler.called


def test_tier1_router_failing_ci_gate_terminates():
    """Verify handle_tier_1_programmatic terminates when CI is failing on a gated event."""
    gh = MagicMock()
    payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": "pull_request.opened",
        "raw_payload": {
            "pull_request": {
                "number": 102,
                "state": "open",
                "head": {"sha": "abc1234"},
            }
        },
    }
    with (
        patch("webhook_agent.events.tier1_router.is_ci_gate_enabled", return_value=True),
        patch("webhook_agent.events.tier1_router.evaluate_ci", return_value=CIState.FAIL),
    ):
        status = handle_tier_1_programmatic(gh, payload, "pull_request.opened", "del-303")
        assert status == Tier1Status.TERMINAL


@pytest.mark.parametrize(
    "canonical",
    ["pull_request_review_requested", "pull_request.review_requested"],
)
def test_tier1_router_review_requested_respects_auto_review_gate(canonical: str):
    """Both underscore and dotted review_requested canonicals obey ENABLE_AUTOMATIC_PR_REVIEWS."""
    gh = MagicMock()
    payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": canonical,
        "raw_payload": {
            "pull_request": {
                "number": 103,
                "state": "open",
                "head": {"sha": "abc1234"},
            }
        },
    }
    with patch(
        "webhook_agent.events.tier1_router.is_automatic_pr_review_enabled",
        return_value=False,
    ):
        status = handle_tier_1_programmatic(gh, payload, canonical, "del-rr-disabled")
        assert status == Tier1Status.TERMINAL


@pytest.mark.parametrize(
    "canonical",
    ["pull_request_review_requested", "pull_request.review_requested"],
)
def test_tier1_router_review_requested_checks_duplicate_review_gate(canonical: str):
    """Both review_requested canonicals run live_pr duplicate-review gating when auto-review is on."""
    gh = MagicMock()
    live_pr = MagicMock()
    live_pr.state = "open"
    live_pr.head.sha = "abc1234"
    gh.get_repo.return_value.get_pull.return_value = live_pr
    payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": canonical,
        "raw_payload": {
            "pull_request": {
                "number": 104,
                "state": "open",
                "head": {"sha": "abc1234"},
            }
        },
    }
    with (
        patch(
            "webhook_agent.events.tier1_router.is_automatic_pr_review_enabled",
            return_value=True,
        ),
        patch(
            "webhook_agent.events.tier1_router.evaluate_dependency_fast_path",
            return_value=False,
        ),
    ):
        with patch(
            "webhook_agent.events.tier1_router.last_bot_review_sha",
            return_value=(True, "abc1234"),
        ):
            status = handle_tier_1_programmatic(gh, payload, canonical, "del-rr-dup")
            assert status == Tier1Status.TERMINAL

        with patch(
            "webhook_agent.events.tier1_router.last_bot_review_sha",
            return_value=(False, ""),
        ):
            status = handle_tier_1_programmatic(gh, payload, canonical, "del-rr-new")
            assert status == Tier1Status.ADVANCE


@pytest.mark.parametrize(
    "exc",
    [
        __import__("github").GithubException(502, {"message": "Bad Gateway"}, {}),
        __import__("github").GithubException(429, {"message": "Too Many Requests"}, {}),
        __import__("github").GithubException(403, {"message": "API rate limit exceeded"}, {}),
        TimeoutError("GitHub read timed out"),
        ConnectionError("Connection reset by peer"),
        __import__("httpx").ConnectTimeout("connect timeout"),
    ],
)
def test_tier1_router_live_pr_check_reraises_transient_errors(exc):
    """Transient GitHub/network errors during live PR verification must re-raise for retry."""
    gh = MagicMock()
    gh.get_repo.return_value.get_pull.side_effect = exc
    payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": "pull_request.opened",
        "raw_payload": {
            "pull_request": {
                "number": 105,
                "state": "open",
                "head": {"sha": "abc1234"},
            }
        },
    }
    with (
        patch(
            "webhook_agent.events.tier1_router.is_automatic_pr_review_enabled",
            return_value=True,
        ),
        patch("webhook_agent.events.tier1_router.is_ci_gate_enabled", return_value=False),
    ):
        with pytest.raises(type(exc)):
            handle_tier_1_programmatic(gh, payload, "pull_request.opened", "del-transient")


def test_tier1_router_live_pr_check_terminates_on_permanent_404():
    """Permanent GitHub 404/410 during live PR verification still returns Tier1Status.TERMINAL."""
    from github import GithubException

    gh = MagicMock()
    gh.get_repo.return_value.get_pull.side_effect = GithubException(
        404, {"message": "Not Found"}, {}
    )
    payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": "pull_request.opened",
        "raw_payload": {
            "pull_request": {
                "number": 106,
                "state": "open",
                "head": {"sha": "abc1234"},
            }
        },
    }
    with (
        patch(
            "webhook_agent.events.tier1_router.is_automatic_pr_review_enabled",
            return_value=True,
        ),
        patch("webhook_agent.events.tier1_router.is_ci_gate_enabled", return_value=False),
    ):
        status = handle_tier_1_programmatic(gh, payload, "pull_request.opened", "del-404")
        assert status == Tier1Status.TERMINAL


def test_tier1_router_sets_claimed_key_and_releases_on_fast_path_error(
    monkeypatch: pytest.MonkeyPatch,
):
    """Tier 1 records acquired claim key on payload and releases it if fast-path raises."""
    from webhook_agent.state.reconciliation import (
        build_reconciliation_cache_key,
        clear_reconciliation_cache,
        is_reconciliation_claimed,
    )

    clear_reconciliation_cache()
    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "1")
    monkeypatch.setenv("REVIEW_WAIT_FOR_CI", "0")

    gh = MagicMock()
    live_pr = MagicMock()
    live_pr.state = "open"
    live_pr.head.sha = "abc1234"
    gh.get_repo.return_value.get_pull.return_value = live_pr

    payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": "pull_request.opened",
        "raw_payload": {
            "pull_request": {
                "number": 210,
                "state": "open",
                "head": {"sha": "abc1234"},
            }
        },
    }
    cache_key = build_reconciliation_cache_key("owner/repo", 210, "abc1234")

    with (
        patch("webhook_agent.events.tier1_router.last_bot_review_sha", return_value=(False, "")),
        patch(
            "webhook_agent.events.tier1_router.evaluate_dependency_fast_path",
            side_effect=RuntimeError("fast-path boom"),
        ),
    ):
        with pytest.raises(RuntimeError, match="fast-path boom"):
            handle_tier_1_programmatic(gh, payload, "pull_request.opened", "del-claim-err")

    assert is_reconciliation_claimed(cache_key) is False
    assert "_claimed_audit_cache_key" not in payload

    with (
        patch("webhook_agent.events.tier1_router.last_bot_review_sha", return_value=(False, "")),
        patch(
            "webhook_agent.events.tier1_router.evaluate_dependency_fast_path",
            return_value=False,
        ),
    ):
        status = handle_tier_1_programmatic(gh, payload, "pull_request.opened", "del-claim-ok")

    assert status == Tier1Status.ADVANCE
    assert payload.get("_claimed_audit_cache_key") == cache_key
    assert is_reconciliation_claimed(cache_key) is True
    clear_reconciliation_cache()


def test_tier1_marks_stale_resumed_checkpoint_completed(monkeypatch):
    """Stale resume deliveries (closed, superseded, or already reviewed) close their checkpoint."""
    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "1")
    monkeypatch.setenv("REVIEW_WAIT_FOR_CI", "0")

    base_payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "pull_request": {
                "number": 211,
                "head": {"sha": "sha-old"},
            }
        },
    }

    for live_state, live_sha, reviewed_head in [
        ("closed", "sha-old", False),
        ("open", "sha-new", False),
        ("open", "sha-old", True),
    ]:
        gh = MagicMock()
        live_pr = MagicMock()
        live_pr.state = live_state
        live_pr.head.sha = live_sha
        gh.get_repo.return_value.get_pull.return_value = live_pr

        with (
            patch(
                "webhook_agent.events.tier1_router.last_bot_review_sha",
                return_value=(reviewed_head, "sha-old" if reviewed_head else ""),
            ),
            patch(
                "webhook_agent.state.review_checkpoint.review_checkpoint_manager.mark_completed"
            ) as mock_mark_done,
        ):
            status = handle_tier_1_programmatic(
                gh,
                dict(base_payload),
                "pull_request.synchronize",
                "resume-orig-1",
            )

        assert status == Tier1Status.TERMINAL
        mock_mark_done.assert_called_once_with("owner/repo", 211, "sha-old")


def test_tier1_closed_registry_completes_resumed_and_slash_bypasses_dup_gate(monkeypatch):
    """In-memory closed registry closes resume checkpoints; explicit /review bypasses duplicate check."""
    from webhook_agent.core.cancellation import pr_closed_registry

    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "1")
    monkeypatch.setenv("REVIEW_WAIT_FOR_CI", "0")

    pr_closed_registry.mark_closed("owner/repo", 212)
    try:
        closed_payload = {
            "repository": {"full_name": "owner/repo"},
            "canonical": "pull_request.synchronize",
            "raw_payload": {
                "pull_request": {
                    "number": 212,
                    "state": "open",
                    "head": {"sha": "sha-closed-212"},
                }
            },
        }
        # Only triggers closed registry check when raw state isn't "open"
        closed_payload["raw_payload"]["pull_request"]["state"] = ""
        with patch(
            "webhook_agent.state.review_checkpoint.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done:
            status = handle_tier_1_programmatic(
                MagicMock(), closed_payload, "pull_request.synchronize", "resume-orig-212"
            )
        assert status == Tier1Status.TERMINAL
        mock_mark_done.assert_called_once_with("owner/repo", 212, "sha-closed-212")
    finally:
        pr_closed_registry.unmark_closed("owner/repo", 212)

    # Explicit /review resumed checkpoint on an already-reviewed SHA must still advance
    gh = MagicMock()
    live_pr = MagicMock()
    live_pr.state = "open"
    live_pr.head.sha = "sha-reviewed-213"
    gh.get_repo.return_value.get_pull.return_value = live_pr
    slash_payload = {
        "repository": {"full_name": "owner/repo"},
        "canonical": "issue_comment.created",
        "raw_payload": {
            "pull_request": {
                "number": 213,
                "state": "open",
                "head": {"sha": "sha-reviewed-213"},
            },
            "comment": {"body": "/review"},
        },
    }
    with (
        patch(
            "webhook_agent.events.tier1_router.last_bot_review_sha",
            return_value=(True, "sha-reviewed-213"),
        ),
        patch(
            "webhook_agent.events.tier1_router.evaluate_dependency_fast_path",
            return_value=False,
        ),
        patch(
            "webhook_agent.state.review_checkpoint.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
    ):
        status = handle_tier_1_programmatic(
            gh, slash_payload, "issue_comment.created", "resume-orig-213"
        )
    assert status == Tier1Status.ADVANCE
    mock_mark_done.assert_not_called()


def test_tier1_records_issue_status_changed_without_advancing_to_llm() -> None:
    """Non-opened/reopened issues.* events (like issues.status_changed) terminate in Tier 1."""
    from webhook_agent.events.tier1_router import Tier1Status, handle_tier_1_programmatic

    payload = {
        "canonical": "issues.status_changed",
        "repository": {"full_name": "cgj8702-org/hannibal-hub-agents"},
        "sender": {"login": "cgj8702-agents"},
        "raw_payload": {"issue": {"number": 622, "state": "open"}},
    }
    status = handle_tier_1_programmatic(
        None,
        payload,
        "issues.status_changed",
        "deliv-1",
    )
    assert status == Tier1Status.TERMINAL

    opened_payload = {
        "canonical": "issues.opened",
        "repository": {"full_name": "cgj8702-org/hannibal-hub-agents"},
        "sender": {"login": "cgj8702-agents"},
        "raw_payload": {"issue": {"number": 622, "state": "open"}},
    }
    opened_status = handle_tier_1_programmatic(
        None,
        opened_payload,
        "issues.opened",
        "deliv-2",
    )
    assert opened_status == Tier1Status.ADVANCE
