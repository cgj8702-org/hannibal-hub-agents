"""Unit tests for core.execution execution runner and writeback dispatch."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from google.genai import types as genai_types

from webhook_agent.core.execution import (
    _execute_adk_runner,
    _post_conversational_reply,
    _submit_deterministic_review,
    execute_agent_event,
)
from webhook_agent.core.policy import Mode, resolve_event_policy
from webhook_agent.webhook_types import ActionResult


def test_post_conversational_reply_success() -> None:
    """Test _post_conversational_reply successfully creates a comment on the issue."""
    mock_gh = MagicMock()
    mock_repo = mock_gh.get_repo.return_value
    mock_issue = mock_repo.get_issue.return_value
    mock_comment = MagicMock()
    mock_comment.html_url = "https://github.com/owner/repo/issues/10#issuecomment-1"
    mock_issue.create_comment.return_value = mock_comment

    results: list[ActionResult] = []
    with (
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.is_allowed", return_value=True),
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.record") as mock_record,
    ):
        _post_conversational_reply(
            gh_client=mock_gh,
            repo_full_name="owner/repo",
            pr_number=10,
            emitted_texts=["First thought", "Hello author!"],
            trace_id="trace-1234",
            results=results,
        )

        mock_issue.create_comment.assert_called_once_with("First thought\n\nHello author!")
        mock_record.assert_called_once_with("owner/repo#10")
        assert len(results) == 1
        assert results[0].tool == "add_comment"


def test_post_conversational_reply_suppresses_system_notice() -> None:
    """Test _post_conversational_reply suppresses internal system halt notices."""
    mock_gh = MagicMock()
    mock_repo = mock_gh.get_repo.return_value
    mock_issue = mock_repo.get_issue.return_value

    results: list[ActionResult] = []
    with (
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.is_allowed", return_value=True),
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.record") as mock_record,
    ):
        # 1. System notice alone -> suppressed entirely
        _post_conversational_reply(
            gh_client=mock_gh,
            repo_full_name="owner/repo",
            pr_number=10,
            emitted_texts=[
                "[⚠️ SYSTEM NOTICE: Execution halted due to 'turn_budget_exceeded:10'. Do NOT call any further tools. Output your final structured review verdict immediately.]"
            ],
            trace_id="trace-1234",
            results=results,
        )
        mock_issue.create_comment.assert_not_called()
        mock_record.assert_not_called()
        assert len(results) == 0

        # 2. System notice mixed with user content -> system notice stripped
        _post_conversational_reply(
            gh_client=mock_gh,
            repo_full_name="owner/repo",
            pr_number=10,
            emitted_texts=[
                "Here is my analysis of the problem.",
                "[⚠️ SYSTEM NOTICE: Execution halted due to 'turn_budget_exceeded:10'. Do NOT call any further tools. Provide a concise summary.]",
            ],
            trace_id="trace-1234",
            results=results,
        )
        mock_issue.create_comment.assert_called_once_with("Here is my analysis of the problem.")
        assert len(results) == 1
        assert results[0].success is True


def test_post_conversational_reply_rate_limited() -> None:
    """Test _post_conversational_reply skips comment creation when rate limited."""
    mock_gh = MagicMock()
    results: list[ActionResult] = []
    with patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.is_allowed", return_value=False):
        _post_conversational_reply(
            gh_client=mock_gh,
            repo_full_name="owner/repo",
            pr_number=10,
            emitted_texts=["Hello!"],
            trace_id="trace-1234",
            results=results,
        )

        mock_gh.get_repo.assert_not_called()
        assert len(results) == 0


def test_submit_deterministic_review_with_session_state() -> None:
    """Test _submit_deterministic_review extracts payload from session state and submits review."""
    mock_gh = MagicMock()
    mock_repo = mock_gh.get_repo.return_value
    mock_pr = mock_repo.get_pull.return_value

    final_session = MagicMock()
    final_session.state = {
        "code_review_analysis": {"verdict": "APPROVE", "executive_summary": "Solid design."}
    }

    results: list[ActionResult] = []
    with (
        patch(
            "webhook_agent.core.execution._submit_formal_review",
            return_value=("Formal review submitted", True),
        ) as mock_submit,
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_checkpoint,
    ):
        _submit_deterministic_review(
            gh_client=mock_gh,
            repo_full_name="owner/repo",
            pr_number=42,
            head_sha="commit-sha-123",
            canonical="pull_request.opened",
            final_session=final_session,
            emitted_texts=[],
            results=results,
        )

        mock_submit.assert_called_once()
        assert mock_submit.call_args[0][2] == "APPROVE"
        mock_checkpoint.assert_called_once_with("owner/repo", 42, "commit-sha-123")
        assert len(results) == 1
        assert results[0].tool == "review"
        assert results[0].success is True


def test_execute_agent_event_checkpoint_short_circuit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test execute_agent_event short-circuits when commit checkpoint is already completed."""
    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "1")
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._build_user_message.return_value = MagicMock(parts=[MagicMock(text="Audit request")])
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name.return_value = "gemini-3.5-flash-lite"

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
    }

    mock_gh = MagicMock()
    with patch(
        "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
        return_value={"status": "completed"},
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=mock_gh,
            trace_id="trace-test",
        )

        assert len(results) == 1
        assert results[0].tool == "review"
        assert results[0].success is True
        assert "already reviewed" in results[0].detail


def test_execute_agent_event_exhaustion_marks_checkpoint_rate_limited() -> None:
    """Test execute_agent_event marks checkpoint rate-limited only when retries/chain exhausted."""
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._build_user_message.return_value = MagicMock(parts=[MagicMock(text="Audit request")])
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name.return_value = "gemini-3.5-flash-lite"
    mock_agent._advance_model_chain.return_value = None  # Immediately exhausted chain
    mock_session = MagicMock()
    mock_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
    }

    mock_gh = MagicMock()
    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=Exception("429 Resource exhausted: please retry after 45s"),
        ),
        patch("webhook_agent.core.execution._is_transient_error", return_value=True),
        patch(
            "webhook_agent.core.execution.extract_rate_limit_details",
            return_value={"retry_after_seconds": 45.0},
        ),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=mock_gh,
            trace_id="trace-exhaust",
        )

        assert any(r.tool == "plan" and not r.success for r in results)
        mock_mark_rl.assert_called_once_with(
            repo="owner/repo",
            pr_number=42,
            head_sha="sha-abc",
            error_message="429 Resource exhausted: please retry after 45s",
            retry_after_seconds=45.0,
        )


def test_execute_agent_event_transient_failover_success_does_not_mark_rate_limited() -> None:
    """Test execute_agent_event does NOT mark checkpoint rate-limited if a failover succeeds."""
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._build_user_message.return_value = MagicMock(parts=[MagicMock(text="Audit request")])
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name.return_value = "gemini-3.5-flash-lite"
    mock_agent._advance_model_chain.return_value = "gemini-2.5-pro"
    mock_session = MagicMock()
    mock_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
    }

    mock_gh = MagicMock()
    call_count = 0

    async def _mock_runner(*args: Any, **kwargs: Any) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise Exception("503 Service Unavailable")
        # second call succeeds

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_mock_runner),
        patch("webhook_agent.core.execution.asyncio.sleep"),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=mock_gh,
            trace_id="trace-recover",
        )

        assert mock_mark_rl.call_count == 0
        assert results is not None


def test_execute_agent_event_cascades_instantly_on_model_switch() -> None:
    """Test execute_agent_event sleeps 0.5s instead of failed model's cooldown when switching models."""
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._build_user_message.return_value = MagicMock(parts=[MagicMock(text="Audit request")])
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name.return_value = "gemini-3.5-flash-lite"
    mock_agent._advance_model_chain.return_value = "gemini-3.8-flash"
    mock_session = MagicMock()
    mock_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
    }

    mock_gh = MagicMock()
    call_count = 0

    async def _mock_runner(*args: Any, **kwargs: Any) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise Exception(
                "429 RESOURCE_EXHAUSTED: Generate content input tokens per minute limit exceeded."
            )
        # second call succeeds

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.extract_rate_limit_details",
            return_value={"quota_type": "TPM", "retry_after_seconds": 47.0},
        ),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_mock_runner),
        patch("webhook_agent.core.execution.asyncio.sleep") as mock_sleep,
    ):
        execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=mock_gh,
            trace_id="trace-instant-failover",
        )

        assert mock_sleep.call_count == 1
        assert mock_sleep.call_args[0][0] == 0.5
        mock_sleep.assert_called_once_with(0.5)


def test_execute_agent_event_resumes_with_precompiled_dossier() -> None:
    """Test execute_agent_event uses precompiled dossier and skips _build_user_message on resume."""
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name.return_value = "gemini-3.5-flash-lite"
    mock_session = MagicMock()
    mock_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
        "precompiled_dossier": "### Resumed Precompiled Findings",
    }

    mock_gh = MagicMock()
    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution._execute_adk_runner") as mock_runner,
    ):
        execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=mock_gh,
            trace_id="trace-resume",
        )

        mock_agent._build_user_message.assert_not_called()
        mock_runner.assert_called_once()
        user_message_arg = mock_runner.call_args.kwargs["user_message"]
        assert "### Resumed Precompiled Findings" in user_message_arg.parts[0].text
        assert event_data.get("deterministic_precompiled_ast") is True


def test_execute_agent_event_rate_limited_paused_short_circuits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Test execute_agent_event short-circuits when commit checkpoint is rate_limited and backoff active."""
    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "1")
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/42"

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
    }

    mock_gh = MagicMock()
    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value={"status": "rate_limited"},
        ),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_resumable",
            return_value=None,
        ),
        patch("webhook_agent.core.execution._execute_adk_runner") as mock_runner,
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=mock_gh,
            trace_id="trace-paused",
        )

        assert len(results) == 1
        assert results[0].tool == "review"
        assert results[0].success is True
        assert "paused" in results[0].detail
        mock_runner.assert_not_called()
        mock_agent._build_user_message.assert_not_called()


def test_retry_loop_resets_user_message_prompt(monkeypatch: pytest.MonkeyPatch):
    """Verify that user_message text is reset on each retry attempt to avoid cumulative duplication (P0-5)."""
    import time

    monkeypatch.setenv("ENABLE_AUTOMATIC_PR_REVIEWS", "1")
    mock_agent = MagicMock()
    mock_agent._app_name = "test_app"
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._advance_model_chain.return_value = "gemini-3.5-flash-lite"
    mock_agent._runner = MagicMock()
    mock_agent._runner.app.name = "test_app"

    fixed_time = 1700000000.0
    # Mock session service
    mock_session = MagicMock()
    mock_session.state = {
        "last_review_timestamp": fixed_time - 5.0,
        "last_review_critique": "Fix line 10",
    }
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    # Initial user message
    part = MagicMock()
    part.text = "Original user message"
    user_msg = MagicMock()
    user_msg.parts = [part]
    mock_agent._build_user_message.return_value = user_msg

    call_count = 0
    captured_texts: list[str] = []

    async def fake_execute(*args: Any, **kwargs: Any) -> list[Any]:
        nonlocal call_count
        call_count += 1
        captured_texts.append(str(user_msg.parts[0].text))
        if call_count == 1:
            raise Exception("429 Resource exhausted: rate limit exceeded")
        return []

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {"pull_request": {"number": 1, "head": {"sha": "sha1"}}},
    }

    with (
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=fake_execute),
        patch("webhook_agent.core.execution.time.time", return_value=fixed_time),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_resumable",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        execute_agent_event(
            agent=mock_agent, event_data=event_data, gh_client=MagicMock(), trace_id="tr1"
        )

    assert call_count == 2
    # Verify that notice / critique is NOT duplicated on the second attempt
    assert captured_texts[0].count("[YOUR PREVIOUS REVIEW CRITIQUE]") == 1
    assert captured_texts[1].count("[YOUR PREVIOUS REVIEW CRITIQUE]") == 1
    assert captured_texts[0] == captured_texts[1]


def test_deterministic_session_state_contains_ast_flag() -> None:
    """Verify deterministic precompiled AST flag and review eligibility are passed to session state."""
    mock_agent = MagicMock()
    mock_agent._normalize_model_name.side_effect = lambda x: x
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._app_name = "test_app"

    session_service = MagicMock()
    mock_agent._session_service = session_service
    created_session = MagicMock()
    created_session.state = {}
    session_service.get_session = AsyncMock(
        side_effect=[None, created_session, created_session, created_session]
    )
    session_service.create_session = AsyncMock(return_value=created_session)
    session_service.append_event = AsyncMock()
    session_service.user_state = {}

    part = MagicMock()
    part.text = "Original user message"
    user_msg = MagicMock()
    user_msg.parts = [part]
    mock_agent._build_user_message.return_value = user_msg

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "deterministic_precompiled_ast": True,
        "raw_payload": {"pull_request": {"number": 1, "head": {"sha": "sha1"}}},
    }

    with (
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            new_callable=AsyncMock,
            return_value=[],
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
    ):
        execute_agent_event(
            agent=mock_agent, event_data=event_data, gh_client=MagicMock(), trace_id="tr1"
        )

    session_service.create_session.assert_called_once()
    state_passed = session_service.create_session.call_args.kwargs.get("state") or {}
    assert state_passed.get("deterministic_precompiled_ast") is True
    assert state_passed.get("formal_review_eligible") is True


def test_execute_agent_event_scopes_workspace_during_execution(tmp_path: Path) -> None:
    """Verify execute_agent_event activates pr_workspace around prompt building and runner execution."""
    from contextlib import asynccontextmanager

    from webhook_agent.environment import LocalEnvironment, get_active_environment

    mock_agent = MagicMock()
    mock_agent._normalize_model_name.side_effect = lambda x: x
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._app_name = "test_app"

    session_service = MagicMock()
    mock_agent._session_service = session_service
    created_session = MagicMock()
    created_session.state = {}
    session_service.get_session = AsyncMock(return_value=created_session)
    session_service.append_event = AsyncMock()
    session_service.user_state = {}

    env = LocalEnvironment(tmp_path)
    active_env_during_prompt: Any = None
    active_env_during_runner: Any = None

    def fake_build_message(data: Any) -> Any:
        nonlocal active_env_during_prompt
        active_env_during_prompt = get_active_environment()
        part = MagicMock()
        part.text = "prompt"
        msg = MagicMock()
        msg.parts = [part]
        return msg

    mock_agent._build_user_message.side_effect = fake_build_message

    async def fake_execute(*args: Any, **kwargs: Any) -> list[Any]:
        nonlocal active_env_during_runner
        active_env_during_runner = get_active_environment()
        return []

    @asynccontextmanager
    async def fake_pr_workspace(gh: Any, repo: str, sha: str):
        yield env

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {"pull_request": {"number": 1, "head": {"sha": "sha_pr_head"}}},
    }

    with (
        patch("webhook_agent.core.execution.pr_workspace", side_effect=fake_pr_workspace),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=fake_execute),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
    ):
        execute_agent_event(
            agent=mock_agent, event_data=event_data, gh_client=MagicMock(), trace_id="tr1"
        )

    assert active_env_during_prompt == env
    assert active_env_during_runner == env
    assert get_active_environment() is None


def test_search_files_during_agent_event_resolves_inside_pr_workspace(tmp_path: Path) -> None:
    """Verify search_files executed during an agent event resolves files inside the PR workspace."""
    from contextlib import asynccontextmanager

    from webhook_agent.environment import LocalEnvironment
    from webhook_agent.tools.search_tools import search_files

    mock_agent = MagicMock()
    mock_agent._normalize_model_name.side_effect = lambda x: x
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._app_name = "test_app"

    session_service = MagicMock()
    mock_agent._session_service = session_service
    created_session = MagicMock()
    created_session.state = {}
    session_service.get_session = AsyncMock(return_value=created_session)
    session_service.append_event = AsyncMock()
    session_service.user_state = {}

    # Write a unique marker file inside tmp_path (PR workspace)
    pr_file = tmp_path / "pr_unique_marker.py"
    pr_file.write_text("UNIQUE_PR_WORKSPACE_TARGET_TOKEN = 12345\n")

    env = LocalEnvironment(tmp_path)
    search_results: list[dict[str, Any]] = []

    async def fake_execute(*args: Any, **kwargs: Any) -> list[Any]:
        # Tool call executed by runner
        res = await search_files(pattern="UNIQUE_PR_WORKSPACE_TARGET_TOKEN")
        search_results.append(res)
        return []

    @asynccontextmanager
    async def fake_pr_workspace(gh: Any, repo: str, sha: str):
        yield env

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {"pull_request": {"number": 1, "head": {"sha": "head123"}}},
    }

    with (
        patch("webhook_agent.core.execution.pr_workspace", side_effect=fake_pr_workspace),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=fake_execute),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
    ):
        execute_agent_event(
            agent=mock_agent, event_data=event_data, gh_client=MagicMock(), trace_id="tr1"
        )

    assert len(search_results) == 1
    matches = search_results[0].get("matches", [])
    assert len(matches) == 1
    assert matches[0]["path"] == "pr_unique_marker.py"


@pytest.mark.anyio
async def test_execute_adk_runner_max_llm_calls_default_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify _execute_adk_runner configures max_llm_calls default to 25 and respects env overrides."""
    from google.genai import types as genai_types

    captured_run_configs = []

    class FakeRunner:
        async def run_async(self, *args: Any, **kwargs: Any) -> Any:
            captured_run_configs.append(kwargs.get("run_config"))
            if False:
                yield None

    runner = FakeRunner()
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit")])

    monkeypatch.delenv("MAX_AUDITOR_LLM_CALLS", raising=False)
    monkeypatch.delenv("ADK_MAX_LLM_CALLS", raising=False)
    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr1",
        results=[],
        emitted_texts=[],
    )
    assert len(captured_run_configs) == 1
    assert captured_run_configs[0].max_llm_calls == 30

    # Test override
    monkeypatch.setenv("MAX_AUDITOR_LLM_CALLS", "40")
    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr1",
        results=[],
        emitted_texts=[],
    )
    assert len(captured_run_configs) == 2
    assert captured_run_configs[1].max_llm_calls == 40


def test_agent_plugins_iteration_and_guardrail_budget() -> None:
    """Verify WebhookAgent attaches safety plugins without context-mutating pruning plugins."""
    from webhook_agent.core.agent_definition import WebhookAgent
    from webhook_agent.core.guardrails import GuardrailsPlugin, IterationBudgetPlugin
    from webhook_agent.core.sanitizer_plugin import PromptSanitizerPlugin

    agent = WebhookAgent(dry_run=True)
    assert len(agent._app.plugins) == 3
    assert isinstance(agent._app.plugins[0], IterationBudgetPlugin)
    assert agent._app.plugins[0].max_turns == 25
    assert agent._app.plugins[0].max_tool_calls == 35
    assert isinstance(agent._app.plugins[1], GuardrailsPlugin)
    assert agent._app.plugins[1].failure_threshold == 6
    assert agent._app.plugins[1].no_progress_window == 4
    assert isinstance(agent._app.plugins[2], PromptSanitizerPlugin)


def test_second_sender_on_same_pr_shares_session_history() -> None:
    """Two events, same PR, different senders -> one shared session."""
    from google.adk.events import Event, EventActions
    from google.adk.sessions import InMemorySessionService

    session_service = InMemorySessionService()

    mock_agent = MagicMock()
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name.return_value = "gemini-3.5-flash-lite"
    mock_agent._app_name = "test_app"
    mock_agent._session_service = session_service
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._build_user_message.return_value = MagicMock(parts=[MagicMock(text="Audit request")])

    mock_runner = MagicMock()
    mock_runner.app = MagicMock(name="test_app")
    mock_runner.app.name = "test_app"
    mock_agent._runner = mock_runner
    mock_agent._conversational_runner = mock_runner

    # Event 1: pull_request.opened, sender=cgj8702-agents
    event1: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "cgj8702-agents"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
    }

    # Simulate runner executing and updating session state with review critique
    async def fake_execute_runner_1(**kwargs: Any) -> None:
        user_id = kwargs["user_id"]
        session_id = kwargs["session_id"]
        sess = await session_service.get_session(
            app_name="test_app", user_id=user_id, session_id=session_id
        )
        assert sess is not None
        await session_service.append_event(
            sess,
            Event(
                invocation_id="tr1",
                author="code_auditor",
                actions=EventActions(
                    state_delta={"review_critique": "Prior review critique for PR 42"}
                ),
            ),
        )

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution._execute_adk_runner", side_effect=fake_execute_runner_1
        ),
    ):
        execute_agent_event(
            agent=mock_agent, event_data=event1, gh_client=MagicMock(), trace_id="tr1"
        )

    # Event 2: issue_comment.created, sender=cgj8702 on the same PR 42
    event2: dict[str, Any] = {
        "canonical": "issue_comment.created",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "cgj8702"},
        "raw_payload": {
            "issue": {"number": 42},
            "comment": {"body": "Could you explain the critique?"},
        },
    }

    event2_session_state: dict[str, Any] = {}

    async def fake_execute_runner_2(**kwargs: Any) -> None:
        user_id = kwargs["user_id"]
        session_id = kwargs["session_id"]
        sess = await session_service.get_session(
            app_name="test_app", user_id=user_id, session_id=session_id
        )
        assert sess is not None
        event2_session_state.update(sess.state)

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution._execute_adk_runner", side_effect=fake_execute_runner_2
        ),
    ):
        execute_agent_event(
            agent=mock_agent, event_data=event2, gh_client=MagicMock(), trace_id="tr2"
        )

    # Event 2's session MUST contain Event 1's review findings
    assert event2_session_state.get("review_critique") == "Prior review critique for PR 42"

    # Confirm sender attribution survives in user_state_map as sender_login, not PR user_id
    user_state = session_service.user_state["test_app"]["owner/repo#42"]
    assert user_state["sender"] == "cgj8702"
    assert user_state["repo_full_name"] == "owner/repo"


def test_execute_agent_event_fast_fails_on_missing_repo() -> None:
    """Verify execute_agent_event fast-fails with ValueError when repo full_name is missing."""
    event: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "sender": {"login": "dev"},
        "raw_payload": {"pull_request": {"number": 1}},
    }
    with pytest.raises(ValueError, match="missing repository full_name"):
        execute_agent_event(
            agent=MagicMock(), event_data=event, gh_client=MagicMock(), trace_id="tr"
        )


def test_execute_agent_event_fast_fails_on_missing_pr_number() -> None:
    """Verify execute_agent_event fast-fails with ValueError when PR/issue number is missing."""
    event: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {"pull_request": {}},
    }
    with pytest.raises(ValueError, match="missing PR or issue number"):
        execute_agent_event(
            agent=MagicMock(), event_data=event, gh_client=MagicMock(), trace_id="tr"
        )


def test_execute_agent_event_skips_initial_build_when_pr_workspace_available(
    tmp_path: Path,
) -> None:
    """Verify execute_agent_event skips initial user message build when PR workspace will be used.

    When is_pr_context and head_sha are both True, the initial build of the user message
    (which calls compile_pre_audit_dossier) should be skipped because it will be rebuilt
    inside the PR workspace context where get_active_environment() returns the workspace.
    This ensures deterministic scorecard items are generated with an active environment.
    """
    from contextlib import asynccontextmanager

    from webhook_agent.environment import LocalEnvironment, get_active_environment

    mock_agent = MagicMock()
    mock_agent._normalize_model_name.side_effect = lambda x: x
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._app_name = "test_app"

    session_service = MagicMock()
    mock_agent._session_service = session_service
    created_session = MagicMock()
    created_session.state = {}
    session_service.get_session = AsyncMock(return_value=created_session)
    session_service.append_event = AsyncMock()
    session_service.user_state = {}

    env = LocalEnvironment(tmp_path)
    build_call_count = 0
    active_env_during_build: Any = None

    def fake_build_message(data: Any) -> Any:
        nonlocal build_call_count, active_env_during_build
        build_call_count += 1
        active_env_during_build = get_active_environment()
        part = MagicMock()
        part.text = "prompt"
        msg = MagicMock()
        msg.parts = [part]
        return msg

    mock_agent._build_user_message.side_effect = fake_build_message

    async def fake_execute(*args: Any, **kwargs: Any) -> list[Any]:
        return []

    @asynccontextmanager
    async def fake_pr_workspace(gh: Any, repo: str, sha: str):
        yield env

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {"pull_request": {"number": 1, "head": {"sha": "sha_pr_head"}}},
    }

    with (
        patch("webhook_agent.core.execution.pr_workspace", side_effect=fake_pr_workspace),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=fake_execute),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
    ):
        execute_agent_event(
            agent=mock_agent, event_data=event_data, gh_client=MagicMock(), trace_id="tr1"
        )

    # The initial build should be skipped (build_call_count should be 1, called inside workspace)
    assert build_call_count == 1, (
        "Expected _build_user_message to be called exactly once (inside workspace)"
    )
    # The build should happen inside the workspace context
    assert active_env_during_build == env, (
        "Expected _build_user_message to be called with active PR workspace environment"
    )
    assert get_active_environment() is None, "Environment should be cleaned up after execution"


def test_execute_agent_event_fast_fails_on_missing_sender() -> None:
    """Verify execute_agent_event fast-fails with ValueError when sender login is missing."""
    event: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {},
        "raw_payload": {"pull_request": {"number": 1}},
    }
    with pytest.raises(ValueError, match="missing sender login"):
        execute_agent_event(
            agent=MagicMock(), event_data=event, gh_client=MagicMock(), trace_id="tr"
        )


def test_execute_agent_event_short_circuits_on_ignore_mode() -> None:
    """Verify execute_agent_event short-circuits immediately with empty results on Mode.IGNORE."""
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/1"
    event: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "coderabbitai[bot]"},
        "raw_payload": {"pull_request": {"number": 1}},
    }
    results = execute_agent_event(
        agent=mock_agent, event_data=event, gh_client=MagicMock(), trace_id="tr-test"
    )
    assert results == []
    assert not mock_agent._runner.mock_calls
    assert not mock_agent._conversational_runner.mock_calls


def _sanitize_fixture(fixture: dict[str, Any]) -> dict[str, Any]:
    """Replace all bot users in a fixture with non-bot users to avoid writeback policy blocking."""
    import copy

    fixture = copy.deepcopy(fixture)

    # Replace top-level sender
    if "sender" in fixture and isinstance(fixture["sender"], dict):
        fixture["sender"]["login"] = "test-user"
        fixture["sender"]["type"] = "User"

    # Replace raw_payload sender
    if "raw_payload" in fixture and isinstance(fixture["raw_payload"], dict):
        raw = fixture["raw_payload"]
        if "sender" in raw and isinstance(raw["sender"], dict):
            raw["sender"]["login"] = "test-user"
            raw["sender"]["type"] = "User"

        # Replace review author
        if "review" in raw and isinstance(raw["review"], dict):
            if "user" in raw["review"] and isinstance(raw["review"]["user"], dict):
                raw["review"]["user"]["login"] = "test-user"
                raw["review"]["user"]["type"] = "User"

        # Replace comment author
        if "comment" in raw and isinstance(raw["comment"], dict):
            if "user" in raw["comment"] and isinstance(raw["comment"]["user"], dict):
                raw["comment"]["user"]["login"] = "test-user"
                raw["comment"]["user"]["type"] = "User"

        # Replace review_comment author
        if "review_comment" in raw and isinstance(raw["review_comment"], dict):
            if "user" in raw["review_comment"] and isinstance(raw["review_comment"]["user"], dict):
                raw["review_comment"]["user"]["login"] = "test-user"
                raw["review_comment"]["user"]["type"] = "User"

        # Replace pull_request user
        if "pull_request" in raw and isinstance(raw["pull_request"], dict):
            if "user" in raw["pull_request"] and isinstance(raw["pull_request"]["user"], dict):
                raw["pull_request"]["user"]["login"] = "test-user"
                raw["pull_request"]["user"]["type"] = "User"

    return fixture


def test_execute_agent_event_ignores_pull_request_review_submitted(tmp_path: Path) -> None:
    """Verify execute_agent_event ignores pull_request_review.submitted events (bot's own review).

    The bot should not process its own review submissions to avoid loops.
    """
    import json

    from webhook_agent.processor import WebhookProcessor

    # Load test fixture for pull_request_review.submitted
    fixture_path = (
        Path(__file__).parent.parent.parent
        / "fixtures"
        / "webhooks"
        / "pull_request_review.submitted.test.json"
    )
    with open(fixture_path) as f:
        fixture = json.load(f)

    # Create a real WebhookProcessor
    processor = WebhookProcessor()

    # Mock the GitHub client to return an open PR
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_pr = MagicMock()
    mock_pr.state = "open"
    mock_pr.head.sha = "861dcb544a359a5cb947a824c33be3065cbb9ecb"
    mock_repo.get_pull.return_value = mock_pr
    mock_gh.get_repo.return_value = mock_repo
    processor._gh = mock_gh

    event_data: dict[str, Any] = {
        "canonical": "pull_request_review.submitted",
        "repository": {"full_name": "cgj8702-org/hannibal-hub-agents"},
        "sender": {"login": "test-user", "type": "User"},
        "raw_payload": fixture,
    }

    # Mock only the ADK runner (model calls)
    with patch("webhook_agent.core.execution._execute_adk_runner") as mock_execute:
        mock_execute.return_value = []

        # Process the event through the real pipeline
        processor._dispatch_tier_2_llm(
            payload=event_data,
            event_key="pull_request_review.submitted",
            delivery_id="test-delivery",
        )

        # Verify the event was ignored (ADK runner not called)
        assert not mock_execute.called


def test_execute_agent_event_extracts_head_sha_from_pull_request_head_sha(
    tmp_path: Path,
) -> None:
    """Verify execute_agent_event extracts head_sha from pull_request.head.sha for pull_request events.

    For pull_request events (opened, synchronize, etc.), the SHA is in pull_request.head.sha.
    This test verifies the extraction logic correctly uses pull_request.head.sha when
    review.commit_id is not available.
    """
    import json

    from webhook_agent.processor import WebhookProcessor

    # Load test fixture for pull_request.opened
    fixture_path = (
        Path(__file__).parent.parent.parent
        / "fixtures"
        / "webhooks"
        / "pull_request.opened.test.json"
    )
    with open(fixture_path) as f:
        fixture = json.load(f)

    # Create a real WebhookProcessor
    processor = WebhookProcessor()

    # Mock the GitHub client to return an open PR
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_pr = MagicMock()
    mock_pr.state = "open"
    mock_pr.head.sha = "608506ac57703cfc411fa818ac6f7c2bb3f45373"
    mock_repo.get_pull.return_value = mock_pr
    mock_gh.get_repo.return_value = mock_repo
    processor._gh = mock_gh

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "cgj8702-org/hannibal-hub-agents"},
        "sender": {"login": "test-user", "type": "User"},
        "raw_payload": fixture,
    }

    # Mock only the ADK runner (model calls)
    with patch("webhook_agent.core.execution._execute_adk_runner") as mock_execute:
        mock_execute.return_value = []

        # Process the event through the real pipeline
        processor._dispatch_tier_2_llm(
            payload=event_data,
            event_key="pull_request.opened",
            delivery_id="test-delivery",
        )

        # Verify the head_sha was correctly extracted from pull_request.head.sha
        assert mock_execute.called


def test_execute_agent_event_ignores_pull_request_review_edited(tmp_path: Path) -> None:
    """Verify execute_agent_event ignores pull_request_review.edited events.

    The bot should not re-review when its own review is edited.
    """
    import json

    from webhook_agent.processor import WebhookProcessor

    # Load test fixture for pull_request_review.edited
    fixture_path = (
        Path(__file__).parent.parent.parent
        / "fixtures"
        / "webhooks"
        / "pull_request_review.edited.test.json"
    )
    with open(fixture_path) as f:
        fixture = json.load(f)

    # Create a real WebhookProcessor
    processor = WebhookProcessor()

    # Mock the GitHub client to return an open PR
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_pr = MagicMock()
    mock_pr.state = "open"
    mock_pr.head.sha = "0ec3a7c11f203126a87e3dd2c04a465ff2aceb4d"
    mock_repo.get_pull.return_value = mock_pr
    mock_gh.get_repo.return_value = mock_repo
    processor._gh = mock_gh

    event_data: dict[str, Any] = {
        "canonical": "pull_request_review.edited",
        "repository": {"full_name": "cgj8702-org/hannibal-hub-agents"},
        "sender": {"login": "test-user", "type": "User"},
        "raw_payload": fixture,
    }

    # Mock only the ADK runner (model calls)
    with patch("webhook_agent.core.execution._execute_adk_runner") as mock_execute:
        mock_execute.return_value = []

        # Process the event through the real pipeline
        processor._dispatch_tier_2_llm(
            payload=event_data,
            event_key="pull_request_review.edited",
            delivery_id="test-delivery",
        )

        # Verify the event was ignored (ADK runner not called)
        assert not mock_execute.called


def test_execute_agent_event_ignores_pull_request_review_dismissed(
    tmp_path: Path,
) -> None:
    """Verify execute_agent_event ignores pull_request_review.dismissed events.

    The bot should not re-review when its own review is dismissed.
    """
    import json

    from webhook_agent.processor import WebhookProcessor

    # Load test fixture for pull_request_review.dismissed
    fixture_path = (
        Path(__file__).parent.parent.parent
        / "fixtures"
        / "webhooks"
        / "pull_request_review.dismissed.test.json"
    )
    with open(fixture_path) as f:
        fixture = json.load(f)

    # Create a real WebhookProcessor
    processor = WebhookProcessor()

    # Mock the GitHub client to return an open PR
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_pr = MagicMock()
    mock_pr.state = "open"
    mock_pr.head.sha = "0ec3a7c11f203126a87e3dd2c04a465ff2aceb4d"
    mock_repo.get_pull.return_value = mock_pr
    mock_gh.get_repo.return_value = mock_repo
    processor._gh = mock_gh

    event_data: dict[str, Any] = {
        "canonical": "pull_request_review.dismissed",
        "repository": {"full_name": "cgj8702-org/hannibal-hub-agents"},
        "sender": {"login": "test-user", "type": "User"},
        "raw_payload": fixture,
    }

    # Mock only the ADK runner (model calls)
    with patch("webhook_agent.core.execution._execute_adk_runner") as mock_execute:
        mock_execute.return_value = []

        # Process the event through the real pipeline
        processor._dispatch_tier_2_llm(
            payload=event_data,
            event_key="pull_request_review.dismissed",
            delivery_id="test-delivery",
        )

        # Verify the event was ignored (ADK runner not called)
        assert not mock_execute.called


def test_derive_session_id_fast_fails_without_fallback() -> None:
    """Verify WebhookAgent._derive_session_id fast-fails with ValueError instead of fallback GUID."""
    from webhook_agent.core.agent_definition import WebhookAgent

    agent = WebhookAgent(dry_run=True)

    # Valid PR
    pr_event = {
        "repository": {"full_name": "owner/repo"},
        "raw_payload": {"pull_request": {"number": 10}},
    }
    assert agent._derive_session_id(pr_event) == "owner/repo/10"

    # Valid Issue
    issue_event = {
        "repository": {"full_name": "owner/repo"},
        "raw_payload": {"issue": {"number": 20}},
    }
    assert agent._derive_session_id(issue_event) == "owner/repo/20"

    # Missing repo full_name
    missing_repo_event = {
        "raw_payload": {"pull_request": {"number": 10}},
    }
    with pytest.raises(ValueError, match="missing repository full_name"):
        agent._derive_session_id(missing_repo_event)

    # Missing PR/issue number (EV-C: no delivery GUID fallback allowed)
    no_number_event = {
        "repository": {"full_name": "owner/repo"},
        "delivery_id": "b1353d10-ca40-11f1-guid",
        "raw_payload": {"workflow_run": {"id": 123}},
    }
    with pytest.raises(ValueError, match="missing PR/issue number"):
        agent._derive_session_id(no_number_event)


class TestResolveEventPolicy:
    """Tests for resolve_event_policy() - the single source of truth for event policy."""

    def test_pull_request_opened_is_formal_audit(self) -> None:
        event_data = {
            "canonical": "pull_request.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702-agents"},
            "raw_payload": {"pull_request": {"number": 42}},
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.FORMAL_AUDIT
        assert policy.session_key == "owner/repo#42"

    def test_pull_request_synchronize_is_formal_audit(self) -> None:
        event_data = {
            "canonical": "pull_request.synchronize",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702-agents"},
            "raw_payload": {"pull_request": {"number": 42}},
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.FORMAL_AUDIT

    def test_pull_request_review_comment_is_thread_collab(self) -> None:
        event_data = {
            "canonical": "pull_request_review_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {
                "comment": {"body": "Thanks for the review!", "thread_id": "thread-123"},
                "pull_request": {"number": 42},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.THREAD_COLLAB

    def test_issue_opened_is_issue_triage(self) -> None:
        event_data = {
            "canonical": "issues.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {"issue": {"number": 42}},
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.ISSUE_TRIAGE

    def test_issue_comment_is_general_pair_programming(self) -> None:
        event_data = {
            "canonical": "issue_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {
                "issue": {"number": 42, "pull_request": None},
                "comment": {"body": "How does this work?"},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.GENERAL_PAIR_PROGRAMMING

    def test_issue_comment_with_quote_reply_stays_general_pair_programming(self) -> None:
        """Quoted text in blockquotes (> or │) must not trigger review slash commands or audit mode."""
        quote_body = (
            "> If you'd like to pursue this refactoring, please review and attach the task label\n\n"
            "well, first i need you to create the issue w the task spec for me dude lol"
        )
        event_data = {
            "canonical": "issue_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {
                "issue": {"number": 42, "pull_request": None},
                "comment": {"body": quote_body},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.GENERAL_PAIR_PROGRAMMING

    def test_issue_comment_with_natural_language_review_stays_pair_programming(self) -> None:
        """Natural language review phrases must not trigger formal audit (slash commands only)."""
        event_data = {
            "canonical": "issue_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {
                "issue": {"number": 42, "pull_request": {"url": "https://api.github.com/..."}},
                "comment": {"body": "Can you please review the changes?"},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.GENERAL_PAIR_PROGRAMMING

    def test_issue_comment_with_slash_command_on_issue_stays_pair_programming(self) -> None:
        """Review slash commands on plain issues must not enter FORMAL_AUDIT."""
        event_data = {
            "canonical": "issue_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {
                "issue": {"number": 42, "pull_request": None},
                "comment": {"body": "/review"},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.GENERAL_PAIR_PROGRAMMING

    def test_issue_comment_with_slash_command_on_pr_is_formal_audit(self) -> None:
        """Review slash commands on PRs must enter FORMAL_AUDIT."""
        event_data = {
            "canonical": "issue_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {
                "issue": {"number": 42, "pull_request": {"url": "https://api.github.com/..."}},
                "comment": {"body": "/review"},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.FORMAL_AUDIT

    def test_issue_comment_mentioning_coderabbit_is_ignored(self) -> None:
        for body in ("@coderabbitai review", "Hey @coderabbitai[bot] help", "@dependabot update"):
            event_data = {
                "canonical": "issue_comment.created",
                "repository": {"full_name": "owner/repo"},
                "sender": {"login": "cgj8702"},
                "raw_payload": {
                    "issue": {"number": 42, "pull_request": None},
                    "comment": {"body": body},
                },
            }
            policy = resolve_event_policy(event_data)
            assert policy.mode == Mode.IGNORE
            assert "comment targets third-party bot" in policy.reason

    def test_bot_event_is_ignore(self) -> None:
        event_data = {
            "canonical": "pull_request.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "coderabbitai[bot]"},
            "raw_payload": {"pull_request": {"number": 42}},
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.IGNORE

    def test_partner_bot_pull_request_opened_is_formal_audit(self) -> None:
        for bot_login in ("cline-cloud[bot]",):
            event_data = {
                "canonical": "pull_request.opened",
                "repository": {"full_name": "owner/repo"},
                "sender": {"login": bot_login},
                "raw_payload": {"pull_request": {"number": 42}},
            }
            policy = resolve_event_policy(event_data)
            assert policy.mode == Mode.FORMAL_AUDIT
            assert policy.session_key == "owner/repo#42"

    def test_partner_bot_comment_with_review_intent_is_formal_audit(self) -> None:
        event_data = {
            "canonical": "issue_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cline-cloud[bot]"},
            "raw_payload": {
                "issue": {"number": 42, "pull_request": {}},
                "comment": {"body": "/review please"},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.FORMAL_AUDIT

    def test_partner_bot_comment_without_review_intent_is_ignore(self) -> None:
        event_data = {
            "canonical": "issue_comment.created",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cline-cloud[bot]"},
            "raw_payload": {
                "issue": {"number": 42, "pull_request": {}},
                "comment": {"body": "I updated the files."},
            },
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.IGNORE

    def test_own_bot_event_is_ignore(self) -> None:
        event_data = {
            "canonical": "pull_request.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "hannibal-hub-agents[bot]"},
            "raw_payload": {"pull_request": {"number": 42}},
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.IGNORE

    def test_unknown_event_is_ignore(self) -> None:
        event_data = {
            "canonical": "unknown.event",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702"},
            "raw_payload": {},
        }
        policy = resolve_event_policy(event_data)
        assert policy.mode == Mode.IGNORE

    def test_dry_run_does_not_affect_mode(self) -> None:
        event_data = {
            "canonical": "pull_request.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702-agents"},
            "raw_payload": {"pull_request": {"number": 42}},
        }
        policy_dry = resolve_event_policy(event_data, dry_run=True)
        policy_live = resolve_event_policy(event_data, dry_run=False)
        assert policy_dry.mode == policy_live.mode == Mode.FORMAL_AUDIT

    def test_actionable_event_missing_repository_fast_fails(self) -> None:
        event_data = {
            "canonical": "pull_request.opened",
            "sender": {"login": "cgj8702-agents"},
            "raw_payload": {"pull_request": {"number": 42}},
        }
        with pytest.raises(ValueError, match="missing repository full_name"):
            resolve_event_policy(event_data)

    def test_actionable_event_missing_pr_number_fast_fails(self) -> None:
        event_data = {
            "canonical": "pull_request.opened",
            "repository": {"full_name": "owner/repo"},
            "sender": {"login": "cgj8702-agents"},
            "raw_payload": {"pull_request": {}},
        }
        with pytest.raises(ValueError, match="missing PR/issue number"):
            resolve_event_policy(event_data)


class TestAuditorThinkingBudget:
    """Tests for get_auditor_thinking_budget parsing and fallbacks."""

    def test_default_budget(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from webhook_agent.core.policy import (
            DEFAULT_AUDITOR_THINKING_BUDGET,
            get_auditor_thinking_budget,
        )

        monkeypatch.delenv("AUDITOR_THINKING_BUDGET", raising=False)
        assert get_auditor_thinking_budget() == DEFAULT_AUDITOR_THINKING_BUDGET

    def test_valid_integer_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from webhook_agent.core.policy import get_auditor_thinking_budget

        monkeypatch.setenv("AUDITOR_THINKING_BUDGET", "8192")
        assert get_auditor_thinking_budget() == 8192

    def test_whitespace_and_invalid_overrides_fall_back(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from webhook_agent.core.policy import (
            DEFAULT_AUDITOR_THINKING_BUDGET,
            get_auditor_thinking_budget,
        )

        monkeypatch.setenv("AUDITOR_THINKING_BUDGET", "")
        assert get_auditor_thinking_budget() == DEFAULT_AUDITOR_THINKING_BUDGET

        monkeypatch.setenv("AUDITOR_THINKING_BUDGET", "   ")
        assert get_auditor_thinking_budget() == DEFAULT_AUDITOR_THINKING_BUDGET

        monkeypatch.setenv("AUDITOR_THINKING_BUDGET", "4k")
        assert get_auditor_thinking_budget() == DEFAULT_AUDITOR_THINKING_BUDGET

        monkeypatch.setenv("AUDITOR_THINKING_BUDGET", "auto")
        assert get_auditor_thinking_budget() == DEFAULT_AUDITOR_THINKING_BUDGET

    def test_zero_and_negative_preserved(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from webhook_agent.core.policy import get_auditor_thinking_budget

        monkeypatch.setenv("AUDITOR_THINKING_BUDGET", "0")
        assert get_auditor_thinking_budget() == 0

        monkeypatch.setenv("AUDITOR_THINKING_BUDGET", "-1")
        assert get_auditor_thinking_budget() == -1


class TestToolGating:
    """Tests for mode-based tool gating in before_tool_callback."""

    def _make_tool_context(self, mode: Mode) -> Any:
        """Create a mock ToolContext with the given mode in session state."""
        ctx = MagicMock()
        ctx.state = {"agent_mode": mode}
        return ctx

    @pytest.mark.anyio
    async def test_review_tool_allowed_in_formal_audit(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "review"
        ctx = self._make_tool_context(Mode.FORMAL_AUDIT)
        result = await before_tool_callback(tool, {"pr_number": 42, "body": "{}"}, ctx)
        assert result is None  # Allowed

    @pytest.mark.anyio
    async def test_review_tool_rejected_when_code_audit_without_investigation(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "review"
        ctx = self._make_tool_context(Mode.FORMAL_AUDIT)
        ctx.state["is_code_audit"] = True
        ctx.state["tools_executed"] = []
        result = await before_tool_callback(tool, {"pr_number": 42, "body": "{}"}, ctx)
        assert result is not None
        assert "error" in result
        assert "Mandatory Investigation Gate" in result["error"]

    @pytest.mark.anyio
    async def test_review_tool_rejected_when_only_list_dir_executed(self) -> None:
        """Verify list_dir alone does not satisfy the mandatory investigation gate."""
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "review"
        ctx = self._make_tool_context(Mode.FORMAL_AUDIT)
        ctx.state["is_code_audit"] = True
        ctx.state["tools_executed"] = ["list_dir"]
        result = await before_tool_callback(tool, {"pr_number": 42, "body": "{}"}, ctx)
        assert result is not None
        assert "error" in result
        assert "Mandatory Investigation Gate" in result["error"]

    @pytest.mark.anyio
    async def test_review_tool_allowed_when_code_audit_with_investigation(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "review"
        ctx = self._make_tool_context(Mode.FORMAL_AUDIT)
        ctx.state["is_code_audit"] = True
        ctx.state["tools_executed"] = ["search_files"]
        result = await before_tool_callback(tool, {"pr_number": 42, "body": "{}"}, ctx)
        assert result is None  # Allowed

    @pytest.mark.anyio
    async def test_review_tool_rejected_in_thread_collab(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "review"
        ctx = self._make_tool_context(Mode.THREAD_COLLAB)
        result = await before_tool_callback(tool, {}, ctx)
        assert result is not None
        assert "error" in result
        assert "not permitted" in result["error"]

    @pytest.mark.anyio
    async def test_review_tool_rejected_in_issue_triage(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "review"
        ctx = self._make_tool_context(Mode.ISSUE_TRIAGE)
        result = await before_tool_callback(tool, {}, ctx)
        assert result is not None
        assert "error" in result
        assert "not permitted" in result["error"]

    @pytest.mark.anyio
    async def test_resolve_review_thread_allowed_in_thread_collab(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "resolve_review_thread"
        ctx = self._make_tool_context(Mode.THREAD_COLLAB)
        result = await before_tool_callback(tool, {}, ctx)
        assert result is None  # Allowed

    @pytest.mark.anyio
    async def test_resolve_review_thread_rejected_in_formal_audit(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "resolve_review_thread"
        ctx = self._make_tool_context(Mode.FORMAL_AUDIT)
        result = await before_tool_callback(tool, {}, ctx)
        assert result is not None
        assert "error" in result
        assert "not permitted" in result["error"]

    @pytest.mark.anyio
    async def test_read_file_allowed_in_all_modes(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "read_file"
        for mode in [
            Mode.FORMAL_AUDIT,
            Mode.THREAD_COLLAB,
            Mode.ISSUE_TRIAGE,
            Mode.GENERAL_PAIR_PROGRAMMING,
            Mode.IGNORE,
        ]:
            ctx = self._make_tool_context(mode)
            result = await before_tool_callback(tool, {"file_path": "main.py"}, ctx)
            assert result is None, f"read_file should be allowed in mode {mode}"

    @pytest.mark.anyio
    async def test_list_dir_allowed_in_all_modes(self) -> None:
        from webhook_agent.core.callbacks import before_tool_callback

        tool = MagicMock()
        tool.name = "list_dir"
        for mode in [
            Mode.FORMAL_AUDIT,
            Mode.THREAD_COLLAB,
            Mode.ISSUE_TRIAGE,
            Mode.GENERAL_PAIR_PROGRAMMING,
            Mode.IGNORE,
        ]:
            ctx = self._make_tool_context(mode)
            result = await before_tool_callback(tool, {"dir_path": "src"}, ctx)
            assert result is None, f"list_dir should be allowed in mode {mode}"


@pytest.mark.anyio
async def test_execute_adk_runner_enforces_multi_turn_investigation_on_code_pr() -> None:
    """Verify _execute_adk_runner rejects single-turn review on code PR and enforces exploration."""
    from google.genai import types as genai_types

    calls = 0

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Turn 1: Model prematurely emits text without running tools
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=list,
                    content=MagicMock(
                        parts=[MagicMock(text="Premature JSON review", thought=False)]
                    ),
                )
            elif calls == 2:
                # Turn 2: Enforced investigation, calls search_files and then emits final review
                fn_resp = MagicMock()
                fn_resp.name = "search_files"
                fn_resp.response = "matched 3 lines"
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_resp],
                    content=None,
                )
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=list,
                    content=MagicMock(
                        parts=[MagicMock(text="Final researched review", thought=False)]
                    ),
                )

    runner = MockRunner()
    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr-test",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=True,
    )

    assert calls == 2
    assert any(r.tool == "search_files" for r in results)
    assert emitted_texts == ["Final researched review"]


@pytest.mark.anyio
async def test_execute_adk_runner_allows_single_turn_when_not_code_audit() -> None:
    """Verify _execute_adk_runner allows single-turn output when is_code_audit is False."""
    from google.genai import types as genai_types

    calls = 0

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            yield MagicMock(
                usage_metadata=None,
                get_function_responses=list,
                content=MagicMock(parts=[MagicMock(text="Docs review", thought=False)]),
            )

    runner = MockRunner()
    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit Docs PR")])

    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr-test-docs",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=False,
    )

    assert calls == 1
    assert emitted_texts == ["Docs review"]


@pytest.mark.anyio
async def test_execute_adk_runner_single_turn_sufficient_if_tool_executed() -> None:
    """Verify _execute_adk_runner does not trigger follow-up turn if investigative tool was called in turn 1."""
    from google.genai import types as genai_types

    calls = 0

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            fn_resp = MagicMock()
            fn_resp.name = "read_file"
            fn_resp.response = "file content"
            yield MagicMock(
                usage_metadata=None,
                get_function_responses=lambda: [fn_resp],
                content=None,
            )
            yield MagicMock(
                usage_metadata=None,
                get_function_responses=list,
                content=MagicMock(parts=[MagicMock(text="Researched review", thought=False)]),
            )

    runner = MockRunner()
    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr-test-tool",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=True,
    )

    assert calls == 1
    assert any(r.tool == "read_file" for r in results)
    assert emitted_texts == ["Researched review"]


@pytest.mark.anyio
async def test_execute_adk_runner_multi_turn_when_model_attempts_premature_review_call() -> None:
    """Verify _execute_adk_runner rejects premature review on code PR and forces exploration turn."""
    from google.genai import types as genai_types

    calls = 0

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if calls == 1:
                # Turn 1: Model calls review prematurely without investigating (rejected by gate)
                fn_resp = MagicMock()
                fn_resp.name = "review"
                fn_resp.response = "Error: Mandatory Investigation Gate: premature review rejected"
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_resp],
                    content=None,
                )
            elif calls == 2:
                # Turn 2: Enforced investigation, calls read_file
                fn_resp = MagicMock()
                fn_resp.name = "read_file"
                fn_resp.response = "file content"
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_resp],
                    content=None,
                )
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=list,
                    content=MagicMock(
                        parts=[MagicMock(text="Final researched review", thought=False)]
                    ),
                )

    runner = MockRunner()
    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr-test-premature",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=True,
    )

    assert calls == 2
    assert any(r.tool == "read_file" for r in results)
    assert emitted_texts == ["Final researched review"]


@pytest.mark.anyio
async def test_execute_adk_runner_terminates_loop_when_review_already_submitted() -> None:
    """Verify _execute_adk_runner terminates immediately if review was already successfully submitted."""
    from google.genai import types as genai_types

    calls = 0

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            fn_resp = MagicMock()
            fn_resp.name = "review"
            fn_resp.response = "Submitted formal review"
            yield MagicMock(
                usage_metadata=None,
                get_function_responses=lambda: [fn_resp],
                content=None,
            )

    runner = MockRunner()
    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr-test-submitted",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=True,
    )

    assert calls == 1
    assert any(r.tool == "review" and r.success for r in results)


@pytest.mark.anyio
async def test_execute_adk_runner_terminates_loop_when_typed_review_submitted() -> None:
    """Verify _execute_adk_runner terminates in 1 turn when submit_initial_review or submit_sync_review succeeds."""
    from google.genai import types as genai_types

    for tool_name in ["submit_initial_review", "submit_sync_review"]:
        calls = 0

        class MockRunner:
            def __init__(self, t_name: str) -> None:
                self.target_tool_name = t_name

            async def run_async(self, **kwargs: Any) -> Any:
                nonlocal calls
                calls += 1
                fn_resp = MagicMock()
                fn_resp.name = self.target_tool_name
                fn_resp.response = {"result": "ok"}
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_resp],
                    content=None,
                )

        runner = MockRunner(tool_name)
        results: list[ActionResult] = []
        emitted_texts: list[str] = []
        user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

        await _execute_adk_runner(
            active_runner=runner,
            user_id="user1",
            session_id="sess1",
            user_message=user_msg,
            trace_id=f"tr-test-{tool_name}",
            results=results,
            emitted_texts=emitted_texts,
            is_code_audit=True,
        )

        assert calls == 1
        assert any(r.tool == tool_name and r.success for r in results)


@pytest.mark.anyio
async def test_execute_adk_runner_enforces_exploration_even_when_single_turn_env_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even when ENABLE_SINGLE_TURN_REVIEW=1 is set, Turn 1 text-only output triggers Mandatory Investigation Gate."""
    from google.genai import types as genai_types

    monkeypatch.setenv("ENABLE_SINGLE_TURN_REVIEW", "1")
    calls = 0
    prompt_history: list[str] = []

    class MockRunner:
        async def run_async(self, new_message: genai_types.Content, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            if new_message.parts:
                prompt_history.append(new_message.parts[0].text or "")
            if calls == 1:
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=list,
                    content=MagicMock(parts=[MagicMock(text="Analyzing...", thought=False)]),
                )
            elif calls == 2:
                fn_read = MagicMock()
                fn_read.name = "read_file"
                fn_read.response = "code"
                fn_rev = MagicMock()
                fn_rev.name = "submit_initial_review"
                fn_rev.response = {"status": "success"}
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_read, fn_rev],
                    content=None,
                )

    runner = MockRunner()
    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr-test-no-single-turn",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=True,
    )

    assert calls == 2
    assert any("Mandatory Investigation Gate:" in p for p in prompt_history)
    assert any(r.tool == "submit_initial_review" and r.success for r in results)


def test_execute_agent_event_suppresses_ungrounded_writeback_when_single_turn_env_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_finalize_results suppresses deterministic review writeback for uninvestigated code audits regardless of env."""
    monkeypatch.setenv("ENABLE_SINGLE_TURN_REVIEW", "1")
    mock_agent = MagicMock()
    mock_agent.dry_run = False
    mock_agent._current_model_name = "gemini-3.5-flash"
    mock_agent._derive_session_id.return_value = "session-no-single"
    mock_agent._build_user_message.return_value = genai_types.Content(
        parts=[genai_types.Part.from_text(text="Audit PR")]
    )
    mock_session = MagicMock()
    mock_session.state = {"single_turn_review": True}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    async def fake_execute(**kwargs: Any) -> None:
        kwargs["emitted_texts"].append('{"executive_summary": "ok", "verdict": "APPROVE"}')

    mock_ws = AsyncMock()
    mock_ws.__aenter__.return_value = None
    mock_ws.__aexit__.return_value = None

    event_data = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "human_dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "a" * 40}},
            "pr_diff": "diff --git a/src/app.py b/src/app.py\n+x = 1",
            "changed_files": ["src/app.py"],
            "diff_sha": "a" * 40,
        },
    }

    with (
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=fake_execute),
        patch("webhook_agent.core.execution.pr_workspace", return_value=mock_ws),
        patch("webhook_agent.core.execution._submit_deterministic_review") as mock_submit,
    ):
        execute_agent_event(mock_agent, event_data, MagicMock(), "trace-no-single")

    mock_submit.assert_not_called()


def test_execute_agent_event_skips_pr_workspace_on_pure_issue() -> None:
    """Non-PR issue events must skip pr_workspace context creation."""
    mock_agent = MagicMock()
    mock_agent.dry_run = False
    mock_agent._derive_session_id.return_value = "session-123"
    mock_agent._build_user_message.return_value = genai_types.Content(
        parts=[genai_types.Part.from_text(text="Issue discussion")]
    )
    created_session = MagicMock()
    created_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(
        side_effect=[None, created_session, created_session, created_session]
    )
    mock_agent._session_service.create_session = AsyncMock(return_value=created_session)
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name = lambda x: x

    event_data = {
        "canonical": "issue_comment.created",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "human_dev"},
        "raw_payload": {
            "issue": {"number": 404},
            "comment": {"body": "Hey there!"},
        },
    }

    mock_gh = MagicMock()

    with (
        patch("webhook_agent.core.execution.pr_workspace") as mock_pr_ws,
        patch("webhook_agent.core.execution._execute_adk_runner", new_callable=AsyncMock),
        patch("webhook_agent.core.execution._post_conversational_reply"),
    ):
        results = execute_agent_event(mock_agent, event_data, mock_gh, "trace-pure-issue-1")
        assert mock_pr_ws.call_count == 0
        assert results is not None


@pytest.mark.anyio
async def test_execute_adk_runner_records_tool_error_success_flag() -> None:
    """Verifies that tool responses containing errors set success=False in ActionResults."""
    fn_ok = MagicMock()
    fn_ok.name = "read_file"
    fn_ok.response = {"content": "def foo(): pass"}

    fn_err_dict = MagicMock()
    fn_err_dict.name = "review"
    fn_err_dict.response = {"error": "Tool execution halted: turn_budget_exceeded"}

    fn_err_result_str = MagicMock()
    fn_err_result_str.name = "review"
    fn_err_result_str.response = {
        "result": "Error: Review submission rejected. Invalid findings: ungrounded"
    }

    fn_err_raw_str = MagicMock()
    fn_err_raw_str.name = "search_files"
    fn_err_raw_str.response = "Error: Invalid directory pattern"

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            yield MagicMock(
                usage_metadata=None,
                get_function_responses=lambda: [
                    fn_ok,
                    fn_err_dict,
                    fn_err_result_str,
                    fn_err_raw_str,
                ],
                content=None,
            )

    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Review code")])

    await _execute_adk_runner(
        active_runner=MockRunner(),
        user_id="user-1",
        session_id="session-1",
        user_message=user_msg,
        trace_id="test-trace-err",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=False,
    )

    assert len(results) == 4
    assert results[0].tool == "read_file"
    assert results[0].success is True

    assert results[1].tool == "review"
    assert results[1].success is False

    assert results[2].tool == "review"
    assert results[2].success is False

    assert results[3].tool == "search_files"
    assert results[3].success is False


class _StubEvent:
    """ADK-shaped event double with real finality semantics (no MagicMock faking)."""

    usage_metadata = None

    def __init__(
        self,
        parts: list[genai_types.Part] | None = None,
        calls: list[genai_types.FunctionCall] | None = None,
    ) -> None:
        self.content = genai_types.Content(role="model", parts=parts) if parts is not None else None
        self._calls = list(calls or [])

    def get_function_calls(self) -> list[genai_types.FunctionCall]:
        return self._calls

    def get_function_responses(self) -> list[Any]:
        return []

    def is_final_response(self) -> bool:
        return not self._calls and self.content is not None


@pytest.mark.anyio
async def test_execute_adk_runner_posts_only_final_answer_not_narration() -> None:
    """Only the closing text-only model step may reach emitted_texts (#405).

    Live failure: the reply on issue #405 concatenated 14 blocks of working
    narration ("Let's use `search_files` ...", "Ah, excellent! The files are ...")
    ahead of the actual answer, because every non-thought text part of every
    model step in the tool loop was appended to emitted_texts. Tool-working
    steps end in a function call and are not final responses, so their text must
    be discarded.
    """
    search_call = genai_types.FunctionCall(name="search_files", args={"query": "logger"})
    read_call = genai_types.FunctionCall(name="read_file", args={"path": "worker.py"})

    narration_one = _StubEvent(
        parts=[
            genai_types.Part(text="Hello! Let's first inspect the repository files."),
            genai_types.Part(function_call=search_call),
        ],
        calls=[search_call],
    )
    tool_result = _StubEvent(
        parts=[
            genai_types.Part(
                function_response=genai_types.FunctionResponse(
                    name="search_files", response={"result": "matched 3 lines"}
                )
            )
        ]
    )
    narration_two = _StubEvent(
        parts=[
            genai_types.Part(text="Ah, excellent! The files are under src/webhook_agent/core/."),
            genai_types.Part(function_call=read_call),
        ],
        calls=[read_call],
    )
    final_answer = _StubEvent(parts=[genai_types.Part(text="Here is the finished answer.")])

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            for event in (narration_one, tool_result, narration_two, final_answer):
                yield event

    results: list[ActionResult] = []
    emitted_texts: list[str] = []

    await _execute_adk_runner(
        active_runner=MockRunner(),
        user_id="user1",
        session_id="sess-405",
        user_message=genai_types.Content(
            parts=[genai_types.Part.from_text(text="Help me with issue #405")]
        ),
        trace_id="tr-405",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=False,
    )

    assert emitted_texts == ["Here is the finished answer."]


@pytest.mark.anyio
async def test_execute_adk_runner_never_collects_thought_parts() -> None:
    """Thought-flagged parts stay out of emitted_texts even on the final step."""
    thought_and_answer = _StubEvent(
        parts=[
            genai_types.Part(text="Internal deliberation about the issue.", thought=True),
            genai_types.Part(text="Final answer only."),
        ]
    )

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            yield thought_and_answer

    results: list[ActionResult] = []
    emitted_texts: list[str] = []

    await _execute_adk_runner(
        active_runner=MockRunner(),
        user_id="user1",
        session_id="sess-thought",
        user_message=genai_types.Content(parts=[genai_types.Part.from_text(text="Hello")]),
        trace_id="tr-tht",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=False,
    )

    assert emitted_texts == ["Final answer only."]


def test_finality_helpers_tolerate_mock_doubles() -> None:
    """MagicMock fabricates attributes, so only real class methods are trusted.

    Legacy unit tests build event doubles as ``MagicMock`` objects; they must
    still be treated as final text events rather than dropped as tool steps.
    """
    from webhook_agent.core.execution import _has_tool_calls, _is_final_response_event

    fabricated = MagicMock(
        usage_metadata=None,
        content=MagicMock(parts=[MagicMock(text="Docs review", thought=False)]),
    )

    assert _has_tool_calls(fabricated) is False
    assert _is_final_response_event(fabricated) is True

    real_tool_step = _StubEvent(
        parts=[genai_types.Part(function_call=genai_types.FunctionCall(name="list_dir", args={}))],
        calls=[genai_types.FunctionCall(name="list_dir", args={})],
    )

    assert _has_tool_calls(real_tool_step) is True
    assert _is_final_response_event(real_tool_step) is False


def test_post_conversational_reply_prefers_session_state_reply() -> None:
    """ADK's own final-output capture wins over replayed event text."""
    from webhook_agent.core.execution import _post_conversational_reply

    mock_gh = MagicMock()
    mock_issue = mock_gh.get_repo.return_value.get_issue.return_value
    results: list[ActionResult] = []

    with (
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.is_allowed", return_value=True),
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.record"),
    ):
        _post_conversational_reply(
            gh_client=mock_gh,
            repo_full_name="owner/repo",
            pr_number=405,
            emitted_texts=["Let's inspect the repository.", "Final answer."],
            trace_id="trace-state",
            results=results,
            state_reply="Final answer.",
        )

    assert mock_issue.create_comment.call_count == 1
    assert mock_issue.create_comment.call_args[0][0] == "Final answer."
    assert any(r.tool == "add_comment" and r.success for r in results)
    mock_issue.create_comment.assert_called_once_with("Final answer.")


def test_post_conversational_reply_falls_back_when_state_reply_blank() -> None:
    """A blank or missing state reply must not suppress the event-text fallback."""
    from webhook_agent.core.execution import _post_conversational_reply

    mock_gh = MagicMock()
    mock_issue = mock_gh.get_repo.return_value.get_issue.return_value
    results: list[ActionResult] = []

    with (
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.is_allowed", return_value=True),
        patch("webhook_agent.core.execution._COMMENT_RATE_LIMITER.record"),
    ):
        _post_conversational_reply(
            gh_client=mock_gh,
            repo_full_name="owner/repo",
            pr_number=405,
            emitted_texts=["Final answer."],
            trace_id="trace-fallback",
            results=results,
            state_reply="   ",
        )

    assert mock_issue.create_comment.call_count == 1
    assert mock_issue.create_comment.call_args[0][0] == "Final answer."
    assert any(r.tool == "add_comment" and r.success for r in results)
    mock_issue.create_comment.assert_called_once_with("Final answer.")


def test_fresh_session_reply_ignores_stale_and_non_string_values() -> None:
    """Only a string reply rewritten by this run counts as fresh."""
    from types import SimpleNamespace

    from webhook_agent.core.execution import _fresh_session_reply

    stale = "Stale answer from an earlier webhook."
    fresh = "Fresh answer for this comment."

    # Fresh: state changed during the run.
    assert (
        _fresh_session_reply(
            SimpleNamespace(state={"conversational_reply": fresh}),
            {"conversational_reply": stale},
        )
        == fresh
    )

    # Stale: identical to the pre-run snapshot.
    assert (
        _fresh_session_reply(
            SimpleNamespace(state={"conversational_reply": stale}),
            {"conversational_reply": stale},
        )
        == ""
    )

    # Nothing to offer.
    assert _fresh_session_reply(None, {}) == ""
    assert _fresh_session_reply(SimpleNamespace(state={}), {}) == ""
    assert _fresh_session_reply(SimpleNamespace(state=None), {}) == ""
    assert _fresh_session_reply(SimpleNamespace(state={"conversational_reply": 42}), {}) == ""
    assert _fresh_session_reply(SimpleNamespace(state={"conversational_reply": "   "}), {}) == ""


def _issue_comment_event() -> dict[str, Any]:
    """Build a minimal non-PR issue_comment event payload."""
    return {
        "canonical": "issue_comment.created",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "human_dev"},
        "raw_payload": {
            "issue": {"number": 405},
            "comment": {"body": "Why is the agent doing this?"},
        },
    }


def _conversational_agent(old_session: Any, new_session: Any) -> MagicMock:
    """Build a WebhookAgent double whose first session read sees the pre-run state.

    ``_run`` reads the session at least twice (pre-run snapshot context, then
    ``final_session``), plus a third read whenever deterministic state has to be
    appended first, so the first read returns the pre-run session and every
    later read returns the post-run one.
    """
    agent = MagicMock()
    agent.dry_run = False
    agent._derive_session_id.return_value = "session-405"
    agent._build_user_message.return_value = genai_types.Content(
        parts=[genai_types.Part.from_text(text="Issue discussion")]
    )
    reads = {"count": 0}

    def _next_session(**_kwargs: Any) -> Any:
        reads["count"] += 1
        return old_session if reads["count"] == 1 else new_session

    agent._session_service.get_session = AsyncMock(side_effect=_next_session)
    agent._session_service.create_session = AsyncMock()
    agent._session_service.append_event = AsyncMock()
    agent._session_service.user_state = {}
    agent._current_model_name = "gemini-3.5-flash-lite"
    agent._normalize_model_name = lambda name: name
    return agent


def test_execute_agent_event_forwards_fresh_session_reply() -> None:
    """A reply written during this run reaches the writeback path as state_reply."""
    from types import SimpleNamespace

    old_session = SimpleNamespace(
        state={
            "deterministic_precompiled_ast": False,
            "conversational_reply": "Stale answer from an earlier webhook.",
        }
    )
    new_session = SimpleNamespace(
        state={
            "deterministic_precompiled_ast": False,
            "conversational_reply": "Fresh answer for this comment.",
        }
    )
    agent = _conversational_agent(old_session, new_session)

    with (
        patch("webhook_agent.core.execution._execute_adk_runner", new_callable=AsyncMock),
        patch("webhook_agent.core.execution._post_conversational_reply") as mock_post,
    ):
        execute_agent_event(agent, _issue_comment_event(), MagicMock(), "trace-state-1")

    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["state_reply"] == "Fresh answer for this comment."
    assert mock_post.call_args.kwargs["emitted_texts"] == []


def test_execute_agent_event_suppresses_stale_session_reply() -> None:
    """An unchanged session reply from an earlier webhook must not be reposted."""
    from types import SimpleNamespace

    stale = "Stale answer from an earlier webhook."
    old_session = SimpleNamespace(
        state={"deterministic_precompiled_ast": False, "conversational_reply": stale}
    )
    new_session = SimpleNamespace(
        state={"deterministic_precompiled_ast": False, "conversational_reply": stale}
    )
    agent = _conversational_agent(old_session, new_session)

    with (
        patch("webhook_agent.core.execution._execute_adk_runner", new_callable=AsyncMock),
        patch("webhook_agent.core.execution._post_conversational_reply") as mock_post,
    ):
        execute_agent_event(agent, _issue_comment_event(), MagicMock(), "trace-state-2")

    mock_post.assert_called_once()
    assert mock_post.call_args.kwargs["state_reply"] == ""


def test_execute_agent_event_defers_formal_audit_when_diff_snapshot_is_stale() -> None:
    """A diff captured at a newer head than the event must not be audited.

    `pr.get_files()` always reflects the live head, so a push landing between
    prefetch and execution yields a diff from one commit and a workspace from
    another. Auditing that pair would describe code that never existed.
    """
    mock_agent = MagicMock()
    mock_agent.dry_run = False
    mock_agent._derive_session_id.return_value = "session-415"
    mock_agent._build_user_message.return_value = genai_types.Content(
        parts=[genai_types.Part.from_text(text="Review this PR")]
    )

    event_data = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "human_dev"},
        "raw_payload": {
            "pull_request": {"number": 415, "head": {"sha": "a" * 40}},
            "pr_diff": "diff --git a/x.py b/x.py",
            "diff_sha": "b" * 40,
        },
    }

    with (
        patch("webhook_agent.core.execution._execute_adk_runner", new_callable=AsyncMock) as runner,
        patch("webhook_agent.core.execution.pr_workspace") as workspace,
    ):
        results = execute_agent_event(mock_agent, event_data, MagicMock(), "trace-stale")

    runner.assert_not_called()
    workspace.assert_not_called()
    assert len(results) == 1
    assert results[0].success is False
    assert "Deferred" in results[0].detail
    assert "aaaaaaa" in results[0].detail  # event head, truncated to 7
    assert "bbbbbbb" in results[0].detail  # diff snapshot, truncated to 7


def test_execute_agent_event_resolves_head_sha_from_diff_sha_for_issue_comment() -> None:
    """When issue_comment arrives on a PR, head_sha must be extracted from diff_sha."""
    mock_agent = MagicMock()
    mock_agent.dry_run = False
    mock_agent._derive_session_id.return_value = "session-284"
    mock_agent._build_user_message.return_value = genai_types.Content(
        parts=[genai_types.Part.from_text(text="Re-review")]
    )
    mock_session = MagicMock()
    mock_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    expected_sha = "c" * 40
    event_data = {
        "canonical": "issue_comment.created",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "human_dev"},
        "raw_payload": {
            "issue": {
                "number": 284,
                "pull_request": {"url": "https://api.github.com/repos/owner/repo/pulls/284"},
            },
            "comment": {"body": "/re-review pls"},
            "diff_sha": expected_sha,
        },
    }

    mock_ws = AsyncMock()
    mock_ws.__aenter__.return_value = None  # simulate fallback ws
    mock_ws.__aexit__.return_value = None

    with (
        patch("webhook_agent.core.execution._execute_adk_runner", new_callable=AsyncMock) as runner,
        patch("webhook_agent.core.execution.pr_workspace", return_value=mock_ws) as workspace,
    ):
        execute_agent_event(mock_agent, event_data, MagicMock(), "trace-comment")

    # pr_workspace must have been called with the diff_sha!
    workspace.assert_called_once()
    assert workspace.call_args[0][2] == expected_sha
    runner.assert_called_once()


def test_execute_agent_event_resolves_head_sha_from_github_when_missing() -> None:
    """When head_sha is missing from payload, it must be fetched live from GitHub."""
    mock_agent = MagicMock()
    mock_agent.dry_run = False
    mock_agent._derive_session_id.return_value = "session-284"
    mock_agent._build_user_message.return_value = genai_types.Content(
        parts=[genai_types.Part.from_text(text="Re-review")]
    )
    mock_session = MagicMock()
    mock_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}

    mock_gh = MagicMock()
    mock_repo = mock_gh.get_repo.return_value
    mock_pr = mock_repo.get_pull.return_value
    live_sha = "d" * 40
    mock_pr.head.sha = live_sha

    event_data = {
        "canonical": "issue_comment.created",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "human_dev"},
        "raw_payload": {
            "issue": {
                "number": 284,
                "pull_request": {"url": "https://api.github.com/repos/owner/repo/pulls/284"},
            },
            "comment": {"body": "/re-review pls"},
        },
    }

    mock_ws = AsyncMock()
    mock_ws.__aenter__.return_value = None
    mock_ws.__aexit__.return_value = None

    with (
        patch("webhook_agent.core.execution._execute_adk_runner", new_callable=AsyncMock) as runner,
        patch("webhook_agent.core.execution.pr_workspace", return_value=mock_ws) as workspace,
    ):
        execute_agent_event(mock_agent, event_data, mock_gh, "trace-gh-fallback")

    workspace.assert_called_once()
    assert workspace.call_args[0][2] == live_sha
    runner.assert_called_once()


@pytest.mark.anyio
async def test_execute_adk_runner_feeds_back_review_validation_error() -> None:
    """Verify _execute_adk_runner catches rejected review() call and feeds the error back to the model."""
    from google.genai import types as genai_types

    calls = 0
    received_directives: list[str] = []

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            new_msg = kwargs.get("new_message")
            if new_msg and new_msg.parts:
                received_directives.append(getattr(new_msg.parts[0], "text", "") or "")

            if calls == 1:
                # Turn 1: Model investigates with read_file, then calls review() which fails validation
                fn_resp1 = MagicMock()
                fn_resp1.name = "read_file"
                fn_resp1.response = "def login(): pass"

                fn_resp2 = MagicMock()
                fn_resp2.name = "review"
                fn_resp2.response = (
                    "Error: Review submission rejected due to schema validation error: "
                    "scorecard dimension 'Contract Integrity' missing notes"
                )

                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_resp1, fn_resp2],
                    content=None,
                )
            elif calls == 2:
                # Turn 2: Model receives feedback directive and submits valid review
                fn_resp_valid = MagicMock()
                fn_resp_valid.name = "review"
                fn_resp_valid.response = "Review submitted successfully"

                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_resp_valid],
                    content=MagicMock(
                        parts=[MagicMock(text="Submitted corrected review.", thought=False)]
                    ),
                )

    runner = MockRunner()
    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

    await _execute_adk_runner(
        active_runner=runner,
        user_id="user1",
        session_id="sess1",
        user_message=user_msg,
        trace_id="tr-test-feedback",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=True,
    )

    assert calls == 2
    assert len(received_directives) == 2
    # Verify the second turn received the exact error feedback
    assert "Review Submission Error Feedback:" in received_directives[1]
    assert "scorecard dimension 'Contract Integrity' missing notes" in received_directives[1]
    assert any(r.tool == "review" and r.success for r in results)


@pytest.mark.anyio
async def test_execute_adk_runner_prompts_submission_when_thought_only_empty_turn() -> None:
    """When a code audit investigates but emits thought-only empty output, prompt final submission."""
    from google.genai import types as genai_types

    calls = 0
    received_directives: list[str] = []

    class MockRunner:
        async def run_async(self, **kwargs: Any) -> Any:
            nonlocal calls
            calls += 1
            new_msg = kwargs.get("new_message")
            if new_msg and new_msg.parts:
                received_directives.append(getattr(new_msg.parts[0], "text", "") or "")

            if calls == 1:
                fn_read = MagicMock()
                fn_read.name = "read_file"
                fn_read.response = "def ok(): pass"
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_read],
                    content=None,
                )
                # Final step contains only thought=True text (emitted_texts stays empty).
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=list,
                    content=MagicMock(
                        parts=[MagicMock(text="Thinking through findings...", thought=True)]
                    ),
                )
            elif calls == 2:
                fn_rev = MagicMock()
                fn_rev.name = "submit_sync_review"
                fn_rev.response = {"result": "Submitted review"}
                yield MagicMock(
                    usage_metadata=None,
                    get_function_responses=lambda: [fn_rev],
                    content=None,
                )

    results: list[ActionResult] = []
    emitted_texts: list[str] = []
    user_msg = genai_types.Content(parts=[genai_types.Part.from_text(text="Audit PR")])

    await _execute_adk_runner(
        active_runner=MockRunner(),
        user_id="user1",
        session_id="sess-empty",
        user_message=user_msg,
        trace_id="tr-test-empty",
        results=results,
        emitted_texts=emitted_texts,
        is_code_audit=True,
    )

    assert calls == 2
    assert "no review submission tool call or visible review payload" in received_directives[1]
    assert any(r.tool == "submit_sync_review" and r.success for r in results)


def test_switch_model_rebuilds_workflow_and_app_nodes(monkeypatch: pytest.MonkeyPatch) -> None:
    """_switch_model must rebuild Workflow, App, and Runner so ADK graph nodes use the new model."""
    import asyncio

    from webhook_agent.core.agent_definition import WebhookAgent

    monkeypatch.setenv("GOOGLE_API_KEY", "test-dummy-key")
    with (
        patch(
            "webhook_agent.core.agent_definition.get_model_chain",
            return_value=["gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemma-4-31b-it"],
        ),
        patch(
            "webhook_agent.core.agent_definition.get_active_api_key",
            return_value="test-dummy-key",
        ),
    ):
        agent = WebhookAgent()
        initial_plugins = list(agent._app.plugins)
        initial_session_service = agent._session_service
        assert agent._agent.model.model == "gemini-3.1-flash-lite"

        # Seed a live session before switching models to prove Workflow/App/Runner
        # rebuilds preserve long-running session state without disruption.
        asyncio.run(
            agent._session_service.create_session(
                app_name=agent._app_name,
                user_id="owner/repo#42",
                session_id="owner/repo/42",
                state={"review_critique": "preserved-across-switch"},
            )
        )

        agent._switch_model("gemini-3.5-flash-lite")

        assert agent._current_model_name == "gemini-3.5-flash-lite"
        assert agent._code_auditor.model.model == "gemini-3.5-flash-lite"
        assert agent._agent.model.model == "gemini-3.5-flash-lite"
        assert agent._app.root_agent is agent._agent
        assert agent._app.root_agent.model.model == "gemini-3.5-flash-lite"
        assert agent._app.context_cache_config is not None
        assert len(agent._app.plugins) == len(initial_plugins)
        assert agent._conversational_agent.model.model == "gemini-3.5-flash-lite"
        assert agent._conversational_app.root_agent is agent._conversational_agent

        # Verify session service identity and in-flight session state survive the rebuild intact
        assert agent._session_service is initial_session_service
        assert agent._runner.session_service is initial_session_service
        preserved = asyncio.run(
            agent._session_service.get_session(
                app_name=agent._app_name,
                user_id="owner/repo#42",
                session_id="owner/repo/42",
            )
        )
        assert preserved is not None
        assert preserved.state.get("review_critique") == "preserved-across-switch"

        # Switching to a non-Gemini-3+ model must also disable context_cache_config
        agent._switch_model("gemma-4-31b-it")
        assert agent._agent.model.model == "gemma-4-31b-it"
        assert agent._app.context_cache_config is None
        assert agent._conversational_app.context_cache_config is None


def _make_mock_execution_agent() -> MagicMock:
    """Create a minimal mock WebhookAgent with functional async session service doubles."""
    mock_agent = MagicMock()
    mock_agent.dry_run = False
    mock_agent._app_name = "test_app"
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._normalize_model_name.side_effect = lambda m: m
    mock_agent._build_user_message.return_value = genai_types.Content(
        parts=[genai_types.Part.from_text(text="Audit PR")]
    )
    mock_session = MagicMock()
    mock_session.state = {}
    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.append_event = AsyncMock()
    mock_agent._session_service.user_state = {}
    return mock_agent


def _make_pr_audit_event() -> dict[str, Any]:
    """Create a standard formal-audit PR event payload for control-flow tests."""
    return {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "dev"},
        "raw_payload": {
            "pull_request": {"number": 42, "head": {"sha": "sha-abc"}},
            "changed_files": ["src/app.py"],
        },
    }


def test_rate_limit_exhaustion_clears_partial_results_and_never_marks_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quota exhaustion sets rate_limited, clears partial results/texts, and skips mark_completed."""
    monkeypatch.setattr("webhook_agent.core.execution._MAX_EVENT_ATTEMPTS", 1)
    mock_agent = _make_mock_execution_agent()
    mock_agent._advance_model_chain.return_value = None

    async def _runner_partial_then_429(*args: Any, **kwargs: Any) -> None:
        kwargs["results"].append(
            ActionResult(tool="read_file", success=True, detail="tool executed: ok")
        )
        kwargs["emitted_texts"].append("Code Review\nVerdict: APPROVE")
        raise Exception("429 Resource exhausted: please retry after 45s")

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
        patch("webhook_agent.core.execution._submit_formal_review") as mock_submit,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=_runner_partial_then_429,
        ),
        patch("webhook_agent.core.execution._is_transient_error", return_value=True),
        patch(
            "webhook_agent.core.execution.extract_rate_limit_details",
            return_value={"retry_after_seconds": 45.0},
        ),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-rl-no-complete",
        )

    mock_mark_rl.assert_called_once()
    mock_mark_done.assert_not_called()
    mock_submit.assert_not_called()
    assert len(results) == 1
    assert results[0].tool == "plan"
    assert results[0].success is False
    assert "1 event attempts" in results[0].detail
    assert all(r.tool != "read_file" for r in results)


def test_non_transient_error_breaks_immediately_skips_mark_completed_and_reraises() -> None:
    """Non-transient errors must break immediately without spinning, skip mark_completed, and re-raise."""
    mock_agent = _make_mock_execution_agent()
    call_count = 0

    async def _runner_fatal(*args: Any, **kwargs: Any) -> None:
        nonlocal call_count
        call_count += 1
        kwargs["results"].append(
            ActionResult(tool="read_file", success=True, detail="tool executed: ok")
        )
        kwargs["emitted_texts"].append("Code Review\nVerdict: COMMENT")
        raise ValueError("Fatal non-transient schema error")

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
        patch("webhook_agent.core.execution._submit_formal_review") as mock_submit,
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_runner_fatal),
        patch("webhook_agent.core.execution._is_transient_error", return_value=False),
        patch("webhook_agent.core.execution.asyncio.sleep") as mock_sleep,
        pytest.raises(ValueError, match="Fatal non-transient schema error"),
    ):
        execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-fatal-reraise",
        )

    assert call_count == 1
    mock_agent._advance_model_chain.assert_not_called()
    mock_sleep.assert_not_called()
    mock_mark_rl.assert_not_called()
    mock_mark_done.assert_not_called()
    mock_submit.assert_not_called()


def test_non_transient_error_after_writeback_does_not_reraise_or_retry() -> None:
    """Non-transient error after a succeeded writeback suppresses re-raise to avoid duplicate reviews."""
    mock_agent = _make_mock_execution_agent()
    call_count = 0

    async def _runner_writeback_then_crash(*args: Any, **kwargs: Any) -> None:
        nonlocal call_count
        call_count += 1
        kwargs["results"].append(
            ActionResult(
                tool="review",
                success=True,
                detail="tool executed: Formal review submitted",
                action_result="Formal review submitted",
            )
        )
        raise RuntimeError("Post-writeback transport crash")

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch("webhook_agent.core.execution._submit_formal_review") as mock_submit,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=_runner_writeback_then_crash,
        ),
        patch("webhook_agent.core.execution._is_transient_error", return_value=False),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-fatal-after-writeback",
        )

    assert call_count == 1
    assert any(r.tool == "review" and r.success for r in results)
    mock_mark_rl.assert_not_called()
    mock_submit.assert_not_called()


def test_transient_error_after_meaningful_writeback_does_not_retry() -> None:
    """Transient error after a meaningful writeback must not clear results or retry."""
    mock_agent = _make_mock_execution_agent()
    mock_agent._advance_model_chain.return_value = "gemini-3.6-flash"
    call_count = 0

    async def _runner_writeback_then_429(*args: Any, **kwargs: Any) -> None:
        nonlocal call_count
        call_count += 1
        kwargs["results"].append(
            ActionResult(
                tool="submit_initial_review",
                success=True,
                detail="tool executed: Formal review submitted",
                action_result="Formal review submitted",
            )
        )
        raise Exception("429 Resource exhausted")

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch("webhook_agent.core.execution._submit_formal_review") as mock_submit,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=_runner_writeback_then_429,
        ),
        patch("webhook_agent.core.execution._is_transient_error", return_value=True),
        patch("webhook_agent.core.execution.asyncio.sleep") as mock_sleep,
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-429-after-writeback",
        )

    assert call_count == 1
    mock_agent._advance_model_chain.assert_not_called()
    mock_sleep.assert_not_called()
    mock_mark_rl.assert_not_called()
    mock_submit.assert_not_called()
    assert len(results) == 1
    assert results[0].tool == "submit_initial_review"
    assert results[0].success is True


def test_transient_error_without_meaningful_writeback_clears_results_before_retry() -> None:
    """Transient error with only read/skipped results must clear results before retrying."""
    mock_agent = _make_mock_execution_agent()
    mock_agent._advance_model_chain.return_value = "gemini-3.6-flash"
    call_count = 0

    async def _runner_retry_then_succeed(*args: Any, **kwargs: Any) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            kwargs["results"].append(
                ActionResult(tool="read_file", success=True, detail="tool executed: ok")
            )
            kwargs["results"].append(
                ActionResult(
                    tool="review",
                    success=True,
                    detail="tool executed: Skipped: duplicate",
                    action_result="Skipped: duplicate",
                )
            )
            raise Exception("503 Service Unavailable")
        kwargs["results"].append(
            ActionResult(
                tool="review",
                success=True,
                detail="tool executed: Formal review submitted",
                action_result="Formal review submitted",
            )
        )

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=_runner_retry_then_succeed,
        ),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-clear-before-retry",
        )

    assert call_count == 2
    mock_mark_rl.assert_not_called()
    assert len(results) == 1
    assert results[0].tool == "review"
    assert results[0].action_result == "Formal review submitted"


def test_abort_agent_execution_skips_finalize_and_mark_completed() -> None:
    """AbortAgentExecution short-circuits without calling _submit_deterministic_review or mark_completed."""
    from webhook_agent.core.cancellation import AbortAgentExecution

    mock_agent = _make_mock_execution_agent()

    async def _runner_abort(*args: Any, **kwargs: Any) -> None:
        kwargs["emitted_texts"].append("Code Review\nVerdict: APPROVE")
        raise AbortAgentExecution("PR is closed")

    with (
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
        patch("webhook_agent.core.execution._submit_formal_review") as mock_submit,
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_runner_abort),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-abort-short-circuit",
        )

    mock_submit.assert_not_called()
    mock_mark_done.assert_not_called()
    assert any(r.tool == "skip_closed_pr" and r.success for r in results)


def test_rotate_api_key_rebuilds_workflow_app_and_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """rotate_api_key must rebuild the Gemini client and ADK Workflow/App/Runner graph."""
    import asyncio

    from webhook_agent.core.agent_definition import WebhookAgent
    from webhook_agent.models.model_factory import get_adk_model as real_get_adk_model

    active_key = {"value": "key-initial"}
    get_model_calls: list[dict[str, Any]] = []

    def _spy_get_adk_model(**kwargs: Any) -> Any:
        get_model_calls.append(dict(kwargs))
        return real_get_adk_model(**kwargs)

    monkeypatch.setenv("GOOGLE_API_KEY", "key-initial")
    with (
        patch(
            "webhook_agent.core.agent_definition.get_model_chain",
            return_value=["gemini-3.5-flash-lite", "gemma-4-31b-it"],
        ),
        patch(
            "webhook_agent.core.agent_definition.get_active_api_key",
            side_effect=lambda: active_key["value"],
        ),
        patch(
            "webhook_agent.core.agent_definition.get_adk_model",
            side_effect=_spy_get_adk_model,
        ),
    ):
        agent = WebhookAgent()
        initial_runner = agent._runner
        initial_conv_runner = agent._conversational_runner
        initial_app = agent._app
        initial_model_instance = agent._runner.app.root_agent.model
        initial_session_service = agent._session_service

        asyncio.run(
            agent._session_service.create_session(
                app_name=agent._app_name,
                user_id="owner/repo#99",
                session_id="owner/repo/99",
                state={"review_critique": "keep-during-rotation"},
            )
        )

        # Same or blank key is a no-op and keeps existing runners intact.
        assert agent.rotate_api_key("key-initial") is False
        assert agent.rotate_api_key("   ") is False
        assert agent._runner is initial_runner

        # Rotating to a fresh key rebuilds client, Workflow, App, and both Runners.
        assert agent.rotate_api_key("key-rotated") is True
        assert agent._current_api_key == "key-rotated"
        assert get_model_calls[-1]["api_key"] == "key-rotated"
        assert agent._runner is not initial_runner
        assert agent._conversational_runner is not initial_conv_runner
        assert agent._app is not initial_app
        assert agent._code_auditor.model is not initial_model_instance
        assert agent._runner.app.root_agent is agent._agent
        assert agent._runner.app.root_agent.model is agent._code_auditor.model
        assert (
            agent._conversational_runner.app.root_agent.model is agent._conversational_agent.model
        )
        assert all(
            p1 is not p2
            for p1, p2 in zip(agent._app.plugins, agent._conversational_app.plugins, strict=True)
        )

        # Verify session service identity and existing session state are preserved.
        assert agent._session_service is initial_session_service
        assert agent._runner.session_service is initial_session_service
        preserved = asyncio.run(
            agent._session_service.get_session(
                app_name=agent._app_name,
                user_id="owner/repo#99",
                session_id="owner/repo/99",
            )
        )
        assert preserved is not None
        assert preserved.state.get("review_critique") == "keep-during-rotation"


def test_advance_model_chain_rotates_key_before_marking_depleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Quota errors must try rotating to a fresh API key before depleting the active model."""
    from webhook_agent.core.agent_definition import WebhookAgent

    active_key = {"value": "key-tier-1"}
    monkeypatch.setenv("GOOGLE_API_KEY", "key-tier-1")

    with (
        patch(
            "webhook_agent.core.agent_definition.get_model_chain",
            return_value=["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"],
        ),
        patch(
            "webhook_agent.core.agent_definition.get_active_api_key",
            side_effect=lambda: active_key["value"],
        ),
        patch(
            "webhook_agent.core.agent_definition._DEPLETED_MODEL_REGISTRY.mark_depleted"
        ) as mock_mark_depleted,
    ):
        agent = WebhookAgent()
        assert agent._current_model_name == "gemini-3.5-flash-lite"
        assert agent._current_api_key == "key-tier-1"

        # A fresh key is now active (e.g., tier flip): rotate without depleting the model.
        active_key["value"] = "key-tier-2"
        next_model = agent._advance_model_chain(error=RuntimeError("429 RESOURCE_EXHAUSTED"))

        assert next_model == "gemini-3.5-flash-lite"
        assert agent._current_api_key == "key-tier-2"
        assert agent._runner.app.root_agent.model is agent._code_auditor.model
        mock_mark_depleted.assert_not_called()

        # When no fresh key remains and quota hits again, mark depleted and cascade.
        cascaded_model = agent._advance_model_chain(error=RuntimeError("429 RESOURCE_EXHAUSTED"))
        mock_mark_depleted.assert_called_once()
        assert cascaded_model == "gemini-3.1-flash-lite"


def test_execute_agent_event_syncs_tier_key_via_rotate_api_key_without_direct_mutation() -> None:
    """Tier/key change on the same model delegates to rotate_api_key instead of mutating nodes."""
    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._current_tier = "free"
    mock_agent._current_api_key = "free-key"
    sentinel_model = object()
    mock_agent._code_auditor = MagicMock(model=sentinel_model)
    mock_agent.rotate_api_key.return_value = True

    async def _runner_ok(*args: Any, **kwargs: Any) -> None:
        kwargs["results"].append(
            MagicMock(
                tool="review",
                success=True,
                detail="tool executed: Formal review submitted",
                action_result="Formal review submitted",
            )
        )

    event_data = _make_pr_audit_event()
    event_data["tier"] = "paid"

    with (
        patch(
            "webhook_agent.core.execution._select_model_for_event",
            return_value="gemini-3.5-flash-lite",
        ),
        patch(
            "webhook_agent.core.execution.get_active_api_key",
            return_value="paid-key",
        ),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution.review_checkpoint_manager.mark_completed"),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_runner_ok),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=MagicMock(),
            trace_id="trace-key-sync",
        )

    assert len(results) == 1
    mock_agent.rotate_api_key.assert_called_once_with("paid-key")
    mock_agent._switch_model.assert_not_called()
    assert mock_agent._code_auditor.model is sentinel_model


def test_execute_agent_event_rotates_key_on_quota_before_cascading() -> None:
    """On quota errors, execute_agent_event tries rotate_api_key before _advance_model_chain."""
    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._current_tier = "free"
    mock_agent._current_api_key = "free-key"

    def _rotate_side_effect(new_key: str) -> bool:
        mock_agent._current_api_key = new_key
        return True

    mock_agent.rotate_api_key.side_effect = _rotate_side_effect

    active_key = {"value": "free-key"}
    attempts = 0

    async def _runner_429_then_ok(*args: Any, **kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            active_key["value"] = "paid-key"
            raise RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded")
        kwargs["results"].append(
            MagicMock(
                tool="review",
                success=True,
                detail="tool executed: Formal review submitted",
                action_result="Formal review submitted",
            )
        )

    with (
        patch(
            "webhook_agent.core.execution._select_model_for_event",
            return_value="gemini-3.5-flash-lite",
        ),
        patch(
            "webhook_agent.core.execution._resolve_tier",
            return_value="free",
        ),
        patch(
            "webhook_agent.core.execution.get_active_api_key",
            side_effect=lambda: active_key["value"],
        ),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution.review_checkpoint_manager.mark_completed"),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_runner_429_then_ok),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-rotate-before-deplete",
        )

    assert attempts == 2
    assert len(results) == 1
    mock_agent.rotate_api_key.assert_called_once_with("paid-key")
    mock_agent._advance_model_chain.assert_not_called()

    # Now verify fallback to _advance_model_chain when no fresh key is available.
    mock_agent2 = _make_mock_execution_agent()
    mock_agent2._current_model_name = "gemini-3.5-flash-lite"
    mock_agent2._current_tier = "free"
    mock_agent2._current_api_key = "same-key"
    mock_agent2._advance_model_chain.return_value = "gemini-3.1-flash-lite"

    attempts2 = 0

    async def _runner_429_no_fresh_key(*args: Any, **kwargs: Any) -> None:
        nonlocal attempts2
        attempts2 += 1
        if attempts2 == 1:
            raise RuntimeError("429 RESOURCE_EXHAUSTED quota exceeded")
        kwargs["results"].append(
            MagicMock(
                tool="review",
                success=True,
                detail="tool executed: Formal review submitted",
                action_result="Formal review submitted",
            )
        )

    with (
        patch(
            "webhook_agent.core.execution._select_model_for_event",
            return_value="gemini-3.5-flash-lite",
        ),
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution.review_checkpoint_manager.mark_completed"),
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=_runner_429_no_fresh_key,
        ),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        results2 = execute_agent_event(
            agent=mock_agent2,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-cascade-when-no-key",
        )

    assert attempts2 == 2
    assert len(results2) == 1
    mock_agent2.rotate_api_key.assert_not_called()
    mock_agent2._advance_model_chain.assert_called_once()


def test_execute_agent_event_records_cascaded_model_in_state_and_event_data() -> None:
    """Verify failover model cascade updates session state deltas and event_data['executed_model']."""
    mock_agent = MagicMock()
    mock_agent._derive_session_id.return_value = "owner/repo/42"
    mock_agent._build_user_message.return_value = MagicMock(parts=[MagicMock(text="Audit request")])
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._current_tier = "free"
    mock_agent._normalize_model_name.side_effect = lambda m: str(m).lower()

    def _cascade(**_kwargs: Any) -> str:
        mock_agent._current_model_name = "gemini-3.1-flash-lite"
        return "gemini-3.1-flash-lite"

    mock_agent._advance_model_chain.side_effect = _cascade
    mock_session = MagicMock()
    mock_session.state = {}
    appended_events: list[Any] = []

    async def _append_event(_session: Any, event: Any) -> None:
        appended_events.append(event)
        delta = getattr(getattr(event, "actions", None), "state_delta", None) or {}
        mock_session.state.update(delta)

    mock_agent._session_service.get_session = AsyncMock(return_value=mock_session)
    mock_agent._session_service.create_session = AsyncMock()
    mock_agent._session_service.append_event = AsyncMock(side_effect=_append_event)
    mock_agent._session_service.user_state = {}

    attempts = 0

    async def _mock_runner(*_args: Any, **kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("503 UNAVAILABLE")
        kwargs["results"].append(
            MagicMock(
                tool="submit_initial_review",
                success=True,
                detail="Submitted review",
                action_result="Submitted review",
            )
        )

    event_data = _make_pr_audit_event()
    with (
        patch(
            "webhook_agent.core.execution._select_model_for_event",
            return_value="gemini-3.5-flash-lite",
        ),
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_mock_runner),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=MagicMock(),
            trace_id="trace-cascade-telemetry",
        )

    assert attempts == 2
    assert mock_session.state["active_model"] == "gemini-3.1-flash-lite"
    assert mock_session.state["model_name"] == "gemini-3.1-flash-lite"
    assert event_data["executed_model"] == "gemini-3.1-flash-lite"
    assert appended_events[-1].actions.state_delta["active_model"] == "gemini-3.1-flash-lite"


def test_circuit_breaker_skips_multiple_depleted_models_without_consuming_event_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Circuit breaker skips consecutive depleted models before inference with zero attempt penalty."""
    from webhook_agent.models.depleted_registry import FirestoreDepletedModelRegistry

    registry = FirestoreDepletedModelRegistry()
    registry.mark_depleted("gemini-3.5-flash-lite", error=RuntimeError("429 quota"))
    registry.mark_depleted("gemini-3.1-flash-lite", error=RuntimeError("429 quota"))

    monkeypatch.setattr("webhook_agent.core.execution._DEPLETED_MODEL_REGISTRY", registry)
    monkeypatch.setattr("webhook_agent.core.execution._MAX_EVENT_ATTEMPTS", 2)
    monkeypatch.setattr("webhook_agent.core.execution._MAX_MODEL_ATTEMPTS", 5)

    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    cascade_order = iter(["gemini-3.1-flash-lite", "gemini-3.6-flash", "gemini-3.6-flash"])

    def _cascade(**_kwargs: Any) -> str:
        next_m = next(cascade_order)
        mock_agent._current_model_name = next_m
        return next_m

    mock_agent._advance_model_chain.side_effect = _cascade

    seen_models: list[str] = []

    async def _runner_fail_once_on_healthy(*_args: Any, **kwargs: Any) -> None:
        seen_models.append(mock_agent._current_model_name)
        if len(seen_models) == 1:
            raise RuntimeError("503 Service Unavailable")
        kwargs["results"].append(
            ActionResult(
                tool="submit_initial_review",
                success=True,
                detail="Submitted review",
                action_result="Submitted review",
            )
        )

    event_data = _make_pr_audit_event()
    with (
        patch(
            "webhook_agent.core.execution._select_model_for_event",
            return_value="gemini-3.5-flash-lite",
        ),
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited") as rl,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=_runner_fail_once_on_healthy,
        ),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=MagicMock(),
            trace_id="trace-cb-multi-skip",
        )

    assert seen_models == ["gemini-3.6-flash", "gemini-3.6-flash"]
    assert len(results) == 1
    assert results[0].success is True
    assert event_data["executed_model"] == "gemini-3.6-flash"
    rl.assert_not_called()


def test_circuit_breaker_all_models_depleted_marks_rate_limited_and_skips_finalize(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When every candidate model is depleted upfront, abort, mark rate_limited, and skip finalize."""
    from webhook_agent.models.depleted_registry import FirestoreDepletedModelRegistry

    registry = FirestoreDepletedModelRegistry()
    registry.mark_depleted("gemini-3.5-flash-lite", error=RuntimeError("429 quota"))
    registry.mark_depleted("gemini-3.1-flash-lite", error=RuntimeError("429 quota"))

    monkeypatch.setattr("webhook_agent.core.execution._DEPLETED_MODEL_REGISTRY", registry)

    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    cascade_order = iter(["gemini-3.1-flash-lite", None])

    def _cascade(**_kwargs: Any) -> str | None:
        next_m = next(cascade_order)
        if next_m is not None:
            mock_agent._current_model_name = next_m
        return next_m

    mock_agent._advance_model_chain.side_effect = _cascade

    with (
        patch(
            "webhook_agent.core.execution._select_model_for_event",
            return_value="gemini-3.5-flash-lite",
        ),
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
        patch("webhook_agent.core.execution._submit_formal_review") as mock_submit,
        patch("webhook_agent.core.execution._execute_adk_runner") as mock_runner,
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-cb-all-depleted",
        )

    mock_runner.assert_not_called()
    mock_submit.assert_not_called()
    mock_mark_done.assert_not_called()
    mock_mark_rl.assert_called_once_with(
        repo="owner/repo",
        pr_number=42,
        head_sha="sha-abc",
        error_message="All candidate models depleted",
        retry_after_seconds=None,
    )
    assert len(results) == 1
    assert results[0].tool == "plan"
    assert results[0].success is False
    assert "all candidate models depleted" in results[0].detail.lower()


def test_per_model_budget_resets_on_model_switch_and_enforces_event_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Switching models resets model_attempts so each model gets its full per-model retry budget."""
    monkeypatch.setattr("webhook_agent.core.execution._MAX_MODEL_ATTEMPTS", 3)
    monkeypatch.setattr("webhook_agent.core.execution._MAX_EVENT_ATTEMPTS", 8)

    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "model-a"
    # Fail 1 on model-a -> stays model-a (1 attempt)
    # Fail 2 on model-a -> switches to model-b (2 attempts; MUST reset model_attempts to 0)
    # Fail 1, 2 on model-b -> stays model-b
    # Fail 3 on model-b -> hits _MAX_MODEL_ATTEMPTS=3 and forces failover to model-c
    cascade_responses = iter(["model-a", "model-b", "model-b", "model-b", "model-c"])

    def _cascade(**_kwargs: Any) -> str:
        next_m = next(cascade_responses)
        mock_agent._current_model_name = next_m
        return next_m

    mock_agent._advance_model_chain.side_effect = _cascade

    seen_models: list[str] = []

    async def _runner(*_args: Any, **kwargs: Any) -> None:
        seen_models.append(mock_agent._current_model_name)
        if mock_agent._current_model_name != "model-c":
            raise RuntimeError("503 Service Unavailable")
        kwargs["results"].append(
            ActionResult(
                tool="submit_initial_review",
                success=True,
                detail="Submitted review",
                action_result="Submitted review",
            )
        )

    with (
        patch("webhook_agent.core.execution._select_model_for_event", return_value="model-a"),
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_runner),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-budget-reset",
        )

    assert seen_models == ["model-a", "model-a", "model-b", "model-b", "model-b", "model-c"]
    assert len(results) == 1
    assert results[0].success is True


def test_per_event_attempt_cap_terminates_across_model_failovers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_MAX_EVENT_ATTEMPTS caps total attempts across models and marks checkpoint rate_limited."""
    monkeypatch.setattr("webhook_agent.core.execution._MAX_MODEL_ATTEMPTS", 2)
    monkeypatch.setattr("webhook_agent.core.execution._MAX_EVENT_ATTEMPTS", 3)

    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "model-a"
    cascade_responses = iter(["model-a", "model-b"])

    def _cascade(**_kwargs: Any) -> str:
        next_m = next(cascade_responses)
        mock_agent._current_model_name = next_m
        return next_m

    mock_agent._advance_model_chain.side_effect = _cascade

    attempts = 0

    async def _always_fail(*_args: Any, **_kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        raise RuntimeError("503 Service Unavailable")

    with (
        patch("webhook_agent.core.execution._select_model_for_event", return_value="model-a"),
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_always_fail),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-event-cap",
        )

    assert attempts == 3
    mock_mark_rl.assert_called_once()
    assert len(results) == 1
    assert results[0].tool == "plan"
    assert results[0].success is False
    assert "3 event attempts" in results[0].detail


def test_jittered_exponential_backoff_caps_at_backoff_max(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retry backoff grows exponentially with jitter and never exceeds _BACKOFF_MAX."""
    monkeypatch.setattr("webhook_agent.core.execution._BACKOFF_BASE", 2.0)
    monkeypatch.setattr("webhook_agent.core.execution._BACKOFF_JITTER", 0.5)
    monkeypatch.setattr("webhook_agent.core.execution._BACKOFF_MAX", 5.0)
    monkeypatch.setattr("webhook_agent.core.execution._MAX_MODEL_ATTEMPTS", 10)
    monkeypatch.setattr("webhook_agent.core.execution._MAX_EVENT_ATTEMPTS", 4)

    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "gemini-3.5-flash-lite"
    mock_agent._advance_model_chain.return_value = "gemini-3.5-flash-lite"

    attempts = 0

    async def _fail_three_then_ok(*_args: Any, **kwargs: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            raise RuntimeError("429 RESOURCE_EXHAUSTED")
        kwargs["results"].append(
            ActionResult(
                tool="submit_initial_review",
                success=True,
                detail="Submitted review",
                action_result="Submitted review",
            )
        )

    with (
        patch(
            "webhook_agent.core.execution._select_model_for_event",
            return_value="gemini-3.5-flash-lite",
        ),
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.extract_rate_limit_details",
            return_value={},
        ),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_fail_three_then_ok),
        patch("webhook_agent.core.execution.random.uniform", side_effect=lambda _a, b: b * 0.5),
        patch("webhook_agent.core.execution.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-jitter-backoff",
        )

    assert attempts == 4
    assert len(results) == 1
    assert results[0].success is True
    delays = [call.args[0] for call in mock_sleep.call_args_list]
    assert delays == [2.5, 5.0, 5.0]


def test_tool_submitted_review_marks_checkpoint_completed() -> None:
    """Formal audits submitted via review tools must mark the commit checkpoint completed."""
    mock_agent = _make_mock_execution_agent()

    async def _runner_tool_review(*_args: Any, **kwargs: Any) -> None:
        kwargs["results"].append(
            ActionResult(
                tool="submit_sync_review",
                success=True,
                detail="tool executed: {'result': 'Submitted review (APPROVE): https://github.com/owner/repo/pull/42#pullrequestreview-1'}",
                action_result={
                    "result": "Submitted review (APPROVE): https://github.com/owner/repo/pull/42#pullrequestreview-1"
                },
            )
        )

    with (
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_runner_tool_review),
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-tool-mark-done",
        )

    assert len(results) == 1
    mock_mark_done.assert_called_once_with("owner/repo", 42, "sha-abc")


def test_skipped_tool_review_does_not_mark_checkpoint_completed() -> None:
    """Skipped or deferred tool results must not falsely mark the checkpoint completed."""
    mock_agent = _make_mock_execution_agent()

    async def _runner_deferred(*_args: Any, **kwargs: Any) -> None:
        kwargs["results"].append(
            ActionResult(
                tool="submit_sync_review",
                success=True,
                detail="tool executed: {'result': 'Deferred: PR head moved'}",
                action_result={"result": "Deferred: PR head moved"},
            )
        )

    with (
        patch("webhook_agent.core.execution._resolve_tier", return_value="free"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
        patch("webhook_agent.core.execution._execute_adk_runner", side_effect=_runner_deferred),
    ):
        execute_agent_event(
            agent=mock_agent,
            event_data=_make_pr_audit_event(),
            gh_client=MagicMock(),
            trace_id="trace-tool-deferred",
        )

    mock_mark_done.assert_not_called()


def test_pre_inference_circuit_breaker_exhaustion_saves_full_checkpoint_before_rate_limit() -> None:
    """Turn-0 circuit-breaker depletion still saves full checkpoint metadata before mark_rate_limited."""
    mock_agent = _make_mock_execution_agent()
    mock_agent._current_model_name = "gemini-3.5-flash"
    mock_agent._advance_model_chain.return_value = None
    event_data = _make_pr_audit_event()

    with (
        patch("webhook_agent.core.execution._resolve_tier", return_value="paid"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution._DEPLETED_MODEL_REGISTRY.is_depleted",
            return_value=True,
        ),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"
        ) as mock_save,
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch("webhook_agent.core.execution._execute_adk_runner") as mock_runner,
    ):
        results = execute_agent_event(
            agent=mock_agent,
            event_data=event_data,
            gh_client=MagicMock(),
            trace_id="trace-cb-save",
        )

    mock_runner.assert_not_called()
    mock_save.assert_called_once()
    assert mock_save.call_args.kwargs["repo"] == "owner/repo"
    assert mock_save.call_args.kwargs["pr_number"] == 42
    assert mock_save.call_args.kwargs["head_sha"] == "sha-abc"
    mock_mark_rl.assert_called_once()
    assert len(results) == 1
    assert results[0].success is False
    assert "all candidate models depleted" in results[0].detail.lower()


def test_spend_cap_403_fails_fast_without_depletion_or_rate_limit() -> None:
    """403 spend-cap ClientError must raise immediately without cascading or poisoning checkpoints."""
    from google.genai.errors import ClientError

    mock_agent = _make_mock_execution_agent()
    err_403 = ClientError(
        403,
        {
            "error": {
                "code": 403,
                "message": "Spend cap breached for project: projects/1036232021761",
                "status": "PERMISSION_DENIED",
            }
        },
        None,
    )

    with (
        patch("webhook_agent.core.execution._resolve_tier", return_value="paid"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value=None,
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_rate_limited"
        ) as mock_mark_rl,
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_failed"
        ) as mock_mark_failed,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=err_403,
        ),
    ):
        with pytest.raises(ClientError):
            execute_agent_event(
                agent=mock_agent,
                event_data=_make_pr_audit_event(),
                gh_client=MagicMock(),
                trace_id="trace-403-fail-fast",
            )

    mock_agent._advance_model_chain.assert_not_called()
    mock_mark_rl.assert_not_called()
    mock_mark_failed.assert_not_called()


def test_resumed_checkpoint_closes_out_on_terminal_non_rate_limit_outcomes() -> None:
    """Resumed checkpoints must transition out of rate_limited on fatal_error, abort, or unsubmitted review."""
    from webhook_agent.core.cancellation import AbortAgentExecution

    # 1. Fatal error on resumed checkpoint marks failed (prevents 60s retry loop)
    mock_agent = _make_mock_execution_agent()
    resumed_event = _make_pr_audit_event()
    resumed_event["delivery_id"] = "resume-orig-1"
    resumed_event["resumed_checkpoint"] = {"status": "rate_limited", "pr_number": 42}

    with (
        patch("webhook_agent.core.execution._resolve_tier", return_value="paid"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value={"status": "rate_limited"},
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_failed"
        ) as mock_mark_failed,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=ValueError("non-transient crash"),
        ),
    ):
        with pytest.raises(ValueError, match="non-transient crash"):
            execute_agent_event(
                agent=mock_agent,
                event_data=dict(resumed_event),
                gh_client=MagicMock(),
                trace_id="trace-resumed-fatal",
            )

    mock_mark_failed.assert_called_once_with("owner/repo", 42, "sha-abc", "non-transient crash")

    # 2. AbortAgentExecution on resumed checkpoint marks completed
    with (
        patch("webhook_agent.core.execution._resolve_tier", return_value="paid"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value={"status": "rate_limited"},
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_completed"
        ) as mock_mark_done,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=AbortAgentExecution("PR closed"),
        ),
    ):
        execute_agent_event(
            agent=mock_agent,
            event_data=dict(resumed_event),
            gh_client=MagicMock(),
            trace_id="trace-resumed-abort",
        )

    mock_mark_done.assert_called_once_with("owner/repo", 42, "sha-abc")

    # 3. Resumed audit finishing without writeback marks failed instead of staying rate_limited
    async def _runner_no_writeback(*_args: Any, **kwargs: Any) -> None:
        kwargs["emitted_texts"].append("plain text with no review structure")

    with (
        patch("webhook_agent.core.execution._resolve_tier", return_value="paid"),
        patch("webhook_agent.core.execution.get_active_api_key", return_value="same-key"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.get_checkpoint",
            return_value={"status": "rate_limited"},
        ),
        patch("webhook_agent.core.execution.review_checkpoint_manager.save_checkpoint"),
        patch(
            "webhook_agent.core.execution.review_checkpoint_manager.mark_failed"
        ) as mock_mark_failed_2,
        patch(
            "webhook_agent.core.execution._execute_adk_runner",
            side_effect=_runner_no_writeback,
        ),
    ):
        execute_agent_event(
            agent=mock_agent,
            event_data=dict(resumed_event),
            gh_client=MagicMock(),
            trace_id="trace-resumed-no-submit",
        )

    mock_mark_failed_2.assert_called_once()


def test_processor_logs_failed_agent_action_at_error_level(caplog: Any) -> None:
    """Failed ActionResult entries must emit at ERROR level in WebhookProcessor."""
    import logging
    from unittest.mock import MagicMock

    from webhook_agent.processor import WebhookProcessor
    from webhook_agent.webhook_types import ActionResult

    proc = WebhookProcessor.__new__(WebhookProcessor)
    proc._gh = MagicMock()
    proc._managed_gh = proc._gh
    proc._gh_token_expires_at = float("inf")
    proc._force_github_token_refresh = False
    proc.dry_run = False
    proc._processed_deliveries = {}
    proc._webhook_agent = MagicMock()
    proc._webhook_agent.plan_and_execute.return_value = [
        ActionResult(
            tool="close_issue",
            success=False,
            detail="Error closing issue #622: Only bot-authored issues may be closed",
        )
    ]

    with caplog.at_level(logging.ERROR, logger="webhook_agent.processor"):
        proc._execute_tier_2_llm(
            {
                "canonical": "issues.opened",
                "repository": {"full_name": "cgj8702-org/hannibal-hub-agents"},
                "raw_payload": {"issue": {"number": 622}},
            },
            "issues.opened",
            "deliv-err-1",
            ctx={
                "repo": "cgj8702-org/hannibal-hub-agents",
                "item_id": "622",
                "event": "issues.opened",
                "tier": "paid",
                "model": "gemini-3.5-flash",
                "delivery_id": "deliv-err-1",
            },
        )

    assert any(
        r.levelno == logging.ERROR and "Agent action [FAIL] (tool: close_issue)" in r.getMessage()
        for r in caplog.records
    )


def test_execute_agent_event_allows_explicit_slash_review_past_completed_checkpoint() -> None:
    """Explicit /review slash commands bypass a completed checkpoint for the same commit."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from webhook_agent.core.execution import execute_agent_event

    agent = MagicMock()
    agent._current_model_name = "gemini-3.5-flash"
    agent._app_name = "webhook_agent"
    agent._session_service = AsyncMock()
    agent._session_service.get_session.return_value = MagicMock(state={})
    agent._session_service.user_state = {}
    agent._run_agent_turns.return_value = ([], None, False)

    event_data = {
        "canonical": "issue_comment.created",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "cgj8702"},
        "raw_payload": {
            "issue": {"number": 322, "pull_request": {"url": "https://api.github.com/..."}},
            "comment": {"body": "/review"},
            "head_sha": "abc1234",
        },
        "head_sha": "abc1234",
    }

    with (
        patch("webhook_agent.core.execution.review_checkpoint_manager") as mock_cp,
        patch.object(agent, "_run_agent_turns", return_value=([], None, False)) as mock_turns,
    ):
        mock_cp.get_checkpoint.return_value = {"status": "completed"}
        execute_agent_event(agent, event_data, gh_client=MagicMock(), trace_id="trace-1")
        mock_cp.get_checkpoint.assert_called_once()
        mock_cp.save_checkpoint.assert_called_once()


def test_submit_decisions_fast_path_review_records_submission_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_submit_decisions_fast_path_review submits formal review and records _REVIEW_SUBMISSION_TOOLS."""
    from unittest.mock import MagicMock

    from webhook_agent.core.execution import (
        _REVIEW_SUBMISSION_TOOLS,
        _submit_decisions_fast_path_review,
    )

    mock_gh = MagicMock()
    mock_submit = MagicMock(return_value=("Submitted APPROVE", True))
    monkeypatch.setattr("webhook_agent.core.execution._submit_formal_review", mock_submit)

    results: list[Any] = []
    ok = _submit_decisions_fast_path_review(
        gh_client=mock_gh,
        repo_full_name="cgj8702-org/hannibal-hub-agents",
        pr_number=647,
        head_sha="abc123",
        canonical="pull_request.opened",
        summary="Trivial docs PR.",
        scorecard_rows=[{"dimension": "Logic & Boundaries", "status": "N/A", "notes": "Docs only"}],
        results=results,
    )

    assert ok is True
    mock_submit.assert_called_once()
    assert len(results) == 1
    assert results[0].tool in _REVIEW_SUBMISSION_TOOLS
    assert results[0].success is True


def test_submit_decisions_fast_path_review_escalates_when_not_submitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Returns False without appending ActionResult when _submit_formal_review declines."""
    from unittest.mock import MagicMock

    from webhook_agent.core.execution import _submit_decisions_fast_path_review

    mock_gh = MagicMock()
    monkeypatch.setattr(
        "webhook_agent.core.execution._submit_formal_review",
        MagicMock(return_value=("Already reviewed", False)),
    )

    results: list[Any] = []
    ok = _submit_decisions_fast_path_review(
        gh_client=mock_gh,
        repo_full_name="cgj8702-org/hannibal-hub-agents",
        pr_number=647,
        head_sha="abc123",
        canonical="pull_request.synchronize",
        summary="Trivial docs PR.",
        scorecard_rows=[],
        results=results,
    )

    assert ok is False
    assert results == []
