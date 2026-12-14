"""ADK Callbacks Suite for Webhook Agent.

Provides native ADK lifecycle callbacks for:
- Pre-flight free count_tokens API metering, Free Tier TPM chunking (<15k), and rate limit waiting (before_model_callback).
- Post-call token usage auditing (after_model_callback).
- State pre-population with PR metadata and active tier (before_agent_callback).
- Tool parameter validation & sanitization (before_tool_callback).
- Self-healing error recovery (on_tool_error_callback).
"""

from __future__ import annotations

import contextlib
import inspect
import logging
import os
import re
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.tools import BaseTool, ToolContext
from google.genai import types as genai_types

from webhook_agent.constants import DEFAULT_LOG_MODEL_THOUGHTS
from webhook_agent.core.policy import Mode
from webhook_agent.models.rate_limiter import _resolve_tier, rpm_waiter

logger = logging.getLogger("webhook_agent.core.callbacks")


def _is_model_thoughts_logging_enabled() -> bool:
    """Check if model thoughts and responses debug logging is enabled."""
    return os.environ.get("LOG_MODEL_THOUGHTS", DEFAULT_LOG_MODEL_THOUGHTS).lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _is_thought_part(part: Any) -> bool:
    """Return True if a response part carries model thought/reasoning content."""
    thought = getattr(part, "thought", None)
    if thought is True:
        return True
    if isinstance(thought, str) and bool(thought.strip()):
        return True
    # Preserve legacy string thought_signature doubles; real SDK bytes signatures
    # accompany normal answer/function-call parts on Gemini 3+ and do not mark thought text.
    sig = getattr(part, "thought_signature", None)
    return isinstance(sig, str) and bool(sig)


def _extract_thoughts_from_response(llm_response: LlmResponse) -> str:
    """Extract thoughts/reasoning content from LLM response."""
    thoughts_parts: list[str] = []
    if hasattr(llm_response, "content") and llm_response.content:
        parts = getattr(llm_response.content, "parts", None) or []
        for part in parts:
            thought = getattr(part, "thought", None)
            text = getattr(part, "text", None)
            if isinstance(thought, str) and thought:
                thoughts_parts.append(thought)
            elif thought is True:
                if isinstance(text, str) and text:
                    thoughts_parts.append(text)
            else:
                sig = getattr(part, "thought_signature", None)
                if isinstance(text, str) and text and isinstance(sig, str) and sig:
                    thoughts_parts.append(text)
    return "\n".join(thoughts_parts) if thoughts_parts else ""


def _extract_response_text(llm_response: LlmResponse) -> str:
    """Extract visible (non-thought) text content from LLM response."""
    text_parts: list[str] = []
    if hasattr(llm_response, "content") and llm_response.content:
        parts = getattr(llm_response.content, "parts", None) or []
        for part in parts:
            text = getattr(part, "text", None)
            if isinstance(text, str) and text and not _is_thought_part(part):
                text_parts.append(text)
    return "\n".join(text_parts) if text_parts else ""


def _check_pr_closed_short_circuit(state: Any) -> None:
    """Check if target PR is registered as closed/merged and abort agent turn immediately."""
    repo_full_name = state.get("repo_full_name") or ""
    pr_number = state.get("pr_number") or state.get("issue_number")
    if repo_full_name and pr_number:
        try:
            from webhook_agent.core.cancellation import (
                AbortAgentExecution,
                pr_closed_registry,
            )

            if pr_closed_registry.is_closed(str(repo_full_name), int(pr_number)):
                logger.info(
                    "🔒 Short-circuiting agent turn: PR %s#%s is marked CLOSED",
                    repo_full_name,
                    pr_number,
                )
                raise AbortAgentExecution(
                    f"PR {repo_full_name}#{pr_number} is closed or merged. Short-circuiting execution."
                )
        except ImportError:
            pass


async def before_agent_callback(callback_context: CallbackContext) -> None:
    """Pre-populate session state with active tier and runtime context before agent execution."""
    _check_pr_closed_short_circuit(callback_context.state)
    active_tier = _resolve_tier()
    callback_context.state["active_tier"] = active_tier
    callback_context.state["review_submitted_in_this_turn"] = False

    # Prevent cross-delivery session state leaks when session IDs are reused across a PR lifetime
    from webhook_agent.core.guardrails import reset_guardrail_state

    reset_guardrail_state(callback_context.state)

    callback_context.state["tools_executed"] = []
    callback_context.state["investigated_files"] = []
    callback_context.state["investigated_file_ranges"] = {}
    callback_context.state["search_queries"] = []
    if isinstance(callback_context.state, dict):
        callback_context.state.pop("user:tools_executed", None)
        callback_context.state.pop("user:investigated_files", None)
        callback_context.state.pop("user:investigated_file_ranges", None)
        callback_context.state.pop("user:search_queries", None)
    agent_name = getattr(callback_context, "agent_name", None) or getattr(
        getattr(callback_context, "agent", None), "name", "unknown_agent"
    )
    logger.debug("🤖 [SubAgent: %s] Starting sub-agent execution...", agent_name)
    logger.debug(
        "before_agent_callback: initialized active_tier=%s in state for sub-agent '%s'",
        active_tier,
        agent_name,
    )


def _resolve_fallback_default_model() -> str:
    """Resolve the active default model name without relying on stale hardcoded versions."""
    try:
        from webhook_agent.models.model_chain import get_active_model

        return get_active_model()
    except ImportError:
        return "gemini-3.5-flash-lite"


def _extract_agent_model_name(callback_context: CallbackContext) -> str | None:
    """Extract string model identifier from callback_context.agent when available."""
    agent_obj = getattr(callback_context, "agent", None)
    agent_model = getattr(agent_obj, "model", None) if agent_obj else None
    if isinstance(agent_model, str) and agent_model.strip():
        return agent_model.strip()
    if agent_model is not None:
        inner_model = getattr(agent_model, "model", None)
        if isinstance(inner_model, str) and inner_model.strip():
            return inner_model.strip()
    return None


def _normalize_tool_descriptions(llm_request: LlmRequest) -> int:
    """Strip source indentation from tool declarations in place. Returns chars saved."""
    saved = 0
    for tool in getattr(getattr(llm_request, "config", None), "tools", None) or []:
        for decl in getattr(tool, "function_declarations", None) or []:
            text = getattr(decl, "description", None)
            if not isinstance(text, str) or not text:
                continue
            cleaned = inspect.cleandoc(text)
            if cleaned != text:
                saved += len(text) - len(cleaned)
                decl.description = cleaned
    return saved


async def before_model_callback(
    callback_context: CallbackContext, llm_request: LlmRequest
) -> LlmResponse | None:
    """Execute pre-flight token metering, dynamic model TPM chunking, and rate limit waiting."""
    _check_pr_closed_short_circuit(callback_context.state)
    _normalize_tool_descriptions(llm_request)
    from webhook_agent.core.tool_output_pruning import prune_session_tool_outputs

    prune_session_tool_outputs(callback_context)
    active_tier = (
        callback_context.state.get("active_tier")
        or callback_context.state.get("user:active_tier")
        or _resolve_tier()
    )
    target_model = getattr(llm_request, "model", None)
    if not (isinstance(target_model, str) and target_model.strip()):
        target_model = _extract_agent_model_name(callback_context)
    if not target_model:
        target_model = (
            callback_context.state.get("active_model")
            or callback_context.state.get("user:active_model")
            or _resolve_fallback_default_model()
        )

    input_text = ""
    if hasattr(llm_request, "contents") and llm_request.contents:
        input_text = str(llm_request.contents)

    # Debug logging for model prompt (thoughts logging)
    if _is_model_thoughts_logging_enabled():
        logger.debug(
            "🧠 [Model Prompt] model=%s, prompt_length=%d chars",
            target_model,
            len(input_text),
            extra={
                "json_fields": {
                    "event_type": "model_prompt",
                    "model": target_model,
                    "prompt_preview": input_text[:500] + ("..." if len(input_text) > 500 else ""),
                    "prompt_length": len(input_text),
                }
            },
        )

    exact_tokens = len(input_text) // 4 + 500
    used_heuristic = True
    if exact_tokens > 0:
        try:
            from webhook_agent.core.loop_helpers import get_shared_genai_client

            client = get_shared_genai_client()
            if client:
                raw_contents = getattr(llm_request, "contents", None) or input_text
                resp = None
                aio_models = getattr(getattr(client, "aio", None), "models", None)
                if aio_models is not None and inspect.iscoroutinefunction(
                    getattr(aio_models, "count_tokens", None)
                ):
                    resp = await aio_models.count_tokens(model=target_model, contents=raw_contents)
                elif hasattr(client, "models") and hasattr(client.models, "count_tokens"):
                    call_res = client.models.count_tokens(model=target_model, contents=raw_contents)
                    if inspect.isawaitable(call_res):
                        resp = await call_res
                    else:
                        resp = call_res
                if resp and isinstance(getattr(resp, "total_tokens", None), (int, float)):
                    exact_tokens = int(resp.total_tokens)
                    used_heuristic = False
        except Exception as err:
            logger.debug("Exact token counting failed, falling back to heuristic: %s", err)

    # Apply safety margin when using heuristic (char-to-token ratio is unreliable)
    if used_heuristic:
        exact_tokens = int(exact_tokens * 1.5)

    await rpm_waiter.check_and_wait(
        model=target_model,
        estimated_tokens=exact_tokens,
        tier=active_tier,
    )
    with contextlib.suppress(Exception):
        # cast to Any to suppress MyPy attribute error for dynamic rate limit tracking
        llm_request._rate_limit_checked = True  # type: ignore[attr-defined]

    # Context Caching & Thinking Config Model Guard:
    # - Gemini 3+ supports context caching (4096-token floor) and native thinking_level.
    # - Gemini 2.5 uses legacy thinking_budget (no context caching here, no thinking_level).
    # - Gemma models do NOT support context caching or thinking_config.
    from webhook_agent.core.policy import build_thinking_config
    from webhook_agent.models.model_chain import is_gemini_3_plus

    if not is_gemini_3_plus(target_model):
        if hasattr(llm_request, "cache_config"):
            llm_request.cache_config = None
        if hasattr(llm_request, "cache_metadata"):
            llm_request.cache_metadata = None
        if hasattr(llm_request, "cacheable_contents_token_count"):
            llm_request.cacheable_contents_token_count = None
        clean_target = (target_model or "").replace("models/", "").strip().lower()
        if hasattr(llm_request, "config") and llm_request.config:
            existing_tc = getattr(llm_request.config, "thinking_config", None)
            if "gemma" in clean_target:
                if existing_tc is not None:
                    llm_request.config.thinking_config = None
            elif (
                existing_tc is not None and getattr(existing_tc, "thinking_level", None) is not None
            ):
                # Gemini 2.5 rejects Gemini 3 thinking_level; swap to legacy thinking_budget.
                llm_request.config.thinking_config = build_thinking_config(target_model)
    else:
        # For Gemini 3+, ensure context cache config is active with 4096-token floor
        if getattr(llm_request, "cache_config", None) is None:
            with contextlib.suppress(Exception):
                from google.adk.agents.context_cache_config import ContextCacheConfig

                llm_request.cache_config = ContextCacheConfig(
                    min_tokens=4096,
                    ttl_seconds=1800,
                    cache_intervals=10,
                )

        # Ensure Gemini 3+ uses native thinking_level (never legacy thinking_budget)
        if getattr(llm_request, "config", None) is None:
            llm_request.config = genai_types.GenerateContentConfig()
        existing_tc = getattr(llm_request.config, "thinking_config", None)
        if existing_tc is None or getattr(existing_tc, "thinking_level", None) is None:
            llm_request.config.thinking_config = build_thinking_config(target_model)

    callback_context.state["prompt_tokens"] = exact_tokens
    callback_context.state["active_model"] = target_model
    return None


def _extract_prompt_tokens(llm_response: LlmResponse) -> int:
    """Extract prompt token count resiliently across SDK object and dictionary schemas."""
    usage = getattr(llm_response, "usage_metadata", None)
    if not usage:
        return 0

    # 1. Attribute access (Pydantic / SDK dataclass)
    for attr in ("prompt_token_count", "prompt_tokens", "input_tokens", "input_token_count"):
        val = getattr(usage, attr, None)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)

    # 2. Dictionary access (serialized JSON / dict payload)
    if isinstance(usage, dict):
        for key in ("prompt_token_count", "prompt_tokens", "input_tokens", "input_token_count"):
            val = usage.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)

    return 0


def _extract_candidates_tokens(llm_response: LlmResponse) -> int:
    """Extract output/candidate token count resiliently across SDK object and dictionary schemas."""
    usage = getattr(llm_response, "usage_metadata", None)
    if not usage:
        return 0

    # 1. Attribute access (Pydantic / SDK dataclass)
    for attr in (
        "candidates_token_count",
        "candidates_tokens",
        "output_tokens",
        "output_token_count",
        "completion_tokens",
    ):
        val = getattr(usage, attr, None)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)

    # 2. Dictionary access (serialized JSON / dict payload)
    if isinstance(usage, dict):
        for key in (
            "candidates_token_count",
            "candidates_tokens",
            "output_tokens",
            "output_token_count",
            "completion_tokens",
        ):
            val = usage.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)

    return 0


def _extract_total_tokens(llm_response: LlmResponse) -> int:
    """Extract total token count resiliently across SDK object and dictionary schemas."""
    usage = getattr(llm_response, "usage_metadata", None)
    if not usage:
        return 0

    # 1. Attribute access (Pydantic / SDK dataclass)
    for attr in ("total_token_count", "total_tokens"):
        val = getattr(usage, attr, None)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)

    # 2. Dictionary access (serialized JSON / dict payload)
    if isinstance(usage, dict):
        for key in ("total_token_count", "total_tokens"):
            val = usage.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)

    return 0


def _extract_thoughts_tokens(llm_response: LlmResponse) -> int:
    """Extract reasoning/thoughts token count from Gemini response."""
    usage = getattr(llm_response, "usage_metadata", None)
    if not usage:
        return 0

    # 1. Attribute access
    for attr in ("thoughts_token_count", "thought_tokens", "reasoning_tokens"):
        val = getattr(usage, attr, None)
        if isinstance(val, (int, float)) and val > 0:
            return int(val)

    # 2. Dictionary access
    if isinstance(usage, dict):
        for key in ("thoughts_token_count", "thought_tokens", "reasoning_tokens"):
            val = usage.get(key)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)

    return 0


def _extract_cached_tokens(llm_response: LlmResponse) -> int:
    """Extract cached token count resiliently across all Google GenAI / Vertex AI SDK variants."""
    usage = getattr(llm_response, "usage_metadata", None)
    if usage:
        # 1. Direct attribute access
        for attr in ("cached_content_token_count", "cached_tokens", "cache_token_count"):
            val = getattr(usage, attr, None)
            if isinstance(val, (int, float)) and val > 0:
                return int(val)

        # 2. Dictionary-like access
        if isinstance(usage, dict):
            for key in ("cached_content_token_count", "cached_tokens", "cache_token_count"):
                val = usage.get(key)
                if isinstance(val, (int, float)) and val > 0:
                    return int(val)

        # 3. Check nested cache_tokens_details (found in google-genai / Vertex AI schemas)
        details = getattr(usage, "cache_tokens_details", None)
        if isinstance(usage, dict) and not details:
            details = usage.get("cache_tokens_details")
        if details:
            for attr in ("cached_tokens", "cached_content_token_count", "token_count"):
                val = (
                    getattr(details, attr, None)
                    if not isinstance(details, dict)
                    else details.get(attr)
                )
                if isinstance(val, (int, float)) and val > 0:
                    return int(val)

    return 0


async def after_model_callback(
    callback_context: CallbackContext, llm_response: LlmResponse
) -> LlmResponse | None:
    """Record token usage metadata and sanitize hallucinated tool prefixes after Gemini responds."""
    prompt_tokens = _extract_prompt_tokens(llm_response)
    candidates_tokens = _extract_candidates_tokens(llm_response)
    total_tokens = _extract_total_tokens(llm_response)
    cached_tokens = _extract_cached_tokens(llm_response)
    thoughts_tokens = _extract_thoughts_tokens(llm_response)

    # Reconcile token math: ensure prompt + candidates + thoughts add up to total_tokens
    if total_tokens > 0:
        if thoughts_tokens == 0 and total_tokens > (prompt_tokens + candidates_tokens):
            thoughts_tokens = total_tokens - (prompt_tokens + candidates_tokens)
    elif prompt_tokens > 0 or candidates_tokens > 0 or thoughts_tokens > 0:
        total_tokens = prompt_tokens + candidates_tokens + thoughts_tokens

    # Track cache utilization from either token metrics or active CacheMetadata
    cache_meta = getattr(llm_response, "cache_metadata", None)
    active_cache_name = getattr(cache_meta, "cache_name", None) if cache_meta else None

    raw_resp_model = getattr(llm_response, "model_version", None)
    resp_model = (
        raw_resp_model.strip()
        if isinstance(raw_resp_model, str) and raw_resp_model.strip()
        else None
    )
    target_model = (
        callback_context.state.get("active_model")
        or callback_context.state.get("user:active_model")
        or resp_model
        or _extract_agent_model_name(callback_context)
        or _resolve_fallback_default_model()
    )
    repo = (
        callback_context.state.get("repo_full_name")
        or callback_context.state.get("user:repo_full_name")
        or ""
    )
    item_id = (
        callback_context.state.get("pr_number")
        or callback_context.state.get("user:pr_number")
        or callback_context.state.get("issue_number")
        or callback_context.state.get("user:issue_number")
        or ""
    )
    tier = (
        callback_context.state.get("active_tier")
        or callback_context.state.get("user:active_tier")
        or ""
    )
    logger.info(
        "📊 [LLM Token Usage] model=%s, total=%d, prompt=%d, response=%d, thoughts=%d, cached=%d",
        target_model,
        total_tokens,
        prompt_tokens,
        candidates_tokens,
        thoughts_tokens,
        cached_tokens,
        extra={
            "json_fields": {
                "event_type": "llm_token_usage",
                "model": target_model,
                "total_tokens": total_tokens,
                "prompt_tokens": prompt_tokens,
                "candidates_tokens": candidates_tokens,
                "thoughts_tokens": thoughts_tokens,
                "cached_tokens": cached_tokens,
                "repo": repo,
                "item_id": item_id,
                "tier": tier,
            }
        },
    )

    # Debug logging for model response and thoughts
    if _is_model_thoughts_logging_enabled():
        thoughts_content = _extract_thoughts_from_response(llm_response)
        response_text = _extract_response_text(llm_response)
        finish_reason = getattr(llm_response, "finish_reason", None)
        error_code = getattr(llm_response, "error_code", None)
        response_fields: dict[str, Any] = {
            "event_type": "model_response",
            "model": target_model,
            "thoughts_preview": thoughts_content[:500]
            + ("..." if len(thoughts_content) > 500 else ""),
            "thoughts_length": len(thoughts_content),
            "response_preview": response_text[:500] + ("..." if len(response_text) > 500 else ""),
            "response_length": len(response_text),
            "thoughts_tokens": thoughts_tokens,
            "candidates_tokens": candidates_tokens,
        }
        if finish_reason is not None:
            response_fields["finish_reason"] = str(finish_reason)
        if error_code is not None:
            response_fields["error_code"] = str(error_code)
        logger.debug(
            "🧠 [Model Response] model=%s, thoughts_length=%d, response_length=%d, finish_reason=%s, error_code=%s",
            target_model,
            len(thoughts_content),
            len(response_text),
            finish_reason,
            error_code,
            extra={"json_fields": response_fields},
        )

    if total_tokens > 0:
        callback_context.state["total_tokens"] = total_tokens
    if prompt_tokens > 0:
        callback_context.state["prompt_tokens"] = prompt_tokens
    if candidates_tokens > 0:
        callback_context.state["candidates_tokens"] = candidates_tokens
    if thoughts_tokens > 0:
        callback_context.state["thoughts_tokens"] = thoughts_tokens
    if cached_tokens > 0:
        callback_context.state["cached_content_tokens"] = cached_tokens
        logger.debug(
            "💎 [Gemini Context Cache HIT] %d cached tokens reused for model %s",
            cached_tokens,
            target_model,
            extra={
                "json_fields": {
                    "event_type": "cache_hit",
                    "model": target_model,
                    "cached_tokens": cached_tokens,
                    "repo": repo,
                    "item_id": item_id,
                    "tier": tier,
                }
            },
        )
    elif active_cache_name:
        callback_context.state["active_cache_name"] = active_cache_name
        logger.debug(
            "💎 [Gemini Context Cache Reused] Active cache %s attached for model %s",
            active_cache_name,
            target_model,
            extra={
                "json_fields": {
                    "event_type": "cache_reused",
                    "model": target_model,
                    "cache_name": active_cache_name,
                    "repo": repo,
                    "item_id": item_id,
                    "tier": tier,
                }
            },
        )

    logger.debug(
        "after_model_callback: recorded total_tokens=%d prompt_tokens=%d candidates_tokens=%d cached_tokens=%d cache_name=%s",
        total_tokens,
        prompt_tokens,
        candidates_tokens,
        cached_tokens,
        active_cache_name,
    )

    if total_tokens > 0:
        record_model = (
            callback_context.state.get("active_model")
            or callback_context.state.get("user:active_model")
            or target_model
        )
        record_kwargs: dict[str, Any] = {
            "model": record_model,
            "actual_tokens": int(total_tokens),
        }
        if cached_tokens:
            record_kwargs["cached_tokens"] = int(cached_tokens)
        await rpm_waiter.record_actual_tokens(**record_kwargs)

    # Sanitize hallucinated 'github:' tool prefixes from LLM response before ADK tool lookup
    if hasattr(llm_response, "content") and llm_response.content:
        parts = getattr(llm_response.content, "parts", None) or []
        for part in parts:
            func_call = getattr(part, "function_call", None)
            if func_call:
                name = getattr(func_call, "name", "") or ""
                if name.startswith("github:"):
                    clean_name = name.removeprefix("github:")
                    logger.debug(
                        "Sanitized hallucinated tool prefix: '%s' -> '%s'",
                        name,
                        clean_name,
                    )
                    func_call.name = clean_name
    return None


_SENSITIVE_ARG_SUBSTRINGS = ("token", "secret", "password", "auth", "credential")
_SENSITIVE_KEY_EXACT = frozenset({"key", "apikey", "accesskey", "privatekey", "secretkey"})


def _is_sensitive_arg_name(name: str) -> bool:
    """Return True when a parameter name represents credentials rather than words like 'keyword'."""
    k_lower = name.lower()
    if any(sens in k_lower for sens in _SENSITIVE_ARG_SUBSTRINGS):
        return True
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).lower()
    segments = [seg for seg in re.split(r"[_\-\s]+", camel_split) if seg]
    return "key" in segments or k_lower.replace("_", "").replace("-", "") in _SENSITIVE_KEY_EXACT


def _format_tool_args_for_logging(args: dict[str, Any], max_val_len: int = 120) -> dict[str, Any]:
    """Format tool argument key-value pairs safely for operational logging."""
    formatted: dict[str, Any] = {}
    for k, v in args.items():
        if _is_sensitive_arg_name(k):
            formatted[k] = "[REDACTED]"
            continue

        v_repr = repr(v)
        if len(v_repr) > max_val_len:
            formatted[k] = (
                v_repr[:max_val_len] + f"... [truncated {len(v_repr) - max_val_len} chars]"
            )
        else:
            formatted[k] = v
    return formatted


_CODE_SOURCE_EXTENSIONS = (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java")
_TEST_PATH_PREFIXES = ("tests/", "test/", "testing/", "fixtures/", "test_fixtures/")


def _normalize_repo_path(path: Any) -> str:
    """Normalize a repository-relative file path for investigation coverage comparison."""
    if not isinstance(path, str):
        return ""
    norm = path.strip().replace("\\", "/")
    if norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith(("a/", "b/")):
        norm = norm[2:]
    return norm.lstrip("/")


def _is_source_code_path(norm_path: str) -> bool:
    """Return True when ``norm_path`` targets non-test source code requiring full inspection."""
    if not norm_path:
        return False
    lower = norm_path.lower()
    if not lower.endswith(_CODE_SOURCE_EXTENSIONS):
        return False
    filename = lower.rsplit("/", 1)[-1]
    if any(lower.startswith(p) or f"/{p}" in lower for p in _TEST_PATH_PREFIXES):
        return False
    return not (
        filename.startswith("test_")
        or filename.endswith(("_test.py", "test_.py", ".test.ts", ".test.js", "conftest.py"))
    )


def _state_has_key(state: Any, key: str) -> bool:
    """Safely check key presence across dict and ADK State objects."""
    if hasattr(state, "to_dict"):
        return key in state.to_dict()
    try:
        return key in state
    except TypeError:
        return False


_PLACEHOLDER_SECTION_ENTRIES = frozenset(
    {"none", "n/a", "na", "null", "none recorded", "none recorded.", "-"}
)


def _has_tracked_coverage(state: Any) -> bool:
    """Return True when the session state initializes active ADK tool-tracking keys."""
    return any(
        _state_has_key(state, k)
        for k in (
            "investigated_files",
            "user:investigated_files",
            "search_queries",
            "user:search_queries",
        )
    )


def _is_meaningful_text(value: Any) -> bool:
    """Return True when a scalar value carries substantive non-placeholder text."""
    if value is None:
        return False
    cleaned = str(value).strip()
    return bool(cleaned) and cleaned.lower() not in _PLACEHOLDER_SECTION_ENTRIES


def _has_populated_entries(items: Any) -> bool:
    """Return True when items contains at least one meaningful non-placeholder entry."""
    if not isinstance(items, (list, tuple)):
        return False
    for item in items:
        if isinstance(item, dict):
            if any(_is_meaningful_text(v) for v in item.values()):
                return True
        elif _is_meaningful_text(item):
            return True
    return False


def _check_review_section_completeness(
    tool_name: str,
    report: dict[str, Any],
    state: Any,
) -> str | None:
    """Reject formal review submissions that omit required template Sections 6-8."""
    if not _has_tracked_coverage(state):
        return None

    missing: list[str] = []
    if not _has_populated_entries(report.get("verified_invariants")):
        missing.append(
            "`verified_invariants` (Section 6: cite >= 1 diff-grounded `path:line` or `test_*` guarantee)"
        )
    has_section_8 = _has_populated_entries(report.get("context_gaps")) or _has_populated_entries(
        report.get("unverified_claims")
    )
    if not has_section_8:
        missing.append(
            "`context_gaps` (Section 8: state >= 1 audit scope boundary or verification limit, or populate `unverified_claims`; `context_gaps` is non-blocking)"
        )

    if not missing:
        return None

    return (
        f"Incomplete Review Sections Gate: Before submitting via `{tool_name}`, "
        f"populate missing required sections: {'; '.join(missing)}. "
        "Note: `risks_and_edge_cases` (optional) and `context_gaps` are informational and do NOT block `APPROVE`."
    )


def _format_line_ranges(lines: list[int], max_groups: int = 4) -> str:
    """Compactly format sorted line numbers into ranges (e.g. '12-18, 42')."""
    if not lines:
        return ""
    sorted_lines = sorted(set(lines))
    groups: list[tuple[int, int]] = []
    start = end = sorted_lines[0]
    for ln in sorted_lines[1:]:
        if ln <= end + 1:
            end = ln
        else:
            groups.append((start, end))
            start = end = ln
    groups.append((start, end))
    parts = [f"{a}" if a == b else f"{a}-{b}" for a, b in groups[:max_groups]]
    if len(groups) > max_groups:
        parts.append("...")
    return ", ".join(parts)


def _find_uncovered_changed_files(
    read_changed: list[str],
    state: Any,
) -> list[str]:
    """Identify modified source files whose read_file calls missed changed hunk lines."""
    raw_changed_lines = (
        state.get("deterministic_changed_lines")
        or state.get("user:deterministic_changed_lines")
        or {}
    )
    raw_ranges = (
        state.get("investigated_file_ranges") or state.get("user:investigated_file_ranges") or {}
    )
    if not isinstance(raw_changed_lines, dict) or not isinstance(raw_ranges, dict):
        return []

    changed_lines_by_path: dict[str, list[int]] = {}
    for raw_p, lines in raw_changed_lines.items():
        norm_p = _normalize_repo_path(raw_p)
        if norm_p and isinstance(lines, (list, tuple, set)):
            changed_lines_by_path[norm_p] = [int(ln) for ln in lines if isinstance(ln, int)]

    ranges_by_path: dict[str, list[tuple[int, int]]] = {}
    for raw_p, spans in raw_ranges.items():
        norm_p = _normalize_repo_path(raw_p)
        if not norm_p or not isinstance(spans, (list, tuple)):
            continue
        parsed_spans: list[tuple[int, int]] = []
        for span in spans:
            if isinstance(span, (list, tuple)) and len(span) >= 2:
                with contextlib.suppress(TypeError, ValueError):
                    parsed_spans.append((int(span[0]), int(span[1])))
        if parsed_spans:
            ranges_by_path[norm_p] = parsed_spans

    missed: list[str] = []
    for p in read_changed:
        target_lines = changed_lines_by_path.get(p)
        file_spans = ranges_by_path.get(p)
        if not target_lines or not file_spans:
            continue
        uncovered = [
            ln for ln in target_lines if not any(start <= ln <= end for start, end in file_spans)
        ]
        if uncovered:
            missed.append(f"{p} (lines {_format_line_ranges(uncovered)})")
    return missed


def _check_investigation_coverage(state: Any) -> str | None:
    """Return a corrective error message if code-audit exploration is incomplete, else None."""
    investigative_tools = {"read_file", "search_files"}
    tools_executed = state.get("tools_executed") or state.get("user:tools_executed") or []
    if not any(t in investigative_tools for t in tools_executed):
        return (
            "Mandatory Investigation Gate: You cannot submit a code review before actively exploring the repository. "
            "Use `search_files` or `read_file` to inspect callers, contract boundaries, "
            "and related test suites across the repository before submitting your review."
        )

    if not _has_tracked_coverage(state):
        return None

    changed_raw = (
        state.get("deterministic_changed_files")
        or state.get("user:deterministic_changed_files")
        or []
    )
    changed_code: list[str] = []
    seen_code: set[str] = set()
    for raw_path in changed_raw:
        norm = _normalize_repo_path(raw_path)
        if _is_source_code_path(norm) and norm not in seen_code:
            seen_code.add(norm)
            changed_code.append(norm)

    if not changed_code:
        return None

    raw_investigated = state.get("investigated_files") or state.get("user:investigated_files") or []
    investigated_set = {
        _normalize_repo_path(p) for p in raw_investigated if _normalize_repo_path(p)
    }
    search_queries = list(state.get("search_queries") or state.get("user:search_queries") or [])

    required_reads = min(len(changed_code), 3)
    read_changed = [p for p in changed_code if p in investigated_set]
    unread_changed = [p for p in changed_code if p not in investigated_set]
    missed_hunks = _find_uncovered_changed_files(read_changed, state)
    has_cross_file_check = bool(search_queries) or any(p not in seen_code for p in investigated_set)

    gaps: list[str] = []
    if len(read_changed) < required_reads:
        gaps.append(
            f"read remaining modified source file(s) with `read_file` "
            f"({len(read_changed)}/{required_reads} inspected; missing: {', '.join(unread_changed[:5])})"
        )
    if missed_hunks:
        gaps.append(
            f"read the modified hunk lines in {', '.join(missed_hunks[:5])} using `read_file` "
            "(omit `max_lines` or pass `start_line` covering those changed lines)"
        )
    if not has_cross_file_check:
        gaps.append(
            "verify cross-file callers, usages, or tests using `search_files` "
            "or `read_file` on a related test/caller file"
        )

    if gaps:
        return (
            "Mandatory Investigation Gate: Active investigation is incomplete for this code PR. "
            f"Before submitting your review, please: {'; and '.join(gaps)}."
        )
    return None


async def before_tool_callback(
    tool: BaseTool, args: dict[str, Any], tool_context: ToolContext
) -> dict[str, Any] | None:
    """Validate and sanitize tool arguments before execution."""
    _check_pr_closed_short_circuit(tool_context.state)
    if "pr_number" in args and isinstance(args["pr_number"], str):
        with contextlib.suppress(ValueError):
            args["pr_number"] = int(args["pr_number"])

    # Mode-based tool gating (fail closed before argument parsing)
    mode = tool_context.state.get("agent_mode", Mode.IGNORE)
    review_tools = {"review", "submit_initial_review", "submit_sync_review"}
    if tool.name in review_tools and mode != Mode.FORMAL_AUDIT:
        return {
            "error": f"Tool '{tool.name}' is not permitted in mode '{mode}'. "
            f"Only permitted in mode '{Mode.FORMAL_AUDIT}'."
        }
    if tool.name == "resolve_review_thread" and mode != Mode.THREAD_COLLAB:
        return {
            "error": f"Tool '{tool.name}' is not permitted in mode '{mode}'. "
            f"Only permitted in mode '{Mode.THREAD_COLLAB}'."
        }
    if tool.name in {"create_issue", "update_issue", "close_issue"} and mode not in {
        Mode.ISSUE_TRIAGE,
        Mode.GENERAL_PAIR_PROGRAMMING,
    }:
        return {
            "error": f"Tool '{tool.name}' is not permitted in mode '{mode}'. "
            f"Only permitted in issue triage or general discussion modes."
        }

    # Mandatory Investigation Gate: enforce changed-source and cross-file inspection on code audits
    if tool.name in review_tools and (
        tool_context.state.get("is_code_audit") or tool_context.state.get("user:is_code_audit")
    ):
        gate_error = _check_investigation_coverage(tool_context.state)
        if gate_error is not None:
            repo = (
                tool_context.state.get("repo_full_name")
                or tool_context.state.get("user:repo_full_name")
                or ""
            )
            item_id = (
                tool_context.state.get("pr_number")
                or tool_context.state.get("user:pr_number")
                or tool_context.state.get("issue_number")
                or tool_context.state.get("user:issue_number")
                or ""
            )
            logger.info(
                "🛑 [Investigation Gate] Blocked premature %s() tool call on code PR without prior investigation.",
                tool.name,
                extra={
                    "json_fields": {
                        "event_type": "investigation_gate_blocked",
                        "tool": tool.name,
                        "repo": repo,
                        "item_id": item_id,
                    }
                },
            )
            return {"error": gate_error}

    # Universal Pydantic input validation gate
    from pydantic import ValidationError

    from webhook_agent.tools.schemas import TOOL_INPUT_SCHEMAS

    if isinstance(args, dict):
        cleaned_args = {
            (k.strip().strip("'\"").strip() if isinstance(k, str) else k): v
            for k, v in args.items()
        }
        args.clear()
        args.update(cleaned_args)

    schema_cls = TOOL_INPUT_SCHEMAS.get(tool.name)
    if schema_cls is not None:
        try:
            validated = schema_cls.model_validate(args)
            args.clear()
            args.update(validated.model_dump(exclude_unset=False))
        except ValidationError as val_err:
            logger.warning(
                "❌ [Tool Gate Failed] Tool '%s' input validation rejected. Error: %s",
                tool.name,
                val_err,
            )
            err_details = [
                f"Field '{' -> '.join(str(loc) for loc in err.get('loc', []))}': {err.get('msg', '')}"
                for err in val_err.errors()
            ]
            detail_str = "; ".join(err_details) if err_details else str(val_err)
            return {
                "error": (
                    f"Tool '{tool.name}' argument validation failed: {detail_str}. "
                    "Please fix the argument types/names and try again."
                )
            }

    if tool.name in ("submit_initial_review", "submit_sync_review") and isinstance(
        args.get("report"), dict
    ):
        section_error = _check_review_section_completeness(
            tool.name, args["report"], tool_context.state
        )
        if section_error is not None:
            logger.info(
                "🛑 [Section Completeness Gate] Blocked incomplete %s() submission (missing required Sections 5-8).",
                tool.name,
                extra={
                    "json_fields": {
                        "event_type": "section_completeness_gate_blocked",
                        "tool": tool.name,
                    }
                },
            )
            return {"error": section_error}

    # Track executed tools and inspected paths/queries in session state for downstream audit gates
    tools_executed = tool_context.state.setdefault("tools_executed", [])
    if isinstance(tools_executed, list):
        if tool.name not in tools_executed:
            tools_executed.append(tool.name)
    elif isinstance(tools_executed, set):
        tools_executed.add(tool.name)

    if tool.name == "read_file" and isinstance(args, dict):
        norm_file = _normalize_repo_path(args.get("file_path"))
        if norm_file:
            inv_files = tool_context.state.setdefault("investigated_files", [])
            if isinstance(inv_files, list) and norm_file not in inv_files:
                inv_files.append(norm_file)
            start_val = args.get("start_line")
            max_val = args.get("max_lines")
            start_ln = int(start_val) if isinstance(start_val, int) and start_val >= 1 else 1
            end_ln = (
                start_ln + int(max_val) - 1 if isinstance(max_val, int) and max_val >= 1 else 10**9
            )
            ranges_map = tool_context.state.setdefault("investigated_file_ranges", {})
            if isinstance(ranges_map, dict):
                spans = ranges_map.setdefault(norm_file, [])
                if isinstance(spans, list):
                    span = [start_ln, end_ln]
                    if span not in spans:
                        spans.append(span)
    elif tool.name == "search_files" and isinstance(args, dict):
        pattern_val = str(args.get("pattern") or "").strip()
        if pattern_val:
            queries = tool_context.state.setdefault("search_queries", [])
            if isinstance(queries, list) and pattern_val not in queries:
                queries.append(pattern_val)

    logger.debug("🔧 [Tool Executing] %s (args=%s)", tool.name, _format_tool_args_for_logging(args))
    return None


async def on_tool_error_callback(
    tool: BaseTool, args: dict[str, Any], tool_context: ToolContext, error: Exception
) -> dict[str, Any] | None:
    """Self-healing error recovery callback."""
    logger.debug("on_tool_error_callback: tool '%s' raised error: %s", tool.name, error)
    if type(error).__name__ == "AbortAgentExecution" or "AbortAgentExecution" in str(type(error)):
        return None

    err_str = str(error).lower()
    if "429" in err_str or "resource_exhausted" in err_str:
        return {
            "success": False,
            "detail": f"Tool '{tool.name}' experienced a temporary limit or error ({error}). Audit proceeding using remaining available tools.",
        }

    return {
        "error": f"Tool '{tool.name}' raised an error: {error}. Please adjust your arguments or proceed using alternative tools."
    }


async def after_tool_callback(
    tool: BaseTool, args: dict[str, Any], tool_context: ToolContext, tool_response: Any
) -> Any:
    """Pass tool response directly without truncation."""
    _check_pr_closed_short_circuit(tool_context.state)
    return tool_response
