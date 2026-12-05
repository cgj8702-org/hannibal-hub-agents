# 🤖 Hannibal Hub Agents: Distributed GitHub App Webhook Orchestrator

[![CI PR Gate](https://github.com/cgj8702-org/hannibal-hub-agents/actions/workflows/ci.yml/badge.svg)](https://github.com/cgj8702-org/hannibal-hub-agents/actions/workflows/ci.yml)
[![Hannibal Webhook Agent Deploy](https://github.com/cgj8702-org/hannibal-hub-agents/actions/workflows/deploy.yml/badge.svg)](https://github.com/cgj8702-org/hannibal-hub-agents/actions/workflows/deploy.yml)
[![Python 3.13](https://img.shields.io/badge/python-3.13-blue.svg)](https://www.python.org/downloads/release/python-3130/)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json)](https://github.com/astral-sh/uv)

A unified, event-driven service that handles GitHub webhooks via a serverless router, queues event processing asynchronously using **Google Cloud Pub/Sub**, and runs an agentic workflow powered by **Gemini models**, **Google GenAI**, and **Google ADK** to safely orchestrate code audits, review-thread collaboration, and proactive PR hygiene sweeps.

---

## 🏗️ System Architecture

The orchestrator uses a decoupled, distributed architecture featuring asynchronous event processing, deterministic pre-audits, sandboxed execution, and an ADK review & collaboration engine:

```mermaid
flowchart TD
    GH["GitHub Webhook Event"] -->|"1. HTTPS POST"| Router["Serverless Webhook Router (router/main.py)"]
    Router -->|"Verify HMAC Signature"| Auth["Signature Validator"]
    Router -->|"Quick ACK 202 Accepted"| GH
    Router -->|"Normalize & Enqueue"| Queue[("Google Cloud Pub/Sub")]
    
    Queue -->|"Trigger Pull"| Worker["Background Worker Task (worker.py)"]
    Worker -->|"App Authentication"| Creds["GitHub App JWT / Installation Token"]
    Worker -->|"Instant 👀 Reaction (0-Token)"| GH_React["GitHub Comment Reaction"]
    Worker -->|"Stateless Pre-Review Check"| CIGate["CI Status Gate (review/ci_gate.py)"]
    Worker -->|"Ephemeral Sandbox Setup"| Sandbox["PR Workspace Sandbox (environment/)"]
    Worker -->|"Deterministic Pre-Audit"| PreAudit["Pre-Audit Compiler & Scanners (analysis/pre_audit_compiler.py)"]
    Worker -->|"Audit Claim Check"| Reconcile["Reconciliation & Idempotency (state/)"]
    Worker -->|"Optional Checkpoint Resume"| Resume["Resume Sweep (ENABLE_REVIEW_RESUME=1)"]
    
    Worker -->|"ADK App Runner"| ADKRunner["ADK App & LlmAgent Runner (core/agent_definition.py)"]
    ADKRunner -->|"Coverage Investigation Gate"| Gate{"Modified Files + Cross-File Checked?"}
    Gate -->|"No"| Block["Block Premature Review & Prompt Further Exploration"]
    Gate -->|"Yes"| Policy{"Mutations Allowed by Policy?"}
    Policy -->|"Yes"| Exec["Typed Review Submission (submit_initial_review / submit_sync_review)"]
    Exec -->|"Critic, Grounding & Clamp"| Enforcer["Verdict Enforcer & Calibration (review/review_enforcer.py)"]
    Policy -->|"No / Dry Run"| Log["Log Planned Actions"]
    
    Enforcer -->|"Writeback"| GH_Write["GitHub Comments, Formal Reviews, Issues"]
```

---

## 📁 Repository Structure

```
├── .agents/skills/          # Localized agent operational skills
│   ├── gcloud-logging/      # GCP logging inspection protocol & project matrix
│   └── github-pr-manager/   # End-to-end GitHub PR lifecycle management
├── .github/                 # GitHub workflows, configuration, & maintenance scripts
│   ├── policy.yml           # Branch stale policy & repo governance thresholds
│   ├── scripts/             # GitHub Action automation scripts (sweep_stale_branches.py)
│   └── workflows/           # CI PR gate, deployment, and branch sweep workflows
│       ├── ci.yml           # Automated lint, formatting, typecheck, and test gate
│       ├── deploy.yml       # Automated CI/CD deployment to VM via IAP SSH ($GITHUB_SHA pinned)
│       └── stale-branch-sweep.yml # Scheduled sweep pruning stale merged/closed branches
├── .githooks/pre-commit     # Tracked commit gate (lint, format, typecheck on staged Python)
├── assets/                  # Static assets, vendor rate-limit PDFs (gitignored), & model registries
│   └── registries/          # Gemini model specs and capabilities (gemini_models.json)
├── data/                    # Parsed Free & Paid tier rate-limit JSON reports (auto-generated)
├── dev/                     # Developer tools (model_sync.py, rate_limit_parser.py, fixture recording)
├── docs/                    # Canonical architectural & operational documentation
│   ├── CHECKPOINT_RESUME.md # PR review resume & checkpoint mechanics
│   ├── EVENT_POLICY.md      # Event policy resolution & action gating documentation
│   ├── LOG_SINK_SETUP.md    # Cloud Logging setup and export configuration
│   ├── MODEL_CHAIN.md       # Model fallback chains, tiering, and rate limits
│   ├── review_rules.md      # Review policies, invariants, and scorecard rules
│   └── slash_commands_catalog.md # Supported webhook slash commands & architecture guide
├── scripts/
│   ├── deploy_router.sh     # Cloud Run webhook router build & deployment helper
│   ├── load_secrets.sh      # Load environment variables dynamically from GCP Secret Manager
│   ├── setup_vm_user_service.sh   # VM user-space systemd service setup script
│   ├── hannibal-webhook-agent.service # User-space systemd unit file template
│   ├── ruff-all.sh                # Lint, format, and type-check runner shared with the hook
│   └── install-git-hooks.sh       # Pre-commit hook installer for lint & type validation
├── src/
│   ├── webhook_agent/       # Core Webhook Orchestrator Package (hatchling editable package)
│   │   ├── analysis/        # Pre-audit compiler & scanners (AST, architecture, concurrency, dependency tree, diff filter, lockfile, loop, security, symbol graph, tautology, test impact)
│   │   ├── assets/          # Bundled runtime mirror of registries/gemini_models.json
│   │   ├── core/            # ADK WebhookAgent, App plugins, prompts, execution engine, event policy, sanitizer, & callbacks
│   │   ├── environment/     # Local & ephemeral PR workspace sandboxes (path_under_root containment)
│   │   ├── events/          # Tier-1 webhook normalization, filtering, and routing (event_filter.py, tier1_router.py)
│   │   ├── github/          # GitHub App auth, credentials caching, bot identity, PR context, thread resolver
│   │   ├── models/          # Dynamic model chains, rate limiters, depleted-model registry, secret manager, & factory
│   │   ├── review/          # Typed schemas, hunter/critic calibration, citation grounding, verdict enforcer, AST/CI gates, formatting, & writeback policy
│   │   ├── state/           # Review checkpoints (14d sliding TTL), audit reconciliation, circuit breaker, & idempotency
│   │   ├── telemetry/       # Structured JSON Cloud Logging formatter & context helpers
│   │   ├── tools/           # Model-callable typed tools (GitHub API, typed reviews, search, sandbox AST & diff analysis)
│   │   ├── commands.py      # Slash command parsing helpers
│   │   ├── worker.py        # Pub/Sub subscriber entry point and sequential pull / sweep loop
│   │   ├── processor.py     # Event routing, deduplication, fast-paths, prefetch, & agent delegation
│   │   ├── constants.py     # Centralized infrastructure constants and dynamic env-var defaults
│   │   └── webhook_types.py # Common dataclasses and ActionResult definitions
├── router/                  # Serverless webhook ingress (Cloud Functions / Cloud Run entry point)
│   ├── main.py              # HMAC verify, event classify, normalize, Pub/Sub publish
│   └── requirements.txt     # Router-only deploy dependencies
├── tests/
│   ├── eval/                # Continuous quality evaluation datasets & configs
│   ├── fixtures/            # Sample webhook payloads & review event fixtures
│   └── unit/                # Domain-mirrored unit test suite (analysis, core, environment, events, github, models, review, router, state, tools)
├── main.py                  # Distributed process manager entry point
├── pyproject.toml           # Editable package specification (hatchling build-system) & pytest config
└── README.md                # Repository documentation
```

> **Note:** `router/` is deployed to Google Cloud Run independently of this repository's VM deploy workflow — `.github/workflows/deploy.yml` updates the VM worker, while changes to `router/` are deployed via `scripts/deploy_router.sh`.

---

## ⚡ High-Efficiency Token Optimization & Advanced Features

The project includes built-in strategies to maximize context efficiency, eliminate unnecessary LLM calls, and execute reliable, automated PR reviews:

1. **Deterministic Event Policy Classification**:
   - Scope is classified deterministically by `resolve_event_policy()` (`core/policy.py`) before any model call:
     - `FORMAL_AUDIT`: PR lifecycle events (`pull_request.opened`, `pull_request.synchronize`, `pull_request.ready_for_review`, or `/review` command).
     - `THREAD_COLLAB`: Inline review comment threads from human engineers.
     - `ISSUE_TRIAGE`: Issue opened or commented events.
     - `GENERAL_PAIR_PROGRAMMING`: Conversational engineering discussion on PR/issue threads.
     - `IGNORE`: Own bot events, partner bot non-actionable comments, closed PRs, and suppressed webhook activities.

2. **Ephemeral PR Workspace Sandboxing (`ENABLE_PR_WORKSPACE=1`)**:
   - Clones the PR head commit into an isolated sandbox container with strict `path_under_root` boundary checks, eliminating VM host disk bleed and ensuring `read_file`, `list_dir`, and AST tools inspect the exact commit being reviewed.

3. **Coverage-Aware Mandatory Investigation Gate**:
   - Multi-turn exploration is enforced for all code reviews (single-turn code review bypasses have been removed).
   - `before_tool_callback` blocks `submit_initial_review` until the agent inspects modified source files (`min(len(changed_code), 3)`) via `read_file` **and** runs at least one cross-file verification (`search_files` or reading a related caller/test file).

4. **Typed ADK Review Tools (`submit_initial_review` / `submit_sync_review`)**:
   - Replaces fragile JSON string double-serialization (`review(body: str)`) with direct Pydantic model arguments (`CodeReviewResponse`, `SyncReviewResponse`), leveraging native OpenAPI 3.0 schema generation and argument validation in Google ADK.

5. **Prompt Injection & Mutation Defense**:
   - Gating in `before_tool_callback` and inside tool implementations ensures `create_issue` is strictly restricted to authorized policy modes (`may_create_issue=True`), preventing untrusted comments from triggering arbitrary issue spawning.
   - Review tools (`submit_initial_review`, `submit_sync_review`, `review`) are locked to `FORMAL_AUDIT` mode.

6. **Tier-Aware Model Chains & 503 Failover**:
   - Dynamically cascades models per request using `WEBHOOK_TIER` (`free` vs `paid`) and `gemini_models.json` (covering Gemini 3.x, Gemini 4, and Gemma 4):
     - **Free Tier (`250k` TPM):** Defaults to high-RPD `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite` (`500` RPD), falls back through `gemini-3.7/3.6/3.5-flash` (`20` RPD) and `2.5` models, escalates `/deep` / `/audit` / `/reason` commands to `gemini-3.8-flash`, and token-gates Gemma 4 (`<= 10k` tokens).
     - **Paid Tier (`4M` / `2M` TPM):** Routes formal PR audits to `gemini-3.5-flash` (`2M` TPM / `10k` RPD) and lightweight/heavy-burst fallback through `gemini-3.1-flash-lite` / `gemini-3.5-flash-lite` (`4M` TPM / `150k` RPD), escalating >50k-token diffs to `gemini-3.8-flash` and `/deep` / `/audit` / `/reason` commands to `gemini-2.5-pro`.
   - Quarantines server overload / `503 UNAVAILABLE` errors in a cross-process depleted registry (`120s` cooldown) and advances to the next model in the fallback chain after a brief `0.5s` backoff, while preserving full 429 rate-limit backoff.

7. **Deterministic Pre-Audits, Anti-Rubberstamping Calibration & Reconciliation**:
   - `PreAuditCompiler` (`analysis/pre_audit_compiler.py`) runs concurrent AST, architecture, concurrency, loop-termination, symbol-graph, test-impact, and security scans (catching timing-unsafe `==` / `.strip()` secret comparisons, secret-pattern relaxations, and unredacted payload logging).
   - `review/hunter/`, `review/critic/`, `review/grounding/`, and `review_enforcer.py` validate citations, govern finding confidence, and clamp verdicts mechanically (`calculate_strict_verdict` / `clamp_verdict`) so `FAIL`/`WARN`/`UNKNOWN` scorecards or unverified claims cannot be approved as `APPROVE`.
   - Enforces in-flight audit reconciliation claims (`state/reconciliation.py`) and idempotency checks (`state/review_idempotency.py`) to prevent duplicate reviews across concurrent webhook deliveries.

8. **Stateless CI Gate (`review/ci_gate.py`)**:
   - Defers automatic reviews until the PR head commit has 100% green CI check runs (`REVIEW_WAIT_FOR_CI=1`), preventing wasted tokens on failing builds.

9. **Guarded Programmatic 👀 Reaction**:
   - Immediately adds an `eyes` reaction to user comments and actionable PR events once deduplication locks pass.

10. **Tiered Diff Budget Packing (`analysis/diff_filter.py`)**:
    - Prioritizes diff sections into 3 tiers: source code (tier 0) -> tests (tier 1) -> docs/markdown (tier 2), packing smallest whole files first within each tier.
    - Hunk boundaries are preserved (`_truncate_at_hunk`) and explicit omission notices (`_omission_notice`) alert the model to unreviewed files so audit scores remain grounded.

11. **Automated Stale Branch Sweeper (`.github/workflows/stale-branch-sweep.yml`)**:
    - Weekly scheduled cleanup of remote branches governed by `.github/policy.yml` (7d for merged PRs, 30d for closed PRs, 90d for unmerged orphans). Protective circuit breakers prevent mass accidental deletions.

---

## ⚙️ Configuration & Environment Variables

Key runtime switches and defaults:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `TRIGGER_ALLOWED_ASSOCIATIONS` | `OWNER,MEMBER,COLLABORATOR,CONTRIBUTOR` | Permitted author associations for triggering actions. |
| `TRIGGER_EXEMPT_LOGINS` | `cgj8702,cgj8702-agents,dependabot[bot]` | User/bot logins exempt from author association checks. |
| `ENABLE_PR_WORKSPACE` | `1` | Clone PR head into an ephemeral sandbox workspace for accurate AST and file analysis (`1` = enabled, `0` = disabled). |
| `ALLOW_AUTOMATED_MUTATIONS` | `1` | Master policy gate for automated writeback actions (comments, formal reviews). |
| `REVIEW_WAIT_FOR_CI` | `1` | Hold automatic reviews until every CI check on the PR head commit is green (`1` = enabled, `0` = review immediately). |
| `ENABLE_AUTOMATIC_PR_REVIEWS` | `1` | Review opened/synchronized PRs automatically once CI is green (`0` = require manual `/review` triggers). |
| `AUTO_TRIAGE_NEW_ISSUES` | `0` | Automatically triage newly opened GitHub issues (`1` = enabled, `0` = require explicit trigger). |
| `MAX_AUDITOR_LLM_CALLS` | `15` | Maximum LLM turns/tool-loop calls per ADK runner invocation (`ADK_MAX_LLM_CALLS` fallback). |
| `ENABLE_REVIEW_RESUME` | `0` | Enable periodic background sweep resuming paused review checkpoints (`ENABLE_REVIEW_CHECKPOINT=1` to persist checkpoints). |
| `ENABLE_REVIEW_IDEMPOTENCY` | `0` | Enable Firestore-backed PR review claim deduplication across deliveries (`ENABLE_FIRESTORE_REGISTRY=0` controls durable depleted-model tracking). |
| `REVIEW_RESUME_INTERVAL_SECONDS` | `60` | Interval in seconds between checkpoint resume sweeps. |
| `WEBHOOK_TIER` | `free` | Active model tier (`free` or `paid`), determining Gemini model cascade and API keys. |
| `ENABLE_DYNAMIC_MODEL_ROUTING` | `1` | Enable dynamic cascade routing and depleted model tracking across providers. |
| `MODEL_CALL_TIMEOUT_SECONDS` | `180` | Per-attempt wall-clock timeout in seconds for ADK Gemini model calls (`<= 0` disables). |
| `MODEL_CALL_ATTEMPTS` | `2` | Maximum attempts per model call on timeout before failing over to the next model in the chain. |
| `AUDITOR_THINKING_LEVEL` | `MEDIUM` | Native Gemini 3+ thinking level (`MINIMAL`, `LOW`, `MEDIUM`, `HIGH`) for formal code audits (`AUDITOR_THINKING_BUDGET` applies on Gemini 2.5 fallbacks). |
| `ENABLE_CODERABBIT_AUTO_RESOLVE` | `true` | Automatically resolve stale CodeRabbit bot threads when resolved or ungrounded. |
| `NATIVE_STALE_REVIEW_DISMISSAL_REPOS` | `cgj8702-org/hannibal-hub-agents` | Comma-separated repos permitted to dismiss stale bot reviews on push events. |
| `STRICT_REVIEW_GROUNDING` | `1` | When `1`, downgrade review submissions whose citations cannot be verified against the diff. Set `0` to log only. |
| `LOG_MODEL_THOUGHTS` | `1` | Enable detailed debug logging for model prompts, responses, and token usage in Cloud Logging. |
| `DRY_RUN` | `0` | Log every planned mutation without writing anything back to GitHub. |

---

## 🚀 Getting Started & Development Gate

### 1. Installation
This project uses `uv` for package management and includes an editable `[build-system]` (`hatchling`):

```bash
# Sync dependencies and install the editable package
uv sync

# Install the pre-commit hook (once per clone)
./scripts/install-git-hooks.sh
```

### 2. Lint, Format & Static Type-Checking
The repository enforces clinical code hygiene with zero tolerance for syntax, lint, or type errors:

```bash
# Run Ruff lint, Ruff format, and MyPy type-checking
./scripts/ruff-all.sh
```

### 3. Running Tests
Run tests through `uv` (offline-first; network and Gemini calls are mocked):

```bash
# Run one test file
uv run pytest tests/unit/core/test_callbacks.py

# Run all unit tests
uv run pytest tests/unit

# Run full test suite (matching CI PR Gate)
uv run pytest --tb=short -q
```

---

## 🛠️ Operations & Deployment

### Running the Background Worker Locally
```bash
uv run python main.py
```

### Syncing Model Registries & Quotas
Refresh `gemini_models.json` from live `models.list()` and parse Google AI Studio rate-limit PDFs (`assets/`) into `data/`:

```bash
uv run python dev/model_sync.py pipeline
```

See [docs/MODEL_CHAIN.md](docs/MODEL_CHAIN.md) for tier resolution, fallback order, and quota limits.

### VM Deployment & Service Management
The production worker runs on GCE VM `hannibal-hub-free` in project `chatbot-project-hannibal`:

```bash
# Service status
systemctl --user status hannibal-webhook-agent.service

# Restart service
systemctl --user restart hannibal-webhook-agent.service

# Follow live logs
journalctl --user -u hannibal-webhook-agent.service -f
```

Pushes to `main` touching `src/`, `scripts/`, `main.py`, `pyproject.toml`, `uv.lock`, or `.github/workflows/deploy.yml` automatically trigger [`.github/workflows/deploy.yml`](.github/workflows/deploy.yml) to deploy `$GITHUB_SHA` via IAP SSH and restart `hannibal-webhook-agent.service`.
