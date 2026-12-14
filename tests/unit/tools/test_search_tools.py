"""Unit tests for sandboxed code search tool."""

import asyncio
import tempfile
from pathlib import Path

import pytest
from google.adk.tools import FunctionTool

from webhook_agent.environment.context import use_environment
from webhook_agent.environment.local import LocalEnvironment
from webhook_agent.tools.search_tools import search_files

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_search_files_finds_matches():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            env = LocalEnvironment(root)

            # Create files
            (root / "src").mkdir()
            (root / "src" / "alpha.py").write_text("def find_me_function():\n    return 42\n")
            (root / "src" / "beta.py").write_text("# unrelated comment\nx = 10\n")
            (root / "README.md").write_text("# Title\nfind_me_function is documented here.\n")

            # Search for pattern
            with use_environment(env):
                res = await search_files(pattern="find_me_function")
            assert "error" not in res
            assert res["total"] == 2
            paths = [m["path"] for m in res["matches"]]
            assert any("alpha.py" in p for p in paths)
            assert any("README.md" in p for p in paths)

    asyncio.run(_run())


def test_search_files_file_glob_and_limit():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            env = LocalEnvironment(root)

            (root / "one.py").write_text("target_token = 1")
            (root / "two.py").write_text("target_token = 2")
            (root / "three.txt").write_text("target_token = 3")

            with use_environment(env):
                # Glob filter to *.py only
                res = await search_files(pattern="target_token", file_glob="*.py")
                assert "error" not in res
                assert res["total"] == 2
                assert all(m["path"].endswith(".py") for m in res["matches"])

                # Limit to 1 match
                limited = await search_files(pattern="target_token", limit=1)
                assert limited["total"] == 1

    asyncio.run(_run())


def test_search_files_skips_binary_and_ignored_dirs():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            env = LocalEnvironment(root)

            # Ignored dir
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text("needle_in_git = True")

            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "cached.pyc").write_text("needle_in_cache")

            # Binary file
            (root / "image.png").write_text("needle_in_png")

            # Regular file
            (root / "clean.py").write_text("needle_found_here = True")

            with use_environment(env):
                res = await search_files(pattern="needle_")
            assert res["total"] == 1
            assert "clean.py" in res["matches"][0]["path"]

    asyncio.run(_run())


def test_search_files_invalid_regex():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            env = LocalEnvironment(root)

            with use_environment(env):
                res = await search_files(pattern="[unclosed-regex")
            assert "error" in res
            assert "Invalid search regex" in res["error"]

    asyncio.run(_run())


def test_search_files_path_traversal_denied():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            env = LocalEnvironment(root)

            with use_environment(env):
                res = await search_files(pattern="pattern", path="../../outside")
            assert "error" in res
            assert "escapes environment boundary" in res["error"]

    asyncio.run(_run())


def test_search_files_no_ignore_allows_dot_directories():
    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            env = LocalEnvironment(root)
            workflow_dir = root / ".github" / "workflows"
            workflow_dir.mkdir(parents=True, exist_ok=True)
            (workflow_dir / "ci.yml").write_text("name: CI Workflow\nrun: pytest")

            # no_ignore=False skips .github
            with use_environment(env):
                res_ignored = await search_files(pattern="CI Workflow", no_ignore=False)
            assert res_ignored["total"] == 0

            # no_ignore=True finds matches in .github
            with use_environment(env):
                res_found = await search_files(pattern="CI Workflow", no_ignore=True)
            assert res_found["total"] == 1
            assert ".github/workflows/ci.yml" in res_found["matches"][0]["path"]

    asyncio.run(_run())


def test_search_files_function_tool_schema_declaration():
    """Verify that search_files generates a valid FunctionTool schema declaration without PydanticSchemaGenerationError."""
    tool = FunctionTool(search_files)
    decl = tool._get_declaration()
    assert decl is not None
    assert decl.name == "search_files"
    assert "Search text files" in (decl.description or "")


def test_search_files_blocks_symlink_escape():
    """Verify that search_files ignores symlinks pointing outside the workspace root."""

    async def _run():
        with tempfile.TemporaryDirectory() as parent_dir:
            parent = Path(parent_dir)
            outside_file = parent / "secret.txt"
            outside_file.write_text("SUPER_SECRET_TOKEN_OUTSIDE = 'leak'")

            workspace = parent / "workspace"
            workspace.mkdir()
            env = LocalEnvironment(workspace)

            # Create a symlink inside workspace pointing outside
            symlink = workspace / "leaked_symlink.txt"
            symlink.symlink_to(outside_file)

            # Also create an internal file
            internal_file = workspace / "normal.txt"
            internal_file.write_text("NORMAL_TOKEN = 'safe'")

            with use_environment(env):
                res = await search_files(pattern="SUPER_SECRET_TOKEN_OUTSIDE")
                assert "error" not in res
                assert res["total"] == 0
                assert res["matches"] == []

                res_safe = await search_files(pattern="NORMAL_TOKEN")
                assert res_safe["total"] == 1

    asyncio.run(_run())


def test_search_files_rejects_overlong_pattern():
    """Verify that patterns longer than 500 characters are rejected with an error dict."""

    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            env = LocalEnvironment(Path(tmp_dir))
            with use_environment(env):
                res = await search_files(pattern="a" * 501)
                assert "error" in res
                assert res["matches"] == []
                assert res["total"] == 0

    asyncio.run(_run())


def test_search_files_clamps_limit():
    """Verify that search_files clamps limit within [1, 200]."""

    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            env = LocalEnvironment(root)
            for i in range(5):
                (root / f"file_{i}.txt").write_text("common_token = True\n")

            with use_environment(env):
                # Negative or zero limit clamps to 1
                res_low = await search_files(pattern="common_token", limit=-10)
                assert res_low["total"] == 1

                # Normal limit works
                res_normal = await search_files(pattern="common_token", limit=3)
                assert res_normal["total"] == 3

    asyncio.run(_run())


def test_run_pytest_executes_targeted_tests_and_enforces_sandbox_guards(monkeypatch):
    """Verify run_pytest executes tests inside tests/ and blocks escapes, bad keywords, and non-test paths."""
    from webhook_agent.tools.search_tools import run_pytest

    async def _run():
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "src" / "pkg").mkdir(parents=True)
            (root / "src" / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            (root / "src" / "pkg" / "math_ops.py").write_text(
                "def add(a: int, b: int) -> int:\n    return a + b\n",
                encoding="utf-8",
            )
            (root / "tests").mkdir()
            (root / "tests" / "test_math_ops.py").write_text(
                "from pkg.math_ops import add\n\n"
                "def test_add() -> None:\n"
                "    assert add(2, 3) == 5\n\n"
                "def test_add_negative() -> None:\n"
                "    assert add(-1, 1) == 0\n",
                encoding="utf-8",
            )
            env = LocalEnvironment(root)

            with use_environment(env):
                res_ok = await run_pytest(["tests/test_math_ops.py"], keyword="test_add")
                assert "PASSED" in res_ok
                assert "2 passed" in res_ok

                res_outside = await run_pytest(["src/pkg/math_ops.py"])
                assert "Error: Access denied" in res_outside

                res_flag = await run_pytest(["--version"])
                assert "Error: Invalid test path" in res_flag

                res_bad_kw = await run_pytest(["tests/test_math_ops.py"], keyword="foo; rm -rf /")
                assert "Error: Invalid keyword filter" in res_bad_kw

                monkeypatch.setenv("ENABLE_SANDBOX_PYTEST", "0")
                res_disabled = await run_pytest(["tests/test_math_ops.py"])
                assert "disabled" in res_disabled

    asyncio.run(_run())


def test_run_pytest_forces_free_tier_env_in_subprocess() -> None:
    """run_pytest passes WEBHOOK_TIER=free so unit tests never demand VM paid-tier secrets."""
    from webhook_agent.tools.search_tools import run_pytest

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "tests").mkdir()
            (root / "tests" / "test_tier.py").write_text(
                "import os\n\n"
                "def test_tier_env() -> None:\n"
                '    assert os.environ.get("WEBHOOK_TIER") == "free"\n',
                encoding="utf-8",
            )
            env = LocalEnvironment(root)
            with use_environment(env):
                res = await run_pytest(["tests/test_tier.py"])
            assert "PASSED" in res
            assert "1 passed" in res

    asyncio.run(_run())


def test_search_files_single_file_and_safety_guards() -> None:
    """search_files must search single files cleanly while honoring dotfile/symlink rules."""

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as parent_dir:
            parent = Path(parent_dir)
            outside = parent / "secret.txt"
            outside.write_text("target_symbol = 'outside'\n", encoding="utf-8")

            root = parent / "workspace"
            (root / "src").mkdir(parents=True)
            (root / "src" / "alpha.py").write_text("target_symbol = 1\n", encoding="utf-8")
            (root / "src" / "beta.py").write_text("target_symbol = 2\n", encoding="utf-8")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "ci.yml").write_text(
                "name: target_symbol\n", encoding="utf-8"
            )
            (root / ".hidden.py").write_text("target_symbol = 3\n", encoding="utf-8")
            (root / "leaked_symlink.txt").symlink_to(outside)

            env = LocalEnvironment(root)
            with use_environment(env):
                res_file = await search_files(pattern="target_symbol", path="src/alpha.py")
                assert "error" not in res_file
                assert res_file["total"] == 1
                assert res_file["matches"][0]["path"] == "alpha.py"

                res_workflow = await search_files(
                    pattern="target_symbol",
                    path=".github/workflows/ci.yml",
                )
                assert "error" not in res_workflow
                assert res_workflow["total"] == 1

                res_hidden_skip = await search_files(pattern="target_symbol", path=".hidden.py")
                assert res_hidden_skip["total"] == 0

                res_hidden_allow = await search_files(
                    pattern="target_symbol", path=".hidden.py", no_ignore=True
                )
                assert res_hidden_allow["total"] == 1

                res_missing = await search_files(pattern="target_symbol", path="src/missing.py")
                assert "error" in res_missing

                res_escape = await search_files(pattern="target_symbol", path="leaked_symlink.txt")
                assert "error" in res_escape
                assert "escapes environment boundary" in res_escape["error"]

    asyncio.run(_run())


def test_run_pytest_supports_pytest_asyncio_and_auto_mode() -> None:
    """run_pytest must execute both @pytest.mark.asyncio and asyncio_mode=auto tests."""
    from webhook_agent.tools.search_tools import run_pytest

    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "pyproject.toml").write_text(
                '[tool.pytest.ini_options]\nasyncio_mode = "auto"\n',
                encoding="utf-8",
            )
            (root / "tests").mkdir()
            (root / "tests" / "test_async_ops.py").write_text(
                "import asyncio\n"
                "import pytest\n\n"
                "@pytest.mark.asyncio\n"
                "async def test_marked_async() -> None:\n"
                "    await asyncio.sleep(0)\n"
                "    assert True\n\n"
                "async def test_auto_async() -> None:\n"
                "    await asyncio.sleep(0)\n"
                "    assert True\n",
                encoding="utf-8",
            )
            env = LocalEnvironment(root)
            with use_environment(env):
                res = await run_pytest(["tests/test_async_ops.py"])
            assert "PASSED" in res
            assert "2 passed" in res

    asyncio.run(_run())


def test_bound_pytest_output_reports_omitted_counts_and_small_limit() -> None:
    """_bound_pytest_output preserves head+tail with omitted counts and handles tiny limits."""
    from webhook_agent.tools.search_tools import _bound_pytest_output

    lines = [f"line {i}: ok" for i in range(120)]
    text = "\n".join(lines) + "\nFAILED test_important - AssertionError"
    bounded = _bound_pytest_output(text, limit=300)
    assert "line 0: ok" in bounded
    assert "FAILED test_important - AssertionError" in bounded
    assert "chars /" in bounded
    assert "lines omitted]" in bounded
    assert _bound_pytest_output("abcdef", limit=4) == "abcd"
