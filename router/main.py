"""GitHub webhook ingress: verify, filter, normalize, and publish to Pub/Sub.

Deployed as a Cloud Function (source upload + ``requirements.txt``), entry point
``github_webhook_router``. This is the trust boundary: the HMAC signature is verified over
the raw body before anything else touches it.
"""

from __future__ import annotations

import contextlib
import contextvars
import hashlib
import hmac
import json
import logging
import os
import sys
from collections.abc import Iterator
from typing import Any

import functions_framework
from google.cloud import pubsub_v1

_ROUTER_LOG_CONTEXT: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "_router_log_context", default=None
)


class _RouterContextFilter(logging.Filter):
    """Attach active router ContextVar fields to LogRecord.json_fields."""

    def __init__(self, context_var: contextvars.ContextVar[dict[str, Any] | None]) -> None:
        super().__init__()
        self._context_var = context_var

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = self._context_var.get() or {}
        existing = getattr(record, "json_fields", None)
        if ctx or isinstance(existing, dict):
            merged = dict(ctx)
            if isinstance(existing, dict):
                merged.update(existing)
            record.json_fields = merged
        return True


class _CloudRunJsonFormatter(logging.Formatter):
    """Format router log records as single-line Cloud Run structured JSON."""

    def __init__(
        self, context_var: contextvars.ContextVar[dict[str, Any] | None] | None = None
    ) -> None:
        super().__init__()
        self._context_var = context_var

    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            msg = f"{msg}\n{exc_text}" if msg else exc_text

        payload: dict[str, Any] = {
            "severity": record.levelname,
            "message": msg,
            "logger": record.name,
        }
        ctx = (self._context_var.get() or {}) if self._context_var is not None else {}
        if ctx:
            payload.update(ctx)
        extra_fields = getattr(record, "json_fields", None)
        if isinstance(extra_fields, dict):
            payload.update(extra_fields)

        trace = payload.pop("trace", None)
        if trace:
            payload["logging.googleapis.com/trace"] = trace
        label_keys = ("delivery_id", "repo", "item_id", "event")
        labels = {k: str(payload[k]) for k in label_keys if payload.get(k) not in (None, "")}
        if labels:
            payload["logging.googleapis.com/labels"] = labels

        return json.dumps(payload, default=str)


def _init_router_logger() -> logging.Logger:
    log = logging.getLogger(__name__)
    log.filters = [f for f in log.filters if type(f).__name__ != "_RouterContextFilter"]
    log.addFilter(_RouterContextFilter(_ROUTER_LOG_CONTEXT))
    log.handlers = [
        h
        for h in log.handlers
        if type(getattr(h, "formatter", None)).__name__ != "_CloudRunJsonFormatter"
    ]
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_CloudRunJsonFormatter(_ROUTER_LOG_CONTEXT))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    return log


logger = _init_router_logger()


@contextlib.contextmanager
def _router_log_context(**fields: Any) -> Iterator[None]:
    clean = {k: v for k, v in fields.items() if v not in (None, "")}
    merged = {**(_ROUTER_LOG_CONTEXT.get() or {}), **clean}
    token = _ROUTER_LOG_CONTEXT.set(merged)
    try:
        yield
    finally:
        _ROUTER_LOG_CONTEXT.reset(token)


# Stay safely below Pub/Sub's 10 MB hard message limit.
MAX_PUBSUB_PAYLOAD_BYTES = int(9.5 * 1024 * 1024)

# Events dropped at the perimeter before they ever cost a Pub/Sub round trip.
#
# The first three cannot be unsubscribed (GitHub delivers them to every App);
# the rest we *could* unsubscribe, but drop here as defense-in-depth so a
# re-subscription can't silently reintroduce them. Kept as a named constant so
# tests can assert it stays a strict subset of the worker's suppression list
# (see src/webhook_agent/processor.py).
PERIMETER_FILTER_EVENTS: frozenset[str] = frozenset(
    {
        "check_run",
        "status",
        "installation",
        "installation_repositories",
        "installation_target",
        "pull_request_review_thread",
        "workflow_run",
        "workflow_job",
        "star",
        "watch",
        "fork",
        "release",
        "sponsorship",
        "milestone",
    }
)

# Top-level keys that appear only on repo-scoped deliveries. Every installation lifecycle
# payload carries "installation" *and* none of these; every repo event carries "repository".
# This is what lets us classify from the signed body instead of the unsigned header.
_REPO_SCOPED_KEYS: frozenset[str] = frozenset(
    {
        "repository",
        "issue",
        "pull_request",
        "comment",
        "review",
    }
)


def _get_required_env(name: str) -> str:
    """Return a required environment variable, or fail the cold start loudly.

    Validating at import makes a misconfigured revision fail its startup probe rather than
    silently rejecting every webhook with 401 forever.
    """
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


PUBSUB_PROJECT = _get_required_env("PUBSUB_PROJECT")
PUBSUB_TOPIC = _get_required_env("PUBSUB_TOPIC")
WEBHOOK_SECRET = _get_required_env("WEBHOOK_SECRET")

_publisher: pubsub_v1.PublisherClient | None = None


def _get_publisher() -> pubsub_v1.PublisherClient:
    """Return the shared Pub/Sub client, constructing it on first use.

    Constructing at import resolves credentials at import, which makes the module
    unimportable without GCP credentials (so it cannot be unit tested) and turns a
    credential problem into an import-time crash. One client is still reused across warm
    invocations.
    """
    global _publisher
    if _publisher is None:
        _publisher = pubsub_v1.PublisherClient()
    return _publisher


def verify_signature(payload_body: bytes, signature_header: str) -> bool:
    """Verify GitHub's HMAC-SHA256 signature over the raw request body."""
    if not signature_header:
        return False
    if not WEBHOOK_SECRET:
        return False
    try:
        sha_name, signature = signature_header.split("=")
    except ValueError:
        return False
    if sha_name != "sha256":
        return False

    mac = hmac.new(WEBHOOK_SECRET.encode(), msg=payload_body, digestmod=hashlib.sha256)
    return hmac.compare_digest(mac.hexdigest(), signature)


def _body_event_class(body: dict[str, Any]) -> str:
    """Classify a delivery from its *signed* body.

    Returns ``"ping"``, ``"installation"``, or ``"unknown"``. The body cannot yield the full
    event name -- GitHub puts that in the unsigned ``X-GitHub-Event`` header, and several
    payloads share top-level keys -- but it can decide the two cases this router acts on.
    """
    # ping is the only payload carrying `zen`, and the only one with no `action`.
    if "zen" in body and "action" not in body:
        return "ping"
    # Installation lifecycle deliveries are the only ones carrying `installation` without a
    # repo-scoped object. `installation` alone is not a discriminator: every App delivery
    # includes it.
    if "installation" in body and _REPO_SCOPED_KEYS.isdisjoint(body):
        return "installation"
    return "unknown"


def normalize_payload(
    event_name: str,
    raw_payload: dict[str, Any],
    delivery_id: str,
) -> dict[str, Any]:
    """Normalize a delivery into the envelope the worker consumes.

    ``installation_id`` is flattened to a top-level int because the worker reads
    ``event_data["installation_id"]``; sending only the nested ``installation`` object left
    that key permanently ``None``.
    """
    installation = raw_payload.get("installation")
    return {
        "delivery_id": delivery_id,
        "event_name": event_name,
        "action": raw_payload.get("action"),
        "sender": raw_payload.get("sender"),
        "installation": installation,
        "installation_id": installation.get("id") if isinstance(installation, dict) else None,
        "repository": raw_payload.get("repository"),
        "raw_payload": raw_payload,
    }


def _attribute(value: Any) -> str:
    """Render a Pub/Sub attribute, returning ``""`` for ``None``."""
    return "" if value is None else str(value)


def _publish(
    normalized: dict[str, Any],
    delivery_id: str,
    event_type: str,
    payload_bytes: bytes | None = None,
) -> None:
    """Publish the normalized envelope, with a bounded wait."""
    publisher = _get_publisher()
    if PUBSUB_TOPIC.startswith("projects/"):
        topic = PUBSUB_TOPIC
    else:
        topic = publisher.topic_path(PUBSUB_PROJECT, PUBSUB_TOPIC)

    repository = normalized.get("repository")
    repository_full_name = repository.get("full_name", "") if isinstance(repository, dict) else ""
    data = payload_bytes if payload_bytes is not None else json.dumps(normalized).encode("utf-8")

    future = publisher.publish(
        topic,
        data,
        delivery_id=delivery_id,
        event_name=event_type,
        action=_attribute(normalized.get("action")),
        repository=_attribute(repository_full_name),
        installation_id=_attribute(normalized.get("installation_id")),
    )
    # A client-side timeout does not cancel an in-flight publish. If it lands anyway, the
    # worker's delivery_id dedup cache absorbs GitHub's retry.
    future.result(timeout=5.0)


@functions_framework.http
def github_webhook_router(request: Any) -> tuple[str | dict[str, Any], int]:
    """Cloud Function entry point."""
    if request.method == "GET":
        return {"status": "healthy"}, 200
    if request.method != "POST":
        return "Method Not Allowed", 405

    payload_body = request.get_data()
    signature_header = request.headers.get("X-Hub-Signature-256") or ""
    event_type = request.headers.get("X-GitHub-Event", "unknown")
    delivery_id = request.headers.get("X-GitHub-Delivery", "unknown")

    # 1. Verify the signature over the raw bytes before anything else touches them.
    if not verify_signature(payload_body, signature_header):
        return "Unauthorized: Signature mismatch", 401

    # 2. Strict decode + parse. A malformed body is the caller's fault, so it is a 400:
    #    a 5xx would ask GitHub to redeliver a request that can never succeed.
    try:
        body = json.loads(payload_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "Bad Request: malformed JSON body", 400
    if not isinstance(body, dict):
        return "Bad Request: payload root must be an object", 400

    # 3. The body is signed; the header is not. Decide from the body, and reject a header
    #    that positively disagrees rather than trusting it.
    body_class = _body_event_class(body)

    if body_class == "ping":
        return {"msg": "pong"}, 200

    installation_events = {
        "installation",
        "installation_repositories",
        "installation_target",
    }

    if event_type in installation_events and not _REPO_SCOPED_KEYS.isdisjoint(body):
        # Header claims an installation event, but the body carries repo-scoped keys.
        return "Bad Request: event type does not match payload", 400

    if (
        body_class == "installation"
        and event_type not in PERIMETER_FILTER_EVENTS
        and event_type != "unknown"
    ):
        # Body is an installation payload, but header claims an unrelated non-perimeter event.
        return "Bad Request: event type does not match payload", 400

    if event_type in PERIMETER_FILTER_EVENTS or body_class == "installation":
        return "Event acknowledged and dropped by perimeter filter", 202

    # 4. Publish (guard against Pub/Sub's 10 MB hard limit).
    normalized = normalize_payload(event_type, body, delivery_id)
    repository = normalized.get("repository")
    repo_name = repository.get("full_name", "") if isinstance(repository, dict) else ""
    pr_or_issue = normalized.get("raw_payload") or {}
    item_num = (
        (pr_or_issue.get("pull_request") or {}).get("number")
        or (pr_or_issue.get("issue") or {}).get("number")
        if isinstance(pr_or_issue, dict)
        else None
    )
    action = str(normalized.get("action") or "")
    canonical_event = f"{event_type}.{action}" if action else event_type
    trace_header = request.headers.get("X-Cloud-Trace-Context") or ""
    project_id = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("PUBSUB_PROJECT") or ""
    trace_resource = ""
    if trace_header and project_id:
        trace_id = trace_header.split("/", 1)[0].strip()
        if trace_id:
            trace_resource = f"projects/{project_id}/traces/{trace_id}"

    with _router_log_context(
        delivery_id=delivery_id,
        event=canonical_event,
        repo=repo_name,
        item_id=str(item_num) if item_num is not None else "",
        trace=trace_resource,
    ):
        envelope_bytes = json.dumps(normalized).encode("utf-8")
        if len(envelope_bytes) > MAX_PUBSUB_PAYLOAD_BYTES:
            logger.warning(
                "Dropping oversized webhook payload (%d bytes > %d bytes) (delivery=%s event=%s)",
                len(envelope_bytes),
                MAX_PUBSUB_PAYLOAD_BYTES,
                delivery_id,
                event_type,
                extra={
                    "json_fields": {
                        "payload_bytes": len(envelope_bytes),
                        "max_bytes": MAX_PUBSUB_PAYLOAD_BYTES,
                    }
                },
            )
            return "Event acknowledged and dropped: payload exceeds Pub/Sub size limit", 202

        try:
            _publish(normalized, delivery_id, event_type, payload_bytes=envelope_bytes)
        except Exception:
            logger.exception("Publish failed (delivery=%s event=%s)", delivery_id, event_type)
            return "Internal Server Error", 500

    return "Event normalized and queued successfully", 202
