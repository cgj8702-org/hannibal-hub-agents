"""Webhook Agent tools package.

Uses lazy imports via __getattr__ to decouple lightweight AST, diff, and search
tools from heavy external dependencies like PyGithub and Google ADK.
"""

from __future__ import annotations

import importlib
from typing import Any

__all__ = [
    "TOOL_INPUT_SCHEMAS",
    "CloseIssueInput",
    "CreateIssueInput",
    "GetIssueInput",
    "ListDirInput",
    "ReadFileInput",
    "ReviewInput",
    "UpdateIssueInput",
    "check_window",
    "close_issue",
    "create_issue",
    "get_issue",
    "list_dir",
    "parse_patches_from_unified_diff",
    "read_file",
    "resolve_bot_review_threads",
    "resolve_review_thread",
    "review",
    "search_files",
    "submit_initial_review",
    "submit_sync_review",
    "update_issue",
    "verify_line_reference",
    "verify_python_ast",
    "walk_right_side",
]


def __getattr__(name: str) -> Any:
    if name in {
        "CreateIssueInput",
        "UpdateIssueInput",
        "CloseIssueInput",
        "TOOL_INPUT_SCHEMAS",
        "GetIssueInput",
        "ListDirInput",
        "ReadFileInput",
        "ReviewInput",
    }:
        mod = importlib.import_module(".schemas", __package__)
        return getattr(mod, name)

    if name in {
        "close_issue",
        "create_issue",
        "get_issue",
        "list_dir",
        "read_file",
        "resolve_bot_review_threads",
        "resolve_review_thread",
        "review",
        "submit_initial_review",
        "submit_sync_review",
        "update_issue",
    }:
        mod = importlib.import_module(".github_tools", __package__)
        return getattr(mod, name)

    if name == "verify_python_ast":
        mod = importlib.import_module(".ast_tools", __package__)
        return getattr(mod, name)

    if name in {
        "check_window",
        "parse_patches_from_unified_diff",
        "update_issue",
        "verify_line_reference",
        "walk_right_side",
    }:
        mod = importlib.import_module(".diff_tools", __package__)
        return getattr(mod, name)

    if name == "search_files":
        mod = importlib.import_module(".search_tools", __package__)
        return getattr(mod, name)

    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
