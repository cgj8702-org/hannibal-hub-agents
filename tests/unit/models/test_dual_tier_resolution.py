"""Unit tests for dual-tier key resolution, fast-fail enforcement, and allowed models filtering."""

import pytest

from webhook_agent.models.rate_limiter import (
    get_allowed_models,
    resolve_webhook_api_key,
)

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_resolve_webhook_api_key_fast_fail_missing_free_key(monkeypatch) -> None:
    monkeypatch.setenv("WEBHOOK_TIER", "free")
    monkeypatch.delenv("WEBHOOK_FREE_KEY", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    with pytest.raises(RuntimeError, match="CRITICAL: Missing required secret 'WEBHOOK_FREE_KEY'"):
        resolve_webhook_api_key()


def test_resolve_webhook_api_key_fast_fail_missing_paid_key(monkeypatch) -> None:
    monkeypatch.setenv("WEBHOOK_TIER", "paid")
    monkeypatch.delenv("WEBHOOK_PAID_KEY", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    with pytest.raises(RuntimeError, match="CRITICAL: Missing required secret 'WEBHOOK_PAID_KEY'"):
        resolve_webhook_api_key()


def test_resolve_webhook_api_key_paid_tier_uses_pytest_fallback_under_pytest(monkeypatch) -> None:
    monkeypatch.setenv("WEBHOOK_TIER", "paid")
    monkeypatch.delenv("WEBHOOK_PAID_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "test_key_paid_fallback")
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "test_paid_fallback")

    key, source, tier = resolve_webhook_api_key()
    assert key == "test_key_paid_fallback"
    assert source == "PYTEST_ENVIRONMENT"
    assert tier == "paid"

    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    key2, source2, tier2 = resolve_webhook_api_key()
    assert key2 == "pytest_autokey"
    assert source2 == "PYTEST_ENVIRONMENT"
    assert tier2 == "paid"


def test_get_allowed_models_filters_zero_quota(monkeypatch) -> None:
    monkeypatch.setenv("WEBHOOK_TIER", "free")
    models = get_allowed_models("free")
    assert "gemma-4-31b-it" in models
    assert "gemma-4-26b-a4b-it" in models
    assert "gemini-2.0-flash" not in models
