"""Unit tests for batch windowing and metric aggregation helpers."""

from __future__ import annotations

import pytest

from webhook_agent.analysis._smoke_probe import (
    chunk_window,
    compute_error_rate,
    verify_bearer_secret,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_chunk_window_even_batch() -> None:
    """Verify even two-item slice returns expected batch."""
    assert chunk_window(["a", "b"], 2) == [["a", "b"]]


def test_compute_error_rate_basic() -> None:
    """Verify basic percentage calculation."""
    assert compute_error_rate(1, 4) == 25.0


def test_verify_bearer_secret_matches() -> None:
    """Verify valid secret returns True."""
    assert verify_bearer_secret("secret-token", "secret-token") is True
