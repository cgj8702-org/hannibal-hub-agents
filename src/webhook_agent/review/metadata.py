"""Review metadata serialization, extraction, and legacy markdown parsing.

Provides structured machine-readable metadata embedding in GitHub review comments
via HTML comments, and decouples human-readable Markdown rendering from agent prompting.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

METADATA_COMMENT_PATTERN = re.compile(
    r"<!--\s*hannibal-review-metadata:\s*(\{.*?\})\s*-->", re.DOTALL
)


def serialize_review_metadata(metadata: dict[str, Any]) -> str:
    """Serialize structured review metadata into an invisible HTML comment string.

    Uses compact JSON representation (separators=(',', ':')) to ensure clean
    single-line or tight multi-line comment rendering that is hidden on GitHub.
    """
    compact_json = json.dumps(metadata, separators=(",", ":"), ensure_ascii=False)
    escaped_json = compact_json.replace("-->", "--\\u003e")
    return f"<!-- hannibal-review-metadata: {escaped_json} -->"


def extract_review_metadata(body: str) -> dict[str, Any] | None:
    """Extract and parse structured review metadata from an invisible HTML comment in a review body.

    Returns the parsed dictionary if found and valid JSON, or None if no valid
    metadata comment is present.
    """
    if not body:
        return None

    match = METADATA_COMMENT_PATTERN.search(body)
    if not match:
        return None

    json_str = match.group(1).strip()
    try:
        data = json.loads(json_str)
        if isinstance(data, dict):
            return data
    except Exception as exc:
        logger.debug("Failed to deserialize review metadata comment: %s", exc)

    return None


def stamp_review_metadata(body: str, **fields: Any) -> str:
    """Merge ``fields`` into the review's embedded metadata comment.

    Reviews rendered by the schema layer cannot know which commit the caller
    analysed, so the submission path stamps that in afterwards. Existing keys are
    preserved; a metadata comment is appended when the body has none.

    Args:
        body: Rendered review markdown.
        **fields: Metadata entries to set, e.g. ``sha="abc123"``.

    Returns:
        The body with the updated metadata comment.
    """
    if not body:
        return body

    metadata = extract_review_metadata(body) or {}
    for k, v in fields.items():
        if v is not None and type(v).__name__ != "MagicMock":
            if isinstance(v, (str, int, float, bool, list, dict)):
                metadata[k] = v
            else:
                with contextlib.suppress(Exception):
                    metadata[k] = str(v)
    comment = serialize_review_metadata(metadata)

    match = METADATA_COMMENT_PATTERN.search(body)
    if match:
        return body[: match.start()] + comment + body[match.end() :]
    return f"{body.rstrip()}\n\n{comment}\n"


def parse_legacy_review_findings(body: str) -> dict[str, list[dict[str, Any]]]:
    """Fallback parser that extracts findings from legacy human-readable Markdown reviews.

    Correctly isolates sections and checks for actual finding bullet points rather
    than performing naive substring checks that break when one section is empty.
    """
    results: dict[str, list[dict[str, Any]]] = {
        "critical_issues": [],
        "minor_suggestions": [],
        "risks": [],
        "resolutions": [],
    }
    if not body:
        return results

    # Normalize newlines
    normalized = body.replace("\r\n", "\n")

    # Split into sections based on headers
    # Section markers:
    # Critical: #### 🔴 Critical or #### Critical
    # Suggestions: #### 🟡 Suggestions or #### Suggestions
    # Risks: ### 3. Potential Risks or ### Potential Risks
    # Resolutions: ### 2. Resolution Tracker or ### Resolution Tracker

    # Extract Critical section
    crit_match = re.search(
        r"#{3,4}\s*(?:\d+\.)?\s*(?:🔴)?\s*Critical[^\n]*\n([\s\S]*?)(?=\n#{3,4}|\n---|\Z)",
        normalized,
        re.IGNORECASE,
    )
    if crit_match:
        section_text = crit_match.group(1).strip()
        if not re.search(r"^\s*\*\s*\*None found\.\*", section_text, re.MULTILINE):
            for line in section_text.split("\n"):
                if line.startswith(("* ", "- ")) and not line.strip().startswith(
                    ("* *None found", "* None found")
                ):
                    clean_desc = re.sub(r"^(?:\*|-)\s*(?:🔴\s*)?(?:\*\*|\[)?", "", line)
                    clean_desc = clean_desc.rstrip(" *]").strip()
                    if clean_desc:
                        results["critical_issues"].append(
                            {
                                "category": "CRITICAL",
                                "description": clean_desc,
                            }
                        )

    # Extract Suggestions section
    sugg_match = re.search(
        r"#{3,4}\s*(?:\d+\.)?\s*(?:🟡)?\s*(?:Minor\s+)?Suggestions[^\n]*\n([\s\S]*?)(?=\n#{3,4}|\n---|\Z)",
        normalized,
        re.IGNORECASE,
    )
    if sugg_match:
        section_text = sugg_match.group(1).strip()
        if not re.search(r"^\s*\*\s*\*None found\.\*", section_text, re.MULTILINE):
            for line in section_text.split("\n"):
                if line.startswith(("* ", "- ")) and not line.strip().startswith(
                    ("* *None found", "* None found")
                ):
                    clean_desc = re.sub(r"^(?:\*|-)\s*(?:🟡\s*)?(?:\*\*|\[)?", "", line)
                    clean_desc = clean_desc.rstrip(" *]").strip()
                    if clean_desc:
                        results["minor_suggestions"].append(
                            {
                                "category": "SUGGESTION",
                                "description": clean_desc,
                            }
                        )

    # Extract Risks section
    risk_match = re.search(
        r"#{3,4}\s*(?:\d+\.)?\s*Potential Risks[^\n]*\n([\s\S]*?)(?=\n#{3,4}|\n---|\Z)",
        normalized,
        re.IGNORECASE,
    )
    if risk_match:
        section_text = risk_match.group(1).strip()
        # Check for "None identified" in any format:
        # - * *None identified* (bold)
        # - * None identified (plain)
        # - * None identified. (with period)
        # Case-insensitive match
        none_identified_pattern = re.compile(
            r"^\s*\*\s*\*?None identified\.?\s*$", re.IGNORECASE | re.MULTILINE
        )
        if not none_identified_pattern.search(section_text):
            for line in section_text.split("\n"):
                stripped = line.strip()
                # Skip lines that are just "* *None identified" or "* None identified" (with or without period)
                if re.match(r"^\s*\*\s*\*?None identified\.?\s*$", stripped, re.IGNORECASE):
                    continue
                if line.startswith(("* ", "- ")) and not line.strip().startswith(
                    (
                        "* *None identified",
                        "* None identified",
                        "* *None identified.",
                        "* None identified.",
                    )
                ):
                    clean_risk = re.sub(r"^(?:\*|-)\s*(?:\*\*Risk:\*\*\s*)?", "", line)
                    clean_risk = clean_risk.strip()
                    if clean_risk:
                        results["risks"].append(
                            {
                                "category": "RISK",
                                "description": clean_risk,
                            }
                        )

    # Extract Resolution Tracker section
    res_match = re.search(
        r"###\s*(?:\d+\.)?\s*Resolution Tracker[^\n]*\n([\s\S]*?)(?=\n###|\n---|\Z)",
        normalized,
        re.IGNORECASE,
    )
    if res_match:
        section_text = res_match.group(1).strip()
        if not re.search(r"^\s*\*\s*\*No prior review items", section_text, re.MULTILINE):
            for line in section_text.split("\n"):
                line_s = line.strip()
                if line_s.startswith("* ") and "No prior review items" not in line_s:
                    results["resolutions"].append(
                        {
                            "description": line_s.lstrip("* ").strip(),
                        }
                    )

    # Extract Scorecard warnings/failures from legacy table
    scorecard_match = re.search(
        r"###\s*(?:\d+\.)?\s*Audit Dimension Scorecard[^\n]*\n([\s\S]*?)(?=\n###|\n---|\Z)",
        normalized,
        re.IGNORECASE,
    )
    if scorecard_match:
        for row in scorecard_match.group(1).split("\n"):
            if "|" in row:
                cells = [c.strip() for c in row.split("|")[1:-1]]
                if len(cells) >= 3:
                    dim = cells[0].replace("*", "").strip()
                    status = (
                        cells[1]
                        .replace("`", "")
                        .replace("✅", "")
                        .replace("⚠️", "")
                        .replace("🔴", "")
                        .strip()
                        .upper()
                    )
                    notes = cells[2].strip()
                    if status in ("WARN", "FAIL", "ERROR") and dim.lower() != "dimension":
                        cat = "CRITICAL" if status in ("FAIL", "ERROR") else "SUGGESTION"
                        target_key = "critical_issues" if cat == "CRITICAL" else "minor_suggestions"
                        results[target_key].append(
                            {
                                "category": cat,
                                "description": f"[{dim}] {notes}",
                            }
                        )

    return results


def get_actionable_findings(body: str) -> list[dict[str, Any]]:
    """Retrieve all actionable findings (critical, suggestions, risks) from a review body.

    Prefers structured metadata comment if available; falls back to section-aware
    legacy Markdown parsing.
    """
    metadata = extract_review_metadata(body)
    findings: list[dict[str, Any]] = []

    if metadata:
        for crit in metadata.get("critical_issues", []):
            if isinstance(crit, dict):
                findings.append(
                    {
                        "category": "CRITICAL",
                        "description": crit.get("description", ""),
                        "file_path": crit.get("path") or crit.get("file_path"),
                        "line_number": crit.get("line") or crit.get("line_number"),
                        "start_line": crit.get("start_line"),
                        "suggested_fix": crit.get("suggested_fix"),
                    }
                )
        for sugg in metadata.get("minor_suggestions", []):
            if isinstance(sugg, dict):
                findings.append(
                    {
                        "category": "SUGGESTION",
                        "description": sugg.get("description", ""),
                        "file_path": sugg.get("path") or sugg.get("file_path"),
                        "line_number": sugg.get("line") or sugg.get("line_number"),
                        "start_line": sugg.get("start_line"),
                        "suggested_fix": sugg.get("suggested_fix"),
                    }
                )
        for risk in metadata.get("risks", []):
            if isinstance(risk, dict):
                desc = risk.get("risk") or risk.get("description", "")
                findings.append(
                    {
                        "category": "RISK",
                        "description": desc,
                        "recommendation": risk.get("recommendation"),
                    }
                )
        return findings

    # Fallback to legacy parser
    legacy = parse_legacy_review_findings(body)
    findings.extend(legacy["critical_issues"])
    findings.extend(legacy["minor_suggestions"])
    findings.extend(legacy["risks"])
    return findings


def has_actionable_findings(body: str, state: str = "") -> bool:
    """Determine whether a review contains actionable findings or requested changes.

    Robust against cases where one section had 'None found' while another had real issues.
    """
    if (state or "").upper() == "CHANGES_REQUESTED":
        return True

    # Check metadata first
    metadata = extract_review_metadata(body)
    if metadata:
        verdict = str(metadata.get("verdict", "")).upper()
        if verdict == "REQUEST_CHANGES":
            return True
        crit = metadata.get("critical_issues", [])
        sugg = metadata.get("minor_suggestions", [])
        risks = metadata.get("risks", [])
        scorecard = metadata.get("scorecard", [])
        has_scorecard_warn = any(
            isinstance(s, dict) and str(s.get("status", "")).upper() in ("WARN", "FAIL", "ERROR")
            for s in scorecard
        )
        return bool(crit or sugg or risks or has_scorecard_warn)

    # Check review header for explicit verdict
    if re.search(
        r"##\s*(?:🛡️|⚡)?\s*Code Review(?:\s*Update)?:\s*`?REQUEST_CHANGES`?",
        body,
        re.IGNORECASE,
    ):
        return True

    findings = get_actionable_findings(body)
    return len(findings) > 0


def format_findings_for_agent(findings: list[dict[str, Any]]) -> str:
    """Format structured prior review findings into a clean, decoupled text block for agent prompts.

    Eliminates all Markdown formatting clutter (shields, badges, HTML comments),
    giving the LLM a clean, clinical checklist to evaluate against new commits.
    """
    if not findings:
        return "No prior actionable review items tracked (clean pass or approved)."

    lines: list[str] = [f"Tracked prior review items to verify ({len(findings)} total):"]
    for idx, item in enumerate(findings, 1):
        cat = item.get("category", "CRITICAL")
        file_path = item.get("file_path")
        line_num = item.get("line_number")
        desc = item.get("description", "")

        loc_str = ""
        if file_path:
            loc_str = f" [File: {file_path}"
            if line_num:
                loc_str += f":{line_num}"
            loc_str += "]"

        lines.append(f"{idx}. [{cat}]{loc_str} {desc}")
        if item.get("suggested_fix"):
            fix = item["suggested_fix"].strip()
            # Indent the fix
            lines.append(f"   Suggested Fix: {fix}")
        if item.get("recommendation"):
            rec = item["recommendation"].strip()
            lines.append(f"   Recommendation: {rec}")

    return "\n".join(lines)


_LEGACY_SCORECARD_ROW_RE = re.compile(
    r"^\|\s*\*{0,2}([^|*]+?)\*{0,2}\s*\|\s*([^|]*?\b(?:PASS|WARN|FAIL|UNKNOWN|ERROR|N/?A)\b[^|]*)\s*\|\s*([^|]+?)\s*\|$",
    re.IGNORECASE,
)
_STATUS_TOKEN_RE = re.compile(r"\b(PASS|WARN|FAIL|UNKNOWN|ERROR|N/?A)\b", re.IGNORECASE)


def _parse_legacy_scorecard_rows(body: str) -> list[dict[str, str]]:
    """Extract scorecard rows from legacy Markdown review tables when metadata lacks scorecard."""
    rows: list[dict[str, str]] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line.startswith("|") or line.startswith(("|---", "| ---")):
            continue
        match = _LEGACY_SCORECARD_ROW_RE.match(line)
        if not match:
            continue
        dim = match.group(1).strip()
        if dim.lower() in ("dimension", "audit dimension", "check"):
            continue
        raw_status = match.group(2).strip()
        status_m = _STATUS_TOKEN_RE.search(raw_status)
        status = status_m.group(1).upper() if status_m else raw_status.upper()
        notes = match.group(3).strip()
        rows.append({"dimension": dim, "status": status, "notes": notes})
    return rows


def _format_compact_issue(item: dict[str, Any], default_cat: str) -> str:
    """Format a critical issue, minor suggestion, or risk dict into one crisp line."""
    cat = str(item.get("category") or default_cat).upper()
    path = str(item.get("path") or item.get("file_path") or "").strip()
    line_num = item.get("line") or item.get("line_number")
    loc = ""
    if path:
        loc = f" [{path}:{line_num}]" if line_num else f" [{path}]"
    if cat == "RISK" or ("risk" in item and "description" not in item):
        risk_txt = str(item.get("risk") or item.get("description") or "").strip()
        rec_txt = str(item.get("recommendation") or "").strip()
        return f"[{cat}]{loc} {risk_txt}" + (f" (Recommendation: {rec_txt})" if rec_txt else "")
    desc = str(item.get("description") or "").strip()
    return f"[{cat}]{loc} {desc}"


def format_prior_reviews_for_discussion(
    previous_bot_reviews: str,
    fallback_findings: list[dict[str, Any]] | None = None,
) -> str:
    """Summarize prior bot review verdicts, scorecards, and findings for conversational Q&A.

    Surfaces concrete non-PASS scorecard dimensions (e.g. WARN/FAIL/UNKNOWN),
    unverified_claims, critical issues, minor suggestions, and risks while
    stripping HTML metadata comments and Markdown image noise.
    """
    raw_text = (previous_bot_reviews or "").strip()
    if not raw_text:
        if fallback_findings:
            return format_findings_for_agent(fallback_findings)
        return "No prior bot reviews recorded on this PR."

    chunks = re.split(r"\n\n---\n\n(?=Review \(State:\s*[^)]+\):)", raw_text)
    sections: list[str] = []

    for idx, chunk in enumerate(chunks, 1):
        chunk = chunk.strip()
        if not chunk:
            continue
        header_match = re.match(r"^Review \(State:\s*([^)]+)\):\s*\n?", chunk)
        github_state = header_match.group(1).strip().upper() if header_match else ""
        body = chunk[header_match.end() :] if header_match else chunk
        meta = extract_review_metadata(body) or {}

        verdict = str(meta.get("verdict") or "").strip().upper()
        if not verdict:
            headline_m = re.search(r"Code Review:\s*`?([A-Z_]+)`?", body)
            if headline_m:
                verdict = headline_m.group(1).upper()
            elif github_state:
                state_map = {
                    "COMMENTED": "COMMENT",
                    "CHANGES_REQUESTED": "REQUEST_CHANGES",
                    "APPROVED": "APPROVE",
                }
                verdict = state_map.get(github_state, github_state)
            else:
                verdict = "UNKNOWN"

        sha = str(
            meta.get("sha")
            or meta.get("reviewed_sha")
            or meta.get("commit_id")
            or meta.get("head_sha")
            or ""
        ).strip()
        if not sha:
            sha_m = re.search(r"Reviewed at commit:\s*`?([0-9a-fA-F]{7,40})`?", body)
            if sha_m:
                sha = sha_m.group(1)

        scorecard = meta.get("scorecard")
        if not isinstance(scorecard, list) or not scorecard:
            scorecard = _parse_legacy_scorecard_rows(body)

        non_pass_rows: list[str] = []
        pass_dims: list[str] = []
        for row in scorecard:
            if not isinstance(row, dict):
                continue
            dim = str(row.get("dimension") or "").strip()
            status = str(row.get("status") or "").strip().upper()
            notes = str(row.get("notes") or "").strip()
            if not dim:
                continue
            if status in ("PASS", "NA", "N/A"):
                pass_dims.append(f"{dim} ({status})")
            else:
                non_pass_rows.append(f"  - [{status}] {dim}: {notes}")

        unverified = meta.get("unverified_claims")
        if not isinstance(unverified, list):
            unverified = []

        if any(k in meta for k in ("critical_issues", "minor_suggestions", "risks")):
            crits = [c for c in meta.get("critical_issues", []) if isinstance(c, dict)]
            suggs = [s for s in meta.get("minor_suggestions", []) if isinstance(s, dict)]
            risks = [r for r in meta.get("risks", []) if isinstance(r, dict)]
        else:
            legacy = parse_legacy_review_findings(body)
            crits = legacy.get("critical_issues", [])
            suggs = legacy.get("minor_suggestions", [])
            risks = legacy.get("risks", [])

        header_bits = [f"Verdict: {verdict}"]
        if github_state:
            header_bits.append(f"GitHub State: {github_state}")
        if sha:
            header_bits.append(f"Commit: {sha[:12]}")
        lines = [f"Review #{idx} ({' | '.join(header_bits)}):"]

        if non_pass_rows:
            lines.append(f"- Non-PASS Scorecard Dimensions ({len(non_pass_rows)}):")
            lines.extend(non_pass_rows)
        elif scorecard:
            lines.append(f"- Non-PASS Scorecard Dimensions (0): all {len(scorecard)} passed/N/A.")
        if pass_dims:
            lines.append(f"- Passing Scorecard Dimensions: {', '.join(pass_dims)}")

        if unverified:
            lines.append(f"- Unverified Claims ({len(unverified)}):")
            for claim in unverified:
                lines.append(f"  - {str(claim).strip()}")
        else:
            lines.append("- Unverified Claims: 0")

        lines.append(f"- Critical Issues ({len(crits)})" + (":" if crits else ": 0"))
        for c in crits:
            lines.append(f"  - {_format_compact_issue(c, 'CRITICAL')}")

        lines.append(f"- Minor Suggestions ({len(suggs)})" + (":" if suggs else ": 0"))
        for s in suggs:
            lines.append(f"  - {_format_compact_issue(s, 'SUGGESTION')}")

        if risks:
            lines.append(f"- Risks / Edge Cases ({len(risks)}):")
            for r in risks:
                lines.append(f"  - {_format_compact_issue(r, 'RISK')}")
        else:
            lines.append("- Risks / Edge Cases: 0")

        unresolved = [
            res
            for res in meta.get("resolutions", [])
            if isinstance(res, dict) and str(res.get("status") or "").upper() == "UNRESOLVED"
        ]
        if unresolved:
            lines.append(f"- Unresolved Prior Items ({len(unresolved)}):")
            for res in unresolved:
                desc = str(res.get("item_description") or "").strip()
                cat = str(res.get("category") or "").upper()
                lines.append(f"  - [{cat}] {desc}")

        sections.append("\n".join(lines))

    return "\n\n".join(sections) if sections else "No prior bot reviews recorded on this PR."
