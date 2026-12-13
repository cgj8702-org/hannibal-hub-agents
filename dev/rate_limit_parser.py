"""Rate Limit PDF Parser & Dual-Tier Generator for Hannibal Hub Agents.

Parses vendor PDFs into 'free' or 'paid' tier reports, saves individual tier JSON files
in data/, combines them into a unified model registry within src/**, sorts models by TPM,
and injects zero synthetic fallbacks for missing models.
"""

from __future__ import annotations

import argparse
import copy
import importlib
import json
import logging
import os
import re
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx

try:
    import google.auth
    from google.auth.exceptions import DefaultCredentialsError
    from google.auth.transport.requests import Request as GoogleAuthRequest
except ImportError:
    google: Any = None  # type: ignore[no-redef]
    DefaultCredentialsError = Exception  # type: ignore[assignment, misc]
    GoogleAuthRequest = None  # type: ignore[assignment, misc]

try:
    import pdfplumber
except ImportError:
    pdfplumber: Any = None  # type: ignore[no-redef]

try:
    import pypdf
except ImportError:
    pypdf: Any = None  # type: ignore[no-redef]

logger = logging.getLogger("rate_limit_parser")
logger.setLevel(logging.INFO)
if not any(type(handler) is logging.StreamHandler for handler in logger.handlers):
    _console_handler = logging.StreamHandler(sys.stderr)
    _console_handler.setLevel(logging.INFO)
    _console_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s - %(message)s")
    )
    logger.addHandler(_console_handler)

SERVICE_USAGE_QUOTA_URL = (
    "https://serviceusage.googleapis.com/v1beta1/projects/{project}"
    "/services/generativelanguage.googleapis.com/consumerQuotaMetrics"
)
FREE_REQUESTS_METRIC = "generativelanguage.googleapis.com/generate_content_free_tier_requests"
FREE_TOKENS_METRIC = (
    "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count"
)
PAID_TOKENS_METRIC = (
    "generativelanguage.googleapis.com/generate_content_paid_tier_input_token_count"
)

MODEL_RATE_LIMIT_OVERRIDES: dict[str, str] = {
    "gemini 3.5 flash lite": "models/gemini-3.5-flash-lite",
    "gemini-3.5-flash-lite": "models/gemini-3.5-flash-lite",
    "gemini 3.1 flash lite": "models/gemini-3.1-flash-lite",
    "gemini-3.1-flash-lite": "models/gemini-3.1-flash-lite",
    "gemini 3.1 pro": "models/gemini-3.1-pro-preview",
    "gemini-3.1-pro": "models/gemini-3.1-pro-preview",
    "gemini 3 flash": "models/gemini-3-flash-preview",
    "gemini-3-flash": "models/gemini-3-flash-preview",
    "gemma 4 31b": "models/gemma-4-31b-it",
    "gemma-4-31b": "models/gemma-4-31b-it",
    "gemma 4 26b": "models/gemma-4-26b-a4b-it",
    "gemma-4-26b": "models/gemma-4-26b-a4b-it",
}

MODEL_MAPPING = {
    "gemini 4 neon": "models/gemini-4-neon",
    "gemini 4 hydrogen": "models/gemini-4-hydrogen",
    "gemini 4 carbon": "models/gemini-4-carbon",
    "gemini 3.8 flash": "models/gemini-3.8-flash",
    "gemini 3.7 flash": "models/gemini-3.7-flash",
    "gemini 3.6 flash": "models/gemini-3.6-flash",
    "gemini 3.5 flash": "models/gemini-3.5-flash",
    "gemini 3.5 flash lite": "models/gemini-3.5-flash-lite",
    "gemini 3.1 flash lite": "models/gemini-3.1-flash-lite",
    "gemini 3.1 pro": "models/gemini-3.1-pro-preview",
    "gemini 3 flash": "models/gemini-3-flash-preview",
    "gemini 2.5 flash": "models/gemini-2.5-flash",
    "gemini 2.5 flash lite": "models/gemini-2.5-flash-lite",
    "gemini 2.5 pro": "models/gemini-2.5-pro",
    "gemini 2 flash": "models/gemini-2.0-flash",
    "gemini 2.0 flash": "models/gemini-2.0-flash",
    "gemini 2 flash lite": "models/gemini-2.0-flash-lite",
    "gemini 2.0 flash lite": "models/gemini-2.0-flash-lite",
    "gemma 4 31b": "models/gemma-4-31b-it",
    "gemma 4 26b": "models/gemma-4-26b-a4b-it",
}

KNOWN_MODEL_METADATA: dict[str, dict[str, Any]] = {}


def parse_pdf_text(pdf_path: Path) -> str:
    """Extract raw text from PDF file using pdfplumber or pypdf."""
    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    text = ""
    if pdfplumber:
        try:
            with pdfplumber.open(pdf_path) as pdf:
                text = "\n".join(page.extract_text() or "" for page in pdf.pages)
        except Exception as e:
            logger.warning("pdfplumber failed for %s: %s", pdf_path, e)

    if not text and pypdf:
        try:
            reader = pypdf.PdfReader(str(pdf_path))
            text = "\n".join(page.extract_text() or "" for page in reader.pages)
        except Exception as e:
            logger.error("pypdf failed for %s: %s", pdf_path, e)

    return text


def extract_project_name(raw_text: str) -> str:
    """Extract project name from Google AI Studio PDF text."""
    match = re.search(
        r"Project\s+([A-Za-z0-9\s\-_]+?)(?:\s*|\s+Time Range|\n|$)",
        raw_text,
        re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()
    return ""


def is_webhook_project_pdf(raw_text: str) -> bool:
    """Verify if PDF header/footer matches the Webhook Agent project IDs from envrc or keywords."""
    free_proj = os.environ.get("WEBHOOK_FREE_PROJECT", "gen-lang-client-0615466973").lower()
    paid_proj = os.environ.get("WEBHOOK_PAID_PROJECT", "cgj8702-webhook-agent").lower()
    chatbot_paid = os.environ.get("CHATBOT_PAID_PROJECT", "chatbot-project-hannibal").lower()
    chatbot_free = os.environ.get("CHATBOT_FREE_PROJECT", "gen-lang-client-0035989819").lower()

    text_lower = raw_text.lower()

    if (free_proj and free_proj in text_lower) or (paid_proj and paid_proj in text_lower):
        return True

    if (chatbot_paid and chatbot_paid in text_lower) or (
        chatbot_free and chatbot_free in text_lower
    ):
        return False

    project_name = extract_project_name(raw_text).lower()
    return not ("chatbot" in project_name and "webhook" not in project_name)


def classify_pdf(raw_text: str, filename: str = "") -> str:
    """Determine if PDF text/filename represents a 'paid' tier (Tier 1+) or 'free' tier document."""
    free_proj = os.environ.get("WEBHOOK_FREE_PROJECT", "gen-lang-client-0615466973").lower()
    paid_proj = os.environ.get("WEBHOOK_PAID_PROJECT", "cgj8702-webhook-agent").lower()

    combined = (raw_text + " " + filename).lower()

    if paid_proj and paid_proj in combined:
        return "paid"
    if free_proj and free_proj in combined:
        return "free"

    if "free tier" in combined or "free" in filename.lower() or "tier 0" in combined:
        return "free"
    if (
        "paid" in filename.lower()
        or "tier 1" in combined
        or "tier 2" in combined
        or "pay-as-you-go" in combined
    ):
        return "paid"
    return "free"


def parse_scaled_value(val: Any) -> float:
    """Parse numerical values with scale factor (K, M, B) or Unlimited."""
    if not val or val == "-":
        return 0.0
    val_str = str(val).strip().upper()
    if val_str == "UNLIMITED":
        return 1000000.0
    multiplier = 1.0
    if val_str.endswith("K"):
        multiplier = 1000.0
        val_str = val_str[:-1]
    elif val_str.endswith("M"):
        multiplier = 1000000.0
        val_str = val_str[:-1]
    elif val_str.endswith("B"):
        multiplier = 1000000000.0
        val_str = val_str[:-1]
    try:
        return float(val_str.replace(",", "")) * multiplier
    except ValueError:
        return 0.0


def extract_tier_entry(entry_data: dict[str, Any] | None) -> dict[str, float | int] | None:
    """Extract numeric rpm, tpm, and rpd from raw parsed tier entry dictionary.

    Returns None if entry_data is missing, strictly avoiding synthetic fallback injection.
    """
    if not entry_data:
        return None
    return {
        "rpm": int(parse_scaled_value(entry_data.get("RPM", "0"))),
        "tpm": int(parse_scaled_value(entry_data.get("TPM", "0"))),
        "rpd": parse_scaled_value(entry_data.get("RPD", "0")),
    }


def _resolve_exclusion_keywords() -> list[str]:
    """Load active exclusion keywords from dev.model_sync with a safe fallback."""
    for mod_name in ("dev.model_sync", "model_sync"):
        try:
            mod = importlib.import_module(mod_name)
            return list(mod._get_exclusion_keywords())
        except ImportError:
            continue
    return [
        "image",
        "imagen",
        "lyria",
        "veo",
        "live",
        "computer",
        "robot",
        "tts",
        "tools",
        "embedding",
        "audio",
        "transcribe",
        "speech",
        "music",
        "antigravity",
        "deep-research",
        "banana",
        "omni",
        "nano",
        "genie",
        "decision",
        "latest",
        "gemini-3.1-flash-lite-preview",
        "argon",
    ]


def extract_rate_limit_records(full_text: str) -> dict[str, dict[str, str]]:
    """Parse raw text into structured rate limit dictionaries by model display name."""
    pattern = re.compile(
        r"(?:Spend\s+)?(Gemini[\w\.\s\-]+?|Gemma[\w\.\s\-]+?)\s+(Text-out models|Other models|Multi-modal generative models)\s+[\d\.\,KMB]+\s*/\s*([\d\.\,KMB]+|Unlimited|-)\s+[\d\.\,KMB]+\s*/\s*([\d\.\,KMB]+|Unlimited|-)\s+[\d\.\,KMB]+\s*/\s*([\d\.\,KMB]+|Unlimited|-)",
        re.IGNORECASE,
    )
    excluded_keywords = _resolve_exclusion_keywords()
    records: dict[str, dict[str, str]] = {}
    for match in pattern.finditer(full_text):
        raw_name, category, rpm_lim, tpm_lim, rpd_lim = match.groups()
        name_clean = re.sub(
            r"^(?:spend\s+|changelog[^\w\s]*\s*|\n)+", "", raw_name.strip(), flags=re.IGNORECASE
        ).strip()
        if category == "Multi-modal generative models" and "TTS" in name_clean:
            continue
        name_lower = name_clean.lower()
        if any(kw in name_lower for kw in excluded_keywords):
            continue
        records[name_clean] = {
            "Category": category,
            "RPM": rpm_lim,
            "TPM": tpm_lim,
            "RPD": rpd_lim,
        }
    return records


def _parse_pdf_timestamp(raw_text: str, pdf_path: Path) -> tuple[float, str]:
    """Return a chronological sort key (timestamp, filename) so newer PDFs override older ones."""
    match = re.search(
        r"(\d{1,2}/\d{1,2}/\d{2,4},\s*\d{1,2}:\d{2}\s*(?:AM|PM))",
        raw_text,
        re.IGNORECASE,
    )
    if match:
        stamp_str = " ".join(match.group(1).upper().split())
        for fmt in ("%m/%d/%y, %I:%M %p", "%m/%d/%Y, %I:%M %p"):
            try:
                return (datetime.strptime(stamp_str, fmt).timestamp(), pdf_path.name)
            except ValueError:
                continue
    try:
        return (pdf_path.stat().st_mtime, pdf_path.name)
    except OSError:
        return (0.0, pdf_path.name)


def _parse_pdf_file_with_sort_key(
    pdf_path: Path,
) -> tuple[tuple[float, str], str, dict[str, dict[str, str]]]:
    """Parse tier, rate limits, and chronological sort key from a single PDF read."""
    full_text = parse_pdf_text(pdf_path)
    sort_key = _parse_pdf_timestamp(full_text, pdf_path)
    tier = classify_pdf(full_text, filename=pdf_path.name)

    if not is_webhook_project_pdf(full_text):
        logger.info("Skipping non-webhook PDF document: %s", pdf_path.name)
        return sort_key, tier, {}

    records = extract_rate_limit_records(full_text)
    return sort_key, tier, records


def parse_pdf_file(pdf_path: Path) -> tuple[str, dict[str, dict[str, str]]]:
    """Parse text and extract model rate limit records from a single PDF file."""
    _, tier, records = _parse_pdf_file_with_sort_key(pdf_path)
    return tier, records


def sort_models_by_tpm(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort models descending by TPM (paid tier first, then free tier), then RPD, then RPM, then name."""

    def _sort_key(m: dict[str, Any]) -> tuple[int, int, float, int, str]:
        rl = m.get("rate_limits") or {}
        paid = rl.get("paid") or {}
        free = rl.get("free") or {}

        paid_tpm = paid.get("tpm")
        free_tpm = free.get("tpm")
        paid_rpd = paid.get("rpd")
        paid_rpm = paid.get("rpm")

        pt = int(paid_tpm) if isinstance(paid_tpm, (int, float)) else 0
        ft = int(free_tpm) if isinstance(free_tpm, (int, float)) else 0
        prpd = float(paid_rpd) if isinstance(paid_rpd, (int, float)) else 0.0
        prpm = int(paid_rpm) if isinstance(paid_rpm, (int, float)) else 0

        name = str(m.get("name") or "")
        return (-pt, -ft, -prpd, -prpm, name)

    return sorted(models, key=_sort_key)


def _write_if_changed(path: Path, text: str) -> bool:
    """Write UTF-8 text only when missing or content differs."""
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return True


def _tier_tpm_sort_key(item: tuple[str, dict[str, Any]]) -> tuple[float, float, float, str]:
    name, limits = item
    tpm = parse_scaled_value(limits.get("TPM", "-"))
    rpd = parse_scaled_value(limits.get("RPD", "-"))
    rpm = parse_scaled_value(limits.get("RPM", "-"))
    return (-tpm, -rpd, -rpm, name)


def resolve_model_id_for_rate_limits(
    raw_name: str,
    known_models: list[dict[str, Any]],
    *,
    overrides: dict[str, str] | None = None,
) -> str | None:
    """Resolve a human display name or Service Usage slug against known registry model IDs."""
    lower_name = " ".join(re.split(r"\s+", raw_name.strip().lower()))
    if not lower_name:
        return None

    active_overrides = MODEL_RATE_LIMIT_OVERRIDES if overrides is None else overrides
    lower_overrides = {k.strip().lower(): v for k, v in active_overrides.items()}
    if lower_name in lower_overrides:
        return lower_overrides[lower_name]

    slug_to_id: dict[str, str] = {}
    display_to_id: dict[str, str] = {}

    for m in known_models:
        mid = m.get("name")
        if not mid:
            continue
        display = str(m.get("display_name") or "").strip()
        if display:
            normalized_display = " ".join(re.split(r"\s+", display.lower()))
            display_to_id[normalized_display] = mid

        raw_slug = mid.replace("models/", "").lower()
        slug_to_id[raw_slug] = mid
        hyphen_slug = raw_slug.replace(".", "-")
        if hyphen_slug != raw_slug:
            slug_to_id[hyphen_slug] = mid

    if lower_name in display_to_id:
        return display_to_id[lower_name]

    slug_dots = re.sub(r"[^a-z0-9.]+", "-", lower_name).strip("-.")
    slug_hyphens = re.sub(r"[^a-z0-9]+", "-", lower_name).strip("-")

    if slug_dots in slug_to_id:
        return slug_to_id[slug_dots]
    if slug_hyphens in slug_to_id:
        return slug_to_id[slug_hyphens]

    for raw_slug, mid in slug_to_id.items():
        if (slug_dots and raw_slug.startswith(slug_dots)) or (
            slug_hyphens and raw_slug.startswith(slug_hyphens)
        ):
            return mid

    return None


def _parse_quota_limit(raw_val: Any, *, as_float: bool = False) -> int | float:
    """Convert a Service Usage effectiveLimit string to numeric quota (0 or 1M for -1)."""
    if raw_val is None or raw_val == "":
        return 0.0 if as_float else 0
    val_str = str(raw_val).strip()
    if val_str == "-1":
        return 1_000_000.0 if as_float else 1_000_000
    try:
        parsed = float(val_str)
    except ValueError:
        return 0.0 if as_float else 0
    return parsed if as_float else int(parsed)


def parse_service_usage_quotas(metrics: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Extract Free Tier (RPM, TPM, RPD) and Paid Tier 1 TPM quotas from Service Usage metrics."""
    by_slug: dict[str, dict[str, Any]] = {}

    def _entry(slug: str) -> dict[str, Any]:
        return by_slug.setdefault(slug, {})

    for metric_obj in metrics:
        metric_name = str(metric_obj.get("metric") or "")
        if metric_name not in (FREE_REQUESTS_METRIC, FREE_TOKENS_METRIC, PAID_TOKENS_METRIC):
            continue

        for limit in metric_obj.get("consumerQuotaLimits") or []:
            unit = str(limit.get("unit") or "")
            is_per_min = unit.startswith("1/min/")
            is_per_day = unit.startswith("1/d/")
            if not (is_per_min or is_per_day):
                continue

            for bucket in limit.get("quotaBuckets") or []:
                dims = bucket.get("dimensions") or {}
                model_slug = str(dims.get("model") or "").strip()
                if not model_slug:
                    continue
                if any(k not in ("model",) for k in dims):
                    continue

                eff = bucket.get("effectiveLimit")
                entry = _entry(model_slug)

                if metric_name == FREE_REQUESTS_METRIC:
                    free_block = entry.setdefault("free", {"rpm": 0, "tpm": 0, "rpd": 0.0})
                    if is_per_min:
                        free_block["rpm"] = int(_parse_quota_limit(eff, as_float=False))
                    elif is_per_day:
                        free_block["rpd"] = float(_parse_quota_limit(eff, as_float=True))
                elif metric_name == FREE_TOKENS_METRIC and is_per_min:
                    free_block = entry.setdefault("free", {"rpm": 0, "tpm": 0, "rpd": 0.0})
                    free_block["tpm"] = int(_parse_quota_limit(eff, as_float=False))
                elif metric_name == PAID_TOKENS_METRIC and is_per_min and eff is not None:
                    paid_tpm = int(_parse_quota_limit(eff, as_float=False))
                    if paid_tpm > 0:
                        entry["paid_tpm"] = paid_tpm

    return by_slug


def _resolve_eligibility_checker() -> Callable[[dict[str, Any]], bool]:
    """Load dev.model_sync.is_eligible_registry_model with standalone script fallback."""
    for mod_name in ("dev.model_sync", "model_sync"):
        try:
            mod = importlib.import_module(mod_name)
            checker = getattr(mod, "is_eligible_registry_model", None)
            if callable(checker):
                return cast(Callable[[dict[str, Any]], bool], checker)
        except ImportError:
            continue
    return lambda _entry: True


def apply_service_usage_quotas(
    models_json: dict[str, Any],
    quota_map: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    """Merge live Free Tier and Paid Tier TPM Service Usage quotas into gemini_models payload.

    Preserves any existing PDF-sourced Paid RPM/RPD values untouched.
    """
    updated = copy.deepcopy(models_json)
    models = updated.get("models", [])
    before_models = copy.deepcopy(models)

    resolved_quotas: dict[str, dict[str, Any]] = {}
    resolved_exactness: dict[str, bool] = {}
    known_slugs = {
        str(m.get("name") or "").replace("models/", "").lower(): m.get("name")
        for m in models
        if m.get("name")
    }
    override_keys = {k.strip().lower() for k in MODEL_RATE_LIMIT_OVERRIDES}

    for slug, info in quota_map.items():
        mid = resolve_model_id_for_rate_limits(slug, models, overrides=MODEL_RATE_LIMIT_OVERRIDES)
        if not mid:
            continue
        norm_slug = slug.strip().lower()
        is_exact = norm_slug in override_keys or norm_slug in known_slugs
        if mid not in resolved_quotas or (is_exact and not resolved_exactness.get(mid, False)):
            resolved_quotas[mid] = info
            resolved_exactness[mid] = is_exact

    for m in models:
        mid = m.get("name")
        if not mid or mid not in resolved_quotas:
            continue
        info = resolved_quotas[mid]
        rate_limits = copy.deepcopy(m.get("rate_limits") or {})

        if "free" in info:
            free_l = dict(info["free"])
            rate_limits["free"] = {
                "rpm": int(free_l.get("rpm", 0)),
                "tpm": int(free_l.get("tpm", 0)),
                "rpd": float(free_l.get("rpd", 0.0)),
            }
            if "accessible_tiers" in m:
                accessible = list(m.get("accessible_tiers", []))
                has_free = rate_limits["free"]["rpm"] > 0 and rate_limits["free"]["rpd"] > 0.0
                if has_free and "free" not in accessible:
                    accessible.append("free")
                elif not has_free and "free" in accessible:
                    accessible.remove("free")
                m["accessible_tiers"] = accessible

        if "paid_tpm" in info and info["paid_tpm"] > 0:
            paid_l = dict(rate_limits.get("paid") or {})
            paid_l["tpm"] = int(info["paid_tpm"])
            rate_limits["paid"] = paid_l
            if "accessible_tiers" in m:
                accessible = list(m.get("accessible_tiers", []))
                if "paid" not in accessible:
                    accessible.append("paid")
                m["accessible_tiers"] = accessible

        if rate_limits:
            m["rate_limits"] = rate_limits

    is_eligible = _resolve_eligibility_checker()
    eligible_models = [m for m in models if is_eligible(m)]
    sorted_models = sort_models_by_tpm(eligible_models)
    changed = sorted_models != before_models
    updated["models"] = sorted_models
    if changed:
        updated["updated_at"] = datetime.now(tz=UTC).isoformat()
    return updated, changed


def fetch_service_usage_quotas(project_id: str | None = None) -> dict[str, dict[str, Any]] | None:
    """Query live Service Usage quotas for generativelanguage.googleapis.com using ADC."""
    if google is None or GoogleAuthRequest is None:
        logger.info("google-auth not available; skipping Service Usage quota sync.")
        return None

    target_project = (
        project_id
        or os.environ.get("WEBHOOK_PAID_PROJECT")
        or os.environ.get("GCP_PROJECT_ID")
        or "cgj8702-webhook-agent"
    ).strip()

    try:
        creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        creds.refresh(GoogleAuthRequest())
    except DefaultCredentialsError:
        logger.info("GCP ADC unavailable; skipping Service Usage quota sync.")
        return None
    except Exception as exc:
        logger.warning("Failed to refresh GCP ADC for Service Usage quota sync: %s", exc)
        return None

    if not creds.token:
        logger.warning("Empty GCP access token; skipping Service Usage quota sync.")
        return None

    url = SERVICE_USAGE_QUOTA_URL.format(project=target_project)
    headers = {
        "Authorization": f"Bearer {creds.token}",
        "X-Goog-User-Project": target_project,
    }
    all_metrics: list[dict[str, Any]] = []
    page_token: str | None = None

    with httpx.Client(timeout=30.0) as client:
        while True:
            params: dict[str, Any] = {"pageSize": 200}
            if page_token:
                params["pageToken"] = page_token
            resp = client.get(url, headers=headers, params=params)
            resp.raise_for_status()
            payload = resp.json()
            all_metrics.extend(payload.get("metrics") or [])
            page_token = payload.get("nextPageToken")
            if not page_token:
                break

    return parse_service_usage_quotas(all_metrics)


def sync_service_usage_quotas(
    root_dir: Path | None = None,
    project_id: str | None = None,
) -> bool:
    """Sync live Free Tier (RPM/TPM/RPD) and Paid Tier TPM quotas into gemini_models.json."""
    resolved_root = root_dir or Path(__file__).resolve().parents[1]
    src_registry_path = (
        resolved_root / "src" / "webhook_agent" / "assets" / "registries" / "gemini_models.json"
    )
    root_registry_path = resolved_root / "assets" / "registries" / "gemini_models.json"
    registry_path = src_registry_path if src_registry_path.exists() else root_registry_path

    if not registry_path.exists():
        logger.info("Registry %s not found; skipping Service Usage quota sync.", registry_path)
        return True

    try:
        quota_map = fetch_service_usage_quotas(project_id=project_id)
    except Exception as exc:
        logger.error("Service Usage quota sync failed: %s", exc)
        return False

    if not quota_map:
        return True

    models_json = json.loads(registry_path.read_text(encoding="utf-8"))
    updated_json, changed = apply_service_usage_quotas(models_json, quota_map)
    if not changed:
        serialized = registry_path.read_text(encoding="utf-8")
        if src_registry_path.exists() and root_registry_path != src_registry_path:
            _write_if_changed(root_registry_path, serialized)
        logger.info(
            "Service Usage quotas in %s already up-to-date. Skipping write.",
            registry_path.name,
        )
        return True

    serialized = json.dumps(updated_json, indent=2)
    _write_if_changed(registry_path, serialized)
    if registry_path == src_registry_path and root_registry_path != src_registry_path:
        _write_if_changed(root_registry_path, serialized)
    logger.info("Synced live Service Usage quotas into %s.", registry_path.name)
    return True


def main(args_list: list[str] | None = None) -> None:
    """CLI entrypoint for processing rate limit PDFs."""
    if not logging.getLogger().handlers and not logger.handlers:
        logging.basicConfig(
            level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s - %(message)s"
        )
    parser = argparse.ArgumentParser(description="Parse Webhook Rate Limit PDFs")
    parser.add_argument("pdf_files", nargs="*", help="Optional explicit PDF file paths")
    parser.add_argument("--output", help="Optional explicit output JSON path")
    args = parser.parse_args(args_list)

    root_dir = Path(__file__).resolve().parents[1]
    src_registry_path = (
        root_dir / "src" / "webhook_agent" / "assets" / "registries" / "gemini_models.json"
    )
    root_registry_path = root_dir / "assets" / "registries" / "gemini_models.json"

    output_path = Path(args.output) if args.output else src_registry_path

    candidates: list[Path] = []
    if args.pdf_files:
        candidates = [Path(p) for p in args.pdf_files if Path(p).exists()]
    else:
        ignore_dirs = {".git", ".venv", "node_modules", "_archive", "adk-samples"}
        for p in root_dir.rglob("*.pdf"):
            if any(part in ignore_dirs or part.startswith(".") for part in p.parts):
                continue
            candidates.append(p)

    free_records: dict[str, dict[str, str]] = {}
    paid_records: dict[str, dict[str, str]] = {}

    parsed_pdfs: list[tuple[tuple[float, str], Path, str, dict[str, dict[str, str]]]] = []
    logger.info("Found %d rate limit PDF candidate(s) to process", len(candidates))
    for pdf_path in candidates:
        sort_key, tier, records = _parse_pdf_file_with_sort_key(pdf_path)
        parsed_pdfs.append((sort_key, pdf_path, tier, records))

    # Apply older exports first and newest exports last so current quotas win on overlap.
    parsed_pdfs.sort(key=lambda item: item[0])
    for _, pdf_path, tier, records in parsed_pdfs:
        logger.info("Parsed %d model quota(s) from %s (%s tier)", len(records), pdf_path.name, tier)
        if tier == "free":
            free_records.update(records)
        elif tier == "paid":
            paid_records.update(records)

    # 1. Feature 1: Writing 2 separate JSON files in data/
    sorted_free = dict(sorted(free_records.items(), key=_tier_tpm_sort_key))
    sorted_paid = dict(sorted(paid_records.items(), key=_tier_tpm_sort_key))

    data_dir = root_dir / "data"
    data_dir.mkdir(parents=True, exist_ok=True)

    if sorted_free:
        free_file = data_dir / "free_tier_rate_limits.json"
        if _write_if_changed(free_file, json.dumps(sorted_free, indent=2)):
            logger.info("Saved %d free tier rate limits to %s", len(sorted_free), free_file)
        else:
            logger.info("%s is already up-to-date. Skipping write.", free_file)

    if sorted_paid:
        paid_file = data_dir / "paid_tier_rate_limits.json"
        if _write_if_changed(paid_file, json.dumps(sorted_paid, indent=2)):
            logger.info("Saved %d paid tier rate limits to %s", len(sorted_paid), paid_file)
        else:
            logger.info("%s is already up-to-date. Skipping write.", paid_file)

    # 2. Build dual-tier system registry (NO fallback injection for missing models)
    dual_tier_registry: dict[str, dict[str, Any]] = {}
    all_names = sorted(set(sorted_free.keys()).union(sorted_paid.keys()))

    for name in all_names:
        clean_lower = name.strip().lower()
        model_id = MODEL_MAPPING.get(clean_lower, f"models/{clean_lower.replace(' ', '-')}")
        free_entry = extract_tier_entry(sorted_free.get(name))
        paid_entry = extract_tier_entry(sorted_paid.get(name))

        tier_entry: dict[str, Any] = {}
        if free_entry is not None:
            tier_entry["free"] = free_entry
        if paid_entry is not None:
            tier_entry["paid"] = paid_entry

        if tier_entry:
            dual_tier_registry[model_id] = tier_entry

    if not dual_tier_registry:
        logger.warning("No webhook PDF rate limit data extracted.")
        return

    # 3. Feature 2: Combining them into 1 unified JSON within src/**
    base_file = src_registry_path if src_registry_path.exists() else root_registry_path
    models_json: dict[str, Any] = {"models": []}
    if base_file.exists():
        try:
            models_json = json.loads(base_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning("Failed to load existing registry %s: %s", base_file, e)

    models_list = models_json.get("models", [])
    before_models = copy.deepcopy(models_list)
    existing_model_ids = {m.get("name") for m in models_list if isinstance(m, dict)}

    # Update rate limits for existing models without injecting fallbacks
    for m in models_list:
        mid = m.get("name")
        if mid in dual_tier_registry:
            m["rate_limits"] = dual_tier_registry[mid]
            # Update accessible tiers based on parsed non-zero quotas
            accessible = list(m.get("accessible_tiers", []))
            for tier in ("free", "paid"):
                t_data = dual_tier_registry[mid].get(tier, {})
                rpm = t_data.get("rpm", 0)
                rpd = t_data.get("rpd", 0.0)
                if (rpm > 0 and rpd > 0) and tier not in accessible:
                    accessible.append(tier)
                elif rpm == 0 and rpd == 0 and tier in accessible:
                    accessible.remove(tier)
            m["accessible_tiers"] = accessible

    # Add any known models present in the parsed PDFs but not yet in the registry
    for mid, meta in KNOWN_MODEL_METADATA.items():
        if mid in dual_tier_registry and mid not in existing_model_ids:
            new_entry = {
                "name": mid,
                "version": meta["version"],
                "display_name": meta["display_name"],
                "description": meta["description"],
                "input_token_limit": meta["input_token_limit"],
                "output_token_limit": meta["output_token_limit"],
                "supported_actions": meta["supported_actions"],
                "accessible_tiers": list(meta["accessible_tiers"]),
                "rate_limits": dual_tier_registry[mid],
            }
            models_list.append(new_entry)
            existing_model_ids.add(mid)

    # Filter models list during synthesis using eligibility rules
    is_eligible = _resolve_eligibility_checker()
    eligible_models = [m for m in models_list if is_eligible(m)]

    # 4. Feature 3: Sorting the models in the final src file by TPM
    sorted_models = sort_models_by_tpm(eligible_models)

    if sorted_models != before_models or not output_path.exists():
        models_json["models"] = sorted_models
        models_json["updated_at"] = datetime.now(tz=UTC).isoformat()
        serialized_registry = json.dumps(models_json, indent=2)
        _write_if_changed(output_path, serialized_registry)
        logger.info("Saved unified model registry to %s", output_path)
    else:
        serialized_registry = output_path.read_text(encoding="utf-8")
        logger.info("Unified model registry %s is already up-to-date. Skipping write.", output_path)

    # If output_path is src_registry_path, also keep root_registry_path in sync
    if output_path == src_registry_path and root_registry_path != src_registry_path:
        if _write_if_changed(root_registry_path, serialized_registry):
            logger.info("Synced registry mirror to %s", root_registry_path)
        else:
            logger.info("Registry mirror %s is already up-to-date.", root_registry_path)


if __name__ == "__main__":
    main()
