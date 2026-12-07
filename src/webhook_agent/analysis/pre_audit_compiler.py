"""Pre-audit compiler: concurrent multi-perspective static analysis and dossier assembly.

Orchestrates AST integrity, cross-file symbol impacts, test coverage, and security scanners
concurrently across worker threads, compiling a comprehensive Pre-Audit Dossier.
"""

from __future__ import annotations

import concurrent.futures
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from webhook_agent.analysis.architecture_scanner import (
    ArchitecturalBoundaryScanner,
    evaluate_architecture_contract,
)
from webhook_agent.analysis.ast_scanner import verify_python_ast
from webhook_agent.analysis.concurrency_scanner import (
    ConcurrencyAnalysisReport,
    ConcurrencyScanner,
    evaluate_concurrency_integrity,
)
from webhook_agent.analysis.dependency_tree import (
    build_dependency_grounding_context as build_dependency_grounding_context,
)
from webhook_agent.analysis.diff_filter import (
    extract_enclosing_ast_blocks,
    format_enclosing_scopes_markdown,
)
from webhook_agent.analysis.loop_scanner import (
    LoopTerminationReport,
    LoopTerminationScanner,
    evaluate_loop_termination,
)
from webhook_agent.analysis.security_scanner import (
    SecurityAnalysisReport,
    SecurityScanner,
    evaluate_security_integrity,
)
from webhook_agent.analysis.symbol_graph import (
    SymbolImpactAnalyzer,
    SymbolImpactReport,
    evaluate_contract_integrity,
)
from webhook_agent.analysis.test_impact import (
    TestImpactAnalyzer,
    TestImpactReport,
    evaluate_test_coverage_integrity,
    run_diff_coverage,
)
from webhook_agent.models.rate_limiter import _resolve_tier
from webhook_agent.review.schemas import ScorecardItem

logger = logging.getLogger("webhook_agent.analysis.pre_audit_compiler")


def get_active_environment() -> Any:
    """Resolve active environment from runtime context if available."""
    import sys

    env_mod = sys.modules.get("webhook_agent.environment.context")
    if env_mod and hasattr(env_mod, "get_active_environment"):
        return env_mod.get_active_environment()
    return None


@dataclass
class PreAuditDossier:
    """Consolidated results of all concurrent pre-audit analysis passes."""

    dossier_markdown: str
    contract_scorecard: ScorecardItem
    test_scorecard: ScorecardItem
    security_scorecard: ScorecardItem
    concurrency_scorecard: ScorecardItem
    logic_scorecard: ScorecardItem = field(
        default_factory=lambda: ScorecardItem(
            dimension="Logic & Boundaries",
            status="PASS",
            notes="Deterministic audit confirmed 0 unbounded loops or non-advancing iteration patterns.",
        )
    )
    ast_verified: bool = False
    full_files_included: int = 0


def _collect_full_file_blocks(
    py_files: list[str],
    repo_root_path: Path,
    tier: str,
) -> tuple[list[str], int]:
    """Collect bounded full-file markdown blocks for modified Python files."""
    is_paid = tier == "paid"
    max_files = 10 if is_paid else 5
    max_lines = 400 if is_paid else 300
    max_total_bytes = None if is_paid else 48_000

    candidates: list[tuple[int, str, str]] = []
    scan_paths = py_files[:10] if is_paid else py_files
    for mf in scan_paths:
        file_disk_path = repo_root_path / mf
        if not file_disk_path.exists() or not file_disk_path.is_file():
            continue
        try:
            content = file_disk_path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:
            logger.debug("Failed reading file %s for dossier inclusion: %s", mf, exc)
            continue
        if len(content.splitlines()) <= max_lines:
            candidates.append((len(content.encode("utf-8")), mf, content))

    if not is_paid:
        candidates.sort(key=lambda item: (item[0], item[1]))

    file_blocks: list[str] = []
    total_bytes = 0
    for byte_len, mf, content in candidates:
        if len(file_blocks) >= max_files:
            break
        if max_total_bytes is not None and total_bytes + byte_len > max_total_bytes:
            continue
        file_blocks.append(f"#### `{mf}`\n```python\n{content}\n```")
        total_bytes += byte_len

    return file_blocks, len(file_blocks)


def _format_dimension_status(dim_label: str, status: str, notes: str, enforce_msg: str) -> str:
    """Format static pre-audit status without priming the reviewer to blindly copy PASS."""
    if status == "PASS":
        return f"**{dim_label} (Static)**: 0 pattern hits ({notes}). Verify behavior & edge cases with tools."
    return f"**{dim_label} Evaluated Status**: `{status}`\n**Notes**: {notes}\n\n{enforce_msg}"


def compile_pre_audit_dossier(
    changed_files: list[str],
    pr_diff_text: str,
    event_data: dict[str, Any],
    repo_root: Path | str | None = None,
) -> PreAuditDossier:
    """Concurrently execute static audit pipelines and compile a multi-perspective dossier.

    Runs symbol dependency graphs, test coverage calculation, security scans, and AST integrity
    in parallel across thread workers, formatting results into high-signal markdown blocks.
    """
    tier = _resolve_tier()
    repo_root_path: Path | None = None
    if repo_root is not None:
        repo_root_path = Path(repo_root)
    elif event_data.get("repo_root"):
        repo_root_path = Path(event_data["repo_root"])
    elif event_data.get("workspace_path"):
        repo_root_path = Path(event_data["workspace_path"])
    else:
        active_env = get_active_environment()
        if active_env is not None and getattr(active_env, "root", None):
            repo_root_path = Path(active_env.root)
    repo_full_name = (event_data.get("repository") or {}).get("full_name", "")
    raw = event_data.get("raw_payload") or {}
    base_sha = str(
        (raw.get("pull_request") or {}).get("base", {}).get("sha")
        or event_data.get("base_sha")
        or raw.get("base_sha")
        or ""
    )
    gh_client = event_data.get("gh_client")

    if not base_sha and gh_client and repo_full_name:
        pr_num = (
            event_data.get("pr_number")
            or raw.get("number")
            or (raw.get("issue") or {}).get("number")
        )
        if pr_num:
            try:
                pr_item = gh_client.get_repo(repo_full_name).get_pull(int(pr_num))
                base_sha = str(getattr(getattr(pr_item, "base", None), "sha", "") or "")
                if base_sha:
                    event_data["base_sha"] = base_sha
                    raw["base_sha"] = base_sha
            except Exception as pull_err:
                logger.debug("Failed to resolve fallback base_sha from pull request: %s", pull_err)

    baseline_loader = None
    if gh_client and repo_full_name and base_sha:

        def _gh_baseline_loader(file_path: str) -> str | None:
            try:
                repo_obj = gh_client.get_repo(repo_full_name)
                content_file = repo_obj.get_contents(file_path, ref=base_sha)
                if hasattr(content_file, "decoded_content"):
                    return content_file.decoded_content.decode("utf-8", errors="replace")
                return None
            except Exception:
                return None

        baseline_loader = _gh_baseline_loader
    elif repo_root_path and (repo_root_path / ".git").is_dir() and base_sha:
        import shutil
        import subprocess

        git_bin = shutil.which("git") or "/usr/bin/git"

        def _git_baseline_loader(file_path: str) -> str | None:
            try:
                res = subprocess.run(  # noqa: S603
                    [git_bin, "-C", str(repo_root_path), "show", f"{base_sha}:{file_path}"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                return res.stdout if res.returncode == 0 else None
            except Exception as git_err:
                logger.debug("Local git baseline loader failed for %s: %s", file_path, git_err)
                return None

        baseline_loader = _git_baseline_loader

    py_files = [f for f in changed_files if f.endswith(".py")]
    ast_limit = 50 if tier == "paid" else 5
    py_files_to_ast = py_files[:ast_limit]

    # Task workers for concurrent execution
    def _run_ast_scan() -> list[str]:
        items: list[str] = []
        try:
            for pf in py_files_to_ast:
                res = verify_python_ast(
                    file_path=pf,
                    diff_text=pr_diff_text,
                    repo_root=repo_root_path,
                )
                if not res.startswith("Error: No code snippet provided and file"):
                    items.append(res)
        except Exception as e:
            logger.warning("AST scan encountered error: %s", e)
        return items

    def _run_symbol_analysis() -> tuple[list[SymbolImpactReport] | None, ScorecardItem | None]:
        sym_reports: list[SymbolImpactReport] | None = None
        sym_item: ScorecardItem | None = None
        if repo_root_path is not None:
            try:
                sym_analyzer = SymbolImpactAnalyzer(repo_root=repo_root_path)
                sym_reports = sym_analyzer.analyze_modified_files(
                    changed_files,
                    baseline_loader=baseline_loader,
                )
                sym_item = evaluate_contract_integrity(
                    sym_reports, parse_errors=sym_analyzer.parse_errors
                )
            except Exception as e:
                logger.warning("Symbol graph analysis encountered error: %s", e)
                sym_item = ScorecardItem(
                    dimension="Contract Integrity",
                    status="UNKNOWN",
                    notes=f"Symbol graph analysis skipped: {e}",
                )

        # Architectural boundary scan
        try:
            arch_scanner = ArchitecturalBoundaryScanner(repo_root=repo_root_path)
            arch_report = arch_scanner.scan(
                diff_text=pr_diff_text,
                changed_files=changed_files,
                repo_root=repo_root_path,
            )
            arch_item = evaluate_architecture_contract(arch_report)
            if arch_item.status == "FAIL" or (
                sym_item is not None and sym_item.status != "FAIL" and arch_item.status == "WARN"
            ):
                sym_item = arch_item
        except Exception as e:
            logger.warning("Architectural boundary scan encountered error: %s", e)

        return sym_reports, sym_item

    def _run_loop_scan() -> tuple[LoopTerminationReport | None, ScorecardItem]:
        try:
            scanner = LoopTerminationScanner(repo_root=repo_root_path)
            report = scanner.scan(
                diff_text=pr_diff_text,
                changed_files=changed_files,
                repo_root=repo_root_path,
            )
            item = evaluate_loop_termination(report)
            return report, item
        except Exception as e:
            logger.warning("Loop termination scanner encountered error: %s", e)
            item = ScorecardItem(
                dimension="Logic & Boundaries",
                status="UNKNOWN",
                notes=f"Loop termination scan skipped: {e}",
            )
            return None, item

    def _run_test_pipeline() -> tuple[TestImpactReport | None, float | None, ScorecardItem | None]:
        if repo_root_path is None:
            return None, None, None
        try:
            from webhook_agent.analysis.diff_filter import classify_diff_changes

            diff_class = classify_diff_changes(
                changed_files,
                pr_diff_text,
                repo_root=repo_root_path,
            )
            test_analyzer = TestImpactAnalyzer(repo_root=repo_root_path)
            report = test_analyzer.analyze(changed_files, diff_text=pr_diff_text or None)
            diff_pct, _ = run_diff_coverage(diff_text=pr_diff_text, repo_root=repo_root_path)
            item = evaluate_test_coverage_integrity(
                report,
                diff_coverage_pct=diff_pct,
                is_docs_or_config_only=diff_class.is_non_functional_only,
            )
            return report, diff_pct, item
        except Exception as e:
            logger.warning("Test coverage analysis encountered error: %s", e)
            item = ScorecardItem(
                dimension="Test Coverage & Regressions",
                status="UNKNOWN",
                notes=f"Test impact analysis skipped: {e}",
            )
            return None, None, item

    def _run_security_scan() -> tuple[SecurityAnalysisReport | None, ScorecardItem | None]:
        try:
            scanner = SecurityScanner(repo_root=repo_root_path)
            report = scanner.scan(
                diff_text=pr_diff_text,
                changed_files=changed_files,
                repo_root=repo_root_path,
            )
            item = evaluate_security_integrity(report)
            return report, item
        except Exception as e:
            logger.warning("Security scanner encountered error: %s", e)
            item = ScorecardItem(
                dimension="Security & Secrets",
                status="UNKNOWN",
                notes=f"Security scan skipped: {e}",
            )
            return None, item

    def _run_concurrency_scan() -> tuple[ConcurrencyAnalysisReport | None, ScorecardItem]:
        try:
            scanner = ConcurrencyScanner(repo_root=repo_root_path)
            report = scanner.scan(
                diff_text=pr_diff_text,
                changed_files=changed_files,
                repo_root=repo_root_path,
            )
            item = evaluate_concurrency_integrity(report, has_python_files=bool(py_files))
            return report, item
        except Exception as e:
            logger.warning("Concurrency scanner encountered error: %s", e)
            item = ScorecardItem(
                dimension="Concurrency & State",
                status="UNKNOWN",
                notes=f"Concurrency scan skipped: {e}",
            )
            return None, item

    # Execute all 6 static pipelines concurrently, propagating per-thread ContextVar state
    import contextvars

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
        f_ast = executor.submit(contextvars.copy_context().run, _run_ast_scan)
        f_sym = executor.submit(contextvars.copy_context().run, _run_symbol_analysis)
        f_test = executor.submit(contextvars.copy_context().run, _run_test_pipeline)
        f_sec = executor.submit(contextvars.copy_context().run, _run_security_scan)
        f_conc = executor.submit(contextvars.copy_context().run, _run_concurrency_scan)
        f_loop = executor.submit(contextvars.copy_context().run, _run_loop_scan)

        ast_items = f_ast.result()
        sym_reports, contract_item = f_sym.result()
        test_report, diff_pct, test_item = f_test.result()
        sec_report, sec_item = f_sec.result()
        conc_report, conc_item = f_conc.result()
        loop_report, loop_item = f_loop.result()

    dossier_sections: list[str] = []

    # 1. AST Structural Findings
    if ast_items:
        ast_text = "\n\n".join(ast_items)
        dossier_sections.append(
            f"### 🔍 Deterministic Pre-Audit Compiler Findings\n"
            f"The deterministic AST integrity engine pre-audited modified Python files ({len(ast_items)} file(s)):\n\n"
            f"{ast_text}\n\n"
            f"Use these findings to focus your audit on structural defects, risk areas, and verified AST nodes."
        )

    # 2. Surgical Enclosing AST Scope Context & Bounded Full-File Context (All Tiers)
    full_files_count = 0
    if repo_root_path is not None:
        enclosing_blocks = extract_enclosing_ast_blocks(pr_diff_text, repo_root=repo_root_path)
        if enclosing_blocks:
            dossier_sections.append(format_enclosing_scopes_markdown(enclosing_blocks))

        file_blocks, full_files_count = _collect_full_file_blocks(py_files, repo_root_path, tier)
        if file_blocks:
            if tier == "paid":
                header = "### 📂 Full Source File Context (Paid Tier High-Capacity Mode)"
                intro = "The complete contents of small modified files are provided below for end-to-end structural verification:"
            else:
                header = "### 📂 Full Source File Context (Compact Workspace Mode)"
                intro = "The complete contents of compact modified files are provided below alongside the diff (use `read_file` for any larger or omitted files):"
            dossier_sections.append(f"{header}\n{intro}\n\n" + "\n\n".join(file_blocks))

    # 3. Cross-File Symbol Contract Analysis
    if contract_item is not None:
        impact_blocks = [
            r.to_markdown()
            for r in (sym_reports or [])
            if r.broken_call_sites or (r.sig_diff and r.sig_diff.is_breaking)
        ]
        if impact_blocks or contract_item.status in ("FAIL", "WARN", "ERROR"):
            impact_text = (
                "\n\n".join(impact_blocks) if impact_blocks else "No broken call sites detected."
            )
            status_block = _format_dimension_status(
                "Dimension 4 (Contract Integrity)",
                contract_item.status,
                contract_item.notes,
                "Verify whether external callers are broken and enforce Dimension 4 (Contract Integrity).",
            )
            dossier_sections.append(
                f"### 🕸️ Cross-File Contract & Symbol Impact Analysis\n"
                f"The static symbol dependency engine detected contract alterations and cross-file callers:\n\n"
                f"{status_block}\n\n"
                f"{impact_text}"
            )
    else:
        contract_item = ScorecardItem(
            dimension="Contract Integrity",
            status="UNKNOWN",
            notes="Symbol graph analysis skipped (no active workspace).",
        )

    # 4. Test Coverage & Impact
    if test_item is not None:
        if test_report and (
            test_report.coverages or diff_pct is not None or test_item.status != "PASS"
        ):
            test_md = test_report.to_markdown()
            cov_note = (
                f"\n**Diff Test Coverage**: `{diff_pct:.1f}%`\n" if diff_pct is not None else ""
            )
            test_status_block = _format_dimension_status(
                "Dimension 5 (Test Coverage & Regressions)",
                test_item.status,
                test_item.notes,
                "Verify test quality, edge assertions, and regressions directly with `read_file`.",
            )
            dossier_sections.append(f"{test_md}{cov_note}\n{test_status_block}")
    else:
        test_item = ScorecardItem(
            dimension="Test Coverage & Regressions",
            status="UNKNOWN",
            notes="Test impact analysis skipped (no active workspace).",
        )

    # 5. Security & Secrets Findings
    if sec_item is not None:
        if sec_report is not None and (
            sec_report.active_findings() or sec_item.status in ("FAIL", "WARN")
        ):
            sec_status_block = _format_dimension_status(
                "Dimension 3 (Security & Secrets)",
                sec_item.status,
                sec_item.notes,
                "Enforce Dimension 3 (Security & Secrets) in the review scorecard. Proven defects mechanically prevent approval.",
            )
            dossier_sections.append(
                f"### 🛡️ Deterministic Security Pre-Audit Findings\n"
                f"{sec_report.to_markdown()}\n\n"
                f"{sec_status_block}"
            )
    else:
        sec_item = ScorecardItem(
            dimension="Security & Secrets",
            status="PASS",
            notes="No static security scanner findings.",
        )

    # 6. Concurrency & State Findings
    if conc_item is not None:
        if conc_report is not None and (
            conc_report.findings or conc_item.status in ("FAIL", "WARN")
        ):
            conc_status_block = _format_dimension_status(
                "Dimension 2 (Concurrency & State)",
                conc_item.status,
                conc_item.notes,
                "Enforce Dimension 2 (Concurrency & State) in the review scorecard. Removing locks or transactions around shared state mutations mechanically prevents approval.",
            )
            dossier_sections.append(
                f"### ⚡ Deterministic Concurrency Pre-Audit Findings\n"
                f"{conc_report.to_markdown()}\n\n"
                f"{conc_status_block}"
            )
    else:
        conc_item = ScorecardItem(
            dimension="Concurrency & State",
            status="PASS",
            notes="No static concurrency scanner findings.",
        )

    # 7. Loop Termination & Safety Findings
    if loop_item is not None:
        if loop_report is not None and (
            loop_report.findings or loop_item.status in ("FAIL", "WARN")
        ):
            loop_status_block = _format_dimension_status(
                "Dimension 1 (Logic & Boundaries)",
                loop_item.status,
                loop_item.notes,
                "Enforce Dimension 1 (Logic & Boundaries) in the review scorecard. Non-advancing loop variables or unbounded loops mechanically prevent approval.",
            )
            dossier_sections.append(
                f"### 🔄 Deterministic Loop Safety Pre-Audit Findings\n"
                f"{loop_report.to_markdown()}\n\n"
                f"{loop_status_block}"
            )
    else:
        loop_item = ScorecardItem(
            dimension="Logic & Boundaries",
            status="PASS",
            notes="No loop safety findings.",
        )

    return PreAuditDossier(
        dossier_markdown="\n\n".join(dossier_sections),
        contract_scorecard=contract_item,
        test_scorecard=test_item,
        security_scorecard=sec_item,
        concurrency_scorecard=conc_item,
        logic_scorecard=loop_item,
        ast_verified=bool(ast_items),
        full_files_included=full_files_count,
    )
