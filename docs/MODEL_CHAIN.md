# Model Chain Architecture & Dual-Tier Rate Limit Registry

This document details the model fallback chain and comparative rate limit quotas (Free Tier vs Paid Tier) enforced by `RPMWaiter` and `WebhookAgent` in `hannibal-hub-agents`.

---

## 🎯 Active Tier Resolution Cascade

The active tier is resolved dynamically via `_resolve_tier()` in `src/webhook_agent/models/rate_limiter.py`:

1. **Explicit Environment Variable**: `WEBHOOK_TIER` (`"free"` or `"paid"`).
2. **GCE VM Instance Metadata**: `instance/attributes/WEBHOOK_TIER` (read with 30s cache).
3. **Dynamic Firestore Configuration**: `system_config/runtime -> WEBHOOK_TIER` (read with 30s cache).
4. **Strict Baseline Default**: `"free"`.

API keys are resolved strictly based on active tier (`WEBHOOK_FREE_KEY` vs `WEBHOOK_PAID_KEY`) with automatic fallback to GCP Secret Manager.

---

## 🔄 Dynamic Model Fallback Chains

When rate limit errors (`429 RESOURCE_EXHAUSTED`), quota depletion, single-request TPM ceiling breaches, or transient server errors (`503 UNAVAILABLE`) occur, `WebhookAgent._advance_model_chain()` dynamically transitions `self._code_auditor.model` and `self._conversational_agent.model` to the next available tier model. `InMemorySessionService` maintains full conversation state and history across model transitions.

### 🟢 Free Tier Chain (TPM & RPD Optimized)

Default primary model for **formal code reviews**: `gemini-3.7-flash` (cascading through `gemini-3.6-flash` and `gemini-3.5-flash` before falling back to `-lite` models). Docs-only PRs, conversational pings, and routine lifecycle events default to `gemini-3.5-flash-lite` / `gemini-3.1-flash-lite` (can be overridden via `PRIMARY_MODEL` / `GEMMA_MODEL` / `LIGHTWEIGHT_MODEL`).

All Gemini models below provide **250,000 TPM**, allowing full multi-file PR reviews and AST dossiers without token truncation. Gemma models provide massive daily request budgets (14,400 RPD) but are strictly token-gated to payloads ≤ 10,000 tokens due to their 16k TPM ceiling.

| Review Priority | Model | Free Tier RPM | Free Tier TPM | Free Tier RPD | Role |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **Review #1** | `gemini-3.7-flash` | 5 | 250,000 | 20 | Primary formal code auditor |
| **Review #2** | `gemini-3.6-flash` | 5 | 250,000 | 20 | Secondary Flash audit fallback |
| **Review #3** | `gemini-3.5-flash` | 5 | 250,000 | 20 | Tertiary Flash audit fallback |
| **Fallback / Triage #1** | `gemini-3.5-flash-lite` | 15 | 250,000 | 500 | Docs/lifecycle primary & RPD fallback |
| **Fallback / Triage #2** | `gemini-3.1-flash-lite` | 15 | 250,000 | 500 | Secondary high-RPD fallback |
| **Deep (`/deep`)** | `gemini-3.8-flash` | 5 | 250,000 | 20 | Explicit deep reasoning escalation |
| **Token-Gated** | `gemma-4-31b-it` | 30 | ⚠️ 16,000 | 14,400 | Fallback (payloads ≤ 10k tokens) |
| **Token-Gated** | `gemma-4-26b-a4b-it` | 30 | ⚠️ 16,000 | 14,400 | Backup (payloads ≤ 10k tokens) |

### 💳 Paid Tier Chain (3.x High-Bandwidth & 4M TPM Token Expansion)

Default primary model for code reviews: `gemini-3.5-flash` (can be overridden via `PRIMARY_MODEL` / `GEMMA_MODEL` env vars, or escalated to `gemini-3.8-flash` on heavy diffs / `gemini-2.5-pro` via `/deep`, `/audit`, `/reason`, or `/model`). Routine non-PR events default to `gemini-3.5-flash-lite`.

Optimized for high-throughput with massive 4,000,000 TPM and **Unlimited RPD**, removing diff and payload truncation boundaries:
- **Unshackled Context Window**: Up to 1,000,000 input tokens on paid tier.
- **Uncapped Diff Ingestion**: 5MB diff byte budget (effectively uncapped) eliminating `[... remaining files truncated ...]` omissions.
- **Full File Ingestion**: Ingests complete modified file contents alongside diffs for context-grounded verification.
- **High-Throughput Parallel Audits**: Runs concurrent static analysis passes (symbol impact, test coverage, security scans) concurrently.

| Step | Model | Paid Tier RPM | Paid Tier TPM | Paid Tier RPD | Role |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **0** | `gemini-3.1-flash-lite` | 4,000 | 4,000,000 | **Unlimited** | Default primary workhorse |
| **1** | `gemini-3.5-flash-lite` | 4,000 | 4,000,000 | **Unlimited** | Secondary fallback |
| **2** | `gemini-3.5-flash` | 1,000 | 2,000,000 | 10,000 | Tertiary fallback |
| **3** | `gemini-3.6-flash` | 1,000 | 2,000,000 | 10,000 | Quaternary fallback |
| **4** | `gemini-3.7-flash` | 1,000 | 2,000,000 | 10,000 | Quinary fallback |

---

## ⚡ Fast Failover & Depletion Registry

- **TPM Ceiling Fast-Fail**: Single-request payloads exceeding a model's TPM ceiling (e.g., >16k on Gemma) trigger an immediate `0.5s` fast-fail in `RPMWaiter` rather than burning 60s sleep delays or throwing live API 429 errors.
- **503 Instant Failover**: High-demand server spikes trigger an immediate `0.5s` failover to the next tier model rather than burning lengthy exponential backoffs.
- **Durable Depletion Tracking**: `_DEPLETED_MODEL_REGISTRY` registers depleted models into Firestore (with in-memory fallback) to ensure single runs do not recycle failed models during cooldowns.
- **Zero-Quota Fast-Fail**: Models with `0` RPM/RPD on the active tier trigger an immediate fast-fail (`ValueError`) in `RPMWaiter` to prevent delayed fallback retries.
