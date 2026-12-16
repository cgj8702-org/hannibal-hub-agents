"""Unit tests for ADK Callbacks Suite."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from webhook_agent.core.callbacks import (
    _extract_cached_tokens,
    _extract_total_tokens,
    after_model_callback,
    after_tool_callback,
    before_agent_callback,
    before_model_callback,
    before_tool_callback,
    on_tool_error_callback,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


@pytest.mark.anyio
async def test_before_agent_callback() -> None:
    ctx = MagicMock()
    ctx.state = {
        "tools_executed": ["read_file", "search_files"],
        "user:tools_executed": ["read_file"],
        "investigated_files": ["src/a.py"],
        "user:investigated_files": ["src/b.py"],
        "search_queries": ["verify_secret"],
        "user:search_queries": ["old_query"],
    }
    await before_agent_callback(ctx)
    assert "active_tier" in ctx.state
    assert ctx.state["active_tier"] in ("free", "paid")
    assert ctx.state["tools_executed"] == []
    assert "user:tools_executed" not in ctx.state
    assert ctx.state["investigated_files"] == []
    assert "user:investigated_files" not in ctx.state
    assert ctx.state["search_queries"] == []
    assert "user:search_queries" not in ctx.state


@pytest.mark.anyio
async def test_before_model_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {"active_tier": "free"}
    ctx.agent.model = "gemini-3.5-flash-lite"

    req = MagicMock()
    req.contents = "test content"
    req.model = "gemini-3.5-flash-lite"

    mock_check = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "check_and_wait", mock_check)

    res = await before_model_callback(ctx, req)
    assert res is None
    assert "prompt_tokens" in ctx.state
    assert ctx.state.get("active_model") == "gemini-3.5-flash-lite"
    mock_check.assert_awaited_once_with(
        model="gemini-3.5-flash-lite",
        estimated_tokens=ctx.state["prompt_tokens"],
        tier="free",
    )
    assert getattr(req, "_rate_limit_checked", False) is True


@pytest.mark.anyio
async def test_before_model_callback_uses_shared_client(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {"active_tier": "paid"}

    req = MagicMock()
    req.contents = "some pr code content"
    req.model = "gemini-3.8-flash"

    mock_check = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "check_and_wait", mock_check)

    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.total_tokens = 321
    mock_client.models.count_tokens.return_value = mock_resp

    import webhook_agent.core.loop_helpers as loop_helpers

    monkeypatch.setattr(loop_helpers, "get_shared_genai_client", lambda: mock_client)

    res = await before_model_callback(ctx, req)
    assert res is None
    assert ctx.state.get("prompt_tokens") == 321
    assert getattr(req, "_rate_limit_checked", False) is True
    mock_client.models.count_tokens.assert_called_once_with(
        model="gemini-3.8-flash", contents="some pr code content"
    )
    mock_check.assert_awaited_once_with(
        model="gemini-3.8-flash",
        estimated_tokens=321,
        tier="paid",
    )


@pytest.mark.anyio
async def test_before_model_callback_skips_count_tokens_on_empty_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {"active_tier": "paid"}

    req = MagicMock()
    req.contents = []
    req.model = "gemini-3.8-flash"

    mock_check = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "check_and_wait", mock_check)

    mock_client = MagicMock()
    monkeypatch.setattr(
        "webhook_agent.core.loop_helpers.get_shared_genai_client", lambda: mock_client
    )

    res = await before_model_callback(ctx, req)
    assert res is None
    mock_client.models.count_tokens.assert_not_called()
    mock_check.assert_awaited_once_with(
        model="gemini-3.8-flash",
        estimated_tokens=750,
        tier="paid",
    )


def test_count_tokens_exact_skips_empty_and_passes_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from webhook_agent.core.agent_definition import count_tokens_exact

    mock_client = MagicMock()
    mock_resp = MagicMock()
    mock_resp.total_tokens = 12
    mock_client.models.count_tokens.return_value = mock_resp

    monkeypatch.setattr(
        "webhook_agent.core.agent_definition.get_shared_genai_client", lambda: mock_client
    )

    assert count_tokens_exact([]) == 0
    assert count_tokens_exact("") == 0
    mock_client.models.count_tokens.assert_not_called()

    assert count_tokens_exact("hello world", model_name="gemini-3.8-flash") == 12
    mock_client.models.count_tokens.assert_called_once_with(
        model="gemini-3.8-flash",
        contents="hello world",
    )


@pytest.mark.anyio
async def test_before_model_callback_resolves_model_from_agent_model_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {"active_tier": "paid"}
    agent_model_mock = MagicMock()
    agent_model_mock.model = "gemini-3.5-flash"
    ctx.agent.model = agent_model_mock

    req = MagicMock()
    req.contents = "sample content"
    req.model = None

    mock_check = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "check_and_wait", mock_check)

    res = await before_model_callback(ctx, req)
    assert res is None
    assert ctx.state.get("active_model") == "gemini-3.5-flash"
    mock_check.assert_awaited_once_with(
        model="gemini-3.5-flash",
        estimated_tokens=ctx.state["prompt_tokens"],
        tier="paid",
    )


@pytest.mark.anyio
async def test_after_model_callback(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {"active_model": "gemini-3.5-flash-lite"}

    resp = MagicMock()
    resp.usage_metadata.total_token_count = 125
    resp.usage_metadata.prompt_token_count = 100
    resp.usage_metadata.candidates_token_count = 25

    mock_record = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "record_actual_tokens", mock_record)

    res = await after_model_callback(ctx, resp)
    assert res is None
    assert ctx.state.get("total_tokens") == 125
    assert ctx.state.get("prompt_tokens") == 100
    assert ctx.state.get("candidates_tokens") == 25
    mock_record.assert_awaited_once_with(
        model="gemini-3.5-flash-lite",
        actual_tokens=125,
    )


@pytest.mark.anyio
async def test_after_model_callback_with_explicit_thoughts(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {
        "user:active_model": "gemini-3.5-flash-lite",
        "user:repo_full_name": "test-org/test-repo",
        "user:pr_number": 474,
        "user:active_tier": "paid",
    }

    resp = MagicMock()
    resp.usage_metadata.total_token_count = 175
    resp.usage_metadata.prompt_token_count = 100
    resp.usage_metadata.candidates_token_count = 25
    resp.usage_metadata.thoughts_token_count = 50

    mock_record = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "record_actual_tokens", mock_record)

    res = await after_model_callback(ctx, resp)
    assert res is None
    assert ctx.state.get("total_tokens") == 175
    assert ctx.state.get("prompt_tokens") == 100
    assert ctx.state.get("candidates_tokens") == 25
    assert ctx.state.get("thoughts_tokens") == 50
    mock_record.assert_awaited_once_with(
        model="gemini-3.5-flash-lite",
        actual_tokens=175,
    )


@pytest.mark.anyio
async def test_after_model_callback_reconciles_missing_thoughts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {
        "active_model": "gemini-3.5-flash-lite",
        "repo_full_name": "test-org/test-repo",
        "pr_number": 474,
        "active_tier": "paid",
    }

    # usage_metadata where total (195) exceeds prompt (100) + candidates (25) by 70, but thoughts is not set
    resp = MagicMock()
    resp.usage_metadata.total_token_count = 195
    resp.usage_metadata.prompt_token_count = 100
    resp.usage_metadata.candidates_token_count = 25
    resp.usage_metadata.thoughts_token_count = 0
    resp.usage_metadata.thought_tokens = 0
    resp.usage_metadata.reasoning_tokens = 0

    mock_record = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "record_actual_tokens", mock_record)

    with caplog.at_level(logging.INFO):
        res = await after_model_callback(ctx, resp)

    assert res is None
    assert ctx.state.get("total_tokens") == 195
    assert ctx.state.get("prompt_tokens") == 100
    assert ctx.state.get("candidates_tokens") == 25
    # Automatically reconciled to 70
    assert ctx.state.get("thoughts_tokens") == 70

    # Verify structured log
    token_records = [r for r in caplog.records if "[LLM Token Usage]" in r.getMessage()]
    assert len(token_records) == 1
    fields = getattr(token_records[0], "json_fields", {})
    assert fields.get("total_tokens") == 195
    assert fields.get("prompt_tokens") == 100
    assert fields.get("candidates_tokens") == 25
    assert fields.get("thoughts_tokens") == 70
    assert fields.get("repo") == "test-org/test-repo"
    assert fields.get("item_id") == "474"
    assert fields.get("tier") == "paid"
    assert fields.get("cache_name") is None
    assert not any("after_model_callback: recorded" in r.getMessage() for r in caplog.records)
    assert not any("Context Cache HIT" in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
async def test_after_model_callback_includes_cache_name_without_duplicate_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cache name is attached to [LLM Token Usage] without duplicate cache/recorded log lines."""
    import logging
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.state = {"active_model": "gemini-3.5-flash", "repo_full_name": "org/r", "pr_number": 9}
    resp = MagicMock()
    resp.usage_metadata.total_token_count = 200
    resp.usage_metadata.prompt_token_count = 150
    resp.usage_metadata.candidates_token_count = 50
    resp.usage_metadata.cached_content_token_count = 100
    resp.usage_metadata.thoughts_token_count = 0
    resp.usage_metadata.thought_tokens = 0
    resp.usage_metadata.reasoning_tokens = 0
    resp.cache_metadata.cache_name = "cachedContents/cache-xyz"
    monkeypatch.setattr(rpm_waiter, "record_actual_tokens", AsyncMock())

    with caplog.at_level(logging.DEBUG):
        await after_model_callback(ctx, resp)

    token_records = [r for r in caplog.records if "[LLM Token Usage]" in r.getMessage()]
    assert len(token_records) == 1
    assert token_records[0].json_fields["cache_name"] == "cachedContents/cache-xyz"
    assert token_records[0].json_fields["item_id"] == "9"
    assert not any("Context Cache" in r.getMessage() for r in caplog.records)
    assert not any("after_model_callback: recorded" in r.getMessage() for r in caplog.records)


@pytest.mark.anyio
async def test_before_tool_callback_sanitization() -> None:
    tool = MagicMock()
    args = {"pr_number": "42"}
    ctx = MagicMock()

    res = await before_tool_callback(tool, args, ctx)
    assert res is None
    assert args["pr_number"] == 42


@pytest.mark.anyio
async def test_on_tool_error_callback() -> None:
    tool = MagicMock()
    tool.name = "read_file"
    args = {"file_path": "main.py"}
    ctx = MagicMock()
    ctx.state = {}

    err = Exception("429 RESOURCE_EXHAUSTED")
    res = await on_tool_error_callback(tool, args, ctx, err)
    assert res is not None
    assert res["success"] is False
    assert "temporary limit or error" in res["detail"]


@pytest.mark.anyio
async def test_on_tool_error_callback_generic_exception() -> None:
    tool = MagicMock()
    tool.name = "read_file"
    args = {"file_path": "main.py"}
    ctx = MagicMock()
    ctx.state = {}

    err = ValueError("Permission denied")
    res = await on_tool_error_callback(tool, args, ctx, err)
    assert res is not None
    assert "error" in res
    assert "Tool 'read_file' raised an error: Permission denied" in res["error"]


@pytest.mark.anyio
async def test_on_tool_error_callback_bubbles_abort_agent_execution() -> None:
    from webhook_agent.core.cancellation import AbortAgentExecution

    tool = MagicMock()
    tool.name = "review"
    args = {"pr_number": 123}
    ctx = MagicMock()
    ctx.state = {}

    err = AbortAgentExecution("PR is closed")
    res = await on_tool_error_callback(tool, args, ctx, err)
    assert res is None


@pytest.mark.anyio
async def test_before_tool_callback_detailed_validation_error() -> None:
    tool = MagicMock()
    tool.name = "get_issue"
    args = {"number": -5}
    ctx = MagicMock()
    ctx.state = {}

    res = await before_tool_callback(tool, args, ctx)
    assert res is not None
    assert "error" in res
    assert "Tool 'get_issue' argument validation failed" in res["error"]
    assert "Field 'number'" in res["error"]


@pytest.mark.anyio
async def test_before_tool_callback_allow_multiple_tools() -> None:
    from webhook_agent.core.policy import Mode

    tool = MagicMock()
    tool.name = "review"
    args1 = {"pr_number": 1, "body": "{}"}
    ctx = MagicMock()
    ctx.state = {"agent_mode": Mode.FORMAL_AUDIT}

    res1 = await before_tool_callback(tool, args1, ctx)
    assert res1 is None

    tool2 = MagicMock()
    tool2.name = "read_file"
    args2 = {"file_path": "main.py"}
    res2 = await before_tool_callback(tool2, args2, ctx)
    assert res2 is None


@pytest.mark.anyio
async def test_on_tool_error_callback_rate_limit() -> None:
    tool = MagicMock()
    tool.name = "read_file"
    args = {"path": "main.py"}
    ctx = MagicMock()

    err = Exception("429 RESOURCE_EXHAUSTED")
    res = await on_tool_error_callback(tool, args, ctx, err)
    assert res is not None
    assert res["success"] is False
    assert "temporary limit or error" in res["detail"]


@pytest.mark.anyio
async def test_after_tool_callback_string_under_limit() -> None:
    tool = MagicMock()
    tool.name = "read_file"
    args = {"path": "main.py"}
    ctx = MagicMock()
    ctx.state = {}

    short_response = "short content"
    res = await after_tool_callback(tool, args, ctx, short_response)
    assert res == short_response


@pytest.mark.anyio
async def test_after_tool_callback_string_truncation() -> None:
    tool = MagicMock()
    tool.name = "read_file"
    args = {"path": "large_file.py"}
    ctx = MagicMock()
    ctx.state = {}

    long_response = "A" * 50000
    res = await after_tool_callback(tool, args, ctx, long_response)
    assert isinstance(res, str)
    assert res == long_response


@pytest.mark.anyio
async def test_after_tool_callback_dict_truncation() -> None:
    tool = MagicMock()
    tool.name = "get_diff"
    args = {"pr_number": 42}
    ctx = MagicMock()
    ctx.state = {}

    dict_response = {
        "status": "ok",
        "diff": "B" * 50000,
    }
    res = await after_tool_callback(tool, args, ctx, dict_response)
    assert isinstance(res, dict)
    assert res == dict_response


def test_resilient_token_extraction_variants() -> None:
    """Verify _extract_total_tokens and _extract_cached_tokens handle all SDK and dict formats."""
    resp1 = MagicMock()
    resp1.usage_metadata.total_token_count = 1000
    resp1.usage_metadata.cached_content_token_count = 800
    assert _extract_total_tokens(resp1) == 1000
    assert _extract_cached_tokens(resp1) == 800

    resp2 = MagicMock()
    resp2.usage_metadata.total_token_count = 2000
    del resp2.usage_metadata.cached_content_token_count
    resp2.usage_metadata.cached_tokens = None
    resp2.usage_metadata.cache_tokens_details.cached_tokens = 1500
    assert _extract_total_tokens(resp2) == 2000
    assert _extract_cached_tokens(resp2) == 1500

    resp3 = MagicMock()
    resp3.usage_metadata = {
        "total_token_count": 3000,
        "cached_content_token_count": 2500,
    }
    assert _extract_total_tokens(resp3) == 3000
    assert _extract_cached_tokens(resp3) == 2500

    resp4 = MagicMock()
    resp4.usage_metadata = {
        "total_token_count": 4000,
        "cache_tokens_details": {"cached_tokens": 3500},
    }
    assert _extract_total_tokens(resp4) == 4000
    assert _extract_cached_tokens(resp4) == 3500

    resp5 = MagicMock()
    resp5.usage_metadata = None
    assert _extract_total_tokens(resp5) == 0
    assert _extract_cached_tokens(resp5) == 0


@pytest.mark.anyio
async def test_after_model_callback_falls_back_to_cache_metadata() -> None:
    """Verify that after_model_callback confirms cache reuse via cache_metadata if tokens omitted."""
    ctx = MagicMock()
    ctx.state = {"active_model": "gemini-3.5-flash-lite"}

    resp = MagicMock()
    resp.usage_metadata = None
    resp.cache_metadata.cache_name = (
        "projects/123/locations/us-central1/cachedContents/test-cache-id"
    )
    resp.content = None

    await after_model_callback(ctx, resp)

    assert (
        ctx.state.get("active_cache_name")
        == "projects/123/locations/us-central1/cachedContents/test-cache-id"
    )


@pytest.mark.anyio
async def test_before_tool_callback_pydantic_validation_success() -> None:
    """Valid arguments are sanitized and coerced by Pydantic gate."""
    tool = MagicMock()
    tool.name = "get_issue"
    args = {"issue_number": "50", "include_diff": False}
    ctx = MagicMock()
    ctx.state = {}

    res = await before_tool_callback(tool, args, ctx)
    assert res is None
    # issue_number aliased to number, string coerced to int
    assert args["number"] == 50
    assert "get_issue" in ctx.state["tools_executed"]


@pytest.mark.anyio
async def test_before_tool_callback_pydantic_validation_failure() -> None:
    """Invalid arguments return an error dict to short-circuit execution safely."""
    tool = MagicMock()
    tool.name = "read_file"
    args = {}  # Missing required file_path
    ctx = MagicMock()
    ctx.state = {}

    res = await before_tool_callback(tool, args, ctx)
    assert res is not None
    assert "error" in res
    assert "Tool 'read_file' argument validation failed" in res["error"]


def test_format_tool_args_for_logging() -> None:
    """_format_tool_args_for_logging retains values, redacts sensitive keys, and truncates long strings."""
    from webhook_agent.core.callbacks import _format_tool_args_for_logging

    args = {
        "file_path": "src/webhook_agent/worker.py",
        "pattern": "def main",
        "keyword": "test_circuit_breaker",
        "github_token": "ghp_secret12345",
        "api_key": "AIzaSySecret",
        "apiKey": "AIzaSyCamel",
        "huge_content": "X" * 300,
    }
    formatted = _format_tool_args_for_logging(args, max_val_len=50)
    assert formatted["file_path"] == "src/webhook_agent/worker.py"
    assert formatted["pattern"] == "def main"
    assert formatted["keyword"] == "test_circuit_breaker"
    assert formatted["github_token"] == "[REDACTED]"
    assert formatted["api_key"] == "[REDACTED]"
    assert formatted["apiKey"] == "[REDACTED]"
    assert formatted["huge_content"].startswith("'")
    assert "[truncated" in formatted["huge_content"]


@pytest.mark.anyio
async def test_before_tool_callback_logs_real_arguments(caplog: pytest.LogCaptureFixture) -> None:
    """before_tool_callback logs the actual tool arguments rather than just keys."""
    import logging

    tool = MagicMock()
    tool.name = "read_file"
    args = {"file_path": "src/webhook_agent/worker.py", "ref": "main"}
    ctx = MagicMock()
    ctx.state = {}

    with caplog.at_level(logging.DEBUG):
        await before_tool_callback(tool, args, ctx)

    assert any(
        "read_file" in record.message and "src/webhook_agent/worker.py" in record.message
        for record in caplog.records
    )


# --- Tests for new model thoughts logging helpers ---


def test_is_model_thoughts_logging_enabled_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """_is_model_thoughts_logging_enabled returns True when env var not set (default is '1')."""
    from webhook_agent.core.callbacks import _is_model_thoughts_logging_enabled

    monkeypatch.delenv("LOG_MODEL_THOUGHTS", raising=False)
    assert _is_model_thoughts_logging_enabled() is True


@pytest.mark.parametrize(
    "value,expected",
    [
        ("1", True),
        ("true", True),
        ("yes", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("", False),
        ("random", False),
    ],
)
def test_is_model_thoughts_logging_enabled_values(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    """_is_model_thoughts_logging_enabled handles various truthy/falsy values."""
    from webhook_agent.core.callbacks import _is_model_thoughts_logging_enabled

    monkeypatch.setenv("LOG_MODEL_THOUGHTS", value)
    assert _is_model_thoughts_logging_enabled() is expected


def test_extract_thoughts_from_response_with_thought_attribute() -> None:
    """_extract_thoughts_from_response extracts content from 'thought' attribute."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_thoughts_from_response

    resp = MagicMock()
    part = MagicMock()
    part.thought = "This is my reasoning process"
    part.text = None
    resp.content.parts = [part]

    result = _extract_thoughts_from_response(resp)
    assert result == "This is my reasoning process"


def test_extract_thoughts_from_response_with_thought_signature() -> None:
    """_extract_thoughts_from_response extracts content from parts with thought_signature."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_thoughts_from_response

    resp = MagicMock()
    part = MagicMock()
    part.thought = None
    part.text = "Let me think about this step by step"
    part.thought_signature = "signature"
    resp.content.parts = [part]

    result = _extract_thoughts_from_response(resp)
    assert result == "Let me think about this step by step"


def test_extract_thoughts_from_response_multiple_parts() -> None:
    """_extract_thoughts_from_response concatenates multiple thought parts."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_thoughts_from_response

    resp = MagicMock()
    part1 = MagicMock()
    part1.thought = "First thought"
    part1.text = None
    part2 = MagicMock()
    part2.thought = None
    part2.text = "Second thought"
    part2.thought_signature = "sig"
    part3 = MagicMock()
    part3.thought = "Third thought"
    part3.text = None
    resp.content.parts = [part1, part2, part3]

    result = _extract_thoughts_from_response(resp)
    assert result == "First thought\nSecond thought\nThird thought"


def test_extract_thoughts_from_response_no_thoughts() -> None:
    """_extract_thoughts_from_response returns empty string when no thoughts present."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_thoughts_from_response

    resp = MagicMock()
    part = MagicMock()
    part.thought = None
    part.text = "Regular response text"
    # Explicitly remove thought_signature attribute so hasattr returns False
    del part.thought_signature
    resp.content.parts = [part]

    result = _extract_thoughts_from_response(resp)
    assert result == ""


def test_extract_thoughts_from_response_no_content() -> None:
    """_extract_thoughts_from_response handles missing content gracefully."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_thoughts_from_response

    resp = MagicMock()
    resp.content = None

    result = _extract_thoughts_from_response(resp)
    assert result == ""


def test_extract_response_text_regular_text() -> None:
    """_extract_response_text extracts regular response text (non-thought)."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_response_text

    resp = MagicMock()
    part = MagicMock()
    part.text = "This is the actual response"
    # Explicitly remove thought_signature attribute so hasattr returns False
    del part.thought_signature
    resp.content.parts = [part]

    result = _extract_response_text(resp)
    assert result == "This is the actual response"


def test_extract_response_text_excludes_thoughts() -> None:
    """_extract_response_text excludes parts with thought_signature."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_response_text

    resp = MagicMock()
    part1 = MagicMock()
    part1.text = "This is a thought"
    part1.thought_signature = "sig"
    part2 = MagicMock()
    part2.text = "This is the actual response"
    # Explicitly remove thought_signature attribute so hasattr returns False
    del part2.thought_signature
    resp.content.parts = [part1, part2]

    result = _extract_response_text(resp)
    assert result == "This is the actual response"


def test_extract_response_text_multiple_regular_parts() -> None:
    """_extract_response_text concatenates multiple regular response parts."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_response_text

    resp = MagicMock()
    part1 = MagicMock()
    part1.text = "First part"
    del part1.thought_signature
    part2 = MagicMock()
    part2.text = "Second part"
    del part2.thought_signature
    resp.content.parts = [part1, part2]

    result = _extract_response_text(resp)
    assert result == "First part\nSecond part"


def test_extract_response_text_no_content() -> None:
    """_extract_response_text handles missing content gracefully."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import _extract_response_text

    resp = MagicMock()
    resp.content = None

    result = _extract_response_text(resp)
    assert result == ""


def test_extract_thoughts_and_response_text_with_real_genai_parts() -> None:
    """Real google.genai.types.Part objects separate boolean thought=True parts from visible text."""
    from types import SimpleNamespace

    from google.genai import types as genai_types

    from webhook_agent.core.callbacks import (
        _extract_response_text,
        _extract_thoughts_from_response,
    )

    thought_part = genai_types.Part(text="Step 1: inspect timeout handling.", thought=True)
    visible_part = genai_types.Part(text="All checks passed.", thought=None)
    signed_visible_part = genai_types.Part(
        text="Final verdict ready.",
        thought=None,
        thought_signature=b"opaque-replay-token",
    )
    resp = SimpleNamespace(
        content=genai_types.Content(
            role="model",
            parts=[thought_part, visible_part, signed_visible_part],
        )
    )

    thoughts = _extract_thoughts_from_response(resp)  # type: ignore[arg-type]
    response_text = _extract_response_text(resp)  # type: ignore[arg-type]

    assert thoughts == "Step 1: inspect timeout handling."
    assert response_text == "All checks passed.\nFinal verdict ready."


def test_build_thinking_config_model_families(monkeypatch: pytest.MonkeyPatch) -> None:
    """build_thinking_config selects native thinking_level for Gemini 3+, budget for 2.5, None for Gemma."""
    from google.genai import types as genai_types

    from webhook_agent.core.policy import build_thinking_config

    monkeypatch.delenv("AUDITOR_THINKING_LEVEL", raising=False)
    monkeypatch.delenv("AUDITOR_THINKING_BUDGET", raising=False)

    g3 = build_thinking_config("gemini-3.5-flash-lite")
    assert g3 is not None
    assert g3.include_thoughts is True
    assert g3.thinking_level == genai_types.ThinkingLevel.MEDIUM
    assert g3.thinking_budget is None

    g3_conv = build_thinking_config("gemini-3.5-flash-lite", conversational=True)
    assert g3_conv is not None
    assert g3_conv.thinking_level == genai_types.ThinkingLevel.LOW
    assert g3_conv.thinking_budget is None

    g25 = build_thinking_config("gemini-2.5-pro")
    assert g25 is not None
    assert g25.include_thoughts is True
    assert g25.thinking_budget == 4096
    assert g25.thinking_level is None

    assert build_thinking_config("gemma-4-31b-it") is None

    # Invalid env value falls back to MEDIUM cleanly
    monkeypatch.setenv("AUDITOR_THINKING_LEVEL", "INVALID")
    g3_fallback = build_thinking_config("gemini-3.5-flash-lite")
    assert g3_fallback is not None
    assert g3_fallback.thinking_level == genai_types.ThinkingLevel.MEDIUM

    # Full Flash/Pro models default to HIGH thinking level when env unset
    monkeypatch.delenv("AUDITOR_THINKING_LEVEL", raising=False)
    g3_flash = build_thinking_config("gemini-3.7-flash")
    assert g3_flash is not None
    assert g3_flash.thinking_level == genai_types.ThinkingLevel.HIGH
    assert g3_flash.include_thoughts is True

    g3_flash_conv = build_thinking_config("gemini-3.7-flash", conversational=True)
    assert g3_flash_conv is not None
    assert g3_flash_conv.thinking_level == genai_types.ThinkingLevel.LOW


@pytest.mark.anyio
async def test_before_tool_callback_create_issue_gating_blocks_when_disallowed() -> None:
    """before_tool_callback blocks issue mutation tools outside issue/discussion modes."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    for tool_name in ("create_issue", "update_issue", "close_issue"):
        tool = MagicMock()
        tool.name = tool_name
        args = (
            {"number": 1}
            if tool_name == "close_issue"
            else (
                {
                    "number": 1,
                    "area": "Other",
                    "impact": "Cosmetic / minor",
                    "what_happened": "Did X",
                    "expected": "Should do Y",
                }
                if tool_name == "update_issue"
                else {
                    "title": "Bug report",
                    "area": "Other",
                    "impact": "Cosmetic / minor",
                    "what_happened": "Did X",
                    "expected": "Should do Y",
                }
            )
        )
        ctx = MagicMock()
        ctx.state = {"agent_mode": Mode.FORMAL_AUDIT}

        res = await before_tool_callback(tool, args, ctx)
        assert res is not None
        assert "error" in res
        assert "not permitted in mode" in res["error"]


@pytest.mark.anyio
async def test_before_tool_callback_create_issue_allows_when_permitted() -> None:
    """before_tool_callback allows issue mutation tools in ISSUE_TRIAGE and GENERAL_PAIR_PROGRAMMING."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    for mode in (Mode.ISSUE_TRIAGE, Mode.GENERAL_PAIR_PROGRAMMING):
        for tool_name, args in (
            (
                "create_issue",
                {
                    "title": "Bug report",
                    "area": "Other",
                    "impact": "Cosmetic / minor",
                    "what_happened": "Did X",
                    "expected": "Should do Y",
                },
            ),
            (
                "update_issue",
                {
                    "number": 1,
                    "area": "Other",
                    "impact": "Cosmetic / minor",
                    "what_happened": "Did X",
                    "expected": "Should do Y",
                },
            ),
            ("close_issue", {"number": 1}),
        ):
            tool = MagicMock()
            tool.name = tool_name
            ctx = MagicMock()
            ctx.state = {"agent_mode": mode}

            res = await before_tool_callback(tool, dict(args), ctx)
            assert res is None


@pytest.mark.anyio
async def test_before_tool_callback_typed_review_tools_gated_by_mode() -> None:
    """submit_initial_review and submit_sync_review require FORMAL_AUDIT mode."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    for tool_name in ["submit_initial_review", "submit_sync_review"]:
        tool = MagicMock()
        tool.name = tool_name
        args = {"report": {}}
        ctx = MagicMock()
        ctx.state = {"agent_mode": Mode.THREAD_COLLAB}

        res = await before_tool_callback(tool, args, ctx)
        assert res is not None
        assert "error" in res
        assert "Only permitted in mode 'formal_audit'" in res["error"]


@pytest.mark.anyio
async def test_before_tool_callback_typed_review_tools_investigation_gate() -> None:
    """submit_initial_review and submit_sync_review enforce Mandatory Investigation Gate."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    for tool_name in ["submit_initial_review", "submit_sync_review"]:
        tool = MagicMock()
        tool.name = tool_name
        args = {"report": {}}
        ctx = MagicMock()
        ctx.state = {
            "agent_mode": Mode.FORMAL_AUDIT,
            "is_code_audit": True,
            "tools_executed": ["list_dir"],  # list_dir does not satisfy investigation gate
        }

        res = await before_tool_callback(tool, args, ctx)
        assert res is not None
        assert "error" in res
        assert "Mandatory Investigation Gate" in res["error"]


@pytest.mark.anyio
async def test_before_tool_callback_always_blocks_uninvestigated_code_review(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Even if legacy single-turn env/state flags are set, code review tools are blocked until read_file or search_files runs."""
    import logging
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    monkeypatch.setenv("ENABLE_SINGLE_TURN_REVIEW", "1")

    for tool_name in ["submit_initial_review", "submit_sync_review", "review"]:
        caplog.clear()
        tool = MagicMock()
        tool.name = tool_name
        args = {"pr_number": 42, "body": "{}"} if tool_name == "review" else {"report": {}}
        ctx = MagicMock()
        ctx.state = {
            "agent_mode": Mode.FORMAL_AUDIT,
            "is_code_audit": True,
            "single_turn_review": True,
            "tools_executed": [],  # Zero prior tools executed
        }

        with caplog.at_level(logging.INFO):
            res = await before_tool_callback(tool, args, ctx)
        assert res is not None
        assert "error" in res
        assert "Mandatory Investigation Gate" in res["error"]
        gate_records = [
            r
            for r in caplog.records
            if getattr(r, "json_fields", {}).get("event_type") == "investigation_gate_blocked"
        ]
        assert len(gate_records) == 1
        assert gate_records[0].json_fields["tool"] == tool_name
        assert f"{tool_name}()" in gate_records[0].getMessage()


@pytest.mark.anyio
async def test_after_model_callback_avoids_truncated_gemini3_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """When state has no active_model, after_model_callback falls back to model_version or registry default, never 'gemini-3'."""
    import logging
    from unittest.mock import AsyncMock

    from webhook_agent.models.rate_limiter import rpm_waiter

    ctx = MagicMock()
    ctx.agent = None
    ctx.state = {}

    resp = MagicMock()
    resp.model_version = "gemini-3.1-flash-lite"
    resp.usage_metadata.total_token_count = 40
    resp.usage_metadata.prompt_token_count = 30
    resp.usage_metadata.candidates_token_count = 10
    resp.usage_metadata.thoughts_token_count = 0

    mock_record = AsyncMock()
    monkeypatch.setattr(rpm_waiter, "record_actual_tokens", mock_record)

    with caplog.at_level(logging.INFO):
        await after_model_callback(ctx, resp)

    token_records = [r for r in caplog.records if "[LLM Token Usage]" in r.getMessage()]
    assert len(token_records) == 1
    assert token_records[0].json_fields["model"] == "gemini-3.1-flash-lite"
    mock_record.assert_awaited_once_with(model="gemini-3.1-flash-lite", actual_tokens=40)


@pytest.mark.anyio
async def test_before_tool_callback_blocks_list_dir_only_code_review() -> None:
    """list_dir alone does not satisfy the Mandatory Investigation Gate for code audits."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    tool = MagicMock()
    tool.name = "submit_initial_review"
    args = {"report": {}}
    ctx = MagicMock()
    ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": True,
        "tools_executed": ["list_dir"],
    }

    res = await before_tool_callback(tool, args, ctx)
    assert res is not None
    assert "error" in res
    assert "Mandatory Investigation Gate" in res["error"]


def _complete_report() -> dict[str, object]:
    """Return a minimal review report payload satisfying Sections 5-8 completeness."""
    return {
        "risks_and_edge_cases": [{"risk": "Mocked test boundary assumed representative."}],
        "verified_invariants": ["src/a.py:10: `def fn():` validated"],
        "semantic_invariants": ["Preserve strict review gate invariants."],
        "context_gaps": ["Offline unit-test verification only; live GitHub API not called."],
    }


@pytest.mark.anyio
async def test_before_tool_callback_enforces_multi_file_coverage_and_cross_file_check() -> None:
    """Code audits must inspect modified source files and verify cross-file callers/tests."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    ctx = MagicMock()
    ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": True,
        "tools_executed": [],
        "investigated_files": [],
        "search_queries": [],
        "deterministic_changed_files": ["src/a.py", "src/b.py", "src/c.py", "tests/unit/test_a.py"],
    }

    search_tool = MagicMock()
    search_tool.name = "search_files"
    assert await before_tool_callback(search_tool, {"pattern": "verify_secret"}, ctx) is None

    submit_tool = MagicMock()
    submit_tool.name = "submit_initial_review"

    # Only search_files ran — 0/3 modified source files read -> blocked
    valid_submit_args = {"pr_number": 42, "report": _complete_report()}
    blocked_search_only = await before_tool_callback(submit_tool, valid_submit_args, ctx)
    assert blocked_search_only is not None
    assert "0/3 inspected" in blocked_search_only["error"]

    # Reading 1 of 3 modified source files is still insufficient
    read_tool = MagicMock()
    read_tool.name = "read_file"
    assert await before_tool_callback(read_tool, {"file_path": "./src/a.py"}, ctx) is None
    blocked_partial = await before_tool_callback(submit_tool, valid_submit_args, ctx)
    assert blocked_partial is not None
    assert "1/3 inspected" in blocked_partial["error"]
    assert "src/b.py" in blocked_partial["error"]

    # Read remaining two modified source files -> search_queries + 3/3 reads satisfies gate
    assert await before_tool_callback(read_tool, {"file_path": "src/b.py"}, ctx) is None
    assert await before_tool_callback(read_tool, {"file_path": "src/c.py"}, ctx) is None
    assert await before_tool_callback(submit_tool, valid_submit_args, ctx) is None


@pytest.mark.anyio
async def test_before_tool_callback_requires_cross_file_check_after_reading_changed_files() -> None:
    """Reading only the modified source files without search_files or external file is blocked."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    ctx = MagicMock()
    ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": True,
        "tools_executed": ["read_file"],
        "investigated_files": ["src/a.py", "src/b.py"],
        "search_queries": [],
        "deterministic_changed_files": ["src/a.py", "src/b.py"],
    }

    submit_tool = MagicMock()
    submit_tool.name = "submit_initial_review"
    valid_submit_args = {"pr_number": 42, "report": _complete_report()}
    blocked = await before_tool_callback(submit_tool, valid_submit_args, ctx)
    assert blocked is not None
    assert "cross-file callers" in blocked["error"]

    # Inspecting an external test/caller file satisfies the cross-file requirement
    read_tool = MagicMock()
    read_tool.name = "read_file"
    assert await before_tool_callback(read_tool, {"file_path": "tests/unit/test_a.py"}, ctx) is None
    assert await before_tool_callback(submit_tool, valid_submit_args, ctx) is None


@pytest.mark.anyio
async def test_before_tool_callback_caps_required_reads_at_three_and_allows_docs_only_pr() -> None:
    """Required source reads are capped at 3 for large PRs; test/doc PRs allow single search."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    submit_tool = MagicMock()
    submit_tool.name = "submit_initial_review"

    large_ctx = MagicMock()
    large_ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": True,
        "tools_executed": ["read_file", "search_files"],
        "investigated_files": ["src/f1.py", "src/f2.py", "src/f3.py"],
        "search_queries": ["caller_fn"],
        "deterministic_changed_files": [f"src/f{i}.py" for i in range(1, 6)],
    }
    assert (
        await before_tool_callback(
            submit_tool, {"pr_number": 42, "report": _complete_report()}, large_ctx
        )
        is None
    )

    docs_only_ctx = MagicMock()
    docs_only_ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": True,
        "tools_executed": ["search_files"],
        "investigated_files": [],
        "search_queries": ["docs_ref"],
        "deterministic_changed_files": ["README.md", "tests/unit/test_foo.py"],
    }
    assert (
        await before_tool_callback(
            submit_tool, {"pr_number": 42, "report": _complete_report()}, docs_only_ctx
        )
        is None
    )


@pytest.mark.anyio
async def test_before_tool_callback_blocks_incomplete_sections_5_to_8() -> None:
    """Both submit_initial_review and submit_sync_review must populate Sections 6-8 (risks optional)."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    def _make_ctx(is_code_audit: bool = False) -> MagicMock:
        ctx = MagicMock()
        ctx.state = {
            "agent_mode": Mode.FORMAL_AUDIT,
            "is_code_audit": is_code_audit,
            "tools_executed": ["read_file", "search_files"],
            "investigated_files": ["README.md"],
            "search_queries": ["README"],
            "deterministic_changed_files": ["README.md"],
        }
        return ctx

    scorecard = [
        {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Checked README.md:10."},
        {
            "dimension": "Concurrency & State",
            "status": "N/A",
            "notes": "Docs only; no shared state.",
        },
        {"dimension": "Security & Secrets", "status": "PASS", "notes": "No secrets added."},
        {"dimension": "Contract Integrity", "status": "PASS", "notes": "CLI flags verified."},
        {"dimension": "Test Coverage & Regressions", "status": "N/A", "notes": "Docs update only."},
    ]

    for tool_name in ("submit_initial_review", "submit_sync_review"):
        tool = MagicMock()
        tool.name = tool_name
        base_report: dict[str, object] = (
            {
                "executive_summary": "Updated README docs.",
                "scorecard": scorecard,
                "critical_issues": [],
                "minor_suggestions": [],
            }
            if tool_name == "submit_initial_review"
            else {
                "summary": "Updated README docs.",
                "resolutions": [],
                "scorecard": scorecard,
                "critical_issues": [],
                "minor_suggestions": [],
            }
        )

        # Missing all of Sections 6-8 -> rejected naming every missing required section (risks optional)
        blocked_all = await before_tool_callback(
            tool, {"pr_number": 99, "report": dict(base_report)}, _make_ctx()
        )
        assert blocked_all is not None
        assert "Incomplete Review Sections Gate" in blocked_all["error"]
        for field_name in (
            "verified_invariants",
            "context_gaps",
        ):
            assert field_name in blocked_all["error"]
        assert "do NOT block `APPROVE`" in blocked_all["error"]

        # Lazy placeholder strings must also be rejected
        placeholder_report = {
            **base_report,
            "risks_and_edge_cases": [],
            "verified_invariants": ["N/A"],
            "semantic_invariants": ["None"],
            "context_gaps": ["-"],
        }
        blocked_placeholder = await before_tool_callback(
            tool, {"pr_number": 99, "report": placeholder_report}, _make_ctx()
        )
        assert blocked_placeholder is not None
        assert "Incomplete Review Sections Gate" in blocked_placeholder["error"]

        # Populating Sections 6-7 + context_gaps passes even when risks_and_edge_cases is empty
        valid_empty_risks_report = {**base_report, **_complete_report(), "risks_and_edge_cases": []}
        assert (
            await before_tool_callback(
                tool, {"pr_number": 99, "report": valid_empty_risks_report}, _make_ctx()
            )
            is None
        )

        # Populating Sections 6-7 + unverified_claims (without context_gaps) also satisfies Section 8
        valid_claims_report = {
            **base_report,
            "risks_and_edge_cases": [{"risk": "Assumes CLI binary on PATH."}],
            "verified_invariants": ["README.md:10: `uv run` documented."],
            "semantic_invariants": ["Keep docs aligned with CLI commands."],
            "unverified_claims": ["Interactive shell binding behavior not executed live."],
            "context_gaps": [],
        }
        assert (
            await before_tool_callback(
                tool, {"pr_number": 99, "report": valid_claims_report}, _make_ctx()
            )
            is None
        )


@pytest.mark.anyio
async def test_before_tool_callback_skips_section_gate_without_tracked_state_or_on_legacy_review() -> (
    None
):
    """Section completeness gate only applies to formal submit_* tools in tracked ADK sessions."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    legacy_tool = MagicMock()
    legacy_tool.name = "review"
    tracked_ctx = MagicMock()
    tracked_ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": False,
        "tools_executed": ["read_file"],
        "investigated_files": ["README.md"],
        "search_queries": [],
    }
    assert (
        await before_tool_callback(legacy_tool, {"pr_number": 99, "body": "Clean PR."}, tracked_ctx)
        is None
    )

    submit_tool = MagicMock()
    submit_tool.name = "submit_initial_review"
    untracked_ctx = MagicMock()
    untracked_ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": False,
        "tools_executed": ["read_file"],
    }
    assert (
        await before_tool_callback(submit_tool, {"pr_number": 99, "report": {}}, untracked_ctx)
        is None
    )


@pytest.mark.anyio
async def test_before_tool_callback_blocks_partial_top_of_file_read_missing_hunks() -> None:
    """Reading only lines 1-150 of a modified file must fail Investigation Gate when diff hunks sit later."""
    from unittest.mock import MagicMock

    from webhook_agent.core.callbacks import before_tool_callback
    from webhook_agent.core.policy import Mode

    ctx = MagicMock()
    ctx.state = {
        "agent_mode": Mode.FORMAL_AUDIT,
        "is_code_audit": True,
        "tools_executed": [],
        "investigated_files": [],
        "investigated_file_ranges": {},
        "search_queries": [],
        "deterministic_changed_files": ["src/normalizer.py"],
        "deterministic_changed_lines": {"src/normalizer.py": [491, 911]},
    }

    read_tool = MagicMock()
    read_tool.name = "read_file"
    search_tool = MagicMock()
    search_tool.name = "search_files"
    submit_tool = MagicMock()
    submit_tool.name = "submit_initial_review"

    assert await before_tool_callback(search_tool, {"pattern": "normalize_sync"}, ctx) is None
    assert (
        await before_tool_callback(
            read_tool,
            {"file_path": "src/normalizer.py", "start_line": 1, "max_lines": 150},
            ctx,
        )
        is None
    )

    blocked_first = await before_tool_callback(
        submit_tool, {"pr_number": 77, "report": _complete_report()}, ctx
    )
    assert blocked_first is not None
    assert "491, 911" in blocked_first["error"]

    # Covering line 491 still leaves line 911 uncovered
    assert (
        await before_tool_callback(
            read_tool,
            {"file_path": "src/normalizer.py", "start_line": 485, "max_lines": 20},
            ctx,
        )
        is None
    )
    blocked_second = await before_tool_callback(
        submit_tool, {"pr_number": 77, "report": _complete_report()}, ctx
    )
    assert blocked_second is not None
    assert "911" in blocked_second["error"]
    assert "491" not in blocked_second["error"]

    # Covering line 911 satisfies full hunk coverage
    assert (
        await before_tool_callback(
            read_tool,
            {"file_path": "src/normalizer.py", "start_line": 900, "max_lines": 30},
            ctx,
        )
        is None
    )
    assert (
        await before_tool_callback(
            submit_tool, {"pr_number": 77, "report": _complete_report()}, ctx
        )
        is None
    )


def test_normalize_tool_descriptions_strips_indentation() -> None:
    """_normalize_tool_descriptions cleans indented docstrings in place and returns saved chars."""
    from types import SimpleNamespace

    from webhook_agent.core.callbacks import _normalize_tool_descriptions

    decl = SimpleNamespace(description="Summary line.\n\n    Args:\n        x: value.\n")
    req = SimpleNamespace(
        config=SimpleNamespace(tools=[SimpleNamespace(function_declarations=[decl])])
    )
    saved = _normalize_tool_descriptions(req)  # type: ignore[arg-type]
    assert saved > 0
    assert decl.description == "Summary line.\n\nArgs:\n    x: value."
