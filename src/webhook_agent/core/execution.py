"""Execution runner, retry orchestration, and writeback dispatch for WebhookAgent.

Extracted from core/agent_definition.py as part of Phase 3c modularization.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from typing import TYPE_CHECKING, Any

from github import Github
from google.adk.events import Event, EventActions
from google.adk.runners import RunConfig
from google.genai import types as genai_types

from webhook_agent.core.loop_helpers import run_in_bg_loop
from webhook_agent.core.policy import Mode, resolve_event_policy
from webhook_agent.environment import pr_workspace, use_environment
from webhook_agent.models.model_chain import (
    _DEPLETED_MODEL_REGISTRY,
    _is_non_retryable_client_error,
    _is_transient_error,
    _select_model_for_event,
)
from webhook_agent.models.rate_limiter import (
    _resolve_tier,
    extract_rate_limit_details,
    get_active_api_key,
)
from webhook_agent.review.review_enforcer import _submit_formal_review
from webhook_agent.review.writeback_policy import (
    _COMMENT_RATE_LIMITER,
)
from webhook_agent.state.review_checkpoint import review_checkpoint_manager
from webhook_agent.webhook_types import ActionResult

if TYPE_CHECKING:
    from webhook_agent.core.agent_definition import WebhookAgent

logger = logging.getLogger("webhook_agent.core.execution")

# Per-model retry budget: max attempts on a single model before cascading to the next.
_MAX_MODEL_ATTEMPTS = int(os.environ.get("MAX_MODEL_ATTEMPTS") or "3")
# Per-event retry budget: max total attempts across all models before giving up.
_MAX_EVENT_ATTEMPTS = int(os.environ.get("MAX_AGENT_EVENT_ATTEMPTS") or "8")
# Jittered exponential backoff: base * 2^attempt * (1 + uniform(0, jitter)), capped.
_BACKOFF_BASE = float(os.environ.get("AGENT_BACKOFF_BASE") or "1.0")
_BACKOFF_MAX = float(os.environ.get("AGENT_BACKOFF_MAX") or "30.0")
_BACKOFF_JITTER = float(os.environ.get("AGENT_BACKOFF_JITTER") or "0.5")
# Safety cap on consecutive circuit-breaker skips per attempt.
_MAX_CIRCUIT_BREAKER_SKIPS = 16


def _normalize_model_name(model_name: Any) -> str:
    """Normalize a model identifier for loop-detection and failover comparisons."""
    if isinstance(model_name, str):
        return model_name.replace("models/", "").strip().lower()
    return str(model_name)


def _is_quota_exceeded_error(
    error: Exception,
    rate_details: dict[str, Any] | None = None,
) -> bool:
    """Return True if an exception indicates API key or model quota exhaustion."""
    if _is_non_retryable_client_error(error):
        return False
    if rate_details is not None and rate_details.get("quota_type") is not None:
        return True
    err_str = str(error).lower()
    err_type = type(error).__name__.lower()
    return (
        "429" in err_str
        or "resource_exhausted" in err_str
        or "resourceexhausted" in err_type
        or "quota" in err_str
        or "rate limit" in err_str
        or "ratelimitexceedederror" in err_type
    )


def _visible_text_parts(event: Any) -> list[str]:
    """Return the human-readable text parts of an ADK event, excluding thoughts.

    Args:
        event: An ADK ``Event`` (or a test double) emitted by ``runner.run_async``.

    Returns:
        Non-empty text payloads that are not flagged as model thought tokens.
    """
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None) or []
    return [
        part.text
        for part in parts
        if getattr(part, "text", None) and not getattr(part, "thought", False)
    ]


def _has_tool_calls(event: Any) -> bool:
    """Return True when an event carries function calls (a tool-working step).

    The ``hasattr(type(event), ...)`` guard keeps ``unittest.mock.MagicMock``
    doubles honest: they fabricate any attribute on access, so only a method
    that genuinely exists on the event's class is trusted.
    """
    getter = getattr(event, "get_function_calls", None)
    if callable(getter) and hasattr(type(event), "get_function_calls"):
        try:
            return bool(getter())
        except Exception:  # pragma: no cover - defensive against malformed events
            return False
    parts = getattr(getattr(event, "content", None), "parts", None) or []
    return any(
        hasattr(type(part), "function_call") and getattr(part, "function_call", None)
        for part in parts
    )


def _is_final_response_event(event: Any) -> bool:
    """Return True only for the model step that produces the user-facing answer.

    ADK emits one event per model step inside a single turn. Any step that ends
    in a tool call is an intermediate working step: its text is the model
    narrating what it is about to do ("Let's inspect ...", "Ah, excellent!").
    ADK flags those events as ``is_final_response() is False``; only the closing
    text-only step is final. Publishing the intermediate ones concatenates raw
    chain-of-thought into the GitHub comment.

    Args:
        event: An ADK ``Event`` (or a test double) emitted by ``runner.run_async``.

    Returns:
        True when the event's text represents a finished, user-facing answer.
    """
    if _has_tool_calls(event):
        return False
    # Streaming chunks are never a complete answer. `is True` rather than
    # truthiness: mock doubles fabricate truthy attributes, while a real
    # streaming part sets partial=True explicitly.
    if getattr(event, "partial", False) is True:
        return False
    final_check = getattr(event, "is_final_response", None)
    if final_check is not None and hasattr(type(event), "is_final_response"):
        try:
            # Tolerate both the historical method and a property-based helper.
            return bool(final_check() if callable(final_check) else final_check)
        except Exception:  # pragma: no cover - defensive against partial events
            return False
    return True


_REALTIME_LOGGED_TOOLS = frozenset(
    {
        "run_pytest",
        "review",
        "submit_initial_review",
        "submit_sync_review",
        "create_issue",
        "update_issue",
        "close_issue",
        "resolve_review_thread",
    }
)


async def _execute_adk_runner(
    active_runner: Any,
    user_id: str,
    session_id: str,
    user_message: genai_types.Content,
    trace_id: str,
    results: list[ActionResult],
    emitted_texts: list[str],
    *,
    is_code_audit: bool = False,
    max_investigation_turns: int = 3,
) -> None:
    """Execute the ADK runner asynchronously and collect tool results and emitted text.

    For code PR audits (is_code_audit=True), enforces multi-turn repository investigation:
    if the model terminates Turn 1 without executing investigative tools (read_file, search_files, list_dir),
    or fails review validation, it prompts for mandatory exploration/fixup before accepting the final review.
    """
    # Exceeds IterationBudgetPlugin(max_turns=20) so graceful handoff fires before ADK hard-aborts.
    max_llm_calls = int(
        os.environ.get("MAX_AUDITOR_LLM_CALLS") or os.environ.get("ADK_MAX_LLM_CALLS") or "25"
    )
    run_config = RunConfig(max_llm_calls=max_llm_calls)
    investigative_tools = {"read_file", "search_files", "list_dir"}

    async def _run_single_turn(msg: genai_types.Content) -> None:
        async for event in active_runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=msg,
            run_config=run_config,
        ):
            # Note: LLM token recording is handled by after_model_callback
            # to capture prompt, candidate, and thinking tokens accurately without double-counting.

            # Handle function response events — these are tool results from ADK
            if hasattr(event, "get_function_responses"):
                responses = event.get_function_responses()
                if responses:
                    from webhook_agent.review.formatter import truncate_log_payload

                    for response in responses:
                        resp_data = response.response
                        is_success = True
                        if isinstance(resp_data, dict):
                            if "error" in resp_data or (
                                isinstance(resp_data.get("result"), str)
                                and resp_data["result"].startswith(("Error:", "Error "))
                            ):
                                is_success = False
                        elif isinstance(resp_data, str) and resp_data.startswith(
                            ("Error:", "Error ")
                        ):
                            is_success = False

                        tool_name = str(response.name or "")
                        raw_preview = (
                            resp_data["result"]
                            if isinstance(resp_data, dict) and "result" in resp_data
                            else resp_data
                        )
                        preview = truncate_log_payload(raw_preview, 600, head_tail=True)
                        if not is_success:
                            logger.error(
                                "💥 [Tool Failed] %s: %s",
                                tool_name,
                                preview,
                                extra={
                                    "json_fields": {
                                        "event_type": "tool_result",
                                        "tool": tool_name,
                                        "status": "FAIL",
                                        "action_result": raw_preview,
                                    }
                                },
                            )
                        elif tool_name in _REALTIME_LOGGED_TOOLS:
                            logger.debug(
                                "✅ [Tool Completed] %s: %s",
                                tool_name,
                                preview,
                                extra={
                                    "json_fields": {
                                        "event_type": "tool_result",
                                        "tool": tool_name,
                                        "status": "OK",
                                        "action_result": raw_preview,
                                    }
                                },
                            )

                        results.append(
                            ActionResult(
                                tool=tool_name,
                                success=is_success,
                                detail=f"tool executed: {response.response}",
                                action_result=resp_data,
                                data=dict(resp_data) if isinstance(resp_data, dict) else None,
                            )
                        )

            # Handle text responses. Only the final, user-facing answer is written
            # back to GitHub; intermediate model steps narrate their plan and are
            # dropped here (see _is_final_response_event).
            text_parts = _visible_text_parts(event)
            if text_parts:
                if _is_final_response_event(event):
                    emitted_texts.extend(text_parts)
                    for text in text_parts:
                        logger.debug(
                            "🧠 Agent response: %s (trace: %s)",
                            text,
                            trace_id[-4:],
                        )
                else:
                    logger.debug(
                        "💭 Dropped intermediate narration from an unfinished model step "
                        "(trace: %s): %s",
                        trace_id[-4:],
                        " ".join(text_parts)[:500],
                    )

    try:
        await _run_single_turn(user_message)

        if is_code_audit:
            review_submission_tools = {"review", "submit_initial_review", "submit_sync_review"}
            has_investigated = any(r.tool in investigative_tools for r in results)
            has_submitted_review = any(
                r.tool in review_submission_tools and r.success for r in results
            )
            last_review_failed = bool(
                results and results[-1].tool in review_submission_tools and not results[-1].success
            )
            missing_review_output = not has_submitted_review and not emitted_texts

            if has_submitted_review:
                logger.info(
                    "🏁 [Investigation Gate] Review already submitted successfully (trace: %s); skipping exploration loop.",
                    trace_id[-4:],
                )
                turn = max_investigation_turns + 1  # Force exit of while loop
            else:
                turn = 1
            while (
                (not has_investigated or last_review_failed or missing_review_output)
                and not has_submitted_review
                and turn < max_investigation_turns
            ):
                turn += 1
                emitted_texts.clear()
                if last_review_failed:
                    failed_reviews = [
                        r for r in results if r.tool in review_submission_tools and not r.success
                    ]
                    last_failed = failed_reviews[-1]
                    err_detail = last_failed.detail or str(last_failed.action_result)
                    logger.info(
                        "🔁 [Self-Healing Review Gate] Feeding review validation error back to model (trace: %s, turn %d/%d): %s",
                        trace_id[-4:],
                        turn,
                        max_investigation_turns,
                        err_detail,
                    )
                    followup_directive = genai_types.Content(
                        role="user",
                        parts=[
                            genai_types.Part.from_text(
                                text=(
                                    f"Review Submission Error Feedback:\n"
                                    f"{err_detail}\n\n"
                                    "Your previous review tool call failed validation. You must fix these schema/grounding "
                                    "errors and call your review tool again with the corrected payload."
                                )
                            )
                        ],
                    )
                elif not has_investigated:
                    logger.info(
                        "🔍 [Investigation Gate] Model attempted review on code changes without "
                        "using investigative tools (trace: %s). Enforcing multi-turn exploration turn %d/%d...",
                        trace_id[-4:],
                        turn,
                        max_investigation_turns,
                    )
                    followup_directive = genai_types.Content(
                        role="user",
                        parts=[
                            genai_types.Part.from_text(
                                text=(
                                    "Mandatory Investigation Gate: You cannot finalize a code review in a single turn without "
                                    "active repository exploration. Use `search_files`, `list_dir`, or `read_file` to inspect callers, "
                                    "directory layout, contract boundaries, and related test suites across the repository before providing your final review."
                                )
                            )
                        ],
                    )
                else:
                    logger.info(
                        "📣 [Review Completion Gate] Model finished investigation without submitting a review tool call or visible output (trace: %s, turn %d/%d); requesting submission.",
                        trace_id[-4:],
                        turn,
                        max_investigation_turns,
                    )
                    followup_directive = genai_types.Content(
                        role="user",
                        parts=[
                            genai_types.Part.from_text(
                                text=(
                                    "Your previous turn produced no review submission tool call or visible review payload after investigation. "
                                    "Call your formal review tool (`submit_initial_review`, `submit_sync_review`, or `review`) now with your complete review."
                                )
                            )
                        ],
                    )
                await _run_single_turn(followup_directive)
                has_investigated = any(r.tool in investigative_tools for r in results)
                has_submitted_review = any(
                    r.tool in review_submission_tools and r.success for r in results
                )
                last_review_failed = bool(
                    results
                    and results[-1].tool in review_submission_tools
                    and not results[-1].success
                )
                missing_review_output = not has_submitted_review and not emitted_texts
    except Exception as run_err:
        if "LlmCallsLimitExceededError" in type(run_err).__name__:
            logger.warning(
                "🛑 Auditor reached max LLM calls limit (%d calls) for trace %s: %s",
                max_llm_calls,
                trace_id[-4:],
                run_err,
                extra={
                    "json_fields": {
                        "event_type": "max_llm_calls_exceeded",
                        "max_llm_calls": max_llm_calls,
                        "trace_id": trace_id,
                        "error": str(run_err),
                    }
                },
            )
        else:
            raise


def _submit_decisions_fast_path_review(
    gh_client: Github | None,
    repo_full_name: str,
    pr_number: int | None,
    head_sha: str,
    canonical: str,
    summary: str,
    scorecard_rows: list[dict[str, Any]],
    results: list[ActionResult],
) -> bool:
    """Submit a formal APPROVE review for Decisions API fast-paths.

    Returns True only when a review was actually submitted via _submit_formal_review
    and recorded using a _REVIEW_SUBMISSION_TOOLS ActionResult.
    """
    if gh_client is None or not pr_number:
        return False

    try:
        pr = gh_client.get_repo(repo_full_name).get_pull(int(pr_number))
        table_lines = "\n".join(
            f"| **{row.get('dimension', 'Dimension')}** | `{row.get('status', 'PASS')}` | {row.get('notes', '')} |"
            for row in scorecard_rows
        )
        body = (
            "## 🛡️ Code Review: `APPROVE`\n\n"
            f"### 1. Executive Summary\n\n{summary}\n\n"
            "---\n\n"
            "### 3. Audit Dimension Scorecard\n\n"
            "| Dimension | Status | Notes |\n"
            "| :--- | :---: | :--- |\n"
            f"{table_lines}\n"
        )
        status_msg, submitted = _submit_formal_review(
            pr=pr,
            body=body,
            event="APPROVE",
            target_key=f"{repo_full_name}#{pr_number}",
            analyzed_sha=head_sha,
            model_name="gemini-decision-2",
        )
        if not submitted:
            logger.info(
                "Decisions API fast-path skipped formal writeback for %s#%s (%s); escalating to ADK",
                repo_full_name,
                pr_number,
                status_msg,
            )
            return False

        tool_name = (
            "submit_sync_review"
            if canonical == "pull_request.synchronize"
            else "submit_initial_review"
        )
        results.append(
            ActionResult(
                tool=tool_name,
                success=True,
                detail=status_msg,
                action_result={"verdict": "APPROVE"},
                data={"scorecard": scorecard_rows},
            )
        )
        return True
    except Exception as exc:
        logger.warning(
            "Decisions API fast-path review submission failed for %s#%s: %s; escalating to ADK",
            repo_full_name,
            pr_number,
            exc,
        )
        return False


def _submit_deterministic_review(
    gh_client: Github,
    repo_full_name: str,
    pr_number: int | None,
    head_sha: str,
    canonical: str,
    final_session: Any,
    emitted_texts: list[str],
    results: list[ActionResult],
    *,
    force: bool = False,
    comment_body: str = "",
    is_pr: bool = True,
    model_name: str | None = None,
) -> None:
    """Submit formal code review extracted from session state or emitted texts."""
    if not is_pr:
        logger.debug(
            "Deterministic review skipped for %s#%s: target is an issue, not a pull request",
            repo_full_name,
            pr_number,
        )
        return

    review_payload = ""
    if final_session and final_session.state:
        raw_analysis = final_session.state.get("code_review_analysis")
        raw_verdict = final_session.state.get("audit_verdict")

        if raw_analysis:
            if hasattr(raw_analysis, "model_dump_json"):
                review_payload = raw_analysis.model_dump_json()
            elif isinstance(raw_analysis, dict):
                review_payload = json.dumps(raw_analysis)
            else:
                review_payload = str(raw_analysis)
        elif raw_verdict:
            if hasattr(raw_verdict, "model_dump_json"):
                review_payload = raw_verdict.model_dump_json()
            elif isinstance(raw_verdict, dict):
                review_payload = json.dumps(raw_verdict)
            else:
                review_payload = str(raw_verdict)

    if not review_payload and emitted_texts:
        full_text = "\n\n".join(emitted_texts)
        is_review_content = (
            "Scorecard" in full_text
            or "| Category |" in full_text
            or "Verdict:" in full_text
            or '"verdict"' in full_text
            or '"executive_summary"' in full_text
            or '"critical_issues"' in full_text
            or '"resolutions"' in full_text
            or "Code Review" in full_text
        )
        if is_review_content:
            review_payload = full_text

    if review_payload and pr_number:
        try:
            repo = gh_client.get_repo(repo_full_name)
            pr = repo.get_pull(pr_number)
            review_state = {
                "review_mode": ("sync" if canonical == "pull_request.synchronize" else "initial"),
                "is_explicit_review": force,
                "force_review": force,
                "comment_body": comment_body,
                "model_name": model_name,
            }
            if final_session and final_session.state:
                for k in (
                    "deterministic_contract_scorecard_item",
                    "deterministic_security_scorecard_item",
                    "deterministic_test_scorecard_item",
                    "deterministic_concurrency_scorecard_item",
                    "deterministic_logic_scorecard_item",
                ):
                    if k in final_session.state:
                        review_state[k] = final_session.state[k]
                    elif f"user:{k}" in final_session.state:
                        review_state[k] = final_session.state[f"user:{k}"]

            fallback_event = ""
            if isinstance(raw_verdict, str) and raw_verdict.strip().upper() in (
                "APPROVE",
                "REQUEST_CHANGES",
                "COMMENT",
            ):
                fallback_event = raw_verdict.strip().upper()
            elif hasattr(raw_verdict, "verdict") and getattr(raw_verdict, "verdict", None):
                fallback_event = str(raw_verdict.verdict).strip().upper()
            elif isinstance(raw_verdict, dict) and raw_verdict.get("verdict"):
                fallback_event = str(raw_verdict["verdict"]).strip().upper()
            elif hasattr(raw_analysis, "verdict") and getattr(raw_analysis, "verdict", None):
                fallback_event = str(raw_analysis.verdict).strip().upper()
            elif isinstance(raw_analysis, dict) and raw_analysis.get("verdict"):
                fallback_event = str(raw_analysis["verdict"]).strip().upper()

            detail, submitted = _submit_formal_review(
                pr,
                review_payload,
                fallback_event,
                f"{repo_full_name}#{pr_number}",
                review_state,
                analyzed_sha=head_sha,
                force=force,
                model_name=model_name,
            )
            results.append(
                ActionResult(
                    tool="review",
                    success=submitted,
                    detail=detail,
                )
            )
            logger.info(
                "Deterministic review result [repo=%s, item_id=%s, result=%s]",
                repo_full_name,
                pr_number,
                detail,
            )
            if submitted and head_sha:
                review_checkpoint_manager.mark_completed(repo_full_name, pr_number, head_sha)
            elif not submitted:
                logger.warning(
                    "Deterministic review was not submitted for PR #%d: %s",
                    pr_number,
                    detail,
                )
        except Exception as fallback_err:
            logger.warning(
                "Deterministic review submission failed: %s",
                fallback_err,
            )
    elif not review_payload and pr_number:
        logger.warning(
            "Deterministic review skipped for PR #%d: no structured review payload found",
            pr_number,
        )
        results.append(
            ActionResult(
                tool="review",
                success=False,
                detail="Skipped: no structured review payload found in session state or emitted texts.",
            )
        )


_CONVERSATIONAL_REPLY_STATE_KEY = "conversational_reply"


def _fresh_session_reply(final_session: Any, prior_state: dict[str, Any]) -> str:
    """Return the reply this run wrote to session state, or "" when there is none.

    ADK's ``output_key`` capture (``conversational_reply``) is an authoritative
    final answer: ``LlmAgent`` writes it only for events that satisfy
    ``is_final_response()`` and carry non-thought text, which is exactly the
    gate this runner applies when collecting emitted text. Reading it back is an
    independent second layer, mirroring the precedence the audit path already
    uses for ``code_review_analysis``.

    Comparing against the pre-run snapshot matters: session state is scoped to
    the PR thread, so a reply written by an earlier webhook would otherwise be
    reposted when the current run produced no answer of its own.

    Args:
        final_session: Session object fetched after the run, or None.
        prior_state: Session state captured immediately before the run.

    Returns:
        The fresh reply text, or "" if state holds no new answer.
    """
    if not final_session or not getattr(final_session, "state", None):
        return ""
    candidate = final_session.state.get(_CONVERSATIONAL_REPLY_STATE_KEY)
    if not isinstance(candidate, str) or not candidate.strip():
        return ""
    if candidate == prior_state.get(_CONVERSATIONAL_REPLY_STATE_KEY):
        return ""
    return candidate


def _post_conversational_reply(
    gh_client: Github,
    repo_full_name: str,
    pr_number: int | None,
    emitted_texts: list[str],
    trace_id: str,
    results: list[ActionResult],
    *,
    state_reply: str | None = None,
    model_name: str | None = None,
) -> None:
    """Post conversational reply comment to issue or PR thread.

    Prefers the session-state reply (ADK's own final-output capture) and falls
    back to text collected from final-response events.
    """
    if not pr_number:
        return

    full_reply = (state_reply or "").strip() or "\n\n".join(emitted_texts).strip()
    if not full_reply:
        return

    # Internal system notice leak prevention:
    # If the reply contains internal execution halt notices, strip them or suppress the reply entirely
    # to prevent leaking internal framework errors to public GitHub discussions.
    if "[⚠️ SYSTEM NOTICE: Execution halted" in full_reply:
        # Strip system notice lines if there is substantive user text, otherwise suppress completely
        cleaned_lines = [
            line
            for line in full_reply.splitlines()
            if "[⚠️ SYSTEM NOTICE: Execution halted" not in line
        ]
        full_reply = "\n".join(cleaned_lines).strip()
        if not full_reply:
            logger.warning(
                "⚠️ Suppressed conversational reply on %s#%s containing only internal system notice (%s)",
                repo_full_name,
                pr_number,
                trace_id[-4:],
            )
            return

    source = "session_state" if (state_reply or "").strip() else "emitted_texts"
    logger.debug(
        "💬 Reply source: %s (trace: %s, %d chars)",
        source,
        trace_id[-4:],
        len(full_reply),
    )

    target_key = f"{repo_full_name}#{pr_number}"
    if _COMMENT_RATE_LIMITER.is_allowed(target_key):
        try:
            repo = gh_client.get_repo(repo_full_name)
            issue = repo.get_issue(pr_number)
            comment_obj = issue.create_comment(full_reply)
            _COMMENT_RATE_LIMITER.record(target_key)
            results.append(
                ActionResult(
                    tool="add_comment",
                    success=True,
                    detail=f"Posted conversational comment to #{pr_number}: {getattr(comment_obj, 'html_url', 'OK')}",
                )
            )
            logger.info(
                "💬 Posted conversational comment [repo=%s, item_id=%s, model=%s, trace_id=%s]",
                repo_full_name,
                pr_number,
                model_name or "unknown",
                trace_id[-4:],
                extra={
                    "json_fields": {
                        "event": "conversational_comment_posted",
                        "repo": repo_full_name,
                        "item_id": pr_number,
                        "model": model_name or "unknown",
                        "trace_id": trace_id,
                        "url": getattr(comment_obj, "html_url", ""),
                    }
                },
            )
        except Exception as comment_err:
            logger.warning(
                "Failed to post conversational comment to #%d: %s",
                pr_number,
                comment_err,
            )
    else:
        logger.warning(
            "Conversational comment rate limited for %s (trace: %s)",
            target_key,
            trace_id[-4:],
        )


_REVIEW_SUBMISSION_TOOLS = frozenset({"review", "submit_initial_review", "submit_sync_review"})
_WRITEBACK_SKIP_PREFIXES = ("Skipped:", "Error:", "Deferred:")


def _is_submitted_review_result(result: ActionResult) -> bool:
    """Return True when a review submission ActionResult actually wrote to GitHub."""
    if getattr(result, "tool", "") not in _REVIEW_SUBMISSION_TOOLS or not getattr(
        result, "success", False
    ):
        return False
    detail = str(getattr(result, "detail", "") or "")
    if detail.startswith(_WRITEBACK_SKIP_PREFIXES):
        return False
    act = getattr(result, "action_result", None)
    act_text = (
        act.get("result", "") if isinstance(act, dict) else (act if isinstance(act, str) else "")
    )
    return not (isinstance(act_text, str) and act_text.startswith(_WRITEBACK_SKIP_PREFIXES))


def _has_meaningful_writeback(results: list[ActionResult] | None) -> bool:
    """Return True if at least one public writeback action succeeded on GitHub."""
    if not results:
        return False
    writeback_tools = {
        *_REVIEW_SUBMISSION_TOOLS,
        "add_comment",
        "create_issue",
        "resolve_review_thread",
        "resolve_bot_review_threads",
        "proactive_reconciliation_summary",
    }
    for r in results:
        tool = getattr(r, "tool", "")
        success = getattr(r, "success", False)
        if tool in writeback_tools and success:
            if tool in _REVIEW_SUBMISSION_TOOLS:
                if _is_submitted_review_result(r):
                    return True
                continue
            return True
    return False


def _resolve_session_active_model(session: Any, fallback: str | None = None) -> str | None:
    """Resolve the active model recorded in ADK session state, falling back to ``fallback``."""
    state = getattr(session, "state", None)
    if state is not None:
        state_dict = (
            state.to_dict()
            if hasattr(state, "to_dict")
            else (state if isinstance(state, dict) else {})
        )
        for key in ("active_model", "user:active_model", "model_name", "user:model_name"):
            val = state_dict.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    return None


def execute_agent_event(
    agent: WebhookAgent,
    event_data: dict[str, Any],
    gh_client: Github,
    trace_id: str,
) -> list[ActionResult]:
    """Execute the ADK agent for an event, managing retries, checkpoints, and fallback submission."""
    from webhook_agent.telemetry.logging import update_log_context, use_log_context

    raw_val = event_data.get("raw_payload")
    raw_initial: dict[str, Any] = raw_val if isinstance(raw_val, dict) else {}
    initial_repo_obj = (
        event_data.get("repository")
        if isinstance(event_data.get("repository"), dict)
        else raw_initial.get("repository")
    )
    initial_repo = (
        initial_repo_obj.get("full_name", "")
        if isinstance(initial_repo_obj, dict)
        else str(event_data.get("repo_name") or "")
    )
    initial_pr_obj = raw_initial.get("pull_request")
    initial_issue_obj = raw_initial.get("issue")
    initial_pr = (
        initial_pr_obj.get("number")
        if isinstance(initial_pr_obj, dict)
        else (initial_issue_obj.get("number") if isinstance(initial_issue_obj, dict) else None)
    )
    with use_log_context(
        repo=initial_repo,
        item_id=str(initial_pr) if initial_pr is not None else "",
        event=str(event_data.get("canonical") or ""),
        delivery_id=str(event_data.get("delivery_id") or ""),
        trace_id=trace_id,
        model=str(getattr(agent, "_current_model_name", "") or ""),
    ):
        return _execute_agent_event_impl(
            agent,
            event_data,
            gh_client,
            trace_id,
            update_log_context_fn=update_log_context,
        )


def _execute_agent_event_impl(
    agent: WebhookAgent,
    event_data: dict[str, Any],
    gh_client: Github,
    trace_id: str,
    *,
    update_log_context_fn: Any = None,
) -> list[ActionResult]:
    repo_full_name = (
        event_data.get("repository", {}).get("full_name")
        if event_data.get("repository")
        else event_data.get("repo_name")
    )
    if not repo_full_name or repo_full_name == "unknown":
        raise ValueError("Cannot execute agent event: missing repository full_name")

    canonical = event_data.get("canonical", "")
    raw = event_data.get("raw_payload", {})
    if not isinstance(raw, dict):
        raise ValueError("Cannot execute agent event: raw_payload must be a dictionary")

    pr_number = (raw.get("pull_request") or {}).get("number") or (raw.get("issue") or {}).get(
        "number"
    )
    if not pr_number:
        raise ValueError(
            f"Cannot execute agent event: missing PR or issue number for repository '{repo_full_name}'"
        )

    is_pr_context = bool(
        raw.get("pull_request")
        or (raw.get("issue") or {}).get("pull_request")
        or (raw.get("check_suite") or {}).get("pull_requests")
    )

    # For pull_request_review events, the SHA is in review.commit_id
    # For pull_request events, the SHA is in pull_request.head.sha
    # Fallback to raw.after for push events
    # Check check_suite.pull_requests[].head.sha for check_suite events
    # For issue_comment / PR comment events, head SHA is in diff_sha or head_sha
    review_commit_id = ""
    if raw.get("review") and isinstance(raw.get("review"), dict):
        review_commit_id = str(raw["review"].get("commit_id") or "")

    head_sha = (
        str(
            review_commit_id
            or (raw.get("pull_request") or {}).get("head", {}).get("sha")
            or raw.get("head_sha")
            or raw.get("diff_sha")
            or event_data.get("head_sha")
            or event_data.get("diff_sha")
            or raw.get("after")
            or (raw.get("check_suite") or {})
            .get("pull_requests", [{}])[0]
            .get("head", {})
            .get("sha")
            or ""
        )
        if is_pr_context
        else ""
    )

    base_sha = (
        str(
            (raw.get("pull_request") or {}).get("base", {}).get("sha")
            or raw.get("base_sha")
            or event_data.get("base_sha")
            or (raw.get("check_suite") or {})
            .get("pull_requests", [{}])[0]
            .get("base", {})
            .get("sha")
            or ""
        )
        if is_pr_context
        else ""
    )

    if is_pr_context and (not head_sha or not base_sha) and gh_client and pr_number:
        try:
            pr_obj = gh_client.get_repo(repo_full_name).get_pull(int(pr_number))
            if not head_sha:
                head_sha = str(getattr(getattr(pr_obj, "head", None), "sha", "") or "")
                if head_sha:
                    raw["head_sha"] = head_sha
                    raw["diff_sha"] = raw.get("diff_sha") or head_sha
                    event_data["head_sha"] = head_sha
            if not base_sha:
                base_sha = str(getattr(getattr(pr_obj, "base", None), "sha", "") or "")
                if base_sha:
                    raw["base_sha"] = base_sha
                    event_data["base_sha"] = base_sha
        except Exception as exc:
            logger.debug("Could not resolve head_sha or base_sha from GitHub: %s", exc)

    if head_sha:
        if not raw.get("head_sha"):
            raw["head_sha"] = head_sha
        if not event_data.get("head_sha"):
            event_data["head_sha"] = head_sha

    if base_sha:
        if not raw.get("base_sha"):
            raw["base_sha"] = base_sha
        if not event_data.get("base_sha"):
            event_data["base_sha"] = base_sha

    sender = event_data.get("sender") or {}
    sender_login = sender.get("login", "") if isinstance(sender, dict) else str(sender or "")
    if not sender_login:
        raise ValueError("Cannot execute agent event: missing sender login")

    if gh_client is not None and "gh_client" not in event_data:
        event_data["gh_client"] = gh_client

    logger.debug(
        "✅ All policy checks passed, building session context (trace: %s)",
        trace_id[-4:],
    )

    # Derive session and user IDs via policy layer (PR-scoped, not sender-scoped)
    session_id = agent._derive_session_id(event_data)
    policy = resolve_event_policy(event_data, dry_run=agent.dry_run)
    user_id = policy.session_key

    if policy.mode == Mode.IGNORE:
        logger.info(
            "🛑 Event ignored by policy: %s (trace: %s)",
            policy.reason,
            trace_id[-4:],
        )
        return []

    logger.debug(
        "👤 Session context: session_id=%s, user_id=%s",
        session_id,
        user_id,
    )

    comment_body = (raw.get("comment", {}) or {}).get("body", "")

    results: list[ActionResult] = []
    rate_limited = False
    fatal_error: Exception | None = None
    post_writeback_error = False
    short_circuited = False
    is_resumed_run = bool(
        event_data.get("resumed_checkpoint")
        or str(event_data.get("delivery_id") or "").startswith("resume-")
    )

    # Snapshot guard: the prefetched diff reflects the live PR head, which may have
    # moved past the commit this event targets. Auditing a mixed pair (diff from
    # SHA B against a tree at SHA A) produces reviews about code nobody merged in
    # that shape, so defer and let the newer commit's own event run.
    diff_sha = str(raw.get("diff_sha") or "")
    if policy.mode == Mode.FORMAL_AUDIT and diff_sha and head_sha and diff_sha != head_sha:
        logger.warning(
            "⏭️ Deferring formal audit for %s#%s: diff snapshot %s does not match event head %s",
            repo_full_name,
            pr_number,
            diff_sha[:7],
            head_sha[:7],
        )
        results.append(
            ActionResult(
                tool="plan",
                success=False,
                detail=(
                    f"Deferred: prefetched diff is for {diff_sha[:7]} but the event targets "
                    f"{head_sha[:7]}; the newer commit will be reviewed on its own run."
                ),
            )
        )
        return results

    # Checkpoint gate: skip if commit has already been reviewed, or pause if rate-limited backoff active
    if policy.mode == Mode.FORMAL_AUDIT and pr_number and head_sha:
        checkpoint = review_checkpoint_manager.get_checkpoint(repo_full_name, pr_number, head_sha)
        if (
            checkpoint
            and checkpoint.get("status") == "completed"
            and not policy.is_explicit_request
        ):
            logger.info(
                "🔒 Checkpoint: PR %s#%d at commit %s already reviewed (completed). Skipping.",
                repo_full_name,
                pr_number,
                head_sha,
            )
            results.append(
                ActionResult(
                    tool="review",
                    success=True,
                    detail=f"PR #{pr_number} already reviewed at commit {head_sha} (checkpoint completed)",
                )
            )
            return results

        if (
            checkpoint
            and checkpoint.get("status") == "rate_limited"
            and not event_data.get("resumed_checkpoint")
        ):
            resumable = review_checkpoint_manager.get_resumable(repo_full_name, pr_number, head_sha)
            if resumable is None:
                logger.info(
                    "⏸️ PR %s#%s review is paused due to rate limits; backoff window has not elapsed.",
                    repo_full_name,
                    pr_number,
                )
                results.append(
                    ActionResult(
                        tool="review",
                        success=True,
                        detail=f"PR #{pr_number} review paused (rate_limited, backoff active)",
                    )
                )
                return results
            event_data["resumed_checkpoint"] = resumable

    # Dynamic model routing & tier/key sync
    selected_model = _select_model_for_event(event_data)
    agent._is_review_run = policy.mode == Mode.FORMAL_AUDIT
    current_tier = getattr(agent, "_current_tier", None)
    active_tier = event_data.get("tier") or _resolve_tier()
    tier_changed = current_tier != active_tier
    active_key = get_active_api_key().strip()
    current_key = getattr(agent, "_current_api_key", None)
    key_changed = isinstance(current_key, str) and bool(active_key) and current_key != active_key

    if agent._current_model_name != selected_model or tier_changed or key_changed:
        agent._current_tier = active_tier
        if update_log_context_fn is not None:
            update_log_context_fn(model=selected_model, tier=active_tier)
        logger.info(
            "🔀 Dynamic Model Router: assigned model %s for event '%s' (tier: %s, trace: %s)",
            selected_model,
            canonical,
            active_tier,
            trace_id[-4:],
        )
        if agent._current_model_name != selected_model and hasattr(agent, "_switch_model"):
            agent._switch_model(selected_model)
        elif callable(getattr(agent, "rotate_api_key", None)):
            if agent._current_model_name != selected_model:
                agent._current_model_name = selected_model
            agent.rotate_api_key(active_key)
        elif hasattr(agent, "_switch_model"):
            agent._switch_model(selected_model)

    emitted_texts: list[str] = []
    final_session = None
    prior_state: dict[str, Any] = {}

    changed_files_list = list(raw.get("changed_files") or [])
    doc_extensions = (
        ".md",
        ".markdown",
        ".txt",
        ".rst",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".svg",
    )
    is_code_audit = policy.mode == Mode.FORMAL_AUDIT and any(
        not f.lower().endswith(doc_extensions) for f in changed_files_list
    )
    active_tier = event_data.get("tier") or _resolve_tier()

    # Build user message first to populate event_data with scorecard items
    # Skip initial build if we'll have a PR workspace (rebuilt inside workspace context)
    user_message: genai_types.Content | None = None
    resumed_dossier = event_data.get("precompiled_dossier") or (
        event_data.get("resumed_checkpoint") or {}
    ).get("precompiled_dossier")
    if resumed_dossier:
        logger.info(
            "⚡ Fast-path: using stored precompiled dossier from review checkpoint (skipping AST/symbol pre-audit)"
        )
        user_message = genai_types.Content(
            role="user",
            parts=[genai_types.Part.from_text(text=str(resumed_dossier))],
        )
        event_data["deterministic_precompiled_ast"] = True
    elif not (is_pr_context and head_sha):
        user_message = agent._build_user_message(event_data)
    # If is_pr_context and head_sha, we'll build inside the workspace context below

    # Initialize deterministic_state with populated event_data values
    from webhook_agent.tools.diff_tools import walk_right_side

    active_diff_text = str(raw.get("incremental_diff") or raw.get("pr_diff") or "")
    changed_lines_map: dict[str, list[int]] = {}
    if active_diff_text:
        anchors, _ = walk_right_side(active_diff_text)
        changed_lines_map = {path: sorted(lines) for path, lines in anchors.items() if lines}

    deterministic_state = {
        "is_code_audit": is_code_audit,
        "model_name": agent._current_model_name,
        "active_model": agent._current_model_name,
        "repo_full_name": repo_full_name,
        "pr_number": pr_number,
        "issue_number": pr_number,
        "active_tier": active_tier,
        "deterministic_changed_files": changed_files_list,
        "deterministic_changed_lines": changed_lines_map,
        "deterministic_precompiled_ast": bool(event_data.get("deterministic_precompiled_ast")),
        "formal_review_eligible": policy.mode == Mode.FORMAL_AUDIT,
        "agent_mode": policy.mode,
        "deterministic_contract_scorecard_item": event_data.get(
            "deterministic_contract_scorecard_item"
        ),
        "deterministic_security_scorecard_item": event_data.get(
            "deterministic_security_scorecard_item"
        ),
        "deterministic_test_scorecard_item": event_data.get("deterministic_test_scorecard_item"),
        "deterministic_concurrency_scorecard_item": event_data.get(
            "deterministic_concurrency_scorecard_item"
        ),
        "deterministic_logic_scorecard_item": event_data.get("deterministic_logic_scorecard_item"),
    }

    async def _run() -> None:
        nonlocal results, final_session, user_message, rate_limited
        nonlocal fatal_error, post_writeback_error, short_circuited
        last_error = None
        agent._attempted_model_names = {agent._normalize_model_name(agent._current_model_name)}

        if user_message is None:
            user_message = agent._build_user_message(event_data)
        if user_message is None:
            raise RuntimeError("Failed to build user message for execution")

        deterministic_state["deterministic_precompiled_ast"] = bool(
            event_data.get("deterministic_precompiled_ast")
        )
        for sc_key in (
            "deterministic_contract_scorecard_item",
            "deterministic_security_scorecard_item",
            "deterministic_test_scorecard_item",
            "deterministic_concurrency_scorecard_item",
            "deterministic_logic_scorecard_item",
        ):
            if sc_key in event_data:
                deterministic_state[sc_key] = event_data[sc_key]

        if policy.mode == Mode.FORMAL_AUDIT and active_diff_text:
            from webhook_agent.review.decisions_scorecard import (
                evaluate_scorecard_with_decisions,
            )
            from webhook_agent.review.fast_path import classify_pr_fast_path_with_decisions

            fp_label, fp_conf = await classify_pr_fast_path_with_decisions(
                active_diff_text,
                changed_files_list,
            )
            deterministic_state["decisions_fast_path_label"] = fp_label
            deterministic_state["decisions_fast_path_confidence"] = fp_conf
            has_det_fail = any(
                isinstance(deterministic_state.get(k), dict)
                and deterministic_state[k].get("status") == "FAIL"
                for k in (
                    "deterministic_contract_scorecard_item",
                    "deterministic_security_scorecard_item",
                    "deterministic_test_scorecard_item",
                    "deterministic_concurrency_scorecard_item",
                    "deterministic_logic_scorecard_item",
                )
            )
            if fp_label == "trivial_docs_or_formatting" and not has_det_fail and pr_number:
                docs_rows = [
                    {
                        "dimension": dim,
                        "status": "N/A" if dim != "Test Coverage & Regressions" else "PASS",
                        "notes": f"Classified as trivial_docs_or_formatting (confidence={fp_conf:.2f}).",
                    }
                    for dim in (
                        "Logic & Boundaries",
                        "Concurrency & State",
                        "Security & Secrets",
                        "Contract Integrity",
                        "Test Coverage & Regressions",
                    )
                ]
                if _submit_decisions_fast_path_review(
                    gh_client=gh_client,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    canonical=canonical,
                    summary=f"Decisions API fast-path approval: trivial docs/formatting change (confidence={fp_conf:.2f}).",
                    scorecard_rows=docs_rows,
                    results=results,
                ):
                    return

            evaluated_items, escalate_to_adk = await evaluate_scorecard_with_decisions(
                active_diff_text,
                deterministic_state,
            )
            deterministic_state["decisions_escalate_to_adk"] = escalate_to_adk
            for sc_key, sc_item in evaluated_items.items():
                deterministic_state[sc_key] = sc_item.model_dump()
            if not escalate_to_adk and pr_number:
                if _submit_decisions_fast_path_review(
                    gh_client=gh_client,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    canonical=canonical,
                    summary="Decisions API fast-path approval: all 5 audit dimensions evaluated PASS/N/A with >= 0.85 confidence.",
                    scorecard_rows=[s.model_dump() for s in evaluated_items.values()],
                    results=results,
                ):
                    return

        active_runner = (
            agent._runner if policy.mode == Mode.FORMAL_AUDIT else agent._conversational_runner
        )
        active_app_name = (
            getattr(getattr(active_runner, "app", None), "name", agent._app_name) or agent._app_name
        )

        base_prompt_text = (
            getattr(user_message.parts[0], "text", "") or ""
            if (user_message and user_message.parts)
            else ""
        )

        # Save the full formal-audit checkpoint before entering the circuit-breaker /
        # retry loop so Turn-0 model depletion still leaves a resumable checkpoint.
        if policy.mode == Mode.FORMAL_AUDIT and pr_number and head_sha:
            delivery_id = str(event_data.get("delivery_id") or "")
            installation_id = event_data.get("installation_id")
            prior_findings = raw.get("prior_actionable_findings")
            review_checkpoint_manager.save_checkpoint(
                repo=repo_full_name,
                pr_number=pr_number,
                head_sha=head_sha,
                canonical=canonical,
                precompiled_dossier=base_prompt_text,
                pr_diff=str(raw.get("pr_diff") or ""),
                diff_sha=str(raw.get("diff_sha") or ""),
                changed_files=changed_files_list,
                status="pending",
                delivery_id=delivery_id,
                sender=sender_login,
                comment_body=comment_body,
                installation_id=installation_id,
                base_sha=str(raw.get("base_sha") or event_data.get("base_sha") or ""),
                previous_bot_reviews=str(raw.get("previous_bot_reviews") or ""),
                review_round_number=(
                    int(raw["review_round_number"])
                    if isinstance(raw.get("review_round_number"), int)
                    else None
                ),
                prior_reviews_had_request_changes=bool(
                    raw.get("prior_reviews_had_request_changes")
                ),
                prior_reviews_had_findings=bool(raw.get("prior_reviews_had_findings")),
                prior_actionable_findings=(
                    prior_findings if isinstance(prior_findings, list) else None
                ),
                inline_code_context=str(raw.get("inline_code_context") or ""),
            )

        est_prompt_tokens = (len(base_prompt_text) // 4) if base_prompt_text else None
        model_attempts = 0
        circuit_breaker_exhausted = False
        for attempt in range(_MAX_EVENT_ATTEMPTS):
            try:
                # Circuit breaker: skip depleted models before executing inference,
                # without consuming an attempt slot in _MAX_EVENT_ATTEMPTS.
                skipped_models: set[str] = set()
                for _ in range(_MAX_CIRCUIT_BREAKER_SKIPS):
                    depleted_model = getattr(agent, "_current_model_name", None)
                    if not (
                        isinstance(depleted_model, str)
                        and depleted_model.strip()
                        and _DEPLETED_MODEL_REGISTRY.is_depleted(depleted_model)
                    ):
                        break
                    norm_depleted = _normalize_model_name(depleted_model)
                    if norm_depleted in skipped_models:
                        circuit_breaker_exhausted = True
                        break
                    skipped_models.add(norm_depleted)
                    logger.warning(
                        "🚫 Circuit breaker: model %s is depleted; cascading before attempt %d/%d (trace: %s)",
                        depleted_model,
                        attempt + 1,
                        _MAX_EVENT_ATTEMPTS,
                        trace_id[-4:],
                        extra={
                            "json_fields": {
                                "event_type": "circuit_breaker_depleted",
                                "model": depleted_model,
                                "attempt": attempt + 1,
                                "max_event_attempts": _MAX_EVENT_ATTEMPTS,
                                "trace_id": trace_id,
                            }
                        },
                    )
                    cascade_model = agent._advance_model_chain(
                        error=None, estimated_tokens=est_prompt_tokens
                    )
                    if (
                        cascade_model is None
                        or _normalize_model_name(cascade_model) == norm_depleted
                    ):
                        circuit_breaker_exhausted = True
                        break
                    agent._current_model_name = cascade_model
                    model_attempts = 0
                else:
                    circuit_breaker_exhausted = True

                if circuit_breaker_exhausted:
                    rate_limited = True
                    results.clear()
                    emitted_texts.clear()
                    break

                current_model = getattr(agent, "_current_model_name", None)
                if isinstance(current_model, str) and current_model.strip():
                    clean_model = current_model.strip()
                    deterministic_state["model_name"] = clean_model
                    deterministic_state["active_model"] = clean_model
                current_tier_val = getattr(agent, "_current_tier", None) or active_tier
                if isinstance(current_tier_val, str) and current_tier_val.strip():
                    deterministic_state["active_tier"] = current_tier_val.strip()

                if user_message.parts and hasattr(user_message.parts[0], "text"):
                    user_message.parts[0].text = base_prompt_text
                active_runner = (
                    agent._runner
                    if policy.mode == Mode.FORMAL_AUDIT
                    else agent._conversational_runner
                )
                active_app_name = (
                    getattr(getattr(active_runner, "app", None), "name", agent._app_name)
                    or agent._app_name
                )
                session = await agent._session_service.get_session(
                    app_name=active_app_name,
                    user_id=user_id,
                    session_id=session_id,
                )

                # Snapshot the pre-run state so the session's `conversational_reply`
                # can be trusted as this run's answer only if the run rewrote it.
                # Taken on the first read, before any deterministic state append,
                # so bookkeeping writes can never masquerade as a fresh reply.
                prior_state.clear()
                if session is not None and session.state:
                    prior_state.update(session.state)

                if session is None:
                    await agent._session_service.create_session(
                        app_name=active_app_name,
                        user_id=user_id,
                        session_id=session_id,
                        state=deterministic_state,
                    )
                    session = await agent._session_service.get_session(
                        app_name=active_app_name,
                        user_id=user_id,
                        session_id=session_id,
                    )
                    logger.debug(
                        "Created new ADK session %s for user %s",
                        session_id,
                        user_id,
                    )
                if session is None:
                    raise RuntimeError("Failed to create deterministic ADK session")
                if any(
                    session.state.get(key) != value for key, value in deterministic_state.items()
                ):
                    await agent._session_service.append_event(
                        session,
                        Event(
                            invocation_id=trace_id,
                            author="webhook_agent_scope_gate",
                            actions=EventActions(state_delta=deterministic_state),
                        ),
                    )
                    session = await agent._session_service.get_session(
                        app_name=active_app_name,
                        user_id=user_id,
                        session_id=session_id,
                    )

                # Deduplication check: if a review was submitted < 30s ago, inject notice
                if session and session.state:
                    last_review_ts = session.state.get("last_review_timestamp", 0)
                    now = time.time()
                    time_since_review = now - last_review_ts
                    if time_since_review < 30.0:
                        notice = (
                            f"\n\n[⚠️ SYSTEM NOTICE: You submitted a formal PR review {time_since_review:.1f} seconds ago. "
                            "Do NOT call review() again unless explicitly requested by a new /review command.]"
                        )
                        if user_message.parts and hasattr(user_message.parts[0], "text"):
                            user_message.parts[0].text = (user_message.parts[0].text or "") + notice

                    previous_critique = session.state.get("last_review_critique", "")
                    if previous_critique:
                        critique_notice = (
                            f"\n\n[YOUR PREVIOUS REVIEW CRITIQUE]:\n{previous_critique}\n"
                            "Verify line-by-line which specific items were resolved by the new commit."
                        )
                        if user_message.parts and hasattr(user_message.parts[0], "text"):
                            user_message.parts[0].text = (
                                user_message.parts[0].text or ""
                            ) + critique_notice

                from webhook_agent.core.commands import has_review_slash_command

                has_review_intent = is_pr_context and has_review_slash_command(comment_body)
                is_explicit_review = bool(
                    policy.is_explicit_request
                    or has_review_intent
                    or canonical == "pull_request_review_requested"
                )

                # Set user_state values
                user_state_map = agent._session_service.user_state.setdefault(
                    active_app_name, {}
                ).setdefault(user_id, {})
                user_state_map["gh_client"] = gh_client
                user_state_map["repo_full_name"] = repo_full_name
                user_state_map["pr_number"] = pr_number
                user_state_map["issue_number"] = pr_number
                user_state_map["active_tier"] = active_tier
                user_state_map["active_model"] = agent._current_model_name
                user_state_map["model_name"] = agent._current_model_name
                user_state_map["sender"] = sender_login
                user_state_map["review_mode"] = (
                    "sync" if canonical == "pull_request.synchronize" else "initial"
                )
                user_state_map["formal_review_eligible"] = policy.mode == Mode.FORMAL_AUDIT
                # Pin the analysed commit so writeback cannot stamp a review onto
                # a commit that landed while the audit was running.
                user_state_map["head_sha"] = head_sha
                user_state_map["comment_body"] = comment_body
                user_state_map["is_explicit_review"] = is_explicit_review
                user_state_map["force_review"] = is_explicit_review
                for sc_key in (
                    "deterministic_contract_scorecard_item",
                    "deterministic_security_scorecard_item",
                    "deterministic_test_scorecard_item",
                    "deterministic_concurrency_scorecard_item",
                    "deterministic_logic_scorecard_item",
                ):
                    if sc_key in event_data:
                        user_state_map[sc_key] = event_data[sc_key]

                # Execute runner
                await _execute_adk_runner(
                    active_runner=active_runner,
                    user_id=user_id,
                    session_id=session_id,
                    user_message=user_message,
                    trace_id=trace_id,
                    results=results,
                    emitted_texts=emitted_texts,
                    is_code_audit=is_code_audit,
                )

                # Fetch final session
                final_session = await agent._session_service.get_session(
                    app_name=active_app_name,
                    user_id=user_id,
                    session_id=session_id,
                )
                return

            except Exception as e:
                if type(e).__name__ == "AbortAgentExecution" or "AbortAgentExecution" in str(
                    type(e)
                ):
                    logger.info(
                        "🔒 Agent execution short-circuited (trace: %s): %s",
                        trace_id[-4:],
                        e,
                    )
                    short_circuited = True
                    emitted_texts.clear()
                    if is_resumed_run and pr_number and head_sha:
                        review_checkpoint_manager.mark_completed(
                            repo_full_name, pr_number, head_sha
                        )
                    results.append(
                        ActionResult(
                            tool="skip_closed_pr",
                            success=True,
                            detail=f"Execution short-circuited: {e}",
                        )
                    )
                    return

                last_error = e
                if _is_transient_error(e):
                    if _has_meaningful_writeback(results):
                        logger.warning(
                            "Transient error occurred after meaningful writeback (trace: %s); "
                            "skipping retry to prevent duplicate writebacks: %s",
                            trace_id[-4:],
                            e,
                        )
                        post_writeback_error = True
                        return

                    # Per-model budget: force cascade if this model has been tried too many times.
                    model_before = agent._current_model_name
                    model_attempts += 1
                    if model_attempts >= _MAX_MODEL_ATTEMPTS and attempt < _MAX_EVENT_ATTEMPTS - 1:
                        logger.warning(
                            "📉 Per-model attempt budget exhausted for %s; cascading (trace: %s)",
                            model_before,
                            trace_id[-4:],
                            extra={
                                "json_fields": {
                                    "event_type": "per_model_budget_exhausted",
                                    "model": model_before,
                                    "model_attempts": model_attempts,
                                    "max_model_attempts": _MAX_MODEL_ATTEMPTS,
                                    "trace_id": trace_id,
                                }
                            },
                        )
                        budget_next_model = agent._advance_model_chain(
                            error=e, estimated_tokens=est_prompt_tokens
                        )
                        if budget_next_model is None:
                            results.clear()
                            emitted_texts.clear()
                            break
                        agent._current_model_name = budget_next_model
                        model_attempts = 0
                        retry_delay = 0.5
                        logger.warning(
                            "🔁 Forced model failover after per-model budget (trace: %s): %s -> %s (delay: %.1fs)",
                            trace_id[-4:],
                            model_before,
                            budget_next_model,
                            retry_delay,
                            extra={
                                "json_fields": {
                                    "event_type": "per_model_budget_failover",
                                    "from_model": model_before,
                                    "to_model": budget_next_model,
                                    "retry_delay": retry_delay,
                                    "trace_id": trace_id,
                                }
                            },
                        )
                        results.clear()
                        emitted_texts.clear()
                        if retry_delay > 0:
                            await asyncio.sleep(retry_delay)
                        continue
                    if attempt < _MAX_EVENT_ATTEMPTS - 1:
                        rate_details = extract_rate_limit_details(e)
                        fresh_key = get_active_api_key().strip()
                        current_key = getattr(agent, "_current_api_key", None)
                        rotated_key = (
                            _is_quota_exceeded_error(e, rate_details)
                            and isinstance(current_key, str)
                            and bool(fresh_key)
                            and fresh_key != current_key
                            and callable(getattr(agent, "rotate_api_key", None))
                            and bool(agent.rotate_api_key(fresh_key))
                        )
                        if rotated_key:
                            next_model: str | None = agent._current_model_name
                        else:
                            next_model = agent._advance_model_chain(
                                error=e, estimated_tokens=est_prompt_tokens
                            )
                            if next_model is None:
                                results.clear()
                                emitted_texts.clear()
                                break
                            agent._current_model_name = next_model
                        if _normalize_model_name(next_model) != _normalize_model_name(model_before):
                            model_attempts = 0
                        err_s = str(e).lower()
                        quota_type = rate_details.get("quota_type")
                        is_tpm = (
                            quota_type == "TPM"
                            or "token" in err_s
                            or "tpm" in err_s
                            or "token_count" in err_s
                        )
                        is_instant_failover = (
                            rotated_key
                            or (next_model != model_before)
                            or "503" in err_s
                            or "unavailable" in err_s
                            or "high demand" in err_s
                            or is_tpm
                        )
                        parsed_retry = rate_details.get("retry_after_seconds")
                        if is_instant_failover:
                            retry_delay = 0.5
                        elif parsed_retry is not None and parsed_retry > 0:
                            retry_delay = min(float(parsed_retry) + 0.5, 65.0)
                        else:
                            retry_delay = min(
                                _BACKOFF_BASE * (2**attempt)
                                + random.uniform(
                                    0.0, _BACKOFF_JITTER * _BACKOFF_BASE * (2**attempt)
                                ),
                                _BACKOFF_MAX,
                            )
                        logger.warning(
                            "Transient error on attempt %d/%d (trace: %s): %s. Active model failover -> %s (delay: %.1fs)",
                            attempt + 1,
                            _MAX_EVENT_ATTEMPTS,
                            trace_id[-4:],
                            e,
                            agent._current_model_name,
                            retry_delay,
                            extra={
                                "json_fields": {
                                    "event_type": "transient_model_error",
                                    "attempt": attempt + 1,
                                    "max_event_attempts": _MAX_EVENT_ATTEMPTS,
                                    "trace_id": trace_id,
                                    "error": str(e),
                                    "failover_model": agent._current_model_name,
                                    "retry_delay": retry_delay,
                                }
                            },
                        )
                        results.clear()
                        emitted_texts.clear()
                        if retry_delay > 0:
                            await asyncio.sleep(retry_delay)
                        continue

                    results.clear()
                    emitted_texts.clear()
                    break
                else:
                    logger.debug(
                        "Non-transient error: aborting retries (trace: %s)",
                        trace_id[-4:],
                    )
                    logger.exception(
                        "ADK agent run failed (trace: %s)",
                        trace_id[-4:],
                    )
                    if _has_meaningful_writeback(results):
                        logger.warning(
                            "Non-transient error occurred after meaningful writeback (trace: %s); "
                            "suppressing re-raise to prevent duplicate writebacks: %s",
                            trace_id[-4:],
                            e,
                        )
                        post_writeback_error = True
                        return
                    fatal_error = e
                    results.clear()
                    emitted_texts.clear()
                    break

        if fatal_error is not None:
            if is_resumed_run and pr_number and head_sha:
                review_checkpoint_manager.mark_failed(
                    repo_full_name, pr_number, head_sha, str(fatal_error)
                )
            raise fatal_error

        if circuit_breaker_exhausted or (last_error and _is_transient_error(last_error)):
            if last_error is not None and _is_transient_error(last_error):
                logger.debug(
                    "All retry attempts exhausted (trace: %s): retrying model was unavailable",
                    trace_id[-4:],
                )
                logger.error(
                    "Model unavailable after %d event attempts (trace: %s)",
                    _MAX_EVENT_ATTEMPTS,
                    trace_id[-4:],
                )
                error_msg = str(last_error)
                rate_details = extract_rate_limit_details(last_error)
                retry_seconds = rate_details.get("retry_after_seconds")
                failure_detail = (
                    f"Model unavailable after {_MAX_EVENT_ATTEMPTS} event attempts: {last_error}"
                )
            else:
                logger.error(
                    "All candidate models are depleted; aborting event before inference (trace: %s)",
                    trace_id[-4:],
                )
                error_msg = "All candidate models depleted"
                retry_seconds = None
                failure_detail = "Model unavailable: all candidate models depleted"

            rate_limited = True
            results.clear()
            emitted_texts.clear()
            if pr_number and head_sha:
                review_checkpoint_manager.mark_rate_limited(
                    repo=repo_full_name,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    error_message=error_msg,
                    retry_after_seconds=retry_seconds,
                )
            results.append(
                ActionResult(
                    tool="plan",
                    success=False,
                    detail=failure_detail,
                )
            )

    def _finalize_results() -> None:
        if rate_limited or fatal_error is not None or post_writeback_error or short_circuited:
            return
        executed_model = _resolve_session_active_model(
            final_session, getattr(agent, "_current_model_name", None)
        )
        has_review_action = any(r.tool in _REVIEW_SUBMISSION_TOOLS and r.success for r in results)

        is_comment_reconciliation = False
        if policy.mode != Mode.FORMAL_AUDIT and not has_review_action and emitted_texts:
            full_text = "\n\n".join(emitted_texts)
            has_resolutions = '"resolutions"' in full_text
            has_verdict = '"verdict"' in full_text
            is_pr_comment = canonical.startswith(
                (
                    "issue_comment.",
                    "pull_request_review_comment.",
                    "pull_request_review.",
                )
            )
            if is_pr_comment and has_resolutions and has_verdict:
                is_comment_reconciliation = True
                logger.info(
                    "Comment reconciliation detected (trace: %s): promoting to deterministic review submission",
                    trace_id[-4:],
                )

        has_investigated = any(r.tool in {"read_file", "search_files", "list_dir"} for r in results)
        if policy.mode == Mode.FORMAL_AUDIT or is_comment_reconciliation:
            if has_review_action:
                if pr_number and head_sha:
                    if any(_is_submitted_review_result(r) for r in results):
                        review_checkpoint_manager.mark_completed(
                            repo_full_name, pr_number, head_sha
                        )
                    elif is_resumed_run:
                        err_detail = next(
                            (r.detail for r in results if not _is_submitted_review_result(r)),
                            "Review action skipped without submission",
                        )
                        review_checkpoint_manager.mark_failed(
                            repo_full_name, pr_number, head_sha, err_detail
                        )
            elif is_code_audit and not has_investigated:
                logger.warning(
                    "⚠️ [Investigation Gate] Code audit completed without any investigative tool calls (%s); suppressing ungrounded review writeback.",
                    trace_id[-4:],
                )
                if is_resumed_run and pr_number and head_sha:
                    review_checkpoint_manager.mark_failed(
                        repo_full_name,
                        pr_number,
                        head_sha,
                        "Suppressed ungrounded review without repository investigation",
                    )
            else:
                from webhook_agent.core.commands import has_review_slash_command

                has_review_intent = is_pr_context and has_review_slash_command(comment_body)
                is_explicit_review = bool(
                    policy.is_explicit_request
                    or has_review_intent
                    or canonical == "pull_request_review_requested"
                )
                _submit_deterministic_review(
                    gh_client=gh_client,
                    repo_full_name=repo_full_name,
                    pr_number=pr_number,
                    head_sha=head_sha,
                    canonical=canonical,
                    final_session=final_session,
                    emitted_texts=emitted_texts,
                    results=results,
                    force=is_explicit_review,
                    comment_body=comment_body,
                    is_pr=is_pr_context,
                    model_name=executed_model,
                )
                if (
                    is_resumed_run
                    and pr_number
                    and head_sha
                    and not any(_is_submitted_review_result(r) for r in results)
                ):
                    err_detail = next(
                        (r.detail for r in results if not r.success),
                        "Deterministic review did not complete submission",
                    )
                    review_checkpoint_manager.mark_failed(
                        repo_full_name, pr_number, head_sha, err_detail
                    )
        elif policy.mode != Mode.FORMAL_AUDIT and not is_comment_reconciliation:
            _post_conversational_reply(
                gh_client=gh_client,
                repo_full_name=repo_full_name,
                pr_number=pr_number,
                emitted_texts=emitted_texts,
                trace_id=trace_id,
                results=results,
                state_reply=_fresh_session_reply(final_session, prior_state),
                model_name=executed_model,
            )

    async def _execute_with_workspace() -> None:
        nonlocal user_message
        if not is_pr_context or not head_sha:
            if user_message is None:
                user_message = agent._build_user_message(event_data)
                deterministic_state["deterministic_precompiled_ast"] = bool(
                    event_data.get("deterministic_precompiled_ast")
                )
                if "deterministic_contract_scorecard_item" in event_data:
                    deterministic_state["deterministic_contract_scorecard_item"] = event_data[
                        "deterministic_contract_scorecard_item"
                    ]
                if "deterministic_security_scorecard_item" in event_data:
                    deterministic_state["deterministic_security_scorecard_item"] = event_data[
                        "deterministic_security_scorecard_item"
                    ]
                if "deterministic_test_scorecard_item" in event_data:
                    deterministic_state["deterministic_test_scorecard_item"] = event_data[
                        "deterministic_test_scorecard_item"
                    ]
                if "deterministic_concurrency_scorecard_item" in event_data:
                    deterministic_state["deterministic_concurrency_scorecard_item"] = event_data[
                        "deterministic_concurrency_scorecard_item"
                    ]
                if "deterministic_logic_scorecard_item" in event_data:
                    deterministic_state["deterministic_logic_scorecard_item"] = event_data[
                        "deterministic_logic_scorecard_item"
                    ]
            await _run()
            _finalize_results()
            return

        async with pr_workspace(gh_client, repo_full_name, head_sha) as ws_env:
            if ws_env is not None:
                with use_environment(ws_env):
                    # (Re)build the user message inside the active PR workspace so that
                    # compile_pre_audit_dossier() can read get_active_environment() and
                    # produce real deterministic scorecard items instead of UNKNOWN.
                    user_message = agent._build_user_message(event_data)
                    deterministic_state["deterministic_precompiled_ast"] = bool(
                        event_data.get("deterministic_precompiled_ast")
                    )
                    for sc_key in (
                        "deterministic_contract_scorecard_item",
                        "deterministic_security_scorecard_item",
                        "deterministic_test_scorecard_item",
                        "deterministic_concurrency_scorecard_item",
                        "deterministic_logic_scorecard_item",
                    ):
                        if sc_key in event_data:
                            deterministic_state[sc_key] = event_data[sc_key]
                    if user_message and user_message.parts:
                        logger.debug(
                            "📝 Built user message for agent (length: %d chars)",
                            len(getattr(user_message.parts[0], "text", "") or ""),
                        )
                    await _run()
                    _finalize_results()
            else:
                logger.warning(
                    "⚠️ [_execute_with_workspace] pr_workspace returned None - falling back to OUTSIDE workspace build"
                )
                if user_message is None:
                    user_message = agent._build_user_message(event_data)
                    deterministic_state["deterministic_precompiled_ast"] = bool(
                        event_data.get("deterministic_precompiled_ast")
                    )
                    if "deterministic_contract_scorecard_item" in event_data:
                        deterministic_state["deterministic_contract_scorecard_item"] = event_data[
                            "deterministic_contract_scorecard_item"
                        ]
                    if "deterministic_security_scorecard_item" in event_data:
                        deterministic_state["deterministic_security_scorecard_item"] = event_data[
                            "deterministic_security_scorecard_item"
                        ]
                    if "deterministic_test_scorecard_item" in event_data:
                        deterministic_state["deterministic_test_scorecard_item"] = event_data[
                            "deterministic_test_scorecard_item"
                        ]
                    if "deterministic_concurrency_scorecard_item" in event_data:
                        deterministic_state["deterministic_concurrency_scorecard_item"] = (
                            event_data["deterministic_concurrency_scorecard_item"]
                        )
                    if "deterministic_logic_scorecard_item" in event_data:
                        deterministic_state["deterministic_logic_scorecard_item"] = event_data[
                            "deterministic_logic_scorecard_item"
                        ]
                    if user_message and user_message.parts:
                        logger.debug(
                            "📝 Built user message for agent (length: %d chars)",
                            len(getattr(user_message.parts[0], "text", "") or ""),
                        )
                await _run()
                _finalize_results()

    try:
        run_in_bg_loop(_execute_with_workspace())
    finally:
        resolved_final_model = _resolve_session_active_model(
            final_session, getattr(agent, "_current_model_name", None)
        )
        if isinstance(resolved_final_model, str) and resolved_final_model.strip():
            event_data["executed_model"] = resolved_final_model.strip()
        resolved_final_tier = getattr(agent, "_current_tier", None) or active_tier
        if isinstance(resolved_final_tier, str) and resolved_final_tier.strip():
            event_data["executed_tier"] = resolved_final_tier.strip()

    if not results:
        logger.info(
            "🏁 Agent completed with no actions [repo=%s, item_id=%s, trace_id=%s]",
            repo_full_name,
            pr_number,
            trace_id[-4:],
        )

    return results


__all__ = [
    "execute_agent_event",
]
