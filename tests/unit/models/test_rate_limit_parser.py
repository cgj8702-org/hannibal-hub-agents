"""Unit tests for rate limit parser, TPM sorting, and dual-tier registries."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from dev import model_sync
from dev.model_sync import is_eligible_registry_model
from dev.rate_limit_parser import (
    MODEL_MAPPING,
    _parse_pdf_timestamp,
    extract_rate_limit_records,
    extract_tier_entry,
    parse_scaled_value,
    sort_models_by_tpm,
)
from dev.rate_limit_parser import (
    main as run_parser,
)
from webhook_agent.models.rate_limiter import _resolve_registry_path

pytestmark = [pytest.mark.unit, pytest.mark.webhook_agent]


def test_extract_tier_entry_strict_no_fallbacks() -> None:
    """Verify extract_tier_entry returns None for missing/empty input without synthetic fallbacks."""
    assert extract_tier_entry(None) is None
    assert extract_tier_entry({}) is None

    valid_entry = {"RPM": "4K", "TPM": "4M", "RPD": "Unlimited"}
    result = extract_tier_entry(valid_entry)
    assert result == {"rpm": 4000, "tpm": 4000000, "rpd": 1000000.0}

    zero_entry = {"RPM": "0", "TPM": "0", "RPD": "0"}
    assert extract_tier_entry(zero_entry) == {"rpm": 0, "tpm": 0, "rpd": 0.0}


def test_parse_scaled_value() -> None:
    """Verify metric scale parsing for K, M, B, Unlimited, and dashes."""
    assert parse_scaled_value("-") == 0.0
    assert parse_scaled_value(None) == 0.0
    assert parse_scaled_value("15") == 15.0
    assert parse_scaled_value("250K") == 250000.0
    assert parse_scaled_value("4M") == 4000000.0
    assert parse_scaled_value("1B") == 1000000000.0
    assert parse_scaled_value("Unlimited") == 1000000.0


def test_sort_models_by_tpm() -> None:
    """Verify sort_models_by_tpm prioritizes 4M TPM models, then 2M, 1M, 16K, and unrated."""
    models: list[dict[str, Any]] = [
        {
            "name": "models/gemma-4-31b-it",
            "rate_limits": {
                "free": {"rpm": 30, "tpm": 16000, "rpd": 14400.0},
                "paid": {"rpm": 30, "tpm": 16000, "rpd": 14400.0},
            },
        },
        {
            "name": "models/gemini-2.0-flash",
            "rate_limits": {
                "free": {"rpm": 0, "tpm": 0, "rpd": 0.0},
                "paid": {"rpm": 2000, "tpm": 4000000, "rpd": 1000000.0},
            },
        },
        {
            "name": "models/gemini-3-flash-preview",
            "rate_limits": {
                "free": {"rpm": 5, "tpm": 250000, "rpd": 20.0},
                "paid": {"rpm": 1000, "tpm": 2000000, "rpd": 10000.0},
            },
        },
        {
            "name": "models/gemini-2.5-flash-lite",
            "rate_limits": {
                "free": {"rpm": 10, "tpm": 250000, "rpd": 20.0},
                "paid": {"rpm": 4000, "tpm": 4000000, "rpd": 1000000.0},
            },
        },
        {
            "name": "models/gemini-unrated-model",
            "rate_limits": None,
        },
    ]

    sorted_list = sort_models_by_tpm(models)
    names = [m["name"] for m in sorted_list]

    # 4M TPM models must precede 2M, 16K, and unrated models
    assert names[0] == "models/gemini-2.5-flash-lite"  # 4M paid TPM, 250K free TPM
    assert names[1] == "models/gemini-2.0-flash"  # 4M paid TPM, 0 free TPM
    assert names[2] == "models/gemini-3-flash-preview"  # 2M paid TPM
    assert names[3] == "models/gemma-4-31b-it"  # 16K paid TPM
    assert names[4] == "models/gemini-unrated-model"  # Unrated (0 TPM)


def test_extract_rate_limit_records_from_text() -> None:
    """Verify regex extraction from vendor PDF raw string output."""
    raw_sample = """
    Gemini API Rate Limit Tier 1 Docs
    Gemini 2 Flash Text-out models 0 / 2K 0 / 4M 0 / Unlimited 
    Gemini 2 Flash Lite Text-out models 0 / 4K 0 / 4M 0 / Unlimited 
    Gemini 2.5 Flash Lite Text-out models 0 / 4K 0 / 4M 0 / Unlimited 
    Gemma 4 31B Other models 0 / 30 0 / 16K 0 / 14.4K 
    """
    records = extract_rate_limit_records(raw_sample)
    assert "Gemini 2 Flash" in records
    assert records["Gemini 2 Flash"]["RPM"] == "2K"
    assert records["Gemini 2 Flash"]["TPM"] == "4M"
    assert records["Gemini 2 Flash"]["RPD"] == "Unlimited"

    assert "Gemini 2.5 Flash Lite" in records
    assert records["Gemini 2.5 Flash Lite"]["TPM"] == "4M"


def test_parser_end_to_end_artifacts(tmp_path: Path) -> None:
    """Verify running the parser produces data/ tier JSON files and src/ registry sorted by TPM."""
    repo_root = Path(__file__).resolve().parents[3]
    data_dir = repo_root / "data"
    free_json = data_dir / "free_tier_rate_limits.json"
    paid_json = data_dir / "paid_tier_rate_limits.json"
    src_registry = (
        repo_root / "src" / "webhook_agent" / "assets" / "registries" / "gemini_models.json"
    )

    # Run parser directly
    run_parser([])

    # 1. Feature 1: Two separate JSON files in data/
    assert free_json.exists(), "data/free_tier_rate_limits.json must be generated"
    assert paid_json.exists(), "data/paid_tier_rate_limits.json must be generated"

    free_data = json.loads(free_json.read_text(encoding="utf-8"))
    paid_data = json.loads(paid_json.read_text(encoding="utf-8"))
    assert len(free_data) > 0
    assert len(paid_data) > 0

    # Verify sorting in paid_tier_rate_limits.json
    first_paid = next(iter(paid_data.values()))
    assert first_paid["TPM"] == "4M"

    # 2. Feature 2: Combined registry inside src/**
    assert src_registry.exists(), (
        "src/webhook_agent/assets/registries/gemini_models.json must exist"
    )
    registry_data = json.loads(src_registry.read_text(encoding="utf-8"))
    models = registry_data.get("models", [])
    assert len(models) > 0

    # 3. Feature 3: Models in src/ are sorted by TPM
    first_model = models[0]
    first_paid_tpm = first_model.get("rate_limits", {}).get("paid", {}).get("tpm", 0)
    assert first_paid_tpm == 4000000

    # 4. Feature 4: No synthetic fallback for unrated models
    unrated = next((m for m in models if m.get("name") == "models/gemini-flash-latest"), None)
    if unrated:
        assert unrated.get("rate_limits") is None


def test_resolve_registry_path_locates_src_registry() -> None:
    """Verify rate_limiter resolves to src/webhook_agent/assets/registries/gemini_models.json."""
    resolved = _resolve_registry_path()
    assert resolved.exists()
    assert "src/webhook_agent/assets/registries" in str(resolved)


def test_is_eligible_registry_model_filtering() -> None:
    """Verify is_eligible_registry_model filters non-text models and keyword exclusions."""
    valid_model = {
        "name": "models/gemini-2.5-flash",
        "display_name": "Gemini 2.5 Flash",
        "description": "Fast text model",
        "supported_actions": ["generateContent"],
    }
    embedding_model = {
        "name": "models/text-embedding-004",
        "display_name": "Text Embedding 004",
        "description": "Embedding model",
        "supported_actions": ["embedContent"],
    }
    excluded_keyword_model = {
        "name": "models/imagen-3.0-generate-002",
        "display_name": "Imagen 3",
        "description": "Image generation",
        "supported_actions": ["generateContent"],
    }

    assert is_eligible_registry_model(valid_model) is True
    assert is_eligible_registry_model(embedding_model) is False
    assert is_eligible_registry_model(excluded_keyword_model) is False


def test_gemini4_mapping_and_chronological_pdf_ordering(tmp_path: Path) -> None:
    """Verify Gemini 4 models map cleanly and newer PDF header timestamps sort after older ones."""
    assert MODEL_MAPPING["gemini 4 neon"] == "models/gemini-4-neon"
    assert MODEL_MAPPING["gemini 4 hydrogen"] == "models/gemini-4-hydrogen"
    assert MODEL_MAPPING["gemini 4 carbon"] == "models/gemini-4-carbon"

    raw_dec4 = """
    12/4/26, 8:17 PM Rate Limit | Google AI Studio
    Gemini 4 Neon Text-out models 0 / 1K 0 / 2M 0 / Unlimited 
    Gemini 4 Hydrogen Text-out models 0 / 1K 0 / 2M 0 / 10K 
    Gemini 4 Carbon Text-out models 0 / 1K 0 / 2M 0 / Unlimited 
    """
    records = extract_rate_limit_records(raw_dec4)
    assert records["Gemini 4 Neon"] == {
        "Category": "Text-out models",
        "RPM": "1K",
        "TPM": "2M",
        "RPD": "Unlimited",
    }
    assert records["Gemini 4 Hydrogen"]["RPD"] == "10K"
    assert records["Gemini 4 Carbon"]["RPD"] == "Unlimited"

    old_pdf = tmp_path / "free_webhook.pdf"
    new_pdf = tmp_path / "dec_4_free_webhook.pdf"
    old_pdf.write_bytes(b"%PDF-1.4")
    new_pdf.write_bytes(b"%PDF-1.4")
    old_key = _parse_pdf_timestamp("10/26/26, 5:43 PM Rate Limit | Google AI Studio", old_pdf)
    new_key = _parse_pdf_timestamp("12/4/26, 8:16 PM Rate Limit | Google AI Studio", new_pdf)
    assert new_key > old_key


def test_fetch_model_registry_preserves_zero_quota_tiers_and_avoids_churn(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fetch_model_registry must not re-add 0-quota tiers stripped by rate_limit_parser."""
    src_reg = tmp_path / "src" / "webhook_agent" / "assets" / "registries" / "gemini_models.json"
    mirror_reg = tmp_path / "assets" / "registries" / "gemini_models.json"
    src_reg.parent.mkdir(parents=True)
    mirror_reg.parent.mkdir(parents=True)

    initial = {
        "models": [
            {
                "name": "models/gemini-4-neon",
                "version": "3.0",
                "display_name": "Gemini 4 Neon",
                "description": "Gemini 4 Neon",
                "input_token_limit": 1048576,
                "output_token_limit": 65536,
                "supported_actions": ["generateContent"],
                "accessible_tiers": ["paid"],
                "rate_limits": {
                    "free": {"rpm": 0, "tpm": 0, "rpd": 0.0},
                    "paid": {"rpm": 1000, "tpm": 2000000, "rpd": 1000000.0},
                },
            }
        ],
        "updated_at": "2026-12-04T00:00:00+00:00",
    }
    serialized = json.dumps(initial, indent=2)
    src_reg.write_text(serialized, encoding="utf-8")
    mirror_reg.write_text(serialized, encoding="utf-8")

    fake_model = SimpleNamespace(
        name="models/gemini-4-neon",
        version="3.0",
        display_name="Gemini 4 Neon",
        description="Gemini 4 Neon",
        input_token_limit=1048576,
        output_token_limit=65536,
        supported_actions=["generateContent"],
    )

    class _FakeClient:
        def __init__(self, api_key: str) -> None:
            self.models = SimpleNamespace(list=lambda: [fake_model])

    monkeypatch.setattr(model_sync, "TARGET_REGISTRY", str(src_reg))
    monkeypatch.setattr(model_sync, "MIRROR_REGISTRY", str(mirror_reg))
    monkeypatch.setattr(model_sync, "_load_env_if_present", lambda: None)
    monkeypatch.setattr(model_sync, "genai", SimpleNamespace(Client=_FakeClient))
    monkeypatch.setenv("WEBHOOK_FREE_KEY", "fake-free-key")
    monkeypatch.setenv("WEBHOOK_PAID_KEY", "fake-paid-key")

    ok = asyncio.run(model_sync.fetch_model_registry())
    assert ok is True
    assert (
        json.loads(src_reg.read_text(encoding="utf-8"))["updated_at"] == "2026-12-04T00:00:00+00:00"
    )


def test_fetch_model_registry_aborts_on_partial_tier_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fetch_model_registry must return False and preserve existing registry when a tier API call fails."""
    src_reg = tmp_path / "gemini_models.json"
    initial = {"models": [{"name": "models/gemini-3.5-flash"}], "updated_at": "2026-12-04T00:00:00"}
    src_reg.write_text(json.dumps(initial, indent=2), encoding="utf-8")

    class _FailingClient:
        def __init__(self, api_key: str) -> None:
            self.api_key = api_key
            self.models = SimpleNamespace(list=self._list)

        def _list(self) -> list[Any]:
            if self.api_key == "fake-free-key":
                raise RuntimeError("transient 503")
            return []

    monkeypatch.setattr(model_sync, "TARGET_REGISTRY", str(src_reg))
    monkeypatch.setattr(model_sync, "MIRROR_REGISTRY", str(src_reg))
    monkeypatch.setattr(model_sync, "_load_env_if_present", lambda: None)
    monkeypatch.setattr(model_sync, "genai", SimpleNamespace(Client=_FailingClient))
    monkeypatch.setenv("WEBHOOK_FREE_KEY", "fake-free-key")
    monkeypatch.setenv("WEBHOOK_PAID_KEY", "fake-paid-key")

    ok = asyncio.run(model_sync.fetch_model_registry())
    assert ok is False
    assert json.loads(src_reg.read_text(encoding="utf-8")) == initial


def test_agents_model_sync_main_exits_nonzero_on_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Agents CLI entrypoint must exit non-zero when pipeline fails."""

    async def _fail() -> bool:
        return False

    monkeypatch.setattr(model_sync, "_load_env_if_present", lambda: None)
    monkeypatch.setattr(model_sync, "run_pipeline", _fail)
    monkeypatch.setattr("sys.argv", ["model_sync.py", "pipeline"])

    with pytest.raises(SystemExit) as exc_info:
        model_sync.main()

    assert exc_info.value.code == 1


def test_exclusion_keywords_block_unrated_aliases_and_non_text_pdf_rows() -> None:
    """Verify updated exclusions block unrated aliases/media models while keeping active previews."""
    for blocked in (
        "models/gemini-flash-latest",
        "models/gemini-3.1-flash-lite-preview",
        "models/gemini-4-argon",
        "models/genie-4",
        "models/gemini-decision-1",
    ):
        assert (
            is_eligible_registry_model({"name": blocked, "supported_actions": ["generateContent"]})
            is False
        )

    for allowed in (
        "models/gemini-3-flash-preview",
        "models/gemini-3.1-pro-preview",
        "models/gemini-3.1-flash-lite",
        "models/gemini-4-carbon",
        "models/gemini-4-neon",
    ):
        assert (
            is_eligible_registry_model({"name": allowed, "supported_actions": ["generateContent"]})
            is True
        )

    raw_dec7 = """
    Gemini 4 Neon Text-out models 0 / 1K 0 / 2M 0 / Unlimited 
    Gemini 4 Argon Text-out models 0 / 1K 0 / 2M 0 / Unlimited 
    Gemini Omni 1.2 Flash Multi-modal generative models 0 / 8 0 / Unlimited 0 / 40 
    Gemini Nano Banana 2.1 Multi-modal generative models 0 / 100 0 / 200K 0 / 1K 
    Gemini Robotics ER 2 Preview Other models 0 / 1K 0 / 2M 0 / 86.4K 
    Gemini Embedding 1 Other models 0 / 3K 0 / 1M 0 / Unlimited 
    Gemma 4 31B Other models 0 / 30 0 / 16K 0 / 14.4K 
    """
    records = extract_rate_limit_records(raw_dec7)
    assert set(records.keys()) == {"Gemini 4 Neon", "Gemma 4 31B"}


def test_known_model_metadata_does_not_reintroduce_deprecated_models() -> None:
    """Deprecated 2.0/argon entries must not be injected back into gemini_models.json."""
    from dev.rate_limit_parser import KNOWN_MODEL_METADATA

    assert "models/gemini-2.0-flash" not in KNOWN_MODEL_METADATA
    assert "models/gemini-2.0-flash-lite" not in KNOWN_MODEL_METADATA
    assert "models/gemini-4-argon" not in KNOWN_MODEL_METADATA


def test_parse_service_usage_quotas_extracts_free_and_paid_tpm() -> None:
    """Parser must extract Free RPM/TPM/RPD and Paid TPM while ignoring sub-dimensions."""
    from dev import rate_limit_parser as rlp

    metrics = [
        {
            "metric": rlp.FREE_REQUESTS_METRIC,
            "consumerQuotaLimits": [
                {
                    "unit": "1/min/{project}/{model}",
                    "quotaBuckets": [
                        {"dimensions": {"model": "gemini-3.5-flash"}, "effectiveLimit": "5"},
                        {"dimensions": {"model": "gemini-4-neon"}},
                        {
                            "dimensions": {"model": "gemini-3.5-flash", "region": "us-central1"},
                            "effectiveLimit": "99",
                        },
                        {"dimensions": {"model": "gemma-4-31b"}, "effectiveLimit": "30"},
                    ],
                },
                {
                    "unit": "1/d/{project}/{model}",
                    "quotaBuckets": [
                        {"dimensions": {"model": "gemini-3.5-flash"}, "effectiveLimit": "20"},
                        {"dimensions": {"model": "gemini-4-neon"}},
                        {"dimensions": {"model": "gemma-4-31b"}, "effectiveLimit": "-1"},
                    ],
                },
            ],
        },
        {
            "metric": rlp.FREE_TOKENS_METRIC,
            "consumerQuotaLimits": [
                {
                    "unit": "1/min/{project}/{model}",
                    "quotaBuckets": [
                        {"dimensions": {"model": "gemini-3.5-flash"}, "effectiveLimit": "250000"},
                        {"dimensions": {"model": "gemma-4-31b"}, "effectiveLimit": "16000"},
                    ],
                }
            ],
        },
        {
            "metric": rlp.PAID_TOKENS_METRIC,
            "consumerQuotaLimits": [
                {
                    "unit": "1/min/{project}/{model}",
                    "quotaBuckets": [
                        {"dimensions": {"model": "gemini-3.5-flash"}, "effectiveLimit": "2000000"},
                        {"dimensions": {"model": "gemini-4-neon"}, "effectiveLimit": "2000000"},
                        {"dimensions": {"model": "gemma-4-31b"}, "effectiveLimit": "16000"},
                    ],
                }
            ],
        },
    ]

    parsed = rlp.parse_service_usage_quotas(metrics)
    assert parsed["gemini-3.5-flash"] == {
        "free": {"rpm": 5, "tpm": 250_000, "rpd": 20.0},
        "paid_tpm": 2_000_000,
    }
    assert parsed["gemini-4-neon"] == {
        "free": {"rpm": 0, "tpm": 0, "rpd": 0.0},
        "paid_tpm": 2_000_000,
    }
    assert parsed["gemma-4-31b"] == {
        "free": {"rpm": 30, "tpm": 16_000, "rpd": 1_000_000.0},
        "paid_tpm": 16_000,
    }


def test_apply_service_usage_quotas_merges_and_preserves_paid_pdf_limits() -> None:
    """Service Usage sync must update free + paid.tpm while preserving PDF paid rpm/rpd."""
    from dev import rate_limit_parser as rlp

    registry = {
        "models": [
            {
                "name": "models/gemini-3.5-flash",
                "accessible_tiers": ["free", "paid"],
                "rate_limits": {
                    "free": {"rpm": 2, "tpm": 100_000, "rpd": 10.0},
                    "paid": {"rpm": 1000, "tpm": 1_000_000, "rpd": 10_000.0},
                },
            },
            {
                "name": "models/gemini-3-flash-preview",
                "accessible_tiers": ["free", "paid"],
                "rate_limits": {},
            },
            {
                "name": "models/gemini-4-neon",
                "accessible_tiers": ["free", "paid"],
                "rate_limits": {},
            },
            {
                "name": "models/gemma-4-31b-it",
                "accessible_tiers": ["free", "paid"],
                "rate_limits": {},
            },
        ]
    }
    quotas = {
        "gemini-3.5-flash": {
            "free": {"rpm": 5, "tpm": 250_000, "rpd": 20.0},
            "paid_tpm": 2_000_000,
        },
        "gemini-3-flash": {
            "free": {"rpm": 5, "tpm": 250_000, "rpd": 20.0},
            "paid_tpm": 2_000_000,
        },
        "gemini-4-neon": {
            "free": {"rpm": 0, "tpm": 0, "rpd": 0.0},
            "paid_tpm": 2_000_000,
        },
        "gemma-4-31b": {
            "free": {"rpm": 30, "tpm": 16_000, "rpd": 14_400.0},
            "paid_tpm": 16_000,
        },
    }

    updated, changed = rlp.apply_service_usage_quotas(registry, quotas)
    assert changed is True
    by_name = {m["name"]: m for m in updated["models"]}

    assert by_name["models/gemini-3.5-flash"]["rate_limits"] == {
        "free": {"rpm": 5, "tpm": 250_000, "rpd": 20.0},
        "paid": {"rpm": 1000, "tpm": 2_000_000, "rpd": 10_000.0},
    }
    assert by_name["models/gemini-3-flash-preview"]["rate_limits"] == {
        "free": {"rpm": 5, "tpm": 250_000, "rpd": 20.0},
        "paid": {"tpm": 2_000_000},
    }
    assert by_name["models/gemini-4-neon"]["accessible_tiers"] == ["paid"]
    assert by_name["models/gemini-4-neon"]["rate_limits"]["paid"] == {"tpm": 2_000_000}
    assert by_name["models/gemma-4-31b-it"]["rate_limits"]["paid"] == {"tpm": 16_000}

    _, changed_again = rlp.apply_service_usage_quotas(updated, quotas)
    assert changed_again is False


def test_sync_service_usage_quotas_writes_src_and_mirror_and_handles_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """sync_service_usage_quotas degrades cleanly without ADC, syncs mirror, and fails on errors."""
    from dev import rate_limit_parser as rlp

    src_reg = tmp_path / "src" / "webhook_agent" / "assets" / "registries" / "gemini_models.json"
    mirror_reg = tmp_path / "assets" / "registries" / "gemini_models.json"
    src_reg.parent.mkdir(parents=True)
    mirror_reg.parent.mkdir(parents=True)

    initial_raw = json.dumps(
        {
            "models": [
                {
                    "name": "models/gemini-4-neon",
                    "accessible_tiers": ["free", "paid"],
                    "rate_limits": {},
                }
            ]
        },
        indent=2,
    )
    src_reg.write_text(initial_raw, encoding="utf-8")
    mirror_reg.write_text(initial_raw, encoding="utf-8")

    monkeypatch.setattr(rlp, "fetch_service_usage_quotas", lambda project_id=None: None)
    assert rlp.sync_service_usage_quotas(root_dir=tmp_path) is True

    sample_quotas = {
        "gemini-4-neon": {
            "free": {"rpm": 0, "tpm": 0, "rpd": 0.0},
            "paid_tpm": 2_000_000,
        }
    }
    monkeypatch.setattr(rlp, "fetch_service_usage_quotas", lambda project_id=None: sample_quotas)
    assert rlp.sync_service_usage_quotas(root_dir=tmp_path) is True
    assert src_reg.read_text(encoding="utf-8") == mirror_reg.read_text(encoding="utf-8")
    saved = json.loads(src_reg.read_text(encoding="utf-8"))
    assert saved["models"][0]["rate_limits"]["paid"] == {"tpm": 2_000_000}

    def _boom(project_id: str | None = None) -> dict[str, Any]:
        raise RuntimeError("http 403")

    monkeypatch.setattr(rlp, "fetch_service_usage_quotas", _boom)
    assert rlp.sync_service_usage_quotas(root_dir=tmp_path) is False


def test_should_include_tier_and_pipeline_failure_propagation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Partial paid TPM keeps paid accessible while Service Usage or parser errors fail pipeline."""
    from dev import rate_limit_parser as rlp

    assert model_sync._should_include_tier("paid", {"paid": {"tpm": 2_000_000}}) is True
    assert (
        model_sync._should_include_tier("paid", {"paid": {"rpm": 1000, "tpm": 2_000_000}}) is True
    )
    assert (
        model_sync._should_include_tier("free", {"free": {"rpm": 0, "tpm": 0, "rpd": 0.0}}) is False
    )
    assert (
        model_sync._should_include_tier("free", {"free": {"rpm": 0, "tpm": 250_000, "rpd": 10.0}})
        is False
    )

    async def _ok() -> bool:
        return True

    monkeypatch.setattr(model_sync, "fetch_model_registry", _ok)
    monkeypatch.setattr(rlp, "main", lambda _args: None)
    monkeypatch.setattr(rlp, "sync_service_usage_quotas", lambda: False)
    assert asyncio.run(model_sync.run_pipeline()) is False

    def _boom(_args: list[str]) -> None:
        raise RuntimeError("corrupt pdf")

    monkeypatch.setattr(rlp, "main", _boom)
    assert asyncio.run(model_sync.run_pipeline()) is False
