"""Decisions API (gemini-decision-2) scorecard evaluator.

Evaluates the 5 formal-audit scorecard dimensions in parallel with calibrated
confidence gating, preserving deterministic FAIL floors and escalating to the
full ADK agent on low confidence, ERROR/UNKNOWN, or API errors.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal, cast

import httpx
from google import genai

from webhook_agent.models.rate_limiter import get_active_api_key
from webhook_agent.review.schemas import ScorecardItem

logger = logging.getLogger("webhook_agent.review.decisions_scorecard")

DECISIONS_MODEL = "gemini-decision-2"
DECISIONS_REST_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
DEFAULT_CONFIDENCE_THRESHOLD = 0.85

SCORECARD_CHOICE_CRITERIA: dict[str, str] = {
    "PASS": "No defects, regressions, or policy violations found for this dimension.",
    "WARN": "Minor concern or edge case that warrants human or full-agent attention.",
    "FAIL": "Clear defect, bug, security issue, or missing required coverage/contract.",
    "N/A": "Dimension does not apply to the files changed in this diff.",
}

SCORECARD_DIMENSION_CRITERIA: dict[str, dict[str, str]] = {
    "Logic & Boundaries": {
        "PASS": "Control flow, boundary conditions (None/empty/bounds), loop termination, and error handling are sound.",
        "WARN": "Minor edge case, defensive guard, or silent exception fallback that should be reviewed.",
        "FAIL": "Clear logic bug, off-by-one, unhandled None/empty input, or unbounded loop.",
        "N/A": "Diff contains only non-executable documentation, comments, or formatting.",
    },
    "Concurrency & State": {
        "PASS": "Shared mutable state is properly synchronized, async paths avoid blocking I/O, and locks/transactions are preserved.",
        "WARN": "Potential race condition, uncached shared state, or blocking call in an async path worth checking.",
        "FAIL": "Removes required locks/transactions, introduces a clear race condition, or deadlocks.",
        "N/A": "Diff introduces or modifies no concurrent, async, or shared-state code.",
    },
    "Security & Secrets": {
        "PASS": "No hardcoded credentials, secret leaks in URLs/logs, path traversal, or auth/HMAC/policy bypasses.",
        "WARN": "Minor security hardening concern (e.g., overly broad permissions or missing input sanitization).",
        "FAIL": "Exposes secrets/API keys, weakens auth/HMAC verification, or introduces injection/traversal.",
        "N/A": "Diff touches no security-sensitive, auth, secret, or external input handling code.",
    },
    "Contract Integrity": {
        "PASS": "Function signatures, Pydantic/API schemas, exports (__all__), and all modified callers stay consistent.",
        "WARN": "Minor contract drift, missing export, or optional field mismatch that may affect callers.",
        "FAIL": "Breaking signature/schema change without updating callers, or violates an explicit API contract.",
        "N/A": "Diff makes no changes to public interfaces, schemas, or cross-module contracts.",
    },
    "Test Coverage & Regressions": {
        "PASS": "New or modified behavior has meaningful, non-tautological unit test assertions.",
        "WARN": "Modified executable code lacks direct new test cases or relies on indirect coverage.",
        "FAIL": "Contains tautological/fraudulent tests, deletes critical assertions, or breaks test invariants.",
        "N/A": "Diff modifies only documentation, comments, or non-executable assets.",
    },
}

# Maps execution.py / pre_audit_compiler event_data keys to human-readable dimensions.
SCORECARD_DIMENSIONS: dict[str, str] = {
    "deterministic_logic_scorecard_item": "Logic & Boundaries",
    "deterministic_concurrency_scorecard_item": "Concurrency & State",
    "deterministic_security_scorecard_item": "Security & Secrets",
    "deterministic_contract_scorecard_item": "Contract Integrity",
    "deterministic_test_scorecard_item": "Test Coverage & Regressions",
}


def _coerce_scorecard_item(
    key: str,
    raw: Any,
    fallback: ScorecardItem | None,
) -> ScorecardItem:
    dimension = fallback.dimension if fallback else SCORECARD_DIMENSIONS.get(key, key)
    if isinstance(raw, ScorecardItem):
        return raw
    if isinstance(raw, dict):
        return ScorecardItem(
            dimension=str(raw.get("dimension") or dimension),
            status=raw.get("status") or "UNKNOWN",
            notes=str(raw.get("notes") or ""),
        )
    return fallback or ScorecardItem(dimension=dimension, status="UNKNOWN", notes="")


def _extract_decision_result(
    response: Any, question_id: str = "scorecard"
) -> tuple[str, float, str]:
    """Extract (status, confidence, notes) from SDK or REST decision response."""
    if isinstance(response, dict):
        answers = response.get("answers")
        if isinstance(answers, dict) and question_id in answers:
            ans = answers[question_id]
            status = str(ans.get("choice") or ans.get("decision") or "UNKNOWN").upper()
            confidence = float(ans.get("confidence", 0.0) or 0.0)
            notes = str(ans.get("rationale") or ans.get("notes") or "")
            return status, confidence, notes
        status = str(
            response.get("choice")
            or response.get("decision")
            or response.get("status")
            or "UNKNOWN"
        ).upper()
        confidence = float(response.get("confidence", 0.0) or 0.0)
        notes = str(response.get("rationale") or response.get("notes") or "")
        return status, confidence, notes

    answers_attr = getattr(response, "answers", None)
    if isinstance(answers_attr, dict) and question_id in answers_attr:
        ans_obj = answers_attr[question_id]
        if isinstance(ans_obj, dict):
            return _extract_decision_result(ans_obj, question_id)
        status = str(
            getattr(ans_obj, "choice", None) or getattr(ans_obj, "decision", None) or "UNKNOWN"
        ).upper()
        confidence = float(getattr(ans_obj, "confidence", 0.0) or 0.0)
        notes = str(getattr(ans_obj, "rationale", None) or getattr(ans_obj, "notes", None) or "")
        return status, confidence, notes

    status = str(
        getattr(response, "choice", None)
        or getattr(response, "decision", None)
        or getattr(response, "status", None)
        or "UNKNOWN"
    ).upper()
    confidence = float(getattr(response, "confidence", 0.0) or 0.0)
    notes = str(getattr(response, "rationale", None) or getattr(response, "notes", None) or "")
    return status, confidence, notes


async def _call_decisions_api(
    *,
    client: Any,
    api_key: str,
    dimension: str,
    diff_text: str,
    deterministic_item: ScorecardItem,
) -> tuple[str, float, str]:
    """Call client.decisions.create when available, else v1beta REST /v1beta/decisions."""
    input_text = (
        f"Deterministic pre-audit status for '{dimension}': {deterministic_item.status} "
        f"({deterministic_item.notes}).\n\nDiff:\n{diff_text[:12000]}"
    )
    criteria = SCORECARD_DIMENSION_CRITERIA.get(dimension, SCORECARD_CHOICE_CRITERIA)
    questions = {
        "scorecard": {
            "type": "choice",
            "instructions": f"Evaluate this PR diff for the '{dimension}' audit dimension.",
            "criteria": criteria,
        }
    }
    decisions_iface = getattr(client, "decisions", None)
    if decisions_iface is not None and hasattr(decisions_iface, "create"):
        result = await asyncio.to_thread(
            decisions_iface.create,
            model=DECISIONS_MODEL,
            input=input_text,
            questions=questions,
        )
        return _extract_decision_result(result, "scorecard")

    async with httpx.AsyncClient(timeout=20.0) as http_client:
        resp = await http_client.post(
            DECISIONS_REST_URL,
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            json={
                "model": DECISIONS_MODEL,
                "input": input_text,
                "questions": questions,
            },
        )
        resp.raise_for_status()
        return _extract_decision_result(resp.json(), "scorecard")


async def evaluate_scorecard_with_decisions(
    diff_text: str,
    deterministic_items: dict[str, Any],
    *,
    client: Any | None = None,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
) -> tuple[dict[str, ScorecardItem], bool]:
    """Evaluate the 5 scorecard dimensions in parallel using gemini-decision-2.

    Args:
        diff_text: Unified PR diff text to evaluate.
        deterministic_items: Mapping of deterministic scorecard keys to
            ScorecardItem (or dict) from pre_audit_compiler.
        client: Optional google.genai.Client (or mock) for testing.
        confidence_threshold: Minimum calibrated confidence required to avoid
            escalating to the full ADK agent.

    Returns:
        Tuple of (updated_items, escalate_to_adk).
    """
    api_key = ""
    if client is None:
        api_key = get_active_api_key()
        client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

    updated: dict[str, ScorecardItem] = {}
    pending_keys: list[str] = []
    escalate_to_adk = False

    for key in SCORECARD_DIMENSIONS:
        item = _coerce_scorecard_item(key, deterministic_items.get(key), None)
        updated[key] = item
        if item.status == "FAIL":
            # Deterministic floor: proven FAIL cannot be overturned and must escalate to ADK.
            escalate_to_adk = True
            continue
        pending_keys.append(key)

    if not pending_keys:
        return updated, escalate_to_adk

    tasks = [
        _call_decisions_api(
            client=client,
            api_key=api_key,
            dimension=updated[key].dimension,
            diff_text=diff_text,
            deterministic_item=updated[key],
        )
        for key in pending_keys
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    for key, result in zip(pending_keys, results, strict=True):
        if isinstance(result, BaseException):
            logger.warning("Decisions API failed for %s: %s; escalating to ADK", key, result)
            escalate_to_adk = True
            continue

        status, confidence, notes = result
        if confidence < confidence_threshold:
            logger.info(
                "Decisions API low confidence for %s (%.2f < %.2f); escalating to ADK",
                key,
                confidence,
                confidence_threshold,
            )
            escalate_to_adk = True
            continue

        coerced = ScorecardItem(
            dimension=updated[key].dimension,
            status=cast(
                Literal["PASS", "WARN", "FAIL", "N/A", "UNKNOWN", "ERROR"],
                status,
            ),
            notes=notes or updated[key].notes,
        )
        if coerced.status in {"ERROR", "UNKNOWN"}:
            escalate_to_adk = True
            continue

        updated[key] = coerced
        if coerced.status not in {"PASS", "N/A"}:
            escalate_to_adk = True

    return updated, escalate_to_adk
