#!/usr/bin/env bash
# Load environment variables dynamically from Google Cloud Secret Manager.
# Usage: source scripts/load_secrets.sh

set -euo pipefail

PROJECT_ID="${PUBSUB_PROJECT:-cgj8702-webhook-agent}"

echo "Loading secrets from Secret Manager project [${PROJECT_ID}]..."

# GITHUB_APP_ID and GITHUB_INSTALLATION_ID are GCE VM metadata, NOT secrets.
# They are already defined in .envrc and exposed via the VM metadata server.
# Do NOT override them from Secret Manager — doing so produces empty strings
# that crash int() in processor.py (see GH issue where webhook agent broke
# after commit a073079 added cross-repo RAG_MODE gates).
# Instead, ensure they are available for the worker/processor.
if [ -z "${GITHUB_APP_ID:-}" ]; then
    echo "WARNING: GITHUB_APP_ID not set; expect it from .envrc or VM metadata"
fi
if [ -z "${GITHUB_INSTALLATION_ID:-}" ]; then
    echo "WARNING: GITHUB_INSTALLATION_ID not set; expect it from .envrc or VM metadata"
fi

# --- Secrets that actually belong in Secret Manager ---

# Fetch API keys from Secret Manager by their canonical secret names:
#   - Secret Manager: WEBHOOK_FREE_KEY / WEBHOOK_PAID_KEY
#   - Code reads:     WEBHOOK_FREE_KEY / WEBHOOK_PAID_KEY strictly
export WEBHOOK_FREE_KEY=$(gcloud secrets versions access latest --secret="WEBHOOK_FREE_KEY" --project="${PROJECT_ID}" 2>/dev/null || echo "")
export WEBHOOK_PAID_KEY=$(gcloud secrets versions access latest --secret="WEBHOOK_PAID_KEY" --project="${PROJECT_ID}" 2>/dev/null || echo "")

if [ -z "${WEBHOOK_FREE_KEY}" ] && [ -z "${WEBHOOK_PAID_KEY}" ]; then
    echo "FATAL: Neither WEBHOOK_FREE_KEY nor WEBHOOK_PAID_KEY resolved from Secret Manager" >&2
    exit 1
fi
export WEBHOOK_SECRET=$(gcloud secrets versions access latest --secret="WEBHOOK_SECRET" --project="${PROJECT_ID}")
if [ -z "$WEBHOOK_SECRET" ]; then
    echo "FATAL: WEBHOOK_SECRET resolved to empty from Secret Manager (project=${PROJECT_ID})" >&2
    exit 1
fi

# Save private key to secure user-scoped runtime directory
if [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -d "${XDG_RUNTIME_DIR}" ]; then
    KEYS_DIR="${XDG_RUNTIME_DIR}/hannibal-keys"
elif [ -n "${HOME:-}" ] && [ -d "${HOME}" ]; then
    KEYS_DIR="${HOME}/.local/share/hannibal/keys"
else
    KEYS_DIR="/tmp/hannibal-$(id -u)-keys"
fi
mkdir -p -m 700 "${KEYS_DIR}" && chmod 700 "${KEYS_DIR}"
( umask 077; gcloud secrets versions access latest --secret="GITHUB_PRIVATE_KEY" --project="${PROJECT_ID}" > "${KEYS_DIR}/github-app-private-key.pem" )
chmod 600 "${KEYS_DIR}/github-app-private-key.pem"
export GITHUB_PRIVATE_KEY_PATH="${KEYS_DIR}/github-app-private-key.pem"
export PRIVATE_KEY_PATH="${GITHUB_PRIVATE_KEY_PATH}"

# Fetch cgj8702-agents GitHub token (if configured in Secret Manager)
CGJ8702_AGENTS_TOKEN=$(gcloud secrets versions access latest --secret="CGJ8702_AGENTS_TOKEN" --project="${PROJECT_ID}" 2>/dev/null || echo "")
export CGJ8702_AGENTS_TOKEN

# Fetch webhook-agent service account key for Pub/Sub & Logging auth
( umask 077; gcloud secrets versions access latest --secret="WEBHOOK_AGENT_SA_KEY" --project="${PROJECT_ID}" > "${KEYS_DIR}/webhook-agent-sa-key.json" )
chmod 600 "${KEYS_DIR}/webhook-agent-sa-key.json"
export GOOGLE_APPLICATION_CREDENTIALS="${KEYS_DIR}/webhook-agent-sa-key.json"

export PUBSUB_PROJECT="${PROJECT_ID}"
export PUBSUB_TOPIC="projects/${PROJECT_ID}/topics/webhooks"
export PUBSUB_SUBSCRIPTION="projects/${PROJECT_ID}/subscriptions/webhooks-sub"
export PUBSUB_DEAD_LETTER_TOPIC="projects/${PROJECT_ID}/topics/webhooks-dead-letter"
# Enabled by default: allow automated mutations out of the box.
export ALLOW_AUTOMATED_MUTATIONS="${ALLOW_AUTOMATED_MUTATIONS:-1}"

# --- Firestore persistence gates (service never sources .envrc) ---
# IAM prerequisite: roles/datastore.user for webhook-agent-sa in ${PROJECT_ID}.
export FIRESTORE_PROJECT_ID="${FIRESTORE_PROJECT_ID:-${PROJECT_ID}}"
export ENABLE_REVIEW_IDEMPOTENCY="${ENABLE_REVIEW_IDEMPOTENCY:-1}"
export ENABLE_REVIEW_CHECKPOINT="${ENABLE_REVIEW_CHECKPOINT:-1}"
export ENABLE_REVIEW_RESUME="${ENABLE_REVIEW_RESUME:-1}"
export ENABLE_FIRESTORE_REGISTRY="${ENABLE_FIRESTORE_REGISTRY:-1}"

echo "Secrets loaded into environment memory successfully."