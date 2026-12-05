# Review Rules — Hannibal Hub

Summary of automated PR review rules enforced at runtime by `src/webhook_agent/core/prompts.py`, `src/webhook_agent/analysis/`, and `src/webhook_agent/review/`.

---

## 1. What to Hunt (Verified Code & Contract Defects)

Every finding MUST cite verified files and line numbers (`path:line`) anchored to the PR diff or 1-hop repository inspection (`read_file` / `search_files`):

1. **Logic & Boundaries:**
   - Unbounded/non-advancing loops (`while` or manual index iteration without unconditional progress).
   - Guaranteed division by zero, off-by-one slice/index bugs, `None` dereferences, or unhandled async/I/O failures.
2. **Concurrency & Shared State:**
   - Removed locks around shared mutable state or compound operations (`check-then-set`, `read-modify-write`) relying on the CPython GIL.
   - Missing `await` on coroutines or unbounded cache/resource growth.
3. **Security & Secrets:**
   - Hardcoded secrets, unredacted model payload/token logging (including behind debug flags), or relaxed secret sanitization patterns.
   - Secret/signature comparisons using `==`/`!=` instead of `hmac.compare_digest` or `.strip()` without non-empty expected secret guards.
4. **Contract Integrity & Layering:**
   - Architectural boundary inversions (`analysis`, `models`, `state` importing `tools`, `processor`, or `execution`).
   - Breaking signature/return-shape changes without updated callers.
5. **Test Coverage & Regressions:**
   - Tautological/self-mocking tests or missing boundary/failure-path test coverage matching modified logic (reported in `minor_suggestions` at `>= 5` confidence when non-blocking, or `critical_issues` if blocking/tautological).

---

## 2. Verification Scope & Never-Report Rules

* **Mandatory Whole-File & Cross-File Verification:** Inspect modified source files with `read_file` AND verify external callers/imports/tests via `search_files` or 1-hop `read_file` before concluding. Never cite unverified symbols or invent missing imports from a partial diff hunk without checking the full file.
* **Out of Scope (Handled by CI/Hooks):** Formatting, whitespace, quote style, import sorting, and routine style bikeshedding.
* **Late-Round Blocker Narrowing (`round > 2`):** On sync iterations past round 2, omit non-blocking `minor_suggestions` (`[]`) and focus strictly on prior resolutions and critical blockers.
