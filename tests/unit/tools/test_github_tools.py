"""Unit tests for GitHub model-callable tools."""

from unittest.mock import MagicMock

import pytest

from webhook_agent.tools.github_tools import close_issue, create_issue, update_issue

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_create_issue_renders_bug_report_markdown() -> None:
    """create_issue renders bug_report.yml fields via render_bug_report_markdown."""
    ctx = MagicMock()
    ctx.state = {"repo_full_name": "cgj8702/test-repo"}
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_issue = MagicMock()
    mock_issue.number = 42
    mock_issue.html_url = "https://github.com/cgj8702/test-repo/issues/42"
    mock_repo.create_issue.return_value = mock_issue
    mock_gh.get_repo.return_value = mock_repo
    ctx.state["gh_client"] = mock_gh

    res = create_issue(
        ctx,
        title="bug(review): lockfile PR downgraded",
        area="Review quality (wrong verdict, bad citation, hallucinated finding)",
        impact="Bot posted something wrong or misleading on a PR",
        what_happened="Downgraded uv.lock PR to COMMENT.",
        expected="APPROVE when all scorecard dimensions pass.",
        link="https://github.com/cgj8702-org/hannibal-hub-agents/pull/614",
    )
    assert "Successfully created issue #42" in res
    call_kwargs = mock_repo.create_issue.call_args.kwargs
    assert call_kwargs["title"] == "bug(review): lockfile PR downgraded"
    assert call_kwargs["labels"] == ["bug"]
    assert "### 🧭 Area" in call_kwargs["body"]
    assert "### 💥 Impact" in call_kwargs["body"]
    assert "### What happened" in call_kwargs["body"]
    assert "### What you expected instead" in call_kwargs["body"]
    assert "### 🔗 Link to the PR, review, or comment" in call_kwargs["body"]


def test_update_issue_rejects_human_authored_issue() -> None:
    """update_issue refuses to edit issues not authored by the bot."""
    ctx = MagicMock()
    ctx.state = {"repo_full_name": "cgj8702/test-repo"}
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_issue = MagicMock()
    mock_issue.user.login = "cgj8702"
    mock_repo.get_issue.return_value = mock_issue
    mock_gh.get_repo.return_value = mock_repo
    ctx.state["gh_client"] = mock_gh

    res = update_issue(
        ctx,
        number=615,
        area="Other",
        impact="Cosmetic / minor",
        what_happened="Updated",
        expected="Expected",
    )
    assert "Only bot-authored issues may be updated" in res
    mock_issue.edit.assert_not_called()


def test_close_issue_allows_bot_authored_issue() -> None:
    """close_issue closes issues authored by hannibal-hub-agents[bot]."""
    ctx = MagicMock()
    ctx.state = {"repo_full_name": "cgj8702/test-repo"}
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_issue = MagicMock()
    mock_issue.number = 615
    mock_issue.html_url = "https://github.com/cgj8702/test-repo/issues/615"
    mock_issue.user.login = "hannibal-hub-agents[bot]"
    mock_repo.get_issue.return_value = mock_issue
    mock_gh.get_repo.return_value = mock_repo
    ctx.state["gh_client"] = mock_gh

    res = close_issue(ctx, number=615, state_reason="not_planned")
    assert "Successfully closed issue #615" in res
    mock_issue.edit.assert_called_once_with(state="closed", state_reason="not_planned")


def test_close_issue_rejects_human_authored_issue() -> None:
    """close_issue refuses to close issues not authored by the bot."""
    ctx = MagicMock()
    ctx.state = {"repo_full_name": "cgj8702/test-repo"}
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_issue = MagicMock()
    mock_issue.user.login = "cgj8702"
    mock_repo.get_issue.return_value = mock_issue
    mock_gh.get_repo.return_value = mock_repo
    ctx.state["gh_client"] = mock_gh

    res = close_issue(ctx, number=615)
    assert "Only bot-authored issues may be closed" in res
    mock_issue.edit.assert_not_called()
