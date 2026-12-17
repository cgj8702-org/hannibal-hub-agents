"""Unit tests for the Decisions API (gemini-decision-2) scorecard evaluator."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from webhook_agent.review.decisions_scorecard import (
    SCORECARD_DIMENSIONS,
    evaluate_scorecard_with_decisions,
)
from webhook_agent.review.schemas import ScorecardItem


def _base_deterministic_items() -> dict[str, ScorecardItem]:
    return {
        key: ScorecardItem(dimension=dim, status="PASS", notes="Clean")
        for key, dim in SCORECARD_DIMENSIONS.items()
    }


@pytest.mark.unit
@pytest.mark.asyncio
async def test_sdk_decisions_create_all_pass_high_confidence() -> None:
    """All 5 dimensions pass with >= 0.85 confidence without escalating to ADK."""
    client = MagicMock()
    client.decisions.create.return_value = SimpleNamespace(
        decision="PASS",
        confidence=0.92,
        rationale="Verified clean by gemini-decision-2.",
    )

    updated, escalate = await evaluate_scorecard_with_decisions(
        "diff --git a/a.py b/a.py\n+x = 1\n",
        _base_deterministic_items(),
        client=client,
    )

    assert escalate is False
    assert client.decisions.create.call_count == 5
    for key in SCORECARD_DIMENSIONS:
        assert updated[key].status == "PASS"
        assert "gemini-decision-2" in updated[key].notes


@pytest.mark.unit
@pytest.mark.asyncio
async def test_deterministic_fail_floor_preserved() -> None:
    """A proven deterministic FAIL cannot be overturned by Decisions API."""
    items = _base_deterministic_items()
    items["deterministic_security_scorecard_item"] = ScorecardItem(
        dimension="Security & Secrets",
        status="FAIL",
        notes="Hardcoded secret detected.",
    )
    client = MagicMock()
    client.decisions.create.return_value = SimpleNamespace(
        decision="PASS",
        confidence=0.99,
        rationale="Looks fine.",
    )

    updated, escalate = await evaluate_scorecard_with_decisions(
        "diff --git a/a.py b/a.py\n+SECRET = 'abc'\n",
        items,
        client=client,
    )

    assert escalate is True
    assert client.decisions.create.call_count == 4
    assert updated["deterministic_security_scorecard_item"].status == "FAIL"
    assert updated["deterministic_security_scorecard_item"].notes == "Hardcoded secret detected."


@pytest.mark.unit
@pytest.mark.asyncio
async def test_decisions_fail_or_warn_escalates_to_adk() -> None:
    """High-confidence FAIL or WARN from Decisions API escalates to ADK."""
    client = MagicMock()
    client.decisions.create.return_value = SimpleNamespace(
        decision="FAIL",
        confidence=0.95,
        rationale="Detected logic defect.",
    )
    updated, escalate = await evaluate_scorecard_with_decisions(
        "diff --git a/a.py b/a.py\n+while True: pass\n",
        {},
        client=client,
    )
    assert escalate is True
    assert updated["deterministic_logic_scorecard_item"].status == "FAIL"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_low_confidence_escalates_to_adk() -> None:
    """Confidence below 0.85 triggers escalation to the full ADK agent."""
    client = MagicMock()
    client.decisions.create.return_value = SimpleNamespace(
        decision="PASS",
        confidence=0.72,
        rationale="Uncertain.",
    )

    _, escalate = await evaluate_scorecard_with_decisions(
        "diff --git a/a.py b/a.py\n+x = 1\n",
        _base_deterministic_items(),
        client=client,
    )

    assert escalate is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_api_exception_escalates_to_adk() -> None:
    """An exception from client.decisions.create triggers escalation to ADK."""
    client = MagicMock()
    client.decisions.create.side_effect = RuntimeError("v1beta unavailable")

    _, escalate = await evaluate_scorecard_with_decisions(
        "diff --git a/a.py b/a.py\n+x = 1\n",
        _base_deterministic_items(),
        client=client,
    )

    assert escalate is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_rest_fallback_when_sdk_lacks_decisions() -> None:
    """Falls back to httpx v1beta :decide when client.decisions is absent."""
    client = SimpleNamespace()  # No .decisions attribute
    mock_resp = MagicMock()
    mock_resp.raise_for_status = MagicMock()
    mock_resp.json.return_value = {
        "decision": "WARN",
        "confidence": 0.90,
        "rationale": "Minor edge case.",
    }

    with patch("webhook_agent.review.decisions_scorecard.httpx.AsyncClient") as mock_http_cls:
        mock_http = AsyncMock()
        mock_http.post.return_value = mock_resp
        mock_http_cls.return_value.__aenter__.return_value = mock_http

        updated, escalate = await evaluate_scorecard_with_decisions(
            "diff --git a/a.py b/a.py\n+x = 1\n",
            _base_deterministic_items(),
            client=client,
        )

    assert escalate is True
    assert mock_http.post.call_count == 5
    assert updated["deterministic_logic_scorecard_item"].status == "WARN"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_classify_pr_fast_path_trivial_docs_high_confidence() -> None:
    from webhook_agent.review.fast_path import classify_pr_fast_path_with_decisions

    mock_client = MagicMock()
    mock_client.decisions.create.return_value = SimpleNamespace(
        decision="trivial_docs_or_formatting", confidence=0.95
    )
    label, conf = await classify_pr_fast_path_with_decisions(
        "diff --git a/README.md b/README.md\n+hello",
        ["README.md"],
        client=mock_client,
    )
    assert label == "trivial_docs_or_formatting"
    assert conf == 0.95


@pytest.mark.unit
@pytest.mark.asyncio
async def test_classify_pr_fast_path_low_confidence_escalates() -> None:
    from webhook_agent.review.fast_path import classify_pr_fast_path_with_decisions

    mock_client = MagicMock()
    mock_client.decisions.create.return_value = SimpleNamespace(
        decision="trivial_docs_or_formatting", confidence=0.60
    )
    label, conf = await classify_pr_fast_path_with_decisions(
        "diff --git a/README.md b/README.md\n+hello",
        ["README.md"],
        client=mock_client,
    )
    assert label == "needs_full_review"
    assert conf == 0.60


@pytest.mark.unit
@pytest.mark.asyncio
async def test_classify_pr_fast_path_api_error_escalates() -> None:
    from webhook_agent.review.fast_path import classify_pr_fast_path_with_decisions

    mock_client = MagicMock()
    mock_client.decisions.create.side_effect = RuntimeError("boom")
    label, conf = await classify_pr_fast_path_with_decisions(
        "diff --git a/README.md b/README.md\n+hello",
        ["README.md"],
        client=mock_client,
    )
    assert label == "needs_full_review"
    assert conf == 0.0


@pytest.mark.unit
@pytest.mark.asyncio
async def test_dimension_specific_rubrics_passed_to_decisions_api() -> None:
    """Each of the 5 scorecard dimensions sends its own tailored rubric criteria."""
    from webhook_agent.review.decisions_scorecard import (
        SCORECARD_DIMENSION_CRITERIA,
        SCORECARD_DIMENSIONS,
    )

    assert set(SCORECARD_DIMENSIONS.values()) == set(SCORECARD_DIMENSION_CRITERIA.keys())

    client = MagicMock()
    client.decisions.create.return_value = SimpleNamespace(
        answers={"scorecard": SimpleNamespace(choice="PASS", confidence=0.95, rationale="OK")}
    )

    _, escalate = await evaluate_scorecard_with_decisions(
        "diff --git a/a.py b/a.py\n+x = 1\n",
        {},
        client=client,
    )

    assert escalate is False
    seen_criteria = [
        call.kwargs["questions"]["scorecard"]["criteria"]
        for call in client.decisions.create.call_args_list
    ]
    assert len(seen_criteria) == 5
    for expected_dim in SCORECARD_DIMENSIONS.values():
        assert SCORECARD_DIMENSION_CRITERIA[expected_dim] in seen_criteria
