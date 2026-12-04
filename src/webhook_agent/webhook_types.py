"""Shared data types for the webhook agent pipeline.

This module was renamed from `types.py` to avoid shadowing the Python
standard-library `types` module which can cause ImportError for code that
imports `types` unqualified. Keep this file minimal and focused on package
types only.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class ActionResult:
    """Result of executing a single agent tool."""

    tool: str
    success: bool
    detail: str
    action_result: Any = None
    data: dict[str, Any] | None = None
