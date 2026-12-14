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


def test_sync_review_rejects_unresolved_with_all_pass_and_zero_findings() -> None:
    """submit_sync_review rejects contradictory UNRESOLVED + 5/5 PASS + 0 findings."""
    from unittest.mock import patch

    from webhook_agent.review.schemas import (
        ScorecardItem,
        SyncResolutionItem,
        SyncReviewResponse,
    )
    from webhook_agent.tools.github_tools import submit_sync_review

    ctx = MagicMock()
    ctx.state = {
        "formal_review_eligible": True,
        "repo_full_name": "cgj8702-org/hannibal-hub-agents",
        "skip_investigation_gate": False,
        "deterministic_changed_files": ["src/app.py"],
        "deterministic_diff_text": "--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-old\n+new\n",
    }

    sr = SyncReviewResponse(
        summary="All issues resolved.",
        resolutions=[
            SyncResolutionItem(
                item_description="Missing test",
                status="UNRESOLVED",
                evidence="src/app.py:1 fixed",
                category="SUGGESTION",
            )
        ],
        scorecard=[
            ScorecardItem(dimension="Logic & Boundaries", status="PASS", notes="Clean."),
            ScorecardItem(dimension="Concurrency & State", status="PASS", notes="Clean."),
            ScorecardItem(dimension="Security & Secrets", status="PASS", notes="Clean."),
            ScorecardItem(dimension="Contract Integrity", status="PASS", notes="Clean."),
            ScorecardItem(dimension="Test Coverage & Regressions", status="PASS", notes="Clean."),
        ],
        critical_issues=[],
        minor_suggestions=[],
        verified_invariants=["src/app.py:1: `new`"],
        context_gaps=["Offline unit tests only."],
        verdict="COMMENT",
    )

    with (
        patch(
            "webhook_agent.tools.github_tools._get_repo_full_name",
            return_value="cgj8702-org/hannibal-hub-agents",
        ),
        patch("webhook_agent.tools.github_tools._get_gh_from_ctx") as mock_gh,
    ):
        mock_repo = MagicMock()
        mock_pr = MagicMock()
        mock_pr.state = "open"
        mock_pr.merged = False
        mock_file = MagicMock()
        mock_file.filename = "src/app.py"
        mock_file.patch = "@@ -1 +1 @@\n-old\n+new\n"
        mock_pr.get_files.return_value = [mock_file]
        mock_repo.get_pull.return_value = mock_pr
        mock_gh.return_value.get_repo.return_value = mock_repo

        res = submit_sync_review(ctx, pr_number=1, report=sr)
        assert "Contradictory sync review" in res
