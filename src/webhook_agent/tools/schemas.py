"""Pydantic input validation schemas for all model-callable tools.

These schemas are enforced in `before_tool_callback` to guarantee type safety,
coercion (e.g. string integers -> int, field aliasing), and early failure before
touching external GitHub APIs.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from webhook_agent.review.schemas import CodeReviewResponse, SyncReviewResponse


class ToolInputBase(BaseModel):
    """Base class for all tool input validation models."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    @model_validator(mode="before")
    @classmethod
    def _sanitize_keys(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return {
                (k.strip().strip("'\"").strip() if isinstance(k, str) else k): v
                for k, v in data.items()
            }
        return data


class ReadFileInput(ToolInputBase):
    """Input schema for read_file tool."""

    file_path: str = Field(..., min_length=1, description="Path to the file in the repository.")
    ref: str | None = Field(default=None, description="Branch name, tag, or commit SHA.")
    start_line: int | None = Field(
        default=None,
        ge=1,
        description="1-based line number to start reading from.",
    )
    max_lines: int | None = Field(
        default=None,
        ge=1,
        description="Maximum number of lines to return.",
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "start_line" not in data or data["start_line"] is None:
                for key in ("start", "startLine", "from_line"):
                    if data.get(key) is not None:
                        with contextlib.suppress(ValueError, TypeError):
                            data["start_line"] = int(data[key])
                        break
            if "max_lines" not in data or data["max_lines"] is None:
                for key in ("limit", "lines", "maxLines", "n_lines"):
                    if data.get(key) is not None:
                        with contextlib.suppress(ValueError, TypeError):
                            data["max_lines"] = int(data[key])
                        break
        return data


class GetIssueInput(ToolInputBase):
    """Input schema for get_issue tool."""

    number: int = Field(..., ge=1, description="Issue or PR number.")
    include_diff: bool = Field(default=False, description="Whether to include full PR diff.")

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "number" not in data:
                if "issue_number" in data:
                    data["number"] = data["issue_number"]
                elif "pr_number" in data:
                    data["number"] = data["pr_number"]
        return data


class ReviewInput(ToolInputBase):
    """Input schema for review tool."""

    pr_number: int = Field(..., ge=1, description="Pull request number.")
    body: str = Field(..., min_length=1, description="Review payload JSON or markdown string.")
    event: Literal["APPROVE", "COMMENT", "REQUEST_CHANGES"] | None = Field(
        default=None, description="Review verdict event."
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "pr_number" not in data:
                if "issue_number" in data:
                    data["pr_number"] = data["issue_number"]
                elif "number" in data:
                    data["pr_number"] = data["number"]
                elif "pr" in data:
                    data["pr_number"] = data["pr"]

            if "body" not in data or not data["body"]:
                if data.get("report"):
                    if isinstance(data["report"], dict):
                        data["body"] = json.dumps(data["report"])
                    elif isinstance(data["report"], str):
                        data["body"] = data["report"]
                elif any(
                    k in data
                    for k in (
                        "scorecard",
                        "executive_summary",
                        "summary",
                        "critical_issues",
                        "minor_suggestions",
                        "resolutions",
                    )
                ):
                    payload = {
                        k: v
                        for k, v in data.items()
                        if k not in ("pr_number", "issue_number", "number", "pr", "event")
                    }
                    data["body"] = json.dumps(payload)

            if "event" in data and isinstance(data["event"], str):
                data["event"] = data["event"].upper()
        return data


class SubmitInitialReviewInput(ToolInputBase):
    """Input schema for submit_initial_review tool."""

    pr_number: int = Field(..., ge=1, description="Pull request number.")
    report: CodeReviewResponse | dict[str, Any] = Field(
        ..., description="Structured code review report matching CodeReviewResponse schema."
    )
    event: Literal["APPROVE", "COMMENT", "REQUEST_CHANGES"] | None = Field(
        default=None, description="Review verdict event. Defaults to report verdict."
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "pr_number" not in data:
                if "issue_number" in data:
                    data["pr_number"] = data["issue_number"]
                elif "number" in data:
                    data["pr_number"] = data["number"]
                elif "pr" in data:
                    data["pr_number"] = data["pr"]

            if "report" not in data:
                if "body" in data and isinstance(data["body"], dict):
                    data["report"] = data["body"]
                elif any(
                    k in data
                    for k in (
                        "scorecard",
                        "executive_summary",
                        "critical_issues",
                        "minor_suggestions",
                    )
                ):
                    payload = {
                        k: v
                        for k, v in data.items()
                        if k not in ("pr_number", "issue_number", "number", "pr", "event")
                    }
                    data["report"] = payload

            if "event" in data and isinstance(data["event"], str):
                data["event"] = data["event"].upper()
        return data


class SubmitSyncReviewInput(ToolInputBase):
    """Input schema for submit_sync_review tool."""

    pr_number: int = Field(..., ge=1, description="Pull request number.")
    report: SyncReviewResponse | dict[str, Any] = Field(
        ...,
        description="Structured synchronization review report matching SyncReviewResponse schema.",
    )
    event: Literal["APPROVE", "COMMENT", "REQUEST_CHANGES"] | None = Field(
        default=None, description="Review verdict event. Defaults to report verdict."
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "pr_number" not in data:
                if "issue_number" in data:
                    data["pr_number"] = data["issue_number"]
                elif "number" in data:
                    data["pr_number"] = data["number"]
                elif "pr" in data:
                    data["pr_number"] = data["pr"]

            if "report" not in data:
                if "body" in data and isinstance(data["body"], dict):
                    data["report"] = data["body"]
                elif any(
                    k in data
                    for k in (
                        "scorecard",
                        "summary",
                        "resolutions",
                        "critical_issues",
                        "minor_suggestions",
                    )
                ):
                    payload = {
                        k: v
                        for k, v in data.items()
                        if k not in ("pr_number", "issue_number", "number", "pr", "event")
                    }
                    data["report"] = payload

            if "event" in data and isinstance(data["event"], str):
                data["event"] = data["event"].upper()
        return data


class ListDirInput(ToolInputBase):
    """Input schema for list_dir tool."""

    dir_path: str = Field(
        default="",
        description="Path to the directory in the repository (leave empty for root).",
    )
    ref: str | None = Field(default=None, description="Branch name, tag, or commit SHA.")

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "dir_path" not in data:
                if "path" in data:
                    data["dir_path"] = data["path"]
                elif "directory" in data:
                    data["dir_path"] = data["directory"]
        return data


BugReportArea = Literal[
    "Review quality (wrong verdict, bad citation, hallucinated finding)",
    "Deterministic analysis (AST, symbol graph, test impact, diff filter)",
    "Webhook router / Pub/Sub",
    "Worker, sweeps, or proactive evaluator",
    "Model chain / rate limits",
    "GitHub App auth / bot identity",
    "Writeback policy / duplicate comments",
    "Other",
]

BugReportImpact = Literal[
    "Bot posted something wrong or misleading on a PR",
    "Bot stayed silent when it should have acted",
    "Bot looped, duplicated, or spammed comments",
    "Event dropped, stuck, or dead-lettered",
    "Cosmetic / minor",
]


class CreateIssueInput(ToolInputBase):
    """Input schema for create_issue tool matching .github/ISSUE_TEMPLATE/bug_report.yml."""

    title: str = Field(description="Issue title (e.g. 'bug(<scope>): ...').")
    area: BugReportArea = Field(description="Problem area from bug_report.yml.")
    impact: BugReportImpact = Field(description="User/system impact from bug_report.yml.")
    what_happened: str = Field(description="What the bot or service actually did.")
    expected: str = Field(description="What should have happened instead.")
    link: str = Field(default="", description="Optional permalink to the PR, review, or comment.")
    steps_to_reproduce: str = Field(default="", description="Optional steps to reproduce.")
    logs: str = Field(default="", description="Optional redacted relevant log lines.")
    deployed_commit: str = Field(default="", description="Optional deployed commit SHA.")

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict) and "title" not in data and "name" in data:
            data["title"] = data["name"]
        return data


class UpdateIssueInput(ToolInputBase):
    """Input schema for update_issue tool matching .github/ISSUE_TEMPLATE/bug_report.yml."""

    number: int = Field(..., ge=1, description="Bot-authored issue number to update.")
    title: str | None = Field(default=None, description="Optional updated issue title.")
    area: BugReportArea = Field(description="Problem area from bug_report.yml.")
    impact: BugReportImpact = Field(description="User/system impact from bug_report.yml.")
    what_happened: str = Field(description="What the bot or service actually did.")
    expected: str = Field(description="What should have happened instead.")
    link: str = Field(default="", description="Optional permalink to the PR, review, or comment.")
    steps_to_reproduce: str = Field(default="", description="Optional steps to reproduce.")
    logs: str = Field(default="", description="Optional redacted relevant log lines.")
    deployed_commit: str = Field(default="", description="Optional deployed commit SHA.")


class CloseIssueInput(ToolInputBase):
    """Input schema for close_issue tool."""

    number: int = Field(..., ge=1, description="Bot-authored issue number to close.")
    state_reason: Literal["completed", "not_planned"] = Field(
        default="not_planned",
        description="GitHub close reason ('completed' or 'not_planned').",
    )


class SearchFilesInput(ToolInputBase):
    """Input schema for search_files tool."""

    pattern: str = Field(
        ..., min_length=1, max_length=500, description="Regex pattern to search for."
    )
    path: str = Field(
        default=".", description="Relative path within the environment to search from."
    )
    file_glob: str | None = Field(
        default=None, description="Optional glob pattern to filter filenames (e.g. '*.py')."
    )
    limit: int = Field(default=50, ge=1, le=200, description="Maximum number of matches to return.")
    ignore_case: bool = Field(
        default=False, description="Whether to perform case-insensitive regex matching."
    )
    no_ignore: bool = Field(default=False, description="If True, do not skip ignored directories.")

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "pattern" not in data:
                for key in ("query", "regex", "search", "term"):
                    if data.get(key) is not None:
                        data["pattern"] = str(data[key])
                        break
            if "file_glob" not in data and "glob" in data:
                data["file_glob"] = data["glob"]
        return data


class RunPytestInput(ToolInputBase):
    """Input schema for run_pytest tool."""

    test_paths: list[str] = Field(
        ...,
        min_length=1,
        max_length=5,
        description="1-5 relative test file or directory paths strictly under tests/.",
    )
    keyword: str | None = Field(
        default=None,
        max_length=120,
        description="Optional pytest -k substring expression.",
    )

    @model_validator(mode="before")
    @classmethod
    def _coerce_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "test_paths" not in data:
                for key in ("paths", "path", "test_path", "files", "file_path"):
                    if data.get(key) is not None:
                        val = data[key]
                        data["test_paths"] = [str(val)] if isinstance(val, str) else val
                        break
            elif isinstance(data["test_paths"], str):
                data["test_paths"] = [data["test_paths"]]
            if "keyword" not in data:
                for key in ("k", "filter"):
                    if data.get(key) is not None:
                        data["keyword"] = str(data[key])
                        break
        return data


TOOL_INPUT_SCHEMAS: dict[str, type[ToolInputBase]] = {
    "read_file": ReadFileInput,
    "list_dir": ListDirInput,
    "get_issue": GetIssueInput,
    "review": ReviewInput,
    "submit_initial_review": SubmitInitialReviewInput,
    "submit_sync_review": SubmitSyncReviewInput,
    "create_issue": CreateIssueInput,
    "update_issue": UpdateIssueInput,
    "close_issue": CloseIssueInput,
    "search_files": SearchFilesInput,
    "run_pytest": RunPytestInput,
}


__all__ = [
    "TOOL_INPUT_SCHEMAS",
    "CloseIssueInput",
    "CreateIssueInput",
    "GetIssueInput",
    "ListDirInput",
    "ReadFileInput",
    "ReviewInput",
    "RunPytestInput",
    "SearchFilesInput",
    "SubmitInitialReviewInput",
    "SubmitSyncReviewInput",
    "ToolInputBase",
    "UpdateIssueInput",
]
