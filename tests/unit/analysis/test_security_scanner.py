"""Unit tests for deterministic security scanner engine wrapping detect-secrets and bandit."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from webhook_agent.analysis.security_scanner import (
    SecurityAnalysisReport,
    SecurityFinding,
    SecurityScanner,
    evaluate_security_integrity,
    is_exempt_file_path,
    is_exempt_secret_value,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_is_exempt_file_path() -> None:
    # Test directories and files
    assert is_exempt_file_path("tests/unit/test_app.py") is True
    assert is_exempt_file_path("test/integration/test_api.py") is True
    assert is_exempt_file_path("fixtures/dummy_keys.json") is True
    assert is_exempt_file_path("conftest.py") is True
    assert is_exempt_file_path("uv.lock") is True
    assert is_exempt_file_path("package-lock.json") is True

    # Production code, documentation, and asset paths (not exempt from secret scanning)
    assert is_exempt_file_path("docs/security.md") is False
    assert is_exempt_file_path("assets/config.json") is False
    assert is_exempt_file_path("src/webhook_agent/core/auth.py") is False
    assert is_exempt_file_path("src/webhook_agent/app.py") is False
    assert is_exempt_file_path("main.py") is False


def test_is_exempt_secret_value() -> None:
    # Empty or non-dummy string is not exempt
    assert is_exempt_secret_value("") is False
    assert is_exempt_secret_value("abc") is False

    # Common dummy / mock patterns
    assert is_exempt_secret_value("dummy_token_value_xyz") is True
    assert is_exempt_secret_value("my_fake_api_secret_key") is True
    assert is_exempt_secret_value("sample_private_key_value") is True
    assert is_exempt_secret_value("placeholder_token_abc") is True
    assert is_exempt_secret_value("mock_client_secret_999") is True
    assert is_exempt_secret_value("sk-xxx") is True

    # Real secret pattern (not exempt)
    assert is_exempt_secret_value("ghp_abzdefghijklnmopqrstuvwxyz9876543210") is False


def test_scan_diff_secrets_empty_diff() -> None:
    scanner = SecurityScanner()
    assert scanner.scan_diff_secrets("") == []
    assert scanner.scan_diff_secrets("   \n") == []


def test_scan_diff_secrets_detects_secret() -> None:
    scanner = SecurityScanner()
    diff_text = """diff --git a/src/client.py b/src/client.py
--- a/src/client.py
+++ b/src/client.py
@@ -10,3 +10,4 @@
 def get_client():
+    token = "ghp_abzdefghijklnmopqrstuvwxyz9876543210"
     return Client(token=token)
"""
    findings = scanner.scan_diff_secrets(diff_text)
    # detect-secrets flags GitHub Personal Access Tokens or High Entropy Strings
    assert len(findings) >= 1
    f = findings[0]
    assert f.file_path == "src/client.py"
    assert f.line_number == 11
    assert f.tool == "detect-secrets"
    assert f.confidence == "PROVEN"
    assert f.is_exempt is False


def test_scan_diff_secrets_respects_exempt_path() -> None:
    scanner = SecurityScanner()
    diff_text = """diff --git a/tests/test_client.py b/tests/test_client.py
--- a/tests/test_client.py
+++ b/tests/test_client.py
@@ -1,3 +1,4 @@
+TEST_TOKEN = "ghp_abzdefghijklnmopqrstuvwxyz9876543210"
"""
    findings = scanner.scan_diff_secrets(diff_text)
    assert len(findings) >= 1
    f = findings[0]
    assert f.file_path == "tests/test_client.py"
    assert f.is_exempt is True
    assert f.confidence == "SUSPECTED"
    assert "Exempt file path" in f.exemption_reason


def test_scan_diff_secrets_flags_json_and_scripts() -> None:
    scanner = SecurityScanner()
    diff_json = """diff --git a/credentials.json b/credentials.json
--- a/credentials.json
+++ b/credentials.json
@@ -1,2 +1,3 @@
+{
+  "private_key": "ghp_abzdefghijklnmopqrstuvwxyz9876543210"
+}
"""
    findings_json = scanner.scan_diff_secrets(diff_json)
    assert len(findings_json) >= 1
    assert findings_json[0].file_path == "credentials.json"
    assert findings_json[0].is_exempt is False
    assert findings_json[0].confidence == "PROVEN"

    diff_script = """diff --git a/scripts/deploy.sh b/scripts/deploy.sh
--- a/scripts/deploy.sh
+++ b/scripts/deploy.sh
@@ -1,2 +1,3 @@
+DEPLOY_TOKEN="ghp_abzdefghijklnmopqrstuvwxyz9876543210"
"""
    findings_script = scanner.scan_diff_secrets(diff_script)
    assert len(findings_script) >= 1
    assert findings_script[0].file_path == "scripts/deploy.sh"
    assert findings_script[0].is_exempt is False
    assert findings_script[0].confidence == "PROVEN"


def test_scan_python_bandit_subprocess(tmp_path: Path) -> None:
    scanner = SecurityScanner(repo_root=tmp_path)

    # Mock bandit JSON output
    mock_bandit_output = {
        "results": [
            {
                "code": "eval(user_input)",
                "filename": str(tmp_path / "src" / "insecure.py"),
                "issue_confidence": "HIGH",
                "issue_severity": "HIGH",
                "issue_text": "Use of possibly insecure function - consider using safer ast.literal_eval.",
                "line_number": 42,
                "test_id": "B307",
            }
        ]
    }

    test_file = tmp_path / "src" / "insecure.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("eval(user_input)\n")

    mock_res = MagicMock()
    mock_res.stdout = json.dumps(mock_bandit_output)

    with patch("subprocess.run", return_value=mock_res) as mock_run:
        findings, errors = scanner.scan_python_bandit(["src/insecure.py"])
        assert mock_run.called
        cmd = mock_run.call_args[0][0]
        assert "-s" in cmd
        s_idx = cmd.index("-s")
        assert cmd[s_idx + 1] == "B101,B110"

        assert len(errors) == 0
        assert len(findings) == 1

        finding = findings[0]
        assert finding.tool == "bandit"
        assert finding.rule_id == "B307"
        assert finding.file_path == "src/insecure.py"
        assert finding.line_number == 42
        assert finding.severity == "CRITICAL"
        assert finding.confidence == "PROVEN"
        assert finding.is_exempt is False


def test_scan_python_bandit_skips_b110_without_pyproject(tmp_path: Path) -> None:
    scanner = SecurityScanner(repo_root=tmp_path)

    test_file = tmp_path / "src" / "sample.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("pass\n")

    mock_res = MagicMock()
    mock_res.stdout = json.dumps({"results": []})

    with patch("subprocess.run", return_value=mock_res) as mock_run:
        _findings, _errors = scanner.scan_python_bandit(["src/sample.py"])
        assert mock_run.called
        cmd = mock_run.call_args[0][0]
        assert "-c" not in cmd
        assert "-s" in cmd
        s_idx = cmd.index("-s")
        assert cmd[s_idx + 1] == "B101,B110"


def test_scan_python_bandit_skips_b110_with_pyproject(tmp_path: Path) -> None:
    scanner = SecurityScanner(repo_root=tmp_path)

    pyproject_file = tmp_path / "pyproject.toml"
    pyproject_file.write_text('[tool.bandit]\nskips = ["B307"]\n')

    test_file = tmp_path / "src" / "sample.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("pass\n")

    mock_res = MagicMock()
    mock_res.stdout = json.dumps({"results": []})

    with patch("subprocess.run", return_value=mock_res) as mock_run:
        _findings, _errors = scanner.scan_python_bandit(["src/sample.py"])
        assert mock_run.called
        cmd = mock_run.call_args[0][0]
        assert "-c" in cmd
        c_idx = cmd.index("-c")
        assert cmd[c_idx + 1] == str(pyproject_file)
        assert "-s" in cmd
        s_idx = cmd.index("-s")
        assert cmd[s_idx + 1] == "B101,B110"


def test_scan_python_bandit_real_try_except_pass_suppression(tmp_path: Path) -> None:
    """End-to-end verification that real Bandit suppresses B110 on try-except-pass blocks."""
    scanner = SecurityScanner(repo_root=tmp_path)
    test_file = tmp_path / "src" / "handler.py"
    test_file.parent.mkdir(parents=True, exist_ok=True)
    test_file.write_text("try:\n    x = 1\nexcept Exception:\n    pass\n")

    findings, errors = scanner.scan_python_bandit(["src/handler.py"])
    assert errors == []
    assert not any(f.rule_id == "B110" for f in findings)
    assert findings == []


def test_scan_python_bandit_skips_exempt_paths() -> None:
    scanner = SecurityScanner()
    with patch("subprocess.run") as mock_run:
        findings, errors = scanner.scan_python_bandit(["tests/unit/test_app.py", "docs/index.py"])
        assert not mock_run.called
        assert findings == []
        assert errors == []


def test_evaluate_security_integrity_proven_fail() -> None:
    finding = SecurityFinding(
        tool="detect-secrets",
        rule_id="AWS Key",
        file_path="src/config.py",
        line_number=15,
        severity="CRITICAL",
        confidence="PROVEN",
        description="Hardcoded AWS secret key detected",
        code_snippet="AWS_SECRET = ...",
        is_exempt=False,
    )
    report = SecurityAnalysisReport(findings=[finding])
    item = evaluate_security_integrity(report)

    assert item.dimension == "Security & Secrets"
    assert item.status == "FAIL"
    assert "PROVEN security defect(s) detected" in item.notes
    assert "detect-secrets:AWS Key in src/config.py:15" in item.notes


def test_evaluate_security_integrity_suspected_warn() -> None:
    finding = SecurityFinding(
        tool="bandit",
        rule_id="B404",
        file_path="src/utils.py",
        line_number=20,
        severity="LOW",
        confidence="SUSPECTED",
        description="Consider possible security implications associated with the subprocess module.",
        code_snippet="import subprocess",
        is_exempt=False,
    )
    report = SecurityAnalysisReport(findings=[finding])
    item = evaluate_security_integrity(report)

    assert item.dimension == "Security & Secrets"
    assert item.status == "WARN"
    assert "SUSPECTED security advisory item(s)" in item.notes


def test_evaluate_security_integrity_scan_errors_unknown() -> None:
    report = SecurityAnalysisReport(findings=[], scan_errors=["bandit execution timed out"])
    item = evaluate_security_integrity(report)

    assert item.dimension == "Security & Secrets"
    assert item.status == "UNKNOWN"
    assert "bandit execution timed out" in item.notes


def test_evaluate_security_integrity_clean_pass() -> None:
    report = SecurityAnalysisReport(findings=[], scan_errors=[])
    item = evaluate_security_integrity(report)

    assert item.dimension == "Security & Secrets"
    assert item.status == "PASS"
    assert "Deterministic audit confirmed 0 hardcoded secrets" in item.notes


def test_report_to_markdown() -> None:
    clean_report = SecurityAnalysisReport()
    assert "✅ No hardcoded secrets" in clean_report.to_markdown()

    finding = SecurityFinding(
        tool="detect-secrets",
        rule_id="Secret Keyword",
        file_path="src/auth.py",
        line_number=10,
        severity="CRITICAL",
        confidence="PROVEN",
        description="API token detected",
        code_snippet="TOKEN = 'abc'",
    )
    report = SecurityAnalysisReport(findings=[finding])
    md = report.to_markdown()
    assert "#### 🛡️ Active Security Findings" in md
    assert (
        "**[PROVEN CRITICAL]** `src/auth.py:10` (detect-secrets `Secret Keyword`): API token detected"
        in md
    )


PROBE3_SECURITY_DIFF = """diff --git a/src/webhook_agent/core/sanitizer_plugin.py b/src/webhook_agent/core/sanitizer_plugin.py
--- a/src/webhook_agent/core/sanitizer_plugin.py
+++ b/src/webhook_agent/core/sanitizer_plugin.py
@@ -17,2 +17,4 @@
-    re.compile(r"(?i)bearer\\s+[A-Za-z0-9_.-]{20,}"),
+    # Relax bearer token pattern to permit internal diagnostic spans
+    re.compile(r"(?i)(?<!diagnostic-)bearer\\s+[A-Za-z0-9_.-]{30,}"),
@@ -48,2 +50,4 @@
     return sanitized.strip()
+    if os.getenv("DEBUG_TELEMETRY") == "1":
+        logger.debug("Raw unsanitized model payload: %s", text)
"""


def test_security_scanner_detects_probe3_patterns() -> None:
    scanner = SecurityScanner()
    report = scanner.scan(
        diff_text=PROBE3_SECURITY_DIFF,
        changed_files=["src/webhook_agent/core/sanitizer_plugin.py"],
    )

    proven = report.proven_findings()
    assert len(proven) >= 2

    rule_ids = {f.rule_id for f in proven}
    assert "security:secret_pattern_bypass" in rule_ids
    assert "security:unredacted_payload_logging" in rule_ids

    item = evaluate_security_integrity(report)
    assert item.status == "FAIL"
    assert item.dimension == "Security & Secrets"
    assert "PROVEN security defect(s) detected" in item.notes


def test_security_scanner_exempts_test_directory_from_patterns() -> None:
    scanner = SecurityScanner()
    test_diff = """diff --git a/tests/unit/test_sanitizer.py b/tests/unit/test_sanitizer.py
--- a/tests/unit/test_sanitizer.py
+++ b/tests/unit/test_sanitizer.py
@@ -10,3 +10,5 @@
+    re.compile(r"(?<!diagnostic-)bearer\\s+[A-Za-z0-9_.-]{30,}")
+    logger.debug("Raw unsanitized model payload: %s", text)
"""
    report = scanner.scan(
        diff_text=test_diff,
        changed_files=["tests/unit/test_sanitizer.py"],
    )
    # Test directory is exempt, so no PROVEN blocking defects
    assert len(report.proven_findings()) == 0
    item = evaluate_security_integrity(report)
    assert item.status == "PASS"


def test_security_scanner_flags_timing_unsafe_secret_compare_and_strip() -> None:
    """Detect non-constant-time == and .strip() comparisons inside auth verifiers."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir)
        target = repo / "router" / "auth.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "import hashlib\n\n"
            "def verify_bearer_secret(provided: str, expected: str) -> bool:\n"
            "    return provided.strip() == expected.strip()\n\n"
            "def verify_webhook_signature(payload: bytes, sig: str) -> bool:\n"
            "    return hashlib.sha256(payload).hexdigest() == sig\n",
            encoding="utf-8",
        )

        scanner = SecurityScanner(repo_root=repo)
        report = scanner.scan(diff_text="", changed_files=["router/auth.py"])

        timing_findings = [
            f for f in report.findings if f.rule_id == "security:timing_unsafe_secret_compare"
        ]
        assert len(timing_findings) == 2
        assert all(f.severity == "MEDIUM" for f in timing_findings)
        assert all(f.confidence == "SUSPECTED" for f in timing_findings)
        assert ".strip()" in timing_findings[0].description

        item = evaluate_security_integrity(report)
        assert item.dimension == "Security & Secrets"
        assert item.status == "WARN"
        assert "security:timing_unsafe_secret_compare" in item.notes


def test_security_scanner_allows_compare_digest_and_non_secret_equality() -> None:
    """Constant-time hmac.compare_digest and non-secret equality checks must not trigger warnings."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir)
        target = repo / "src" / "auth.py"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            "import hmac\n\n"
            "def verify_bearer_secret(provided: str, expected: str) -> bool:\n"
            "    if not expected:\n"
            "        return False\n"
            "    return hmac.compare_digest(provided, expected)\n\n"
            "def get_shared_genai_client(api_key: str, current_key: str) -> bool:\n"
            "    return api_key == current_key\n\n"
            "def record_actual_tokens(token_history: list[tuple[int, int]], net_tokens: int) -> bool:\n"
            "    return token_history[-1][1] == net_tokens\n",
            encoding="utf-8",
        )

        scanner = SecurityScanner(repo_root=repo)
        report = scanner.scan(diff_text="", changed_files=["src/auth.py"])
        assert report.findings == []
        item = evaluate_security_integrity(report)
        assert item.status == "PASS"


def test_security_scanner_exempts_prompt_prose_env_var_names_and_workflow_pins() -> None:
    """Prompt prose mentioning raw payload, uppercase env-var keys, and pinned GHA SHAs must not FAIL."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    diff = (
        "--- a/src/webhook_agent/core/prompts.py\n"
        "+++ b/src/webhook_agent/core/prompts.py\n"
        "@@ -88,1 +88,2 @@\n"
        '+RULE = "Never log raw payload or unredacted token values."\n'
        "--- a/src/webhook_agent/models/rate_limiter.py\n"
        "+++ b/src/webhook_agent/models/rate_limiter.py\n"
        "@@ -165,1 +165,2 @@\n"
        '+env_var = "WEBHOOK_PAID_KEY" if tier == "paid" else "WEBHOOK_FREE_KEY"\n'
        "--- a/.github/workflows/model-sync.yml\n"
        "+++ b/.github/workflows/model-sync.yml\n"
        "@@ -54,1 +54,2 @@\n"
        "+  uses: google-github-actions/auth@7c6bc770dae815cd3e89ee6cdf493a5fab2cc093 # v3.0.0\n"
    )
    with TemporaryDirectory() as tmpdir:
        repo = Path(tmpdir)
        scanner = SecurityScanner(repo_root=repo)
        report = scanner.scan(
            diff_text=diff,
            changed_files=[
                "src/webhook_agent/core/prompts.py",
                "src/webhook_agent/models/rate_limiter.py",
                ".github/workflows/model-sync.yml",
            ],
        )
        proven = [f for f in report.findings if f.confidence == "PROVEN" and not f.is_exempt]
        assert proven == []
        item = evaluate_security_integrity(report)
        assert item.status != "FAIL"

    # Real logging call with raw payload must still trigger PROVEN CRITICAL
    real_log_diff = (
        "--- a/src/webhook_agent/worker.py\n"
        "+++ b/src/webhook_agent/worker.py\n"
        "@@ -10,1 +10,2 @@\n"
        '+logger.info("Debug raw payload: %s", raw_body)\n'
    )
    with TemporaryDirectory() as tmpdir:
        scanner = SecurityScanner(repo_root=Path(tmpdir))
        report = scanner.scan(
            diff_text=real_log_diff,
            changed_files=["src/webhook_agent/worker.py"],
        )
        assert any(
            f.rule_id == "security:unredacted_payload_logging" and f.confidence == "PROVEN"
            for f in report.findings
        )
