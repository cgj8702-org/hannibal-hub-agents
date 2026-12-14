"""Universal JSON logging infrastructure and structured event helpers.

Re-exported from webhook_agent.telemetry for backwards compatibility.
"""

from __future__ import annotations

from webhook_agent.telemetry.logging import (
    LogContextFilter,
    UniversalJsonFormatter,
    get_log_context,
    json_event,
    json_log,
    pop_log_context,
    push_log_context,
    update_log_context,
    use_log_context,
)

__all__ = [
    "LogContextFilter",
    "UniversalJsonFormatter",
    "get_log_context",
    "json_event",
    "json_log",
    "pop_log_context",
    "push_log_context",
    "update_log_context",
    "use_log_context",
]
