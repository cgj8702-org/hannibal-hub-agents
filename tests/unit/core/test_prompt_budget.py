"""Prompt and tool description budget guardrails."""

from __future__ import annotations

import pytest

from webhook_agent.core.prompts import CONVERSATIONAL_INSTRUCTION, STATIC_REVIEW_INSTRUCTION
from webhook_agent.tools import (
    close_issue,
    create_issue,
    get_issue,
    list_dir,
    read_file,
    resolve_review_thread,
    review,
    search_files,
    submit_initial_review,
    submit_sync_review,
    update_issue,
)
from webhook_agent.tools.search_tools import run_pytest

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]

# ~30% headroom above current baselines so routine wording edits don't churn,
# while unintended prompt or tool-schema bloat fails immediately.
MAX_TOTAL_PREFIX_CHARS = 27_000
MAX_TOOL_DESC_CHARS = 1_000

ALL_TOOLS = (
    read_file,
    search_files,
    list_dir,
    get_issue,
    create_issue,
    update_issue,
    close_issue,
    review,
    submit_initial_review,
    submit_sync_review,
    resolve_review_thread,
    run_pytest,
)


def test_total_prefix_budget() -> None:
    """Aggregate static instruction + tool docstrings must stay within budget."""
    total_tool_chars = sum(len((t.__doc__ or "").strip()) for t in ALL_TOOLS)
    auditor_total = len(STATIC_REVIEW_INSTRUCTION) + total_tool_chars
    conversational_total = len(CONVERSATIONAL_INSTRUCTION) + total_tool_chars
    assert auditor_total <= MAX_TOTAL_PREFIX_CHARS, (
        f"Auditor prefix ({auditor_total} chars) exceeds MAX_TOTAL_PREFIX_CHARS ({MAX_TOTAL_PREFIX_CHARS})"
    )
    assert conversational_total <= MAX_TOTAL_PREFIX_CHARS, (
        f"Conversational prefix ({conversational_total} chars) exceeds MAX_TOTAL_PREFIX_CHARS ({MAX_TOTAL_PREFIX_CHARS})"
    )


def test_per_tool_description_budget() -> None:
    """No single tool docstring may exceed MAX_TOOL_DESC_CHARS."""
    for tool in ALL_TOOLS:
        doc_len = len((tool.__doc__ or "").strip())
        assert doc_len > 0, f"Tool {tool.__name__} has an empty docstring"
        assert doc_len <= MAX_TOOL_DESC_CHARS, (
            f"Tool {tool.__name__} docstring ({doc_len} chars) exceeds MAX_TOOL_DESC_CHARS ({MAX_TOOL_DESC_CHARS})"
        )
