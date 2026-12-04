"""Unit tests for CandidateFinding and VerificationVerdict schemas."""

from __future__ import annotations

import pytest

from webhook_agent.review.schemas import (
    CandidateFinding,
    CodeReviewResponse,
    IssueItem,
    SyncReviewResponse,
    VerificationVerdict,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_candidate_finding_instantiation_and_defaults() -> None:
    finding = CandidateFinding(
        file_path="src/webhook_agent/worker.py",
        title="Uncaught exception in event loop",
        description="Event loop might raise unhandled TimeoutError during shutdown.",
    )
    assert finding.file_path == "src/webhook_agent/worker.py"
    assert finding.line_number == 1
    assert finding.start_line is None
    assert finding.severity == "MEDIUM"
    assert finding.confidence_score == 5
    assert finding.title == "Uncaught exception in event loop"
    assert finding.falsification_check == ""
    assert finding.suggested_fix is None


def test_candidate_finding_to_issue_item() -> None:
    finding = CandidateFinding(
        id="cand-1",
        file_path="src/webhook_agent/worker.py",
        line_number=42,
        start_line=40,
        severity="HIGH",
        confidence_score=9,
        title="Resource leak",
        description="SubscriberClient not closed on exit.",
        suggested_fix="client.close()",
        falsification_check="Check if a context manager or __del__ handles cleanup.",
    )
    issue = finding.to_issue_item()
    assert isinstance(issue, IssueItem)
    assert issue.path == "src/webhook_agent/worker.py"
    assert issue.line == 42
    assert issue.start_line == 40
    assert issue.description == "Resource leak: SubscriberClient not closed on exit."
    assert issue.suggested_fix == "client.close()"


def test_candidate_finding_to_issue_item_no_title() -> None:
    finding = CandidateFinding(
        file_path="foo.py",
        title="",
        description="Just description here.",
    )
    issue = finding.to_issue_item()
    assert issue.description == "Just description here."


def test_candidate_finding_sanitization() -> None:
    finding = CandidateFinding(
        file_path="  src/app.py \n",
        title="  Fix leak \t",
        description="  Detail \r\n",
        falsification_check="  Check ctx  ",
    )
    assert finding.file_path == "src/app.py"
    assert finding.title == "Fix leak"
    assert finding.description == "Detail"
    assert finding.falsification_check == "Check ctx"


def test_verification_verdict_schema() -> None:
    verdict = VerificationVerdict(
        finding_id="cand-1",
        verified=True,
        confidence_score=9,
        revised_description="Refined flaw explanation",
        revised_suggested_fix="improved_fix()",
    )
    assert verdict.finding_id == "cand-1"
    assert verdict.verified is True
    assert verdict.confidence_score == 9
    assert verdict.disproof_reason is None
    assert verdict.revised_description == "Refined flaw explanation"
    assert verdict.revised_suggested_fix == "improved_fix()"


def test_verification_verdict_disproved() -> None:
    verdict = VerificationVerdict(
        finding_id="cand-2",
        verified=False,
        confidence_score=2,
        disproof_reason="The caller already handles TimeoutError with exponential backoff.",
    )
    assert verdict.verified is False
    assert verdict.confidence_score == 2
    assert (
        verdict.disproof_reason
        == "The caller already handles TimeoutError with exponential backoff."
    )


def test_issue_item_alias_coercion() -> None:
    item = IssueItem.model_validate(
        {
            "file_path": "src/webhook_agent/worker.py",
            "line_number": 42,
            "start_line_number": 40,
            "description": "Resource leak",
        }
    )
    assert item.path == "src/webhook_agent/worker.py"
    assert item.line == 42
    assert item.start_line == 40


def test_code_review_response_alias_coercion() -> None:
    raw = {
        "scorecard": [
            {
                "dimension": "Logic & Boundaries",
                "status": "PASS",
                "notes": "Verified.",
            }
        ],
        "minor_suggestions": [
            {
                "file_path": "tests/unit/tools/test_tool_schemas.py",
                "line_number": 95,
                "description": "Add direct unit test for create_issue execution",
                "suggested_fix": "assert True",
            }
        ],
        "critical_issues": [
            {
                "filename": "src/webhook_agent/core/execution.py",
                "lineNumber": 120,
                "title": "Unhandled null pointer",
                "description": "Potential None dereference",
            }
        ],
        "verified_invariants": [
            {
                "invariant": "create_issue is isolated",
                "file_path": "src/webhook_agent/tools/github_tools.py",
                "line_number": 202,
            }
        ],
        "verdict": "APPROVE",
    }
    resp = CodeReviewResponse.model_validate(raw)
    assert len(resp.minor_suggestions) == 1
    assert resp.minor_suggestions[0].path == "tests/unit/tools/test_tool_schemas.py"
    assert resp.minor_suggestions[0].line == 95

    assert len(resp.critical_issues) == 1
    assert resp.critical_issues[0].path == "src/webhook_agent/core/execution.py"
    assert resp.critical_issues[0].line == 120

    assert len(resp.verified_invariants) == 1
    assert "src/webhook_agent/tools/github_tools.py:202" in resp.verified_invariants[0]


def test_sync_review_response_alias_coercion() -> None:
    raw = {
        "scorecard": [
            {
                "dimension": "Contract Integrity",
                "status": "PASS",
                "notes": "Verified.",
            }
        ],
        "new_minor_suggestions": [
            {
                "filepath": "src/webhook_agent/review/schemas.py",
                "lineno": 150,
                "title": "Coerce aliases",
                "description": "Support file_path alias",
            }
        ],
        "new_critical_issues": [
            {
                "file_path": "src/webhook_agent/worker.py",
                "line_number": 88,
                "description": "Deadlock risk",
            }
        ],
        "verified_invariants": [
            {
                "invariant": "Invariants hold",
                "filepath": "src/webhook_agent/tools/schemas.py",
                "lineno": 98,
            }
        ],
        "verdict": "APPROVE",
    }
    resp = SyncReviewResponse.model_validate(raw)
    assert len(resp.minor_suggestions) == 1
    assert resp.minor_suggestions[0].path == "src/webhook_agent/review/schemas.py"
    assert resp.minor_suggestions[0].line == 150

    assert len(resp.critical_issues) == 1
    assert resp.critical_issues[0].path == "src/webhook_agent/worker.py"
    assert resp.critical_issues[0].line == 88

    assert len(resp.verified_invariants) == 1
    assert "src/webhook_agent/tools/schemas.py:98" in resp.verified_invariants[0]


def test_bounded_security_fields_issue_item() -> None:
    """Verify IssueItem description truncates oversized text and unbroken tokens."""
    # Description with words exceeding MAX_BODY_CHARS (600)
    oversized = "word " * 200
    item = IssueItem(path="src/main.py", line=10, description=oversized)
    assert len(item.description) <= 600

    # Unbroken run exceeding MAX_UNBROKEN_RUN (160)
    unbroken = "B" * 200
    item2 = IssueItem(path="src/main.py", line=10, description=f"token: {unbroken}")
    # The unbroken token should be truncated to 160 characters
    assert "B" * 160 in item2.description
    assert "B" * 161 not in item2.description


def test_review_schema_places_audit_notes_and_findings_before_verdict() -> None:
    """file_audit_notes and issue lists must precede verdict and summary in JSON schema order."""
    for model_cls in (CodeReviewResponse, SyncReviewResponse):
        keys = list(model_cls.model_json_schema()["properties"].keys())
        assert keys[0] == "file_audit_notes"
        assert keys.index("file_audit_notes") < keys.index("verdict")
        assert keys.index("critical_issues") < keys.index("verdict")
        assert keys.index("minor_suggestions") < keys.index("verdict")
        summary_key = "executive_summary" if model_cls is CodeReviewResponse else "summary"
        assert keys.index("verdict") < keys.index(summary_key)


def test_file_audit_notes_alias_and_dict_coercion() -> None:
    """Both CodeReviewResponse and SyncReviewResponse coerce string/dict audit walkthrough entries."""
    cr = CodeReviewResponse.model_validate(
        {
            "file_audit_notes": [
                "src/a.py: verified error branches",
                {"path": "src/b.py", "notes": "checked callers via search_files"},
            ],
            "files_examined": [],
        }
    )
    assert cr.file_audit_notes == [
        "src/a.py: verified error branches",
        "src/b.py: checked callers via search_files",
    ]
    sr = SyncReviewResponse.model_validate(
        {
            "files_examined": [
                {"file": "tests/test_a.py", "checks": "verified boundary assertions"}
            ],
        }
    )
    assert sr.file_audit_notes == ["tests/test_a.py: verified boundary assertions"]


def test_bounded_security_fields_candidate_finding() -> None:
    """Verify CandidateFinding title and description enforce bounded security limits."""
    oversized = "x " * 400  # 800 chars
    finding = CandidateFinding(
        file_path="src/core.py",
        title="Valid title",
        description=oversized,
    )
    assert len(finding.description) <= 600

    unbroken_title = "T" * 250
    finding2 = CandidateFinding(
        file_path="src/core.py",
        title=unbroken_title,
        description="Valid description",
    )
    assert len(finding2.title) == 160


def test_runaway_line_numbers_bounded() -> None:
    """Verify runaway line numbers over MAX_LINE_DIGITS are cleanly coerced."""
    # 20 digits line number
    item = IssueItem.model_validate(
        {
            "path": "src/main.py",
            "line": "12345678901234567890",
            "start_line": "99999999999999999999",
            "description": "Runaway line numbers",
        }
    )
    assert item.line is None
    assert item.start_line is None

    # CandidateFinding line_number defaults to 1 when runaway or invalid
    finding = CandidateFinding.model_validate(
        {
            "file_path": "src/main.py",
            "line_number": "12345678901234567890",
            "start_line": "-5",
            "title": "Invalid lines",
            "description": "Line number bounds check",
        }
    )
    assert finding.line_number == 1
    assert finding.start_line is None
