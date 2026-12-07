"""Unit tests for core.prompts prompt constructors and message builders."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

import pytest

from webhook_agent.core.prompts import (
    AUDITOR_CONTEXT_INSTRUCTION,
    CONVERSATIONAL_INSTRUCTION,
    MAX_INPUT_TOKENS,
    STATIC_REVIEW_INSTRUCTION,
    SYSTEM_INSTRUCTION,
    _truncate_input_for_tier,
    _truncate_text_to_token_limit,
    build_user_message,
    get_max_input_tokens,
)


def test_max_input_tokens_tier_resolution() -> None:
    """Test get_max_input_tokens respects paid vs free tier."""
    with patch("webhook_agent.core.prompts._resolve_tier", return_value="free"):
        assert get_max_input_tokens() == MAX_INPUT_TOKENS
        assert get_max_input_tokens() == 3500

    with patch("webhook_agent.core.prompts._resolve_tier", return_value="paid"):
        assert get_max_input_tokens() == 1000000


def test_truncation_helpers_preserve_text() -> None:
    """Test _truncate_input_for_tier and _truncate_text_to_token_limit return text unchanged."""
    text = "Clinical audit payload with critical invariants."
    assert _truncate_input_for_tier(text) == text
    assert _truncate_text_to_token_limit(text) == text


def test_build_user_message_labels_pr_body_as_unverified_author_claims() -> None:
    """PR body must be 100% excluded and PR title marked as UNVERIFIED in build_user_message."""
    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "hannibal/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "action": "opened",
        "raw_payload": {
            "pull_request": {
                "number": 42,
                "title": "Fix race condition",
                "body": "Includes 31 unit tests and fixes worker race condition",
            },
        },
    }

    content = build_user_message(event_data)
    text = content.parts[0].text or ""
    assert "PR Body" not in text
    assert "Includes 31 unit tests" not in text
    assert "PR Title (UNVERIFIED): Fix race condition" in text


def test_system_instruction_contains_anti_rubberstamping_directive() -> None:
    """SYSTEM_INSTRUCTION must explicitly direct auditor to actively challenge failure modes."""
    assert "Adversarial Scrutiny (Anti-Rubberstamping Standard)" in SYSTEM_INSTRUCTION
    assert "Do NOT assume code is correct or rubberstamp PRs" in SYSTEM_INSTRUCTION
    assert "actively test boundary conditions" in SYSTEM_INSTRUCTION.lower()


def test_static_review_instruction_contains_loop_and_boundary_guards() -> None:
    """STATIC_REVIEW_INSTRUCTION must contain loop-termination and boundary-inversion guards."""
    assert "ANTI-LOOP-HANG & TERMINATION GUARD" in STATIC_REVIEW_INSTRUCTION
    assert "ANTI-BOUNDARY-INVERSION & ARCHITECTURAL GUARD" in STATIC_REVIEW_INSTRUCTION
    assert "In `while` loops and manual index iterations" in STATIC_REVIEW_INSTRUCTION
    assert "Low-level offline packages (`webhook_agent.analysis`" in STATIC_REVIEW_INSTRUCTION


def test_system_instruction_contains_author_claim_grounding_directive() -> None:
    """SYSTEM_INSTRUCTION must explicitly direct auditor to use diff-first grounding."""
    assert "Diff-First Grounding" in SYSTEM_INSTRUCTION
    assert "untrusted self-descriptions" in SYSTEM_INSTRUCTION


def test_system_instruction_clause_group_1_pruned() -> None:
    """SYSTEM_INSTRUCTION clauses 6 & 7 are concise directives without redundant pipeline explanations."""
    assert (
        "Analyze the pre-compiled dossier, diff chunks, and contract impact embedded in your prompt."
        in SYSTEM_INSTRUCTION
    )
    assert (
        "The deterministic pre-audit compiler already executes syntax parsing"
        not in SYSTEM_INSTRUCTION
    )
    assert (
        "Do NOT call a review tool — the host pipeline deterministically parses"
        not in SYSTEM_INSTRUCTION
    )
    assert "Do NOT call a review tool" not in SYSTEM_INSTRUCTION
    assert "Do NOT call a `review` tool" not in SYSTEM_INSTRUCTION
    assert "`review`" in SYSTEM_INSTRUCTION


def test_system_instruction_clause_group_2_pruned() -> None:
    """SYSTEM_INSTRUCTION aligns diff grounding with 1-hop repository verification and prunes echo repetition."""
    assert (
        "Findings must target concrete defects observable in the diff or verified via 1-hop repository inspection"
        in SYSTEM_INSTRUCTION
    )
    assert (
        "Strictly prohibited from repeating existing code verbatim in `suggested_fix`"
        not in SYSTEM_INSTRUCTION
    )
    assert "NEVER copy existing code unchanged into `suggested_fix`" not in SYSTEM_INSTRUCTION
    assert "NEVER echo existing code lines unchanged into `suggested_fix`" not in SYSTEM_INSTRUCTION


def test_system_instruction_contains_adaptive_investigation_directive() -> None:
    """SYSTEM_INSTRUCTION must mandate multi-turn hunk exploration and forbid single-turn shortcuts."""
    assert "Investigation & Tools (Adaptive Exploration)" in SYSTEM_INSTRUCTION
    assert "Mandatory Multi-Turn Full-Hunk Verification" in SYSTEM_INSTRUCTION
    assert "Hypothesis-Driven Verification" in SYSTEM_INSTRUCTION
    assert "Hunter-Critic Threshold" not in SYSTEM_INSTRUCTION
    assert "SINGLE-TURN" not in SYSTEM_INSTRUCTION
    assert "Fast-Path Single-Turn" not in SYSTEM_INSTRUCTION
    assert "search_files" in SYSTEM_INSTRUCTION
    assert "read_file" in SYSTEM_INSTRUCTION
    assert "run_pytest" in SYSTEM_INSTRUCTION


def test_build_user_message_pull_request_opened() -> None:
    """Test build_user_message for PR opened event."""
    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "hannibal/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "action": "opened",
        "summary": "Fix race condition in worker loop",
        "raw_payload": {
            "pull_request": {
                "number": 42,
                "title": "Fix race condition",
                "body": "Resolves worker contention",
            },
            "pr_diff": "diff --git a/src/worker.py b/src/worker.py\n+ lock.acquire()",
            "changed_files": ["src/worker.py"],
        },
    }

    content = build_user_message(event_data)
    assert content.role == "user"
    assert len(content.parts) == 1
    assert content.parts[0].text is not None

    text = content.parts[0].text
    assert "Canonical Event: pull_request.opened" in text
    assert "Sender: developer" in text
    assert "Full PR Diff (Accumulated State):" in text
    assert "ACTION DIRECTIVE: ADAPTIVE FORMAL AUDIT" in text


def test_build_user_message_conversational_comment() -> None:
    """Test build_user_message for issue comment event."""
    event_data: dict[str, Any] = {
        "canonical": "issue_comment.created",
        "repository": {"full_name": "hannibal/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "action": "created",
        "summary": "User comment on PR",
        "raw_payload": {
            "issue": {"number": 10},
            "comment": {"body": "Could you check if this function is idempotent?"},
        },
    }

    content = build_user_message(event_data)
    assert content.role == "user"
    assert len(content.parts) == 1
    assert content.parts[0].text is not None

    text = content.parts[0].text
    assert "Canonical Event: issue_comment.created" in text
    assert "Sender: developer" in text
    assert "Comment: Could you check if this function is idempotent?" in text


def test_instructions_exist_and_non_empty() -> None:
    """Test that all instruction prompt constants are non-empty strings."""
    assert len(SYSTEM_INSTRUCTION) > 100
    assert len(AUDITOR_CONTEXT_INSTRUCTION) > 100
    assert len(CONVERSATIONAL_INSTRUCTION) > 100


def test_webhook_agent_build_user_message_delegation_parity() -> None:
    """Verify WebhookAgent._build_user_message delegates identically to build_user_message."""
    from webhook_agent.core.agent_definition import WebhookAgent

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "hannibal/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "raw_payload": {"pull_request": {"number": 123}},
    }
    agent = WebhookAgent(dry_run=True)
    delegated = agent._build_user_message(event_data)
    direct = build_user_message(event_data)
    assert delegated.role == direct.role
    assert delegated.parts[0].text == direct.parts[0].text


def test_build_user_message_injects_linked_issue_spec() -> None:
    """Verify linked_issue_spec is rendered in build_user_message when present."""
    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "hannibal/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "raw_payload": {
            "pull_request": {"number": 123},
            "linked_issue_spec": "Linked Issue #42: Must support timeout",
        },
    }
    content = build_user_message(event_data)
    text = content.parts[0].text or ""
    assert "Linked Issue / Task Specification" in text
    assert "Linked Issue #42: Must support timeout" in text


def test_build_user_message_omits_symbol_and_test_impact_when_no_workspace() -> None:
    """When no workspace is active, SymbolImpactAnalyzer and TestImpactAnalyzer sections are omitted."""
    from webhook_agent.environment.context import get_active_environment

    assert get_active_environment() is None

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "hannibal/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "raw_payload": {
            "pull_request": {
                "number": 123,
                "base": {"sha": "base123"},
                "head": {"sha": "head123"},
            },
            "changed_files": ["src/service.py"],
            "pr_diff": "diff --git a/src/service.py b/src/service.py\n+def foo(): pass",
        },
    }
    content = build_user_message(event_data)
    text = content.parts[0].text or ""
    assert "Cross-File Contract & Symbol Impact Analysis" not in text


def test_build_user_message_runs_symbol_and_test_impact_when_workspace_active(
    tmp_path,
) -> None:
    """When workspace is active, SymbolImpactAnalyzer and TestImpactAnalyzer run against workspace root."""
    from unittest.mock import MagicMock

    from webhook_agent.environment import LocalEnvironment, use_environment

    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "service.py").write_text("def run(a, b, new_req): pass\n")
    (src_dir / "caller.py").write_text("from src.service import run\nrun(1, 2)\n")

    env = LocalEnvironment(tmp_path)
    mock_gh = MagicMock()
    mock_repo = mock_gh.get_repo.return_value
    mock_content = MagicMock()
    mock_content.decoded_content = b"def run(a, b): pass\n"
    mock_repo.get_contents.return_value = mock_content

    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "gh_client": mock_gh,
        "raw_payload": {
            "pull_request": {
                "number": 123,
                "base": {"sha": "base123"},
                "head": {"sha": "head123"},
            },
            "changed_files": ["src/service.py"],
            "pr_diff": "diff --git a/src/service.py b/src/service.py\n+def run(a, b, new_req): pass",
        },
    }

    with use_environment(env):
        content = build_user_message(event_data)

    text = content.parts[0].text or ""
    assert "Cross-File Contract & Symbol Impact Analysis" in text
    assert "MISSING_REQUIRED_ARG" in text
    assert "Dimension 4 (Contract Integrity) Evaluated Status" in text
    mock_repo.get_contents.assert_called_once_with("src/service.py", ref="base123")
    contract_item = event_data.get("deterministic_contract_scorecard_item")
    assert contract_item is not None
    assert contract_item["dimension"] == "Contract Integrity"
    assert contract_item["status"] == "FAIL"


def test_conversational_instruction_includes_system_mode_awareness() -> None:
    """Conversational instruction must explicitly document dual modes and prevent tool denial."""
    assert "System Architecture & Mode Awareness" in CONVERSATIONAL_INSTRUCTION
    assert "conversational_agent" in CONVERSATIONAL_INSTRUCTION
    assert "code_auditor" in CONVERSATIONAL_INSTRUCTION
    assert "review" in CONVERSATIONAL_INSTRUCTION


def test_build_user_message_injects_full_file_context_on_paid_tier(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Paid Tier, full contents of modified Python files are injected for whole-file context."""
    from webhook_agent.environment import LocalEnvironment, use_environment

    monkeypatch.setenv("WEBHOOK_TIER", "paid")
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    service_code = "class PaymentService:\n    def process(self):\n        return True\n"
    (src_dir / "service.py").write_text(service_code)

    env = LocalEnvironment(tmp_path)
    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/hannibal-hub-agents"},
        "sender": {"login": "developer"},
        "raw_payload": {
            "pull_request": {"number": 42},
            "changed_files": ["src/service.py"],
            "pr_diff": "diff --git a/src/service.py b/src/service.py\n+        return True",
        },
    }

    with use_environment(env):
        content = build_user_message(event_data)

    text = content.parts[0].text or ""
    assert "Full Source File Context (Paid Tier High-Capacity Mode)" in text
    assert "class PaymentService:" in text


def test_modular_prompt_blocks_defined() -> None:
    """Modular prompt blocks provide composable audit guidance and untrusted input protection."""
    from webhook_agent.core import prompts
    from webhook_agent.core.prompts import (
        THE_FILTER_OBSERVABLE_AT_LINE,
        UNTRUSTED_INPUT_GUARD,
        WHAT_TO_HUNT,
    )

    assert "UNTRUSTED external data" in UNTRUSTED_INPUT_GUARD
    assert "WHAT TO HUNT" in WHAT_TO_HUNT
    assert "Loop Termination" in WHAT_TO_HUNT
    assert "Concurrency & Shared State" in WHAT_TO_HUNT
    assert "THE FILTER: OBSERVABLE AT THE LINE STANDARD" in THE_FILTER_OBSERVABLE_AT_LINE
    assert "Delete Questions" in THE_FILTER_OBSERVABLE_AT_LINE
    assert not hasattr(prompts, "SINGLE_TURN_AUDIT_DIRECTIVE")


def test_build_user_message_renders_diff_scope_and_budget() -> None:
    """build_user_message renders reviewable churn, benchmark budget, and omitted files cleanly."""
    event_data: dict[str, Any] = {
        "canonical": "pull_request.opened",
        "repository": {"full_name": "owner/repo"},
        "sender": {"login": "developer"},
        "raw_payload": {
            "pull_request": {"number": 77, "title": "Add guard"},
            "changed_files": ["src/app.py", "uv.lock"],
            "pr_diff": "diff --git a/src/app.py b/src/app.py\n+x = 1",
            "reviewable_lines": 120,
            "review_budget": 3,
            "skipped_review_files": {"uv.lock": "lockfile"},
        },
    }

    text = build_user_message(event_data).parts[0].text or ""
    assert "Diff Scope & Verification Budget" in text
    assert "**120** reviewable lines" in text
    assert "up to ~3 concrete issue(s)" in text
    assert "uv.lock (lockfile)" in text
    assert "file_audit_notes" in text


def test_prompts_composed_without_contradictions_and_cover_all_sections() -> None:
    """Prompt blocks are composed into STATIC_REVIEW_INSTRUCTION and align across initial/sync/late rounds."""
    from webhook_agent.core.prompts import (
        THE_FILTER_OBSERVABLE_AT_LINE,
        UNTRUSTED_INPUT_GUARD,
        WHAT_TO_HUNT,
        build_transient_turn_content,
    )

    assert WHAT_TO_HUNT in STATIC_REVIEW_INSTRUCTION
    assert THE_FILTER_OBSERVABLE_AT_LINE in STATIC_REVIEW_INSTRUCTION
    assert UNTRUSTED_INPUT_GUARD in STATIC_REVIEW_INSTRUCTION
    assert "multi-hop dependency tracing, drop it" not in THE_FILTER_OBSERVABLE_AT_LINE

    for required in (
        "risks_and_edge_cases",
        "verified_invariants",
        "semantic_invariants",
        "unverified_claims",
        "context_gaps",
        "Late-Round Exception",
    ):
        assert required in STATIC_REVIEW_INSTRUCTION

    # Sync round > 2 reconciles Late-Round Blocker Narrowing in both directive and reminder
    sync_round3 = build_transient_turn_content(
        {
            "canonical": "pull_request.synchronize",
            "sender": {"login": "dev"},
            "raw_payload": {
                "pull_request": {"number": 50, "title": "Fix"},
                "previous_bot_reviews": [],
                "prior_reviews_had_findings": False,
                "review_round_number": 3,
                "pr_diff": "+x = 1",
                "changed_files": ["src/a.py"],
            },
        }
    )
    assert "supersedes Section 3b `minor_suggestions` rules" in sync_round3
    assert "respecting Late-Round Blocker Narrowing (`[]`) as round > 2 is active" in sync_round3
    assert "submit_sync_review" in sync_round3
    assert "risks_and_edge_cases" in sync_round3
    assert "context_gaps" in sync_round3


def test_conversational_turn_surfaces_prior_review_scorecard_without_sync_tracker() -> None:
    """Conversational follow-ups get verdict/scorecard triggers instead of SyncReviewResponse tracker."""
    from webhook_agent.core.prompts import (
        CONVERSATIONAL_INSTRUCTION,
        build_transient_turn_content,
    )

    assert "non-`PASS` scorecard dimension(s)" in CONVERSATIONAL_INSTRUCTION
    assert "never a generic GitHub definition of `COMMENT`" in CONVERSATIONAL_INSTRUCTION

    prior_review = (
        "Review (State: COMMENTED):\n## Review\n"
        "<!-- hannibal-review-metadata: "
        '{"verdict":"COMMENT","sha":"a6dbd79a1b9e",'
        '"scorecard":[{"dimension":"Test Coverage & Regressions","status":"WARN",'
        '"notes":"Modified code contains 13 symbol(s) (_clamp_delay) lacking direct test references."}],'
        '"critical_issues":[],"minor_suggestions":[],"unverified_claims":[],"risks":[]} -->'
    )
    msg = build_transient_turn_content(
        {
            "canonical": "issue_comment.created",
            "sender": {"login": "reviewer"},
            "raw_payload": {
                "issue": {
                    "number": 12,
                    "title": "Docs & JSDoc updates",
                    "pull_request": {"url": "x"},
                },
                "comment": {"body": "@hannibal Why was your review downgraded to COMMENT?"},
                "previous_bot_reviews": prior_review,
                "prior_reviews_had_findings": True,
                "prior_actionable_findings": [],
            },
        }
    )

    assert "### 💬 Prior Bot Review Context (For Discussion Only)" in msg
    assert "Verdict: COMMENT" in msg
    assert "[WARN] Test Coverage & Regressions: Modified code contains 13 symbol(s)" in msg
    assert "SyncReviewResponse" not in msg
    assert "ACTION DIRECTIVE FOR RESOLUTION TRACKER" not in msg


def test_formal_audit_turn_includes_doc_and_comment_scope_guidance(tmp_path) -> None:
    """Formal audits of README/doc/comment diffs direct prose fact-checking and protect context code."""
    from webhook_agent.core.prompts import STATIC_REVIEW_INSTRUCTION, build_transient_turn_content

    assert "Documentation, README & Comment Auditing" in STATIC_REVIEW_INSTRUCTION

    (tmp_path / "README.md").write_text("# Docs\n", encoding="utf-8")
    (tmp_path / "RemoteMCP.py").write_text(
        "# header comment\ndef run():\n    return 1\n", encoding="utf-8"
    )
    (tmp_path / "index.js").write_text("/**\n * Doc.\n */\nfunction ok() {}\n", encoding="utf-8")

    diff_text = (
        "diff --git a/README.md b/README.md\n"
        "--- a/README.md\n"
        "+++ b/README.md\n"
        "@@ -1 +1 @@\n"
        "-# Old\n"
        "+# Docs\n"
        "diff --git a/RemoteMCP.py b/RemoteMCP.py\n"
        "--- a/RemoteMCP.py\n"
        "+++ b/RemoteMCP.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-# old\n"
        "+# header comment\n"
        " def run():\n"
        "diff --git a/index.js b/index.js\n"
        "--- a/index.js\n"
        "+++ b/index.js\n"
        "@@ -1,3 +1,3 @@\n"
        " /**\n"
        "- * Old.\n"
        "+ * Doc.\n"
        "  */\n"
    )

    msg = build_transient_turn_content(
        {
            "canonical": "pull_request.opened",
            "sender": {"login": "author"},
            "workspace_path": str(tmp_path),
            "raw_payload": {
                "pull_request": {"number": 12, "title": "Docs cleanup"},
                "changed_files": ["README.md", "RemoteMCP.py", "index.js"],
                "pr_diff": diff_text,
            },
        }
    )

    assert "### 📝 Documentation & Comment Scope Guidance" in msg
    assert "Non-Functional Diff Only" in msg
    assert "Fact-check concrete technical claims" in msg
    assert "RemoteMCP.py, index.js" in msg
    assert "Do NOT flag untouched pre-existing runtime logic" in msg
    assert "return `[]` unless the edited docs/comments themselves introduce" in msg
    assert "`risks_and_edge_cases`: Optional" in msg
    assert "**risks_and_edge_cases**: Optional" in STATIC_REVIEW_INSTRUCTION
