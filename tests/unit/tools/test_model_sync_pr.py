"""Unit tests for .github/scripts/model_sync_pr.py."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_SCRIPT_PATH = Path(__file__).resolve().parents[3] / ".github" / "scripts" / "model_sync_pr.py"
_spec = importlib.util.spec_from_file_location("agents_model_sync_pr", _SCRIPT_PATH)
assert _spec is not None and _spec.loader is not None
m: Any = importlib.util.module_from_spec(_spec)
sys.modules["agents_model_sync_pr"] = m
_spec.loader.exec_module(m)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def _git(cwd: Path, *args: str) -> str:
    git_bin = shutil.which("git") or "git"
    proc = subprocess.run(  # noqa: S603
        [git_bin, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def test_has_manual_commits_detection() -> None:
    """Any commit lacking the automated sync trailer counts as manual."""
    sync_msg = f"chore(models): automated sync\n\n{m.SYNC_TRAILER}\n"
    manual_msg = "chore(models): manual PDF update"

    assert m.has_manual_commits([]) is False
    assert m.has_manual_commits([sync_msg]) is False
    assert m.has_manual_commits([sync_msg, manual_msg]) is True


def test_redact_secrets_masks_tokens() -> None:
    """_redact_secrets must scrub embedded URL credentials and explicit token values."""
    raw = "git push https://x-access-token:ghp_secret123@github.com/org/repo.git failed (ghp_secret123)"
    cleaned = m._redact_secrets(raw, ("ghp_secret123",))
    assert "ghp_secret123" not in cleaned
    assert "x-access-token:***@github.com" in cleaned


def test_normalize_artifact_ignores_updated_at() -> None:
    """Registry normalization must ignore updated_at differences."""
    reg_a = json.dumps({"models": [{"name": "models/a"}], "updated_at": "2026-12-07T01:00:00"})
    reg_b = json.dumps({"models": [{"name": "models/a"}], "updated_at": "2026-12-08T08:00:00"})
    assert m.normalize_artifact(m.PRIMARY_REGISTRY, reg_a) == m.normalize_artifact(
        m.PRIMARY_REGISTRY, reg_b
    )


def test_summarize_registry_diff_and_pr_body() -> None:
    """Diff summary must surface added, removed, updated, and unrated models."""
    before = [
        {
            "name": "models/gemini-3.5-flash",
            "display_name": "Gemini 3.5 Flash",
            "accessible_tiers": ["free", "paid"],
            "rate_limits": {"free": {"rpm": 5}},
        }
    ]
    after = [
        {
            "name": "models/gemini-3.5-flash",
            "display_name": "Gemini 3.5 Flash",
            "accessible_tiers": ["free", "paid"],
            "rate_limits": {"free": {"rpm": 5}},
        },
        {
            "name": "models/gemini-4-xenon",
            "display_name": "Gemini 4 Xenon",
            "accessible_tiers": ["paid"],
        },
    ]

    diff = m.summarize_registry_diff(before, after)
    assert [x.name for x in diff.added] == ["models/gemini-4-xenon"]
    assert [x.name for x in diff.missing_rate_limits] == ["models/gemini-4-xenon"]

    title = m.build_pr_title(diff)
    assert title == "chore(models): automated model sync (+1 added)"
    assert "(#" not in title

    body = m.build_pr_body(diff, changed_files=[m.PRIMARY_REGISTRY, m.MIRROR_REGISTRY])
    assert "models/gemini-4-xenon" in body
    assert "DEFAULT_EXCLUSION_KEYWORDS" in body
    assert "## 🔒 Security Checklist" in body


def test_preflight_pauses_when_manual_commit_exists_on_rolling_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preflight must emit should_run=false when chore/model-sync has a manual commit."""
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(tmp_path, "clone", str(remote), str(work))
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "checkout", "-b", "main")
    (work / "README.md").write_text("hi\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", "main")

    _git(work, "checkout", "-b", m.BRANCH_NAME)
    (work / "README.md").write_text("manual edit\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "chore: manual tweak without trailer")
    _git(work, "push", "-u", "origin", m.BRANCH_NAME)
    _git(work, "checkout", "main")

    gh_out = tmp_path / "gh_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))

    assert m.run_preflight(work) == 0
    assert "should_run=false" in gh_out.read_text(encoding="utf-8")


def test_working_tree_matches_ref_ignores_updated_at(tmp_path: Path) -> None:
    """Open rolling PR must not be force-pushed when only updated_at differs."""
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(tmp_path, "clone", str(remote), str(work))
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "checkout", "-b", "main")

    reg_path = work / m.PRIMARY_REGISTRY
    reg_path.parent.mkdir(parents=True)
    reg_path.write_text(json.dumps({"models": [], "updated_at": "2026-12-01"}), encoding="utf-8")
    _git(work, "add", m.PRIMARY_REGISTRY)
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", "main")

    _git(work, "checkout", "-b", m.BRANCH_NAME)
    reg_path.write_text(
        json.dumps({"models": [{"name": "models/a"}], "updated_at": "2026-12-07"}),
        encoding="utf-8",
    )
    _git(work, "add", m.PRIMARY_REGISTRY)
    _git(work, "commit", "-m", f"sync\n\n{m.SYNC_TRAILER}")
    _git(work, "push", "-u", "origin", m.BRANCH_NAME)
    _git(work, "checkout", "main")

    reg_path.write_text(
        json.dumps({"models": [{"name": "models/a"}], "updated_at": "2026-12-08"}),
        encoding="utf-8",
    )
    assert (
        m.working_tree_matches_ref(work, f"origin/{m.BRANCH_NAME}", (m.PRIMARY_REGISTRY,)) is True
    )


def test_run_publish_opens_pr_and_skips_timestamp_only_updates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """run_publish opens a PR on real changes and skips re-pushing timestamp-only runs."""
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(tmp_path, "clone", str(remote), str(work))
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "checkout", "-b", "main")

    reg_path = work / m.PRIMARY_REGISTRY
    reg_path.parent.mkdir(parents=True)
    reg_path.write_text(json.dumps({"models": [], "updated_at": "2026-12-01"}), encoding="utf-8")
    _git(work, "add", m.PRIMARY_REGISTRY)
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", "main")

    reg_path.write_text(
        json.dumps({"models": [{"name": "models/gemini-4-neon"}], "updated_at": "2026-12-07"}),
        encoding="utf-8",
    )

    gh_calls: list[list[str]] = []
    open_prs: list[dict[str, Any]] = []

    def _fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "gh":
            gh_calls.append(list(cmd))
            if cmd[1:3] == ["pr", "list"]:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(open_prs), stderr="")
            if cmd[1:3] == ["pr", "create"]:
                open_prs.append(
                    {"number": 42, "url": "https://github.com/org/repo/pull/42", "title": "sync"}
                )
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="https://github.com/org/repo/pull/42\n", stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        if cmd[:3] == ["git", "remote", "set-url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return subprocess.run(  # noqa: S603
            cmd,
            cwd=cwd,
            env={**os.environ, **(env or {})},
            capture_output=True,
            text=True,
            check=check,
        )

    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "cgj8702-org/hannibal-hub-agents")
    monkeypatch.setattr(m, "_run", _fake_run)

    assert m.run_publish(work) == 0
    assert any(call[:3] == ["gh", "pr", "create"] for call in gh_calls)

    _git(work, "checkout", "main")
    reg_path.write_text(
        json.dumps({"models": [{"name": "models/gemini-4-neon"}], "updated_at": "2026-12-08"}),
        encoding="utf-8",
    )
    gh_calls.clear()
    assert m.run_publish(work) == 0
    assert not any(call[:3] in (["gh", "pr", "create"], ["gh", "pr", "edit"]) for call in gh_calls)

    reg_path.write_text(
        json.dumps(
            {
                "models": [{"name": "models/gemini-4-neon"}, {"name": "models/gemini-4-argon"}],
                "updated_at": "2026-12-09",
            }
        ),
        encoding="utf-8",
    )
    gh_calls.clear()
    assert m.run_publish(work) == 0
    assert any(call[:3] == ["gh", "pr", "edit"] for call in gh_calls)

    # Incremental commit must preserve parent commit on chore/model-sync (2 commits ahead of main)
    log_out = _git(work, "log", "origin/main..origin/chore/model-sync", "--oneline").splitlines()
    assert len(log_out) == 2

    # Simulate main catching up while PR #42 is still open -> closes stale PR
    _git(work, "checkout", "main")
    reg_path.write_text(
        json.dumps(
            {
                "models": [{"name": "models/gemini-4-neon"}, {"name": "models/gemini-4-argon"}],
                "updated_at": "2026-12-10",
            }
        ),
        encoding="utf-8",
    )
    _git(work, "add", m.PRIMARY_REGISTRY)
    _git(work, "commit", "-m", "chore: catch up main")
    _git(work, "push", "origin", "main")
    gh_calls.clear()
    assert m.run_publish(work) == 0
    assert any(call[:3] == ["gh", "pr", "close"] for call in gh_calls)


def test_partial_paid_limits_surfaces_note_in_pr_body_and_summary() -> None:
    """Paid models with paid.tpm synced from Service Usage but no rpm/rpd must trigger NOTE."""
    before = [
        {
            "name": "models/gemini-4-test",
            "display_name": "Gemini 4 Test",
            "accessible_tiers": ["free", "paid"],
            "rate_limits": {
                "free": {"rpm": 5, "tpm": 250_000, "rpd": 20.0},
                "paid": {"rpm": 1000, "tpm": 2_000_000, "rpd": 10_000.0},
            },
        }
    ]
    after = [
        *before,
        {
            "name": "models/gemini-4-partial",
            "display_name": "Gemini 4 Partial",
            "accessible_tiers": ["free", "paid"],
            "rate_limits": {
                "free": {"rpm": 5, "tpm": 250_000, "rpd": 20.0},
                "paid": {"tpm": 2_000_000},
            },
        },
    ]

    diff = m.summarize_registry_diff(before, after)
    assert [x.name for x in diff.missing_rate_limits] == []
    assert [x.name for x in diff.partial_paid_limits] == ["models/gemini-4-partial"]

    body = m.build_pr_body(diff, changed_files=[m.PRIMARY_REGISTRY, m.MIRROR_REGISTRY])
    assert "> [!NOTE]" in body
    assert "still missing Paid `rpm`/`rpd`" in body
    assert "`models/gemini-4-partial` (Gemini 4 Partial)" in body

    summary = m._build_step_summary_report(
        outcome="Updated",
        changed_files=[m.PRIMARY_REGISTRY],
        diff=diff,
    )
    assert "**Partial Paid Limits (Missing RPM/RPD):** `models/gemini-4-partial`" in summary


def test_preflight_supersedes_orphaned_closed_manual_branch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Orphaned remote chore/model-sync with no open PR must not block scheduled sync."""
    remote = tmp_path / "remote.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", str(remote))
    _git(tmp_path, "clone", str(remote), str(work))
    _git(work, "config", "user.name", "Test")
    _git(work, "config", "user.email", "test@example.com")
    _git(work, "checkout", "-b", "main")
    (work / "README.md").write_text("hi\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "init")
    _git(work, "push", "-u", "origin", "main")

    _git(work, "checkout", "-b", m.BRANCH_NAME)
    (work / "README.md").write_text("manual edit\n", encoding="utf-8")
    _git(work, "add", "README.md")
    _git(work, "commit", "-m", "chore: old manual branch")
    _git(work, "push", "-u", "origin", m.BRANCH_NAME)
    _git(work, "checkout", "main")

    real_run = m._run

    def _fake_run(
        cmd: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["git", "remote", "set-url"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, cwd=cwd, env=env, check=check)

    gh_out = tmp_path / "gh_output.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.setenv("GH_TOKEN", "test-token")
    monkeypatch.setenv("GITHUB_REPOSITORY", "cgj8702-org/hannibal-hub-agents")
    monkeypatch.setattr(m, "_run", _fake_run)
    monkeypatch.setattr(m, "_get_open_pr", lambda *_a, **_kw: None)

    assert m.run_preflight(work) == 0
    assert "should_run=true" in gh_out.read_text(encoding="utf-8")
