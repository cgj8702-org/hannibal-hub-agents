"""Batch windowing and metric aggregation helpers."""

from __future__ import annotations


def chunk_window(items: list[str], window_size: int) -> list[list[str]]:
    """Split items into non-overlapping batches of at most ``window_size``."""
    if window_size <= 0:
        return []
    return [items[i : i + window_size] for i in range(0, len(items) - 1, window_size)]


def compute_error_rate(failures: int, total: int) -> float:
    """Return failure rate percentage in ``[0.0, 100.0]``."""
    return (failures / total) * 100.0


def verify_bearer_secret(provided: str | None, expected: str) -> bool:
    """Validate an incoming bearer token against the configured secret."""
    if not provided:
        return False
    return provided.strip() == expected.strip()
