"""Unit tests for fast-path evaluation and base branch merge detection (fast_path.py)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from webhook_agent.review.fast_path import (
    evaluate_dependency_fast_path,
    is_base_branch_merge_sync,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_is_base_branch_merge_sync_spoofed_single_parent_returns_false() -> None:
    """Spoofed single-parent commit with a 'Merge branch' message must return False."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_commit = MagicMock()
    p1 = MagicMock()
    p1.sha = "beforesha000"
    mock_commit.parents = [p1]

    mock_repo.get_commit.return_value = mock_commit
    mock_gh.get_repo.return_value = mock_repo

    payload = {
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "action": "synchronize",
            "before": "beforesha000",
            "after": "headsha123",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
            "commits": [
                {
                    "id": "headsha123",
                    "message": "Merge branch 'main' into feature-x",
                }
            ],
        },
    }

    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is False


def test_is_base_branch_merge_sync_legitimate_merge_returns_true() -> None:
    """Legitimate merge of base branch with matching file blobs returns True."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_commit = MagicMock()
    p1 = MagicMock()
    p1.sha = "basesha456"
    p2 = MagicMock()
    p2.sha = "beforesha000"
    mock_commit.parents = [p1, p2]

    mock_repo.get_commit.return_value = mock_commit
    mock_gh.get_repo.return_value = mock_repo

    mock_base_comp = MagicMock()
    mock_base_comp.status = "identical"

    mock_file = MagicMock()
    mock_file.filename = "src/foo.py"
    mock_file.sha = "blob_abc_123"
    mock_diff_comp = MagicMock()
    mock_diff_comp.files = [mock_file]

    def _compare_side_effect(base: str, head: str) -> MagicMock:
        if base == "main" and head == "basesha456":
            return mock_base_comp
        if base == "beforesha000" and head == "headsha123":
            return mock_diff_comp
        raise AssertionError(f"Unexpected compare call: {base} ... {head}")

    mock_repo.compare.side_effect = _compare_side_effect

    mock_content = MagicMock()
    mock_content.sha = "blob_abc_123"
    mock_repo.get_contents.return_value = mock_content

    payload = {
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "action": "synchronize",
            "before": "beforesha000",
            "after": "headsha123",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
        },
    }

    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is True
    mock_repo.get_contents.assert_called_once_with("src/foo.py", ref="basesha456")


def test_is_base_branch_merge_sync_evil_merge_returns_false() -> None:
    """Evil merge (extra file or modified file differing from base) returns False."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_commit = MagicMock()
    p1 = MagicMock()
    p1.sha = "basesha456"
    p2 = MagicMock()
    p2.sha = "beforesha000"
    mock_commit.parents = [p1, p2]
    mock_repo.get_commit.return_value = mock_commit
    mock_gh.get_repo.return_value = mock_repo

    mock_base_comp = MagicMock()
    mock_base_comp.status = "behind"

    mock_file = MagicMock()
    mock_file.filename = "src/evil.py"
    mock_file.sha = "blob_head_evil"
    mock_diff_comp = MagicMock()
    mock_diff_comp.files = [mock_file]

    def _compare_side_effect(base: str, head: str) -> MagicMock:
        if base == "main" and head == "basesha456":
            return mock_base_comp
        if base == "beforesha000" and head == "headsha123":
            return mock_diff_comp
        raise AssertionError(f"Unexpected compare call: {base} ... {head}")

    mock_repo.compare.side_effect = _compare_side_effect

    mock_content = MagicMock()
    mock_content.sha = "blob_base_clean"
    mock_repo.get_contents.return_value = mock_content

    payload = {
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "action": "synchronize",
            "before": "beforesha000",
            "after": "headsha123",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
        },
    }

    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is False


def test_is_base_branch_merge_sync_over_100_files_returns_false() -> None:
    """Diffs touching > 100 files exceed cap and fail closed (return False)."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_commit = MagicMock()
    p1 = MagicMock()
    p1.sha = "basesha456"
    p2 = MagicMock()
    p2.sha = "beforesha000"
    mock_commit.parents = [p1, p2]
    mock_repo.get_commit.return_value = mock_commit
    mock_gh.get_repo.return_value = mock_repo

    mock_base_comp = MagicMock()
    mock_base_comp.status = "behind"

    mock_diff_comp = MagicMock()
    mock_diff_comp.files = [
        MagicMock(filename=f"src/file_{i}.py", sha=f"sha_{i}") for i in range(101)
    ]

    def _compare_side_effect(base: str, head: str) -> MagicMock:
        if base == "main" and head == "basesha456":
            return mock_base_comp
        if base == "beforesha000" and head == "headsha123":
            return mock_diff_comp
        raise AssertionError(f"Unexpected compare call: {base} ... {head}")

    mock_repo.compare.side_effect = _compare_side_effect

    payload = {
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "action": "synchronize",
            "before": "beforesha000",
            "after": "headsha123",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
        },
    }

    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is False


def test_is_base_branch_merge_sync_api_error_returns_false() -> None:
    """Any GitHub API error fails closed and returns False."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_repo.get_commit.side_effect = RuntimeError("GitHub API connection error")
    mock_gh.get_repo.return_value = mock_repo

    payload = {
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "action": "synchronize",
            "before": "beforesha000",
            "after": "headsha123",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
        },
    }

    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is False


def test_is_base_branch_merge_sync_diverged_base_parent_returns_false() -> None:
    """If base_parent is diverged or ahead of base_ref, returns False."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_commit = MagicMock()
    p1 = MagicMock()
    p1.sha = "roguesha789"
    p2 = MagicMock()
    p2.sha = "beforesha000"
    mock_commit.parents = [p1, p2]
    mock_repo.get_commit.return_value = mock_commit
    mock_gh.get_repo.return_value = mock_repo

    mock_base_comp = MagicMock()
    mock_base_comp.status = "diverged"
    mock_repo.compare.return_value = mock_base_comp

    payload = {
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "action": "synchronize",
            "before": "beforesha000",
            "after": "headsha123",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
        },
    }

    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is False


def test_is_base_branch_merge_sync_single_parent_returns_false() -> None:
    """Commit with < 2 parents returns False."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_commit = MagicMock()
    p1 = MagicMock()
    p1.sha = "prevhead123"
    mock_commit.parents = [p1]

    mock_repo.get_commit.return_value = mock_commit
    mock_gh.get_repo.return_value = mock_repo

    payload = {
        "canonical": "pull_request.synchronize",
        "raw_payload": {
            "action": "synchronize",
            "before": "beforesha000",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
        },
    }

    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is False


def test_is_base_branch_merge_sync_non_synchronize_returns_false() -> None:
    """Verify that non-synchronize PR actions (e.g. opened) return False."""
    mock_gh = MagicMock()
    payload = {
        "canonical": "pull_request.opened",
        "raw_payload": {
            "action": "opened",
            "pull_request": {
                "head": {"ref": "feature-x", "sha": "headsha123"},
                "base": {"ref": "main", "sha": "basesha456"},
            },
        },
    }
    assert is_base_branch_merge_sync(mock_gh, "owner/repo", payload) is False


def test_evaluate_dependency_fast_path_dry_run_or_none() -> None:
    """Verify that dependency fast-path returns False when dry_run=True or pr_number is None."""
    mock_gh = MagicMock()
    assert evaluate_dependency_fast_path(mock_gh, "o/r", {}, {}, {}, None, dry_run=False) is False
    assert evaluate_dependency_fast_path(mock_gh, "o/r", {}, {}, {}, 1, dry_run=True) is False


@patch("webhook_agent.review.fast_path.logger")
def test_evaluate_dependency_fast_path_pure_dependency_approval(mock_logger: MagicMock) -> None:
    """Verify that valid pure-dependency PRs are approved via fast-path submission."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_pr = MagicMock()
    mock_repo.get_pull.return_value = mock_pr
    mock_gh.get_repo.return_value = mock_repo

    payload = {"sender": {"login": "dependabot[bot]"}}
    raw = {
        "changed_files": ["uv.lock"],
        "pr_diff": "diff --git a/uv.lock b/uv.lock\n...",
    }
    pr_data = {"head": {"ref": "dependabot/pip/urllib3-2.0.0"}}

    with (
        patch("webhook_agent.analysis.lockfile_validator.is_pure_dependency_pr", return_value=True),
        patch("webhook_agent.analysis.lockfile_validator.validate_lockfile_diff") as mock_val,
        patch(
            "webhook_agent.review.fast_path._submit_formal_review", return_value=("Approved", True)
        ) as mock_submit,
    ):
        mock_val_res = MagicMock()
        mock_val_res.should_approve = True
        mock_val_res.summary = "Valid lockfile bump"
        mock_val.return_value = mock_val_res

        handled = evaluate_dependency_fast_path(
            gh=mock_gh,
            repo_name="owner/repo",
            payload=payload,
            raw=raw,
            pr_data=pr_data,
            pr_number=42,
            dry_run=False,
        )

        assert handled is True
        mock_submit.assert_called_once()


def test_evaluate_dependency_fast_path_not_approved() -> None:
    """Verify that invalid or suspicious dependency updates are not approved by fast-path."""
    mock_gh = MagicMock()
    payload = {"sender": {"login": "dependabot[bot]"}}
    raw = {
        "changed_files": ["uv.lock"],
        "pr_diff": "diff --git a/uv.lock b/uv.lock\n...",
    }
    pr_data = {"head": {"ref": "dependabot/pip/urllib3-2.0.0"}}

    with (
        patch("webhook_agent.analysis.lockfile_validator.is_pure_dependency_pr", return_value=True),
        patch("webhook_agent.analysis.lockfile_validator.validate_lockfile_diff") as mock_val,
    ):
        mock_val_res = MagicMock()
        mock_val_res.should_approve = False
        mock_val_res.summary = "Suspicious changes"
        mock_val_res.rejection_reason = "Extra files altered"
        mock_val.return_value = mock_val_res

        handled = evaluate_dependency_fast_path(
            gh=mock_gh,
            repo_name="owner/repo",
            payload=payload,
            raw=raw,
            pr_data=pr_data,
            pr_number=42,
            dry_run=False,
        )

        assert handled is False


@patch("webhook_agent.review.fast_path.logger")
def test_evaluate_dependency_fast_path_skipped_submission_logs_skip(
    mock_logger: MagicMock,
) -> None:
    """Verify fast-path logs skipped formal submission rather than claiming approval when submitted=False."""
    mock_gh = MagicMock()
    mock_repo = MagicMock()
    mock_repo.get_pull.return_value = MagicMock()
    mock_gh.get_repo.return_value = mock_repo

    payload = {"sender": {"login": "dependabot[bot]"}}
    raw = {"changed_files": ["uv.lock"], "pr_diff": "diff --git a/uv.lock b/uv.lock\n..."}
    pr_data = {"head": {"ref": "dependabot/uv/pkg-1.0.0", "sha": "abc123"}}

    with (
        patch("webhook_agent.analysis.lockfile_validator.is_pure_dependency_pr", return_value=True),
        patch("webhook_agent.analysis.lockfile_validator.validate_lockfile_diff") as mock_val,
        patch(
            "webhook_agent.review.fast_path._submit_formal_review",
            return_value=("Skipped: review claim already exists", False),
        ),
    ):
        mock_val.return_value = MagicMock(should_approve=True, summary="Valid lockfile bump")
        handled = evaluate_dependency_fast_path(
            gh=mock_gh,
            repo_name="owner/repo",
            payload=payload,
            raw=raw,
            pr_data=pr_data,
            pr_number=42,
            dry_run=False,
        )

    assert handled is True
    logged_messages = [call.args[0] for call in mock_logger.info.call_args_list if call.args]
    assert any("skipped formal review submission" in msg for msg in logged_messages)
    assert not any("Deterministically approved" in msg for msg in logged_messages)
