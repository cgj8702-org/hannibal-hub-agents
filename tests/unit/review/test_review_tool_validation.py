"""Unit tests for strict finding validation in the review() tool."""

from __future__ import annotations

import json
import logging
from unittest.mock import MagicMock, patch

import pytest
from google.adk.agents.context import Context

from webhook_agent.tools.github_tools import review

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


@pytest.fixture
def mock_ctx():
    ctx = MagicMock(spec=Context)
    gh = MagicMock()
    repo = MagicMock()
    pr = MagicMock()
    f = MagicMock()
    f.filename = "README.md"
    f.patch = "@@ -1,1 +1,2 @@\n existing\n+new\n"
    pr.get_files.return_value = [f]
    repo.get_pull.return_value = pr
    gh.get_repo.return_value = repo
    ctx.state = {
        "gh_client": gh,
        "repo_full_name": "owner/repo",
        "formal_review_eligible": True,
    }
    return ctx


_ALPHA_PATCH = "@@ -10,2 +10,3 @@\n existing_line\n+added_line\n"

_FULL_SAMPLE_SCORECARD = [
    {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Logic verified."},
    {"dimension": "Concurrency & State", "status": "PASS", "notes": "Concurrency verified."},
    {"dimension": "Security & Secrets", "status": "PASS", "notes": "Security verified."},
    {"dimension": "Contract Integrity", "status": "PASS", "notes": "Contract verified."},
    {"dimension": "Test Coverage & Regressions", "status": "PASS", "notes": "Tests verified."},
]


def _grounding_ctx(patches, *, files_error=None):
    """Build a Context whose PR exposes the given {path: patch} mapping."""
    pr = MagicMock()
    if files_error is not None:
        pr.get_files.side_effect = files_error
    else:
        files = []
        for name, patch in patches.items():
            file_mock = MagicMock()
            file_mock.filename = name
            file_mock.patch = patch
            files.append(file_mock)
        pr.get_files.return_value = files
    repo = MagicMock()
    repo.get_pull.return_value = pr
    gh = MagicMock()
    gh.get_repo.return_value = repo
    ctx = MagicMock(spec=Context)
    ctx.state = {
        "gh_client": gh,
        "repo_full_name": "owner/repo",
        "formal_review_eligible": True,
        # Mirrors the prefetch path: without this the mandatory investigation gate
        # rejects any PR touching a .py file before the grounding check is reached.
        "deterministic_precompiled_ast": True,
    }
    return ctx


def test_review_rejects_malformed_json(mock_ctx):
    res = review(mock_ctx, 123, "not a json string", "APPROVE")
    assert res.startswith("Error: Review submission rejected")
    assert "must be a valid JSON string" in res


def test_review_rejects_generic_codebase_path(mock_ctx):
    payload = {
        "executive_summary": "Test summary",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [
            {
                "path": "codebase",
                "line": 42,
                "description": "Critical flaw detected",
                "suggested_fix": "return True",
            }
        ],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "REQUEST_CHANGES")
    assert res.startswith("Error: Review submission rejected")
    assert "lacks exact file path" in res


def test_review_rejects_missing_line_number(mock_ctx):
    payload = {
        "executive_summary": "Test summary",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [
            {
                "path": "src/main.py",
                "line": None,
                "description": "Critical flaw detected",
                "suggested_fix": "return True",
            }
        ],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "REQUEST_CHANGES")
    assert res.startswith("Error: Review submission rejected")
    assert "lacks valid line number" in res


def test_review_rejects_missing_suggested_fix(mock_ctx):
    payload = {
        "executive_summary": "Test summary",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [
            {
                "path": "src/main.py",
                "line": 15,
                "description": "Critical flaw detected",
                "suggested_fix": "",
            }
        ],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "REQUEST_CHANGES")
    assert res.startswith("Error: Review submission rejected")
    assert "lacks concrete suggested_fix replacement code" in res


def test_review_rejects_boilerplate_suggested_fix(mock_ctx):
    payload = {
        "executive_summary": "Test summary",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [
            {
                "path": "src/main.py",
                "line": 15,
                "description": "Critical flaw detected",
                "suggested_fix": "Address requested changes before merge.",
            }
        ],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "REQUEST_CHANGES")
    assert res.startswith("Error: Review submission rejected")
    assert "generic boilerplate suggested_fix" in res


def test_review_rejects_request_changes_without_critical_issues(mock_ctx):
    payload = {
        "executive_summary": "Test summary",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "REQUEST_CHANGES")
    assert res.startswith("Error: Review submission rejected")
    assert "REQUEST_CHANGES event specified, but critical_issues is empty" in res


def test_review_rejects_sync_request_changes_without_actionable_items():
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    payload = {
        "summary": "Sync update",
        "confidence": 5,
        "resolutions": [
            {
                "item_description": "Prior item",
                "status": "RESOLVED",
                "evidence": "added_line is added",
                "path": "src/alpha.py",
                "category": "CRITICAL",
            }
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    res = review(ctx, 123, json.dumps(payload), "REQUEST_CHANGES")
    assert res.startswith("Error: Review submission rejected")
    assert "critical_issues is empty and no prior items are UNRESOLVED" in res


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_accepts_valid_payload(mock_submit, mock_ctx):
    mock_submit.return_value = ("Review submitted", True)
    f = MagicMock()
    f.filename = "src/model_chain.py"
    f.patch = "@@ -40,5 +40,5 @@\n existing\n+mod\n"
    mock_ctx.state["gh_client"].get_repo().get_pull().get_files.return_value = [f]
    mock_ctx.state["deterministic_precompiled_ast"] = True
    payload = {
        "executive_summary": "Valid initial review",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [
            {
                "path": "src/model_chain.py",
                "line": 42,
                "description": "IndexError on model name split",
                "suggested_fix": "model.removeprefix('models/')",
            }
        ],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "REQUEST_CHANGES")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_infers_event_from_scorecard(mock_submit, mock_ctx):
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["src/webhook_agent/core/agent_definition.py"]
    mock_ctx.state["deterministic_precompiled_ast"] = True
    payload = {
        "executive_summary": "All checks passed cleanly.",
        "scorecard": [
            {"name": "Logic & Boundaries", "status": "PASS"},
            {"name": "Concurrency & State", "status": "PASS"},
            {"name": "Contract Integrity", "status": "PASS"},
            {"name": "Security & Secrets", "status": "PASS"},
            {"name": "Test Coverage & Regressions", "status": "PASS"},
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload))
    assert res == "Review submitted"
    assert mock_submit.called
    assert mock_submit.call_args[0][2] == "APPROVE"


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_allows_python_pr_without_pre_audit_and_logs_warning(mock_submit, mock_ctx, caplog):
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["src/webhook_agent/core/agent_definition.py"]
    mock_ctx.state["deterministic_precompiled_ast"] = False
    payload = {
        "executive_summary": "Test summary",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    with caplog.at_level(logging.WARNING):
        res = review(mock_ctx, 123, json.dumps(payload), "COMMENT")
    assert res == "Review submitted"
    assert mock_submit.called
    assert any(
        "Python files modified in owner/repo#123, but no pre-audit ran." in rec.message
        for rec in caplog.records
    )


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_allows_python_pr_with_ast_verification(mock_submit, mock_ctx):
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["src/webhook_agent/core/agent_definition.py"]
    mock_ctx.state["deterministic_precompiled_ast"] = True
    payload = {
        "executive_summary": "Valid review after ast check",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "COMMENT")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_skips_investigation_gate_when_no_python_files(mock_submit, mock_ctx):
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["README.md", "docs/architecture.md"]
    mock_ctx.state["tools_executed"] = []
    payload = {
        "executive_summary": "Docs review",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "COMMENT")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_allows_approve_without_verified_invariants(mock_submit, mock_ctx):
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["README.md"]
    payload = {
        "executive_summary": "PR looks great, approving.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "verified_invariants": [],
        "unverified_claims": ["Could not verify performance under heavy load"],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called
    _pr, body_arg, event_arg, _key, _state = mock_submit.call_args[0]
    assert event_arg == "APPROVE"
    parsed = json.loads(body_arg)
    assert parsed.get("verdict") in ("APPROVE", None)


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_ignores_legacy_invariants_on_approve(mock_submit, mock_ctx):
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["README.md"]
    payload = {
        "executive_summary": "PR looks great, approving.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "verified_invariants": [
            {
                "invariant": "Preserves backwards compatibility",
                "path": "codebase",
                "line": 10,
                "evidence": "",
            }
        ],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_accepts_approve_with_valid_verified_invariants(mock_submit, mock_ctx):
    mock_submit.return_value = ("Review submitted", True)
    f = MagicMock()
    f.filename = "src/webhook_agent/core/agent_definition.py"
    f.patch = "@@ -100,10 +100,10 @@\n existing\n+mod\n"
    mock_ctx.state["gh_client"].get_repo().get_pull().get_files.return_value = [f]
    mock_ctx.state["deterministic_changed_files"] = ["src/webhook_agent/core/agent_definition.py"]
    mock_ctx.state["tools_executed"] = ["verify_python_ast"]
    payload = {
        "executive_summary": "PR verified and approved.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "verified_invariants": [
            {
                "invariant": "Rate limiter check remains non-blocking for paid tier",
                "path": "src/webhook_agent/core/agent_definition.py",
                "line": 105,
                "evidence": "Asserted in test_rate_limiter.py:test_paid_tier_waiter",
            }
        ],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_handles_adk_state_object_properly(mock_submit, mock_ctx):
    """Verify review tool correctly reads non-dict ADK State objects with to_dict()."""
    mock_submit.return_value = ("Review submitted", True)

    f = MagicMock()
    f.filename = "src/webhook_agent/core/agent_definition.py"
    f.patch = "@@ -100,10 +100,10 @@\n existing\n+mod\n"
    mock_ctx.state["gh_client"].get_repo().get_pull().get_files.return_value = [f]

    class MockADKState:
        def __init__(self, data):
            self._data = data

        def to_dict(self):
            return dict(self._data)

        def get(self, k, default=None):
            return self._data.get(k, default)

    mock_ctx.state = MockADKState(
        {
            "gh_client": mock_ctx.state["gh_client"],
            "repo_full_name": "owner/repo",
            "formal_review_eligible": True,
            "deterministic_changed_files": ["src/webhook_agent/core/agent_definition.py"],
            "deterministic_precompiled_ast": True,
            "tools_executed": ["verify_python_ast"],
        }
    )

    payload = {
        "executive_summary": "PR verified and approved.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "verified_invariants": [
            {
                "invariant": "Rate limiter check remains non-blocking for paid tier",
                "path": "src/webhook_agent/core/agent_definition.py",
                "line": 105,
                "evidence": "Asserted in test_rate_limiter.py:test_paid_tier_waiter",
            }
        ],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_accepts_advisory_minor_suggestion_with_empty_suggested_fix(mock_submit, mock_ctx):
    """Verify that review() tool accepts advisory minor suggestions with empty suggested_fix."""
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["README.md"]
    payload = {
        "executive_summary": "Docs review with advisory feedback.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [
            {
                "path": "README.md",
                "line": 10,
                "description": "Consider adding a quickstart section for new contributors.",
                "suggested_fix": "",
            }
        ],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "COMMENT")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_accepts_minor_suggestion_with_file_level_path_no_line(mock_submit, mock_ctx):
    """Verify that review() tool accepts file-level minor suggestions with line=None."""
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["README.md"]
    payload = {
        "executive_summary": "Docs review with file-level feedback.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [
            {
                "path": "README.md",
                "line": None,
                "description": "Consider adding architectural diagrams to this file.",
                "suggested_fix": "",
            }
        ],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "COMMENT")
    assert res == "Review submitted"
    assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_accepts_minor_suggestion_with_empty_path(mock_submit, mock_ctx):
    """Verify that review() tool accepts unanchored minor suggestions with path='' and line=None."""
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["README.md"]
    payload = {
        "executive_summary": "Review with unanchored general suggestion.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [
            {
                "path": "",
                "line": None,
                "description": "Consider adding unit tests for newly added helper functions.",
                "suggested_fix": "",
            }
        ],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "COMMENT")
    assert res == "Review submitted"
    assert mock_submit.called
    _pr, body_arg, _event, _key, _state = mock_submit.call_args[0]
    parsed = json.loads(body_arg)
    assert parsed["minor_suggestions"][0]["path"] == ""
    assert parsed["minor_suggestions"][0]["line"] is None


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_review_normalizes_minor_suggestion_placeholder_path_and_non_positive_line(
    mock_submit, mock_ctx
):
    """Verify that review() normalizes placeholder path ('codebase') to '' and line <= 0 to None."""
    mock_submit.return_value = ("Review submitted", True)
    mock_ctx.state["deterministic_changed_files"] = ["README.md"]
    payload = {
        "executive_summary": "Review with placeholder path.",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [
            {
                "path": "codebase",
                "line": 0,
                "description": "Consider organizing tests into domain packages.",
                "suggested_fix": "",
            }
        ],
        "context_gaps": [],
    }
    res = review(mock_ctx, 123, json.dumps(payload), "COMMENT")
    assert res == "Review submitted"
    assert mock_submit.called
    _pr, body_arg, _event, _key, _state = mock_submit.call_args[0]
    parsed = json.loads(body_arg)
    assert parsed["minor_suggestions"][0]["path"] == ""
    assert parsed["minor_suggestions"][0]["line"] is None


# ---------------------------------------------------------------------------
# Phase 2.2: deterministic citation grounding (warn-only unless strict)
# ---------------------------------------------------------------------------


def _critical_payload(path, line):
    """A REQUEST_CHANGES payload that passes every pre-existing validation rule."""
    return {
        "executive_summary": "Grounding test summary",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [
            {
                "path": path,
                "line": line,
                "description": "Critical flaw detected",
                "suggested_fix": "return True",
            }
        ],
        "minor_suggestions": [],
        "context_gaps": [],
    }


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_grounding_does_not_reject_when_not_strict(mock_submit, monkeypatch):
    """A hard grounding failure is logged but not enforced when strict grounding is disabled."""
    # Use patch for static constant since monkeypatch.setenv no longer works
    with patch("webhook_agent.review.grounding.STRICT_REVIEW_GROUNDING", "0"):
        mock_submit.return_value = ("Review submitted", True)
        ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
        res = review(ctx, 8101, json.dumps(_critical_payload("src/beta.py", 12)), "REQUEST_CHANGES")
        assert res == "Review submitted"
        assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_grounding_rejects_hard_failure_when_strict(mock_submit, monkeypatch):
    """With STRICT_REVIEW_GROUNDING set, an unciteable path rejects the review."""
    # Use patch for static constant
    with patch("webhook_agent.review.grounding.STRICT_REVIEW_GROUNDING", "1"):
        mock_submit.return_value = ("Review submitted", True)
        ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
        res = review(ctx, 8102, json.dumps(_critical_payload("src/beta.py", 12)), "REQUEST_CHANGES")
        assert res.startswith("Error: Review submission rejected")
        assert "src/beta.py" in res
        assert not mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_grounding_soft_issues_never_reject_even_when_strict(mock_submit, monkeypatch):
    """A line the diff does not display is unverifiable, not wrong: do not reject."""
    # Use patch for static constant
    with patch("webhook_agent.review.grounding.STRICT_REVIEW_GROUNDING", "1"):
        mock_submit.return_value = ("Review submitted", True)
        ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
        res = review(
            ctx, 8103, json.dumps(_critical_payload("src/alpha.py", 99)), "REQUEST_CHANGES"
        )
        assert res == "Review submitted"
        assert mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_grounding_skips_and_logs_when_patch_text_is_unavailable(
    mock_submit,
    monkeypatch,
    caplog,
):
    """'Cannot verify' must be reported and must not silently become a rejection."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "1")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({}, files_error=RuntimeError("no files"))
    with caplog.at_level(logging.WARNING):
        res = review(ctx, 8104, json.dumps(_critical_payload("src/beta.py", 12)), "REQUEST_CHANGES")
    assert res == "Review submitted"
    assert "Grounding check skipped" in caplog.text


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_grounding_partial_iteration_failure_skips_grounding(mock_submit, monkeypatch, caplog):
    """A partial get_files() iteration error marks retrieval_ok=False and skips grounding."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "1")
    mock_submit.return_value = ("Review submitted", True)

    def _partial_files():
        f1 = MagicMock()
        f1.filename = "src/alpha.py"
        f1.patch = _ALPHA_PATCH
        yield f1
        raise RuntimeError("Stream interrupted")

    pr = MagicMock()
    pr.get_files.side_effect = _partial_files
    repo = MagicMock()
    repo.get_pull.return_value = pr
    gh = MagicMock()
    gh.get_repo.return_value = repo
    ctx = MagicMock(spec=Context)
    ctx.state = {
        "gh_client": gh,
        "repo_full_name": "owner/repo",
        "formal_review_eligible": True,
        "deterministic_precompiled_ast": True,
    }

    with caplog.at_level(logging.WARNING):
        res = review(ctx, 8106, json.dumps(_critical_payload("src/beta.py", 12)), "REQUEST_CHANGES")
    assert res == "Review submitted"
    assert "Grounding check skipped" in caplog.text


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_grounding_all_none_patches_hits_skip(mock_submit, monkeypatch, caplog):
    """When all changed files have patch=None, grounding hits the skip warning."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "1")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"assets/logo.png": None, "data/bin.dat": None})
    with caplog.at_level(logging.WARNING):
        res = review(ctx, 8107, json.dumps(_critical_payload("src/beta.py", 12)), "REQUEST_CHANGES")
    assert res == "Review submitted"
    assert "Grounding check skipped" in caplog.text


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_strict_mode_skipped_grounding_downgrades_approve_to_comment(
    mock_submit, monkeypatch, caplog
):
    """Strict-mode review with skipped grounding never submits APPROVE, downgrading to COMMENT."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "1")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"assets/logo.png": None})
    payload = {
        "executive_summary": "Attempting approval on binary-only PR",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
        "verified_invariants": [{"path": "src/alpha.py", "line": 10, "evidence": "check"}],
    }
    with caplog.at_level(logging.WARNING):
        res = review(ctx, 8108, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, _submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "COMMENT"
    assert "downgrading verdict from APPROVE to COMMENT" in caplog.text


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_non_strict_mode_skipped_grounding_downgrades_approve_to_comment(
    mock_submit, monkeypatch, caplog
):
    """Non-strict mode (default) review with skipped grounding must also downgrade APPROVE to COMMENT."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "0")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"assets/logo.png": None})
    payload = {
        "executive_summary": "Attempting approval on binary-only PR in non-strict mode",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
    }
    with caplog.at_level(logging.WARNING):
        res = review(ctx, 8109, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, _submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "COMMENT"
    assert json.loads(_submitted_body).get("verdict") == "COMMENT"
    assert "downgrading verdict from APPROVE to COMMENT" in caplog.text


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_approve_with_usable_patches_is_unchanged(mock_submit, monkeypatch):
    """APPROVE with usable patches is retained as APPROVE."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "0")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    payload = {
        "executive_summary": "Clean PR with valid patches",
        "confidence": 8,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
        "verdict": "APPROVE",
    }
    res = review(ctx, 8110, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, _submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "APPROVE"
    assert json.loads(_submitted_body).get("verdict") == "APPROVE"


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_approve_with_raw_diff_fallback_preserves_approve(mock_submit, monkeypatch):
    """When file.patch is None (e.g. large lockfile), raw diff fallback recovers patch and preserves APPROVE."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "0")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"uv.lock": None})
    pr_mock = ctx.state["gh_client"].get_repo.return_value.get_pull.return_value
    pr_mock.raw_diff = (
        "diff --git a/uv.lock b/uv.lock\n"
        "index 111..222 100644\n"
        "--- a/uv.lock\n"
        "+++ b/uv.lock\n"
        "@@ -370,5 +370,5 @@\n"
        " [[package]]\n"
        ' name = "authlib"\n'
        '-version = "1.7.2"\n'
        '+version = "1.9.1"\n'
    )

    payload = {
        "executive_summary": "Routine lockfile bump recovered via raw diff",
        "confidence": 9,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
        "verdict": "APPROVE",
    }
    res = review(ctx, 8111, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, _submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "APPROVE"
    assert json.loads(_submitted_body).get("verdict") == "APPROVE"


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_retrieval_failure_downgrades_approve_to_comment(mock_submit, monkeypatch, caplog):
    """When patch retrieval fails, APPROVE is downgraded to COMMENT."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "0")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({}, files_error=Exception("GitHub API 500 error"))
    payload = {
        "executive_summary": "Attempting approval when files API fails",
        "confidence": 5,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "context_gaps": [],
        "verdict": "APPROVE",
    }
    with caplog.at_level(logging.WARNING):
        res = review(ctx, 8111, json.dumps(payload), "APPROVE")
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, _submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "COMMENT"
    assert json.loads(_submitted_body).get("verdict") == "COMMENT"
    assert "downgrading verdict from APPROVE to COMMENT" in caplog.text


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_grounding_rejects_unciteable_finding_when_strict(mock_submit, monkeypatch):
    """The APPROVE path is grounded too: a suggestion on an unchanged path is rejected."""
    monkeypatch.setenv("STRICT_REVIEW_GROUNDING", "1")
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    payload = {
        "executive_summary": "Grounding test summary",
        "confidence": 8,
        "risks_and_edge_cases": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [
            {
                "path": "src/gamma.py",
                "line": 5,
                "description": "Unchecked parameter",
                "suggested_fix": "check_param(x)",
            }
        ],
        "context_gaps": [],
    }
    res = review(ctx, 8105, json.dumps(payload), "APPROVE")
    assert res.startswith("Error: Review submission rejected")
    assert "src/gamma.py" in res


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_sync_review_request_changes_evaluates_after_grounding_allows_ungrounded_resolution(
    mock_submit,
):
    """Sync review requesting changes with empty critical_issues is allowed when grounding
    marks an ungrounded resolution as UNRESOLVED, and serialized body reflects grounded status.
    """
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    payload = {
        "summary": "Sync review",
        "resolutions": [
            {
                "item_description": "Fix bug in src/alpha.py",
                "status": "RESOLVED",
                "evidence": "unrelated_symbol fixed",
                "path": "src/alpha.py",
            }
        ],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
    }
    res = review(ctx, 8109, json.dumps(payload), "REQUEST_CHANGES")
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "REQUEST_CHANGES"
    submitted_data = json.loads(submitted_body)
    assert submitted_data["resolutions"][0]["status"] == "UNRESOLVED"


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_sync_review_request_changes_rejected_when_resolutions_grounded_as_resolved_and_no_critical_issues(
    mock_submit,
):
    """Sync review requesting changes with empty critical_issues is rejected if all resolutions
    are grounded as RESOLVED.
    """
    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    payload = {
        "summary": "Sync review",
        "resolutions": [
            {
                "item_description": "Fix bug in src/alpha.py",
                "status": "RESOLVED",
                "evidence": "added_line is added",
                "path": "src/alpha.py",
            }
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    res = review(ctx, 8110, json.dumps(payload), "REQUEST_CHANGES")
    assert res.startswith("Error: Review submission rejected")
    assert "critical_issues is empty and no prior items are UNRESOLVED" in res
    assert not mock_submit.called


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_sync_review_request_changes_grounds_resolutions_when_diff_text_empty(
    mock_submit,
):
    """When patch text is absent or empty, sync review still verifies resolutions,
    marking ungrounded RESOLVED claims as UNRESOLVED and updating serialized body.
    """
    mock_submit.return_value = ("Review submitted", True)
    # Context with empty patches
    ctx = _grounding_ctx({})
    payload = {
        "summary": "Sync review with empty patches",
        "resolutions": [
            {
                "item_description": "Fix bug in src/alpha.py",
                "status": "RESOLVED",
                "evidence": "resolved something",
                "path": "src/alpha.py",
            }
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    res = review(ctx, 8111, json.dumps(payload), "REQUEST_CHANGES")
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "REQUEST_CHANGES"
    submitted_data = json.loads(submitted_body)
    assert submitted_data["resolutions"][0]["status"] == "UNRESOLVED"


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_submit_initial_review_typed_pydantic_model(mock_submit):
    """Verify submit_initial_review accepts a typed CodeReviewResponse instance directly."""
    from webhook_agent.review.schemas import CodeReviewResponse, ScorecardItem
    from webhook_agent.tools.github_tools import submit_initial_review

    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    report = CodeReviewResponse(
        executive_summary="Typed audit report",
        verdict="APPROVE",
        scorecard=[
            ScorecardItem(dimension="Logic & Boundaries", status="PASS", notes="Clean"),
            ScorecardItem(dimension="Concurrency & State", status="PASS", notes="Clean"),
            ScorecardItem(dimension="Security & Secrets", status="PASS", notes="Clean"),
            ScorecardItem(dimension="Contract Integrity", status="PASS", notes="Clean"),
            ScorecardItem(dimension="Test Coverage & Regressions", status="PASS", notes="Clean"),
        ],
        critical_issues=[],
        minor_suggestions=[],
        verified_invariants=[],
        semantic_invariants=[],
        risks_and_edge_cases=[],
    )
    res = submit_initial_review(ctx, 8112, report=report)
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "APPROVE"
    data = json.loads(submitted_body)
    assert data["executive_summary"] == "Typed audit report"


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_submit_sync_review_typed_pydantic_model(mock_submit):
    """Verify submit_sync_review accepts a typed SyncReviewResponse instance directly."""
    from webhook_agent.review.schemas import ScorecardItem, SyncReviewResponse
    from webhook_agent.tools.github_tools import submit_sync_review

    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    report = SyncReviewResponse(
        summary="Typed sync review",
        verdict="APPROVE",
        resolutions=[],
        scorecard=[
            ScorecardItem(dimension=d["dimension"], status=d["status"], notes=d["notes"])
            for d in _FULL_SAMPLE_SCORECARD
        ],
        critical_issues=[],
        minor_suggestions=[],
        verified_invariants=[],
        semantic_invariants=[],
    )
    res = submit_sync_review(ctx, 8113, report=report)
    assert res == "Review submitted"
    assert mock_submit.called
    _submitted_pr, submitted_body, submitted_event, _target_key, _state = mock_submit.call_args[0]
    assert submitted_event == "APPROVE"
    data = json.loads(submitted_body)
    assert data["summary"] == "Typed sync review"


def test_has_review_findings_or_warnings_informational_risk_does_not_block():
    """Verify informational risks without recommendations do not count as actionable findings."""
    from webhook_agent.review.review_enforcer import _has_review_findings_or_warnings
    from webhook_agent.review.schemas import CodeReviewResponse, RiskItem, ScorecardItem

    clean_report = CodeReviewResponse(
        executive_summary="Clean report",
        verdict="APPROVE",
        scorecard=[ScorecardItem(dimension="Logic & Boundaries", status="PASS", notes="Clean")],
        critical_issues=[],
        minor_suggestions=[],
        verified_invariants=[],
        semantic_invariants=[],
        risks_and_edge_cases=[
            RiskItem(
                risk="Extreme archive size is handled gracefully",
                recommendation="",  # Purely informational!
            )
        ],
    )
    assert _has_review_findings_or_warnings(clean_report) is False

    actionable_report = CodeReviewResponse(
        executive_summary="Actionable report",
        verdict="COMMENT",
        scorecard=[],
        critical_issues=[],
        minor_suggestions=[],
        verified_invariants=[],
        semantic_invariants=[],
        risks_and_edge_cases=[
            RiskItem(
                risk="Memory leak risk",
                recommendation="Add periodic cache eviction",  # Actionable!
            )
        ],
    )
    assert _has_review_findings_or_warnings(actionable_report) is True


def test_review_rejects_missing_scorecard_dimensions_on_code_pr():
    """Verify review() rejects payloads missing any of the 5 required audit dimensions on code PRs."""
    ctx = _grounding_ctx({"src/main.py": _ALPHA_PATCH})
    # Payload has only 3 of 5 dimensions (missing Logic & Boundaries and Concurrency & State)
    payload = {
        "executive_summary": "PR with incomplete scorecard",
        "verdict": "APPROVE",
        "scorecard": [
            {"dimension": "Contract Integrity", "status": "PASS", "notes": "Contract clean"},
            {"dimension": "Security & Secrets", "status": "PASS", "notes": "Security clean"},
            {"dimension": "Test Coverage & Regressions", "status": "PASS", "notes": "Tests pass"},
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    res = review(ctx, 42, json.dumps(payload), "APPROVE")
    assert res.startswith("Error: Review submission rejected")
    assert "scorecard is missing required audit dimension(s)" in res
    assert "Logic & Boundaries" in res
    assert "Concurrency & State" in res


def test_review_rejects_empty_scorecard_on_code_pr():
    """Verify review() rejects code PR reviews with completely omitted/empty scorecard."""
    ctx = _grounding_ctx({"src/main.py": _ALPHA_PATCH})
    payload = {
        "executive_summary": "PR without scorecard",
        "verdict": "APPROVE",
        "scorecard": [],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    res = review(ctx, 43, json.dumps(payload), "APPROVE")
    assert res.startswith("Error: Review submission rejected")
    assert "scorecard is missing required audit dimension(s)" in res
    assert "Logic & Boundaries" in res
    assert "Concurrency & State" in res
    assert "Security & Secrets" in res
    assert "Contract Integrity" in res
    assert "Test Coverage & Regressions" in res


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_submit_initial_review_dict_coercion(mock_submit):
    """Verify submit_initial_review accepts a raw dict and coerces to CodeReviewResponse."""
    from webhook_agent.tools.github_tools import submit_initial_review

    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    report_dict = {
        "executive_summary": "Dict coerced report",
        "verdict": "APPROVE",
        "scorecard": [
            {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Clean"},
            {"dimension": "Concurrency & State", "status": "PASS", "notes": "Clean"},
            {"dimension": "Security & Secrets", "status": "PASS", "notes": "Clean"},
            {"dimension": "Contract Integrity", "status": "PASS", "notes": "Clean"},
            {"dimension": "Test Coverage & Regressions", "status": "PASS", "notes": "Clean"},
        ],
        "critical_issues": [],
        "minor_suggestions": [],
        "verified_invariants": [],
        "semantic_invariants": [],
        "risks_and_edge_cases": [],
    }
    res = submit_initial_review(ctx, 8114, report=report_dict)  # type: ignore[arg-type]
    assert res == "Review submitted"
    assert mock_submit.called
    kwargs = mock_submit.call_args.kwargs
    assert kwargs.get("review_obj") is not None
    assert kwargs["review_obj"].executive_summary == "Dict coerced report"


@patch("webhook_agent.tools.github_tools._submit_formal_review")
def test_submit_sync_review_dict_coercion(mock_submit):
    """Verify submit_sync_review accepts a raw dict and coerces to SyncReviewResponse."""
    from webhook_agent.tools.github_tools import submit_sync_review

    mock_submit.return_value = ("Review submitted", True)
    ctx = _grounding_ctx({"src/alpha.py": _ALPHA_PATCH})
    report_dict = {
        "summary": "Dict coerced sync report",
        "verdict": "APPROVE",
        "resolutions": [],
        "scorecard": _FULL_SAMPLE_SCORECARD,
        "critical_issues": [],
        "minor_suggestions": [],
        "verified_invariants": [],
        "semantic_invariants": [],
    }
    res = submit_sync_review(ctx, 8115, report=report_dict)  # type: ignore[arg-type]
    assert res == "Review submitted"
    assert mock_submit.called
    kwargs = mock_submit.call_args.kwargs
    assert kwargs.get("review_obj") is not None
    assert kwargs["review_obj"].summary == "Dict coerced sync report"


def test_enforce_verdict_with_typed_review_obj_skips_json_parsing() -> None:
    """Verify _enforce_verdict accepts a typed review_obj directly without body."""
    from webhook_agent.review.review_enforcer import _enforce_verdict
    from webhook_agent.review.schemas import CodeReviewResponse, ScorecardItem

    report = CodeReviewResponse(
        executive_summary="Direct typed execution",
        verdict="APPROVE",
        scorecard=[
            ScorecardItem(dimension="Logic & Boundaries", status="PASS", notes="Verified"),
            ScorecardItem(dimension="Concurrency & State", status="PASS", notes="Verified"),
            ScorecardItem(dimension="Security & Secrets", status="PASS", notes="Verified"),
            ScorecardItem(dimension="Contract Integrity", status="PASS", notes="Verified"),
            ScorecardItem(dimension="Test Coverage & Regressions", status="PASS", notes="Verified"),
        ],
        critical_issues=[],
        minor_suggestions=[],
        verified_invariants=[],
        semantic_invariants=[],
    )

    rendered_body, enforced_verdict, _inline_comments = _enforce_verdict(
        body=None,
        event="APPROVE",
        review_obj=report,
    )
    assert enforced_verdict == "APPROVE"
    assert "Direct typed execution" in rendered_body
    assert "Logic & Boundaries" in rendered_body


def test_tool_input_schemas_typed_review_inputs() -> None:
    """Verify SubmitInitialReviewInput and SubmitSyncReviewInput validate properly."""
    from webhook_agent.tools.schemas import (
        TOOL_INPUT_SCHEMAS,
        SubmitInitialReviewInput,
        SubmitSyncReviewInput,
    )

    assert TOOL_INPUT_SCHEMAS["submit_initial_review"] is SubmitInitialReviewInput
    assert TOOL_INPUT_SCHEMAS["submit_sync_review"] is SubmitSyncReviewInput

    # Aliasing coercion
    raw_initial = {
        "issue_number": 999,
        "report": {
            "executive_summary": "Test",
            "scorecard": [],
            "critical_issues": [],
            "minor_suggestions": [],
        },
        "event": "approve",
    }
    validated_init = SubmitInitialReviewInput.model_validate(raw_initial)
    assert validated_init.pr_number == 999
    assert validated_init.event == "APPROVE"

    raw_sync = {
        "pr": 888,
        "report": {
            "summary": "Sync test",
            "resolutions": [],
            "scorecard": [],
            "critical_issues": [],
            "minor_suggestions": [],
        },
    }
    validated_sync = SubmitSyncReviewInput.model_validate(raw_sync)
    assert validated_sync.pr_number == 888


def test_extract_active_model_name_prefers_live_state_over_stale_model_name() -> None:
    """_extract_active_model_name must prefer active_model and live LlmAgent model over stale model_name."""
    from types import SimpleNamespace

    from webhook_agent.tools.github_tools import _extract_active_model_name

    # Sub-agent LlmAgent has .model wrapper while stale deterministic state has model_name
    ctx = MagicMock()
    ctx.agent = SimpleNamespace(model=SimpleNamespace(model="gemini-3.1-flash-lite"))
    state_dict = {
        "active_model": "gemini-3.1-flash-lite",
        "model_name": "gemini-3.5-flash-lite",
    }
    assert _extract_active_model_name(ctx, state_dict) == "gemini-3.1-flash-lite"

    # Without active_model in state, fall back to live sub-agent model rather than stale model_name
    assert (
        _extract_active_model_name(ctx, {"model_name": "gemini-3.5-flash-lite"})
        == "gemini-3.1-flash-lite"
    )
