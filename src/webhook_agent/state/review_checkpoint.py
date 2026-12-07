"""Durable PR review checkpointing with 14-day sliding TTL for pause & resume workflows."""

from __future__ import annotations

import contextlib
import datetime
import logging
import os
import threading
import time
import uuid
from typing import Any

from webhook_agent.constants import DEFAULT_FIRESTORE_PROJECT

logger = logging.getLogger("webhook_agent.state.review_checkpoint")

firestore: Any = None
try:
    import google.cloud.firestore as _firestore

    firestore = _firestore
    _HAS_FIRESTORE = True
except ImportError:
    _HAS_FIRESTORE = False


def _safe_doc_id(repo: str, pr_number: int, head_sha: str) -> str:
    """Generate a Firestore-safe document ID pinned to repo, PR, and commit SHA."""
    safe_repo = repo.replace("/", "__")
    return f"{safe_repo}__{pr_number}__{head_sha}"


def _parse_safe_doc_id(doc_id: str) -> tuple[str, int, str] | None:
    """Recover ``(repo, pr_number, head_sha)`` from a canonical checkpoint document ID."""
    if not isinstance(doc_id, str) or "__" not in doc_id:
        return None
    parts = doc_id.rsplit("__", 2)
    if len(parts) != 3:
        return None
    safe_repo, pr_str, head_sha = parts
    if not safe_repo or not pr_str.isdigit() or not head_sha:
        return None
    return (safe_repo.replace("__", "/"), int(pr_str), head_sha)


MAX_CHECKPOINT_DIFF_BYTES = 400 * 1024  # 400 KiB max for PR diff
MAX_CHECKPOINT_DOSSIER_BYTES = 500 * 1024  # 500 KiB max for precompiled dossier
MAX_CHECKPOINT_REVIEWS_BYTES = 100 * 1024  # 100 KiB max for prior bot reviews / inline context
DEFAULT_MAX_LOCAL_CACHE_ENTRIES = 256


def _normalize_utc_datetime(value: Any, fallback_ts: Any = None) -> datetime.datetime | None:
    """Normalize a datetime, ISO string, or unix timestamp into a UTC-aware datetime."""
    if isinstance(value, datetime.datetime):
        return (
            value.replace(tzinfo=datetime.UTC)
            if value.tzinfo is None
            else value.astimezone(datetime.UTC)
        )
    if isinstance(value, str):
        with contextlib.suppress(ValueError, TypeError):
            parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
            return (
                parsed.replace(tzinfo=datetime.UTC)
                if parsed.tzinfo is None
                else parsed.astimezone(datetime.UTC)
            )
    if fallback_ts is not None:
        with contextlib.suppress(TypeError, ValueError, OSError, OverflowError):
            return datetime.datetime.fromtimestamp(float(fallback_ts), tz=datetime.UTC)
    return None


def _parse_event_name_and_action(canonical: str) -> tuple[str, str]:
    """Derive GitHub webhook ``(event_name, action)`` from a canonical event string."""
    if canonical == "pull_request_review_requested":
        return ("pull_request", "review_requested")
    if "." in canonical:
        event_name, action = canonical.split(".", 1)
        return (event_name, action)
    return (canonical or "pull_request", "")


def _guard_payload_size(text: str, max_bytes: int, label: str) -> str:
    """Ensure string payload does not exceed max_bytes for Firestore 1MiB document limit."""
    if not text:
        return text
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    truncated = encoded[:max_bytes].decode("utf-8", errors="ignore")
    return (
        f"{truncated}\n\n[TRUNCATED: {label} exceeded {max_bytes // 1024} KiB document size guard]"
    )


class ReviewCheckpointManager:
    """Manages durable pre-audit dossiers and PR review state across halts and resumptions.

    Enables rate-limited or interrupted reviews to resume directly from the LLM inference
    phase without re-running deterministic AST parsing, symbol graph, or test impact analysis.
    Uses a 14-day sliding TTL on Firestore documents.
    """

    def __init__(
        self,
        collection_name: str = "review_checkpoints",
        sliding_ttl_days: int = 14,
        max_local_cache: int = DEFAULT_MAX_LOCAL_CACHE_ENTRIES,
    ) -> None:
        self.collection_name = collection_name
        self.sliding_ttl_days = sliding_ttl_days
        self._max_local_cache = max(1, max_local_cache)
        self._db: Any = None
        self._initialized = False
        self._local_cache: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _prune_local_cache_locked(self, now_ts: float) -> None:
        """Evict expired entries and enforce ``_max_local_cache`` while holding ``self._lock``."""
        expired_keys = [
            key
            for key, entry in self._local_cache.items()
            if float(entry.get("expire_at_ts", 0)) <= now_ts
        ]
        for key in expired_keys:
            del self._local_cache[key]
        overflow = len(self._local_cache) - self._max_local_cache
        if overflow > 0:
            for key in list(self._local_cache.keys())[:overflow]:
                del self._local_cache[key]

    def _upsert_local_cache_locked(self, doc_id: str, entry: dict[str, Any], now_ts: float) -> None:
        """Insert/refresh a cache entry (LRU order) and prune expired/excess entries."""
        self._local_cache.pop(doc_id, None)
        self._local_cache[doc_id] = entry
        self._prune_local_cache_locked(now_ts)

    def _get_db(self) -> Any | None:
        if not self._initialized:
            self._initialized = True
            # Opt-in gate: Firestore checkpoint persistence requires
            # ENABLE_REVIEW_CHECKPOINT=1 (load_secrets.sh sets it for the
            # service; .envrc for local dev). IAM prerequisite: roles/datastore.user
            # for webhook-agent-sa in cgj8702-webhook-agent — without it every
            # op throws 403, so default to local memory instead of log spam.
            enabled = os.getenv("ENABLE_REVIEW_CHECKPOINT", "0").lower() in (
                "1",
                "true",
            )
            if _HAS_FIRESTORE and enabled:
                try:
                    project_id = (
                        os.getenv("FIRESTORE_PROJECT_ID")
                        or os.getenv("PUBSUB_PROJECT")
                        or DEFAULT_FIRESTORE_PROJECT
                    )
                    self._db = firestore.Client(project=project_id)
                    logger.debug(
                        "Initialized ReviewCheckpointManager in Firestore [%s]", project_id
                    )
                except Exception as exc:
                    logger.warning("Could not initialize Firestore client for checkpoints: %s", exc)
            elif _HAS_FIRESTORE:
                logger.debug(
                    "ReviewCheckpointManager using local memory "
                    "(set ENABLE_REVIEW_CHECKPOINT=1 for Firestore)"
                )
        return self._db

    def get_checkpoint(self, repo: str, pr_number: int, head_sha: str) -> dict[str, Any] | None:
        """Fetch an active checkpoint for the pinned PR commit."""
        doc_id = _safe_doc_id(repo, pr_number, head_sha)
        db = self._get_db()
        if db is not None:
            try:
                doc = db.collection(self.collection_name).document(doc_id).get()
                if doc.exists:
                    data = doc.to_dict() or {}
                    now = datetime.datetime.now(datetime.UTC)
                    expire_at = _normalize_utc_datetime(
                        data.get("expire_at"), fallback_ts=data.get("expire_at_ts")
                    )
                    if expire_at is not None and expire_at < now:
                        logger.debug("Checkpoint %s expired; ignoring", doc_id)
                        with self._lock:
                            self._local_cache.pop(doc_id, None)
                        return None
                    return data
            except Exception as exc:
                logger.debug("Checkpoint %s using local fallback (Firestore: %s)", doc_id, exc)

        with self._lock:
            now_ts = datetime.datetime.now(datetime.UTC).timestamp()
            self._prune_local_cache_locked(now_ts)
            local = self._local_cache.get(doc_id)
            if local:
                self._local_cache.pop(doc_id, None)
                self._local_cache[doc_id] = local
                return dict(local)
        return None

    def get_resumable(self, repo: str, pr_number: int, head_sha: str) -> dict[str, Any] | None:
        """Fetch a rate_limited checkpoint if its resume_after backoff has elapsed.

        Returns:
            The checkpoint dictionary if status == "rate_limited" and now >= resume_after;
            otherwise returns None.
        """
        checkpoint = self.get_checkpoint(repo, pr_number, head_sha)
        if not checkpoint:
            return None

        status = checkpoint.get("status")
        if status != "rate_limited":
            return None

        now = datetime.datetime.now(datetime.UTC)
        target_resume = _normalize_utc_datetime(
            checkpoint.get("resume_after"),
            fallback_ts=checkpoint.get("resume_after_ts"),
        )

        doc_id = _safe_doc_id(repo, pr_number, head_sha)
        if target_resume is not None and now < target_resume:
            remaining = (target_resume - now).total_seconds()
            logger.info(
                "⏳ Checkpoint %s is rate_limited but backoff has not expired yet (%.1fs remaining)",
                doc_id,
                remaining,
            )
            return None

        logger.info(
            "🚀 Checkpoint %s is resumable (status: rate_limited, backoff expired)",
            doc_id,
        )
        return checkpoint

    def list_resumable(self) -> list[dict[str, Any]]:
        """List all rate_limited checkpoints whose resume_after timestamp has elapsed.

        Queries Firestore if configured; otherwise inspects the in-memory cache.
        """
        now = datetime.datetime.now(datetime.UTC)
        resumable_docs: list[dict[str, Any]] = []

        db = self._get_db()
        if db is not None and firestore is not None:
            try:
                query = db.collection(self.collection_name).where(
                    filter=firestore.FieldFilter("status", "==", "rate_limited")
                )
                for doc in query.stream():
                    data = doc.to_dict() or {}
                    expire_at = _normalize_utc_datetime(
                        data.get("expire_at"), fallback_ts=data.get("expire_at_ts")
                    )
                    if expire_at is not None and expire_at < now:
                        continue
                    res_after = _normalize_utc_datetime(
                        data.get("resume_after"), fallback_ts=data.get("resume_after_ts")
                    )
                    if res_after is None or now >= res_after:
                        if (
                            not data.get("repo")
                            or not data.get("pr_number")
                            or not data.get("head_sha")
                        ):
                            raw_doc_id = getattr(doc, "id", None)
                            parsed = (
                                _parse_safe_doc_id(raw_doc_id)
                                if isinstance(raw_doc_id, str)
                                else None
                            )
                            if parsed is not None:
                                data.setdefault("repo", parsed[0])
                                data.setdefault("pr_number", parsed[1])
                                data.setdefault("head_sha", parsed[2])
                        if (
                            not data.get("repo")
                            or not data.get("pr_number")
                            or not data.get("head_sha")
                        ):
                            logger.warning(
                                "Skipping malformed resumable checkpoint without repo/pr_number/head_sha: %s",
                                getattr(doc, "id", "<unknown>"),
                            )
                            continue
                        resumable_docs.append(data)
                return resumable_docs
            except Exception as exc:
                logger.debug("Failed to list resumable checkpoints from Firestore: %s", exc)

        with self._lock:
            now_ts = now.timestamp()
            self._prune_local_cache_locked(now_ts)
            for entry in self._local_cache.values():
                if entry.get("status") == "rate_limited":
                    res_after = _normalize_utc_datetime(
                        entry.get("resume_after"), fallback_ts=entry.get("resume_after_ts")
                    )
                    if res_after is None or now >= res_after:
                        resumable_docs.append(dict(entry))

        return resumable_docs

    def save_checkpoint(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        canonical: str,
        precompiled_dossier: str = "",
        pr_diff: str = "",
        diff_sha: str = "",
        changed_files: list[str] | None = None,
        status: str = "pending",
        last_error: str | None = None,
        delivery_id: str | None = None,
        sender: str | None = None,
        comment_body: str | None = None,
        installation_id: int | str | None = None,
        resume_after: datetime.datetime | None = None,
        base_sha: str = "",
        previous_bot_reviews: str = "",
        review_round_number: int | None = None,
        prior_reviews_had_request_changes: bool = False,
        prior_reviews_had_findings: bool = False,
        prior_actionable_findings: list[dict[str, Any]] | None = None,
        inline_code_context: str = "",
    ) -> bool:
        """Save or update a checkpoint with fresh 14-day sliding TTL and payload size guards."""
        doc_id = _safe_doc_id(repo, pr_number, head_sha)
        now = datetime.datetime.now(datetime.UTC)
        now_ts = now.timestamp()
        expire_at = now + datetime.timedelta(days=self.sliding_ttl_days)
        normalized_resume_after = _normalize_utc_datetime(resume_after)

        # Apply document size guard for Firestore 1 MiB limit
        safe_dossier = _guard_payload_size(
            precompiled_dossier, MAX_CHECKPOINT_DOSSIER_BYTES, "Precompiled dossier"
        )
        safe_diff = _guard_payload_size(pr_diff, MAX_CHECKPOINT_DIFF_BYTES, "PR diff")
        safe_reviews = _guard_payload_size(
            previous_bot_reviews, MAX_CHECKPOINT_REVIEWS_BYTES, "Previous bot reviews"
        )
        safe_inline_context = _guard_payload_size(
            inline_code_context, MAX_CHECKPOINT_REVIEWS_BYTES, "Inline code context"
        )

        # Never downgrade status: preserve existing completed or rate_limited status
        with self._lock:
            existing = self._local_cache.get(doc_id)
            if (
                existing
                and existing.get("status") in ("completed", "rate_limited")
                and status == "pending"
            ):
                status = str(existing.get("status"))

        payload: dict[str, Any] = {
            "repo": repo,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "canonical": canonical,
            "status": status,
            "precompiled_dossier": safe_dossier,
            "pr_diff": safe_diff,
            "diff_sha": diff_sha or "",
            "changed_files": list(changed_files or []),
            "updated_at": firestore.SERVER_TIMESTAMP if _HAS_FIRESTORE else now.isoformat(),
            "expire_at": expire_at,
            "last_error": last_error,
            "delivery_id": delivery_id or "",
            "sender": sender or "",
            "comment_body": comment_body or "",
            "installation_id": installation_id,
        }
        if normalized_resume_after is not None:
            payload["resume_after"] = normalized_resume_after
        if base_sha:
            payload["base_sha"] = base_sha
        if safe_reviews:
            payload["previous_bot_reviews"] = safe_reviews
        if review_round_number is not None:
            payload["review_round_number"] = review_round_number
        if prior_reviews_had_request_changes:
            payload["prior_reviews_had_request_changes"] = True
        if prior_reviews_had_findings:
            payload["prior_reviews_had_findings"] = True
        if prior_actionable_findings:
            payload["prior_actionable_findings"] = list(prior_actionable_findings[:50])
        if safe_inline_context:
            payload["inline_code_context"] = safe_inline_context

        # Update bounded local cache
        with self._lock:
            local_entry = dict(payload)
            local_entry["expire_at_ts"] = expire_at.timestamp()
            if normalized_resume_after is not None:
                local_entry["resume_after_ts"] = normalized_resume_after.timestamp()
            elif existing and "resume_after_ts" in existing:
                local_entry["resume_after_ts"] = existing["resume_after_ts"]
                local_entry["resume_after"] = existing.get("resume_after")
            local_entry["attempts"] = (existing.get("attempts", 0) + 1) if existing else 1
            self._upsert_local_cache_locked(doc_id, local_entry, now_ts)

        db = self._get_db()
        if db is not None:
            try:
                doc_ref = db.collection(self.collection_name).document(doc_id)
                # Check Firestore document status to never downgrade in remote store
                try:
                    existing_doc = doc_ref.get()
                    if existing_doc.exists:
                        remote_data = existing_doc.to_dict() or {}
                        remote_status = remote_data.get("status")
                        if (
                            remote_status in ("completed", "rate_limited")
                            and payload["status"] == "pending"
                        ):
                            payload["status"] = remote_status
                except Exception as doc_err:
                    logger.debug(
                        "Failed reading existing remote doc for status reconciliation: %s", doc_err
                    )

                # Incremental attempts if document exists
                db_payload = dict(payload)
                if _HAS_FIRESTORE and firestore is not None:
                    db_payload["attempts"] = firestore.Increment(1)
                else:
                    db_payload["attempts"] = (existing.get("attempts", 0) + 1) if existing else 1
                doc_ref.set(db_payload, merge=True)
                if payload["status"] == "pending":
                    logger.debug(
                        "💾 Saved review checkpoint for %s (status: %s, TTL: 14d)",
                        doc_id,
                        payload["status"],
                    )
                else:
                    logger.info(
                        "💾 Saved review checkpoint for %s (status: %s, TTL: 14d)",
                        doc_id,
                        payload["status"],
                    )
                return True
            except Exception as exc:
                logger.warning("Checkpoint %s Firestore save failed: %s", doc_id, exc)
                return False

        return True

    def mark_rate_limited(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        error_message: str,
        retry_after_seconds: float | None = None,
    ) -> bool:
        """Mark checkpoint as paused due to rate limits with resume_after timestamp and updated sliding TTL."""
        doc_id = _safe_doc_id(repo, pr_number, head_sha)
        now = datetime.datetime.now(datetime.UTC)
        now_ts = now.timestamp()
        expire_at = now + datetime.timedelta(days=self.sliding_ttl_days)

        backoff_seconds = (
            float(retry_after_seconds)
            if (retry_after_seconds is not None and float(retry_after_seconds) > 0)
            else 60.0
        )
        resume_after = now + datetime.timedelta(seconds=backoff_seconds)

        with self._lock:
            entry = dict(self._local_cache.get(doc_id) or {})
            if not entry:
                entry = {
                    "repo": repo,
                    "pr_number": pr_number,
                    "head_sha": head_sha,
                }
            entry["status"] = "rate_limited"
            entry["last_error"] = error_message
            entry["expire_at"] = expire_at
            entry["expire_at_ts"] = expire_at.timestamp()
            entry["resume_after_ts"] = resume_after.timestamp()
            entry["resume_after"] = resume_after
            self._upsert_local_cache_locked(doc_id, entry, now_ts)

        db = self._get_db()
        if db is not None:
            try:
                timestamp_val = (
                    firestore.SERVER_TIMESTAMP
                    if (_HAS_FIRESTORE and firestore is not None)
                    else now.isoformat()
                )
                db.collection(self.collection_name).document(doc_id).set(
                    {
                        "repo": repo,
                        "pr_number": pr_number,
                        "head_sha": head_sha,
                        "status": "rate_limited",
                        "last_error": error_message,
                        "updated_at": timestamp_val,
                        "expire_at": expire_at,
                        "resume_after": resume_after,
                    },
                    merge=True,
                )
                logger.info(
                    "⏸️ Checkpoint marked rate_limited for %s (resume_after: %s, delay: %.1fs)",
                    doc_id,
                    resume_after.isoformat(),
                    backoff_seconds,
                )
                return True
            except Exception as exc:
                logger.warning(
                    "Checkpoint %s Firestore mark_rate_limited failed: %s",
                    doc_id,
                    exc,
                )
                return False
        return True

    def _set_terminal_status(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        status: str,
        error_message: str | None = None,
    ) -> bool:
        """Persist a terminal checkpoint status (``completed`` or ``failed``) across cache and Firestore."""
        doc_id = _safe_doc_id(repo, pr_number, head_sha)
        now = datetime.datetime.now(datetime.UTC)
        now_ts = now.timestamp()
        expire_at = now + datetime.timedelta(days=self.sliding_ttl_days)
        with self._lock:
            existing = self._local_cache.get(doc_id)
            if existing and existing.get("status") == "completed" and status != "completed":
                return True
            entry = dict(existing or {})
            if not entry:
                entry = {
                    "repo": repo,
                    "pr_number": pr_number,
                    "head_sha": head_sha,
                }
            entry["status"] = status
            if error_message is not None:
                entry["last_error"] = error_message
            entry["expire_at"] = expire_at
            entry["expire_at_ts"] = expire_at.timestamp()
            self._upsert_local_cache_locked(doc_id, entry, now_ts)

        db = self._get_db()
        if db is not None:
            try:
                timestamp_val = (
                    firestore.SERVER_TIMESTAMP
                    if (_HAS_FIRESTORE and firestore is not None)
                    else now.isoformat()
                )
                doc_payload: dict[str, Any] = {
                    "repo": repo,
                    "pr_number": pr_number,
                    "head_sha": head_sha,
                    "status": status,
                    "updated_at": timestamp_val,
                }
                if error_message is not None:
                    doc_payload["last_error"] = error_message
                db.collection(self.collection_name).document(doc_id).set(
                    doc_payload,
                    merge=True,
                )
                if status == "completed":
                    logger.info("✅ Checkpoint marked completed for %s", doc_id)
                else:
                    logger.info("🛑 Checkpoint marked %s for %s", status, doc_id)
                return True
            except Exception as exc:
                logger.warning(
                    "Checkpoint %s Firestore mark_%s failed: %s",
                    doc_id,
                    status,
                    exc,
                )
                return False
        return True

    def mark_completed(self, repo: str, pr_number: int, head_sha: str) -> bool:
        """Mark review as successfully completed for this commit SHA."""
        return self._set_terminal_status(repo, pr_number, head_sha, status="completed")

    def mark_failed(self, repo: str, pr_number: int, head_sha: str, error_message: str) -> bool:
        """Mark a checkpoint permanently failed so resume sweeps stop retrying it every 60s."""
        return self._set_terminal_status(
            repo,
            pr_number,
            head_sha,
            status="failed",
            error_message=error_message,
        )


review_checkpoint_manager = ReviewCheckpointManager()


def build_resume_payload(checkpoint: dict[str, Any]) -> dict[str, Any]:
    """Build a normalized webhook payload from a stored review checkpoint for resumption."""
    repo = str(checkpoint.get("repo") or "")
    pr_number = checkpoint.get("pr_number") or 0
    head_sha = str(checkpoint.get("head_sha") or "")
    delivery_id = str(checkpoint.get("delivery_id") or "chk")
    sender = str(checkpoint.get("sender") or "developer")
    canonical = str(checkpoint.get("canonical") or "pull_request.synchronize")
    event_name, action = _parse_event_name_and_action(canonical)
    comment_body = str(checkpoint.get("comment_body") or "")
    installation_id = checkpoint.get("installation_id") or 0
    attempts = checkpoint.get("attempts")
    attempt_tag = f"a{attempts}" if attempts is not None else "a0"
    resume_delivery_id = (
        f"resume-{delivery_id}-{attempt_tag}-{time.time_ns()}-{uuid.uuid4().hex[:6]}"
    )

    raw_payload: dict[str, Any] = {
        "pull_request": {
            "number": pr_number,
            "head": {"sha": head_sha},
        },
        "comment": {"body": comment_body} if comment_body else {},
        "pr_diff": str(checkpoint.get("pr_diff") or ""),
        "diff_sha": str(checkpoint.get("diff_sha") or ""),
    }
    for optional_key in (
        "base_sha",
        "previous_bot_reviews",
        "review_round_number",
        "prior_reviews_had_request_changes",
        "prior_reviews_had_findings",
        "prior_actionable_findings",
        "inline_code_context",
    ):
        val = checkpoint.get(optional_key)
        if val not in (None, "", [], False):
            raw_payload[optional_key] = val

    return {
        "canonical": canonical,
        "delivery_id": resume_delivery_id,
        "event_name": event_name,
        "action": action,
        "sender": {"login": sender, "type": "User"},
        "installation_id": installation_id,
        "installation": {"id": installation_id},
        "repository": {"full_name": repo},
        "raw_payload": raw_payload,
        "precompiled_dossier": str(checkpoint.get("precompiled_dossier") or ""),
        "changed_files": list(checkpoint.get("changed_files") or []),
        "resumed_checkpoint": checkpoint,
    }
