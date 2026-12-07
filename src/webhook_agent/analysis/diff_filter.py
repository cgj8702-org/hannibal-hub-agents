"""Diff filtering, unreviewable file suppression, and reviewable churn metrics.

Adapted directly from adk-samples/.github/scripts/prepare_review_diff.py for hannibal-hub-agents.
"""

from __future__ import annotations

import ast
import io
import logging
import math
import re
import textwrap
import tokenize
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("webhook_agent.analysis.diff_filter")

# What never earns a review comment: (pattern, reason), matched
# case-insensitively against the full path.
SKIP_PATTERNS = [
    (
        r"(^|/)(package-lock\.json|pnpm-lock\.yaml|yarn\.lock|poetry\.lock"
        r"|Cargo\.lock|Gemfile\.lock|composer\.lock|go\.sum|uv\.lock)$",
        "lockfile",
    ),
    (r"(^|/)(vendor|node_modules|third_party|external)/", "vendored"),
    (r"(^|/)(dist|build|out|target)/", "build output"),
    (r"(^|/)__snapshots__/", "snapshot"),
    (r"\.snap$", "snapshot"),
    (r"\.min\.(js|css)$", "minified"),
    (r"\.(pb|pb2)\.(go|py|js|ts|cc|h)$", "generated protobuf"),
    (r"_pb2(_grpc)?\.pyi?$", "generated protobuf"),
    (r"\.generated\.[a-z]+$", "generated"),
    (r"(^|/)generated/", "generated"),
    (
        r"\.(png|jpe?g|gif|svg|ico|webp|pdf|woff2?|ttf|eot|zip|tar|gz|jar"
        r"|so|dylib|dll)$",
        "binary asset",
    ),
    (r"(^|/)testdata/", "test fixture"),
]

BULK_DATA_EXT = {
    ".json",
    ".csv",
    ".tsv",
    ".yaml",
    ".yml",
    ".xml",
    ".sql",
    ".txt",
    ".ndjson",
    ".jsonl",
}
BULK_DATA_CHURN = 500

BUDGET_TABLE = [
    (50, 2),
    (200, 3),
    (math.inf, 5),
]

C_ESCAPE = re.compile(r"\\(?:([\\\"abfnrtv])|([0-7]{3}))")
_C_SIMPLE = {
    "\\": b"\\",
    '"': b'"',
    "a": b"\a",
    "b": b"\b",
    "f": b"\f",
    "n": b"\n",
    "r": b"\r",
    "t": b"\t",
    "v": b"\v",
}


def _unquote_git_path(raw: str) -> str:
    """A path as git printed it, turned back into the real name."""
    if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
        return raw
    body = raw[1:-1]
    try:
        out = bytearray()
        index = 0
        for match in C_ESCAPE.finditer(body):
            out.extend(body[index : match.start()].encode("utf-8"))
            simple, octal = match.group(1), match.group(2)
            out.extend(_C_SIMPLE[simple] if simple else bytes([int(octal, 8)]))
            index = match.end()
        out.extend(body[index:].encode("utf-8"))
        return out.decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return raw


def _strip_side_prefix(path: str) -> str:
    """`a/x` or `b/x` -> `x`."""
    if path.startswith(("a/", "b/")):
        return path[2:]
    return path


def skip_reason(path: str, churn: int = 0) -> str | None:
    """Why this file earns no review comment, or None if it is reviewable."""
    for pattern, reason in SKIP_PATTERNS:
        if re.search(pattern, path, re.IGNORECASE):
            return reason
    suffix = Path(path).suffix.lower()
    if suffix in BULK_DATA_EXT and churn >= BULK_DATA_CHURN:
        return "bulk data"
    return None


def is_reviewable_path(path: str, churn: int = 0) -> bool:
    """Return True if a file path is eligible for review comments."""
    return skip_reason(path, churn=churn) is None


def reviewable_file_paths(paths: Iterable[str]) -> list[str]:
    """Filter an iterable of paths to only those eligible for review comments."""
    return [p for p in paths if is_reviewable_path(p)]


def budget_for(churn: int) -> int:
    """Comments expected for this much churn."""
    for ceiling, budget in BUDGET_TABLE:
        if churn <= ceiling:
            return budget
    return BUDGET_TABLE[-1][1]


@dataclass
class DiffSection:
    path: str
    lines: list[str] = field(default_factory=list)
    added: int = 0
    removed: int = 0

    @property
    def churn(self) -> int:
        return self.added + self.removed


@dataclass
class EnclosingScopeBlock:
    """An enclosing AST function or class block surrounding a diff hunk."""

    file_path: str
    scope_name: str
    start_line: int
    end_line: int
    code: str


@dataclass
class DiffFilterResult:
    filtered_diff: str
    reviewable_lines: int
    kept_files: list[str]
    skipped_files: dict[str, str]
    is_reviewable: bool
    budget: int
    ast_risk_score: float = 0.0
    ast_impact_counts: dict[str, int] = field(default_factory=dict)
    enclosing_scopes: list[EnclosingScopeBlock] = field(default_factory=list)
    enclosing_scopes_markdown: str = ""


TEST_PATH = re.compile(r"(^|/)tests?/|(^|/)test_[^/]*$|_test\.[a-z]+$", re.IGNORECASE)
PROSE_EXT = {".md", ".markdown", ".rst", ".txt", ".adoc"}
C_STYLE_COMMENT_EXT = {
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".java",
    ".go",
    ".rs",
    ".c",
    ".cpp",
    ".cc",
    ".cxx",
    ".h",
    ".hpp",
    ".cs",
    ".swift",
    ".kt",
    ".kts",
    ".scala",
    ".php",
    ".css",
    ".scss",
    ".less",
}


@dataclass
class DiffChangeClassification:
    """Breakdown of changed files into documentation, comment-only code, and executable code."""

    prose_files: list[str] = field(default_factory=list)
    comment_only_code_files: list[str] = field(default_factory=list)
    executable_code_files: list[str] = field(default_factory=list)
    other_files: list[str] = field(default_factory=list)
    has_doc_changes: bool = False
    is_non_functional_only: bool = False


_INLINE_HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _parse_diff_change_blocks(
    diff_text: str,
) -> tuple[dict[str, list[tuple[list[tuple[int, str]], list[tuple[int, str]]]]], set[str]]:
    """Parse git diff into per-file contiguous (-removed, +added) blocks and deleted file paths."""
    blocks_by_file: dict[str, list[tuple[list[tuple[int, str]], list[tuple[int, str]]]]] = {}
    deleted_files: set[str] = set()
    current_old_path: str | None = None
    current_path: str | None = None
    new_line = 0
    removed: list[tuple[int, str]] = []
    added: list[tuple[int, str]] = []

    def _flush() -> None:
        nonlocal removed, added
        if current_path is not None and (removed or added):
            blocks_by_file.setdefault(current_path, []).append((removed, added))
        removed = []
        added = []

    for row in diff_text.splitlines():
        if row.startswith("--- "):
            _flush()
            raw_old = row[4:].strip()
            current_old_path = (
                None if raw_old == "/dev/null" else _strip_side_prefix(_unquote_git_path(raw_old))
            )
            continue
        if row.startswith("+++ "):
            _flush()
            raw_new = row[4:].strip()
            if raw_new == "/dev/null":
                current_path = None
                if current_old_path:
                    deleted_files.add(current_old_path)
            else:
                current_path = _strip_side_prefix(_unquote_git_path(raw_new))
                blocks_by_file.setdefault(current_path, [])
            continue
        header = _INLINE_HUNK_HEADER.match(row)
        if header:
            _flush()
            new_line = int(header.group(3))
            continue
        if row.startswith("\\"):
            continue
        if current_path is None:
            continue
        if row.startswith("-"):
            removed.append((max(1, new_line), row[1:]))
        elif row.startswith("+"):
            added.append((new_line, row[1:]))
            new_line += 1
        else:
            _flush()
            new_line += 1

    _flush()
    return blocks_by_file, deleted_files


def _python_line_kinds(source_text: str) -> tuple[set[int], set[int], set[int]] | None:
    """Return (executable_code_lines, docstring_lines, multiline_string_lines) for Python."""
    try:
        tree = ast.parse(source_text)
    except SyntaxError:
        return None

    docstring_lines: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                stmt = node.body[0]
                end_ln = getattr(stmt, "end_lineno", None) or stmt.lineno
                docstring_lines.update(range(stmt.lineno, end_ln + 1))

    non_comment_tokens = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.INDENT,
        tokenize.DEDENT,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    token_lines: set[int] = set()
    multiline_string_lines: set[int] = set()
    try:
        for tok in tokenize.generate_tokens(io.StringIO(source_text).readline):
            if tok.type not in non_comment_tokens:
                start_ln = tok.start[0]
                end_ln = tok.end[0]
                token_lines.update(range(start_ln, end_ln + 1))
                if tok.type == tokenize.STRING and start_ln < end_ln:
                    multiline_string_lines.update(range(start_ln, end_ln + 1))
    except (tokenize.TokenError, IndentationError):
        return None

    multiline_string_lines -= docstring_lines
    return (token_lines - docstring_lines), docstring_lines, multiline_string_lines


def _python_inline_comment_only_pair(old_line: str, new_line: str) -> bool:
    """Return True if two single Python lines differ only in trailing comments or trailing spaces."""
    if old_line.strip() == new_line.strip():
        return True
    old_indent = len(old_line) - len(old_line.lstrip())
    new_indent = len(new_line) - len(new_line.lstrip())
    if old_indent != new_indent:
        return False

    ignored = {
        tokenize.COMMENT,
        tokenize.NL,
        tokenize.NEWLINE,
        tokenize.ENCODING,
        tokenize.ENDMARKER,
    }
    try:
        old_toks = [
            (t.type, t.string)
            for t in tokenize.generate_tokens(io.StringIO(old_line.lstrip()).readline)
            if t.type not in ignored
        ]
        new_toks = [
            (t.type, t.string)
            for t in tokenize.generate_tokens(io.StringIO(new_line.lstrip()).readline)
            if t.type not in ignored
        ]
    except (tokenize.TokenError, IndentationError):
        return False
    if not old_toks or not new_toks:
        return False
    return old_toks == new_toks


def _is_pure_python_docstring_deletion(lines: list[str]) -> bool:
    """Check whether removed Python lines form only a standalone triple-quoted docstring."""
    non_empty = [ln for ln in lines if ln.strip() and not ln.lstrip().startswith("#")]
    if not non_empty:
        return True
    first = non_empty[0].lstrip()
    if not first.startswith(('"""', "'''", 'r"""', "r'''", 'u"""', "u'''")):
        return False
    snippet = textwrap.dedent("\n".join(non_empty))
    try:
        mod = ast.parse(snippet)
    except SyntaxError:
        return False
    return (
        len(mod.body) == 1
        and isinstance(mod.body[0], ast.Expr)
        and isinstance(mod.body[0].value, ast.Constant)
        and isinstance(mod.body[0].value.value, str)
    )


def extract_python_changed_executable_lines(
    diff_text: str,
    repo_root: Path | None = None,
) -> dict[str, set[int]]:
    """Map each modified Python path in diff_text to changed non-comment, non-docstring lines."""
    blocks_by_file, _ = _parse_diff_change_blocks(diff_text)
    exec_lines_by_file: dict[str, set[int]] = {}

    for rel_path, blocks in blocks_by_file.items():
        if not rel_path.endswith(".py"):
            continue
        line_kinds: tuple[set[int], set[int], set[int]] | None = None
        if repo_root is not None:
            full_path = repo_root / rel_path
            if full_path.is_file():
                try:
                    line_kinds = _python_line_kinds(full_path.read_text(encoding="utf-8"))
                except OSError:
                    line_kinds = None

        multiline_str_lines = line_kinds[2] if line_kinds is not None else set()

        file_exec: set[int] = set()
        for removed, added in blocks:
            inline_skipped_indices: set[int] = set()
            if removed and added and len(removed) == len(added):
                for idx, ((_, del_text), (add_ln, add_text)) in enumerate(
                    zip(removed, added, strict=True)
                ):
                    if add_ln not in multiline_str_lines and _python_inline_comment_only_pair(
                        del_text, add_text
                    ):
                        inline_skipped_indices.add(idx)

            for idx, (add_ln, add_text) in enumerate(added):
                if idx in inline_skipped_indices:
                    continue
                if line_kinds is not None:
                    code_lines, _doc_lines, _multi = line_kinds
                    if add_ln in code_lines:
                        file_exec.add(add_ln)
                else:
                    stripped = add_text.strip()
                    if stripped and not stripped.startswith("#"):
                        file_exec.add(add_ln)

            if removed:
                rem_texts_for_doc_check: list[tuple[int, str]] = []
                for idx, (anchor_ln, del_text) in enumerate(removed):
                    if idx in inline_skipped_indices:
                        continue
                    stripped = del_text.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    if line_kinds is not None and anchor_ln in line_kinds[1]:
                        continue
                    rem_texts_for_doc_check.append((anchor_ln, del_text))

                if rem_texts_for_doc_check and not _is_pure_python_docstring_deletion(
                    [t for _, t in rem_texts_for_doc_check]
                ):
                    for anchor_ln, _ in rem_texts_for_doc_check:
                        file_exec.add(anchor_ln)

        exec_lines_by_file[rel_path] = file_exec

    return exec_lines_by_file


def _c_style_comment_and_blank_lines(source_text: str) -> set[int]:
    """Return 1-based line numbers in C-style/JS/TS code containing only blanks or comments."""
    comment_only: set[int] = set()
    in_block_comment = False

    for line_no, line in enumerate(source_text.splitlines(), start=1):
        i = 0
        n = len(line)
        has_code = False
        in_single = False
        in_double = False
        in_template = False

        while i < n:
            ch = line[i]
            nxt = line[i + 1] if i + 1 < n else ""

            if in_block_comment:
                if ch == "*" and nxt == "/":
                    in_block_comment = False
                    i += 2
                    continue
                i += 1
                continue

            if in_single or in_double or in_template:
                has_code = True
                if ch == "\\":
                    i += 2
                    continue
                if in_single and ch == "'":
                    in_single = False
                elif in_double and ch == '"':
                    in_double = False
                elif in_template and ch == "`":
                    in_template = False
                i += 1
                continue

            if ch.isspace():
                i += 1
                continue

            if ch == "/" and nxt == "/":
                break

            if ch == "/" and nxt == "*":
                close_idx = line.find("*/", i + 2)
                if close_idx != -1:
                    i = close_idx + 2
                    continue
                if not has_code or i == 0 or line[i - 1].isspace() or line[i - 1] in ";{}":
                    in_block_comment = True
                break

            has_code = True
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "`":
                in_template = True
            i += 1

        if not has_code:
            comment_only.add(line_no)

    return comment_only


def _is_c_style_block_comment_only(
    rel_path: str,
    blocks: list[tuple[list[tuple[int, str]], list[tuple[int, str]]]],
    repo_root: Path | None,
) -> tuple[bool, bool]:
    """Return (is_comment_only, touched_comments) for a C-style/JS/TS source file."""
    comment_lines: set[int] | None = None
    if repo_root is not None:
        full_path = repo_root / rel_path
        if full_path.is_file():
            try:
                comment_lines = _c_style_comment_and_blank_lines(
                    full_path.read_text(encoding="utf-8")
                )
            except OSError:
                comment_lines = None

    touched_comments = False
    for removed, added in blocks:
        has_jsdoc_marker = any(
            t.strip().startswith(("/*", "/**", "*/", "//")) for _, t in (*removed, *added)
        )
        # Check inline trailing // comment change on single-line pairs
        if (
            removed
            and added
            and len(removed) == len(added)
            and all(
                _strip_c_inline_comment(r[1]) == _strip_c_inline_comment(a[1])
                for r, a in zip(removed, added, strict=True)
            )
        ):
            touched_comments = True
            continue

        for add_ln, add_text in added:
            stripped = add_text.strip()
            if not stripped:
                continue
            if comment_lines is not None:
                if add_ln in comment_lines:
                    touched_comments = True
                    continue
                return False, touched_comments
            if stripped.startswith(("//", "/*", "/**", "*/")) or (
                has_jsdoc_marker and (stripped == "*" or stripped.startswith("* "))
            ):
                touched_comments = True
                continue
            return False, touched_comments

        for _anchor_ln, del_text in removed:
            stripped = del_text.strip()
            if not stripped:
                continue
            if stripped.startswith(("//", "/*", "/**", "*/")) or (
                stripped == "*" or stripped.startswith("* ")
            ):
                touched_comments = True
                continue
            return False, touched_comments

    return True, touched_comments


def _strip_c_inline_comment(line: str) -> str:
    """Strip a trailing // comment outside quotes to detect inline-comment-only edits."""
    in_single = False
    in_double = False
    in_template = False
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_single or in_double or in_template:
            if ch == "\\":
                i += 2
                continue
            if in_single and ch == "'":
                in_single = False
            elif in_double and ch == '"':
                in_double = False
            elif in_template and ch == "`":
                in_template = False
            i += 1
            continue
        if ch == "/" and nxt == "/":
            return line[:i].rstrip()
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "`":
            in_template = True
        i += 1
    return line.rstrip()


def classify_diff_changes(
    changed_files: Iterable[str],
    diff_text: str = "",
    repo_root: Path | None = None,
) -> DiffChangeClassification:
    """Classify changed PR files into prose docs, comment-only source edits, and code edits."""
    files = list(dict.fromkeys(changed_files))
    result = DiffChangeClassification()
    if not files:
        return result

    blocks_by_file, deleted_files = (
        _parse_diff_change_blocks(diff_text) if diff_text else ({}, set())
    )
    py_exec_map = (
        extract_python_changed_executable_lines(diff_text, repo_root=repo_root) if diff_text else {}
    )
    touched_any_comment_or_doc = False

    for raw_path in files:
        norm_path = _strip_side_prefix(raw_path)
        ext = Path(norm_path).suffix.lower()
        if ext in PROSE_EXT:
            result.prose_files.append(norm_path)
            touched_any_comment_or_doc = True
            continue

        if norm_path in deleted_files or not diff_text or norm_path not in blocks_by_file:
            if ext == ".py" or ext in C_STYLE_COMMENT_EXT:
                result.executable_code_files.append(norm_path)
            else:
                result.other_files.append(norm_path)
            continue

        blocks = blocks_by_file[norm_path]
        if ext == ".py":
            has_blocks = bool(blocks)
            if has_blocks and not py_exec_map.get(norm_path):
                result.comment_only_code_files.append(norm_path)
                # Detect docstrings / comments touched
                for rem, add in blocks:
                    for _, txt in (*rem, *add):
                        if txt.strip():
                            touched_any_comment_or_doc = True
                            break
            else:
                result.executable_code_files.append(norm_path)
                if diff_text:
                    # Still detect docstring additions in mixed Python PRs
                    for rem, add in blocks:
                        for _, txt in (*rem, *add):
                            if txt.lstrip().startswith(('"""', "'''")):
                                touched_any_comment_or_doc = True
                                break
        elif ext in C_STYLE_COMMENT_EXT:
            is_comment_only, touched_comments = _is_c_style_block_comment_only(
                norm_path, blocks, repo_root
            )
            if touched_comments:
                touched_any_comment_or_doc = True
            if blocks and is_comment_only:
                result.comment_only_code_files.append(norm_path)
            else:
                result.executable_code_files.append(norm_path)
        else:
            result.other_files.append(norm_path)

    result.has_doc_changes = bool(result.prose_files) or touched_any_comment_or_doc
    result.is_non_functional_only = (
        not result.executable_code_files
        and not result.other_files
        and bool(result.prose_files or result.comment_only_code_files)
    )
    return result


MIN_PARTIAL_BYTES = 1000
TRUNCATED_MARKER = "[... this file was truncated here ...]"
TRUNCATED_MARKER_BYTES = len(TRUNCATED_MARKER.encode("utf-8")) + 2
OMISSION_NOTICE_BYTES = 256
HUNK_COUNTS = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def review_tier(path: str) -> int:
    """Classify file path into review priority tier: 0 source, 1 test, 2 prose."""
    if Path(path).suffix.lower() in PROSE_EXT:
        return 2
    if TEST_PATH.search(path):
        return 1
    return 0


def _hunk_is_complete(rows: list[str]) -> bool:
    """Return True if all added/removed lines declared in the hunk header survived."""
    header = HUNK_COUNTS.match(rows[0]) if rows else None
    if not header:
        return False
    want_old = int(header.group(1) or 1)
    want_new = int(header.group(2) or 1)
    old = new = 0
    for row in rows[1:]:
        if row.startswith("\\"):
            continue
        if row.startswith("+"):
            new += 1
        elif row.startswith("-"):
            old += 1
        else:
            old += 1
            new += 1
    return old >= want_old and new >= want_new


def _truncate_at_hunk(text: str, limit: int) -> str:
    """Truncate unified diff text to limit bytes, keeping hunk boundaries intact."""
    rows = text.splitlines(keepends=True)
    kept: list[str] = []
    size = 0
    for row in rows:
        cost = len(row.encode("utf-8"))
        if size + cost > limit:
            break
        kept.append(row)
        size += cost
    if len(kept) == len(rows):
        return text

    for index in range(len(kept) - 1, 0, -1):
        if kept[index].startswith("@@"):
            if index > 1 and not _hunk_is_complete(kept[index:]):
                kept = kept[:index]
            break
    return "".join(kept)


def _omission_notice(omitted: list[str], partial: list[str]) -> str:
    """Generate diagnostic warning for model about omitted/partially included files."""
    if not omitted and not partial:
        return ""
    parts = []
    if omitted:
        parts.append(f"{len(omitted)} file(s) omitted entirely")
    if partial:
        parts.append(f"{len(partial)} shown only in part")
    return (
        f"\n[... {', '.join(parts)} to fit the prompt budget. Review ONLY "
        f"what is shown above; say nothing about code you were not shown "
        f"...]\n"
    )


def pack_to_budget(sections: list[DiffSection], max_bytes: int) -> tuple[str, list[str], list[str]]:
    """Pack diff sections into max_bytes prioritizing source code, then tests, then docs.

    Returns:
        (packed_diff_text, partial_file_paths, omitted_file_paths)
    """
    if max_bytes <= 0:
        return "".join("".join(s.lines) for s in sections), [], []

    total_bytes = sum(len("".join(s.lines).encode("utf-8")) for s in sections)
    if total_bytes <= max_bytes:
        return "".join("".join(s.lines) for s in sections), [], []

    room = max_bytes - OMISSION_NOTICE_BYTES

    order = sorted(
        range(len(sections)),
        key=lambda i: (
            review_tier(sections[i].path),
            len("".join(sections[i].lines).encode("utf-8")),
            sections[i].path,
        ),
    )

    chosen: dict[int, str] = {}
    partial: list[str] = []
    dropped: list[int] = []

    for i in order:
        sec = sections[i]
        sec_text = "".join(sec.lines)
        cost = len(sec_text.encode("utf-8"))
        if cost <= room:
            chosen[i] = sec_text
            room -= cost
        elif room >= MIN_PARTIAL_BYTES and not partial:
            cut = _truncate_at_hunk(sec_text, room - TRUNCATED_MARKER_BYTES)
            if len(cut.encode("utf-8")) >= MIN_PARTIAL_BYTES:
                chosen[i] = f"{cut.rstrip()}\n{TRUNCATED_MARKER}\n"
                partial.append(sec.path)
                room = 0
            else:
                dropped.append(i)
        else:
            dropped.append(i)

    omitted = [sections[i].path for i in sorted(dropped)]

    rows: list[str] = [chosen[i] for i in sorted(chosen)]
    out = "".join(rows)
    notice = _omission_notice(omitted, partial)
    if notice:
        out += notice

    return out, partial, omitted


def split_diff_into_sections(diff_text: str) -> list[DiffSection]:
    """Parse a unified diff into per-file sections with churn counts."""
    sections: list[DiffSection] = []
    current: DiffSection | None = None

    for line in diff_text.splitlines(keepends=True):
        if line.startswith("diff --git "):
            if current is not None:
                sections.append(current)
            parts = line.strip().split()
            path = "unknown"
            if len(parts) >= 4:
                b_path = _unquote_git_path(parts[3])
                path = _strip_side_prefix(b_path)
            current = DiffSection(path=path, lines=[line])
            continue

        if line.startswith("File: ") and not line.startswith("File: context"):
            if current is not None:
                sections.append(current)
            file_part = line[6:].strip()
            path = file_part.split(" (")[0].strip()
            current = DiffSection(path=path, lines=[line])
            continue

        if line.startswith("+++ "):
            target = line[4:].strip()
            parsed_path = "unknown" if target == "/dev/null" else _strip_side_prefix(target)
            if current is None:
                current = DiffSection(path=parsed_path, lines=[line])
                continue
            has_diff_git = any(sec_line.startswith("diff --git ") for sec_line in current.lines)
            if not has_diff_git and current.path != "unknown" and parsed_path != "unknown":
                sections.append(current)
                current = DiffSection(path=parsed_path, lines=[line])
                continue
            if current.path == "unknown" and parsed_path != "unknown":
                current.path = parsed_path
            current.lines.append(line)
            continue

        if current is None:
            continue

        current.lines.append(line)
        if line.startswith("+") and not line.startswith("+++"):
            current.added += 1
        elif line.startswith("-") and not line.startswith("---"):
            current.removed += 1

    if current is not None:
        sections.append(current)

    return sections


HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def extract_hunk_ranges(diff_text: str) -> dict[str, list[tuple[int, int]]]:
    """Extract modified new-file line ranges `(start, end)` per file path from a unified diff."""
    sections = split_diff_into_sections(diff_text)
    file_ranges: dict[str, list[tuple[int, int]]] = {}
    for sec in sections:
        ranges: list[tuple[int, int]] = []
        for line in sec.lines:
            m = HUNK_HEADER.match(line)
            if m:
                start = int(m.group(1))
                count = int(m.group(2)) if m.group(2) else 1
                end = start + max(count, 1) - 1
                ranges.append((start, end))
        if ranges:
            file_ranges[sec.path] = ranges
    return file_ranges


class _ScopeCollector(ast.NodeVisitor):
    def __init__(self) -> None:
        self.class_stack: list[str] = []
        self.scopes: list[tuple[int, int, str]] = []

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        qual = ".".join([*self.class_stack, node.name])
        end = getattr(node, "end_lineno", node.lineno)
        self.scopes.append((node.lineno, end, f"class {qual}"))
        self.class_stack.append(node.name)
        self.generic_visit(node)
        self.class_stack.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        qual = ".".join([*self.class_stack, node.name])
        end = getattr(node, "end_lineno", node.lineno)
        self.scopes.append((node.lineno, end, f"def {qual}"))
        self.class_stack.append(node.name)
        self.generic_visit(node)
        self.class_stack.pop()

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        qual = ".".join([*self.class_stack, node.name])
        end = getattr(node, "end_lineno", node.lineno)
        self.scopes.append((node.lineno, end, f"async def {qual}"))
        self.class_stack.append(node.name)
        self.generic_visit(node)
        self.class_stack.pop()


def extract_enclosing_ast_blocks(
    diff_text: str,
    repo_root: Path | str | None = None,
    max_lines_per_block: int = 50,
) -> list[EnclosingScopeBlock]:
    """Extract enclosing AST function/class definitions around modified diff hunks.

    For each modified hunk in a Python file, locates the narrowest enclosing AST
    scope (function, async function, or class) from the repository workspace and
    slices the surrounding code to provide clinical context without sending the entire file.
    """
    if not diff_text or not diff_text.strip():
        return []

    root_path: Path | None = Path(repo_root) if repo_root is not None else None
    if root_path is None or not root_path.exists():
        return []

    hunk_map = extract_hunk_ranges(diff_text)
    blocks: list[EnclosingScopeBlock] = []
    seen_scopes: set[tuple[str, int, int]] = set()

    for file_rel_path, ranges in hunk_map.items():
        if not file_rel_path.endswith(".py"):
            continue
        file_disk_path = root_path / file_rel_path
        if not file_disk_path.exists() or not file_disk_path.is_file():
            continue

        try:
            source = file_disk_path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(file_disk_path))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue

        source_lines = source.splitlines()
        collector = _ScopeCollector()
        collector.visit(tree)
        scopes = collector.scopes

        for h_start, h_end in ranges:
            enclosing: tuple[int, int, str] | None = None
            min_span = math.inf
            for s_start, s_end, s_name in scopes:
                if s_start <= h_start <= s_end:
                    span = s_end - s_start
                    if span < min_span:
                        min_span = span
                        enclosing = (s_start, s_end, s_name)

            if enclosing is not None:
                scope_start, scope_end, scope_name = enclosing
                scope_key = (file_rel_path, scope_start, scope_end)
                if scope_key in seen_scopes:
                    continue
                seen_scopes.add(scope_key)

                scope_slice = source_lines[scope_start - 1 : scope_end]
                if len(scope_slice) <= max_lines_per_block:
                    code_block = "\n".join(scope_slice)
                else:
                    head_lines = scope_slice[:3]
                    w_start = max(scope_start, h_start - 4)
                    w_end = min(scope_end, h_end + 4)
                    body_lines = source_lines[w_start - 1 : w_end]
                    code_block = (
                        "\n".join(head_lines)
                        + "\n    # ... [context omitted] ...\n"
                        + "\n".join(body_lines)
                    )

                blocks.append(
                    EnclosingScopeBlock(
                        file_path=file_rel_path,
                        scope_name=scope_name,
                        start_line=scope_start,
                        end_line=scope_end,
                        code=code_block,
                    )
                )

    return blocks


def format_enclosing_scopes_markdown(blocks: list[EnclosingScopeBlock]) -> str:
    """Format extracted enclosing AST scopes into clean GitHub Markdown."""
    if not blocks:
        return ""
    lines: list[str] = [
        "### 🧩 Enclosing AST Scopes for Modified Hunks\n"
        "The following enclosing function and class scopes were extracted directly from the repository "
        "to provide complete local behavioral context for modified lines without reading entire files:\n"
    ]
    for b in blocks:
        lines.append(
            f"#### `{b.file_path}` (`{b.scope_name}`, lines {b.start_line}-{b.end_line})\n"
            f"```python\n{b.code}\n```\n"
        )
    return "\n".join(lines)


def filter_review_diff(
    diff_text: str,
    only_files: list[str] | set[str] | None = None,
    max_bytes: int | None = None,
    repo_root: Path | str | None = None,
) -> DiffFilterResult:
    """Filter out noise, vendored code, lockfiles, and non-PR changes from a diff.

    Args:
        diff_text: Raw unified diff string.
        only_files: Optional allowlist of files belonging to this PR (e.g., from PR API).
        max_bytes: Maximum byte size for the filtered diff string.
            If None, resolves dynamically: 5,000,000 bytes on paid tier, 125,000 bytes on free tier.
        repo_root: Optional root directory of repository workspace to extract enclosing AST scopes.

    Returns:
        DiffFilterResult with clean diff text, reviewable churn stats, recommended comment budget,
        and surgical enclosing AST scope blocks.
    """
    if max_bytes is None:
        try:
            from webhook_agent.models.rate_limiter import _resolve_tier

            max_bytes = 5_000_000 if _resolve_tier() == "paid" else 125_000
        except Exception:
            max_bytes = 125_000

    if not diff_text or not diff_text.strip():
        return DiffFilterResult(
            filtered_diff="",
            reviewable_lines=0,
            kept_files=[],
            skipped_files={},
            is_reviewable=False,
            budget=0,
            ast_risk_score=0.0,
            ast_impact_counts={},
            enclosing_scopes=[],
            enclosing_scopes_markdown="",
        )

    sections = split_diff_into_sections(diff_text)
    allowed_set = set(only_files) if only_files is not None else None

    kept_sections: list[DiffSection] = []
    skipped_files: dict[str, str] = {}
    kept_files: list[str] = []
    reviewable_lines = 0

    for sec in sections:
        if allowed_set is not None and sec.path not in allowed_set:
            skipped_files[sec.path] = "not in PR files"
            continue

        reason = skip_reason(sec.path, sec.churn)
        if reason is not None:
            skipped_files[sec.path] = reason
            continue

        kept_sections.append(sec)
        kept_files.append(sec.path)
        reviewable_lines += sec.churn

    filtered_text, partial_files, omitted_files = pack_to_budget(kept_sections, max_bytes)
    for p in omitted_files:
        skipped_files[p] = f"budget limit ({max_bytes} bytes)"
    for p in partial_files:
        skipped_files[p] = "truncated to fit budget"
    is_reviewable = bool(kept_files and reviewable_lines > 0)
    budget = budget_for(reviewable_lines) if is_reviewable else 0

    scopes = extract_enclosing_ast_blocks(filtered_text, repo_root=repo_root)
    scopes_md = format_enclosing_scopes_markdown(scopes)

    return DiffFilterResult(
        filtered_diff=filtered_text,
        reviewable_lines=reviewable_lines,
        kept_files=kept_files,
        skipped_files=skipped_files,
        is_reviewable=is_reviewable,
        budget=budget,
        ast_risk_score=0.0,
        ast_impact_counts={},
        enclosing_scopes=scopes,
        enclosing_scopes_markdown=scopes_md,
    )
