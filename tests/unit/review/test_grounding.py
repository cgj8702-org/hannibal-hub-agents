"""Unit tests for deterministic review-citation grounding checks.

These tests exercise :mod:`webhook_agent.review.grounding` with hand-written diffs. They
assert both the accept and the reject path, because a verifier that only ever rejects is as
useless as one that only ever accepts.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from webhook_agent.review.grounding import (
    Finding,
    check_body_metadata_parity,
    check_test_count_claims,
    citation_overlap,
    diff_text_from_patches,
    extract_bare_symbols,
    extract_cited_paths,
    extract_cited_symbols,
    extract_identifiers,
    hard_reasons,
    touched_lines_by_file,
    verify_citations,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]

# src/main.py: new-side lines 10 and 11 are added; line 12 is unchanged context.
SAMPLE_DIFF = (
    "--- a/src/main.py\n"
    "+++ b/src/main.py\n"
    "@@ -10,2 +10,3 @@\n"
    "+new_line_1\n"
    "+new_line_2\n"
    " context_line\n"
)


def test_added_and_context_lines_are_tracked() -> None:
    """Lines 10-11 are added (anchors); line 12 exists as context only."""
    issues = verify_citations(
        [Finding("invariant", "src/main.py", 10, "new_line_1 is present")],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    assert issues == []


def test_placeholder_path_is_hard() -> None:
    """A placeholder path is a hard failure, matching review()'s existing gate."""
    issues = verify_citations(
        [Finding("invariant", "codebase", 10, "some invariant")], SAMPLE_DIFF, ["src/main.py"]
    )
    assert [i.code for i in issues] == ["empty_or_placeholder_path"]
    assert issues[0].is_hard


def test_suggestion_placeholder_or_empty_path_is_soft() -> None:
    """An unanchored or placeholder path on a suggestion is soft, not a hard rejection."""
    issues = verify_citations(
        [Finding("suggestion", "", None, "Consider adding unit tests")],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    assert [i.code for i in issues] == ["empty_or_placeholder_path"]
    assert not issues[0].is_hard


def test_suggestion_file_level_missing_line_is_soft() -> None:
    """A file-level suggestion with line=None is soft, allowing architectural suggestions."""
    issues = verify_citations(
        [Finding("suggestion", "src/main.py", None, "Consider refactoring this module")],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    assert [i.code for i in issues] == ["file_level_suggestion"]
    assert not issues[0].is_hard


def test_unchanged_path_is_hard() -> None:
    """Citing a file the PR does not touch is a hard failure."""
    issues = verify_citations(
        [Finding("critical", "src/other.py", 4, "something is wrong")],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    assert [i.code for i in issues] == ["path_not_changed"]
    assert issues[0].is_hard


def test_line_outside_the_diff_is_soft() -> None:
    """A line the diff never displays is unverifiable, not automatically wrong."""
    issues = verify_citations(
        [Finding("invariant", "src/main.py", 99, "guard holds")], SAMPLE_DIFF, ["src/main.py"]
    )
    assert [i.code for i in issues] == ["line_outside_diff"]
    assert not issues[0].is_hard


def test_context_only_line_is_soft() -> None:
    """Citing an unchanged context line is suspicious but not a hard failure."""
    issues = verify_citations(
        [Finding("invariant", "src/main.py", 12, "context_line is unchanged")],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    assert [i.code for i in issues] == ["context_only_line"]
    assert not issues[0].is_hard


def test_missing_evidence_is_hard() -> None:
    """A citation with no evidence is a hard failure."""
    issues = verify_citations(
        [Finding("invariant", "src/main.py", 10, "   ")], SAMPLE_DIFF, ["src/main.py"]
    )
    assert [i.code for i in issues] == ["missing_evidence"]
    assert issues[0].is_hard


def test_changed_file_without_patch_is_unverifiable_not_unwanted() -> None:
    """A changed binary file with no patch must be 'soft', never 'path_not_changed'.

    This is the false-positive guard: the authoritative changed-path list is what
    distinguishes "the PR did not touch this" from "there is no patch text to check".
    """
    issues = verify_citations(
        [Finding("invariant", "assets/logo.png", 3, "asset role is unchanged")],
        SAMPLE_DIFF,
        ["src/main.py", "assets/logo.png"],
    )
    assert [i.code for i in issues] == ["path_unverifiable"]
    assert not issues[0].is_hard


def test_prefixed_and_bare_paths_are_equivalent() -> None:
    """git's a/ and b/ prefixes are stripped before comparison."""
    issues = verify_citations(
        [Finding("invariant", "b/src/main.py", 10, "new_line_1 is present")],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    assert issues == []


def test_hard_reasons_filters_out_soft_issues() -> None:
    """hard_reasons() returns only the model-facing hard failures."""
    issues = verify_citations(
        [
            Finding("invariant", "codebase", 10, "evidence"),
            Finding("invariant", "src/main.py", 99, "evidence"),
        ],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    assert len(issues) == 2
    assert len(hard_reasons(issues)) == 1
    assert "no exact file path" in hard_reasons(issues)[0]


def test_low_overlap_is_advisory_and_never_gates() -> None:
    """A legitimate paraphrased claim can score 0.0 overlap and must still pass.

    Executable documentation of why citation_overlap is a reporting metric only: on the
    real PR #258 fixture the bot's legitimate DRY suggestion scores 0.0.
    """
    issues = verify_citations(
        [
            Finding(
                "suggestion",
                "src/main.py",
                10,
                "Extract the duplicated alias resolution into a shared helper mixin",
            )
        ],
        SAMPLE_DIFF,
        ["src/main.py"],
    )
    overlaps = citation_overlap(
        [Finding("suggestion", "src/main.py", 10, "Extract the duplicated alias resolution")],
        SAMPLE_DIFF,
    )
    assert issues == [], "prose claims must not be rejected for low lexical overlap"
    assert overlaps and overlaps[0].overlap == 0.0


def test_diff_text_from_patches_skips_missing_patches() -> None:
    """Files with patch=None (binary or truncated) contribute no diff text."""
    diff = diff_text_from_patches({"a/b.py": None, "b/c.py": "@@ -1,1 +1,1 @@\n+x\n"})
    assert "+++ b/c.py" in diff
    assert "b.py" not in diff.replace("+++ b/c.py", "")


def test_extract_identifiers_lowercases_and_drops_digits_and_short_tokens() -> None:
    """The diff-side tokenizer keeps word-like tokens and lowercases them."""
    tokens = extract_identifiers("Foo bar _x_ grounding_patches 42 pr")
    assert tokens == {"foo", "bar", "_x_", "grounding_patches"}


def test_extract_cited_symbols_reads_only_backticked_spans() -> None:
    """The claim-side extractor trusts backticks, which is the reviewer's convention."""
    text = "`_collect_pr_patches()` and pr.get_files() and `STRICT_REVIEW_GROUNDING`"
    assert extract_cited_symbols(text) == {"_collect_pr_patches", "strict_review_grounding"}


def test_extract_cited_symbols_ignores_unbackticked_code() -> None:
    """Prose that mentions code without backticks yields no symbols (R2, not R1)."""
    assert extract_cited_symbols("the patch collection reuses cached data") == set()


def test_extract_bare_symbols_reads_snake_case_without_backticks() -> None:
    """The backtick dodge is closed: bare _collect_pr_patches is still a symbol."""
    text = "_collect_pr_patches now reuses cached patches"
    assert extract_bare_symbols(text) == {"_collect_pr_patches"}


def test_extract_bare_symbols_ignores_plain_english_prose() -> None:
    """Prose cannot manufacture a pass: no code-like token, no symbol."""
    assert extract_bare_symbols("the patch collection fallback now reuses cached data") == set()


def test_extract_bare_symbols_reads_camel_case_and_skips_stopwords() -> None:
    """camelCase counts as code; stopwords never do, even with underscores nearby."""
    assert extract_bare_symbols("mergePr was removed") == {"mergepr"}
    assert extract_bare_symbols("the invariant still holds") == set()


def test_extract_cited_paths_reads_bare_and_full_paths() -> None:
    """Both 'fixed in github_tools.py' and 'see src/foo.py' are paths."""
    assert extract_cited_paths("fixed in github_tools.py") == {"github_tools.py"}
    assert extract_cited_paths("see src/webhook_agent/tools/github_tools.py") == {
        "src/webhook_agent/tools/github_tools.py"
    }


def test_extract_cited_paths_ignores_prose_without_paths() -> None:
    """'the fallback path' has no slash or extension, so it is not a path."""
    assert extract_cited_paths("the patch collection fallback now reuses cached data") == set()


def test_extract_cited_paths_ignores_dotted_calls() -> None:
    """`subprocess.run` and `gh.api` are symbols, not file paths."""
    assert extract_cited_paths("uses subprocess.run with check=False") == set()
    assert extract_cited_paths("calls gh.api paginate") == set()


def test_touched_lines_by_file() -> None:
    """touched_lines_by_file parses unified diff patches and handles None patch."""
    patches = {
        "src/main.py": "@@ -10,2 +10,3 @@\n+new_line_1\n+new_line_2\n context_line\n",
        "assets/logo.png": None,
    }
    touched = touched_lines_by_file(patches)
    assert touched["src/main.py"] == {10, 11}
    assert touched["assets/logo.png"] == set()


def test_verify_citations_with_touched_dict() -> None:
    """verify_citations accepts (findings, touched, diff_text)."""
    patches = {
        "src/main.py": "@@ -10,2 +10,3 @@\n+new_line_1\n+new_line_2\n context_line\n",
    }
    touched = touched_lines_by_file(patches)
    diff = diff_text_from_patches(patches)

    issues = verify_citations(
        [
            Finding("invariant", "src/main.py", 10, "`new_line_1`"),
            Finding("invariant", "src/main.py", 99, "`new_line_1`"),
        ],
        touched,
        diff,
    )
    assert len(issues) == 1
    assert issues[0].code == "line_outside_diff"


# ---------------------------------------------------------------------------
# Phase 8: Resolution Integrity & Deletion-Aware Evidence Tests
# ---------------------------------------------------------------------------

DELETION_DIFF = (
    "--- a/src/worker.py\n"
    "+++ b/src/worker.py\n"
    "@@ -20,4 +20,1 @@\n"
    "-unsafe_fallback_call()\n"
    "-legacy_clean_step()\n"
    "-extra_line()\n"
    "+safe_call()\n"
)


def test_resolution_unresolved_when_evidence_not_in_diff() -> None:
    """A RESOLVED claim whose evidence is not supported by current diff/code stays UNRESOLVED."""
    from webhook_agent.review.grounding import verify_resolutions

    # Finding with RESOLVED status, but evidence describes something NOT in the diff
    res_items = [
        {
            "item_description": "pr.get_files() latency overhead risk",
            "status": "RESOLVED",
            "evidence": "fallback only runs on un-investigated PR paths",
            "path": "src/webhook_agent/tools/github_tools.py",
        }
    ]
    # In DELETION_DIFF, src/webhook_agent/tools/github_tools.py isn't even touched, nor is that text present.
    checked = verify_resolutions(res_items, DELETION_DIFF, ["src/worker.py"])
    assert len(checked) == 1
    assert checked[0]["status"] == "UNRESOLVED"
    assert "not grounded in current code diff" in checked[0].get("grounding_note", "").lower()


def test_resolution_deletion_aware_evidence_accepts_removal_hunk() -> None:
    """When cited code was deleted, pre-image removal hunk ('-') acts as supporting evidence."""
    from webhook_agent.review.grounding import verify_resolutions

    res_items = [
        {
            "item_description": "unsafe_fallback_call security flaw",
            "status": "RESOLVED",
            "evidence": "-unsafe_fallback_call() removed from worker",
            "path": "src/worker.py",
            "line": 20,
        }
    ]
    checked = verify_resolutions(res_items, DELETION_DIFF, ["src/worker.py"])
    assert len(checked) == 1
    assert checked[0]["status"] == "RESOLVED"


def test_behavioral_invariant_without_diff_quote_or_test_is_rejected() -> None:
    """A behavioral invariant claim without test or diff quote evidence fails grounding."""
    from webhook_agent.review.grounding import Finding, verify_citations

    # Static fact invariant vs Behavioral claim invariant
    static_inv = Finding(
        kind="invariant",
        path="src/main.py",
        line=10,
        evidence="DEFAULT_STRICT_REVIEW_GROUNDING = '0'",
    )
    behavioral_inv = Finding(
        kind="invariant",
        path="src/main.py",
        line=10,
        evidence="grounding skips gracefully when patch text is unavailable",
    )

    issues_static = verify_citations([static_inv], SAMPLE_DIFF, ["src/main.py"])
    issues_behavioral = verify_citations([behavioral_inv], SAMPLE_DIFF, ["src/main.py"])

    assert issues_static == []
    assert len(issues_behavioral) == 1
    assert issues_behavioral[0].code == "unsubstantiated_behavioral_invariant"


def test_resolution_path_only_without_symbols_is_unresolved() -> None:
    """A resolution citing only a changed path but no symbols cannot claim RESOLVED."""
    from webhook_agent.review.grounding import verify_resolutions

    res_items = [
        {
            "item_description": "Cleaned up worker file",
            "status": "RESOLVED",
            "evidence": "Fixed things properly",
            "path": "src/worker.py",
        }
    ]
    checked = verify_resolutions(res_items, DELETION_DIFF, ["src/worker.py"])
    assert len(checked) == 1
    assert checked[0]["status"] == "UNRESOLVED"


def test_resolution_symbol_evidence_scoped_to_cited_path() -> None:
    """Symbol evidence from another file cannot ground a resolution for a cited path."""
    from webhook_agent.review.grounding import verify_resolutions

    multi_file_diff = (
        "--- a/src/alpha.py\n"
        "+++ b/src/alpha.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+alpha_feature_flag = True\n"
        "--- a/src/beta.py\n"
        "+++ b/src/beta.py\n"
        "@@ -1,2 +1,3 @@\n"
        "+beta_helper_call()\n"
    )
    # Resolution cites src/beta.py, but evidence references a symbol present only in src/alpha.py
    res_items = [
        {
            "item_description": "Update beta logic",
            "status": "RESOLVED",
            "evidence": "alpha_feature_flag enables logic",
            "path": "src/beta.py",
        }
    ]
    checked = verify_resolutions(res_items, multi_file_diff, ["src/alpha.py", "src/beta.py"])
    assert len(checked) == 1
    assert checked[0]["status"] == "UNRESOLVED"

    # When citing the symbol that actually appears in src/beta.py, it is grounded as RESOLVED
    res_items_valid = [
        {
            "item_description": "Update beta logic",
            "status": "RESOLVED",
            "evidence": "beta_helper_call invoked",
            "path": "src/beta.py",
        }
    ]
    checked_valid = verify_resolutions(
        res_items_valid, multi_file_diff, ["src/alpha.py", "src/beta.py"]
    )
    assert len(checked_valid) == 1
    assert checked_valid[0]["status"] == "RESOLVED"


def test_behavioral_invariant_with_diff_quote_or_test_passes() -> None:
    """A behavioral invariant passes when supported by a verified diff quote or test function citation."""
    from webhook_agent.review.grounding import Finding, verify_citations

    # 1. Backtick quote present in diff passes
    inv_quote = Finding(
        kind="invariant",
        path="src/main.py",
        line=10,
        evidence="skips processing when `new_line_1` encountered",
    )
    assert verify_citations([inv_quote], SAMPLE_DIFF, ["src/main.py"]) == []

    # 2. Test citation token passes
    inv_test = Finding(
        kind="invariant",
        path="src/main.py",
        line=10,
        evidence="gracefully handles retries verified in test_retry_fallback",
    )
    assert verify_citations([inv_test], SAMPLE_DIFF, ["src/main.py"]) == []

    # 3. Prose containing '=' but no diff quote or test citation is rejected
    inv_prose_equals = Finding(
        kind="invariant",
        path="src/main.py",
        line=10,
        evidence="handles retries when retry_count = None",
    )
    issues = verify_citations([inv_prose_equals], SAMPLE_DIFF, ["src/main.py"])
    assert len(issues) == 1
    assert issues[0].code == "unsubstantiated_behavioral_invariant"


def test_backticked_path_citation_not_treated_as_code_quote() -> None:
    """A backticked file path or line citation in evidence must not trigger evidence_not_in_diff."""
    from webhook_agent.review.grounding import Finding, verify_citations

    finding = Finding(
        kind="invariant",
        path="src/main.py",
        line=10,
        evidence="Shadow mode telemetry logging verified (`src/main.py:10`)",
    )
    issues = verify_citations([finding], SAMPLE_DIFF, ["src/main.py"])
    assert issues == []


def test_multi_symbol_prose_does_not_concatenate_into_diff_failure() -> None:
    """Multiple backticked symbols in prose must not be concatenated into a continuous diff query."""
    from webhook_agent.review.grounding import Finding, verify_citations

    finding = Finding(
        kind="suggestion",
        path="src/main.py",
        line=10,
        evidence="Consider refactoring `new_line_1` and `new_line_2` into a single helper.",
    )
    issues = verify_citations([finding], SAMPLE_DIFF, ["src/main.py"])
    assert issues == []


def test_long_untrue_code_quote_still_rejected() -> None:
    """A long code quote (> 24 chars) that does not exist in the diff must be rejected."""
    from webhook_agent.review.grounding import Finding, verify_citations

    finding = Finding(
        kind="critical",
        path="src/main.py",
        line=10,
        evidence="Fabricated code quote: `this_function_does_not_exist_anywhere_in_the_diff()`",
    )
    issues = verify_citations([finding], SAMPLE_DIFF, ["src/main.py"])
    assert len(issues) == 1
    assert issues[0].code == "evidence_not_in_diff"
    assert issues[0].is_hard


def test_is_path_citation_helper() -> None:
    """Verify _is_path_citation accurately distinguishes file paths from code symbols."""
    from webhook_agent.review.grounding.citations import _is_path_citation

    # File paths and line citations
    assert _is_path_citation("src/main.py:10", "src/main.py") is True
    assert _is_path_citation(".github/dependabot.yml:11-19") is True
    assert _is_path_citation("src/webhook_agent/processor.py") is True
    assert _is_path_citation("main.py", "src/main.py") is True
    assert _is_path_citation("main.py") is True

    # Code symbols and expressions
    assert _is_path_citation("ToolInputBase") is False
    assert _is_path_citation("calculate_strict_verdict") is False
    assert _is_path_citation("logger.info('hello')") is False
    assert _is_path_citation("x = 1") is False
    assert _is_path_citation("self.diff") is False
    assert _is_path_citation("cls.handler") is False


def test_is_machine_verified_invariant() -> None:
    """Verify is_machine_verified_invariant distinguishes machine-checked from semantic claims."""
    from webhook_agent.review.grounding import is_machine_verified_invariant

    # 1. Path:line citation with non-behavioral prose -> Machine-Verified
    inv_fact = "Telemetry logging configured (`src/main.py:10`)"
    assert is_machine_verified_invariant(inv_fact, SAMPLE_DIFF, ["src/main.py"]) is True

    # 2. Path:line citation with behavioral keyword AND diff quote -> Machine-Verified
    inv_diff_quote = "skips processing when `new_line_1` encountered (`src/main.py:10`)"
    assert is_machine_verified_invariant(inv_diff_quote, SAMPLE_DIFF, ["src/main.py"]) is True

    # 3. Path:line citation with behavioral keyword AND test citation -> Machine-Verified
    inv_test = "gracefully handles retries verified in test_retry_fallback (`src/main.py:10`)"
    assert is_machine_verified_invariant(inv_test, SAMPLE_DIFF, ["src/main.py"]) is True

    # 4. Path:line citation with behavioral keyword WITHOUT diff quote or test -> Semantic
    inv_unsubstantiated = "handles retries when retry_count = None (`src/main.py:10`)"
    assert is_machine_verified_invariant(inv_unsubstantiated, SAMPLE_DIFF, ["src/main.py"]) is False

    # 5. Path not in diff -> Not machine verified (Semantic or ungrounded)
    inv_wrong_path = "Logging configured (`src/other.py:10`)"
    assert is_machine_verified_invariant(inv_wrong_path, SAMPLE_DIFF, ["src/main.py"]) is False

    # 6. No path citation, broad natural language assertion -> Semantic
    inv_prose = "Backward compatibility preserved across async workers."
    assert is_machine_verified_invariant(inv_prose, SAMPLE_DIFF, ["src/main.py"]) is False

    # 7. No path citation, but cites test present in diff -> Machine-Verified
    diff_with_test = SAMPLE_DIFF + "\n+def test_worker_pool(): pass\n"
    inv_test_diff = "Worker pool concurrency verified in test_worker_pool."
    assert is_machine_verified_invariant(inv_test_diff, diff_with_test, ["src/main.py"]) is True


def test_partition_invariants() -> None:
    """Verify partition_invariants cleanly splits mixed invariant lists."""
    from webhook_agent.review.grounding import partition_invariants

    invariants = [
        "Telemetry logging configured (`src/main.py:10`)",
        "handles retries when retry_count = None (`src/main.py:10`)",
        "Backward compatibility preserved across async workers.",
        "skips processing when `new_line_1` encountered (`src/main.py:10`)",
    ]

    verified, semantic = partition_invariants(invariants, SAMPLE_DIFF, ["src/main.py"])

    assert verified == [
        "Telemetry logging configured (`src/main.py:10`)",
        "skips processing when `new_line_1` encountered (`src/main.py:10`)",
    ]
    assert semantic == [
        "handles retries when retry_count = None (`src/main.py:10`)",
        "Backward compatibility preserved across async workers.",
    ]


def test_verify_semantic_invariant_rejects_nonexistent_file() -> None:
    """An invariant citing a file that does not exist in changed_paths or repo is hallucinated."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    inv = "Ensures valid transactions in `src/nonexistent/phantom_db.py:42`"
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "HALLUCINATED"
    assert "phantom_db.py" in reason


def test_verify_semantic_invariant_allows_stdlib_symbols_without_path_error() -> None:
    """An invariant citing standard library classes like asyncio.Lock is not treated as a hallucinated file."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    diff = "--- a/src/main.py\n+++ b/src/main.py\n@@ -1,1 +1,2 @@\n+import asyncio\n+lock = asyncio.Lock()\n"
    inv = "The use of `asyncio.Lock` guarantees atomicity of state updates."
    status, _reason = verify_semantic_invariant(inv, diff, ["src/main.py"])
    assert status == "GROUNDED"


def test_verify_semantic_invariant_rejects_nonexistent_test() -> None:
    """An invariant claiming a test that does not exist in diff or suite is hallucinated."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    inv = "Thread safety guaranteed by test_phantom_concurrency_race_condition"
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "HALLUCINATED"
    assert "test_phantom_concurrency_race_condition" in reason


def test_verify_semantic_invariant_rejects_phantom_symbol() -> None:
    """An invariant citing domain symbols that exist nowhere in diff or repo is hallucinated."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    inv = "Maintains that `PhantomDistributedMutex` prevents lock contention"
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "HALLUCINATED"
    assert "phantomdistributedmutex" in reason


def test_verify_semantic_invariant_accepts_grounded_invariant() -> None:
    """An invariant citing a valid changed file and diff symbol is grounded."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    inv = "Ensures that `new_line_1` properly initializes logger in `src/main.py`"
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "GROUNDED"
    assert "Grounded" in reason


def test_verify_semantic_invariant_demotes_unanchored_claim() -> None:
    """An invariant asserting unverified claims or residual uncertainty is demoted to unverified."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    inv = "Residual uncertainty regarding whether telemetry storage scales linearly"
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "UNVERIFIED"
    assert "unverified_claims" in reason


def test_filter_and_ground_semantic_invariants_triages_and_purges() -> None:
    """filter_and_ground_semantic_invariants keeps grounded, demotes unanchored, and purges hallucinations."""
    from webhook_agent.review.grounding import filter_and_ground_semantic_invariants

    invariants = [
        "Ensures that `new_line_1` properly initializes logger in `src/main.py`",
        "Ensures valid transactions in `src/nonexistent/phantom_db.py:42`",
        "Residual uncertainty regarding global cluster memory scaling",
        "Thread safety guaranteed by test_phantom_concurrency_race_condition",
        "Maintains that `PhantomDistributedMutex` prevents lock contention",
    ]

    grounded, demoted = filter_and_ground_semantic_invariants(
        invariants, SAMPLE_DIFF, ["src/main.py"]
    )

    assert grounded == [
        "Ensures that `new_line_1` properly initializes logger in `src/main.py`",
    ]
    assert demoted == [
        "Residual uncertainty regarding global cluster memory scaling",
    ]


def test_extract_json_payload_recovers_from_trailing_commas() -> None:
    """extract_json_payload must cleanly recover full review object when trailing commas are present."""
    from webhook_agent.review.formatter import extract_json_payload

    raw = """```json
    {
      "executive_summary": "Comprehensive architectural overhaul.",
      "scorecard": [
        {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Solid."},
      ],
      "verified_invariants": [
        "Invariant A",
        "Invariant B",
      ],
      "verdict": "APPROVE",
    }
    ```"""
    parsed = extract_json_payload(raw)
    assert parsed is not None
    assert parsed["executive_summary"] == "Comprehensive architectural overhaul."
    assert len(parsed["scorecard"]) == 1
    assert len(parsed["verified_invariants"]) == 2
    assert parsed["verdict"] == "APPROVE"


def test_verify_semantic_invariant_rejects_fabricated_directory_with_real_basename() -> None:
    """A fabricated path with a common basename (e.g. src/nonexistent/main.py) must be rejected."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    inv = "Maintains event integrity in `src/nonexistent/main.py:15`"
    # Even though main.py exists in changed_paths, src/nonexistent/main.py does not!
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "HALLUCINATED"
    assert "src/nonexistent/main.py" in reason


def test_test_exists_in_suite_ignores_commented_definitions(tmp_path: Path) -> None:
    """_test_exists_in_suite must ignore comments like '# def test_foo' in diff text."""
    from webhook_agent.review.grounding.invariants import _test_exists_in_suite

    diff_with_comment = """
--- a/src/test_example.py
+++ b/src/test_example.py
@@ -10,3 +10,4 @@
+# def test_commented_fake(): pass
+# def test_something_else(self):
    return True
"""
    assert not _test_exists_in_suite("test_commented_fake", diff_with_comment, repo_root=tmp_path)
    assert not _test_exists_in_suite("test_something_else", diff_with_comment, repo_root=tmp_path)

    diff_with_real_def = """
--- a/src/test_example.py
+++ b/src/test_example.py
@@ -10,3 +10,4 @@
+def test_real_new_test():
+    assert True
"""
    assert _test_exists_in_suite("test_real_new_test", diff_with_real_def, repo_root=tmp_path)


def test_verify_semantic_invariant_preserves_prose_slashes() -> None:
    """Prose containing slashes (e.g. read/write, async/await) must not be purged as missing files."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    inv = "Preserves read/write ordering and handles async/await concurrency under high load"
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "GROUNDED"
    assert "Grounded" in reason


def test_verify_semantic_invariant_rejects_compound_symbol_with_phantom_token() -> None:
    """A claim citing a compound symbol with a phantom token must be rejected even if one token exists."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    # 'open' or 'acquire' might exist in builtins/codebase, but 'PhantomDistributedMutex' does not!
    inv = "Maintains that `PhantomDistributedMutex.acquire()` serializes callers across nodes"
    status, reason = verify_semantic_invariant(inv, SAMPLE_DIFF, ["src/main.py"])
    assert status == "HALLUCINATED"
    assert "phantomdistributedmutex" in reason.lower()


def test_symbol_exists_in_codebase_token_level_match(tmp_path: Path) -> None:
    """_symbol_exists_in_codebase must match diff identifiers as tokens, not substrings."""
    from webhook_agent.review.grounding.invariants import _symbol_exists_in_codebase

    diff_text = """
+    # Diff mentioning running workers
+    is_phantom_worker_active = True
"""
    # 'phantom_worker' is a substring of 'is_phantom_worker_active', but not a standalone token
    assert not _symbol_exists_in_codebase(
        "phantom_worker", diff_text, changed_paths=["src/main.py"], repo_root=tmp_path
    )
    assert _symbol_exists_in_codebase(
        "is_phantom_worker_active", diff_text, changed_paths=["src/main.py"], repo_root=tmp_path
    )


def test_extract_grounding_findings_includes_scorecard() -> None:
    """extract_grounding_findings must extract path:line citations from scorecard notes."""
    from webhook_agent.review.grounding import extract_grounding_findings
    from webhook_agent.review.schemas import CodeReviewResponse, ScorecardItem

    cr = CodeReviewResponse(
        executive_summary="Clean implementation.",
        scorecard=[
            ScorecardItem(
                dimension="Logic & Boundaries",
                status="PASS",
                notes="Verified boundary check at src/app.py:10.",
            ),
            ScorecardItem(
                dimension="Security & Secrets",
                status="PASS",
                notes="No credentials leaked, verified in src/auth.py:42.",
            ),
        ],
        critical_issues=[],
        minor_suggestions=[],
    )

    findings = extract_grounding_findings(cr)
    scorecard_findings = [f for f in findings if f.kind == "scorecard"]
    assert len(scorecard_findings) == 2
    assert scorecard_findings[0].path == "src/app.py"
    assert scorecard_findings[0].line == 10
    assert scorecard_findings[1].path == "src/auth.py"
    assert scorecard_findings[1].line == 42


def test_scorecard_citation_grounding() -> None:
    """verify_citations must check scorecard citations against the diff."""
    from webhook_agent.review.grounding import Finding, verify_citations

    diff = """--- a/src/app.py
+++ b/src/app.py
@@ -10,2 +10,2 @@
-def old():
+def new():
"""
    # 1. Valid line in diff
    finding_valid = Finding(
        kind="scorecard",
        path="src/app.py",
        line=10,
        evidence="Boundary check at src/app.py:10",
    )
    issues_valid = verify_citations([finding_valid], diff, changed_paths=["src/app.py"])
    assert not issues_valid

    # 2. Line outside diff
    finding_outside = Finding(
        kind="scorecard",
        path="src/app.py",
        line=999,
        evidence="Non-existent line at src/app.py:999",
    )
    issues_outside = verify_citations([finding_outside], diff, changed_paths=["src/app.py"])
    assert any(i.code == "line_outside_diff" for i in issues_outside)

    # 3. Path not changed by PR
    finding_unchanged = Finding(
        kind="scorecard",
        path="src/other.py",
        line=5,
        evidence="Existing file src/other.py:5",
    )
    issues_unchanged = verify_citations([finding_unchanged], diff, changed_paths=["src/app.py"])
    assert any(i.code == "scorecard_path_not_changed" for i in issues_unchanged)

    # 4. Out-of-diff backtick code quote does not cause hard evidence_not_in_diff
    finding_with_external_quote = Finding(
        kind="scorecard",
        path="src/app.py",
        line=10,
        evidence="Calls `external_function_that_is_in_another_file_entirely()` at src/app.py:10",
    )
    issues_external = verify_citations(
        [finding_with_external_quote], diff, changed_paths=["src/app.py"]
    )
    assert not any(i.code == "evidence_not_in_diff" for i in issues_external)


def test_extract_scorecard_invariants() -> None:
    """extract_scorecard_invariants must recover diff-grounded citations as verified invariants."""
    from webhook_agent.review.grounding import extract_scorecard_invariants
    from webhook_agent.review.schemas import ScorecardItem

    diff = """--- a/src/core.py
+++ b/src/core.py
@@ -14,3 +14,3 @@
 context_line()
-old_code()
+new_code()
"""
    scorecard = [
        ScorecardItem(
            dimension="Logic & Boundaries",
            status="PASS",
            notes="Implemented cleanly in (src/core.py:15).",
        ),
        ScorecardItem(
            dimension="Security & Secrets",
            status="PASS",
            notes="Checked pre-existing line src/core.py:999.",
        ),
        ScorecardItem(
            dimension="Concurrency & State",
            status="FAIL",
            notes="Defective race condition at src/core.py:15.",
        ),
        ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="PASS",
            notes="Observed unchanged context line src/core.py:14.",
        ),
    ]

    recovered = extract_scorecard_invariants(scorecard, diff, changed_paths=["src/core.py"])
    assert len(recovered) == 1
    assert "src/core.py:15: Logic & Boundaries check verified in PR diff." in recovered[0]


def test_check_test_count_claims_matching_count() -> None:
    diff_text = """--- a/tests/test_foo.py
+++ b/tests/test_foo.py
@@ -10,1 +10,5 @@
+def test_feature_alpha():
+    pass
+
+def test_feature_beta():
+    pass
"""
    body = "Review findings: verified 2 tests added for feature coverage."
    issues = check_test_count_claims(body, diff_text)
    assert issues == []


def test_check_test_count_claims_mismatch_flagged() -> None:
    diff_text = """--- a/tests/test_foo.py
+++ b/tests/test_foo.py
@@ -10,1 +10,3 @@
+def test_only_one():
+    pass
"""
    body = "Review claims 5 tests covering all edge scenarios."
    issues = check_test_count_claims(body, diff_text)
    assert len(issues) == 1
    assert issues[0].code == "test_count_mismatch"
    assert "Review claims 5 tests" in issues[0].reason


def test_check_body_metadata_parity_valid() -> None:
    body = "## Summary\n### Verified Invariants\n- test invariant verified in diff."
    metadata = {"verified_invariants": ["test invariant verified in diff."]}
    issues = check_body_metadata_parity(body, metadata)
    assert issues == []


def test_check_body_metadata_parity_missing_footer() -> None:
    body = "## Summary\n### Verified Invariants\n- test invariant rendered."
    metadata: dict[str, list[str]] = {}
    issues = check_body_metadata_parity(body, metadata)
    assert len(issues) == 1
    assert issues[0].code == "body_metadata_parity_mismatch"


def test_replay_harness_subsystem_is_purged() -> None:
    """Ensure obsolete replay modules and review exports cannot be imported."""
    import webhook_agent.review as review_module

    assert not hasattr(review_module, "BaselineReport")
    assert not hasattr(review_module, "ReviewEvaluation")
    assert not hasattr(review_module, "evaluate_fixture")


def test_extract_cited_paths_preserves_dotfiles() -> None:
    """Dotfile paths like .github/policy.yml must keep their leading dot."""
    from webhook_agent.review.grounding import extract_cited_paths

    paths = extract_cited_paths(
        "Updated `.github/policy.yml`, `./.githooks/pre-commit`, `./src/main.py`, and `.ruff.toml`."
    )
    assert ".github/policy.yml" in paths
    assert "github/policy.yml" not in paths
    assert ".githooks/pre-commit" in paths
    assert "src/main.py" in paths
    assert ".ruff.toml" in paths


def test_verify_semantic_invariant_accepts_dotfile_paths(tmp_path: Path) -> None:
    """Semantic invariants citing real dotfiles like .github/policy.yml must not be falsely purged."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    github_dir = tmp_path / ".github"
    github_dir.mkdir()
    (github_dir / "policy.yml").write_text("stale_days: 30\n", encoding="utf-8")
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "deploy_router.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    diff = "--- a/README.md\n+++ b/README.md\n@@ -1,1 +1,2 @@\n+# Docs\n+Added `.github/policy.yml` and `scripts/deploy_router.sh`\n"
    inv = (
        "The directory structure documentation corresponds to the updated repository layout "
        "after incorporating `.github/policy.yml` and `scripts/deploy_router.sh`."
    )
    status, reason = verify_semantic_invariant(
        inv,
        diff,
        changed_paths=["README.md"],
        repo_root=tmp_path,
    )
    assert status == "GROUNDED", f"Expected GROUNDED, got {status}: {reason}"


def test_verify_resolutions_ignores_none_path_and_matches_basenames() -> None:
    """SyncResolutionItem(path=None) must not turn None into 'None' and demote grounded resolutions."""
    from webhook_agent.review.grounding import verify_resolutions
    from webhook_agent.review.schemas import SyncResolutionItem

    diff = (
        "--- a/tests/unit/core/test_execution.py\n"
        "+++ b/tests/unit/core/test_execution.py\n"
        "@@ -2730,1 +2730,4 @@\n"
        "+def test_switch_model_rebuilds_workflow_and_app_nodes():\n"
        "+    assert agent._session_service is initial_session_service\n"
    )
    item_no_path = SyncResolutionItem(
        item_description="Rebuilding Workflow graph at runtime could interrupt stateful execution.",
        status="RESOLVED",
        evidence="Verified via `test_switch_model_rebuilds_workflow_and_app_nodes` that `_session_service` is preserved.",
        category="RISK",
        path=None,
    )
    item_basename = SyncResolutionItem(
        item_description="Missing session preservation test in test_execution.py.",
        status="RESOLVED",
        evidence="Added `test_switch_model_rebuilds_workflow_and_app_nodes` in test_execution.py.",
        category="RISK",
        path=None,
    )

    verified = verify_resolutions([item_no_path, item_basename], diff)
    assert verified[0]["status"] == "RESOLVED"
    assert verified[1]["status"] == "RESOLVED"


def test_grounding_accepts_multiline_diff_quotes_and_parenthesized_with() -> None:
    """Evidence matching strips unified-diff +/- line markers and normalizes Ruff parenthesized with."""
    from webhook_agent.review.grounding.invariants import is_machine_verified_invariant

    diff = (
        "--- a/src/webhook_agent/models/model_chain.py\n"
        "+++ b/src/webhook_agent/models/model_chain.py\n"
        "@@ -303,2 +303,4 @@ def _is_transient_error(error: Exception) -> bool:\n"
        '     """Docstring."""\n'
        "+    if isinstance(error, TimeoutError):\n"
        "+        return True\n"
        "     if isinstance(error, GenAIServerError):\n"
        "--- a/src/webhook_agent/models/model_factory.py\n"
        "+++ b/src/webhook_agent/models/model_factory.py\n"
        "@@ -116,2 +116,6 @@ async def _call_model_with_timeout_retry():\n"
        "         try:\n"
        "+            async with (\n"
        "+                asyncio.timeout(effective_timeout),\n"
        "+                contextlib.aclosing(generate()) as attempt,\n"
        "+            ):\n"
        "+                responses = [response async for response in attempt]\n"
    )

    findings = [
        Finding(
            kind="invariant",
            path="src/webhook_agent/models/model_chain.py",
            line=304,
            evidence=(
                "src/webhook_agent/models/model_chain.py:304: "
                "`if isinstance(error, TimeoutError): return True` classifies timeouts as transient."
            ),
        ),
        Finding(
            kind="invariant",
            path="src/webhook_agent/models/model_factory.py",
            line=117,
            evidence=(
                "src/webhook_agent/models/model_factory.py:117: "
                "`async with asyncio.timeout(effective_timeout), contextlib.aclosing(generate()) as attempt:` "
                "bounds and closes stalled generators."
            ),
        ),
    ]
    issues = verify_citations(findings, diff)
    hard = [i for i in issues if i.is_hard]
    assert hard == [], f"Unexpected hard grounding issues: {hard}"
    assert is_machine_verified_invariant(findings[0].evidence, diff) is True
    assert is_machine_verified_invariant(findings[1].evidence, diff) is True

    # Fabricated code quotes must still fail hard grounding
    fabricated = [
        Finding(
            kind="invariant",
            path="src/webhook_agent/models/model_chain.py",
            line=304,
            evidence=(
                "src/webhook_agent/models/model_chain.py:304: "
                "`if isinstance(error, CompletelyMadeUpError): return False` does not exist."
            ),
        )
    ]
    fab_issues = verify_citations(fabricated, diff)
    assert any(i.code == "evidence_not_in_diff" and i.is_hard for i in fab_issues)


def test_verify_semantic_invariant_accepts_partitioning_verbs() -> None:
    """Valid architectural invariants using separation/partitioning verbs stay GROUNDED."""
    from webhook_agent.review.grounding import verify_semantic_invariant

    diff = (
        "--- a/src/webhook_agent/core/callbacks.py\n"
        "+++ b/src/webhook_agent/core/callbacks.py\n"
        "@@ -42,1 +42,3 @@\n"
        "+def _is_thought_part(part: Any) -> bool:\n"
        "+    return getattr(part, 'thought', None) is True\n"
    )
    inv = (
        "Model thoughts and visible response text are robustly partitioned across "
        "response parts without mixing internal reasoning into user-facing output."
    )
    status, reason = verify_semantic_invariant(
        inv,
        diff,
        changed_paths=["src/webhook_agent/core/callbacks.py"],
    )
    assert status == "GROUNDED", f"Expected GROUNDED, got {status}: {reason}"


def test_enforce_verdict_repairs_citations_before_grounding_telemetry(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Line drift repaired before grounding telemetry must not emit false context_only_line logs."""
    import logging
    from unittest.mock import MagicMock

    from webhook_agent.environment.context import use_environment
    from webhook_agent.environment.local import LocalEnvironment
    from webhook_agent.review.review_enforcer import _enforce_verdict

    target_file = tmp_path / "src" / "webhook_agent" / "models" / "model_chain.py"
    target_file.parent.mkdir(parents=True, exist_ok=True)
    # Put 'if isinstance(error, TimeoutError):' at line 304 (1-indexed)
    lines = ["# pad"] * 302 + [
        '    """Docstring."""',
        "    if isinstance(error, TimeoutError):",
        "        return True",
        "    if isinstance(error, GenAIServerError):",
    ]
    target_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    mock_file = MagicMock()
    mock_file.filename = "src/webhook_agent/models/model_chain.py"
    mock_file.patch = (
        "@@ -303,2 +303,4 @@ def _is_transient_error(error: Exception) -> bool:\n"
        '     """Docstring."""\n'
        "+    if isinstance(error, TimeoutError):\n"
        "+        return True\n"
        "     if isinstance(error, GenAIServerError):\n"
    )
    mock_pr = MagicMock()
    mock_pr.get_files.return_value = [mock_file]
    mock_pr.get_reviews.return_value = []

    payload = (
        '{"executive_summary": "Classify timeouts as transient.", '
        '"verdict": "APPROVE", '
        '"scorecard": [{"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Clean"}], '
        '"critical_issues": [], "minor_suggestions": [], '
        '"verified_invariants": ['
        '"src/webhook_agent/models/model_chain.py:303: `if isinstance(error, TimeoutError):` classifies timeouts as transient."'
        "]}"
    )

    state = {
        "deterministic_contract_scorecard_item": {
            "dimension": "Contract Integrity",
            "status": "PASS",
            "notes": "PASS: Clean.",
        },
        "deterministic_test_scorecard_item": {
            "dimension": "Test Coverage & Regressions",
            "status": "PASS",
            "notes": "PASS: Clean.",
        },
    }
    with (
        use_environment(LocalEnvironment(tmp_path)),
        caplog.at_level(logging.INFO, logger="webhook_agent.review"),
    ):
        rendered, verdict, _ = _enforce_verdict(payload, "APPROVE", pr=mock_pr, state=state)

    assert verdict == "APPROVE"
    assert "src/webhook_agent/models/model_chain.py:304" in rendered
    assert "soft:context_only_line" not in caplog.text


def test_extract_cited_paths_ignores_prose_slash_pairs() -> None:
    """Slash-separated prose words must not be mistaken for repository file paths."""
    from webhook_agent.review.grounding import extract_cited_paths

    assert (
        extract_cited_paths(
            "When pytest-asyncio is uninstalled/unregistered, rpm/rpd free/paid or read_file/search_files differ."
        )
        == set()
    )
    assert extract_cited_paths(
        "Uninstalled/unregistered error in tests/unit/tools/test_search_tools.py and .github/policy.yml"
    ) == {"tests/unit/tools/test_search_tools.py", ".github/policy.yml"}


def test_verify_resolutions_accepts_test_removal_and_incremental_revert(tmp_path: Path) -> None:
    """Reverting code/tests added earlier in the same PR must resolve cleanly via incremental diff."""
    import json
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from webhook_agent.environment import LocalEnvironment, use_environment
    from webhook_agent.review.grounding import verify_resolutions
    from webhook_agent.review.metadata import serialize_review_metadata
    from webhook_agent.review.review_enforcer import _enforce_verdict

    removal_only_diff = (
        "--- a/tests/unit/test_sample.py\n"
        "+++ b/tests/unit/test_sample.py\n"
        "@@ -40,4 +40,0 @@\n"
        "-def test_removed_case():\n"
        "-    assert True\n"
    )
    res_test_removed = [
        {
            "category": "CRITICAL",
            "item_description": "Missing test coverage case failing in runner",
            "evidence": "Removed obsolete test in tests/unit/test_sample.py.",
            "status": "RESOLVED",
        }
    ]
    checked = verify_resolutions(res_test_removed, removal_only_diff, ["tests/unit/test_sample.py"])
    assert checked[0]["status"] == "RESOLVED"

    # End-to-end _enforce_verdict where net PR diff (main..head) lacks the reverted function,
    # while repo.compare(prior_sha, head_sha) shows it removed cleanly.
    net_file = MagicMock()
    net_file.filename = "tests/unit/tools/test_search_tools.py"
    net_file.patch = "@@ -1,0 +1,2 @@\n+def test_kept_case():\n+    assert True\n"

    inc_file = MagicMock()
    inc_file.filename = "tests/unit/tools/test_search_tools.py"
    inc_file.patch = "@@ -10,4 +10,0 @@\n-def test_reverted_bootstrap_case():\n-    assert True\n"

    prior_meta = serialize_review_metadata(
        {
            "version": 1,
            "type": "initial",
            "verdict": "REQUEST_CHANGES",
            "critical_issues": [
                {
                    "path": "tests/unit/tools/test_search_tools.py",
                    "line": 10,
                    "description": "Bootstrap test fails when uninstalled/unregistered",
                }
            ],
        }
    )
    prior_review = MagicMock()
    prior_review.user = SimpleNamespace(login="hannibal-hub-agents[bot]")
    prior_review.commit_id = "sha_prior_round_1"
    prior_review.state = "CHANGES_REQUESTED"
    prior_review.body = f"## Review\n{prior_meta}"

    mock_repo = MagicMock()
    mock_repo.compare.return_value = SimpleNamespace(files=[inc_file])

    mock_pr = MagicMock()
    mock_pr.number = 999
    mock_pr.head = SimpleNamespace(sha="sha_head_round_2", repo=mock_repo)
    mock_pr.base = SimpleNamespace(repo=mock_repo)
    mock_pr.get_files.return_value = [net_file]
    mock_pr.get_reviews.return_value = [prior_review]
    mock_pr.get_review_comments.return_value = []

    sync_payload = json.dumps(
        {
            "summary": "Reverted the bootstrap test causing uninstalled/unregistered runner failure.",
            "verdict": "APPROVE",
            "resolutions": [
                {
                    "item_description": "test_reverted_bootstrap_case fails when uninstalled/unregistered",
                    "status": "RESOLVED",
                    "evidence": "Removed `test_reverted_bootstrap_case` from tests/unit/tools/test_search_tools.py.",
                    "category": "CRITICAL",
                }
            ],
            "critical_issues": [],
            "minor_suggestions": [],
            "scorecard": [
                {"dimension": "Logic & Boundaries", "status": "PASS", "notes": "Clean"},
                {"dimension": "Concurrency & State", "status": "PASS", "notes": "Clean"},
                {"dimension": "Security & Secrets", "status": "PASS", "notes": "Clean"},
                {"dimension": "Contract Integrity", "status": "PASS", "notes": "Clean"},
                {"dimension": "Test Coverage & Regressions", "status": "PASS", "notes": "Clean"},
            ],
            "verified_invariants": [
                "tests/unit/tools/test_search_tools.py:1: `def test_kept_case():`"
            ],
        }
    )

    state = {
        "deterministic_contract_scorecard_item": {
            "dimension": "Contract Integrity",
            "status": "PASS",
            "notes": "PASS: Clean.",
        },
        "deterministic_test_scorecard_item": {
            "dimension": "Test Coverage & Regressions",
            "status": "PASS",
            "notes": "PASS: Clean.",
        },
    }
    with use_environment(LocalEnvironment(tmp_path)):
        rendered, verdict, _ = _enforce_verdict(
            sync_payload,
            "APPROVE",
            pr=mock_pr,
            state=state,
        )

    assert verdict == "APPROVE"
    assert '"status":"RESOLVED"' in rendered or "**[RESOLVED]**" in rendered
    mock_repo.compare.assert_called_once_with("sha_prior_round_1", "sha_head_round_2")


def test_evidence_quote_in_diff_matches_multiline_parenthesized_calls() -> None:
    """Single-line model quotes match multi-line wrapped calls and parenthesized conditions."""
    from webhook_agent.review.grounding.citations import (
        _compact_code_for_evidence,
        _evidence_quote_in_diff,
        _norm_diff_for_evidence,
    )

    diff = (
        "+        model_marked_unresolved = any(\n"
        '+            getattr(r, "status", None) == "UNRESOLVED" for r in resolutions_list\n'
        "+        )\n"
        "+        if (\n"
        "+            model_marked_unresolved\n"
        "+            and all_scorecard_pass\n"
        "+        ):\n"
    )
    norm_diff = _norm_diff_for_evidence(diff)
    compact_diff = _compact_code_for_evidence(norm_diff)
    assert _evidence_quote_in_diff(
        'model_marked_unresolved = any(getattr(r, "status", None) == "UNRESOLVED" for r in resolutions_list)',
        norm_diff,
        compact_diff,
    )
    assert _evidence_quote_in_diff(
        "if (model_marked_unresolved and all_scorecard_pass):",
        norm_diff,
        compact_diff,
    )


def test_verify_resolutions_accepts_unbackticked_code_snippet_and_line_range() -> None:
    """verify_resolutions preserves RESOLVED when evidence cites modified path, lines, and diff code tokens."""
    from webhook_agent.review.grounding import verify_resolutions

    diff = (
        "--- a/src/webhook_agent/core/tool_output_pruning.py\n"
        "+++ b/src/webhook_agent/core/tool_output_pruning.py\n"
        "@@ -70,3 +70,8 @@\n"
        '+    response = getattr(fr, "response", None)\n'
        "+    if response is None:\n"
        "+        continue\n"
        "@@ -101,3 +106,6 @@\n"
        "+    try:\n"
        "+        pass\n"
        "+    except Exception as exc:\n"
        "+        return 0\n"
    )
    res_items = [
        {
            "item_description": "Defensive attribute access and exception handling in pruning execution",
            "status": "RESOLVED",
            "evidence": (
                'src/webhook_agent/core/tool_output_pruning.py:70-74 (response = getattr(fr, "response", None)) '
                "and lines 106-112 (try...except Exception as exc:)"
            ),
            "category": "SUGGESTION",
        }
    ]
    checked = verify_resolutions(res_items, diff, ["src/webhook_agent/core/tool_output_pruning.py"])
    assert len(checked) == 1
    assert checked[0]["status"] == "RESOLVED"
