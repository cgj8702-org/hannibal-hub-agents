"""Telemetry and structured logging infrastructure.

Provides universal JSON formatting and structured event helpers across the repository.
"""

from __future__ import annotations

import collections.abc
import contextlib
import contextvars
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

logger = logging.getLogger("webhook_agent.telemetry.logging")

_LOG_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_webhook_log_context", default=None
)
_INDEXED_LABEL_KEYS: tuple[str, ...] = ("delivery_id", "repo", "item_id", "trace_id", "event")


def _normalize_context_fields(fields: collections.abc.Mapping[str, Any]) -> dict[str, Any]:
    """Drop empty context values and coerce indexed identifier fields to consistent types."""
    normalized: dict[str, Any] = {}
    for key, val in fields.items():
        if val is None or val == "":
            continue
        if key == "item_id":
            normalized[key] = str(val)
        else:
            normalized[key] = val
    return normalized


def get_log_context() -> dict[str, Any]:
    """Return a copy of the active structured logging context for the current task/thread."""
    return dict(_LOG_CONTEXT.get() or {})


def push_log_context(**fields: Any) -> contextvars.Token[dict[str, Any] | None]:
    """Push normalized correlation fields onto the ContextVar stack and return the reset token."""
    merged = dict(_LOG_CONTEXT.get() or {})
    merged.update(_normalize_context_fields(fields))
    return _LOG_CONTEXT.set(merged)


def pop_log_context(token: contextvars.Token[dict[str, Any] | None]) -> None:
    """Restore the structured logging context prior to the matching push_log_context."""
    _LOG_CONTEXT.reset(token)


def update_log_context(**fields: Any) -> None:
    """Merge non-empty correlation fields into the active logging context."""
    clean = _normalize_context_fields(fields)
    if not clean:
        return
    merged = dict(_LOG_CONTEXT.get() or {})
    merged.update(clean)
    _LOG_CONTEXT.set(merged)


@contextlib.contextmanager
def use_log_context(**fields: Any) -> Iterator[None]:
    """Bind structured logging context for the duration of a sync/async block."""
    token = push_log_context(**fields)
    try:
        yield
    finally:
        pop_log_context(token)


class LogContextFilter(logging.Filter):
    """Attach active ContextVar correlation fields to every LogRecord for Cloud Logging searchability."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = _LOG_CONTEXT.get() or {}
        existing = getattr(record, "json_fields", None)
        if ctx or isinstance(existing, collections.abc.Mapping):
            merged: dict[str, Any] = dict(ctx)
            if isinstance(existing, collections.abc.Mapping):
                merged.update(existing)
            if merged.get("item_id") is not None and merged.get("item_id") != "":
                merged["item_id"] = str(merged["item_id"])
            record.json_fields = merged

            existing_labels = getattr(record, "labels", None)
            label_dict: dict[str, str] = (
                {str(k): str(v) for k, v in existing_labels.items()}
                if isinstance(existing_labels, collections.abc.Mapping)
                else {}
            )
            for label_key in _INDEXED_LABEL_KEYS:
                val = merged.get(label_key)
                if val is not None and val != "" and label_key not in label_dict:
                    label_dict[label_key] = str(val)
            if label_dict:
                record.labels = label_dict
        return True


class UniversalJsonFormatter(logging.Formatter):
    """Formats LogRecords into single-line JSON strings matching Cloud Logging jsonPayload specs.

    Guarantees:
    - Never mutates or deletes record.json_fields, preserving caplog assertions and unit test inspections.
    - When formatting for CloudLoggingHandler, avoids duplicating top-level LogEntry fields inside jsonPayload
      while preserving exception tracebacks and JSON string payloads.
    - Produces strict, single-line JSON with ISO-8601 UTC timestamp, logger name, severity, and context.
    """

    def __init__(
        self,
        fmt: str | None = None,
        datefmt: str | None = None,
        style: str = "%",
        validate: bool = True,
        *,
        include_source_location: bool = True,
        is_cloud_logging_handler: bool = False,
    ) -> None:
        super().__init__(fmt=fmt, datefmt=datefmt)
        self.include_source_location = include_source_location
        self.is_cloud_logging_handler = is_cloud_logging_handler

    def format(self, record: logging.LogRecord) -> str:
        # Check if record carries structured extra json_fields or active correlation context
        json_fields = getattr(record, "json_fields", None)
        ctx = _LOG_CONTEXT.get() or {}

        # When running on CloudLoggingHandler, CloudLoggingHandler + CloudLoggingFilter already handle
        # timestamp, severity, labels.python_logger, sourceLocation, and json_fields -> jsonPayload.
        # Returning formatted message text (with exception traceback if present) avoids duplicating
        # top-level LogEntry fields inside jsonPayload.
        if self.is_cloud_logging_handler:
            if isinstance(record.msg, collections.abc.Mapping):
                msg = str(record.msg.get("event") or record.msg.get("message") or "")
            else:
                msg = record.getMessage()
            record.message = msg
            if record.exc_info:
                exc_text = self.formatException(record.exc_info)
                msg = f"{msg}\n{exc_text}" if msg else exc_text
            return msg

        # Base JSON payload fields
        iso_timestamp = (
            datetime.fromtimestamp(record.created, UTC).isoformat().replace("+00:00", "Z")
        )

        payload: dict[str, Any] = {
            "timestamp": iso_timestamp,
            "severity": record.levelname,
            "logger": record.name,
        }
        if ctx:
            payload.update(ctx)

        # Source code location metadata
        if self.include_source_location:
            payload["sourceLocation"] = {
                "file": record.pathname,
                "line": record.lineno,
                "function": record.funcName,
            }

        # Check if record.msg is already a mapping/dict
        if isinstance(record.msg, collections.abc.Mapping):
            payload.update(record.msg)
            if "message" not in record.msg:
                payload["message"] = str(record.msg.get("event") or "")
            record.message = str(payload.get("message") or "")
        else:
            formatted_msg = record.getMessage()
            record.message = formatted_msg
            # If formatted_msg is JSON, parse and unpack its fields
            if formatted_msg.startswith("{") and formatted_msg.endswith("}"):
                try:
                    parsed_json = json.loads(formatted_msg)
                    if isinstance(parsed_json, collections.abc.Mapping):
                        payload.update(parsed_json)
                        if "message" not in parsed_json:
                            payload["message"] = str(parsed_json.get("event") or "")
                    else:
                        payload["message"] = formatted_msg
                except Exception:
                    payload["message"] = formatted_msg
            else:
                payload["message"] = formatted_msg

        # Extract structured extra fields without mutating or deleting the record's attribute
        if isinstance(json_fields, collections.abc.Mapping):
            for k, v in json_fields.items():
                payload[k] = str(v) if k == "item_id" and v not in (None, "") else v

        # Attach formatted exception traceback if present
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)

        return json.dumps(payload, default=str)


def json_event(event: str, message: str | None = None, **kwargs: Any) -> str:
    """Format an event dictionary into a serialized JSON string for loggers.

    Args:
        event: Canonical event name (e.g. 'investigation_step', 'worker_started').
        message: Optional human-readable message string.
        **kwargs: Additional structured attributes to include in the JSON payload.

    Returns:
        A serialized JSON string.
    """
    payload: dict[str, Any] = {"event": event}
    if message is not None:
        payload["message"] = message
    payload.update(kwargs)
    return json.dumps(payload, default=str)


def json_log(**kwargs: Any) -> str:
    """Alias for json_event for flexible invocation and backward compatibility."""
    event = kwargs.pop("event", "unknown_event")
    return json_event(event=event, **kwargs)
