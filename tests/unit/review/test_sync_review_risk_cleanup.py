"""Unit tests for SyncReviewResponse and CodeReviewResponse normalization without summary risk scraping."""

from __future__ import annotations

import pytest

from webhook_agent.review.formatter import calculate_sync_verdict
from webhook_agent.review.schemas import (
    CodeReviewResponse,
    SyncReviewResponse,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_sync_review_response_positive_summary_no_synthetic_critical() -> None:
    """Ensure a sync review with a positive summary and all RESOLVED items produces 0 critical issues and APPROVE."""
    data = {
        "summary": (
            "Verified that the uv.lock updates correctly reflect the upgrade of mypy from 2.0.0 to 2.3.1 "
            "along with its standard transitive dependency resolution updates. Previous concerns regarding "
            "unrelated packages and environment markers have been evaluated and resolved as standard resolver behavior."
        ),
        "resolutions": [
            {
                "item_description": "Verified that jinxed / ansicon environment marker adjustment is not applicable.",
                "status": "RESOLVED",
                "evidence": "Verified in commit diff.",
            },
            {
                "item_description": "Confirmed that updates to transitive dependencies are standard resolver updates.",
                "status": "RESOLVED",
                "evidence": "Verified in commit diff.",
            },
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }

    sync_obj = SyncReviewResponse.model_validate(data)
    assert len(sync_obj.critical_issues) == 0
    verdict = calculate_sync_verdict(sync_obj)
    assert verdict == "APPROVE"


def test_sync_review_response_unresolved_critical_retains_request_changes() -> None:
    """Ensure an unresolved critical issue still yields REQUEST_CHANGES."""
    data = {
        "summary": "Re-review detected remaining issues.",
        "resolutions": [
            {
                "item_description": "Fix SQL injection vulnerability in search endpoint.",
                "status": "UNRESOLVED",
                "evidence": "Unresolved in commit diff.",
                "category": "CRITICAL",
            }
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }

    sync_obj = SyncReviewResponse.model_validate(data)
    verdict = calculate_sync_verdict(sync_obj)
    assert verdict == "REQUEST_CHANGES"


def test_sync_review_drops_placeholder_resolutions_without_grounding() -> None:
    """Placeholder resolutions (empty desc/evidence) must be dropped, not defaulted."""
    data = {
        "summary": "Sync update with filler tracker row.",
        "resolutions": [
            {
                "item_description": "",
                "status": "UNRESOLVED",
                "evidence": "",
                "category": "SUGGESTION",
            },
            {
                "status": "RESOLVED",
                "category": "CRITICAL",
            },
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }

    sync_obj = SyncReviewResponse.model_validate(data)
    assert sync_obj.resolutions == []
    # No zombie rows rendered — Resolution Tracker section renders _None recorded._ when empty
    md = sync_obj.to_markdown(verdict="APPROVE")
    assert "Review finding resolution" not in md
    assert "Verified in commit diff." not in md
    assert "No prior review items tracked." not in md
    assert "### 2. Resolution Tracker\n\n_None recorded._" in md


def test_sync_review_drops_string_only_resolutions() -> None:
    """String-only resolutions without evidence must not invent tracker rows."""
    data = {
        "summary": "Sync update.",
        "resolutions": ["looks good"],
        "critical_issues": [],
        "minor_suggestions": [],
    }

    sync_obj = SyncReviewResponse.model_validate(data)
    assert sync_obj.resolutions == []


def test_code_review_response_no_synthetic_critical_from_summary() -> None:
    """Ensure CodeReviewResponse does not synthesize a critical issue from an executive summary mentioning breaking changes."""
    data = {
        "executive_summary": "Evaluated breaking change risks and confirmed no breaking change occurred.",
        "critical_issues": [],
        "minor_suggestions": [],
        "risks_and_edge_cases": [],
    }

    cr_obj = CodeReviewResponse.model_validate(data)
    assert len(cr_obj.critical_issues) == 0


def test_sync_review_preserves_resolutions_from_approved_review_with_suggestions() -> None:
    """Ensure resolutions addressing suggestions from an APPROVED prior review are preserved."""
    from unittest.mock import MagicMock

    from webhook_agent.review.review_enforcer import _enforce_verdict

    mock_pr = MagicMock()
    mock_review = MagicMock()
    mock_review.state = "APPROVED"
    mock_review.body = (
        "## 🛡️ Code Review: `APPROVE`\n\n"
        "#### 🟡 Suggestions & Maintainability\n"
        "* `README.md:74`: Clarify that webhook-router.yaml is local/untracked.\n"
    )
    mock_review.user.login = "hannibal-hub-agents[bot]"
    mock_pr.get_reviews.return_value = [mock_review]
    mock_pr.get_files.return_value = []
    mock_pr.get_review_comments.return_value = []

    review_json = (
        '{"summary": "Addressed documentation suggestions.", '
        '"resolutions": [{'
        '  "item_description": "Clarify that webhook-router.yaml is local/untracked in README.md:74", '
        '  "status": "RESOLVED", '
        '  "evidence": "Added (local/untracked) annotation.", '
        '  "category": "SUGGESTION"'
        "}], "
        '"critical_issues": [], '
        '"minor_suggestions": []}'
    )

    rendered_body, verdict, _comments = _enforce_verdict(
        review_json, "APPROVE", pr=mock_pr, review_mode="sync"
    )
    assert verdict == "APPROVE"
    assert "Clarify that webhook-router.yaml is local/untracked" in rendered_body
    assert "✅" in rendered_body
    assert "RESOLVED" in rendered_body
    assert "No prior review items tracked" not in rendered_body


def test_sync_review_empty_resolutions_renders_placeholder_in_resolution_tracker() -> None:
    """When resolutions is empty, the Resolution Tracker section renders _None recorded._ and scorecard is Section 3."""
    data = {
        "summary": "Clean incremental update, no prior items to resolve.",
        "resolutions": [],
        "scorecard": [
            {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Clean."},
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    sync_obj = SyncReviewResponse.model_validate(data)
    md = sync_obj.to_markdown(verdict="APPROVE")
    assert "### 2. Resolution Tracker\n\n_None recorded._" in md
    assert "No prior review items tracked" not in md
    assert "### 3. Audit Dimension Scorecard" in md
    assert "### 1. Synchronization Summary" in md


def test_sync_review_with_resolutions_renders_resolution_tracker() -> None:
    """When resolutions exist, the Resolution Tracker section must appear with correct numbering."""
    data = {
        "summary": "Addressed prior findings.",
        "resolutions": [
            {
                "item_description": "Fix null check in handler",
                "status": "RESOLVED",
                "evidence": "Added None guard at handler.py:42.",
                "category": "CRITICAL",
            }
        ],
        "scorecard": [
            {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Clean."},
        ],
        "critical_issues": [],
        "minor_suggestions": [],
    }
    sync_obj = SyncReviewResponse.model_validate(data)
    md = sync_obj.to_markdown(verdict="APPROVE")
    # Resolution Tracker section must appear at section 2
    assert "### 2. Resolution Tracker" in md
    assert "Fix null check in handler" in md
    assert "✅" in md
    assert "RESOLVED" in md
    # Scorecard should be section 3
    assert "### 3. Audit Dimension Scorecard" in md


def test_sync_review_renders_context_gaps_in_section_8_and_allows_approve() -> None:
    """SyncReviewResponse renders context_gaps in Section 8 and stays eligible for APPROVE."""
    from webhook_agent.review.formatter import calculate_sync_verdict

    data = {
        "summary": "Clean incremental update.",
        "resolutions": [],
        "scorecard": [
            {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Checked."},
        ],
        "critical_issues": [],
        "minor_suggestions": [],
        "risks_and_edge_cases": [{"risk": "Assumes default timeout.", "recommendation": "Keep."}],
        "verified_invariants": ["src/app.py:12: `return ok` verified."],
        "semantic_invariants": ["Preserve non-blocking APPROVE contract."],
        "unverified_claims": [],
        "context_gaps": ["Offline pytest run only; Cloud Run not deployed."],
    }
    sync_obj = SyncReviewResponse.model_validate(data)
    assert calculate_sync_verdict(sync_obj) == "APPROVE"
    md = sync_obj.to_markdown(verdict="APPROVE")
    assert "### 8. Residual Uncertainty & Context Gaps" in md
    assert "* **Context Gaps:** Offline pytest run only; Cloud Run not deployed." in md


def test_sync_review_without_prior_reviews_preserves_risks_and_context_gaps() -> None:
    """Fallback to initial layout when has_prior_reviews=False must not drop Section 5 or Section 8 context_gaps."""
    from webhook_agent.review.formatter import render_sync_review_markdown

    sync_obj = SyncReviewResponse.model_validate(
        {
            "summary": "First structured audit.",
            "resolutions": [],
            "scorecard": [
                {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Checked."},
            ],
            "critical_issues": [],
            "minor_suggestions": [],
            "risks_and_edge_cases": [
                {
                    "risk": "Cold start latency budget assumes <2s.",
                    "recommendation": "Monitor startup.",
                }
            ],
            "verified_invariants": ["src/app.py:12: `return ok` verified."],
            "semantic_invariants": ["Preserve fallback rendering parity."],
            "unverified_claims": [],
            "context_gaps": ["Mocked GitHub client only."],
        }
    )
    md = render_sync_review_markdown(sync_obj, verdict="APPROVE", has_prior_reviews=False)
    assert "### 5. Potential Risks & Edge Cases" in md
    assert "Cold start latency budget assumes <2s." in md
    assert "### 8. Residual Uncertainty & Context Gaps" in md
    assert "* **Context Gaps:** Mocked GitHub client only." in md


def test_normalize_sync_review_payload_preserves_and_strips_context_gaps() -> None:
    """normalize_sync_review_payload strips whitespace and drops empty context_gaps entries."""
    from webhook_agent.review.normalizer import normalize_sync_review_payload

    normalized = normalize_sync_review_payload(
        {
            "summary": "Clean sync.",
            "context_gaps": ["  Offline tests only.  ", "", "   ", None],
        }
    )
    assert normalized["context_gaps"] == ["Offline tests only."]
