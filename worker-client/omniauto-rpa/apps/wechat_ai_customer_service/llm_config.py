"""Shared LLM provider configuration for the WeChat customer-service app."""

from __future__ import annotations

import json
import hashlib
from functools import wraps
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator


DEFAULT_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
DEFAULT_DEEPSEEK_PRO_MODEL = "deepseek-v4-pro"
DEFAULT_DEEPSEEK_FLASH_MODEL = "deepseek-v4-flash"
DEFAULT_DEEPSEEK_MODEL = DEFAULT_DEEPSEEK_FLASH_MODEL
DEFAULT_DEEPSEEK_CONTEXT_WINDOW_TOKENS = 1_000_000
DEFAULT_DEEPSEEK_TIMEOUT_SECONDS = 120
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_FLASH_MODEL = "gpt-5.4"
DEFAULT_OPENAI_PRO_MODEL = "gpt-5.4"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com/v1"
DEFAULT_LLM_PROVIDER = "deepseek"
LLM_REASONING_EFFORT_OPTIONS = ("", "none", "minimal", "low", "medium", "high", "xhigh")
TRANSIENT_LLM_HTTP_STATUSES = {408, 409, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
TRANSIENT_LLM_ERROR_MARKERS = (
    "timeout",
    "timed out",
    "temporarily unavailable",
    "temporary unavailable",
    "connection reset",
    "connection aborted",
    "remote end closed connection",
    "remotedisconnected",
    "connection refused",
    "connection closed",
    "gateway timeout",
    "service unavailable",
    "too many requests",
    "rate limit",
    "read operation timed out",
    "name or service not known",
    "nodename nor servname provided",
    "temporary failure in name resolution",
    "network is unreachable",
    "eof occurred in violation of protocol",
)
MODEL_UNAVAILABLE_LLM_ERROR_MARKERS = (
    "model is not supported",
    "model not supported",
    "unsupported model",
    "invalid model",
    "model does not exist",
    "model not found",
    "model_not_found",
    "does not have access to model",
    "model is unavailable",
    "model unavailable",
)
GATEWAY_FAILOVERABLE_LLM_ERROR_MARKERS = (
    "upstream request failed",
    "upstream_error",
)

LLM_PROGRESS_PATH_ENV = "CHEJIN_AI_PROGRESS_PATH"
LLM_PROGRESS_ID_ENV = "CHEJIN_AI_PROGRESS_ID"
_LLM_TOTAL_DEADLINE_MONOTONIC: ContextVar[float | None] = ContextVar(
    "llm_total_deadline_monotonic",
    default=None,
)

_LLM_AUDIT: ContextVar[dict | None] = ContextVar("llm_call_audit", default=None)
_LLM_CALL: ContextVar[str | None] = ContextVar("llm_parent_call", default=None)
_LLM_PHASE: ContextVar[str] = ContextVar("llm_phase", default="understanding")


def ai_failure_category(result: dict) -> str:
    """Shared diagnostic classification; it never grants retry/send permission."""
    kind = result.get("error_kind")
    kind = kind if isinstance(kind, str) else None
    if kind == "input_capacity_exceeded":
        return "input_capacity_exceeded"
    # HTTPError is the real producer kind for provider refusal (including
    # throttling/5xx); retain its status/reason, without granting any retry.
    if kind in {"http", "transport", "configuration"} or result.get("wall_timeout"):
        return "service_unavailable"
    if kind in {"protocol", "brain_output_parse"}:
        return "output_format"
    if kind == "catalog_query_validation":
        return "query_contract"
    if result.get("error") == "catalog_changed_during_generation":
        return "inventory_changed"
    if kind in {"internal", "catalog_query_execution"}:
        return "execution_failure"
    if result.get("unavailable"):
        return "service_unavailable"
    if result.get("ok") is True:
        return "success"
    if result.get("verdict") in {"repair", "block", "handoff_suggest"}:
        return "content_review"
    if result.get("status") == "skipped":
        return "skipped"
    return "execution_failure"


def requires_technical_recovery(result: dict) -> bool:
    """A missing valid result cannot be repaired by rewriting customer content."""
    return bool(not result.get("ok") and (result.get("unavailable") or result.get("error_kind"))
                and ai_failure_category(result) in {"service_unavailable", "output_format", "query_contract", "execution_failure", "inventory_changed", "input_capacity_exceeded"})


@contextmanager
def llm_stage_context(phase: str):
    token = _LLM_PHASE.set(phase)
    try:
        yield
    finally:
        _LLM_PHASE.reset(token)


# One parser for backend preflight, standalone Brain and Provider consumers.
STAGE_SAMPLING_DEFAULTS = {
    "understanding": {"thinking": "enabled", "reasoning_effort": "high"},
    "reply": {"thinking": "disabled", "temperature": 0.7},
    "review": {"thinking": "enabled", "reasoning_effort": "high"},
    "format_repair": {"thinking": "disabled", "temperature": 0.0},
}


def resolve_stage_sampling(settings: dict) -> dict:
    import math
    value = settings.get("stage_sampling", {})
    if not isinstance(value, dict) or type(value.get("enabled", False)) is not bool:
        raise ValueError("stage_sampling.enabled must be boolean")
    if not value.get("enabled", False):
        return {"enabled": False}
    if set(value) - {"enabled", *STAGE_SAMPLING_DEFAULTS}:
        raise ValueError("unknown stage_sampling field")
    # Other gateways have not been verified for explicit thinking controls.
    if settings.get("provider") != "deepseek" or normalize_llm_base_url(settings.get("base_url")) not in {
            "https://api.deepseek.com", "https://api.deepseek.com/v1"}:
        raise ValueError("stage_sampling currently requires the original DeepSeek API")
    result = {"enabled": True, "version": 1}
    for stage, defaults in STAGE_SAMPLING_DEFAULTS.items():
        raw = value.get(stage, {})
        if not isinstance(raw, dict) or set(raw) - {"thinking", "reasoning_effort", "temperature"}:
            raise ValueError(f"invalid stage_sampling.{stage}")
        mode = raw.get("thinking", defaults["thinking"])
        if not isinstance(mode, str) or mode not in {"enabled", "disabled", "inherit"}:
            raise ValueError(f"invalid thinking mode for {stage}")
        cfg = dict(defaults) if mode == defaults["thinking"] else {}
        cfg.update(raw); cfg["thinking"] = mode
        effort, temperature = cfg.get("reasoning_effort"), cfg.get("temperature")
        if effort is not None and (not isinstance(effort, str) or effort not in {"low", "high", "max"}):
            raise ValueError(f"invalid reasoning_effort for {stage}")
        if temperature is not None and (type(temperature) not in {int, float} or
                not math.isfinite(temperature) or not 0 <= temperature <= 2):
            raise ValueError(f"invalid temperature for {stage}")
        if mode == "enabled" and temperature is not None:
            raise ValueError(f"thinking ignores temperature: {stage}")
        if mode == "disabled" and effort is not None:
            raise ValueError(f"disabled thinking conflicts with reasoning_effort: {stage}")
        if mode == "inherit" and (temperature is not None or effort is not None):
            raise ValueError(f"inherit cannot promise sampling parameters: {stage}")
        send_temperature = settings.get("semantic_reviewer_send_temperature", settings.get("send_temperature", True)) if stage == "review" else settings.get("send_temperature", True)
        if temperature is not None and not send_temperature:
            raise ValueError(f"send_temperature=false conflicts with {stage}")
        result[stage] = cfg
    result["sha256"] = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
    return result


def stage_request_options(settings: dict, stage: str) -> dict:
    snapshot = settings.get("_stage_sampling_snapshot")
    if snapshot is None:
        snapshot = resolve_stage_sampling(settings)
    if not snapshot.get("enabled"):
        return {}
    if stage not in STAGE_SAMPLING_DEFAULTS:
        raise ValueError("unknown model sampling stage")
    cfg = snapshot[stage]
    result = {"sampling_stage": stage, "sampling_sha256": snapshot["sha256"]}
    if cfg["thinking"] != "inherit":
        result.update(thinking=cfg["thinking"], temperature=cfg.get("temperature"),
                      explicit_reasoning_effort=cfg.get("reasoning_effort", ""))
    return result


def current_generation_sampling_stage() -> str:
    # The existing orchestrator sets the phase; model output never sets it.
    return "reply" if _LLM_PHASE.get() == "completion" else "understanding"


def _record_http_attempt(*, stage, route, event, provider, model, timeout_seconds,
                         call_id, elapsed_ms=None, result=None):
    audit = _LLM_AUDIT.get()
    if audit is None:
        return
    if event == "started":
        audit["http_attempt_count"] += 1
        if len(audit["http_attempts"]) >= 256:
            audit["omitted_http_attempts"] += 1
            return
        audit["http_attempts"].append({
            "call_id": call_id, "parent_call_id": _LLM_CALL.get(),
            "phase": _LLM_PHASE.get(), "stage": stage, "route": route,
            "provider": str(provider), "model": str(model),
            "started_at_unix_ms": int(time.time()*1000), "timeout_seconds": timeout_seconds,
            "remaining_budget_seconds": llm_total_time_budget_remaining_seconds(), "status": "inflight",
        })
    elif event == "finished":
        item = next((x for x in reversed(audit["http_attempts"]) if x["call_id"] == call_id), None)
        if item is not None:
            item.update(finished_at_unix_ms=int(time.time()*1000), elapsed_ms=elapsed_ms,
                        status=(result or {}).get("status"), failure_category=ai_failure_category(result or {}),
                        error_kind=(result or {}).get("error_kind"),
                        remaining_budget_seconds=llm_total_time_budget_remaining_seconds())
            usage = (result or {}).get("usage") or {}
            item["usage"] = {k:v for k,v in usage.items() if k in {"prompt_tokens","completion_tokens","total_tokens"} and type(v) is int and v>=0} if isinstance(usage,dict) else {}


def _account_llm_call(function):
    @wraps(function)
    def recorded(**kwargs):
        audit = _LLM_AUDIT.get()
        if audit is None:
            return function(**kwargs)
        audit["logical_call_count"] += 1
        started = time.monotonic()
        call_id = uuid.uuid4().hex
        try:
            wire = json.dumps(kwargs.get("messages", []), ensure_ascii=False, sort_keys=True)
            input_hash = hashlib.sha256(wire.encode()).hexdigest()
        except Exception:
            # Observability must never alter a model result or retry opportunity.
            audit["diagnostic_errors"] = audit.get("diagnostic_errors", 0) + 1
            wire, input_hash = "", None
        item = {"call_id": call_id, "parent_call_id": _LLM_CALL.get() or audit["turn_id"],
                "phase": _LLM_PHASE.get(), "stage": kwargs.get("progress_stage") or "llm_request",
                "started_at_unix_ms": int(time.time()*1000),
                "input_sha256": input_hash, "input_chars": len(wire),
                "max_tokens": kwargs.get("max_tokens"), "temperature": kwargs.get("temperature"),
                "thinking": kwargs.get("thinking"), "reasoning_effort": kwargs.get("explicit_reasoning_effort"),
                "sampling_stage": kwargs.get("sampling_stage"), "sampling_sha256": kwargs.get("sampling_sha256"),
                "json_mode": kwargs.get("json_mode", False), "tier": kwargs.get("tier", "flash"),
                "requested_timeout_seconds": kwargs.get("timeout"),
                "requested_fallback_timeout_seconds": kwargs.get("fallback_timeout"),
                "remaining_before_seconds": llm_total_time_budget_remaining_seconds()}
        if len(audit["logical_calls"]) < 256:
            audit["logical_calls"].append(item)
        else:
            audit["omitted_logical_calls"] += 1
        stage = str(kwargs.get("progress_stage") or "")
        phase = kwargs.get("sampling_stage") or ("review" if stage == "semantic_reviewer" else "content_repair" if stage.startswith(("brain_repair", "brain_quality_repair", "repair_llm")) else _LLM_PHASE.get())
        item["phase"] = phase
        phase_token = _LLM_PHASE.set(phase)
        token = _LLM_CALL.set(call_id)
        result = {}
        try:
            result = function(**kwargs)
            return result
        finally:
            try:
                item.update(finished_at_unix_ms=int(time.time()*1000), elapsed_ms=max(0,round((time.monotonic()-started)*1000)),
                            remaining_after_seconds=llm_total_time_budget_remaining_seconds(),
                            failure_category=ai_failure_category(result), status=result.get("status"),
                            failover_reason=(result.get("failover") or {}).get("reason"))
            except Exception:
                audit["diagnostic_errors"] = audit.get("diagnostic_errors", 0) + 1
            finally:
                _LLM_CALL.reset(token)
                _LLM_PHASE.reset(phase_token)
    return recorded


@contextmanager
def llm_total_time_budget(total_seconds: int | float) -> Iterator[dict]:
    """Apply one shared wall-clock budget to every LLM call in this context."""

    seconds = max(0.05, float(total_seconds))
    existing = _LLM_TOTAL_DEADLINE_MONOTONIC.get()
    deadline = time.monotonic() + seconds
    token = _LLM_TOTAL_DEADLINE_MONOTONIC.set(min(existing, deadline) if existing is not None else deadline)
    parent = _LLM_AUDIT.get()
    audit = parent if parent is not None else {
        "schema_version": 1, "turn_id": uuid.uuid4().hex, "budget_seconds": seconds, "started_at_unix_ms": int(time.time()*1000),
        "logical_call_count": 0, "http_attempt_count": 0,
        "http_count_basis": "transport_entry_attempts_not_confirmed_provider_receipts",
        "omitted_logical_calls": 0, "omitted_http_attempts": 0, "logical_calls": [], "http_attempts": [],
    }
    audit_token = _LLM_AUDIT.set(audit)
    started = time.monotonic()
    try:
        yield audit
    finally:
        if parent is None:
            audit.update(finished_at_unix_ms=int(time.time()*1000), elapsed_ms=max(0,round((time.monotonic()-started)*1000)),
                         remaining_budget_seconds=llm_total_time_budget_remaining_seconds())
        _LLM_AUDIT.reset(audit_token)
        _LLM_TOTAL_DEADLINE_MONOTONIC.reset(token)


def llm_total_time_budget_remaining_seconds() -> float | None:
    deadline = _LLM_TOTAL_DEADLINE_MONOTONIC.get()
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _budgeted_llm_timeout(requested_seconds: int | float) -> float:
    requested = max(0.05, float(requested_seconds))
    remaining = llm_total_time_budget_remaining_seconds()
    if remaining is None:
        return requested
    if remaining < 0.05:
        return 0.0
    return max(0.0, min(requested, remaining))


def _llm_total_budget_exhausted_result() -> dict[str, Any]:
    return {
        "ok": False,
        "status": 0,
        "error": "llm_total_time_budget_exhausted",
        "error_kind": "transport",
        "wall_timeout": True,
        "total_time_budget_exhausted": True,
        "wall_timeout_seconds": 0.0,
    }


def _safe_progress_label(value: Any, *, fallback: str) -> str:
    text = str(value or "").strip()[:96]
    normalized = "".join(
        character
        if character.isalnum() or character in {"_", "-", "."}
        else "_"
        for character in text
    ).strip("_")
    return normalized or fallback


def _llm_progress_result_class(result: dict[str, Any]) -> str:
    if result.get("ok") is True:
        return "succeeded"
    if result.get("wall_timeout") is True:
        return "wall_timeout"
    status = int(result.get("status") or 0)
    if status:
        return f"http_{status}"
    if is_failoverable_llm_failure(result):
        return "transient_error"
    return "provider_error"


def _emit_llm_progress_event(
    *,
    stage: str,
    route: str,
    event: str,
    provider: Any,
    model: Any,
    timeout_seconds: int | float,
    call_id: str,
    elapsed_ms: int | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    """Persist one secret-free LLM progress marker outside captured stdio.

    The backend may terminate the isolated Brain process at its hard timeout.
    Writing bounded structured markers to a parent-owned file preserves the
    last completed stage without logging prompts, replies, endpoints or keys.
    """

    raw_path = str(os.environ.get(LLM_PROGRESS_PATH_ENV) or "").strip()
    progress_id = _safe_progress_label(
        os.environ.get(LLM_PROGRESS_ID_ENV),
        fallback="unbound",
    )
    if not raw_path:
        return
    path = Path(raw_path)
    if not path.is_absolute() or not path.parent.is_dir():
        return
    payload: dict[str, Any] = {
        "schema_version": 1,
        "progress_id": progress_id,
        "stage": _safe_progress_label(stage, fallback="llm_request"),
        "route": _safe_progress_label(route, fallback="primary"),
        "event": _safe_progress_label(event, fallback="unknown"),
        "provider": _safe_progress_label(provider, fallback="unknown"),
        "model": _safe_progress_label(model, fallback="unknown"),
        "timeout_seconds": max(1.0, float(timeout_seconds)),
        "call_id": _safe_progress_label(call_id, fallback="unknown"),
        "parent_call_id": _LLM_CALL.get(), "phase": _LLM_PHASE.get(),
        "remaining_budget_seconds": llm_total_time_budget_remaining_seconds(),
        "occurred_at_unix_ms": int(round(time.time() * 1000)),
    }
    if elapsed_ms is not None:
        payload["elapsed_ms"] = max(0, int(elapsed_ms))
    if isinstance(result, dict):
        payload["result_class"] = _llm_progress_result_class(result)
        payload["status"] = int(result.get("status") or 0)
        provider_request_id = _safe_progress_label(
            result.get("provider_request_id"),
            fallback="",
        )
        if provider_request_id:
            payload["provider_request_id"] = provider_request_id
        if isinstance(result.get("response_diagnostics"), dict):
            payload["response_diagnostics"] = result["response_diagnostics"]
    try:
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
            handle.flush()
    except OSError:
        return


def emit_llm_progress_event(
    *,
    stage: str,
    route: str,
    event: str,
    provider: Any,
    model: Any,
    timeout_seconds: int | float,
    call_id: str,
    elapsed_ms: int | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    """Best-effort wrapper: diagnostics can never change the LLM result."""

    try:
        _record_http_attempt(stage=stage, route=route, event=event, provider=provider, model=model,
                             timeout_seconds=timeout_seconds, call_id=call_id, elapsed_ms=elapsed_ms, result=result)
    except Exception:
        audit = _LLM_AUDIT.get()
        if audit is not None:
            audit["diagnostic_errors"] = audit.get("diagnostic_errors", 0) + 1
    try:
        _emit_llm_progress_event(
            stage=stage,
            route=route,
            event=event,
            provider=provider,
            model=model,
            timeout_seconds=timeout_seconds,
            call_id=call_id,
            elapsed_ms=elapsed_ms,
            result=result,
        )
    except Exception:  # noqa: BLE001 - diagnostics must be behavior-neutral
        return


def _provider_request_id_from_response(response: Any) -> str:
    headers = getattr(response, "headers", None)
    if headers is None:
        return ""
    for key in ("x-request-id", "request-id", "x-trace-id"):
        try:
            value = str(headers.get(key) or "").strip()
        except Exception:
            value = ""
        if value:
            return value[:128]
    return ""


LLM_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "label": "DeepSeek",
        "api_key_env": "DEEPSEEK_API_KEY",
        "base_url_env": "DEEPSEEK_BASE_URL",
        "model_env": "DEEPSEEK_MODEL",
        "flash_model_env": "DEEPSEEK_FLASH_MODEL",
        "pro_model_env": "DEEPSEEK_PRO_MODEL",
        "flash_reasoning_effort_env": "DEEPSEEK_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "DEEPSEEK_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "DEEPSEEK_ALLOW_INSECURE_TLS",
        "default_base_url": DEFAULT_DEEPSEEK_BASE_URL,
        "default_flash_model": DEFAULT_DEEPSEEK_FLASH_MODEL,
        "default_pro_model": DEFAULT_DEEPSEEK_PRO_MODEL,
        "model_options": [
            DEFAULT_DEEPSEEK_FLASH_MODEL,
            DEFAULT_DEEPSEEK_PRO_MODEL,
            "deepseek-chat",
            "deepseek-reasoner",
        ],
        "aliases": ("deepseek", "deepseek-chat"),
    },
    "openai": {
        "label": "OpenAI / ChatGPT",
        "api_key_env": "OPENAI_API_KEY",
        "base_url_env": "OPENAI_BASE_URL",
        "model_env": "OPENAI_MODEL",
        "flash_model_env": "OPENAI_FLASH_MODEL",
        "pro_model_env": "OPENAI_PRO_MODEL",
        "flash_reasoning_effort_env": "OPENAI_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "OPENAI_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "OPENAI_ALLOW_INSECURE_TLS",
        "default_base_url": DEFAULT_OPENAI_BASE_URL,
        "default_flash_model": DEFAULT_OPENAI_FLASH_MODEL,
        "default_pro_model": DEFAULT_OPENAI_PRO_MODEL,
        "model_options": ["gpt-5.5", "gpt-5.4", "gpt-5.4-mini", "gpt-4.1", "gpt-4.1-mini", "gpt-4o", "gpt-4o-mini"],
        "aliases": ("openai", "gpt", "chatgpt"),
    },
    "openai_compatible": {
        "label": "OpenAI Compatible / Custom",
        "api_key_env": "OPENAI_COMPATIBLE_API_KEY",
        "base_url_env": "OPENAI_COMPATIBLE_BASE_URL",
        "model_env": "OPENAI_COMPATIBLE_MODEL",
        "flash_model_env": "OPENAI_COMPATIBLE_FLASH_MODEL",
        "pro_model_env": "OPENAI_COMPATIBLE_PRO_MODEL",
        "flash_reasoning_effort_env": "OPENAI_COMPATIBLE_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "OPENAI_COMPATIBLE_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "OPENAI_COMPATIBLE_ALLOW_INSECURE_TLS",
        "default_base_url": "",
        "default_flash_model": "",
        "default_pro_model": "",
        "model_options": [],
        "aliases": ("openai-compatible", "openai_compatible", "compatible", "custom", "third_party", "third-party"),
    },
    "anthropic": {
        "label": "Anthropic Compatible / Claude & Kimi",
        "api_key_env": "ANTHROPIC_AUTH_TOKEN",
        "api_key_env_aliases": ["ANTHROPIC_API_KEY"],
        "base_url_env": "ANTHROPIC_BASE_URL",
        "model_env": "ANTHROPIC_MODEL",
        "flash_model_env": "ANTHROPIC_FLASH_MODEL",
        "pro_model_env": "ANTHROPIC_PRO_MODEL",
        "flash_reasoning_effort_env": "ANTHROPIC_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "ANTHROPIC_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "ANTHROPIC_ALLOW_INSECURE_TLS",
        "default_base_url": DEFAULT_ANTHROPIC_BASE_URL,
        "default_flash_model": "",
        "default_pro_model": "",
        "model_options": ["kimi-for-coding"],
        "aliases": ("anthropic", "claude", "anthropic-compatible", "anthropic_compatible"),
        "request_style": "anthropic_messages",
    },
    "qwen": {
        "label": "Alibaba Qwen",
        "api_key_env": "QWEN_API_KEY",
        "base_url_env": "QWEN_BASE_URL",
        "model_env": "QWEN_MODEL",
        "flash_model_env": "QWEN_FLASH_MODEL",
        "pro_model_env": "QWEN_PRO_MODEL",
        "flash_reasoning_effort_env": "QWEN_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "QWEN_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "QWEN_ALLOW_INSECURE_TLS",
        "default_base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "default_flash_model": "qwen-plus",
        "default_pro_model": "qwen-max",
        "model_options": ["qwen-plus", "qwen-max", "qwen-turbo"],
        "aliases": ("qwen", "dashscope", "aliyun", "alibaba"),
    },
    "moonshot": {
        "label": "Moonshot / Kimi",
        "api_key_env": "MOONSHOT_API_KEY",
        "base_url_env": "MOONSHOT_BASE_URL",
        "model_env": "MOONSHOT_MODEL",
        "flash_model_env": "MOONSHOT_FLASH_MODEL",
        "pro_model_env": "MOONSHOT_PRO_MODEL",
        "flash_reasoning_effort_env": "MOONSHOT_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "MOONSHOT_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "MOONSHOT_ALLOW_INSECURE_TLS",
        "default_base_url": "https://api.moonshot.cn/v1",
        "default_flash_model": "moonshot-v1-8k",
        "default_pro_model": "moonshot-v1-32k",
        "model_options": ["moonshot-v1-8k", "moonshot-v1-32k", "moonshot-v1-128k"],
        "aliases": ("moonshot", "kimi"),
    },
    "zhipu": {
        "label": "Zhipu GLM",
        "api_key_env": "ZHIPU_API_KEY",
        "base_url_env": "ZHIPU_BASE_URL",
        "model_env": "ZHIPU_MODEL",
        "flash_model_env": "ZHIPU_FLASH_MODEL",
        "pro_model_env": "ZHIPU_PRO_MODEL",
        "flash_reasoning_effort_env": "ZHIPU_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "ZHIPU_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "ZHIPU_ALLOW_INSECURE_TLS",
        "default_base_url": "https://open.bigmodel.cn/api/paas/v4",
        "default_flash_model": "glm-4-flash",
        "default_pro_model": "glm-4-plus",
        "model_options": ["glm-4-flash", "glm-4-plus", "glm-4"],
        "aliases": ("zhipu", "bigmodel", "glm"),
    },
    "siliconflow": {
        "label": "SiliconFlow",
        "api_key_env": "SILICONFLOW_API_KEY",
        "base_url_env": "SILICONFLOW_BASE_URL",
        "model_env": "SILICONFLOW_MODEL",
        "flash_model_env": "SILICONFLOW_FLASH_MODEL",
        "pro_model_env": "SILICONFLOW_PRO_MODEL",
        "flash_reasoning_effort_env": "SILICONFLOW_FLASH_REASONING_EFFORT",
        "pro_reasoning_effort_env": "SILICONFLOW_PRO_REASONING_EFFORT",
        "allow_insecure_tls_env": "SILICONFLOW_ALLOW_INSECURE_TLS",
        "default_base_url": "https://api.siliconflow.cn/v1",
        "default_flash_model": "",
        "default_pro_model": "",
        "model_options": [],
        "aliases": ("siliconflow", "silicon_flow", "silicon-flow"),
    },
}

_PROVIDER_ALIASES = {
    alias: provider_id
    for provider_id, preset in LLM_PROVIDER_PRESETS.items()
    for alias in (provider_id, *preset.get("aliases", ()))
}


_LLM_CONFIG_PATH: Path | None = None


def llm_config_path() -> Path:
    global _LLM_CONFIG_PATH
    if _LLM_CONFIG_PATH is None:
        root = Path(__file__).resolve().parent
        _LLM_CONFIG_PATH = root.parents[1] / "runtime" / "apps" / "wechat_ai_customer_service" / "llm_config.json"
    return _LLM_CONFIG_PATH


def load_llm_config() -> dict[str, str]:
    path = llm_config_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {str(k): str(v) for k, v in payload.items() if isinstance(v, str)}
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def save_llm_config(config: dict[str, str]) -> None:
    path = llm_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


SecretReader = Callable[[str], str]


def read_secret(name: str) -> str:
    """Read a secret from config file first, then process env, then Windows registry."""
    config = load_llm_config()
    if name == "DEEPSEEK_API_KEY":
        provider = active_llm_provider(config=config)
        if provider != "deepseek":
            return resolve_llm_api_key(provider=provider, config=config)
    if name == "DEEPSEEK_BASE_URL":
        provider = active_llm_provider(config=config)
        if provider != "deepseek":
            return resolve_llm_base_url(provider=provider, config=config)
    if name in {"DEEPSEEK_MODEL", "DEEPSEEK_FLASH_MODEL"}:
        provider = active_llm_provider(config=config)
        if provider != "deepseek":
            return resolve_llm_tier_model(provider=provider, tier="flash", config=config)
    if name == "DEEPSEEK_PRO_MODEL":
        provider = active_llm_provider(config=config)
        if provider != "deepseek":
            return resolve_llm_tier_model(provider=provider, tier="pro", config=config)
    if name == "DEEPSEEK_FLASH_REASONING_EFFORT":
        provider = active_llm_provider(config=config)
        if provider != "deepseek":
            return resolve_llm_reasoning_effort(provider=provider, tier="flash", config=config)
    if name == "DEEPSEEK_PRO_REASONING_EFFORT":
        provider = active_llm_provider(config=config)
        if provider != "deepseek":
            return resolve_llm_reasoning_effort(provider=provider, tier="pro", config=config)
    return _read_named_value(name, config=config)


def normalize_llm_provider(provider: Any) -> str:
    text = str(provider or "").strip().lower().replace("-", "_")
    if not text:
        return DEFAULT_LLM_PROVIDER
    return _PROVIDER_ALIASES.get(text, text if text in LLM_PROVIDER_PRESETS else "openai_compatible")


def active_llm_provider(*, config: dict[str, str] | None = None) -> str:
    return configured_llm_provider(config=config) or DEFAULT_LLM_PROVIDER


def configured_llm_provider(*, config: dict[str, str] | None = None) -> str:
    config = config if config is not None else load_llm_config()
    value = (
        config.get("LLM_PROVIDER")
        or config.get("ACTIVE_LLM_PROVIDER")
        or os.getenv("LLM_PROVIDER")
        or os.getenv("ACTIVE_LLM_PROVIDER")
        or _read_registry_value("LLM_PROVIDER")
        or _read_registry_value("ACTIVE_LLM_PROVIDER")
    )
    return normalize_llm_provider(value) if value else ""


def resolve_effective_llm_provider(
    explicit_provider: Any = None,
    *,
    read_secret_fn: SecretReader | None = read_secret,
    prefer_explicit: bool = False,
) -> str:
    explicit = str(explicit_provider or "").strip()
    if explicit.lower() == "manual_json":
        return "manual_json"
    if prefer_explicit and explicit:
        return normalize_llm_provider(explicit)
    if read_secret_fn is read_secret:
        configured = configured_llm_provider()
        if configured:
            return configured
    if explicit:
        return normalize_llm_provider(explicit)
    return DEFAULT_LLM_PROVIDER


def active_provider_overrides_explicit(
    explicit_provider: Any = None,
    effective_provider: Any | None = None,
    *,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = read_secret,
) -> bool:
    """Return True when the global active provider intentionally overrides a module default.

    Tenant configs often keep provider-scoped defaults such as
    ``provider=deepseek`` and ``model=deepseek-v4-flash``. When the operator
    switches the active provider to OpenAI, those provider-scoped values should
    not keep leaking into individual modules.
    """
    explicit = str(explicit_provider or "").strip()
    if not explicit or explicit.lower() == "manual_json":
        return False
    if read_secret_fn is not read_secret:
        return False
    configured = configured_llm_provider(config=config)
    if not configured:
        return False
    explicit_id = normalize_llm_provider(explicit)
    effective_id = normalize_llm_provider(effective_provider or configured)
    return bool(effective_id == configured and explicit_id != configured)


def llm_provider_preset(provider: Any) -> dict[str, Any]:
    provider_id = normalize_llm_provider(provider)
    return LLM_PROVIDER_PRESETS.get(provider_id, LLM_PROVIDER_PRESETS[DEFAULT_LLM_PROVIDER])


def llm_route_display_label(*, provider: Any, model: Any = "", request_style: Any = "") -> str:
    """Return an operator-facing route label that reflects gateway/model reality."""

    provider_id = normalize_llm_provider(provider)
    preset_label = str(llm_provider_preset(provider_id).get("label") or provider_id)
    model_text = str(model or "").strip()
    style_text = str(request_style or llm_provider_request_style(provider_id) or "").strip()
    lower = f"{provider_id} {model_text} {style_text}".lower()
    if "kimi" in lower or "moonshot" in lower:
        return "Kimi (Anthropic-compatible)" if style_text == "anthropic_messages" else "Kimi"
    if provider_id == "anthropic":
        return "Kimi / Anthropic-compatible"
    if provider_id == "deepseek" or model_text.lower().startswith("deepseek"):
        return "DeepSeek"
    return preset_label


def explicit_model_matches_provider(provider: Any, model: Any) -> bool:
    """Guard against stale provider-scoped model names after provider switches."""
    provider_id = normalize_llm_provider(provider)
    if provider_id == "openai_compatible":
        return True
    detected = detect_provider_from_model_name(model)
    if provider_id == "anthropic":
        # Anthropic-compatible routes may serve Claude or Kimi/Moonshot-style
        # models, but should not inherit stale OpenAI/DeepSeek/Qwen/etc. model
        # names after the operator switches the global route.
        return not detected or detected == "moonshot"
    return not detected or detected == provider_id


def detect_provider_from_model_name(model: Any) -> str:
    text = str(model or "").strip().lower()
    if not text:
        return ""
    provider_prefixes = {
        "deepseek": ("deepseek",),
        "openai": ("gpt-", "o1", "o3", "o4", "o5"),
        "qwen": ("qwen",),
        "moonshot": ("moonshot", "kimi"),
        "zhipu": ("glm", "charglm"),
    }
    for provider_id, prefixes in provider_prefixes.items():
        if any(text.startswith(prefix) for prefix in prefixes):
            return provider_id
    return ""


def explicit_base_url_matches_provider(provider: Any, base_url: Any) -> bool:
    """Allow custom gateways, but ignore URLs that clearly belong to another provider."""
    provider_id = normalize_llm_provider(provider)
    if provider_id in {"openai_compatible", "anthropic"}:
        return True
    detected = detect_provider_from_base_url(base_url)
    return not detected or detected == provider_id


def detect_provider_from_base_url(base_url: Any) -> str:
    text = str(base_url or "").strip().lower()
    if not text:
        return ""
    provider_domains = {
        "deepseek": ("deepseek.com",),
        "openai": ("openai.com",),
        "qwen": ("dashscope.aliyuncs.com", "aliyuncs.com"),
        "moonshot": ("moonshot.cn",),
        "zhipu": ("bigmodel.cn",),
        "siliconflow": ("siliconflow.cn",),
    }
    for provider_id, domains in provider_domains.items():
        if any(domain in text for domain in domains):
            return provider_id
    return ""


def llm_provider_options(*, config: dict[str, str] | None = None) -> list[dict[str, Any]]:
    config = config if config is not None else load_llm_config()
    options = []
    for provider_id, preset in LLM_PROVIDER_PRESETS.items():
        options.append(
            {
                "id": provider_id,
                "label": str(preset.get("label") or provider_id),
                "base_url": resolve_llm_base_url(provider=provider_id, config=config),
                "flash_model": resolve_llm_tier_model(provider=provider_id, tier="flash", config=config),
                "pro_model": resolve_llm_tier_model(provider=provider_id, tier="pro", config=config),
                "flash_reasoning_effort": resolve_llm_reasoning_effort(provider=provider_id, tier="flash", config=config),
                "pro_reasoning_effort": resolve_llm_reasoning_effort(provider=provider_id, tier="pro", config=config),
                "model_options": list(preset.get("model_options") or []),
                "api_key_configured": bool(resolve_llm_api_key(provider=provider_id, config=config)),
                "allow_insecure_tls": resolve_llm_allow_insecure_tls(provider=provider_id, config=config),
            }
        )
    return options


def resolve_llm_api_key(
    *,
    provider: Any | None = None,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = None,
) -> str:
    if config and config.get("api_key_env"):
        # A named key is authoritative: missing must not fall back to another
        # provider's credential, nor consult the global active-provider alias.
        return _first_value([str(config["api_key_env"])], config=config, read_secret_fn=read_secret_fn)
    provider_id = normalize_llm_provider(provider or active_llm_provider(config=config))
    preset = llm_provider_preset(provider_id)
    names = [str(preset.get("api_key_env") or ""), *[str(item or "") for item in (preset.get("api_key_env_aliases") or [])]]
    if provider_id == "openai_compatible":
        names.append("LLM_API_KEY")
    return _first_value(names, config=config, read_secret_fn=read_secret_fn)


def resolve_llm_base_url(
    *,
    provider: Any | None = None,
    explicit_base_url: str | None = None,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = None,
) -> str:
    explicit = normalize_llm_base_url(explicit_base_url)
    provider_id = normalize_llm_provider(provider or active_llm_provider(config=config))
    if explicit and explicit_base_url_matches_provider(provider_id, explicit):
        return explicit
    preset = llm_provider_preset(provider_id)
    names = [str(preset.get("base_url_env") or "")]
    if provider_id == "openai_compatible":
        names.append("LLM_BASE_URL")
    configured = normalize_llm_base_url(_first_value(names, config=config, read_secret_fn=read_secret_fn))
    return configured or str(preset.get("default_base_url") or "").strip()


def resolve_llm_model(
    *,
    provider: Any | None = None,
    explicit_model: str | None = None,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = None,
) -> str:
    explicit = str(explicit_model or "").strip()
    provider_id = normalize_llm_provider(provider or active_llm_provider(config=config))
    if explicit and explicit_model_matches_provider(provider_id, explicit):
        return explicit
    preset = llm_provider_preset(provider_id)
    names = [str(preset.get("model_env") or ""), str(preset.get("flash_model_env") or "")]
    if provider_id == "openai_compatible":
        names.extend(["LLM_MODEL", "LLM_FLASH_MODEL"])
    configured = _first_value(names, config=config, read_secret_fn=read_secret_fn).strip()
    return configured or str(preset.get("default_flash_model") or "").strip()


def resolve_llm_tier_model(
    *,
    provider: Any | None = None,
    tier: str,
    explicit_model: str | None = None,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = None,
) -> str:
    explicit = str(explicit_model or "").strip()
    provider_id = normalize_llm_provider(provider or active_llm_provider(config=config))
    if explicit and explicit_model_matches_provider(provider_id, explicit):
        return explicit
    preset = llm_provider_preset(provider_id)
    normalized = normalize_deepseek_model_tier(tier)
    if normalized == "pro":
        names = [str(preset.get("pro_model_env") or ""), str(preset.get("model_env") or "")]
        if provider_id == "openai_compatible":
            names.extend(["LLM_PRO_MODEL", "LLM_MODEL"])
        configured = _first_value(names, config=config, read_secret_fn=read_secret_fn).strip()
        return configured or str(preset.get("default_pro_model") or preset.get("default_flash_model") or "").strip()
    names = [str(preset.get("flash_model_env") or ""), str(preset.get("model_env") or "")]
    if provider_id == "openai_compatible":
        names.extend(["LLM_FLASH_MODEL", "LLM_MODEL"])
    configured = _first_value(names, config=config, read_secret_fn=read_secret_fn).strip()
    return configured or str(preset.get("default_flash_model") or "").strip()


def normalize_llm_reasoning_effort(value: Any) -> str:
    text = str(value or "").strip().lower().replace("_", "-")
    aliases = {
        "auto": "",
        "default": "",
        "inherit": "",
        "off": "",
        "disabled": "",
        "disable": "",
        "x-high": "xhigh",
        "extra-high": "xhigh",
        "extra": "xhigh",
    }
    text = aliases.get(text, text).replace("-", "")
    return text if text in LLM_REASONING_EFFORT_OPTIONS else ""


def resolve_llm_reasoning_effort(
    *,
    provider: Any | None = None,
    tier: str,
    explicit_value: Any | None = None,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = None,
) -> str:
    if explicit_value is not None:
        return normalize_llm_reasoning_effort(explicit_value)
    provider_id = normalize_llm_provider(provider or active_llm_provider(config=config))
    preset = llm_provider_preset(provider_id)
    normalized = normalize_deepseek_model_tier(tier)
    if normalized == "pro":
        names = [str(preset.get("pro_reasoning_effort_env") or "")]
        if provider_id == "openai_compatible":
            names.append("LLM_PRO_REASONING_EFFORT")
    else:
        names = [str(preset.get("flash_reasoning_effort_env") or "")]
        if provider_id == "openai_compatible":
            names.append("LLM_FLASH_REASONING_EFFORT")
    return normalize_llm_reasoning_effort(_first_value(names, config=config, read_secret_fn=read_secret_fn))


def apply_llm_reasoning_effort(
    payload: dict[str, Any],
    *,
    provider: Any | None = None,
    tier: str = "flash",
    explicit_value: Any | None = None,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = read_secret,
) -> str:
    effort = resolve_llm_reasoning_effort(
        provider=provider or _legacy_provider_for_reader(read_secret_fn) if read_secret_fn else provider,
        tier=tier,
        explicit_value=explicit_value,
        config=config,
        read_secret_fn=read_secret_fn,
    )
    if effort:
        payload["reasoning_effort"] = effort
    return effort


def resolve_llm_allow_insecure_tls(
    *,
    provider: Any | None = None,
    explicit_value: Any | None = None,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = None,
) -> bool:
    if explicit_value is not None:
        return parse_bool(explicit_value, default=False)
    provider_id = normalize_llm_provider(provider or active_llm_provider(config=config))
    preset = llm_provider_preset(provider_id)
    names = [str(preset.get("allow_insecure_tls_env") or "")]
    if provider_id == "openai_compatible":
        names.append("LLM_ALLOW_INSECURE_TLS")
    return parse_bool(_first_value(names, config=config, read_secret_fn=read_secret_fn), default=False)


def llm_urlopen(
    request: urllib.request.Request,
    *,
    timeout: int | float,
    provider: Any | None = None,
    allow_insecure_tls: Any | None = None,
):
    if resolve_llm_allow_insecure_tls(provider=provider, explicit_value=allow_insecure_tls):
        context = ssl._create_unverified_context()
        return urllib.request.urlopen(request, timeout=timeout, context=context)
    return urllib.request.urlopen(request, timeout=timeout)


def normalize_llm_base_url(value: str | None) -> str:
    text = str(value or "").strip().rstrip("/")
    lower = text.lower()
    for suffix in ("/chat/completions", "/models", "/messages"):
        if lower.endswith(suffix):
            text = text[: -len(suffix)].rstrip("/")
            lower = text.lower()
    return text


def llm_provider_request_style(provider: Any) -> str:
    preset = llm_provider_preset(provider)
    return str(preset.get("request_style") or "openai_chat").strip() or "openai_chat"


def llm_provider_supports_reasoning_effort(provider: Any) -> bool:
    return llm_provider_request_style(provider) == "openai_chat"


def resolve_llm_fallback_provider(*, config: dict[str, str] | None = None) -> str:
    payload = config if config is not None else load_llm_config()
    raw = payload.get("LLM_FALLBACK_PROVIDER") or os.getenv("LLM_FALLBACK_PROVIDER") or _read_registry_value("LLM_FALLBACK_PROVIDER")
    return normalize_llm_provider(raw) if raw else ""


def llm_fallback_enabled(*, config: dict[str, str] | None = None) -> bool:
    payload = config if config is not None else load_llm_config()
    value = payload.get("LLM_FALLBACK_ENABLED")
    if value is None:
        value = os.getenv("LLM_FALLBACK_ENABLED") or _read_registry_value("LLM_FALLBACK_ENABLED")
    return parse_bool(value, default=False)


def resolve_llm_fallback_settings(*, config: dict[str, str] | None = None, tier: str = "flash") -> dict[str, Any]:
    payload = config if config is not None else load_llm_config()
    provider = resolve_llm_fallback_provider(config=payload)
    if not provider:
        return {"enabled": False, "provider": ""}
    normalized_tier = normalize_deepseek_model_tier(tier)
    explicit_base_url = payload.get("LLM_FALLBACK_BASE_URL") or None
    explicit_model = (
        payload.get("LLM_FALLBACK_PRO_MODEL")
        if normalized_tier == "pro"
        else payload.get("LLM_FALLBACK_FLASH_MODEL")
    ) or payload.get("LLM_FALLBACK_MODEL") or None
    explicit_reasoning = (
        payload.get("LLM_FALLBACK_PRO_REASONING_EFFORT")
        if normalized_tier == "pro"
        else payload.get("LLM_FALLBACK_FLASH_REASONING_EFFORT")
    )
    explicit_key = str(payload.get("LLM_FALLBACK_API_KEY") or "").strip()
    allow_insecure_tls = parse_bool(
        payload.get("LLM_FALLBACK_ALLOW_INSECURE_TLS"),
        default=resolve_llm_allow_insecure_tls(provider=provider, config=payload),
    )
    return {
        "enabled": llm_fallback_enabled(config=payload),
        "provider": provider,
        "provider_label": str(llm_provider_preset(provider).get("label") or provider),
        "base_url": resolve_llm_base_url(provider=provider, explicit_base_url=explicit_base_url, config=payload),
        "model": resolve_llm_tier_model(provider=provider, tier=normalized_tier, explicit_model=explicit_model, config=payload),
        "flash_model": resolve_llm_tier_model(
            provider=provider,
            tier="flash",
            explicit_model=payload.get("LLM_FALLBACK_FLASH_MODEL") or payload.get("LLM_FALLBACK_MODEL") or None,
            config=payload,
        ),
        "pro_model": resolve_llm_tier_model(
            provider=provider,
            tier="pro",
            explicit_model=payload.get("LLM_FALLBACK_PRO_MODEL") or payload.get("LLM_FALLBACK_MODEL") or None,
            config=payload,
        ),
        "api_key": explicit_key or resolve_llm_api_key(provider=provider, config=payload),
        "flash_reasoning_effort": normalize_llm_reasoning_effort(
            payload.get("LLM_FALLBACK_FLASH_REASONING_EFFORT")
            or resolve_llm_reasoning_effort(provider=provider, tier="flash", config=payload)
        ),
        "pro_reasoning_effort": normalize_llm_reasoning_effort(
            payload.get("LLM_FALLBACK_PRO_REASONING_EFFORT")
            or resolve_llm_reasoning_effort(provider=provider, tier="pro", config=payload)
        ),
        "allow_insecure_tls": allow_insecure_tls,
        "request_style": llm_provider_request_style(provider),
    }


def llm_route_signature(*, provider: Any, base_url: str, model: str, api_key: str) -> tuple[str, str, str, str]:
    return (
        normalize_llm_provider(provider),
        normalize_llm_base_url(base_url),
        str(model or "").strip(),
        str(api_key or "").strip(),
    )


def is_transient_llm_failure(result: dict[str, Any] | None) -> bool:
    payload = result if isinstance(result, dict) else {}
    try:
        status = int(payload.get("status") or 0)
    except (TypeError, ValueError):
        status = 0
    if status in TRANSIENT_LLM_HTTP_STATUSES:
        return True
    text = " ".join(
        str(payload.get(key) or "")
        for key in ("error", "reason", "message", "detail")
    ).lower()
    return any(marker in text for marker in TRANSIENT_LLM_ERROR_MARKERS)


def is_failoverable_llm_failure(result: dict[str, Any] | None) -> bool:
    """Return True when a failed primary route is worth retrying on fallback."""

    if (result or {}).get("error_kind") in {"protocol", "input_capacity_exceeded"}:
        return False
    if is_transient_llm_failure(result):
        return True
    payload = result if isinstance(result, dict) else {}
    text = " ".join(
        str(payload.get(key) or "")
        for key in ("error", "reason", "message", "detail")
    ).lower()
    if any(marker in text for marker in MODEL_UNAVAILABLE_LLM_ERROR_MARKERS):
        return True
    return any(marker in text for marker in GATEWAY_FAILOVERABLE_LLM_ERROR_MARKERS)


def provider_input_capacity_error(body: str) -> bool:
    """Recognize an explicit provider limit, never estimate one from our output budget."""
    text = body.lower()
    return any(marker in text for marker in (
        "context_length_exceeded", "max_input_tokens_exceeded", "prompt is too long",
        "input is too long", "maximum context length", "exceeds the context window",
    ))


_MISSING_RESPONSE_FIELD = object()


def _response_field_type(value: Any) -> str:
    if value is _MISSING_RESPONSE_FIELD:
        return "missing"
    if value is None:
        return "null"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, bool):
        return "boolean"
    return "number" if isinstance(value, (int, float)) else "other"


def _llm_response_structure(data: Any, request_style: str) -> dict[str, Any]:
    """Only types, counts and fixed enums; never copy response/ reasoning text."""

    body = data if isinstance(data, dict) else {}
    choices = body.get("choices", _MISSING_RESPONSE_FIELD)
    first = choices[0] if isinstance(choices, list) and choices else {}
    message = first.get("message", _MISSING_RESPONSE_FIELD) if isinstance(first, dict) else _MISSING_RESPONSE_FIELD
    if request_style == "anthropic_messages":
        content_owner = body
        finish = body.get("stop_reason")
    else:
        content_owner = message if isinstance(message, dict) else {}
        finish = first.get("finish_reason") if isinstance(first, dict) else None
    content = content_owner.get("content", _MISSING_RESPONSE_FIELD)
    reasoning = content_owner.get("reasoning_content", _MISSING_RESPONSE_FIELD)
    refusal = content_owner.get("refusal", _MISSING_RESPONSE_FIELD)
    tool_calls = content_owner.get("tool_calls", _MISSING_RESPONSE_FIELD)
    finish_reasons = {"stop", "length", "content_filter", "tool_calls", "function_call", "end_turn", "max_tokens", "model_context_window_exceeded", "stop_sequence", "tool_use", "pause_turn", "refusal"}
    content_texts = []
    if isinstance(content, str):
        content_texts = [content]
    elif isinstance(content, list):
        content_texts = [item["text"] for item in content if isinstance(item, dict) and isinstance(item.get("text"), str)]
    # Missing/null/unreadable metadata is unknown, not an observed empty value.
    reasoning_chars = len(reasoning) if isinstance(reasoning, str) else None
    tool_calls_count = len(tool_calls) if isinstance(tool_calls, list) else None
    if request_style == "anthropic_messages" and isinstance(content, list):
        thinking_blocks = [item for item in content if isinstance(item, dict) and item.get("type") in ("thinking", "redacted_thinking")]
        reasoning_chars = (
            sum(len(item["thinking"]) for item in thinking_blocks)
            if thinking_blocks and all(item.get("type") == "thinking" and isinstance(item.get("thinking"), str) for item in thinking_blocks)
            else None
        )
        tool_blocks = [item for item in content if isinstance(item, dict) and item.get("type") == "tool_use"]
        if tool_blocks:
            tool_calls_count = len(tool_blocks)
    summary = {
        "json_type": _response_field_type(data),
        "choices_type": _response_field_type(choices),
        "choices_count": len(choices) if isinstance(choices, list) else None,
        "message_type": _response_field_type(message),
        "content_type": _response_field_type(content),
        "content_chars": sum(len(item) for item in content_texts),
        "content_nonblank_chars": sum(len(item.strip()) for item in content_texts),
        "reasoning_chars": reasoning_chars,
        "refusal_chars": len(refusal) if isinstance(refusal, str) else None,
        "tool_calls_count": tool_calls_count,
        "finish_reason": finish if isinstance(finish, str) and finish in finish_reasons else "missing" if finish is None else "other",
    }
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    for key, value in {
        "prompt_tokens": usage.get("prompt_tokens", usage.get("input_tokens")),
        "completion_tokens": usage.get("completion_tokens", usage.get("output_tokens")),
        "reasoning_tokens": details.get("reasoning_tokens"),
    }.items():
        summary[key] = value if type(value) is int and 0 <= value <= 10**12 else None
    return summary


class LLMResponseProtocolError(ValueError):
    """A completed provider response does not satisfy its response envelope."""


def extract_llm_response_text(*, provider: Any, data: Any) -> str:
    if not isinstance(data, dict):
        raise LLMResponseProtocolError("llm_response_not_object")
    provider_id = normalize_llm_provider(provider)
    if llm_provider_request_style(provider_id) == "anthropic_messages":
        items = data.get("content")
        texts: list[str] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                text = str(item.get("text") or item.get("content") or "").strip()
                if text:
                    texts.append(text)
        return "\n".join(texts).strip()
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise LLMResponseProtocolError("llm_response_invalid_choices")
    message = choices[0].get("message") or {}
    if not isinstance(message, dict):
        raise LLMResponseProtocolError("llm_response_invalid_message")
    # Empty/reasoning-only content is a valid envelope; the stage-specific
    # completion validator decides whether to retry generation or block review.
    return str(message.get("content", "") or "").strip()


class _LLMRequestTrace:
    """Per-request, content-free progress that survives the outer wall timeout."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started = time.monotonic()
        self._phase_started = self._started
        self._facts: dict[str, Any] = {"schema_version": 1, "transport_phase": "preparing_request"}

    def mark(self, phase: str, **facts: Any) -> None:
        with self._lock:
            now = time.monotonic()
            self._facts.update(facts)
            self._facts["transport_phase"] = phase
            self._phase_started = now

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            facts = {key: value for key, value in self._facts.items() if key != "provider_request_id"}
            return {**facts, "request_elapsed_ms": int((now - self._started) * 1000),
                    "transport_phase_elapsed_ms": int((now - self._phase_started) * 1000)}

    def request_id(self) -> str:
        with self._lock:
            return str(self._facts.get("provider_request_id") or "")


def call_llm_request_once(
    *,
    provider: Any,
    api_key: str,
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    timeout: int | float,
    max_tokens: int,
    temperature: float | None = None,
    tier: str = "flash",
    json_mode: bool = False,
    explicit_reasoning_effort: Any | None = None,
    thinking: str | None = None,
    allow_insecure_tls: Any | None = None,
    _diagnostic_trace: _LLMRequestTrace | None = None,
) -> dict[str, Any]:
    trace = _diagnostic_trace or _LLMRequestTrace()
    provider_id = normalize_llm_provider(provider)
    request_style = llm_provider_request_style(provider_id)
    if request_style == "anthropic_messages":
        system_parts: list[str] = []
        request_messages: list[dict[str, Any]] = []
        for message in messages or []:
            role = str((message or {}).get("role") or "user").strip().lower()
            content = str((message or {}).get("content") or "")
            if role == "system":
                if content:
                    system_parts.append(content)
                continue
            normalized_role = "assistant" if role == "assistant" else "user"
            request_messages.append({"role": normalized_role, "content": content})
        payload: dict[str, Any] = {
            "model": model,
            "messages": request_messages,
            "max_tokens": max(1, int(max_tokens)),
            "stream": False,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if temperature is not None:
            payload["temperature"] = float(temperature)
        url = normalize_llm_base_url(base_url).rstrip("/") + "/messages"
        headers = {
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    else:
        payload = {
            "model": model,
            "messages": messages,
            "max_tokens": max(1, int(max_tokens)),
            "stream": False,
        }
        if temperature is not None:
            payload["temperature"] = float(temperature)
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if thinking is not None:
            if provider_id != "deepseek" or thinking not in {"enabled", "disabled"}:
                raise ValueError("unsupported explicit thinking mode")
            payload["thinking"] = {"type": thinking}
            if thinking == "enabled":
                payload.pop("temperature", None)
        if thinking != "disabled" and llm_provider_supports_reasoning_effort(provider_id):
            apply_llm_reasoning_effort(
                payload,
                provider=provider_id,
                tier=tier,
                explicit_value=explicit_reasoning_effort,
            )
        url = normalize_llm_base_url(base_url).rstrip("/") + "/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
    if thinking == "enabled" and explicit_reasoning_effort in {"low", "high", "max"}:
        # DeepSeek's explicit stage contract includes max; legacy provider
        # normalization intentionally retains its older cross-provider options.
        payload["reasoning_effort"] = explicit_reasoning_effort
    trace.mark("preparing_request", thinking=payload.get("thinking"),
               temperature=payload.get("temperature"), reasoning_effort=payload.get("reasoning_effort"))
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    diagnostics: dict[str, Any] = {
        "schema_version": 1,
        "requested_max_tokens": payload["max_tokens"],
        "body_read_complete": False,
        "json_decode_attempted": False,
        "json_decoded": False,
        "extraction_attempted": False,
        "extraction_succeeded": False,
    }
    provider_request_id = ""
    try:
        trace.mark("waiting_for_headers", **diagnostics)
        with llm_urlopen(
            request,
            timeout=max(1, timeout),
            provider=provider_id,
            allow_insecure_tls=allow_insecure_tls,
        ) as response:
            diagnostics["http_status"] = int(getattr(response, "status", 200) or 200)
            provider_request_id = _provider_request_id_from_response(response)
            trace.mark("reading_body", **diagnostics,
                       headers_received_ms=trace.snapshot()["request_elapsed_ms"],
                       provider_request_id=provider_request_id)
            raw_bytes = response.read()
            diagnostics["body_bytes"] = len(raw_bytes)
            diagnostics["body_read_complete"] = True
            raw = raw_bytes.decode("utf-8", errors="replace")
            diagnostics["json_decode_attempted"] = True
            trace.mark("decoding_json", **diagnostics,
                       body_completed_ms=trace.snapshot()["request_elapsed_ms"])
            data = json.loads(raw)
            diagnostics["json_decoded"] = True
            try:
                diagnostics.update(_llm_response_structure(data, request_style))
            except Exception:  # noqa: BLE001 - evidence collection cannot affect extraction
                diagnostics["collection_failed"] = True
            diagnostics["extraction_attempted"] = True
            diagnostics["extracted_chars"] = 0
            trace.mark("extracting_response", **diagnostics)
            response_text = extract_llm_response_text(provider=provider_id, data=data)
            diagnostics["extracted_chars"] = len(response_text)
            diagnostics["extraction_succeeded"] = True
            trace.mark("complete", **diagnostics)
            diagnostics.update(trace.snapshot())
            result = {
                "ok": True,
                "provider": provider_id,
                "provider_label": llm_route_display_label(provider=provider_id, model=model, request_style=request_style),
                "model": model,
                "base_url": normalize_llm_base_url(base_url),
                "status": int(getattr(response, "status", 200) or 200),
                "response_text": response_text,
                "response_diagnostics": diagnostics,
                "usage": data.get("usage", {}) if isinstance(data, dict) else {},
                "request_style": request_style,
            }
            if provider_request_id:
                result["provider_request_id"] = provider_request_id
            return result
    except urllib.error.HTTPError as exc:
        # HTTPError already proves headers arrived, even if reading its body stalls.
        trace.mark("reading_error_body", http_status=int(getattr(exc, "code", 0) or 0),
                   headers_received_ms=trace.snapshot()["request_elapsed_ms"],
                   provider_request_id=_provider_request_id_from_response(exc))
        try:
            with exc:
                raw_error = exc.read()
        except Exception:  # noqa: BLE001 - a failed body cannot erase the known HTTP error
            body = "http_error_body_read_failed"
        else:
            body = raw_error.decode("utf-8", errors="replace")
            trace.mark("reading_error_body", body_bytes=len(raw_error), body_read_complete=True,
                       body_completed_ms=trace.snapshot()["request_elapsed_ms"])
        diagnostics.update(trace.snapshot())
        result = {
            "ok": False,
            "provider": provider_id,
            "provider_label": llm_route_display_label(provider=provider_id, model=model, request_style=request_style),
            "model": model,
            "base_url": normalize_llm_base_url(base_url),
            "status": int(getattr(exc, "code", 0) or 0),
            "error": body[:1000],
            "error_kind": "input_capacity_exceeded" if provider_input_capacity_error(body) else "http",
            "response_diagnostics": diagnostics,
            "request_style": request_style,
        }
        provider_request_id = _provider_request_id_from_response(exc)
        if provider_request_id:
            result["provider_request_id"] = provider_request_id
        return result
    except Exception as exc:  # noqa: BLE001 - caller converts to user-visible diagnostics
        diagnostics = {**trace.snapshot(), **diagnostics}
        return {
            "ok": False,
            "provider": provider_id,
            "provider_label": llm_route_display_label(provider=provider_id, model=model, request_style=request_style),
            "model": model,
            "base_url": normalize_llm_base_url(base_url),
            "status": 0,
            "error": repr(exc),
            "error_kind": ("protocol" if isinstance(exc, (json.JSONDecodeError, LLMResponseProtocolError))
                           else "transport" if isinstance(exc, (urllib.error.URLError, OSError)) else "internal"),
            "response_diagnostics": diagnostics,
            "provider_request_id": provider_request_id,
            "request_style": request_style,
        }


def call_llm_request_once_with_wall_timeout(
    *,
    wall_timeout: int | float | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    if wall_timeout is None or float(wall_timeout) <= 0:
        return call_llm_request_once(**kwargs)
    result_holder: dict[str, Any] = {}
    finished = threading.Event()
    trace = _LLMRequestTrace()

    def worker() -> None:
        try:
            result_holder["result"] = call_llm_request_once(**kwargs, _diagnostic_trace=trace)
        except Exception as exc:  # noqa: BLE001 - convert late worker errors to diagnostics
            result_holder["result"] = {"ok": False, "status": 0, "error": repr(exc)}
        finally:
            finished.set()

    thread = threading.Thread(target=worker, name="llm-wall-timeout", daemon=True)
    thread.start()
    wait_seconds = max(0.05, float(wall_timeout))
    if finished.wait(wait_seconds):
        result = result_holder.get("result")
        return result if isinstance(result, dict) else {"ok": False, "status": 0, "error": "llm_wall_timeout_missing_result"}
    return {
        "ok": False,
        "status": 0,
        "error": f"llm_wall_timeout_after_{wait_seconds:.1f}s",
        "wall_timeout": True,
        "error_kind": "transport",
        "wall_timeout_seconds": wait_seconds,
        "provider": normalize_llm_provider(kwargs.get("provider")),
        "model": kwargs.get("model"),
        "response_diagnostics": trace.snapshot(),
        "provider_request_id": trace.request_id(),
    }


@_account_llm_call
def call_llm_request_with_failover(
    *,
    provider: Any,
    api_key: str,
    base_url: str,
    model: str,
    messages: list[dict[str, Any]],
    timeout: int | float,
    max_tokens: int,
    fallback_timeout: int | float | None = None,
    temperature: float | None = None,
    tier: str = "flash",
    json_mode: bool = False,
    explicit_reasoning_effort: Any | None = None,
    thinking: str | None = None,
    allow_insecure_tls: Any | None = None,
    allow_fallback: bool = True,
    wall_timeout: int | float | None = None,
    fallback_wall_timeout: int | float | None = None,
    config: dict[str, str] | None = None,
    progress_stage: str | None = None,
    sampling_stage: str | None = None,
    sampling_sha256: str | None = None,
) -> dict[str, Any]:
    stage = _safe_progress_label(progress_stage, fallback="llm_request")
    requested_primary_wall_timeout = wall_timeout if wall_timeout is not None else timeout
    remaining_total_budget = llm_total_time_budget_remaining_seconds()
    if remaining_total_budget is None:
        primary_wall_timeout = wall_timeout
        primary_progress_timeout = requested_primary_wall_timeout
        primary_request_timeout = timeout
    else:
        primary_wall_timeout = _budgeted_llm_timeout(requested_primary_wall_timeout)
        if primary_wall_timeout <= 0:
            return _llm_total_budget_exhausted_result()
        primary_progress_timeout = primary_wall_timeout
        primary_request_timeout = min(max(0.05, float(timeout)), primary_wall_timeout)
    primary_call_id = uuid.uuid4().hex
    primary_started = time.monotonic()
    emit_llm_progress_event(
        stage=stage,
        route="primary",
        event="started",
        provider=provider,
        model=model,
        timeout_seconds=primary_progress_timeout,
        call_id=primary_call_id,
    )
    primary = call_llm_request_once_with_wall_timeout(
        provider=provider,
        api_key=api_key,
        base_url=base_url,
        model=model,
        messages=messages,
        timeout=primary_request_timeout,
        max_tokens=max_tokens,
        temperature=temperature,
        tier=tier,
        json_mode=json_mode,
        explicit_reasoning_effort=explicit_reasoning_effort,
        thinking=thinking,
        allow_insecure_tls=allow_insecure_tls,
        wall_timeout=primary_wall_timeout,
    )
    emit_llm_progress_event(
        stage=stage,
        route="primary",
        event="finished",
        provider=provider,
        model=model,
        timeout_seconds=primary_progress_timeout,
        call_id=primary_call_id,
        elapsed_ms=int(round((time.monotonic() - primary_started) * 1000)),
        result=primary,
    )
    if primary.get("ok"):
        primary["failover"] = {"attempted": False, "activated": False, "reason": "primary_ok"}
        return primary
    if not allow_fallback or thinking is not None:
        primary["failover"] = {"attempted": False, "activated": False, "reason": "fallback_disallowed_for_stage"}
        return primary
    fallback = resolve_llm_fallback_settings(config=config, tier=tier)
    if not fallback.get("enabled"):
        primary["failover"] = {"attempted": False, "activated": False, "reason": "fallback_disabled"}
        return primary
    if not is_failoverable_llm_failure(primary):
        primary["failover"] = {"attempted": False, "activated": False, "reason": "primary_error_not_transient"}
        return primary
    fallback_provider = str(fallback.get("provider") or "").strip()
    fallback_api_key = str(fallback.get("api_key") or "").strip()
    fallback_base_url = str(fallback.get("base_url") or "").strip()
    fallback_model = str(fallback.get("model") or "").strip()
    if not (fallback_provider and fallback_api_key and fallback_base_url and fallback_model):
        primary["failover"] = {"attempted": False, "activated": False, "reason": "fallback_not_ready"}
        return primary
    if llm_route_signature(provider=provider, base_url=base_url, model=model, api_key=api_key) == llm_route_signature(
        provider=fallback_provider,
        base_url=fallback_base_url,
        model=fallback_model,
        api_key=fallback_api_key,
    ):
        primary["failover"] = {"attempted": False, "activated": False, "reason": "fallback_same_as_primary"}
        return primary
    fallback_call_id = uuid.uuid4().hex
    fallback_started = time.monotonic()
    fallback_budget = max(0.05, float(fallback_timeout if fallback_timeout is not None else timeout))
    requested_fallback_wall_timeout = (
        fallback_wall_timeout
        if fallback_wall_timeout is not None
        else fallback_budget
    )
    remaining_total_budget = llm_total_time_budget_remaining_seconds()
    if remaining_total_budget is None:
        effective_fallback_wall_timeout = fallback_wall_timeout
        fallback_progress_timeout = requested_fallback_wall_timeout
        fallback_request_timeout = fallback_timeout if fallback_timeout is not None else timeout
    else:
        effective_fallback_wall_timeout = _budgeted_llm_timeout(
            requested_fallback_wall_timeout
        )
        if effective_fallback_wall_timeout <= 0:
            primary["failover"] = {
                "attempted": False,
                "activated": False,
                "reason": "total_time_budget_exhausted_before_fallback",
            }
            primary["total_time_budget_exhausted"] = True
            return primary
        fallback_progress_timeout = effective_fallback_wall_timeout
        fallback_request_timeout = min(fallback_budget, effective_fallback_wall_timeout)
    emit_llm_progress_event(
        stage=stage,
        route="fallback",
        event="started",
        provider=fallback_provider,
        model=fallback_model,
        timeout_seconds=fallback_progress_timeout,
        call_id=fallback_call_id,
    )
    fallback_result = call_llm_request_once_with_wall_timeout(
        provider=fallback_provider,
        api_key=fallback_api_key,
        base_url=fallback_base_url,
        model=fallback_model,
        messages=messages,
        timeout=fallback_request_timeout,
        max_tokens=max_tokens,
        temperature=temperature,
        tier=tier,
        json_mode=json_mode,
        explicit_reasoning_effort=(
            fallback.get("pro_reasoning_effort")
            if normalize_deepseek_model_tier(tier) == "pro"
            else fallback.get("flash_reasoning_effort")
        ),
        allow_insecure_tls=fallback.get("allow_insecure_tls"),
        wall_timeout=effective_fallback_wall_timeout,
    )
    emit_llm_progress_event(
        stage=stage,
        route="fallback",
        event="finished",
        provider=fallback_provider,
        model=fallback_model,
        timeout_seconds=fallback_progress_timeout,
        call_id=fallback_call_id,
        elapsed_ms=int(round((time.monotonic() - fallback_started) * 1000)),
        result=fallback_result,
    )
    if fallback_result.get("ok"):
        fallback_result["failover"] = {
            "attempted": True,
            "activated": True,
            "reason": "fallback_success",
            "primary_provider": normalize_llm_provider(provider),
            "primary_provider_label": str(primary.get("provider_label") or llm_route_display_label(
                provider=provider,
                model=primary.get("model") or model,
                request_style=primary.get("request_style"),
            )),
            "primary_status": primary.get("status", 0),
            "primary_error": str(primary.get("error") or ""),
            "fallback_provider": fallback_provider,
            "fallback_provider_label": str(fallback_result.get("provider_label") or llm_route_display_label(
                provider=fallback_provider,
                model=fallback_result.get("model") or fallback_model,
                request_style=fallback_result.get("request_style"),
            )),
            "fallback_timeout_seconds": max(1, fallback_timeout if fallback_timeout is not None else timeout),
        }
        return fallback_result
    primary["failover"] = {
        "attempted": True,
        "activated": False,
        "reason": "fallback_failed",
        "primary_provider": normalize_llm_provider(provider),
        "primary_provider_label": str(primary.get("provider_label") or llm_route_display_label(
            provider=provider,
            model=primary.get("model") or model,
            request_style=primary.get("request_style"),
        )),
        "primary_status": primary.get("status", 0),
        "primary_error": str(primary.get("error") or ""),
        "fallback_provider": fallback_provider,
        "fallback_provider_label": str(fallback_result.get("provider_label") or llm_route_display_label(
            provider=fallback_provider,
            model=fallback_result.get("model") or fallback_model,
            request_style=fallback_result.get("request_style"),
        )),
        "fallback_timeout_seconds": max(1, fallback_timeout if fallback_timeout is not None else timeout),
        "fallback_status": fallback_result.get("status", 0),
        "fallback_error": str(fallback_result.get("error") or ""),
    }
    if fallback_result.get("error_kind") in {"protocol", "internal"}:
        fallback_result["failover"] = primary["failover"]
        return fallback_result
    return primary


def _legacy_provider_for_reader(read_secret_fn: SecretReader) -> str:
    if read_secret_fn is read_secret:
        return active_llm_provider()
    return DEFAULT_LLM_PROVIDER


def _first_value(
    names: list[str],
    *,
    config: dict[str, str] | None = None,
    read_secret_fn: SecretReader | None = None,
) -> str:
    for name in names:
        if not name:
            continue
        if read_secret_fn is not None and read_secret_fn is not read_secret:
            value = str(read_secret_fn(name) or "").strip()
        else:
            value = _read_named_value(name, config=config)
        if value:
            return value
    return ""


def _read_named_value(name: str, *, config: dict[str, str] | None = None) -> str:
    if not name:
        return ""
    payload = config if config is not None else load_llm_config()
    value = payload.get(name)
    if value:
        return value
    value = os.getenv(name)
    if value:
        return value
    return _read_registry_value(name)


def _read_registry_value(name: str) -> str:
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            registry_value, _ = winreg.QueryValueEx(key, name)
            return str(registry_value)
    except Exception:
        return ""


def resolve_deepseek_model(
    *,
    explicit_model: str | None = None,
    read_secret_fn: SecretReader = read_secret,
) -> str:
    return (
        resolve_llm_model(
            provider=_legacy_provider_for_reader(read_secret_fn),
            explicit_model=explicit_model,
            read_secret_fn=read_secret_fn,
        )
        or DEFAULT_DEEPSEEK_MODEL
    )


def resolve_deepseek_tier_model(
    *,
    tier: str,
    explicit_model: str | None = None,
    read_secret_fn: SecretReader = read_secret,
) -> str:
    """Resolve the model for a quality tier.

    `DEEPSEEK_MODEL` remains a legacy global override. Flash and Pro can be
    configured independently with `DEEPSEEK_FLASH_MODEL` and
    `DEEPSEEK_PRO_MODEL` so cost routing does not accidentally collapse back to
    one global model.
    """
    normalized = normalize_deepseek_model_tier(tier)
    default = DEFAULT_DEEPSEEK_FLASH_MODEL if normalized == "flash" else DEFAULT_DEEPSEEK_PRO_MODEL
    return (
        resolve_llm_tier_model(
            provider=_legacy_provider_for_reader(read_secret_fn),
            tier=normalized,
            explicit_model=explicit_model,
            read_secret_fn=read_secret_fn,
        )
        or default
    )


def normalize_deepseek_model_tier(value: str | None) -> str:
    text = str(value or "").strip().lower()
    if text in {"flash", "fast", "cheap", "economy", "lite"}:
        return "flash"
    if text in {"pro", "quality", "reasoning", "deep"}:
        return "pro"
    return "flash"


def resolve_deepseek_base_url(
    *,
    explicit_base_url: str | None = None,
    read_secret_fn: SecretReader = read_secret,
) -> str:
    return (
        resolve_llm_base_url(
            provider=_legacy_provider_for_reader(read_secret_fn),
            explicit_base_url=explicit_base_url,
            read_secret_fn=read_secret_fn,
        )
        or DEFAULT_DEEPSEEK_BASE_URL
    )


def resolve_deepseek_max_tokens(
    default: int,
    *,
    read_secret_fn: SecretReader = read_secret,
) -> int:
    return positive_int(read_secret_fn("DEEPSEEK_MAX_TOKENS"), default)


def resolve_deepseek_timeout(
    default: int = DEFAULT_DEEPSEEK_TIMEOUT_SECONDS,
    *,
    read_secret_fn: SecretReader = read_secret,
) -> int:
    return positive_int(read_secret_fn("DEEPSEEK_TIMEOUT_SECONDS"), default)


def positive_int(value: str | int | None, default: int) -> int:
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError):
        return max(1, int(default))
    return parsed if parsed > 0 else max(1, int(default))


def parse_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if not text:
        return bool(default)
    if text in {"1", "true", "yes", "y", "on", "allow", "allowed", "insecure"}:
        return True
    if text in {"0", "false", "no", "n", "off", "deny", "denied", "secure"}:
        return False
    return bool(default)
