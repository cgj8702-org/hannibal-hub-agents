"""Unit tests for depletion classification in Firestore and Simple DepletedModelRegistry."""

import pytest

from webhook_agent.models.depleted_registry import FirestoreDepletedModelRegistry
from webhook_agent.models.model_chain import DepletedModelRegistry

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent, pytest.mark.firestore]


@pytest.fixture(autouse=True)
def _pin_free_tier(monkeypatch: pytest.MonkeyPatch) -> None:
    """Depletion doc IDs are tier-prefixed; pin the tier so expected keys are stable."""
    monkeypatch.setenv("WEBHOOK_TIER", "free")


class Fake503Error(Exception):
    def __init__(self, message: str = "This model is currently experiencing high demand.") -> None:
        super().__init__(f"503 UNAVAILABLE. {message}")


class FakeWrapperError(Exception):
    pass


def test_firestore_registry_classifies_503_high_demand() -> None:
    registry = FirestoreDepletedModelRegistry()
    registry._db = None  # in-memory mode

    err = Fake503Error()
    registry.mark_depleted("gemini-3.5-flash-lite", error=err)

    assert "free_gemini-3.5-flash-lite" in registry._local_depleted
    _, cooldown = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert cooldown == 120.0


def test_firestore_registry_unwraps_nested_503_exception() -> None:
    registry = FirestoreDepletedModelRegistry()
    registry._db = None

    cause = Fake503Error()
    wrapped = FakeWrapperError("Dynamic node webhook_agent failed")
    wrapped.__cause__ = cause

    registry.mark_depleted("gemma-4-31b-it", error=wrapped)

    assert "free_gemma-4-31b-it" in registry._local_depleted
    _, cooldown = registry._local_depleted["free_gemma-4-31b-it"]
    assert cooldown == 120.0


def test_firestore_registry_classifies_generic_429() -> None:
    registry = FirestoreDepletedModelRegistry()
    registry._db = None

    err = Exception("429 RESOURCE_EXHAUSTED: quota limit reached")
    registry.mark_depleted("gemini-3.5-flash-lite", error=err)

    _, cooldown = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert cooldown == 60.0


def test_firestore_registry_classifies_rpd() -> None:
    registry = FirestoreDepletedModelRegistry()
    registry._db = None

    err = Exception("Quota exceeded: RequestsPerDay exceeded")
    registry.mark_depleted("gemini-2.5-flash", error=err)

    _, cooldown = registry._local_depleted["free_gemini-2.5-flash"]
    assert cooldown == 86400.0


def test_simple_registry_classifies_nested_503() -> None:
    registry = DepletedModelRegistry()

    cause = Fake503Error()
    wrapped = FakeWrapperError("Node execution failed")
    wrapped.__context__ = cause

    registry.mark_depleted("gemma-4-26b-a4b-it", error=wrapped)

    assert "free_gemma-4-26b-a4b-it" in registry._depleted
    _, cooldown = registry._depleted["free_gemma-4-26b-a4b-it"]
    assert cooldown == 120.0


def test_firestore_registry_classifies_tpm_with_retry_delay() -> None:
    from google.genai.errors import ClientError

    registry = FirestoreDepletedModelRegistry()
    registry._db = None

    tpm_json = {
        "error": {
            "code": 429,
            "message": "Quota exceeded for input tokens",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [
                        {
                            "quotaId": "GenerateContentInputTokensPerModelPerMinute-FreeTier",
                            "quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count",
                        }
                    ],
                },
                {
                    "@type": "type.googleapis.com/google.rpc.RetryInfo",
                    "retryDelay": "54.5s",
                },
            ],
        }
    }
    err = ClientError(code=429, response_json=tpm_json)
    registry.mark_depleted("gemini-3.5-flash-lite", error=err)

    _, cooldown = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert cooldown == 54.5


def test_firestore_registry_init_failure_falls_back_to_local_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    monkeypatch.setenv("ENABLE_FIRESTORE_REGISTRY", "true")
    monkeypatch.setenv("GCP_PROJECT_ID", "test-project")

    registry = FirestoreDepletedModelRegistry()
    with patch(
        "webhook_agent.models.depleted_registry.firestore.Client",
        side_effect=RuntimeError("GCP Auth failed"),
    ):
        db = registry._get_db()
        assert db is None
        assert registry._initialized is True
        # Local memory fallback still functions
        registry.mark_depleted("gemini-3.5-flash-lite")
        assert registry.is_depleted("gemini-3.5-flash-lite") is True


def test_firestore_registry_debounces_rapid_duplicate_calls() -> None:
    from unittest.mock import MagicMock

    registry = FirestoreDepletedModelRegistry()
    mock_db = MagicMock()
    registry._db = mock_db
    registry._initialized = True

    err = Exception("429 RESOURCE_EXHAUSTED: quota limit reached")

    # First call: writes to local memory and Firestore
    registry.mark_depleted("gemini-3.5-flash-lite", error=err)
    assert mock_db.collection().document().set.call_count == 1
    first_ts, first_cooldown = registry._local_depleted["free_gemini-3.5-flash-lite"]

    # Second call immediately after: should be debounced
    registry.mark_depleted("gemini-3.5-flash-lite", error=err)
    assert mock_db.collection().document().set.call_count == 1
    second_ts, second_cooldown = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert first_ts == second_ts
    assert first_cooldown == second_cooldown


def test_firestore_registry_updates_when_cooldown_extended() -> None:
    from unittest.mock import MagicMock

    registry = FirestoreDepletedModelRegistry()
    mock_db = MagicMock()
    registry._db = mock_db
    registry._initialized = True

    tpm_err = Exception("429 RESOURCE_EXHAUSTED: quota limit reached")
    rpd_err = Exception("Quota exceeded: RequestsPerDay exceeded")

    # First call: TPM (60s)
    registry.mark_depleted("gemini-3.5-flash-lite", error=tpm_err)
    assert mock_db.collection().document().set.call_count == 1
    _, cooldown1 = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert cooldown1 == 60.0

    # Second call: RPD (86400s) extends cooldown, must NOT be debounced
    registry.mark_depleted("gemini-3.5-flash-lite", error=rpd_err)
    assert mock_db.collection().document().set.call_count == 2
    _, cooldown2 = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert cooldown2 == 86400.0


def test_mark_depleted_none_error_preserves_existing_shorter_cooldown() -> None:
    """Passing error=None must not overwrite an active 60s depletion with the 1h default."""
    from unittest.mock import MagicMock

    registry = FirestoreDepletedModelRegistry()
    mock_db = MagicMock()
    registry._db = mock_db
    registry._initialized = True

    rpm_err = Exception("429 RESOURCE_EXHAUSTED: PerMinute quota exceeded")
    registry.mark_depleted("gemini-3.5-flash-lite", error=rpm_err)
    assert mock_db.collection().document().set.call_count == 1
    first_ts, first_cooldown = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert first_cooldown == 60.0

    # Circuit breaker cascades with error=None; active 60s cooldown must remain intact.
    registry.mark_depleted("gemini-3.5-flash-lite", error=None)
    assert mock_db.collection().document().set.call_count == 1
    second_ts, second_cooldown = registry._local_depleted["free_gemini-3.5-flash-lite"]
    assert second_ts == first_ts
    assert second_cooldown == 60.0
