"""Review verdict enforcement, payload extraction, and guarded formal review submission.

Extracted from webhook_agent.py as Phase 3 of codebase modularization.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
from typing import Any, Literal, cast

from webhook_agent.analysis.diff_filter import filter_review_diff
from webhook_agent.review.critic import CriticEngine, SeverityGovernor
from webhook_agent.review.formatter import (
    calculate_strict_verdict,
    calculate_sync_verdict,
    clamp_verdict,
    extract_json_payload,
    normalize_code_review_dict,
    normalize_sync_review_dict,
    parse_text_review_to_dict,
    render_code_review_markdown,
    render_sync_review_markdown,
)
from webhook_agent.review.hunter import HunterEngine
from webhook_agent.review.schemas import CodeReviewResponse, ScorecardItem, SyncReviewResponse
from webhook_agent.review.writeback_policy import _COMMENT_RATE_LIMITER, _review_lock
from webhook_agent.state.review_idempotency import review_claim_registry

logger = logging.getLogger("webhook_agent.review_enforcer")


def is_contract_dimension(dim: str) -> bool:
    """Check if a scorecard dimension corresponds to Dimension 4 (Contract Integrity)."""
    return "contract" in dim.strip().lower()


def is_security_dimension(dim: str) -> bool:
    """Check if a scorecard dimension corresponds to Dimension 3 (Security & Secrets)."""
    d = dim.strip().lower()
    return "security" in d or "secret" in d


def is_test_coverage_dimension(dim: str) -> bool:
    """Check if a scorecard dimension corresponds to Dimension 5 (Test Coverage & Regressions)."""
    d = dim.strip().lower()
    return "test" in d or "coverage" in d or "regression" in d


def is_concurrency_dimension(dim: str) -> bool:
    """Check if a scorecard dimension corresponds to Dimension 2 (Concurrency & State)."""
    d = dim.strip().lower()
    return "concurrency" in d or "state" in d or "thread" in d or "async" in d


def is_logic_dimension(dim: str) -> bool:
    """Check if a scorecard dimension corresponds to Dimension 1 (Logic & Boundaries)."""
    d = dim.strip().lower()
    return "logic" in d or "boundary" in d or "boundaries" in d


TOP_LEVEL_REVIEW_KEYS: frozenset[str] = frozenset(
    {
        "executive_summary",
        "summary",
        "scorecard",
        "critical_issues",
        "minor_suggestions",
        "resolutions",
        "candidate_findings",
        "verified_invariants",
    }
)


def matches_dimension(scorecard_dim: str, target_dim: str) -> bool:
    """Check if a scorecard dimension matches the target dimension."""
    s_dim = scorecard_dim.strip().lower()
    t_dim = target_dim.strip().lower()
    if s_dim == t_dim:
        return True
    if "contract" in t_dim and "contract" in s_dim:
        return True
    if ("security" in t_dim or "secret" in t_dim) and ("security" in s_dim or "secret" in s_dim):
        return True
    if ("concurrency" in t_dim or "thread" in t_dim) and (
        "concurrency" in s_dim or "thread" in s_dim
    ):
        return True
    if ("logic" in t_dim or "boundary" in t_dim) and ("logic" in s_dim or "boundary" in s_dim):
        return True
    return bool(
        ("test" in t_dim or "coverage" in t_dim) and ("test" in s_dim or "coverage" in s_dim)
    )


def has_grounding_bypass_label(pr: Any) -> bool:
    """Check if the PR has the emergency owner bypass label (skip-grounding-gate)."""
    if pr is None:
        return False
    with contextlib.suppress(Exception):
        labels = getattr(pr, "labels", None)
        if labels is None and hasattr(pr, "get_labels"):
            labels = list(pr.get_labels())
        if labels:
            label_names = {(getattr(lbl, "name", "") or str(lbl)).strip().lower() for lbl in labels}
            return any(
                b in label_names
                for b in ("skip-grounding-gate", "skip-grounding", "bypass-grounding")
            )
    return False


def is_repo_with_native_stale_review_dismissal(repo_name: str) -> bool:
    """Check if repository has native GitHub branch protection auto-dismissing stale reviews.

    When native stale review dismissal is enabled on GitHub, the bot skips manual
    review dismissal to avoid redundant API calls and confusing timeline dismissal events.
    """
    from webhook_agent.constants import DEFAULT_NATIVE_STALE_REVIEW_DISMISSAL_REPOS

    configured = os.getenv(
        "NATIVE_STALE_REVIEW_DISMISSAL_REPOS",
        DEFAULT_NATIVE_STALE_REVIEW_DISMISSAL_REPOS,
    )
    if not configured or not repo_name:
        return False
    exempt_repos: set[str] = set()
    for r in configured.split(","):
        entry = r.strip().lower()
        if entry:
            exempt_repos.add(entry)
            exempt_repos.add(entry.rpartition("/")[-1])
    repo_clean = repo_name.strip().lower()
    simple_name = repo_clean.rpartition("/")[-1]
    return repo_clean in exempt_repos or simple_name in exempt_repos


def _handle_strict_grounding_gate(
    has_hard: bool,
    grounding_issues: list[Any],
    pr: Any,
    pr_label: str,
    enforced_verdict: str,
) -> str:
    """Apply strict grounding gate downgrade if hard issues exist and emergency bypass is not set."""
    from webhook_agent.review.grounding import hard_reasons, strict_grounding_enabled

    if not strict_grounding_enabled() or not has_hard:
        return enforced_verdict

    if has_grounding_bypass_label(pr):
        logger.info(
            "Strict Grounding Gate: Bypassed via emergency label 'skip-grounding-gate' on %s",
            pr_label,
        )
        return enforced_verdict

    logger.warning(
        "Strict Grounding Gate: Hard citation failures on %s: %s",
        pr_label,
        hard_reasons(grounding_issues),
    )
    if enforced_verdict == "APPROVE":
        logger.warning(
            "Strict Grounding Gate: Downgrading APPROVE to COMMENT due to ungrounded citations."
        )
        return "COMMENT"
    return enforced_verdict


def _diff_touches_python(diff_text: str) -> bool:
    """Return True when a unified diff modifies a Python file.

    Deliberately narrow: the deterministic audit dimensions are symbol/probe scans of
    ``src/`` and ``tests/``, so a docs-only or config-only diff has nothing for them to
    verify and must not be reported as unverified.
    """
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            if line[len("+++ b/") :].strip().endswith((".py", ".pyi")):
                return True
    return False


def _unverified_item(
    dimension: str, reason: str = "deterministic analysis did not run"
) -> ScorecardItem:
    """Return an UNKNOWN item for a dimension whose deterministic analysis never ran."""
    return ScorecardItem(
        dimension=dimension,
        status="UNKNOWN",
        notes=(
            f"UNVERIFIED: deterministic analysis for '{dimension}' did not run for this "
            f"review ({reason}), so it could not be checked."
        ),
    )


def _is_workspace_present() -> bool:
    """Safely check if an active PR workspace is present without static boundary violation."""
    import sys

    env_mod = sys.modules.get("webhook_agent.environment.context")
    if env_mod and hasattr(env_mod, "get_active_environment"):
        try:
            return env_mod.get_active_environment() is not None
        except Exception:
            return False
    try:
        import importlib

        env_mod = importlib.import_module("webhook_agent.environment.context")
        return getattr(env_mod, "get_active_environment", lambda: None)() is not None
    except Exception:
        return False


def _has_review_findings_or_warnings(obj: Any) -> bool:
    """Return True if a review response has non-empty actionable issues, warnings, risks, or unverified claims."""
    if not obj:
        return False
    if getattr(obj, "critical_issues", None):
        return True
    if getattr(obj, "minor_suggestions", None):
        return True
    if getattr(obj, "unverified_claims", None):
        return True
    risks = getattr(obj, "risks_and_edge_cases", None) or []
    for r in risks:
        rec = getattr(r, "recommendation", None) or (
            r.get("recommendation") if isinstance(r, dict) else ""
        )
        if rec and str(rec).strip():
            return True
    scorecard = getattr(obj, "scorecard", []) or []
    for sc in scorecard:
        sc_status = getattr(sc, "status", "")
        if sc_status in ("WARN", "FAIL", "UNKNOWN", "ERROR"):
            return True
    return False


def apply_scorecard_floor(
    scorecard: list[ScorecardItem],
    deterministic_item: ScorecardItem,
) -> list[ScorecardItem]:
    """Enforce deterministic floor on scorecard dimensions (Golden Asymmetry).

    The LLM has zero authority to overturn a deterministic FAIL or WARN.
    - If deterministic status is FAIL, the dimension status is strictly locked to FAIL.
    - If deterministic status is WARN, the dimension status cannot be upgraded to PASS or N/A.
    - If deterministic status is ERROR, the dimension status cannot be upgraded to PASS or N/A.
    - If the dimension was omitted by the LLM, the deterministic item is appended.
    """
    updated: list[ScorecardItem] = []
    found = False

    for item in scorecard:
        if matches_dimension(item.dimension, deterministic_item.dimension):
            found = True
            new_status = item.status
            new_notes = item.notes

            if deterministic_item.status == "FAIL":
                if item.status != "FAIL":
                    logger.warning(
                        "Deterministic Floor: Overriding LLM %s status on '%s' to FAIL: %s",
                        item.status,
                        item.dimension,
                        deterministic_item.notes,
                    )
                    new_status = "FAIL"
                    new_notes = deterministic_item.notes
            elif deterministic_item.status == "WARN":
                if item.status in ("PASS", "N/A"):
                    logger.warning(
                        "Deterministic Floor: Overriding LLM %s status on '%s' to WARN: %s",
                        item.status,
                        item.dimension,
                        deterministic_item.notes,
                    )
                    new_status = "WARN"
                    new_notes = deterministic_item.notes
            elif deterministic_item.status in ("ERROR", "UNKNOWN"):
                if item.status in ("PASS", "N/A"):
                    logger.warning(
                        "Deterministic Floor: Overriding LLM %s status on '%s' to %s: %s",
                        item.status,
                        item.dimension,
                        deterministic_item.status,
                        deterministic_item.notes,
                    )
                    new_status = deterministic_item.status
                    new_notes = deterministic_item.notes

            updated.append(
                ScorecardItem(
                    dimension=item.dimension,
                    status=new_status,
                    notes=new_notes,
                )
            )
        else:
            updated.append(item)

    if not found:
        updated.append(deterministic_item)

    return updated


def _apply_citation_grounding(
    review_obj: Any,
    diff_text: str,
    changed_paths: list[str] | None = None,
    pr_label: str = "",
) -> tuple[list[Any], bool]:
    """Verify citations against PR diff in shadow mode, logging telemetry.

    Returns (grounding_issues, has_hard_issues).
    """
    if not diff_text:
        return [], False

    from webhook_agent.review.grounding import (
        extract_grounding_findings,
        verify_citations,
    )

    findings = extract_grounding_findings(review_obj)
    if not findings:
        return [], False

    issues = verify_citations(findings, diff_text, changed_paths=changed_paths)
    if issues:
        issue_summary = [
            f"{getattr(i, 'severity', 'hard')}:{getattr(i, 'code', 'unknown')}" for i in issues
        ]
        logger.info(
            "🔎 [Grounding Telemetry] PR %s: %d ungrounded citation(s): %s",
            pr_label or "?",
            len(issues),
            issue_summary,
        )

    has_hard = any(getattr(i, "is_hard", False) for i in issues)
    return issues, has_hard


def _demote_lockfile_unverified_claims(
    review_obj: CodeReviewResponse | SyncReviewResponse,
    changed_paths: list[str] | None,
) -> None:
    """Move generic unverified_claims into context_gaps on clean lockfile-only PRs."""
    if (
        _is_lockfile_only_pr(changed_paths)
        and not review_obj.critical_issues
        and not review_obj.minor_suggestions
        and getattr(review_obj, "unverified_claims", None)
        and all(
            getattr(s, "status", None) in ("PASS", "N/A")
            for s in (getattr(review_obj, "scorecard", None) or [])
        )
    ):
        existing_gaps = list(getattr(review_obj, "context_gaps", None) or [])
        for claim in review_obj.unverified_claims:
            if claim not in existing_gaps:
                existing_gaps.append(claim)
        if hasattr(review_obj, "context_gaps"):
            review_obj.context_gaps = existing_gaps
        review_obj.unverified_claims = []


def _finalize_enforced_review(
    review_obj: CodeReviewResponse | SyncReviewResponse,
    *,
    critic_engine: CriticEngine,
    det_contract_item: ScorecardItem | None,
    det_security_item: ScorecardItem | None,
    det_test_item: ScorecardItem | None,
    det_concurrency_item: ScorecardItem | None = None,
    det_logic_item: ScorecardItem | None = None,
    diff_for_grounding: str,
    diff_text: str,
    changed_paths: list[str],
    head_sha: str,
    pr: Any,
    pr_label: str,
    bot_reviews: list[Any],
    existing_comments_data: list[dict[str, Any]],
    review_budget: int | None,
    has_prior_reviews: bool,
    is_intended_request_changes: bool,
    is_body_comment: bool,
    is_caller_comment: bool,
    is_text: bool = False,
    deterministic_locations: set[tuple[str, int]] | None = None,
    round_number: int = 1,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Finalize review object by applying scorecard floors, invariants, grounding, guardrails, comments, and markdown rendering."""
    if det_contract_item is not None:
        review_obj.scorecard = apply_scorecard_floor(review_obj.scorecard, det_contract_item)
    if det_security_item is not None:
        review_obj.scorecard = apply_scorecard_floor(review_obj.scorecard, det_security_item)
    if det_test_item is not None:
        review_obj.scorecard = apply_scorecard_floor(review_obj.scorecard, det_test_item)
    if det_concurrency_item is not None:
        review_obj.scorecard = apply_scorecard_floor(review_obj.scorecard, det_concurrency_item)
    if det_logic_item is not None:
        review_obj.scorecard = apply_scorecard_floor(review_obj.scorecard, det_logic_item)

    review_obj.critical_issues, review_obj.minor_suggestions = (
        critic_engine.partition_and_filter_issues(
            review_obj.critical_issues, review_obj.minor_suggestions
        )
    )

    if round_number > 2 and isinstance(review_obj, SyncReviewResponse):
        if review_obj.minor_suggestions:
            logger.info(
                "Late-Round Blocker Narrowing (round %d > 2): Pruned %d minor suggestions to prevent review fatigue",
                round_number,
                len(review_obj.minor_suggestions),
            )
            review_obj.minor_suggestions = []

        if review_obj.verdict == "COMMENT" and not review_obj.critical_issues:
            has_scorecard_warning = any(
                (getattr(sc, "status", "") or "").upper() in ("FAIL", "WARN", "UNKNOWN", "ERROR")
                for sc in (getattr(review_obj, "scorecard", []) or [])
            )
            has_unresolved_items = any(r.status == "UNRESOLVED" for r in review_obj.resolutions)
            if not has_scorecard_warning and not has_unresolved_items:
                logger.info(
                    "Late-Round Blocker Narrowing (round %d > 2): Upgraded verdict COMMENT -> APPROVE (all blockers clear)",
                    round_number,
                )
                review_obj.verdict = "APPROVE"

    if isinstance(review_obj, SyncReviewResponse):
        # Programmatic hallucination guard: clear resolutions if no prior review
        # had actionable items (critical issues, suggestions, or risks)
        if pr is not None and review_obj.resolutions:
            from webhook_agent.review.metadata import has_actionable_findings

            prior_had_findings = any(
                has_actionable_findings(
                    getattr(r, "body", "") or "",
                    getattr(r, "state", ""),
                )
                for r in bot_reviews
            )
            if not prior_had_findings:
                logger.warning(
                    "Resolution hallucination guard: Cleared %d fabricated resolutions (no prior actionable findings exist in bot reviews)",
                    len(review_obj.resolutions),
                )
                review_obj.resolutions = []

        if review_obj.resolutions:
            from webhook_agent.github.pr_context import collect_sync_incremental_diff
            from webhook_agent.review.grounding import verify_resolutions
            from webhook_agent.review.schemas import SyncResolutionItem

            res_diff, res_paths = collect_sync_incremental_diff(
                pr,
                bot_reviews=bot_reviews,
                base_diff=diff_for_grounding,
                base_paths=changed_paths,
            )
            if res_diff:
                grounded_res = verify_resolutions(
                    review_obj.resolutions,
                    res_diff,
                    res_paths or None,
                )
                review_obj.resolutions = [
                    SyncResolutionItem.model_validate(r) for r in grounded_res
                ]

        _demote_lockfile_unverified_claims(review_obj, changed_paths)
        enforced_verdict = calculate_sync_verdict(review_obj, emit_log=False)
    else:
        _demote_lockfile_unverified_claims(review_obj, changed_paths)
        enforced_verdict = calculate_strict_verdict(review_obj, emit_log=False)

    if diff_for_grounding:
        is_code_pr = _diff_touches_python(diff_for_grounding)

        if review_obj.semantic_invariants:
            from webhook_agent.review.grounding import promote_semantic_to_verified

            promoted_v, remaining_s = promote_semantic_to_verified(
                review_obj.semantic_invariants,
                diff_for_grounding,
                changed_paths=changed_paths,
            )
            if promoted_v:
                for pv in promoted_v:
                    if pv not in review_obj.verified_invariants:
                        review_obj.verified_invariants.append(pv)
                review_obj.semantic_invariants = remaining_s

        if review_obj.verified_invariants:
            from webhook_agent.review.grounding import partition_invariants

            v_invs, s_invs = partition_invariants(
                review_obj.verified_invariants,
                diff_for_grounding,
                changed_paths=changed_paths,
            )
            review_obj.verified_invariants = v_invs
            for s in s_invs:
                if s not in review_obj.semantic_invariants:
                    review_obj.semantic_invariants.append(s)

        if not review_obj.verified_invariants and review_obj.scorecard:
            from webhook_agent.review.grounding import extract_scorecard_invariants

            recovered_invariants = extract_scorecard_invariants(
                review_obj.scorecard,
                diff_for_grounding,
                changed_paths=changed_paths,
            )
            if recovered_invariants:
                review_obj.verified_invariants = recovered_invariants

        if review_obj.semantic_invariants:
            from webhook_agent.review.grounding import (
                filter_and_ground_semantic_invariants,
            )

            grounded_sem, demoted_claims = filter_and_ground_semantic_invariants(
                review_obj.semantic_invariants,
                diff_for_grounding,
                changed_paths=changed_paths,
                head_sha=head_sha,
            )
            review_obj.semantic_invariants = grounded_sem
            for dc in demoted_claims:
                if dc not in review_obj.unverified_claims:
                    review_obj.unverified_claims.append(dc)

        from webhook_agent.review.grounding import enforce_invariant_dominance

        v_dom, s_dom, demoted_dom = enforce_invariant_dominance(
            review_obj.verified_invariants,
            review_obj.semantic_invariants,
            max_semantic=2,
            is_code_pr=is_code_pr,
        )
        review_obj.verified_invariants = v_dom
        review_obj.semantic_invariants = s_dom
        for dd in demoted_dom:
            if dd not in review_obj.unverified_claims:
                review_obj.unverified_claims.append(dd)

        # Repair model line-number drift BEFORE citation grounding telemetry,
        # inline comment anchoring, Markdown rendering, and JSON metadata serialization
        # so 1-line hunk drift does not emit false soft:context_only_line warnings.
        from .citation_repair import repair_review_object_citations

        repair_review_object_citations(review_obj, pr=pr)

        grounding_issues, has_hard = _apply_citation_grounding(
            review_obj,
            diff_for_grounding,
            changed_paths=changed_paths,
            pr_label=pr_label,
        )
        enforced_verdict = _handle_strict_grounding_gate(
            has_hard=has_hard,
            grounding_issues=grounding_issues,
            pr=pr,
            pr_label=pr_label,
            enforced_verdict=enforced_verdict,
        )
    elif pr is not None:
        from .citation_repair import repair_review_object_citations

        repair_review_object_citations(review_obj, pr=pr)

    # Clean lockfile-only / dependency-bump PRs with all PASS/N/A scorecard dimensions
    # and zero findings should not be downgraded by generic unverified_claims.
    _demote_lockfile_unverified_claims(review_obj, changed_paths)

    # Re-evaluate mechanical verdict post-grounding and dominance enforcement
    # so any invariants demoted to unverified_claims strictly clamp the verdict.
    post_grounding_verdict = (
        calculate_sync_verdict(review_obj)
        if isinstance(review_obj, SyncReviewResponse)
        else calculate_strict_verdict(review_obj)
    )
    enforced_verdict = clamp_verdict(post_grounding_verdict, enforced_verdict)

    mode_label = (
        "sync " if isinstance(review_obj, SyncReviewResponse) else ("text " if is_text else "")
    )
    if is_intended_request_changes and enforced_verdict == "APPROVE":
        logger.warning(
            "Safety Guardrail: Prevented mechanical upgrade of %sREQUEST_CHANGES to APPROVE! Enforcing REQUEST_CHANGES.",
            mode_label,
        )
        enforced_verdict = "REQUEST_CHANGES"
    elif (
        is_body_comment or (is_caller_comment and _has_review_findings_or_warnings(review_obj))
    ) and enforced_verdict == "APPROVE":
        logger.warning(
            "Safety Guardrail: Prevented mechanical upgrade of %sCOMMENT to APPROVE on review with findings/warnings! Enforcing COMMENT.",
            mode_label,
        )
        enforced_verdict = "COMMENT"

    if hasattr(review_obj, "verdict") and enforced_verdict in (
        "APPROVE",
        "REQUEST_CHANGES",
        "COMMENT",
    ):
        review_obj.verdict = cast(
            Literal["APPROVE", "REQUEST_CHANGES", "COMMENT"], enforced_verdict
        )

    inline_comments: list[dict[str, Any]] = []
    if diff_text:
        from .comment_poster import (
            build_github_review_comments,
            filter_echo_suggestions,
        )

        review_obj.minor_suggestions = filter_echo_suggestions(
            review_obj.minor_suggestions, diff_text
        )
        review_issues = list(review_obj.critical_issues) + list(review_obj.minor_suggestions)
        inline_comments, _ = build_github_review_comments(
            review_issues,
            diff_text,
            existing_comments=existing_comments_data,
            max_comments=review_budget,
            deterministic_locations=deterministic_locations,
        )

    if isinstance(review_obj, SyncReviewResponse):
        rendered_body = render_sync_review_markdown(
            review_obj, enforced_verdict, has_prior_reviews=has_prior_reviews
        )
    else:
        rendered_body = render_code_review_markdown(review_obj, enforced_verdict)

    return rendered_body, enforced_verdict, inline_comments


_LOCKFILE_ONLY_FILENAMES = frozenset(
    {
        "uv.lock",
        "pyproject.toml",
        "package-lock.json",
        "poetry.lock",
        "yarn.lock",
        "pnpm-lock.yaml",
        "Cargo.lock",
        "go.sum",
    }
)


def _is_lockfile_only_pr(changed_paths: list[str] | None) -> bool:
    """Return True when every changed path is a dependency manifest or lockfile."""
    if not changed_paths:
        return False
    from pathlib import PurePosixPath

    non_empty = [p for p in changed_paths if p]
    return bool(non_empty) and all(
        PurePosixPath(p).name in _LOCKFILE_ONLY_FILENAMES for p in non_empty
    )


def _enforce_verdict(
    body: str | None = None,
    event: str = "",
    pr: Any = None,
    review_mode: str | None = None,
    state: Any = None,
    deterministic_contract_item: ScorecardItem | None = None,
    deterministic_security_item: ScorecardItem | None = None,
    deterministic_test_item: ScorecardItem | None = None,
    deterministic_concurrency_item: ScorecardItem | None = None,
    deterministic_logic_item: ScorecardItem | None = None,
    *,
    review_obj: CodeReviewResponse | SyncReviewResponse | None = None,
) -> tuple[str, str, list[dict[str, Any]]]:
    """Programmatically enforce verdict rules based on structured JSON or Markdown text.

    Always parses and normalizes review output into strict Pydantic models (CodeReviewResponse
    or SyncReviewResponse), renders clean Markdown using render_code_review_markdown or
    render_sync_review_markdown, and generates native GitHub inline review comments with
    ```suggestion blocks for diff-anchored issues.

    Safety Invariant: A safety guardrail must ONLY downgrade verdicts (APPROVE -> REQUEST_CHANGES
    or APPROVE -> COMMENT), and must NEVER mechanically upgrade an intended REQUEST_CHANGES to APPROVE!
    """
    if review_obj is None and (not body or not body.strip()):
        raise ValueError("Unparseable review payload: empty review body")

    det_contract_item: ScorecardItem | None = deterministic_contract_item
    det_security_item: ScorecardItem | None = deterministic_security_item
    det_test_item: ScorecardItem | None = deterministic_test_item
    det_concurrency_item: ScorecardItem | None = deterministic_concurrency_item
    det_logic_item: ScorecardItem | None = deterministic_logic_item
    head_sha = str(getattr(getattr(pr, "head", None), "sha", "") or "")

    if state is not None:
        state_dict_val = (
            state.to_dict()
            if hasattr(state, "to_dict")
            else (state if isinstance(state, dict) else {})
        )
        if det_contract_item is None:
            raw_det_sc = (
                state_dict_val.get("deterministic_contract_scorecard_item")
                or state_dict_val.get("user:deterministic_contract_scorecard_item")
                or state_dict_val.get("session:deterministic_contract_scorecard_item")
            )
            if isinstance(raw_det_sc, dict):
                with contextlib.suppress(Exception):
                    det_contract_item = ScorecardItem.model_validate(raw_det_sc)
            elif isinstance(raw_det_sc, ScorecardItem):
                det_contract_item = raw_det_sc

        if det_security_item is None:
            raw_sec_sc = (
                state_dict_val.get("deterministic_security_scorecard_item")
                or state_dict_val.get("user:deterministic_security_scorecard_item")
                or state_dict_val.get("session:deterministic_security_scorecard_item")
            )
            if isinstance(raw_sec_sc, dict):
                with contextlib.suppress(Exception):
                    det_security_item = ScorecardItem.model_validate(raw_sec_sc)
            elif isinstance(raw_sec_sc, ScorecardItem):
                det_security_item = raw_sec_sc

        if det_test_item is None:
            raw_test_sc = (
                state_dict_val.get("deterministic_test_scorecard_item")
                or state_dict_val.get("user:deterministic_test_scorecard_item")
                or state_dict_val.get("session:deterministic_test_scorecard_item")
            )
            if isinstance(raw_test_sc, dict):
                with contextlib.suppress(Exception):
                    det_test_item = ScorecardItem.model_validate(raw_test_sc)
            elif isinstance(raw_test_sc, ScorecardItem):
                det_test_item = raw_test_sc

        if det_concurrency_item is None:
            raw_conc_sc = (
                state_dict_val.get("deterministic_concurrency_scorecard_item")
                or state_dict_val.get("user:deterministic_concurrency_scorecard_item")
                or state_dict_val.get("session:deterministic_concurrency_scorecard_item")
            )
            if isinstance(raw_conc_sc, dict):
                with contextlib.suppress(Exception):
                    det_concurrency_item = ScorecardItem.model_validate(raw_conc_sc)
            elif isinstance(raw_conc_sc, ScorecardItem):
                det_concurrency_item = raw_conc_sc

        if det_logic_item is None:
            raw_logic_sc = (
                state_dict_val.get("deterministic_logic_scorecard_item")
                or state_dict_val.get("user:deterministic_logic_scorecard_item")
                or state_dict_val.get("session:deterministic_logic_scorecard_item")
            )
            if isinstance(raw_logic_sc, dict):
                with contextlib.suppress(Exception):
                    det_logic_item = ScorecardItem.model_validate(raw_logic_sc)
            elif isinstance(raw_logic_sc, ScorecardItem):
                det_logic_item = raw_logic_sc

    cleaned_body = body.strip() if body else ""
    req_event = (event or getattr(review_obj, "verdict", None) or "").strip().upper()
    is_caller_request_changes = req_event == "REQUEST_CHANGES"
    is_body_request_changes = bool(
        body
        and re.search(
            r"##\s*(?:🛡️|⚡)?\s*Code Review(?:\s*Update)?:\s*`?REQUEST_CHANGES`?",
            body,
            re.IGNORECASE,
        )
    )
    is_intended_request_changes = is_caller_request_changes or is_body_request_changes

    is_caller_comment = req_event == "COMMENT"
    is_body_comment = bool(
        body
        and re.search(
            r"##\s*(?:🛡️|⚡)?\s*Code Review(?:\s*Update)?:\s*`?COMMENT`?",
            body,
            re.IGNORECASE,
        )
    )

    data_candidates: list[dict[str, Any]] = []
    if review_obj is None:
        # Step 1: Attempt robust JSON payload extraction, quote repair, and object salvage
        extracted_data = extract_json_payload(body) if body else None
        if extracted_data:
            data_candidates.append(extracted_data)

        if not data_candidates and body:
            # Step 2: Fallback candidate scanning
            json_candidates: list[str] = []
            if cleaned_body.startswith("```"):
                stripped_cb = re.sub(r"^```[a-z]*\n?", "", cleaned_body)
                stripped_cb = re.sub(r"\n?```$", "", stripped_cb).strip()
                json_candidates.append(stripped_cb)

            if cleaned_body.startswith("{") and cleaned_body.endswith("}"):
                json_candidates.append(cleaned_body)

            for cb_match in re.finditer(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", body):
                json_candidates.append(cb_match.group(1))

            for json_obj_match in re.finditer(
                r"(\{[\s\S]*?\"(?:executive_summary|resolutions|critical_issues|minor_suggestions|candidate_findings)\"[\s\S]*?\})",
                body,
            ):
                json_candidates.append(json_obj_match.group(1))

            for cand in json_candidates:
                try:
                    cand_data = json.loads(cand)
                    if isinstance(cand_data, dict):
                        data_candidates.append(cand_data)
                except (json.JSONDecodeError, ValueError) as err:
                    logger.debug("Failed parsing JSON candidate from review body: %s", err)
                    continue

    has_prior_reviews = True
    diff_text = ""
    raw_diff = ""
    changed_paths: list[str] = []
    pr_label = f"#{getattr(pr, 'number', '?')}" if pr is not None else ""
    bot_reviews: list[Any] = []
    if pr is not None:
        from webhook_agent.github.bot_identity import is_hannibal_bot_login

        try:
            reviews = list(pr.get_reviews())
            bot_reviews = []
            for r in reviews:
                u = getattr(r, "user", None)
                login = (getattr(u, "login", "") or "").lower() if u else ""
                if is_hannibal_bot_login(login):
                    bot_reviews.append(r)
            has_prior_reviews = bool(bot_reviews)
        except Exception:
            has_prior_reviews = True
            bot_reviews = []

        round_number: int = 1
        review_budget: int | None = None
        existing_comments_data: list[dict[str, Any]] = []
        try:
            files = pr.get_files()
            patches: dict[str, str] = {}
            for f in files:
                fname = getattr(f, "filename", "")
                if fname:
                    patches[fname] = getattr(f, "patch", "") or ""
            changed_paths = list(patches.keys())
            from webhook_agent.review.grounding import diff_text_from_patches

            raw_diff = diff_text_from_patches(patches)
            filtered_res = filter_review_diff(raw_diff)
            diff_text = filtered_res.filtered_diff or raw_diff
            review_budget = filtered_res.budget
        except Exception as diff_err:
            logger.debug("Could not fetch PR diff text in _enforce_verdict: %s", diff_err)

        try:
            bot_review_comments: list[Any] = []
            for c in pr.get_review_comments():
                c_user = getattr(c, "user", None)
                c_login = (getattr(c_user, "login", "") or "").lower() if c_user else ""
                if is_hannibal_bot_login(c_login):
                    bot_review_comments.append(c)
                existing_comments_data.append(
                    {
                        "path": getattr(c, "path", ""),
                        "line": getattr(c, "line", None) or getattr(c, "original_line", None),
                        "body": getattr(c, "body", ""),
                    }
                )
            if bot_reviews:
                from webhook_agent.models.review_budget import (
                    compute_round_allowance,
                    summarise_review_history,
                )

                head_sha = str(getattr(getattr(pr, "head", None), "sha", "") or "")
                hist = summarise_review_history(bot_reviews, bot_review_comments, head_sha=head_sha)
                round_number = hist.round_number
                if review_budget is not None:
                    review_budget = compute_round_allowance(
                        round_number=hist.round_number,
                        previous_round_posted=hist.previous_round_posted,
                        total_posted_so_far=hist.total_posted_so_far,
                        initial_budget=review_budget,
                    )
        except Exception as comm_err:
            logger.warning(
                "Could not fetch existing PR review comments or compute review budget: %s", comm_err
            )
    else:
        round_number = 1
        review_budget = None
        existing_comments_data = []

    if state is not None:
        state_dict_val = (
            state.to_dict()
            if hasattr(state, "to_dict")
            else (state if isinstance(state, dict) else {})
        )
        if round_number == 1 and "review_round_number" in state_dict_val:
            with contextlib.suppress(ValueError, TypeError):
                round_number = int(state_dict_val["review_round_number"] or 1)
        if not changed_paths and "deterministic_changed_files" in state_dict_val:
            changed_paths = list(state_dict_val["deterministic_changed_files"] or [])
        if not diff_text and "deterministic_diff_text" in state_dict_val:
            diff_text = str(state_dict_val["deterministic_diff_text"] or "")
        if not raw_diff and diff_text:
            raw_diff = diff_text

    critic_engine = CriticEngine()
    hunter_engine = HunterEngine()
    deterministic_locations: set[tuple[str, int]] = set()

    if state is not None:
        det_locs = state_dict_val.get("deterministic_failing_locations")
        if det_locs:
            for loc in det_locs:
                if loc and len(loc) >= 2:
                    with contextlib.suppress(ValueError, TypeError):
                        deterministic_locations.add((str(loc[0]).strip().lower(), int(loc[1])))

    # Fail closed on the deterministic dimensions when their analysis never ran.
    #
    # Every deterministic scorecard item is produced inside a block that needs a checked-out
    # tree: contract via SymbolImpactAnalyzer(repo_root=active_env.root), test via
    # run_diff_coverage(repo_root=active_env.root), security via SecurityScanner(repo_root=...)
    # (core/prompts.py:420, :459, :495). A review that skipped the PR workspace therefore
    # produces none of them — and apply_scorecard_floor() is a no-op when an item is None,
    # letting the model's PASS stand unverified. See #443: a comment-triggered sync review
    # reported PASS on Contract Integrity for a head SHA that had never been fully reviewed.
    #
    # UNKNOWN is honest where PASS was an unverified claim, and the existing floor branch
    # already downgrades PASS/NA to it. Items that were produced are left untouched.
    if _diff_touches_python(diff_text):
        ws_present = _is_workspace_present()
        missing_reason = (
            "deterministic analysis not produced"
            if ws_present
            else "no active PR workspace environment"
        )

        missing: list[str] = []
        if det_contract_item is None:
            det_contract_item = _unverified_item("Contract Integrity", reason=missing_reason)
            missing.append("Contract Integrity")
        if det_security_item is None:
            if diff_text:
                from webhook_agent.analysis.security_scanner import (
                    SecurityScanner,
                    evaluate_security_integrity,
                )

                sec_report = SecurityScanner().scan(
                    diff_text=diff_text,
                    changed_files=changed_paths or [],
                )
                det_security_item = evaluate_security_integrity(sec_report)
                if sec_report and sec_report.findings:
                    for f in sec_report.findings:
                        if f.file_path and f.line_number is not None:
                            deterministic_locations.add(
                                (f.file_path.strip().lower(), f.line_number)
                            )
            else:
                det_security_item = _unverified_item("Security & Secrets", reason=missing_reason)
                missing.append("Security & Secrets")
        elif det_security_item.status != "FAIL" and diff_text:
            from webhook_agent.analysis.security_scanner import (
                SecurityScanner,
                evaluate_security_integrity,
            )

            sec_report = SecurityScanner().scan(
                diff_text=diff_text,
                changed_files=changed_paths or [],
            )
            if sec_report.proven_findings():
                det_security_item = evaluate_security_integrity(sec_report)
                for f in sec_report.findings:
                    if f.file_path and f.line_number is not None:
                        deterministic_locations.add((f.file_path.strip().lower(), f.line_number))
        if det_test_item is None:
            if diff_text:
                from webhook_agent.analysis.tautology_scanner import (
                    TautologyScanner,
                    evaluate_tautology_integrity,
                )

                tautology_report = TautologyScanner().scan_diff(diff_text=diff_text)
                if tautology_report.has_critical_tautologies or tautology_report.findings:
                    det_test_item = evaluate_tautology_integrity(tautology_report)
                else:
                    det_test_item = _unverified_item(
                        "Test Coverage & Regressions", reason=missing_reason
                    )
                    missing.append("Test Coverage & Regressions")
            else:
                det_test_item = _unverified_item(
                    "Test Coverage & Regressions", reason=missing_reason
                )
                missing.append("Test Coverage & Regressions")
        elif det_test_item.status != "FAIL" and diff_text:
            from webhook_agent.analysis.tautology_scanner import (
                TautologyScanner,
                evaluate_tautology_integrity,
            )

            tautology_report = TautologyScanner().scan_diff(diff_text=diff_text)
            if tautology_report.has_critical_tautologies:
                det_test_item = evaluate_tautology_integrity(tautology_report)
        if det_concurrency_item is None:
            if diff_text:
                from webhook_agent.analysis.concurrency_scanner import (
                    ConcurrencyScanner,
                    evaluate_concurrency_integrity,
                )

                conc_report = ConcurrencyScanner().scan(
                    diff_text=diff_text,
                    changed_files=changed_paths or ["file.py"],
                )
                det_concurrency_item = evaluate_concurrency_integrity(
                    conc_report, has_python_files=True
                )
            else:
                det_concurrency_item = _unverified_item(
                    "Concurrency & State", reason=missing_reason
                )
                missing.append("Concurrency & State")
        if det_logic_item is None:
            if diff_text and _diff_touches_python(diff_text):
                from webhook_agent.analysis.loop_scanner import (
                    LoopTerminationScanner,
                    evaluate_loop_termination,
                )

                loop_report = LoopTerminationScanner().scan(
                    diff_text=diff_text,
                    changed_files=changed_paths or ["file.py"],
                )
                det_logic_item = evaluate_loop_termination(loop_report)
            elif not diff_text:
                det_logic_item = _unverified_item("Logic & Boundaries", reason=missing_reason)
                missing.append("Logic & Boundaries")
            else:
                det_logic_item = ScorecardItem(
                    dimension="Logic & Boundaries",
                    status="PASS",
                    notes="Deterministic audit confirmed 0 Python files modified in diff.",
                )

        if (det_contract_item is None or det_contract_item.status != "FAIL") and diff_text:
            from webhook_agent.analysis.architecture_scanner import (
                ArchitecturalBoundaryScanner,
                evaluate_architecture_contract,
            )

            arch_report = ArchitecturalBoundaryScanner().scan(
                diff_text=diff_text,
                changed_files=changed_paths or ["file.py"],
            )
            if arch_report.has_critical_findings:
                det_contract_item = evaluate_architecture_contract(arch_report)
            if arch_report and arch_report.findings:
                for f in arch_report.findings:
                    if f.file_path and f.line_number is not None:
                        deterministic_locations.add((f.file_path.strip().lower(), f.line_number))
        if missing:
            logger.warning(
                "Deterministic analysis missing for code diff (head=%s, ws_present=%s); marking %s UNKNOWN",
                head_sha[:7] or "unknown",
                ws_present,
                ", ".join(missing),
            )

    diff_for_grounding = raw_diff or diff_text

    severity_governor = SeverityGovernor(deterministic_failing_locations=deterministic_locations)

    if review_obj is not None:
        if review_obj.candidate_findings:
            parsed_candidates = hunter_engine.parse_candidate_findings(
                review_obj.candidate_findings
            )
            verdicts = (
                {v.finding_id: v for v in review_obj.verification_verdicts if v.finding_id}
                if review_obj.verification_verdicts
                else None
            )
            crit_survivors, minor_survivors = critic_engine.partition_candidates(
                parsed_candidates, verdicts=verdicts
            )
            if not review_obj.critical_issues and not review_obj.minor_suggestions:
                for issue in crit_survivors:
                    tag = severity_governor.govern_severity(issue)
                    if tag in ("[CRITICAL]", "[MAJOR]"):
                        review_obj.critical_issues.append(issue)
                    else:
                        review_obj.minor_suggestions.append(issue)
                review_obj.minor_suggestions.extend(minor_survivors)

        return _finalize_enforced_review(
            review_obj,
            critic_engine=critic_engine,
            det_contract_item=det_contract_item,
            det_security_item=det_security_item,
            det_test_item=det_test_item,
            det_concurrency_item=det_concurrency_item,
            det_logic_item=det_logic_item,
            diff_for_grounding=diff_for_grounding,
            diff_text=diff_text,
            changed_paths=changed_paths,
            head_sha=head_sha,
            pr=pr,
            pr_label=pr_label,
            bot_reviews=bot_reviews,
            existing_comments_data=existing_comments_data,
            review_budget=review_budget,
            has_prior_reviews=has_prior_reviews,
            is_intended_request_changes=is_intended_request_changes,
            is_body_comment=is_body_comment,
            is_caller_comment=is_caller_comment,
            deterministic_locations=deterministic_locations,
            round_number=round_number,
        )

    for data in data_candidates:
        try:
            if isinstance(data, dict):
                if not any(k in data for k in TOP_LEVEL_REVIEW_KEYS):
                    continue
                if is_intended_request_changes and not data.get("verdict"):
                    data["verdict"] = "REQUEST_CHANGES"
                elif is_body_comment and not data.get("verdict"):
                    data["verdict"] = "COMMENT"

                # Process candidate findings through Hunter & Critic if present
                if "candidate_findings" in data and isinstance(data["candidate_findings"], list):
                    parsed_candidates = hunter_engine.parse_candidate_findings(
                        data["candidate_findings"]
                    )
                    verdicts = None
                    if "verification_verdicts" in data and isinstance(
                        data["verification_verdicts"], list
                    ):
                        verdicts = {}
                        for v in data["verification_verdicts"]:
                            if isinstance(v, dict) and "finding_id" in v:
                                from webhook_agent.review.schemas import VerificationVerdict

                                with contextlib.suppress(Exception):
                                    verdicts[v["finding_id"]] = VerificationVerdict.model_validate(
                                        v
                                    )
                    crit_survivors, minor_survivors = critic_engine.partition_candidates(
                        parsed_candidates, verdicts=verdicts
                    )
                    if "critical_issues" not in data and "minor_suggestions" not in data:
                        data = dict(data)
                        data["critical_issues"] = []
                        data["minor_suggestions"] = []
                        for issue in crit_survivors:
                            if getattr(issue, "severity", None) in ("CRITICAL", "HIGH"):
                                data["critical_issues"].append(issue)
                            else:
                                data["minor_suggestions"].append(issue)
                        data["minor_suggestions"].extend(minor_survivors)

                # Webhook mode is authoritative. The model may return the
                # initial schema for a synchronize event (or vice versa).
                if review_mode == "sync" and "summary" not in data:
                    data = dict(data)
                    data["summary"] = data.get("executive_summary")
                    if not data["summary"]:
                        continue
                    data.setdefault("resolutions", [])
                elif review_mode == "initial" and "executive_summary" not in data:
                    data = dict(data)
                    data["executive_summary"] = data.get("summary")
                    if not data["executive_summary"]:
                        continue

                use_sync_schema = review_mode == "sync" or (
                    review_mode not in ("initial", "sync")
                    and (
                        "resolutions" in data
                        or ("summary" in data and "executive_summary" not in data)
                    )
                )
                if use_sync_schema:
                    normalized_sync = normalize_sync_review_dict(data)
                    sync_obj = SyncReviewResponse.model_validate(normalized_sync)
                    return _finalize_enforced_review(
                        sync_obj,
                        critic_engine=critic_engine,
                        det_contract_item=det_contract_item,
                        det_security_item=det_security_item,
                        det_test_item=det_test_item,
                        det_concurrency_item=det_concurrency_item,
                        det_logic_item=det_logic_item,
                        diff_for_grounding=diff_for_grounding,
                        diff_text=diff_text,
                        changed_paths=changed_paths,
                        head_sha=head_sha,
                        pr=pr,
                        pr_label=pr_label,
                        bot_reviews=bot_reviews,
                        existing_comments_data=existing_comments_data,
                        review_budget=review_budget,
                        has_prior_reviews=has_prior_reviews,
                        is_intended_request_changes=is_intended_request_changes,
                        is_body_comment=is_body_comment,
                        is_caller_comment=is_caller_comment,
                        deterministic_locations=deterministic_locations,
                        round_number=round_number,
                    )
                elif (
                    "executive_summary" in data
                    or "critical_issues" in data
                    or "minor_suggestions" in data
                    or "candidate_findings" in data
                ):
                    normalized_data = normalize_code_review_dict(data)
                    cr_obj = CodeReviewResponse.model_validate(normalized_data)
                    return _finalize_enforced_review(
                        cr_obj,
                        critic_engine=critic_engine,
                        det_contract_item=det_contract_item,
                        det_security_item=det_security_item,
                        det_test_item=det_test_item,
                        det_concurrency_item=det_concurrency_item,
                        det_logic_item=det_logic_item,
                        diff_for_grounding=diff_for_grounding,
                        diff_text=diff_text,
                        changed_paths=changed_paths,
                        head_sha=head_sha,
                        pr=pr,
                        pr_label=pr_label,
                        bot_reviews=bot_reviews,
                        existing_comments_data=existing_comments_data,
                        review_budget=review_budget,
                        has_prior_reviews=has_prior_reviews,
                        is_intended_request_changes=is_intended_request_changes,
                        is_body_comment=is_body_comment,
                        is_caller_comment=is_caller_comment,
                        deterministic_locations=deterministic_locations,
                        round_number=round_number,
                    )
        except Exception as exc:
            logger.debug("Candidate JSON parse attempt skipped: %s", exc)

    # Step 2: Fallback text parsing if no valid JSON object was parsed
    try:
        parsed_dict = parse_text_review_to_dict(body or "")
        if not parsed_dict or not any(parsed_dict.get(k) for k in TOP_LEVEL_REVIEW_KEYS):
            raise ValueError(
                "Unparseable review payload: missing structured review content (no JSON review object or markdown review sections found)"
            )
        if is_intended_request_changes and not parsed_dict.get("verdict"):
            parsed_dict["verdict"] = "REQUEST_CHANGES"
        elif is_body_comment and not parsed_dict.get("verdict"):
            parsed_dict["verdict"] = "COMMENT"
        if review_mode == "sync" and "summary" not in parsed_dict:
            parsed_dict["summary"] = parsed_dict.get("executive_summary")
            if not parsed_dict["summary"]:
                raise ValueError("Unparseable review payload: sync review text missing summary")
            parsed_dict.setdefault("resolutions", [])
        elif review_mode == "initial" and "executive_summary" not in parsed_dict:
            parsed_dict["executive_summary"] = parsed_dict.get("summary")
            if not parsed_dict["executive_summary"]:
                raise ValueError(
                    "Unparseable review payload: initial review text missing executive_summary"
                )
        if review_mode == "sync":
            normalized_sync = normalize_sync_review_dict(parsed_dict)
            sync_obj = SyncReviewResponse.model_validate(normalized_sync)
            return _finalize_enforced_review(
                sync_obj,
                critic_engine=critic_engine,
                det_contract_item=det_contract_item,
                det_security_item=det_security_item,
                det_test_item=det_test_item,
                det_concurrency_item=det_concurrency_item,
                det_logic_item=det_logic_item,
                diff_for_grounding=diff_for_grounding,
                diff_text=diff_text,
                changed_paths=changed_paths,
                head_sha=head_sha,
                pr=pr,
                pr_label=pr_label,
                bot_reviews=bot_reviews,
                existing_comments_data=existing_comments_data,
                review_budget=review_budget,
                has_prior_reviews=has_prior_reviews,
                is_intended_request_changes=is_intended_request_changes,
                is_body_comment=is_body_comment,
                is_caller_comment=is_caller_comment,
                is_text=True,
                deterministic_locations=deterministic_locations,
                round_number=round_number,
            )

        normalized_dict = normalize_code_review_dict(parsed_dict)
        cr_obj = CodeReviewResponse.model_validate(normalized_dict)
        return _finalize_enforced_review(
            cr_obj,
            critic_engine=critic_engine,
            det_contract_item=det_contract_item,
            det_security_item=det_security_item,
            det_test_item=det_test_item,
            det_concurrency_item=det_concurrency_item,
            det_logic_item=det_logic_item,
            diff_for_grounding=diff_for_grounding,
            diff_text=diff_text,
            changed_paths=changed_paths,
            head_sha=head_sha,
            pr=pr,
            pr_label=pr_label,
            bot_reviews=bot_reviews,
            existing_comments_data=existing_comments_data,
            review_budget=review_budget,
            has_prior_reviews=has_prior_reviews,
            is_intended_request_changes=is_intended_request_changes,
            is_body_comment=is_body_comment,
            is_caller_comment=is_caller_comment,
            is_text=True,
            deterministic_locations=deterministic_locations,
            round_number=round_number,
        )
    except Exception as parse_err:
        logger.warning("Could not parse text review to CodeReviewResponse: %s", parse_err)
        raise ValueError(f"Unparseable review payload: {parse_err}") from parse_err


def _submit_formal_review(
    pr: Any,
    body: str | None = None,
    event: str = "COMMENT",
    target_key: str = "",
    state: Any = None,
    *,
    analyzed_sha: str = "",
    force: bool = False,
    model_name: str | None = None,
    review_obj: CodeReviewResponse | SyncReviewResponse | None = None,
) -> tuple[str, bool]:
    """Submit one guarded review, shared by the tool and deterministic fallback.

    Args:
        pr: PyGithub pull request object.
        body: Review payload (schema JSON rendered to markdown by the enforcer).
        event: Requested review event (APPROVE / COMMENT / REQUEST_CHANGES).
        target_key: ``owner/repo#number`` key used for locking and claims.
        state: Optional ADK state or dict carrying ``review_mode``.
        analyzed_sha: Commit the caller actually analysed. When the live head has
            moved past it, the review is deferred rather than stamped onto a
            commit it never saw.
        force: Whether to bypass duplicate bot review checks and allow re-review.
        model_name: Optional name of the model that conducted the review.
        review_obj: Optional strongly typed CodeReviewResponse or SyncReviewResponse instance.

    Returns:
        ``(status_message, submitted)``.
    """
    with _review_lock(target_key):
        repo_name, _, number_text = target_key.rpartition("#")
        live_sha = str(getattr(getattr(pr, "head", None), "sha", "") or "")
        requested_sha = analyzed_sha.strip()
        reviewed_sha = requested_sha or live_sha

        if requested_sha and live_sha and requested_sha != live_sha:
            logger.warning(
                "Deferring review for %s: head moved from %s to %s during the audit",
                target_key,
                requested_sha[:7],
                live_sha[:7],
            )
            return (
                f"Deferred: PR head moved to {live_sha[:7]} during the audit "
                f"(analysed {requested_sha[:7]}); the new commit will be reviewed on its own run.",
                False,
            )

        state_dict = (
            state.to_dict()
            if hasattr(state, "to_dict")
            else (state if isinstance(state, dict) else {})
        )
        resolved_model: str | None = None
        cand_model = (
            model_name
            or state_dict.get("active_model")
            or state_dict.get("user:active_model")
            or state_dict.get("model_name")
            or state_dict.get("user:model_name")
            or state_dict.get("model")
            or state_dict.get("user:model")
        )
        if isinstance(cand_model, str) and cand_model.strip():
            resolved_model = cand_model.strip()
        else:
            with contextlib.suppress(Exception):
                from webhook_agent.models.model_chain import get_active_model

                fallback_model = get_active_model()
                if isinstance(fallback_model, str) and fallback_model.strip():
                    resolved_model = fallback_model.strip()

        from webhook_agent.commands import has_review_slash_command

        cb = str(state_dict.get("comment_body") or state_dict.get("user:comment_body") or "")
        has_comment_intent = has_review_slash_command(cb) if cb else False
        is_forced = (
            force
            or bool(state_dict.get("force_review") or state_dict.get("user:force_review"))
            or bool(
                state_dict.get("is_explicit_review") or state_dict.get("user:is_explicit_review")
            )
            or bool(
                state_dict.get("is_explicit_request") or state_dict.get("user:is_explicit_request")
            )
            or has_comment_intent
        )

        from webhook_agent.github.bot_identity import is_hannibal_bot_login

        reviews = list(pr.get_reviews())
        bot_reviews = []
        for rv in reviews:
            login = (getattr(getattr(rv, "user", None), "login", "") or "").lower()
            if is_hannibal_bot_login(login):
                bot_reviews.append(rv)

        if (
            not is_forced
            and reviewed_sha
            and any(str(getattr(rv, "commit_id", "") or "") == reviewed_sha for rv in bot_reviews)
        ):
            logger.info("Skipping duplicate bot review for %s at head %s", target_key, reviewed_sha)
            return f"Skipped: bot review already exists for current head {reviewed_sha}.", False

        claim = None
        if reviewed_sha:
            claim = review_claim_registry.claim(
                repo_name,
                int(number_text),
                reviewed_sha,
                github_review_exists=False,
                force=is_forced,
            )
            if claim is None:
                return (
                    f"Skipped: review claim already exists for current head {reviewed_sha}.",
                    False,
                )
        review_mode = state_dict.get("review_mode")
        if review_mode not in ("initial", "sync"):
            review_mode = "sync" if bot_reviews else "initial"
        try:
            rendered_body, enforced_event, inline_comments = _enforce_verdict(
                body=body,
                event=event,
                pr=pr,
                review_mode=review_mode,
                state=state,
                review_obj=review_obj,
            )
        except ValueError as parse_err:
            if claim is not None:
                review_claim_registry.release(claim)
            logger.error(
                "Cannot submit formal review for %s: %s (fast-failing review submission)",
                target_key,
                parse_err,
            )
            return f"Failed: {parse_err}", False

        # Re-anchor citations against the files this audit actually read. The
        # auditor counts lines by hand, so a two-line slip is routine even when the
        # quoted code is verbatim; the quote is the reliable half of the citation.
        from webhook_agent.review.citation_repair import repair_rendered_citations

        rendered_body = repair_rendered_citations(rendered_body, pr=pr)

        # Record the analysed commit and model in the review metadata so the body is
        # self-describing even after the PR moves on.
        stamp_fields: dict[str, Any] = {}
        if reviewed_sha:
            stamp_fields["sha"] = reviewed_sha
        if resolved_model:
            stamp_fields["model"] = resolved_model
        if stamp_fields:
            from webhook_agent.review.metadata import stamp_review_metadata

            rendered_body = stamp_review_metadata(rendered_body, **stamp_fields)

        review_kwargs: dict[str, Any] = {"body": rendered_body, "event": enforced_event}
        if reviewed_sha:
            # GitHub stamps the review with the live head unless told otherwise.
            # PyGithub's create_review asserts that commit is a Commit instance.
            # Wrapping the SHA in a completed Commit satisfies PyGithub without a network call.
            # When pr is a mock in unit tests, pass the SHA directly to preserve mock expectations.
            from github.PullRequest import PullRequest

            if isinstance(pr, PullRequest) and hasattr(pr, "_requester"):
                from github.Commit import Commit

                review_kwargs["commit"] = Commit(
                    pr._requester,
                    headers={},
                    attributes={"sha": reviewed_sha},
                    completed=True,
                )
            else:
                review_kwargs["commit"] = reviewed_sha
        try:
            if inline_comments:
                try:
                    rv = pr.create_review(comments=inline_comments, **review_kwargs)
                except Exception as review_err:
                    logger.warning(
                        "pr.create_review with %d inline comments failed (%s); falling back to body-only review",
                        len(inline_comments),
                        review_err,
                    )
                    rv = pr.create_review(**review_kwargs)
            else:
                rv = pr.create_review(**review_kwargs)
        except Exception:
            if claim is not None:
                review_claim_registry.release(claim)
            raise

        if claim is not None:
            review_claim_registry.mark_submitted(
                claim,
                str(getattr(rv, "id", "")),
                str(getattr(rv, "html_url", "")),
            )

        # Dismiss only after GitHub accepted the new review.
        # Repositories with native GitHub stale review dismissal (e.g. hannibal-hub-agents)
        # do not require bot dismissal.
        if not is_repo_with_native_stale_review_dismissal(repo_name):
            for prev_rv in bot_reviews:
                prev_id = getattr(prev_rv, "id", None)
                if prev_id == getattr(rv, "id", None):
                    continue
                prev_state = getattr(prev_rv, "state", "")
                prev_commit = str(getattr(prev_rv, "commit_id", "") or "").strip()

                # 1. CHANGES_REQUESTED must always be dismissed once a newer review is accepted
                #    to unblock PR mergeability.
                # 2. APPROVED reviews should only be dismissed if genuinely stale (i.e. on an older commit).
                is_stale_approval = (
                    prev_state == "APPROVED"
                    and bool(prev_commit)
                    and bool(reviewed_sha)
                    and prev_commit != reviewed_sha
                )
                should_dismiss = (prev_state == "CHANGES_REQUESTED") or is_stale_approval

                if should_dismiss:
                    try:
                        prev_rv.dismiss("Superseded by fresh code review on latest commit.")
                    except Exception as dismiss_err:
                        logger.warning(
                            "Could not dismiss prior bot review %s: %s", prev_rv.id, dismiss_err
                        )

        _COMMENT_RATE_LIMITER.record(target_key)
        if isinstance(state, dict):
            state["review_submitted_in_this_turn"] = True

        # Auto-resolve bot review threads (e.g. CodeRabbit) on approved PR
        if enforced_event == "APPROVE":
            try:
                from webhook_agent.github.thread_resolver import (
                    auto_resolve_coderabbit_threads,
                    is_coderabbit_auto_resolve_enabled,
                )

                if is_coderabbit_auto_resolve_enabled():
                    resolved_threads = auto_resolve_coderabbit_threads(
                        repo_name, int(number_text), pr
                    )
                    if resolved_threads:
                        logger.info(
                            "Auto-resolved %d CodeRabbit review thread(s) on %s#%s: %s",
                            len(resolved_threads),
                            repo_name,
                            number_text,
                            resolved_threads,
                        )
            except Exception as auto_res_err:
                logger.warning(
                    "Auto-resolving review threads encountered non-fatal error on %s#%s: %s",
                    repo_name,
                    number_text,
                    auto_res_err,
                )

        repo_name, _, number_text = target_key.rpartition("#")
        detail = getattr(rv, "html_url", str(rv))
        logger.info(
            "Submitted formal review [repo=%s, item_id=%s, verdict=%s, model=%s, sha=%s, url=%s]",
            repo_name,
            number_text,
            enforced_event,
            resolved_model or "unknown",
            reviewed_sha,
            detail,
            extra={
                "json_fields": {
                    "event": "review_submitted",
                    "repo": repo_name,
                    "item_id": number_text,
                    "pull_number": number_text,
                    "verdict": enforced_event,
                    "model": resolved_model or "unknown",
                    "sha": reviewed_sha,
                    "url": detail,
                }
            },
        )
        return f"Submitted review ({enforced_event}): {detail}", True
