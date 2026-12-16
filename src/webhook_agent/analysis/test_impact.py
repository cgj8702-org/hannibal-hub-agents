"""Smart Test Impact Analyzer (TestImpactAnalyzer).

Statically analyzes modified symbols from PR diffs, locates corresponding unit
test files in tests/, scans AST test definitions to verify test coverage, and
generates clinical test stubs for uncovered functions.
"""

from __future__ import annotations

import ast
import contextlib
import logging
import re
import tempfile
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any

from webhook_agent.analysis.symbol_graph import (
    SignatureSpec,
    SymbolDefinitionVisitor,
)
from webhook_agent.review.schemas import ScorecardItem

if TYPE_CHECKING:
    from webhook_agent.analysis.tautology_scanner import TautologyReport

logger = logging.getLogger("webhook_agent.analysis.test_impact")


class TestCoverageStatus(StrEnum):
    """Coverage classification for a modified symbol."""

    __test__ = False

    COVERED = "COVERED"
    UNCOVERED = "UNCOVERED"
    TEST_MODIFIED = "TEST_MODIFIED"
    SKIPPED = "SKIPPED"


@dataclass(frozen=True)
class SymbolTestCoverage:
    """Coverage inspection details for an individual symbol."""

    symbol_name: str
    qualname: str
    source_file: str
    line_number: int
    status: TestCoverageStatus
    covering_tests: list[str] = field(default_factory=list)
    candidate_test_files: list[str] = field(default_factory=list)
    suggested_stub: str | None = None


@dataclass(frozen=True)
class TestImpactReport:
    """Clinical summary of test coverage across all modified symbols in a PR."""

    __test__ = False

    modified_source_files: list[str]
    modified_test_files: list[str]
    coverages: list[SymbolTestCoverage]
    tautology_report: TautologyReport | None = None

    @property
    def has_uncovered_symbols(self) -> bool:
        """Check if any modified symbol is missing test coverage."""
        return any(c.status == TestCoverageStatus.UNCOVERED for c in self.coverages)

    @property
    def covered_count(self) -> int:
        """Count of symbols verified as covered by unit tests."""
        return sum(1 for c in self.coverages if c.status == TestCoverageStatus.COVERED)

    @property
    def uncovered_count(self) -> int:
        """Count of symbols lacking unit tests."""
        return sum(1 for c in self.coverages if c.status == TestCoverageStatus.UNCOVERED)

    def to_markdown(self, **kwargs: Any) -> str:
        """Render clinical Markdown report suitable for pre-compiler prompt injection."""
        lines: list[str] = ["### 🧪 Deterministic Test Coverage & Regression Impact\n"]

        if self.tautology_report and self.tautology_report.findings:
            lines.append("#### 🚨 Tautological & Bogus Test Warnings")
            lines.append(self.tautology_report.to_markdown() + "\n")

        if self.modified_test_files:
            test_list = ", ".join(f"`{Path(f).name}`" for f in self.modified_test_files)
            lines.append(f"**PR Modified Tests**: {test_list}\n")

        if not self.coverages:
            lines.append(
                "No callable Python functions or methods detected in modified source files."
            )
            return "\n".join(lines)

        lines.append("| Symbol | Source File | Status | Covering Test Cases |")
        lines.append("| :--- | :--- | :--- | :--- |")

        for cov in self.coverages:
            loc = f"`{cov.source_file}:{cov.line_number}`"
            sym = f"`{cov.qualname}`"
            if cov.status == TestCoverageStatus.COVERED:
                status_badge = "✅ COVERED"
                tests_str = "<br>".join(f"`{t}`" for t in cov.covering_tests[:3])
                if len(cov.covering_tests) > 3:
                    tests_str += f"<br>*(+{len(cov.covering_tests) - 3} more)*"
            elif cov.status == TestCoverageStatus.TEST_MODIFIED:
                status_badge = "📝 TEST MODIFIED"
                tests_str = "Test suite modified in PR"
            elif cov.status == TestCoverageStatus.UNCOVERED:
                status_badge = "⚠️ UNCOVERED"
                candidates = (
                    ", ".join(f"`{Path(c).name}`" for c in cov.candidate_test_files[:2])
                    if cov.candidate_test_files
                    else "None found"
                )
                tests_str = f"Missing (candidates: {candidates})"
            else:
                status_badge = "⏭️ SKIPPED"
                tests_str = "Private/Dunder symbol"

            lines.append(f"| {sym} | {loc} | {status_badge} | {tests_str} |")

        uncovered = [c for c in self.coverages if c.status == TestCoverageStatus.UNCOVERED]
        if uncovered:
            lines.append("\n#### 📋 Recommended Unit Test Stubs")
            lines.append(
                "The following symbols lack test references. Consider adding unit tests before merge:\n"
            )
            for item in uncovered[:3]:
                if item.suggested_stub:
                    lines.append(f"**`{item.qualname}`** (`{item.source_file}`):")
                    lines.append("```python")
                    lines.append(item.suggested_stub.strip())
                    lines.append("```\n")

        return "\n".join(lines)


class TestVisitor(ast.NodeVisitor):
    """AST visitor to locate test functions and identify referenced symbols."""

    def __init__(self, test_file_rel: str) -> None:
        self.test_file_rel = test_file_rel
        self.test_functions: dict[str, set[str]] = {}
        self._current_test_name: str | None = None
        self._class_stack: list[str] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._class_stack.append(node.name)
        self.generic_visit(node)
        self._class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._process_func(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._process_func(node)

    def _process_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if node.name.startswith("test_") or (self._class_stack and "Test" in self._class_stack[-1]):
            prefix = f"{self._class_stack[-1]}." if self._class_stack else ""
            test_qual = f"{prefix}{node.name}"
            test_citation = f"{self.test_file_rel}::{test_qual}"
            prev_test = self._current_test_name
            self._current_test_name = test_citation
            self.test_functions[test_citation] = set()
            self.generic_visit(node)
            self._current_test_name = prev_test
        else:
            self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if self._current_test_name and isinstance(node.ctx, ast.Load):
            self.test_functions[self._current_test_name].add(node.id)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if self._current_test_name and isinstance(node.ctx, ast.Load):
            self.test_functions[self._current_test_name].add(node.attr)
        self.generic_visit(node)


def _camel_to_snake(name: str) -> str:
    """Convert CamelCase/PascalCase module stems to snake_case (e.g. RemoteMCP -> remote_mcp)."""
    s1 = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def _collect_decorator_starts(tree: ast.AST) -> dict[tuple[str, int], int]:
    """Map (func_name, def_lineno) to its earliest decorator line (or def_lineno)."""
    starts: dict[tuple[str, int], int] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            earliest = min(
                (getattr(dec, "lineno", node.lineno) for dec in node.decorator_list),
                default=node.lineno,
            )
            starts[(node.name, node.lineno)] = min(earliest, node.lineno)
    return starts


def _extract_direct_callee_names(func_node: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Collect symbol names referenced inside a function body without descending into nested defs."""
    referenced: set[str] = set()
    stack: list[ast.AST] = list(func_node.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        if isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Load):
            referenced.add(cur.id)
        elif isinstance(cur, ast.Attribute) and isinstance(cur.ctx, ast.Load):
            referenced.add(cur.attr)
        stack.extend(ast.iter_child_nodes(cur))
    return referenced


def _propagate_indirect_helper_coverage(
    tree: ast.AST,
    unique_sigs: list[SignatureSpec],
    all_covs: dict[str, SymbolTestCoverage],
) -> None:
    """Attribute nested closures and private intra-module helpers called by covered symbols."""
    if not unique_sigs:
        return

    callees_by_loc: dict[tuple[str, int], set[str]] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            callees_by_loc[(node.name, node.lineno)] = _extract_direct_callee_names(node)

    sigs_by_name: dict[str, list[SignatureSpec]] = {}
    for sig in unique_sigs:
        sigs_by_name.setdefault(sig.symbol_name, []).append(sig)

    callers_of: dict[str, list[SignatureSpec]] = {sig.qualname: [] for sig in unique_sigs}
    # Map enclosing parent -> nested symbol (e.g. control_lovense_toy -> <locals>._run_delayed)
    for child in unique_sigs:
        best_parent: SignatureSpec | None = None
        best_span = float("inf")
        child_end = child.end_line or child.line_number
        for parent in unique_sigs:
            if parent.qualname == child.qualname:
                continue
            parent_end = parent.end_line or parent.line_number
            if parent.line_number <= child.line_number and child_end <= parent_end:
                span = parent_end - parent.line_number
                if span < best_span:
                    best_span = span
                    best_parent = parent
        if best_parent is not None:
            callers_of[child.qualname].append(best_parent)

    for caller in unique_sigs:
        callee_names = callees_by_loc.get((caller.symbol_name, caller.line_number), set())
        for cname in callee_names:
            for target in sigs_by_name.get(cname, []):
                if target.qualname != caller.qualname and caller not in callers_of[target.qualname]:
                    callers_of[target.qualname].append(caller)

    changed = True
    while changed:
        changed = False
        for sig in unique_sigs:
            cov = all_covs.get(sig.qualname)
            if cov is None or cov.status != TestCoverageStatus.UNCOVERED:
                continue
            is_nested = ".<locals>." in sig.qualname
            is_private_helper = sig.symbol_name.startswith("_") and not (
                sig.symbol_name.startswith("__") and sig.symbol_name.endswith("__")
            )
            if not (is_nested or is_private_helper):
                continue

            for caller in callers_of.get(sig.qualname, []):
                caller_cov = all_covs.get(caller.qualname)
                if caller_cov is None:
                    continue
                if caller_cov.status == TestCoverageStatus.COVERED and caller_cov.covering_tests:
                    all_covs[sig.qualname] = replace(
                        cov,
                        status=TestCoverageStatus.COVERED,
                        covering_tests=[
                            f"{tc} (via {caller.symbol_name})"
                            for tc in caller_cov.covering_tests[:3]
                        ],
                        suggested_stub=None,
                    )
                    changed = True
                    break
                if caller_cov.status == TestCoverageStatus.TEST_MODIFIED:
                    all_covs[sig.qualname] = replace(
                        cov,
                        status=TestCoverageStatus.TEST_MODIFIED,
                        suggested_stub=None,
                    )
                    changed = True
                    break


class TestImpactAnalyzer:
    """Analyzes test coverage impact for symbols in modified files."""

    __test__ = False

    def __init__(self, repo_root: Path | str | None = None) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
        self._test_cache: dict[str, dict[str, set[str]]] = {}
        self._repo_test_files_cache: list[str] | None = None

    def analyze(
        self,
        changed_files: list[str],
        diff_text: str | None = None,
    ) -> TestImpactReport:
        """Analyze test coverage for modified callable symbols across changed files.

        When ``diff_text`` is provided, Python files whose hunks appear in the diff
        restrict symbol analysis strictly to functions, methods, and decorators whose
        line span overlaps changed non-comment, non-docstring lines. When a Python
        file's diff touches only comments or docstrings, no symbols are flagged.
        """
        from webhook_agent.analysis.diff_filter import (
            _strip_side_prefix,
            extract_python_changed_executable_lines,
        )

        modified_sources = [
            f
            for f in changed_files
            if f.endswith(".py")
            and not self._is_test_file(f)
            and not self._is_excluded_tooling_file(_strip_side_prefix(f))
        ]
        modified_tests = [f for f in changed_files if f.endswith(".py") and self._is_test_file(f)]
        exec_lines_by_file = (
            extract_python_changed_executable_lines(diff_text, repo_root=self.repo_root)
            if diff_text
            else {}
        )

        coverages: list[SymbolTestCoverage] = []

        for src_file in modified_sources:
            full_src_path = self.repo_root / src_file
            if not full_src_path.exists():
                continue

            norm_src = _strip_side_prefix(src_file)
            changed_exec_lines: set[int] | None = None
            if diff_text is not None and norm_src in exec_lines_by_file:
                changed_exec_lines = exec_lines_by_file[norm_src]
                if not changed_exec_lines:
                    continue

            try:
                content = full_src_path.read_text(encoding="utf-8")
                tree = ast.parse(content, filename=str(full_src_path))
            except Exception as parse_err:
                logger.debug("Could not parse source %s: %s", src_file, parse_err)
                continue

            visitor = SymbolDefinitionVisitor(file_path=src_file)
            visitor.visit(tree)

            decorator_starts = _collect_decorator_starts(tree)
            candidate_tests = self._find_candidate_test_files(src_file)

            seen_sig_ids: set[int] = set()
            unique_sigs: list[SignatureSpec] = []
            for _qual, sig in visitor.signatures.items():
                if id(sig) in seen_sig_ids:
                    continue
                seen_sig_ids.add(id(sig))
                unique_sigs.append(sig)

            all_covs: dict[str, SymbolTestCoverage] = {}
            target_qualnames: set[str] = set()
            for sig in unique_sigs:
                start_ln = decorator_starts.get((sig.symbol_name, sig.line_number), sig.line_number)
                end_ln = sig.end_line or sig.line_number
                if changed_exec_lines is None or any(
                    start_ln <= ln <= end_ln for ln in changed_exec_lines
                ):
                    target_qualnames.add(sig.qualname)

            if not target_qualnames:
                continue

            # Inspect all unique symbols once so tested callers can attribute nested/private helpers
            for sig in unique_sigs:
                all_covs[sig.qualname] = self._inspect_symbol_coverage(
                    sig=sig,
                    src_file=src_file,
                    candidate_test_files=candidate_tests,
                    modified_tests=modified_tests,
                )

            _propagate_indirect_helper_coverage(tree, unique_sigs, all_covs)

            for sig in unique_sigs:
                if sig.qualname in target_qualnames:
                    coverages.append(all_covs[sig.qualname])

        mod_symbols = {c.symbol_name for c in coverages}
        from webhook_agent.analysis.tautology_scanner import TautologyScanner

        tautology_scanner = TautologyScanner(repo_root=self.repo_root)
        tautology_report = tautology_scanner.scan(
            modified_tests,
            modified_symbols=mod_symbols,
        )

        return TestImpactReport(
            modified_source_files=modified_sources,
            modified_test_files=modified_tests,
            coverages=coverages,
            tautology_report=tautology_report,
        )

    def _is_excluded_tooling_file(self, file_path: str) -> bool:
        """Return True for non-production developer tooling paths (e.g. dev/)."""
        p = Path(file_path.lstrip("./"))
        return bool(p.parts) and p.parts[0] == "dev"

    def _is_test_file(self, file_path: str) -> bool:
        """Check whether a file path belongs to the test suite."""
        p = Path(file_path)
        return (
            any(part in ("test", "tests") for part in p.parts)
            or p.name.startswith("test_")
            or p.name.endswith("_test.py")
        )

    def _find_candidate_test_files(self, src_file: str) -> list[str]:
        """Find candidate test files corresponding to a source file by convention."""
        src_path = Path(src_file)
        stem = src_path.stem
        snake_stem = _camel_to_snake(stem)
        stem_variants = list(dict.fromkeys([stem, snake_stem, stem.lower()]))
        target_filenames = list(
            dict.fromkeys(name for s in stem_variants for name in (f"test_{s}.py", f"{s}_test.py"))
        )
        lower_targets = {name.lower() for name in target_filenames}
        candidates: list[str] = []

        def _add_if_exists(rel_candidate: Path) -> None:
            if (self.repo_root / rel_candidate).is_file():
                rel_str = str(rel_candidate)
                if rel_str not in candidates:
                    candidates.append(rel_str)

        rel_parts = list(src_path.parts)
        if rel_parts and rel_parts[0] in ("src", "lib"):
            rel_parts = rel_parts[1:]

        # 1. Check mirrored & root paths under both tests/ and test/ (singular & plural)
        stem_prefixes = [snake_stem]
        if snake_stem.endswith("s") and len(snake_stem) > 3:
            stem_prefixes.append(snake_stem[:-1])
        prefix_alt = "|".join(re.escape(p) for p in stem_prefixes)
        split_pattern = re.compile(rf"^test_(?:{prefix_alt})(?:_.*)?\.py$")
        mirrored_dirs: list[Path] = []

        for test_root_name in ("tests/unit", "tests", "test/unit", "test"):
            test_root = Path(test_root_name)
            if rel_parts and rel_parts[0] == "webhook_agent":
                sub_parts = rel_parts[1:]
                sub_dir = test_root.joinpath(*sub_parts[:-1])
                mirrored_dirs.append(sub_dir)
                for filename in target_filenames:
                    _add_if_exists(sub_dir / filename)
            pkg_dir = test_root.joinpath(*rel_parts[:-1])
            mirrored_dirs.append(pkg_dir)
            for filename in target_filenames:
                _add_if_exists(pkg_dir / filename)
                _add_if_exists(test_root / filename)

        # Include split test files (e.g. test_writeback_policy_rules.py, test_prompt_budget.py)
        # colocated in the mirrored test subpackage even when test_<stem>.py already matched.
        for candidate_dir in mirrored_dirs:
            full_dir = self.repo_root / candidate_dir
            if full_dir.is_dir():
                for child in sorted(full_dir.iterdir()):
                    if child.is_file() and split_pattern.match(child.name.lower()):
                        _add_if_exists(candidate_dir / child.name)

        # Also check colocated test files in the same directory as the source file
        for filename in target_filenames:
            _add_if_exists(src_path.parent / filename)

        # 2. Recursive case-insensitive search under tests/ and test/ if nothing matched directly
        if not candidates:
            skip_dirs = {".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache"}
            split_matches: list[str] = []

            for root_name in ("tests", "test"):
                search_root = self.repo_root / root_name
                if not search_root.is_dir():
                    continue
                for match in sorted(search_root.rglob("*.py")):
                    if any(part in skip_dirs for part in match.parts):
                        continue
                    try:
                        rel = str(match.relative_to(self.repo_root))
                    except ValueError:
                        continue
                    lower_name = match.name.lower()
                    if lower_name in lower_targets:
                        if rel not in candidates:
                            candidates.append(rel)
                    elif split_pattern.match(lower_name) and rel not in split_matches:
                        split_matches.append(rel)

            if not candidates and split_matches:
                candidates.extend(split_matches[:10])

        return candidates

    def _get_test_functions_for_file(self, test_rel_path: str) -> dict[str, set[str]]:
        """Extract and cache test citations and referenced symbols for a test file."""
        if test_rel_path in self._test_cache:
            return self._test_cache[test_rel_path]

        full_path = self.repo_root / test_rel_path
        if not full_path.exists():
            return {}

        try:
            content = full_path.read_text(encoding="utf-8")
            tree = ast.parse(content, filename=str(full_path))
            visitor = TestVisitor(test_file_rel=test_rel_path)
            visitor.visit(tree)
            self._test_cache[test_rel_path] = visitor.test_functions
            return visitor.test_functions
        except Exception as exc:
            logger.debug("Failed to inspect test file %s: %s", test_rel_path, exc)
            return {}

    def _discover_repo_test_files(self) -> list[str]:
        """Discover all Python test files in the repository, cached per analyzer."""
        if self._repo_test_files_cache is not None:
            return self._repo_test_files_cache

        skip_dirs = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".tox"})
        discovered: list[str] = []
        for path in sorted(self.repo_root.rglob("*.py")):
            if any(part in skip_dirs for part in path.parts):
                continue
            if path.name.startswith("test_") or path.name.endswith("_test.py"):
                discovered.append(path.relative_to(self.repo_root).as_posix())

        self._repo_test_files_cache = discovered
        return discovered

    def _inspect_symbol_coverage(
        self,
        sig: SignatureSpec,
        src_file: str,
        candidate_test_files: list[str],
        modified_tests: list[str],
    ) -> SymbolTestCoverage:
        """Inspect whether a symbol has test coverage in candidate or repository tests."""
        sym_name = sig.symbol_name

        # Skip private or dunder methods from coverage mandates
        if sym_name.startswith("__") and sym_name.endswith("__"):
            return SymbolTestCoverage(
                symbol_name=sym_name,
                qualname=sig.qualname,
                source_file=src_file,
                line_number=sig.line_number,
                status=TestCoverageStatus.SKIPPED,
            )

        covering_tests: list[str] = []

        # 1. Check candidate test files first
        for test_file in candidate_test_files:
            test_funcs = self._get_test_functions_for_file(test_file)
            for test_citation, symbols in test_funcs.items():
                if sym_name in symbols:
                    covering_tests.append(test_citation)

        # 2. Check any modified test files in the PR
        for mod_test in modified_tests:
            if mod_test not in candidate_test_files:
                test_funcs = self._get_test_functions_for_file(mod_test)
                for test_citation, symbols in test_funcs.items():
                    if sym_name in symbols and test_citation not in covering_tests:
                        covering_tests.append(test_citation)

        # 2.5. Fallback: scan remaining repository test files (e.g. tests in differently named files)
        if not covering_tests:
            checked = set(candidate_test_files) | set(modified_tests)
            for repo_test in self._discover_repo_test_files():
                if repo_test in checked:
                    continue
                test_funcs = self._get_test_functions_for_file(repo_test)
                for test_citation, symbols in test_funcs.items():
                    if sym_name in symbols and test_citation not in covering_tests:
                        covering_tests.append(test_citation)

        if covering_tests:
            return SymbolTestCoverage(
                symbol_name=sym_name,
                qualname=sig.qualname,
                source_file=src_file,
                line_number=sig.line_number,
                status=TestCoverageStatus.COVERED,
                covering_tests=covering_tests,
                candidate_test_files=candidate_test_files,
            )

        # 3. If test file itself was modified, check if it's considered covered
        for cand in candidate_test_files:
            if cand in modified_tests:
                return SymbolTestCoverage(
                    symbol_name=sym_name,
                    qualname=sig.qualname,
                    source_file=src_file,
                    line_number=sig.line_number,
                    status=TestCoverageStatus.TEST_MODIFIED,
                    candidate_test_files=candidate_test_files,
                )

        # 4. Symbol is uncovered -> Generate a clinical test stub
        stub = self._generate_test_stub(sig, src_file)
        return SymbolTestCoverage(
            symbol_name=sym_name,
            qualname=sig.qualname,
            source_file=src_file,
            line_number=sig.line_number,
            status=TestCoverageStatus.UNCOVERED,
            candidate_test_files=candidate_test_files,
            suggested_stub=stub,
        )

    def _generate_test_stub(self, sig: SignatureSpec, src_file: str) -> str:
        """Generate a pytest function stub tailored to the symbol signature."""
        sym_name = sig.symbol_name
        test_fn_name = f"test_{sym_name}_basic"

        # Determine import target
        src_path = Path(src_file)
        parts = list(src_path.parts)
        if parts and parts[0] in ("src", "lib"):
            parts = parts[1:]
        mod_dotted = ".".join(parts).removesuffix(".py")

        args_setup: list[str] = []
        call_args: list[str] = []

        params = sig.parameters
        if sig.is_method and sig.first_arg_is_self and params:
            params = params[1:]

        for p in params:
            if p.kind in ("VAR_POSITIONAL", "VAR_KEYWORD"):
                continue
            if not p.has_default:
                default_val = "MagicMock()"
                if p.annotation:
                    ann = p.annotation.lower()
                    if "str" in ann:
                        default_val = f'"{p.name}_sample"'
                    elif "int" in ann:
                        default_val = "1"
                    elif "bool" in ann:
                        default_val = "True"
                    elif "list" in ann:
                        default_val = "[]"
                    elif "dict" in ann:
                        default_val = "{}"
                args_setup.append(f"    mock_{p.name} = {default_val}")
                call_args.append(f"mock_{p.name}")

        setup_code = "\n".join(args_setup)

        args_str = ", ".join(call_args)
        if sig.is_method:
            class_name = sig.qualname.split(".")[0]
            call_code = f"instance.{sym_name}({args_str})"
            lines = [
                f"def {test_fn_name}():",
                f'    """Verify {sig.qualname} behavior."""',
                f"    from {mod_dotted} import {class_name}",
                f"    instance = {class_name}()",
            ]
            if setup_code:
                lines.append(setup_code)
            lines.extend(
                [
                    f"    result = {call_code}",
                    "    assert result is not None",
                ]
            )
        else:
            call_code = f"{sym_name}({args_str})"
            lines = [
                f"def {test_fn_name}():",
                f'    """Verify {sym_name} behavior."""',
                f"    from {mod_dotted} import {sym_name}",
            ]
            if setup_code:
                lines.append(setup_code)
            lines.extend(
                [
                    f"    result = {call_code}",
                    "    assert result is not None",
                ]
            )

        return "\n".join(lines)


def run_diff_coverage(
    diff_text: str,
    coverage_file: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> tuple[float | None, int]:
    """Calculate diff coverage percentage using diff-cover when coverage reports exist.

    Returns (coverage_pct, total_num_lines) if a coverage report is present and parsed,
    or (None, 0) if no coverage report exists on disk or calculation is skipped.
    """
    if not diff_text or not diff_text.strip():
        return None, 0

    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()

    cov_path: Path | None = None
    if coverage_file:
        p = Path(coverage_file)
        cov_path = p if p.is_absolute() else (root / p)
    else:
        candidates = [
            root / "coverage.xml",
            root / ".coverage.xml",
            root / "reports" / "coverage.xml",
            root / "tests" / "coverage.xml",
        ]
        for c in candidates:
            if c.is_file():
                cov_path = c
                break

    if not cov_path or not cov_path.is_file():
        return None, 0

    temp_patch_path: str | None = None
    try:
        from diff_cover.diff_cover_tool import (
            GitDiffFileTool,
            GitPathTool,
            generate_coverage_report,
        )

        GitPathTool._cwd = str(root)
        GitPathTool._root = str(root)

        with tempfile.NamedTemporaryFile(
            "w", suffix=".patch", delete=False, encoding="utf-8"
        ) as tf:
            tf.write(diff_text)
            temp_patch_path = tf.name

        diff_tool = GitDiffFileTool(temp_patch_path)
        pct, num_lines = generate_coverage_report(
            coverage_files=[str(cov_path)],
            compare_branch="",
            diff_tool=diff_tool,
            report_formats={},
            quiet=True,
        )
        return float(pct), int(num_lines)
    except Exception as exc:
        logger.debug("diff-cover execution encountered non-fatal error: %s", exc)
        return None, 0
    finally:
        if temp_patch_path is not None:
            with contextlib.suppress(Exception):
                Path(temp_patch_path).unlink(missing_ok=True)


def evaluate_test_coverage_integrity(
    report: TestImpactReport,
    diff_coverage_pct: float | None = None,
    is_pure_dep_pr: bool = False,
    is_docs_or_config_only: bool = False,
    scan_errors: list[str] | None = None,
    tautology_report: TautologyReport | None = None,
) -> ScorecardItem:
    """Evaluate Dimension 5 (Test Coverage & Regressions) deterministically.

    Principles (Grounded Review Architecture):
    - Real coverage verification via diff-cover when coverage reports exist.
    - Deterministic floor on tautological or fraudulent tests (FAIL on self-mocking/vacuous asserts).
    - Soft WARN when coverage data is absent or when modified symbols lack tests;
      NEVER a mechanical FAIL on missing test diffs.
    - PASS when coverage >= 80%, test files are modified, or no executable python source changed.
    - UNKNOWN on analyzer errors.
    """
    errors = list(scan_errors or [])
    if errors:
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="UNKNOWN",
            notes=f"Test coverage analyzer encountered non-fatal error: {'; '.join(errors)}",
        )

    # 0. Tautological / Fraudulent test detection (Scorecard Floor: FAIL)
    active_tautology_report = tautology_report or report.tautology_report
    if active_tautology_report and active_tautology_report.has_critical_tautologies:
        findings_str = "; ".join(
            f"{f.test_name}: {f.description}"
            for f in active_tautology_report.findings
            if f.severity == "CRITICAL"
        )
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="FAIL",
            notes=f"CRITICAL: Tautological test defect(s) detected: {findings_str}",
        )
    if active_tautology_report and active_tautology_report.findings:
        findings_str = "; ".join(
            f"{f.test_name}: {f.description}" for f in active_tautology_report.findings[:3]
        )
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="WARN",
            notes=f"Suspicious test pattern(s) identified: {findings_str}",
        )

    # 1. Non-code changes (lockfile updates, documentation, configuration only)
    if is_pure_dep_pr or is_docs_or_config_only or not report.modified_source_files:
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="PASS",
            notes="No executable production code modified; test suite additions not required.",
        )

    # 2. Diff coverage percentage available from coverage report (diff-cover)
    if diff_coverage_pct is not None:
        if diff_coverage_pct >= 80.0:
            return ScorecardItem(
                dimension="Test Coverage & Regressions",
                status="PASS",
                notes=f"Diff test coverage verified at {diff_coverage_pct:.1f}% via coverage report.",
            )
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="WARN",
            notes=f"Diff test coverage is {diff_coverage_pct:.1f}% (< 80%). Consider adding test cases for uncovered diff lines.",
        )

    # 3. Static AST Symbol Coverage Analysis (fallback when no coverage XML exists)
    if report.modified_test_files:
        cov_summary = (
            f"{report.covered_count} covered symbol(s)"
            if report.covered_count
            else "test suite modified"
        )
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="PASS",
            notes=f"Test suite updated with {len(report.modified_test_files)} test file(s); {cov_summary} verified.",
        )

    if report.has_uncovered_symbols:
        uncovered_names = [
            f"`{c.qualname}`" for c in report.coverages if c.status == TestCoverageStatus.UNCOVERED
        ][:3]
        if report.uncovered_count > 3:
            uncovered_names.append(f"...+{report.uncovered_count - 3} more")
        names_str = ", ".join(uncovered_names)
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="WARN",
            notes=f"Modified code contains {report.uncovered_count} symbol(s) ({names_str}) lacking direct test references.",
        )

    if not report.coverages:
        return ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="PASS",
            notes="Modified Python files contain no new or altered callable symbols requiring test coverage.",
        )

    return ScorecardItem(
        dimension="Test Coverage & Regressions",
        status="PASS",
        notes=f"All {report.covered_count} modified symbol(s) verified as covered in repository test suite.",
    )
