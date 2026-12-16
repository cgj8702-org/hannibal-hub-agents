"""Unit tests for Smart Test Impact Analyzer (TestImpactAnalyzer)."""

from __future__ import annotations

from pathlib import Path

import pytest

from webhook_agent.analysis.test_impact import (
    SymbolTestCoverage,
    TestCoverageStatus,
    TestImpactAnalyzer,
    TestImpactReport,
    evaluate_test_coverage_integrity,
    run_diff_coverage,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


class TestTestImpactAnalyzer:
    def test_covered_symbol_detection(self):
        analyzer = TestImpactAnalyzer()
        report = analyzer.analyze(["src/webhook_agent/state/reconciliation.py"])

        claim_cov = next(
            (c for c in report.coverages if c.symbol_name == "try_claim_reconciliation"),
            None,
        )
        assert claim_cov is not None
        assert claim_cov.status == TestCoverageStatus.COVERED
        assert len(claim_cov.covering_tests) > 0
        assert any("test_reconciliation.py" in t for t in claim_cov.covering_tests)

    def test_uncovered_symbol_detection_and_stub_generation(self, tmp_path: Path):
        src_dir = tmp_path / "src" / "sample_pkg"
        src_dir.mkdir(parents=True)
        src_file = src_dir / "calculator.py"
        src_file.write_text(
            "def calculate_total_tax(amount: int, state_code: str) -> int:\n"
            "    return amount * 2\n",
            encoding="utf-8",
        )

        tests_dir = tmp_path / "tests" / "unit" / "sample_pkg"
        tests_dir.mkdir(parents=True)
        test_file = tests_dir / "test_calculator.py"
        test_file.write_text(
            "def test_unrelated():\n    assert True\n",
            encoding="utf-8",
        )

        analyzer = TestImpactAnalyzer(repo_root=tmp_path)
        report = analyzer.analyze(["src/sample_pkg/calculator.py"])

        assert len(report.coverages) == 1
        cov = report.coverages[0]
        assert cov.symbol_name == "calculate_total_tax"
        assert cov.status == TestCoverageStatus.UNCOVERED
        assert cov.suggested_stub is not None
        assert "def test_calculate_total_tax_basic():" in cov.suggested_stub
        assert "mock_amount = 1" in cov.suggested_stub
        assert 'mock_state_code = "state_code_sample"' in cov.suggested_stub

    def test_class_method_stub_generation(self, tmp_path: Path):
        src_dir = tmp_path / "src" / "sample_pkg"
        src_dir.mkdir(parents=True)
        src_file = src_dir / "service.py"
        src_file.write_text(
            "class PaymentService:\n"
            "    def process_charge(self, token: str, is_active: bool = True) -> bool:\n"
            "        return True\n",
            encoding="utf-8",
        )

        analyzer = TestImpactAnalyzer(repo_root=tmp_path)
        report = analyzer.analyze(["src/sample_pkg/service.py"])

        cov = next((c for c in report.coverages if c.symbol_name == "process_charge"), None)
        assert cov is not None
        assert cov.status == TestCoverageStatus.UNCOVERED
        assert cov.suggested_stub is not None
        assert "instance = PaymentService()" in cov.suggested_stub
        assert "instance.process_charge(" in cov.suggested_stub

    def test_dunder_methods_skipped(self, tmp_path: Path):
        src_dir = tmp_path / "src" / "sample_pkg"
        src_dir.mkdir(parents=True)
        src_file = src_dir / "models.py"
        src_file.write_text(
            "class MyModel:\n"
            "    def __init__(self, val: int) -> None:\n"
            "        self.val = val\n"
            "    def __repr__(self) -> str:\n"
            "        return str(self.val)\n",
            encoding="utf-8",
        )

        analyzer = TestImpactAnalyzer(repo_root=tmp_path)
        report = analyzer.analyze(["src/sample_pkg/models.py"])

        init_cov = next((c for c in report.coverages if c.symbol_name == "__init__"), None)
        assert init_cov is not None
        assert init_cov.status == TestCoverageStatus.SKIPPED

    def test_test_modified_classification(self, tmp_path: Path):
        src_dir = tmp_path / "src" / "sample_pkg"
        src_dir.mkdir(parents=True)
        src_file = src_dir / "utils.py"
        src_file.write_text(
            "def helper_fn() -> int:\n    return 42\n",
            encoding="utf-8",
        )

        tests_dir = tmp_path / "tests" / "unit" / "sample_pkg"
        tests_dir.mkdir(parents=True)
        test_file = tests_dir / "test_utils.py"
        test_file.write_text("# will be updated in PR\n", encoding="utf-8")

        analyzer = TestImpactAnalyzer(repo_root=tmp_path)
        report = analyzer.analyze(
            [
                "src/sample_pkg/utils.py",
                "tests/unit/sample_pkg/test_utils.py",
            ]
        )

        assert "tests/unit/sample_pkg/test_utils.py" in report.modified_test_files
        cov = next((c for c in report.coverages if c.symbol_name == "helper_fn"), None)
        assert cov is not None
        assert cov.status == TestCoverageStatus.TEST_MODIFIED

    def test_report_to_markdown_formatting(self):
        report = TestImpactReport(
            modified_source_files=["src/sample.py"],
            modified_test_files=["tests/test_sample.py"],
            coverages=[],
        )
        md = report.to_markdown()
        assert "Deterministic Test Coverage & Regression Impact" in md
        assert "PR Modified Tests" in md
        assert "No callable Python functions" in md


def test_run_diff_coverage_missing_or_empty_inputs(tmp_path: Path):
    pct, lines = run_diff_coverage("", repo_root=tmp_path)
    assert pct is None
    assert lines == 0

    pct, lines = run_diff_coverage("--- a/foo.py\n+++ b/foo.py\n", repo_root=tmp_path)
    assert pct is None
    assert lines == 0


def test_run_diff_coverage_with_valid_cobertura_report(tmp_path: Path):
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    sample_file = src_dir / "calc.py"
    sample_file.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    cov_xml = tmp_path / "coverage.xml"
    cov_xml.write_text(
        '<?xml version="1.0" ?>\n'
        '<coverage version="7.0">\n'
        "  <packages>\n"
        '    <package name="src">\n'
        "      <classes>\n"
        '        <class name="calc.py" filename="src/calc.py" line-rate="1.0">\n'
        "          <lines>\n"
        '            <line number="1" hits="1"/>\n'
        '            <line number="2" hits="1"/>\n'
        "          </lines>\n"
        "        </class>\n"
        "      </classes>\n"
        "    </package>\n"
        "  </packages>\n"
        "</coverage>\n",
        encoding="utf-8",
    )

    patch_text = (
        "diff --git a/src/calc.py b/src/calc.py\n"
        "--- a/src/calc.py\n"
        "+++ b/src/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a\n"
        "+    return a + b\n"
    )

    pct, num_lines = run_diff_coverage(
        patch_text,
        coverage_file=cov_xml,
        repo_root=tmp_path,
    )
    assert pct is not None
    assert pct == 100.0
    assert num_lines == 1


def test_evaluate_test_coverage_integrity_non_code():
    report = TestImpactReport(
        modified_source_files=[],
        modified_test_files=[],
        coverages=[],
    )
    item = evaluate_test_coverage_integrity(report, is_docs_or_config_only=True)
    assert item.status == "PASS"
    assert "No executable production code modified" in item.notes

    item_dep = evaluate_test_coverage_integrity(report, is_pure_dep_pr=True)
    assert item_dep.status == "PASS"


def test_evaluate_test_coverage_integrity_diff_coverage():
    report = TestImpactReport(
        modified_source_files=["src/foo.py"],
        modified_test_files=[],
        coverages=[],
    )
    pass_item = evaluate_test_coverage_integrity(report, diff_coverage_pct=92.5)
    assert pass_item.status == "PASS"
    assert "92.5%" in pass_item.notes

    warn_item = evaluate_test_coverage_integrity(report, diff_coverage_pct=65.0)
    assert warn_item.status == "WARN"
    assert "65.0%" in warn_item.notes
    assert warn_item.status != "FAIL"


def test_evaluate_test_coverage_integrity_with_modified_test_files():
    report = TestImpactReport(
        modified_source_files=["src/foo.py"],
        modified_test_files=["tests/test_foo.py"],
        coverages=[],
    )
    item = evaluate_test_coverage_integrity(report)
    assert item.status == "PASS"
    assert "Test suite updated with 1 test file(s)" in item.notes


def test_evaluate_test_coverage_integrity_uncovered_symbols():
    cov = SymbolTestCoverage(
        symbol_name="untested_func",
        qualname="src.foo.untested_func",
        source_file="src/foo.py",
        line_number=10,
        status=TestCoverageStatus.UNCOVERED,
        suggested_stub="def test_untested_func(): pass",
    )
    report = TestImpactReport(
        modified_source_files=["src/foo.py"],
        modified_test_files=[],
        coverages=[cov],
    )
    item = evaluate_test_coverage_integrity(report)
    assert item.status == "WARN"
    assert "1 symbol(s)" in item.notes
    assert "untested_func" in item.notes
    # Crucial invariant: missing test coverage never yields a mechanical FAIL
    assert item.status != "FAIL"


def test_evaluate_test_coverage_integrity_scan_errors():
    report = TestImpactReport(
        modified_source_files=["src/foo.py"],
        modified_test_files=[],
        coverages=[],
    )
    item = evaluate_test_coverage_integrity(report, scan_errors=["AST parser error"])
    assert item.status == "UNKNOWN"
    assert "AST parser error" in item.notes
    assert item.status != "FAIL"


def test_evaluate_test_coverage_integrity_critical_tautology_returns_fail():
    from webhook_agent.analysis.tautology_scanner import TautologyFinding, TautologyReport

    tautology_report = TautologyReport(
        findings=[
            TautologyFinding(
                test_file="tests/test_foo.py",
                test_name="test_foo_boundary",
                line_number=42,
                finding_type="SELF_MOCKING",
                description="Test mocks method under test",
                severity="CRITICAL",
            )
        ],
        scanned_test_files=["tests/test_foo.py"],
        scanned_test_count=1,
    )
    report = TestImpactReport(
        modified_source_files=["src/foo.py"],
        modified_test_files=["tests/test_foo.py"],
        coverages=[],
        tautology_report=tautology_report,
    )
    item = evaluate_test_coverage_integrity(report)
    assert item.status == "FAIL"
    assert "CRITICAL: Tautological test defect(s) detected" in item.notes
    assert "SELF_MOCKING" in report.to_markdown()


def test_analyze_with_diff_ignores_untouched_symbols_and_comment_only_edits(
    tmp_path: Path,
) -> None:
    """When diff_text touches only comments or one function, untouched symbols are skipped."""
    (tmp_path / "mod.py").write_text(
        "# Header comment changed\n"
        "# Second comment changed\n"
        "def untouched_one():\n"
        "    return 1\n"
        "\n"
        "def edited_func(x: int) -> int:\n"
        "    return x * 2\n",
        encoding="utf-8",
    )

    comment_only_diff = (
        "diff --git a/mod.py b/mod.py\n"
        "--- a/mod.py\n"
        "+++ b/mod.py\n"
        "@@ -1,3 +1,3 @@\n"
        "-# Old header\n"
        "+# Header comment changed\n"
        "-# Old second\n"
        "+# Second comment changed\n"
        " def untouched_one():\n"
    )

    analyzer = TestImpactAnalyzer(repo_root=tmp_path)
    comment_report = analyzer.analyze(["mod.py"], diff_text=comment_only_diff)
    assert comment_report.coverages == []
    assert evaluate_test_coverage_integrity(comment_report).status == "PASS"

    func_diff = (
        "diff --git a/mod.py b/mod.py\n"
        "--- a/mod.py\n"
        "+++ b/mod.py\n"
        "@@ -6,2 +6,2 @@\n"
        " def edited_func(x: int) -> int:\n"
        "-    return x\n"
        "+    return x * 2\n"
    )
    func_report = analyzer.analyze(["mod.py"], diff_text=func_diff)
    assert [c.symbol_name for c in func_report.coverages] == ["edited_func"]
    assert func_report.coverages[0].status == TestCoverageStatus.UNCOVERED


def test_analyze_finds_singular_test_dir_camelcase_module_and_indirect_helpers(
    tmp_path: Path,
) -> None:
    """TestImpactAnalyzer discovers test/test_<snake>.py and covers called/nested helpers."""
    (tmp_path / "RemoteMCP.py").write_text(
        "def _clamp_delay(val: int) -> int:\n"
        "    return max(0, min(val, 60))\n"
        "\n"
        "def _cancel_pending() -> None:\n"
        "    pass\n"
        "\n"
        "def control_lovense_toy(delay: int = 0) -> None:\n"
        "    def _run_delayed() -> int:\n"
        "        return _clamp_delay(delay)\n"
        "    _run_delayed()\n",
        encoding="utf-8",
    )

    test_dir = tmp_path / "test"
    test_dir.mkdir()
    (test_dir / "test_remote_mcp.py").write_text(
        "import RemoteMCP as R\n"
        "\n"
        "def test_delay_is_clamped():\n"
        "    assert R._clamp_delay(999) == 60\n"
        "\n"
        "def test_max_pending_enforced():\n"
        "    R._cancel_pending()\n"
        "\n"
        "def test_delay_schedules_then_fires_without_blocking():\n"
        "    R.control_lovense_toy(delay=30)\n",
        encoding="utf-8",
    )

    diff_text = (
        "diff --git a/RemoteMCP.py b/RemoteMCP.py\n"
        "--- a/RemoteMCP.py\n"
        "+++ b/RemoteMCP.py\n"
        "@@ -1,10 +1,10 @@\n"
        " def _clamp_delay(val: int) -> int:\n"
        "-    return val\n"
        "+    return max(0, min(val, 60))\n"
        " \n"
        " def _cancel_pending() -> None:\n"
        "-    return None\n"
        "+    pass\n"
        " \n"
        " def control_lovense_toy(delay: int = 0) -> None:\n"
        "     def _run_delayed() -> int:\n"
        "-        return delay\n"
        "+        return _clamp_delay(delay)\n"
        "     _run_delayed()\n"
    )

    analyzer = TestImpactAnalyzer(repo_root=tmp_path)
    report = analyzer.analyze(["RemoteMCP.py"], diff_text=diff_text)

    by_sym = {c.symbol_name: c for c in report.coverages}
    assert set(by_sym) == {"_clamp_delay", "_cancel_pending", "control_lovense_toy", "_run_delayed"}
    assert by_sym["_clamp_delay"].status == TestCoverageStatus.COVERED
    assert "test/test_remote_mcp.py::test_delay_is_clamped" in by_sym["_clamp_delay"].covering_tests
    assert by_sym["_cancel_pending"].status == TestCoverageStatus.COVERED
    assert by_sym["control_lovense_toy"].status == TestCoverageStatus.COVERED
    assert by_sym["_run_delayed"].status == TestCoverageStatus.COVERED
    assert evaluate_test_coverage_integrity(report).status == "PASS"


def test_analyze_test_impact_excludes_dev_tooling_files(tmp_path: Path) -> None:
    """Files under top-level dev/ are excluded from test-coverage enforcement."""
    from webhook_agent.analysis.test_impact import (
        TestImpactAnalyzer,
        evaluate_test_coverage_integrity,
    )

    dev_dir = tmp_path / "dev"
    dev_dir.mkdir()
    (dev_dir / "helper.py").write_text("def run_helper():\n    return 1\n", encoding="utf-8")

    analyzer = TestImpactAnalyzer(repo_root=tmp_path)
    report = analyzer.analyze(["dev/helper.py"])
    assert report.modified_source_files == []

    scorecard_item = evaluate_test_coverage_integrity(report)
    assert scorecard_item.status == "PASS"


def test_find_candidate_test_files_includes_split_tests_alongside_direct_match(
    tmp_path: Path,
) -> None:
    """Split test files (e.g. test_prompts.py + test_prompt_budget.py) are all discovered."""
    from webhook_agent.analysis.test_impact import (
        TestImpactAnalyzer,
        evaluate_test_coverage_integrity,
    )

    src_dir = tmp_path / "src" / "webhook_agent" / "core"
    src_dir.mkdir(parents=True)
    src_file = src_dir / "prompts.py"
    src_file.write_text("def check_budget():\n    return True\n", encoding="utf-8")

    test_dir = tmp_path / "tests" / "unit" / "core"
    test_dir.mkdir(parents=True)
    (test_dir / "test_prompts.py").write_text("def test_other():\n    pass\n", encoding="utf-8")
    (test_dir / "test_prompt_budget.py").write_text(
        "def test_budget():\n    assert check_budget()\n", encoding="utf-8"
    )

    analyzer = TestImpactAnalyzer(repo_root=tmp_path)
    candidates = analyzer._find_candidate_test_files("src/webhook_agent/core/prompts.py")
    assert "tests/unit/core/test_prompts.py" in candidates
    assert "tests/unit/core/test_prompt_budget.py" in candidates
    report = analyzer.analyze(["src/webhook_agent/core/prompts.py"])
    assert evaluate_test_coverage_integrity(report).status == "PASS"


def test_run_diff_coverage_succeeds_outside_git_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_diff_coverage must not invoke git_root discovery when given an un-gitted zipball dir."""
    from diff_cover.diff_cover_tool import GitPathTool

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("fatal: not a git repository")

    monkeypatch.setattr(GitPathTool, "set_cwd", classmethod(_boom))

    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True)
    (src_dir / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    cov_xml = tmp_path / "coverage.xml"
    cov_xml.write_text(
        '<?xml version="1.0" ?>\n'
        '<coverage version="7.0"><packages><package name="src"><classes>'
        '<class name="calc.py" filename="src/calc.py" line-rate="1.0"><lines>'
        '<line number="1" hits="1"/><line number="2" hits="1"/>'
        "</lines></class></classes></package></packages></coverage>\n",
        encoding="utf-8",
    )
    patch_text = (
        "diff --git a/src/calc.py b/src/calc.py\n"
        "--- a/src/calc.py\n"
        "+++ b/src/calc.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a, b):\n"
        "-    return a\n"
        "+    return a + b\n"
    )
    pct, num_lines = run_diff_coverage(patch_text, coverage_file=cov_xml, repo_root=tmp_path)
    assert pct == 100.0
    assert num_lines == 1


def test_repo_wide_test_scan_finds_unmodified_non_matching_test_file(tmp_path: Path) -> None:
    """Symbols tested in differently named, unmodified repo test files are marked COVERED."""
    src_dir = tmp_path / "src" / "pkg"
    src_dir.mkdir(parents=True)
    src_file = src_dir / "fast_path.py"
    src_file.write_text("def classify_fast(x: int) -> bool:\n    return x > 0\n", encoding="utf-8")

    tests_dir = tmp_path / "tests" / "unit"
    tests_dir.mkdir(parents=True)
    unrelated_test = tests_dir / "test_decisions_scorecard.py"
    unrelated_test.write_text(
        "from pkg.fast_path import classify_fast\n\n"
        "def test_classify_fast_ok() -> None:\n"
        "    assert classify_fast(1) is True\n",
        encoding="utf-8",
    )

    diff = (
        "diff --git a/src/pkg/fast_path.py b/src/pkg/fast_path.py\n"
        "--- a/src/pkg/fast_path.py\n"
        "+++ b/src/pkg/fast_path.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def classify_fast(x: int) -> bool:\n"
        "-    return x > 0\n"
        "+    return x >= 1\n"
    )

    analyzer = TestImpactAnalyzer(repo_root=tmp_path)
    report = analyzer.analyze(["src/pkg/fast_path.py"], diff_text=diff)
    assert not report.has_uncovered_symbols
    assert report.covered_count == 1
    assert any(
        "tests/unit/test_decisions_scorecard.py::test_classify_fast_ok" in c.covering_tests
        for c in report.coverages
    )
