#!/usr/bin/env python3
"""Orchestrate automated chore/model-sync PRs for Hannibal Hub Agents.

Preflight mode checks whether an existing remote chore/model-sync branch carries
manual (non-sync) commits so automated runs never overwrite human edits.
Publish mode compares synced artifacts against main and any open chore/model-sync
PR (ignoring volatile updated_at timestamps), commits with cgj8702-agents
authorship, and opens or updates a ready-for-review PR using GH_TOKEN.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

BRANCH_NAME = "chore/model-sync"
BASE_BRANCH = "main"
SYNC_TRAILER = "X-Hannibal-Sync: automated-model-sync"
AUTHOR_NAME = "cgj8702-agents"
AUTHOR_EMAIL = "299140917+cgj8702-agents@users.noreply.github.com"

PRIMARY_REGISTRY = "src/webhook_agent/assets/registries/gemini_models.json"
MIRROR_REGISTRY = "assets/registries/gemini_models.json"

ARTIFACT_PATHS: tuple[str, ...] = (
    PRIMARY_REGISTRY,
    MIRROR_REGISTRY,
    "data/free_tier_rate_limits.json",
    "data/paid_tier_rate_limits.json",
)


@dataclass(frozen=True)
class ModelChange:
    name: str
    display_name: str
    accessible_tiers: tuple[str, ...]
    has_rate_limits: bool
    changed_fields: tuple[str, ...] = ()


@dataclass(frozen=True)
class RegistryDiff:
    added: tuple[ModelChange, ...]
    removed: tuple[ModelChange, ...]
    updated: tuple[ModelChange, ...]
    missing_rate_limits: tuple[ModelChange, ...]

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.removed or self.updated)


def _redact_secrets(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Mask embedded URL tokens or explicit secret values before logging/raising."""
    redacted = re.sub(r"(x-access-token:)[^@\s]+(@)", r"\1***\2", text)
    for secret in extra_secrets:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def _run(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        list(cmd),
        cwd=cwd,
        env=merged_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        secrets = (
            merged_env.get("GH_TOKEN", ""),
            merged_env.get("GITHUB_TOKEN", ""),
        )
        safe_cmd = _redact_secrets(" ".join(cmd), secrets)
        safe_out = _redact_secrets(proc.stdout, secrets)
        safe_err = _redact_secrets(proc.stderr, secrets)
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {safe_cmd}\n"
            f"stdout: {safe_out}\nstderr: {safe_err}"
        )
    return proc


def _append_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write(markdown.rstrip() + "\n")


def _set_github_output(name: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as fh:
            fh.write(f"{name}={value}\n")


def has_manual_commits(commit_messages: Sequence[str]) -> bool:
    """Return True if any commit message lacks the automated sync trailer."""
    return any(msg.strip() and SYNC_TRAILER not in msg for msg in commit_messages)


def normalize_artifact(rel_path: str, text: str) -> str:
    """Strip volatile timestamps so unchanged artifacts do not trigger empty PR churn."""
    if rel_path.endswith("gemini_models.json"):
        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                payload.pop("updated_at", None)
                return json.dumps(payload, sort_keys=True)
        except json.JSONDecodeError:
            return text
    if rel_path.endswith("_rate_limits.json"):
        try:
            payload = json.loads(text)
            return json.dumps(payload, sort_keys=True)
        except json.JSONDecodeError:
            return text
    return text


def _read_git_file(repo_root: Path, ref: str, rel_path: str) -> str | None:
    proc = _run(["git", "show", f"{ref}:{rel_path}"], cwd=repo_root, check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout


def _read_worktree_file(repo_root: Path, rel_path: str) -> str | None:
    file_path = repo_root / rel_path
    if not file_path.exists():
        return None
    return file_path.read_text(encoding="utf-8")


def working_tree_matches_ref(
    repo_root: Path,
    ref: str,
    artifact_paths: Sequence[str] = ARTIFACT_PATHS,
) -> bool:
    """Return True when all synced artifacts match the target git ref semantically."""
    for rel_path in artifact_paths:
        worktree_raw = _read_worktree_file(repo_root, rel_path)
        ref_raw = _read_git_file(repo_root, ref, rel_path)
        if worktree_raw is None and ref_raw is None:
            continue
        if worktree_raw is None or ref_raw is None:
            return False
        if normalize_artifact(rel_path, worktree_raw) != normalize_artifact(rel_path, ref_raw):
            return False
    return True


def _changed_artifact_paths(
    repo_root: Path,
    base_ref: str,
    artifact_paths: Sequence[str] = ARTIFACT_PATHS,
) -> list[str]:
    changed: list[str] = []
    for rel_path in artifact_paths:
        worktree_raw = _read_worktree_file(repo_root, rel_path)
        base_raw = _read_git_file(repo_root, base_ref, rel_path)
        if worktree_raw is None and base_raw is None:
            continue
        if worktree_raw is None or base_raw is None:
            changed.append(rel_path)
            continue
        if normalize_artifact(rel_path, worktree_raw) != normalize_artifact(rel_path, base_raw):
            changed.append(rel_path)
    return changed


def _parse_models(raw_json: str | None) -> list[dict[str, Any]]:
    if not raw_json:
        return []
    try:
        payload = json.loads(raw_json)
    except json.JSONDecodeError:
        return []
    models = payload.get("models", [])
    return [m for m in models if isinstance(m, dict) and m.get("name")]


def _to_model_change(
    entry: dict[str, Any],
    *,
    changed_fields: Sequence[str] = (),
) -> ModelChange:
    tiers = tuple(str(t) for t in (entry.get("accessible_tiers") or []))
    return ModelChange(
        name=str(entry.get("name") or ""),
        display_name=str(entry.get("display_name") or entry.get("name") or ""),
        accessible_tiers=tiers,
        has_rate_limits=bool(entry.get("rate_limits")),
        changed_fields=tuple(changed_fields),
    )


def summarize_registry_diff(
    before_models: Sequence[dict[str, Any]],
    after_models: Sequence[dict[str, Any]],
) -> RegistryDiff:
    """Summarize added, removed, updated, and unrated models between two registries."""
    before_map = {str(m["name"]): m for m in before_models if m.get("name")}
    after_map = {str(m["name"]): m for m in after_models if m.get("name")}

    added = [_to_model_change(after_map[name]) for name in sorted(set(after_map) - set(before_map))]
    removed = [
        _to_model_change(before_map[name]) for name in sorted(set(before_map) - set(after_map))
    ]

    updated: list[ModelChange] = []
    for name in sorted(set(before_map) & set(after_map)):
        before_entry = before_map[name]
        after_entry = after_map[name]
        if before_entry == after_entry:
            continue
        all_keys = sorted(set(before_entry) | set(after_entry))
        diff_keys = [k for k in all_keys if before_entry.get(k) != after_entry.get(k)]
        updated.append(_to_model_change(after_entry, changed_fields=diff_keys))

    missing_rate_limits = [
        _to_model_change(after_map[name])
        for name in sorted(after_map)
        if not after_map[name].get("rate_limits")
    ]

    return RegistryDiff(
        added=tuple(added),
        removed=tuple(removed),
        updated=tuple(updated),
        missing_rate_limits=tuple(missing_rate_limits),
    )


def build_pr_title(diff: RegistryDiff) -> str:
    """Build a conventional PR title with no speculative PR/issue numbers."""
    if diff.has_changes:
        parts: list[str] = []
        if diff.added:
            parts.append(f"+{len(diff.added)} added")
        if diff.removed:
            parts.append(f"-{len(diff.removed)} removed")
        if diff.updated:
            parts.append(f"~{len(diff.updated)} updated")
        return f"chore(models): automated model sync ({', '.join(parts)})"
    return "chore(models): automated rate limit and registry sync"


def build_pr_body(
    diff: RegistryDiff,
    *,
    changed_files: Sequence[str],
) -> str:
    """Render a PR body aligned with .github/PULL_REQUEST_TEMPLATE.md."""
    lines: list[str] = [
        "## 🗒️ Description",
        "",
        "### What",
        "Automated synchronization of the Gemini model registry (`src/webhook_agent/assets/registries/gemini_models.json` and `assets/registries/gemini_models.json`) and rate-limit data.",
        "",
        "### Why",
        "Keep webhook-agent model routing, tier eligibility, and quota lookups current without relying on manual `folderOpen` tasks.",
        "",
        "### How",
        "Scheduled GitHub Actions workflow fetched live Gemini API keys from GCP Secret Manager via WIF, ran `uv run python dev/model_sync.py pipeline`, and published updates on the rolling `chore/model-sync` branch.",
        "",
        "---",
        "",
        "## 📊 Sync Summary",
    ]

    if diff.added:
        lines.append("")
        lines.append("### Models Added")
        for m in diff.added:
            tiers = ", ".join(m.accessible_tiers) or "none"
            limits_note = (
                "rate limits present" if m.has_rate_limits else "**missing `rate_limits`**"
            )
            lines.append(f"- `{m.name}` ({m.display_name}) — tiers: `{tiers}` ({limits_note})")
        lines.append(
            "> [!NOTE]\n"
            "> Review newly added models above against `DEFAULT_EXCLUSION_KEYWORDS` in "
            "`dev/model_sync.py` before merging."
        )

    if diff.removed:
        lines.append("")
        lines.append("### Models Removed")
        for m in diff.removed:
            lines.append(f"- `{m.name}` ({m.display_name})")

    if diff.updated:
        lines.append("")
        lines.append("### Models Updated")
        for m in diff.updated:
            fields = ", ".join(f"`{f}`" for f in m.changed_fields)
            lines.append(f"- `{m.name}` — changed: {fields}")

    if not diff.has_changes:
        lines.append("- No model additions, removals, or spec changes in `gemini_models.json`.")

    if diff.missing_rate_limits:
        lines.extend(
            [
                "",
                "> [!WARNING]",
                "> The following models currently have no `rate_limits` entry in `gemini_models.json` "
                "(download updated Google AI Studio quota PDFs into `assets/` or update `MODEL_MAPPING` if needed):",
            ]
        )
        for m in diff.missing_rate_limits:
            lines.append(f"> - `{m.name}` ({m.display_name})")

    lines.extend(["", "### Changed Files"])
    for path in changed_files:
        lines.append(f"- `{path}`")

    lines.extend(
        [
            "",
            "---",
            "",
            "## 🧪 Testing",
            "",
            "### Test Commands",
            "```bash",
            "uv run python dev/model_sync.py pipeline",
            "uv run pytest --tb=short -q",
            "```",
            "",
            "### Test Results",
            "- Sync pipeline succeeded; CI PR Gate checks run on this PR.",
            "",
            "---",
            "",
            "## 📦 Configuration Impact",
            "",
            "- [ ] Update README.md environment variables",
            "- [ ] Update pyproject.toml if adding dependencies",
            "- [ ] Run `uv sync` after dependency changes",
            "",
            "---",
            "",
            "## 🔒 Security Checklist",
            "",
            "- [x] No secrets or credentials hardcoded",
            "- [x] HMAC signature verification logic unchanged (if applicable)",
            "- [x] Authentication/authorization behavior preserved",
            "- [x] Webhook payload handling validated",
            "",
            "---",
            "",
            "## 🔗 Related",
            "",
            "- Automated rolling sync on `chore/model-sync`",
        ]
    )
    return "\n".join(lines) + "\n"


def _remote_branch_exists(repo_root: Path, branch: str) -> bool:
    proc = _run(["git", "ls-remote", "--heads", "origin", branch], cwd=repo_root)
    return bool(proc.stdout.strip())


def _branch_commit_messages(repo_root: Path, base_ref: str, head_ref: str) -> list[str]:
    proc = _run(
        ["git", "log", f"{base_ref}..{head_ref}", "--format=%B%x1e"],
        cwd=repo_root,
    )
    return [entry.strip() for entry in proc.stdout.split("\x1e") if entry.strip()]


def _get_open_pr(repo_root: Path, branch: str, gh_env: dict[str, str]) -> dict[str, Any] | None:
    proc = _run(
        [
            "gh",
            "pr",
            "list",
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url,title",
        ],
        cwd=repo_root,
        env=gh_env,
    )
    items = json.loads(proc.stdout or "[]")
    return items[0] if items else None


def _fetch_branch(repo_root: Path, branch: str) -> None:
    _run(
        ["git", "fetch", "--quiet", "origin", f"refs/heads/{branch}:refs/remotes/origin/{branch}"],
        cwd=repo_root,
    )


def run_preflight(repo_root: Path) -> int:
    """Check whether chore/model-sync has manual commits that must not be overwritten."""
    _fetch_branch(repo_root, BASE_BRANCH)
    if not _remote_branch_exists(repo_root, BRANCH_NAME):
        _set_github_output("should_run", "true")
        return 0

    _fetch_branch(repo_root, BRANCH_NAME)
    messages = _branch_commit_messages(repo_root, f"origin/{BASE_BRANCH}", f"origin/{BRANCH_NAME}")
    if has_manual_commits(messages):
        msg = (
            f"Manual commit(s) detected on `origin/{BRANCH_NAME}` without `{SYNC_TRAILER}`. "
            "Pausing automated model sync until that branch/PR is merged or closed."
        )
        print(msg)
        _append_step_summary(f"### Model Sync Paused\n\n{msg}\n")
        _set_github_output("should_run", "false")
        return 0

    _set_github_output("should_run", "true")
    return 0


def run_publish(repo_root: Path, *, dry_run: bool = False) -> int:
    """Compare synced artifacts against main and open/update chore/model-sync PR."""
    _fetch_branch(repo_root, BASE_BRANCH)
    base_ref = f"origin/{BASE_BRANCH}"

    changed_files = _changed_artifact_paths(repo_root, base_ref)
    if not changed_files:
        msg = "No semantic model registry or rate-limit changes detected vs main."
        print(msg)
        _append_step_summary(f"### Model Sync\n\n{msg}\n")
        return 0

    remote_exists = _remote_branch_exists(repo_root, BRANCH_NAME)
    if remote_exists:
        _fetch_branch(repo_root, BRANCH_NAME)
        remote_ref = f"origin/{BRANCH_NAME}"
        messages = _branch_commit_messages(repo_root, base_ref, remote_ref)
        if has_manual_commits(messages):
            msg = (
                f"Manual commit(s) detected on `{remote_ref}` without `{SYNC_TRAILER}`. "
                "Skipping push to protect manual changes."
            )
            print(msg)
            _append_step_summary(f"### Model Sync Paused\n\n{msg}\n")
            return 0

    before_models = _parse_models(_read_git_file(repo_root, base_ref, PRIMARY_REGISTRY))
    after_models = _parse_models(_read_worktree_file(repo_root, PRIMARY_REGISTRY))
    diff = summarize_registry_diff(before_models, after_models)

    pr_title = build_pr_title(diff)
    pr_body = build_pr_body(diff, changed_files=changed_files)

    if dry_run:
        print(f"[DRY RUN] Title: {pr_title}")
        print(f"[DRY RUN] Changed files: {changed_files}")
        print(pr_body)
        return 0

    gh_token = (os.environ.get("GH_TOKEN") or "").strip()
    if not gh_token:
        raise RuntimeError(
            "GH_TOKEN environment variable is required to push chore/model-sync and manage PRs."
        )
    gh_env = {"GH_TOKEN": gh_token}

    open_pr = _get_open_pr(repo_root, BRANCH_NAME, gh_env) if remote_exists else None
    if open_pr and working_tree_matches_ref(repo_root, f"origin/{BRANCH_NAME}"):
        msg = (
            f"Open PR #{open_pr['number']} ({open_pr['url']}) on `{BRANCH_NAME}` is already "
            "semantically up to date. Skipping push to preserve existing CI and Auditor review."
        )
        print(msg)
        _append_step_summary(f"### Model Sync\n\n{msg}\n")
        return 0

    _run(["git", "checkout", "-B", BRANCH_NAME], cwd=repo_root)
    existing_to_stage = [p for p in changed_files if (repo_root / p).exists()]
    if existing_to_stage:
        _run(["git", "add", "--", *existing_to_stage], cwd=repo_root)

    commit_env = {
        "GIT_AUTHOR_NAME": AUTHOR_NAME,
        "GIT_AUTHOR_EMAIL": AUTHOR_EMAIL,
        "GIT_COMMITTER_NAME": AUTHOR_NAME,
        "GIT_COMMITTER_EMAIL": AUTHOR_EMAIL,
    }
    commit_msg = f"{pr_title}\n\n{SYNC_TRAILER}\n"
    _run(["git", "commit", "-m", commit_msg], cwd=repo_root, env=commit_env)

    original_remote = _run(["git", "remote", "get-url", "origin"], cwd=repo_root).stdout.strip()
    repo_slug = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if not repo_slug:
        match = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", original_remote)
        if not match:
            raise RuntimeError(f"Could not determine GitHub repository slug from {original_remote}")
        repo_slug = match.group(1)

    auth_remote = f"https://x-access-token:{gh_token}@github.com/{repo_slug}.git"

    try:
        _run(["git", "remote", "set-url", "origin", auth_remote], cwd=repo_root)
        push_cmd = ["git", "push"]
        if remote_exists:
            push_cmd.append("--force-with-lease")
        push_cmd.extend(["origin", BRANCH_NAME])
        _run(push_cmd, cwd=repo_root)
    finally:
        _run(["git", "remote", "set-url", "origin", original_remote], cwd=repo_root, check=False)

    with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8", suffix=".md") as tf:
        tf.write(pr_body)
        body_file = Path(tf.name)

    try:
        if open_pr:
            _run(
                [
                    "gh",
                    "pr",
                    "edit",
                    str(open_pr["number"]),
                    "--title",
                    pr_title,
                    "--body-file",
                    str(body_file),
                ],
                cwd=repo_root,
                env=gh_env,
            )
            msg = f"Updated rolling sync PR #{open_pr['number']}: {open_pr['url']}"
        else:
            proc = _run(
                [
                    "gh",
                    "pr",
                    "create",
                    "--base",
                    BASE_BRANCH,
                    "--head",
                    BRANCH_NAME,
                    "--title",
                    pr_title,
                    "--body-file",
                    str(body_file),
                ],
                cwd=repo_root,
                env=gh_env,
            )
            msg = f"Opened rolling sync PR: {proc.stdout.strip()}"
        print(msg)
        _append_step_summary(f"### Model Sync\n\n{msg}\n")
    finally:
        body_file.unlink(missing_ok=True)

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage rolling chore/model-sync PRs.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--preflight",
        action="store_true",
        help="Check origin/chore/model-sync for manual commits before syncing.",
    )
    mode.add_argument(
        "--publish",
        action="store_true",
        help="Commit synced files and open/update the rolling chore/model-sync PR.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Compute diffs and print PR title/body without committing or pushing.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path.cwd(),
        help="Path to the repository root (defaults to current working directory).",
    )
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()

    if args.preflight:
        return run_preflight(repo_root)
    return run_publish(repo_root, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
