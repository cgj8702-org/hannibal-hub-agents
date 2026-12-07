"""Unit tests for durable review checkpointing with 14-day sliding TTL."""

from __future__ import annotations

import datetime
from unittest.mock import MagicMock

import pytest

from webhook_agent.state.review_checkpoint import (
    ReviewCheckpointManager,
    _safe_doc_id,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent, pytest.mark.firestore]


def test_safe_doc_id():
    """Verify document ID replaces slashes with double underscores."""
    doc_id = _safe_doc_id("cgj8702-org/hannibal-hub-agents", 226, "abc1234")
    assert doc_id == "cgj8702-org__hannibal-hub-agents__226__abc1234"
    assert "/" not in doc_id


def test_checkpoint_save_and_retrieve():
    """Verify saving a checkpoint in local memory and retrieving it."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    success = mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=10,
        head_sha="sha123",
        canonical="pull_request.opened",
        precompiled_dossier="### Dossier findings",
        pr_diff="diff --git a/foo.py b/foo.py",
        changed_files=["foo.py"],
        status="pending",
    )
    assert success is True

    checkpoint = mgr.get_checkpoint("owner/repo", 10, "sha123")
    assert checkpoint is not None
    assert checkpoint["status"] == "pending"
    assert checkpoint["precompiled_dossier"] == "### Dossier findings"
    assert checkpoint["pr_diff"] == "diff --git a/foo.py b/foo.py"
    assert checkpoint["changed_files"] == ["foo.py"]
    assert checkpoint["attempts"] == 1


def test_checkpoint_mark_rate_limited():
    """Verify marking a checkpoint rate-limited updates status and error."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=10,
        head_sha="sha123",
        canonical="pull_request.synchronize",
        precompiled_dossier="dossier",
    )

    mgr.mark_rate_limited("owner/repo", 10, "sha123", "429 Resource Exhausted")
    checkpoint = mgr.get_checkpoint("owner/repo", 10, "sha123")
    assert checkpoint is not None
    assert checkpoint["status"] == "rate_limited"
    assert checkpoint["last_error"] == "429 Resource Exhausted"


def test_checkpoint_mark_completed():
    """Verify marking a checkpoint completed."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=10,
        head_sha="sha123",
        canonical="pull_request.opened",
        precompiled_dossier="dossier",
    )

    mgr.mark_completed("owner/repo", 10, "sha123")
    checkpoint = mgr.get_checkpoint("owner/repo", 10, "sha123")
    assert checkpoint is not None
    assert checkpoint["status"] == "completed"


def test_checkpoint_expiration():
    """Verify expired checkpoints are ignored."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=10,
        head_sha="sha123",
        canonical="pull_request.opened",
        precompiled_dossier="dossier",
    )

    # Force expiration in memory cache
    doc_id = _safe_doc_id("owner/repo", 10, "sha123")
    mgr._local_cache[doc_id]["expire_at_ts"] = datetime.datetime.now(datetime.UTC).timestamp() - 100

    checkpoint = mgr.get_checkpoint("owner/repo", 10, "sha123")
    assert checkpoint is None


def test_checkpoint_firestore_integration():
    """Verify checkpoint interactions when Firestore client is mocked."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mock_db = MagicMock()
    mock_doc = MagicMock()
    mock_doc.exists = True
    mock_doc.to_dict.return_value = {
        "repo": "owner/repo",
        "pr_number": 42,
        "head_sha": "abc999",
        "status": "pending",
        "precompiled_dossier": "cached ast",
        "expire_at": datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=14),
    }
    mock_db.collection.return_value.document.return_value.get.return_value = mock_doc
    mgr._db = mock_db
    mgr._initialized = True

    checkpoint = mgr.get_checkpoint("owner/repo", 42, "abc999")
    assert checkpoint is not None
    assert checkpoint["precompiled_dossier"] == "cached ast"
    assert checkpoint["status"] == "pending"

    # Test save with Firestore client
    doc_ref_mock = mock_db.collection.return_value.document.return_value
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=42,
        head_sha="abc999",
        canonical="pull_request.opened",
        precompiled_dossier="updated dossier",
    )
    assert doc_ref_mock.set.called

    # Test mark rate limited with Firestore client
    doc_ref_mock.set.reset_mock()
    mgr.mark_rate_limited("owner/repo", 42, "abc999", "503 Service Unavailable")
    assert doc_ref_mock.set.called

    # Test mark completed with Firestore client
    doc_ref_mock.set.reset_mock()
    mgr.mark_completed("owner/repo", 42, "abc999")
    assert doc_ref_mock.set.called


def test_checkpoint_size_guard_truncation():
    """Verify oversized diff and dossier are truncated to protect Firestore 1 MiB limit."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    huge_diff = "D" * (450 * 1024)
    huge_dossier = "P" * (550 * 1024)

    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=10,
        head_sha="sha123",
        canonical="pull_request.opened",
        precompiled_dossier=huge_dossier,
        pr_diff=huge_diff,
    )

    checkpoint = mgr.get_checkpoint("owner/repo", 10, "sha123")
    assert checkpoint is not None
    assert len(checkpoint["pr_diff"].encode("utf-8")) < 450 * 1024
    assert "[TRUNCATED: PR diff exceeded 400 KiB document size guard]" in checkpoint["pr_diff"]
    assert len(checkpoint["precompiled_dossier"].encode("utf-8")) < 550 * 1024
    assert (
        "[TRUNCATED: Precompiled dossier exceeded 500 KiB document size guard]"
        in checkpoint["precompiled_dossier"]
    )


def test_checkpoint_never_downgrade_completed_or_rate_limited():
    """Verify save_checkpoint preserves completed or rate_limited status even if pending is passed."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)

    # 1. Start with completed
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=1,
        head_sha="sha1",
        canonical="pull_request.opened",
        status="completed",
    )
    # Subsequent attempt tries to save as pending
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=1,
        head_sha="sha1",
        canonical="pull_request.synchronize",
        status="pending",
    )
    cp1 = mgr.get_checkpoint("owner/repo", 1, "sha1")
    assert cp1 is not None
    assert cp1["status"] == "completed"

    # 2. Start with rate_limited
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=2,
        head_sha="sha2",
        canonical="pull_request.opened",
        status="pending",
    )
    mgr.mark_rate_limited("owner/repo", 2, "sha2", "Quota exceeded", retry_after_seconds=30.0)
    # Subsequent attempt tries to save as pending
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=2,
        head_sha="sha2",
        canonical="pull_request.synchronize",
        status="pending",
    )
    cp2 = mgr.get_checkpoint("owner/repo", 2, "sha2")
    assert cp2 is not None
    assert cp2["status"] == "rate_limited"
    assert "resume_after" in cp2


def test_checkpoint_mark_rate_limited_with_retry_after():
    """Verify mark_rate_limited computes resume_after timestamp based on retry_after_seconds."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=10,
        head_sha="sha123",
        canonical="pull_request.opened",
    )

    now = datetime.datetime.now(datetime.UTC)
    mgr.mark_rate_limited(
        "owner/repo",
        10,
        "sha123",
        "ResourceExhausted: 429",
        retry_after_seconds=120.0,
    )
    cp = mgr.get_checkpoint("owner/repo", 10, "sha123")
    assert cp is not None
    assert cp["status"] == "rate_limited"
    assert "resume_after" in cp
    assert cp["resume_after_ts"] >= now.timestamp() + 115.0


def test_checkpoint_save_additional_metadata():
    """Verify delivery_id, sender, comment_body, installation_id are saved."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=10,
        head_sha="sha123",
        canonical="issue_comment.created",
        delivery_id="del-12345",
        sender="octocat",
        comment_body="/review",
        installation_id=98765,
    )
    cp = mgr.get_checkpoint("owner/repo", 10, "sha123")
    assert cp is not None
    assert cp["delivery_id"] == "del-12345"
    assert cp["sender"] == "octocat"
    assert cp["comment_body"] == "/review"
    assert cp["installation_id"] == 98765


def test_get_resumable_status_and_timer_conditions():
    """Verify get_resumable only returns checkpoint when rate_limited and resume_after elapsed."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)

    # 1. Non-existent returns None
    assert mgr.get_resumable("owner/repo", 99, "missing") is None

    # 2. Status == "pending" returns None
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=1,
        head_sha="sha1",
        canonical="pull_request.opened",
        status="pending",
    )
    assert mgr.get_resumable("owner/repo", 1, "sha1") is None

    # 3. Status == "completed" returns None
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=2,
        head_sha="sha2",
        canonical="pull_request.opened",
        status="completed",
    )
    assert mgr.get_resumable("owner/repo", 2, "sha2") is None

    # 4. Status == "rate_limited" but resume_after is in the future returns None
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=3,
        head_sha="sha3",
        canonical="pull_request.opened",
        status="pending",
    )
    mgr.mark_rate_limited("owner/repo", 3, "sha3", "Quota", retry_after_seconds=600.0)
    assert mgr.get_resumable("owner/repo", 3, "sha3") is None

    # 5. Status == "rate_limited" and resume_after is in the past returns the checkpoint
    now = datetime.datetime.now(datetime.UTC)
    doc_id = _safe_doc_id("owner/repo", 3, "sha3")
    past_time = now - datetime.timedelta(seconds=10)
    mgr._local_cache[doc_id]["resume_after"] = past_time
    mgr._local_cache[doc_id]["resume_after_ts"] = past_time.timestamp()

    resumable = mgr.get_resumable("owner/repo", 3, "sha3")
    assert resumable is not None
    assert resumable["status"] == "rate_limited"
    assert resumable["pr_number"] == 3


def test_list_resumable_local_and_firestore():
    """Verify list_resumable collects ready checkpoints across cache and Firestore."""
    from webhook_agent.state.review_checkpoint import build_resume_payload

    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    now = datetime.datetime.now(datetime.UTC)

    # Empty
    assert mgr.list_resumable() == []

    # Add future rate limited checkpoint
    mgr.save_checkpoint(
        repo="owner/repo", pr_number=1, head_sha="sha1", canonical="pull_request.opened"
    )
    mgr.mark_rate_limited("owner/repo", 1, "sha1", "Rate limited", retry_after_seconds=300.0)
    assert mgr.list_resumable() == []

    # Add past rate limited checkpoint
    mgr.save_checkpoint(
        repo="owner/repo", pr_number=2, head_sha="sha2", canonical="pull_request.synchronize"
    )
    mgr.mark_rate_limited("owner/repo", 2, "sha2", "Rate limited", retry_after_seconds=1.0)
    doc_id = _safe_doc_id("owner/repo", 2, "sha2")
    past_time = now - datetime.timedelta(seconds=20)
    mgr._local_cache[doc_id]["resume_after"] = past_time
    mgr._local_cache[doc_id]["resume_after_ts"] = past_time.timestamp()

    ready = mgr.list_resumable()
    assert len(ready) == 1
    assert ready[0]["pr_number"] == 2

    # Verify build_resume_payload
    payload = build_resume_payload(ready[0])
    assert payload["canonical"] == "pull_request.synchronize"
    assert payload["repository"]["full_name"] == "owner/repo"
    assert payload["raw_payload"]["pull_request"]["number"] == 2
    assert payload["raw_payload"]["pull_request"]["head"]["sha"] == "sha2"
    assert payload["resumed_checkpoint"] == ready[0]


def test_checkpoint_round_trips_diff_sha_through_resume():
    """A resumed review must replay the diff *and* the SHA it was captured at."""
    from webhook_agent.state.review_checkpoint import build_resume_payload

    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=7,
        head_sha="sha7",
        canonical="pull_request.opened",
        pr_diff="diff --git a/foo.py b/foo.py",
        diff_sha="sha7",
    )

    checkpoint = mgr.get_checkpoint("owner/repo", 7, "sha7")
    assert checkpoint is not None
    assert checkpoint["diff_sha"] == "sha7"

    payload = build_resume_payload(checkpoint)
    assert payload["raw_payload"]["diff_sha"] == "sha7"
    assert payload["raw_payload"]["pull_request"]["head"]["sha"] == "sha7"
    assert payload["raw_payload"]["pr_diff"] == "diff --git a/foo.py b/foo.py"


def test_list_resumable_firestore_query():
    """Verify list_resumable streams and filters from mocked Firestore."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mock_db = MagicMock()
    mgr._db = mock_db
    mgr._initialized = True

    now = datetime.datetime.now(datetime.UTC)
    doc1 = MagicMock()
    doc1.to_dict.return_value = {
        "repo": "owner/repo",
        "pr_number": 10,
        "head_sha": "sha_ready",
        "status": "rate_limited",
        "resume_after": now - datetime.timedelta(seconds=10),
    }

    doc2 = MagicMock()
    doc2.to_dict.return_value = {
        "repo": "owner/repo",
        "pr_number": 11,
        "head_sha": "sha_future",
        "status": "rate_limited",
        "resume_after": now + datetime.timedelta(seconds=500),
    }

    mock_db.collection.return_value.where.return_value.stream.return_value = [doc1, doc2]

    resumable = mgr.list_resumable()
    assert len(resumable) == 1
    assert resumable[0]["pr_number"] == 10


def test_local_cache_is_bounded_and_evicts_expired_entries():
    """Verify _local_cache evicts expired entries and enforces max_local_cache cap."""
    mgr = ReviewCheckpointManager(
        collection_name="test_checkpoints", sliding_ttl_days=14, max_local_cache=3
    )

    for i in range(5):
        mgr.save_checkpoint(
            repo="owner/repo",
            pr_number=i,
            head_sha=f"sha-{i}",
            canonical="pull_request.opened",
        )

    assert len(mgr._local_cache) == 3
    assert _safe_doc_id("owner/repo", 0, "sha-0") not in mgr._local_cache
    assert _safe_doc_id("owner/repo", 1, "sha-1") not in mgr._local_cache
    assert _safe_doc_id("owner/repo", 4, "sha-4") in mgr._local_cache

    # Mark an entry expired and verify subsequent write/read prunes it.
    expired_id = _safe_doc_id("owner/repo", 2, "sha-2")
    mgr._local_cache[expired_id]["expire_at_ts"] = (
        datetime.datetime.now(datetime.UTC).timestamp() - 5
    )
    assert mgr.get_checkpoint("owner/repo", 2, "sha-2") is None
    assert expired_id not in mgr._local_cache


def test_firestore_write_failures_log_warning_return_false_and_sync_local_cache(caplog):
    """Firestore write errors log >= WARNING, return False, and still update _local_cache even if uncached."""
    import logging

    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mock_db = MagicMock()
    doc_ref = mock_db.collection.return_value.document.return_value
    doc_ref.get.return_value = MagicMock(exists=False)
    doc_ref.set.side_effect = RuntimeError("Firestore unavailable")
    mgr._db = mock_db
    mgr._initialized = True

    with caplog.at_level(logging.WARNING):
        saved = mgr.save_checkpoint(
            repo="owner/repo",
            pr_number=50,
            head_sha="sha50",
            canonical="pull_request.opened",
        )
        assert saved is False

        # Clear local cache to verify mark_rate_limited still updates _local_cache on cache miss.
        mgr._local_cache.clear()
        rl_ok = mgr.mark_rate_limited(
            repo="owner/repo",
            pr_number=51,
            head_sha="sha51",
            error_message="429 quota",
            retry_after_seconds=30.0,
        )
        assert rl_ok is False
        rl_id = _safe_doc_id("owner/repo", 51, "sha51")
        assert rl_id in mgr._local_cache
        assert mgr._local_cache[rl_id]["status"] == "rate_limited"

        # Clear local cache again to verify mark_completed populates/updates _local_cache on cache miss.
        mgr._local_cache.clear()
        comp_ok = mgr.mark_completed("owner/repo", 52, "sha52")
        assert comp_ok is False
        comp_id = _safe_doc_id("owner/repo", 52, "sha52")
        assert comp_id in mgr._local_cache
        assert mgr._local_cache[comp_id]["status"] == "completed"

    warning_records = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warning_records) >= 3


def test_naive_expire_at_datetimes_normalized_without_typeerror():
    """Naive and tz-aware expire_at values must compare without TypeError in get_checkpoint & list_resumable."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mock_db = MagicMock()
    mgr._db = mock_db
    mgr._initialized = True

    naive_now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    expired_doc = MagicMock()
    expired_doc.exists = True
    expired_doc.to_dict.return_value = {
        "repo": "owner/repo",
        "pr_number": 60,
        "head_sha": "sha-exp",
        "status": "rate_limited",
        "expire_at": naive_now - datetime.timedelta(minutes=5),
        "resume_after": naive_now - datetime.timedelta(minutes=1),
    }
    mock_db.collection.return_value.document.return_value.get.return_value = expired_doc
    assert mgr.get_checkpoint("owner/repo", 60, "sha-exp") is None

    active_doc = MagicMock()
    active_doc.to_dict.return_value = {
        "repo": "owner/repo",
        "pr_number": 61,
        "head_sha": "sha-ok",
        "status": "rate_limited",
        "expire_at": naive_now + datetime.timedelta(days=1),
        "resume_after": naive_now - datetime.timedelta(seconds=5),
    }
    mock_db.collection.return_value.where.return_value.stream.return_value = [
        expired_doc,
        active_doc,
    ]
    resumables = mgr.list_resumable()
    assert len(resumables) == 1
    assert resumables[0]["pr_number"] == 61


def test_build_resume_payload_preserves_canonical_event_installation_and_unique_delivery():
    """build_resume_payload preserves event_name/action, installation_id, and generates unique delivery_ids."""
    from webhook_agent.state.review_checkpoint import build_resume_payload

    cp_comment = {
        "repo": "owner/repo",
        "pr_number": 80,
        "head_sha": "sha80",
        "delivery_id": "orig-80",
        "sender": "carly",
        "canonical": "issue_comment.created",
        "comment_body": "/review /deep",
        "installation_id": 424242,
        "attempts": 1,
    }
    p1 = build_resume_payload(cp_comment)
    cp_comment["attempts"] = 2
    p2 = build_resume_payload(cp_comment)

    assert p1["event_name"] == "issue_comment"
    assert p1["action"] == "created"
    assert p1["installation_id"] == 424242
    assert p1["installation"] == {"id": 424242}
    assert p1["delivery_id"].startswith("resume-orig-80-")
    assert p1["delivery_id"] != p2["delivery_id"]

    cp_rr = dict(cp_comment, canonical="pull_request_review_requested")
    p_rr = build_resume_payload(cp_rr)
    assert p_rr["event_name"] == "pull_request"
    assert p_rr["action"] == "review_requested"


def test_list_resumable_backfills_identity_from_doc_id_and_skips_malformed():
    """Firestore rate_limited docs missing repo/pr_number/head_sha recover them from doc.id."""
    from webhook_agent.state.review_checkpoint import build_resume_payload

    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mock_db = MagicMock()
    mgr._db = mock_db
    mgr._initialized = True

    now = datetime.datetime.now(datetime.UTC)
    partial_doc = MagicMock()
    partial_doc.id = "cgj8702-org__STExtension__12__a6dbd79a1b9e9b4066ec14ff6fac158a40dec2cc"
    partial_doc.to_dict.return_value = {
        "status": "rate_limited",
        "last_error": "All candidate models depleted",
        "resume_after": now - datetime.timedelta(seconds=30),
        "expire_at": now + datetime.timedelta(days=14),
    }

    bad_doc = MagicMock()
    bad_doc.id = "corrupt-doc-id"
    bad_doc.to_dict.return_value = {
        "status": "rate_limited",
        "resume_after": now - datetime.timedelta(seconds=30),
        "expire_at": now + datetime.timedelta(days=14),
    }

    mock_db.collection.return_value.where.return_value.stream.return_value = [
        partial_doc,
        bad_doc,
    ]

    resumable = mgr.list_resumable()
    assert len(resumable) == 1
    assert resumable[0]["repo"] == "cgj8702-org/STExtension"
    assert resumable[0]["pr_number"] == 12
    assert resumable[0]["head_sha"] == "a6dbd79a1b9e9b4066ec14ff6fac158a40dec2cc"

    payload = build_resume_payload(resumable[0])
    assert payload["repository"]["full_name"] == "cgj8702-org/STExtension"
    assert payload["raw_payload"]["pull_request"]["number"] == 12
    assert payload["raw_payload"]["pull_request"]["head"]["sha"] == (
        "a6dbd79a1b9e9b4066ec14ff6fac158a40dec2cc"
    )


def test_mark_rate_limited_and_completed_persist_identity_fields_to_firestore():
    """mark_rate_limited and mark_completed always include repo, pr_number, and head_sha."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mock_db = MagicMock()
    doc_ref = mock_db.collection.return_value.document.return_value
    doc_ref.get.return_value = MagicMock(exists=False)
    mgr._db = mock_db
    mgr._initialized = True

    mgr.mark_rate_limited("owner/repo", 77, "sha77", "All candidate models depleted")
    rl_payload = doc_ref.set.call_args[0][0]
    assert rl_payload["repo"] == "owner/repo"
    assert rl_payload["pr_number"] == 77
    assert rl_payload["head_sha"] == "sha77"
    assert rl_payload["status"] == "rate_limited"

    doc_ref.set.reset_mock()
    mgr.mark_completed("owner/repo", 77, "sha77")
    comp_payload = doc_ref.set.call_args[0][0]
    assert comp_payload["repo"] == "owner/repo"
    assert comp_payload["pr_number"] == 77
    assert comp_payload["head_sha"] == "sha77"
    assert comp_payload["status"] == "completed"


def test_mark_failed_stops_resumable_loop_and_never_downgrades_completed():
    """mark_failed marks status=failed (excluded from list_resumable) without downgrading completed."""
    mgr = ReviewCheckpointManager(collection_name="test_checkpoints", sliding_ttl_days=14)
    mock_db = MagicMock()
    doc_ref = mock_db.collection.return_value.document.return_value
    doc_ref.get.return_value = MagicMock(exists=False)
    mgr._db = mock_db
    mgr._initialized = True

    mgr.save_checkpoint(
        repo="owner/repo",
        pr_number=88,
        head_sha="sha88",
        canonical="pull_request.synchronize",
        base_sha="base88",
        previous_bot_reviews="Prior review body",
        review_round_number=2,
        prior_reviews_had_request_changes=True,
        prior_reviews_had_findings=True,
        prior_actionable_findings=[{"description": "Fix bug"}],
        inline_code_context="File: app.py (Line 10)",
    )
    from webhook_agent.state.review_checkpoint import build_resume_payload

    cp = mgr.get_checkpoint("owner/repo", 88, "sha88")
    assert cp is not None
    resumed = build_resume_payload(cp)
    assert resumed["raw_payload"]["base_sha"] == "base88"
    assert resumed["raw_payload"]["previous_bot_reviews"] == "Prior review body"
    assert resumed["raw_payload"]["review_round_number"] == 2
    assert resumed["raw_payload"]["prior_reviews_had_request_changes"] is True
    assert resumed["raw_payload"]["prior_actionable_findings"] == [{"description": "Fix bug"}]
    assert resumed["raw_payload"]["inline_code_context"] == "File: app.py (Line 10)"

    mgr.mark_rate_limited("owner/repo", 88, "sha88", "429", retry_after_seconds=0.1)
    assert mgr.mark_failed("owner/repo", 88, "sha88", "Non-transient failure") is True
    failed_cp = mgr._local_cache[_safe_doc_id("owner/repo", 88, "sha88")]
    assert failed_cp["status"] == "failed"
    assert failed_cp["last_error"] == "Non-transient failure"
    assert mgr.list_resumable() == []

    # Completed status must never be downgraded to failed
    mgr.mark_completed("owner/repo", 88, "sha88")
    doc_ref.set.reset_mock()
    mgr.mark_failed("owner/repo", 88, "sha88", "Late failure")
    assert mgr._local_cache[_safe_doc_id("owner/repo", 88, "sha88")]["status"] == "completed"
    doc_ref.set.assert_not_called()
