"""Pub/Sub worker — subscribes to events and delegates processing to WebhookProcessor.

This worker subscribes to a Pub/Sub subscription, processes each normalized
webhook event, and leverages the WebhookProcessor to handle routing, loop protection,
and agent execution.

Usage:
  export PUBSUB_PROJECT=cgj8702-webhook-agent
  export PUBSUB_SUBSCRIPTION=projects/$PUBSUB_PROJECT/subscriptions/webhooks-sub
  export GITHUB_APP_ID=12345
  export GITHUB_INSTALLATION_ID=67890
  export GITHUB_PRIVATE_KEY_PATH=/path/to/private-key.pem

  python -m webhook_agent.worker
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import random
import signal
import socket
import threading
import time
import warnings
from pathlib import Path
from typing import Any

import google.cloud.pubsub_v1 as pubsub_v1
import httpx
from github import GithubException
from google.api_core import exceptions as gcp_exceptions

from .processor import WebhookProcessor

logger = logging.getLogger("webhook_agent.worker")

# Delays for retrying transient failures (±20% jitter applied at runtime)
_RETRY_DELAYS = (5.0, 20.0)

# Silence verbose third-party loggers
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("google_genai._api_client").setLevel(logging.ERROR)
logging.getLogger("google_genai.models").setLevel(logging.ERROR)
logging.getLogger("google.auth").setLevel(logging.WARNING)
logging.getLogger("google_adk").setLevel(logging.ERROR)
logging.getLogger("google.adk").setLevel(logging.ERROR)
# ADK's Runner logs 'Root node failed' with exc_info on every failed invocation,
# duplicating the exception our orchestrator already logs once at the retry
# boundary. Suppress the per-attempt duplicate traceback while keeping other
# ADK ERROR records visible.
logging.getLogger("google_adk.google.adk.runners").setLevel(logging.CRITICAL)
# ADK's _node_runner logs 'Node execution failed with exception' + full
# traceback on every transient error; our execution.py already logs the same
# error with structured context at the retry boundary.
logging.getLogger("google_adk.google.adk.workflow").setLevel(logging.CRITICAL)
# Silence repetitive ADK experimental feature warnings
warnings.filterwarnings("ignore", category=UserWarning, module=r"google\.adk")


# ---------------------------------------------------------------------------
# Worker Watchdog & Heartbeat Telemetry
# ---------------------------------------------------------------------------
def get_heartbeat_path() -> Path:
    """Return worker heartbeat file path (XDG_RUNTIME_DIR or /tmp fallback)."""
    xdg_runtime = os.environ.get("XDG_RUNTIME_DIR")
    if xdg_runtime and os.path.isdir(xdg_runtime):
        return Path(xdg_runtime) / "hannibal-webhook-agent.heartbeat"
    return Path("/tmp/hannibal-webhook-agent.heartbeat")


def notify_systemd_watchdog() -> None:
    """Send WATCHDOG=1 notification to systemd notification socket if configured."""
    notify_socket = os.environ.get("NOTIFY_SOCKET")
    if not notify_socket:
        return
    try:
        sock_addr = notify_socket
        if sock_addr.startswith("@"):
            sock_addr = "\0" + sock_addr[1:]
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(
                b"WATCHDOG=1",
                sock_addr.encode("utf-8") if isinstance(sock_addr, str) else sock_addr,
            )
    except Exception as exc:
        logger.debug("Systemd watchdog notification skipped: %s", exc)


def touch_worker_heartbeat() -> None:
    """Touch the worker heartbeat file and notify systemd watchdog."""
    try:
        path = get_heartbeat_path()
        path.write_text(str(time.time()), encoding="utf-8")
    except Exception as exc:
        logger.debug("Failed to touch worker heartbeat file: %s", exc)
    notify_systemd_watchdog()


# ---------------------------------------------------------------------------
# Dead-letter publishing & transient error detection
# ---------------------------------------------------------------------------
def publish_dead_letter(
    publisher: pubsub_v1.PublisherClient, topic: str, original_msg: bytes
) -> bool:
    """Publish a failed message to the dead-letter topic. Returns True on success."""
    try:
        future = publisher.publish(topic, original_msg)
        _ = future.result(timeout=10.0)
        logger.debug("💀 Published dead-letter to %s", topic)
        return True
    except Exception:
        logger.exception("💥 Failed to publish dead-letter to %s", topic)
        return False


def _nack_messages(
    subscriber: Any,
    subscription_path: str,
    ack_ids: list[str],
    reason: str,
) -> None:
    """Explicitly nack Pub/Sub messages (ack deadline = 0) for immediate redelivery."""
    valid_ack_ids = [ack_id for ack_id in ack_ids if ack_id]
    if not valid_ack_ids:
        return
    logger.info("🔄 Nacking %d message(s) (%s)", len(valid_ack_ids), reason)
    try:
        subscriber.modify_ack_deadline(
            request={
                "subscription": subscription_path,
                "ack_ids": valid_ack_ids,
                "ack_deadline_seconds": 0,
            }
        )
    except Exception as exc:
        logger.warning("Failed to nack message(s) (%s): %s", reason, exc)


def _is_transient(exc: BaseException) -> bool:
    """Check if an exception represents a transient failure eligible for retry."""
    if isinstance(
        exc,
        (
            gcp_exceptions.ServiceUnavailable,
            gcp_exceptions.ResourceExhausted,
            gcp_exceptions.DeadlineExceeded,
            gcp_exceptions.InternalServerError,
        ),
    ):
        return True
    if isinstance(exc, GithubException):
        if exc.status in (429, 500, 502, 503, 504):
            return True
        if exc.status == 403 and "rate limit" in str(exc).lower():
            return True
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    try:
        from google.genai.errors import ServerError

        if isinstance(exc, ServerError):
            return True
    except ImportError:
        pass
    return False


# ---------------------------------------------------------------------------
# Pub/Sub Ack Deadline Heartbeat Extender
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _lease_extender(
    subscriber: pubsub_v1.SubscriberClient,
    subscription_path: str,
    ack_id: str,
    ack_deadline_seconds: int = 60,
    interval_seconds: float = 20.0,
) -> Any:
    """Periodically extend the Pub/Sub message ack deadline while processing is in flight."""
    stop_event = threading.Event()

    def _extend_once() -> None:
        try:
            subscriber.modify_ack_deadline(
                request={
                    "subscription": subscription_path,
                    "ack_ids": [ack_id],
                    "ack_deadline_seconds": ack_deadline_seconds,
                }
            )
        except Exception as exc:
            logger.debug("Pub/Sub lease extension heartbeat skipped: %s", exc)

    def _heartbeat() -> None:
        while True:
            if stop_event.wait(interval_seconds):
                break
            _extend_once()
            touch_worker_heartbeat()

    # Extend immediately on entry so short subscription ack deadlines (e.g. 10s)
    # do not expire before the first periodic heartbeat fires.
    _extend_once()
    thread = threading.Thread(target=_heartbeat, name="PubSubLeaseExtender", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop_event.set()
        thread.join(timeout=5.0)


def setup_cloud_logging() -> None:
    """Initialize Google Cloud Logging handler if available."""
    from webhook_agent.constants import DEFAULT_LOG_MODEL_THOUGHTS, DEFAULT_PUBSUB_PROJECT

    try:
        import google.cloud.logging

        # If model thoughts logging is enabled, ensure DEBUG level
        if os.environ.get("LOG_MODEL_THOUGHTS", DEFAULT_LOG_MODEL_THOUGHTS).lower() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            os.environ.setdefault("LOG_LEVEL", "DEBUG")

        log_level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
        log_level = getattr(logging, log_level_name, logging.INFO)

        project_id = os.environ.get("PUBSUB_PROJECT", DEFAULT_PUBSUB_PROJECT)
        client = google.cloud.logging.Client(project=project_id)
        client.setup_logging(log_level=log_level)

        # Attach LogContextFilter and UniversalJsonFormatter to handlers to ensure structured JSON searchability
        from webhook_agent.telemetry.logging import LogContextFilter, UniversalJsonFormatter

        context_filter = LogContextFilter()
        for handler in logging.getLogger().handlers:
            handler_name = type(handler).__name__
            is_cloud = "CloudLogging" in handler_name
            handler.addFilter(context_filter)
            handler.setFormatter(UniversalJsonFormatter(is_cloud_logging_handler=is_cloud))

        # Drop ADK Runner's per-attempt 'Root node failed' traceback
        # (our orchestrator logs it once instead).
        logging.getLogger("google_adk.google.adk.runners").setLevel(logging.CRITICAL)
        logging.getLogger("google_adk.google.adk.workflow").setLevel(logging.CRITICAL)
        warnings.filterwarnings("ignore", category=UserWarning, module=r"google\.adk")

        logger.info(
            "☁️ Google Cloud Logging initialized for project [%s] at level [%s]",
            project_id,
            log_level_name,
        )
    except Exception as exc:
        logger.warning("Could not initialize Google Cloud Logging handler: %s", exc)


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def main() -> int:
    from webhook_agent.constants import (
        DEFAULT_PUBSUB_DEAD_LETTER_TOPIC,
        DEFAULT_PUBSUB_SUBSCRIPTION,
    )

    setup_cloud_logging()
    subscription = os.environ.get("PUBSUB_SUBSCRIPTION", DEFAULT_PUBSUB_SUBSCRIPTION)
    dead_letter_topic = os.environ.get("PUBSUB_DEAD_LETTER_TOPIC", DEFAULT_PUBSUB_DEAD_LETTER_TOPIC)

    try:
        # We instantiate the processor here to validate environment variables early
        processor = WebhookProcessor()
    except KeyError as exc:
        logger.error("Missing required environment variable: %s", exc)
        return 3

    subscriber = pubsub_v1.SubscriberClient()
    publisher = pubsub_v1.PublisherClient()

    subscription_path = subscription
    shutdown_event = threading.Event()

    def _signal_handler(signum: int, frame: Any) -> None:
        if shutdown_event.is_set():
            return  # Already shutting down; ignore repeated signals
        logger.info("🛑 Signal %s received, initiating graceful shutdown...", signum)
        shutdown_event.set()

    signal.signal(signal.SIGINT, _signal_handler)
    signal.signal(signal.SIGTERM, _signal_handler)

    REVIEW_RESUME_INTERVAL_SECONDS = int(os.environ.get("REVIEW_RESUME_INTERVAL_SECONDS", "60"))
    last_review_resume_sweep = 0.0
    review_resume_enabled = os.environ.get("ENABLE_REVIEW_RESUME", "0") in (
        "1",
        "true",
        "True",
    )

    logger.info(
        "🚀 Starting sequential subscriber loop on %s",
        subscription_path,
        extra={
            "json_fields": {
                "event": "worker_started",
                "subscription": subscription_path,
            }
        },
    )
    while not shutdown_event.is_set():
        touch_worker_heartbeat()
        now = time.time()

        # Periodic Review Checkpoint Resume Sweep (Every 60s when ENABLE_REVIEW_RESUME=1)
        if (
            review_resume_enabled
            and now - last_review_resume_sweep >= REVIEW_RESUME_INTERVAL_SECONDS
        ):
            last_review_resume_sweep = now
            try:
                from .state.review_checkpoint import (
                    build_resume_payload,
                    review_checkpoint_manager,
                )

                resumables = review_checkpoint_manager.list_resumable()
                if resumables:
                    logger.info("🔁 Found %d resumable review checkpoint(s)", len(resumables))
                    for checkpoint in resumables:
                        try:
                            resume_payload = build_resume_payload(checkpoint)
                            from webhook_agent.telemetry.logging import use_log_context

                            cp_repo = (
                                (resume_payload.get("repository") or {}).get("full_name", "")
                                if isinstance(resume_payload, dict)
                                else ""
                            )
                            cp_raw = (
                                (resume_payload.get("raw_payload") or {})
                                if isinstance(resume_payload, dict)
                                else {}
                            )
                            cp_item = (
                                (cp_raw.get("pull_request") or {}).get("number")
                                if isinstance(cp_raw, dict)
                                else None
                            )
                            with use_log_context(
                                repo=cp_repo,
                                item_id=str(cp_item) if cp_item is not None else "",
                                delivery_id=str(resume_payload.get("delivery_id") or "")
                                if isinstance(resume_payload, dict)
                                else "",
                                event="pull_request.resume",
                            ):
                                processor.process_event(resume_payload)
                        except Exception as cp_err:
                            cp_id = (
                                checkpoint.get("doc_id") or checkpoint.get("pr_number")
                                if isinstance(checkpoint, dict)
                                else repr(checkpoint)
                            )
                            logger.warning("Review resume checkpoint %r failed: %s", cp_id, cp_err)
            except Exception as resume_err:
                logger.warning("Review resume sweep error: %s", resume_err)

        try:
            # Pull exactly one message synchronously
            response = subscriber.pull(
                request={"subscription": subscription_path, "max_messages": 1},
                timeout=30.0,
            )
        except gcp_exceptions.DeadlineExceeded:
            # Transient deadline error - just continue polling
            logger.debug("⏱️ Pull deadline exceeded, continuing...")
            continue
        except gcp_exceptions.GoogleAPICallError as e:
            # Retryable API error - log and continue
            logger.warning("📡 API call error during pull: %s", e)
            continue
        except Exception:
            # Unexpected error during pull - log and continue
            logger.exception("💥 Unexpected error during pull, continuing...")
            continue

        if not response.received_messages:
            continue

        # Explicitly nack pulled messages if shutdown began during subscriber.pull()
        if shutdown_event.is_set():
            _nack_messages(
                subscriber,
                subscription_path,
                [rm.ack_id for rm in response.received_messages],
                "shutdown initiated",
            )
            break

        message = response.received_messages[0].message
        ack_id = response.received_messages[0].ack_id
        msg_short_id = str(message.message_id)[-4:]
        touch_worker_heartbeat()

        from webhook_agent.telemetry.logging import use_log_context

        try:
            payload = json.loads(message.data.decode())
            msg_repo_obj = (payload.get("repository") or {}) if isinstance(payload, dict) else {}
            msg_repo = msg_repo_obj.get("full_name", "") if isinstance(msg_repo_obj, dict) else ""
            msg_delivery_id = (
                str(payload.get("delivery_id") or "") if isinstance(payload, dict) else ""
            )
            msg_event = str(payload.get("event_name") or "") if isinstance(payload, dict) else ""
            with use_log_context(
                pubsub_message_id=msg_short_id,
                delivery_id=msg_delivery_id,
                repo=msg_repo,
                event=msg_event,
            ):
                logger.debug("📥 Received message: %s", msg_short_id)
                # Delegate all routing, filtering, and execution to the processor
                # Extend Pub/Sub ack deadline periodically during long-running processing
                max_attempts = len(_RETRY_DELAYS) + 1
                aborted_for_shutdown = False
                with _lease_extender(subscriber, subscription_path, ack_id):
                    for attempt in range(max_attempts):
                        try:
                            processor.process_event(payload)
                            break
                        except Exception as exc:
                            if attempt + 1 < max_attempts and _is_transient(exc):
                                base_delay = _RETRY_DELAYS[attempt]
                                jittered_delay = base_delay * random.uniform(0.8, 1.2)
                                logger.warning(
                                    "⚠️ Transient failure on attempt %d/%d for message %s: %s. Retrying in %.2fs...",
                                    attempt + 1,
                                    max_attempts,
                                    msg_short_id,
                                    exc,
                                    jittered_delay,
                                )
                                if jittered_delay > 0 and shutdown_event.wait(jittered_delay):
                                    aborted_for_shutdown = True
                                    break
                                continue
                            raise

                if aborted_for_shutdown:
                    _nack_messages(
                        subscriber,
                        subscription_path,
                        [ack_id],
                        "shutdown during retry backoff",
                    )
                    break

                subscriber.acknowledge(
                    request={"subscription": subscription_path, "ack_ids": [ack_id]}
                )
                logger.debug("✅ Acked message: %s", msg_short_id)
        except Exception as exc:
            if _is_transient(exc):
                logger.warning(
                    "⚠️ Transient retries exhausted for message %s (%s); "
                    "nacking for Pub/Sub redelivery instead of dead-lettering.",
                    str(message.message_id)[-4:],
                    exc,
                )
                _nack_messages(
                    subscriber,
                    subscription_path,
                    [ack_id],
                    "transient retries exhausted",
                )
                continue
            logger.exception(
                "💥 Processing failed for message %s",
                str(message.message_id)[-4:],
            )
            if dead_letter_topic:
                if publish_dead_letter(publisher, dead_letter_topic, message.data):
                    subscriber.acknowledge(
                        request={"subscription": subscription_path, "ack_ids": [ack_id]}
                    )
                else:
                    logger.error(
                        "💥 Failed to publish message %s to dead-letter topic; leaving unacked",
                        str(message.message_id)[-4:],
                    )
            else:
                # Let Pub/Sub redeliver by not acking
                logger.debug("🔄 Not acking message to allow retry")

    return 0


if __name__ == "__main__":
    from webhook_agent.telemetry.logging import LogContextFilter, UniversalJsonFormatter

    log_level_name = os.environ.get("LOG_LEVEL", "INFO").upper()
    handler = logging.StreamHandler()
    handler.addFilter(LogContextFilter())
    handler.setFormatter(UniversalJsonFormatter())
    logging.basicConfig(
        level=getattr(logging, log_level_name, logging.INFO),
        handlers=[handler],
        force=True,
    )
    raise SystemExit(main())
