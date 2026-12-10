"""Provider-neutral LLM output adapters.

This module belongs to the code-mechanism layer.  It normalizes model output
format only; it must never author, replace, or decide customer-visible wording.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any


def llm_adapter_profile(*, provider: Any = "", model: Any = "", request_style: Any = "") -> dict[str, Any]:
    provider_text = str(provider or "").strip().lower()
    model_text = str(model or "").strip().lower()
    style_text = str(request_style or "").strip().lower()
    if "kimi" in model_text or "moonshot" in model_text:
        return {
            "id": "kimi_anthropic_messages" if provider_text == "anthropic" or style_text == "anthropic_messages" else "kimi_openai_compatible",
            "label": "Kimi 输出适配",
            "notes": [
                "兼容 Anthropic Messages / Kimi 响应。",
                "已启用 Markdown JSON 代码块清洗。",
                "已启用首个平衡 JSON 对象提取。",
            ],
        }
    if provider_text == "deepseek" or model_text.startswith("deepseek"):
        return {
            "id": "deepseek_v4_flash_fallback" if "flash" in model_text else "deepseek_openai_compatible",
            "label": "DeepSeek OpenAI 兼容适配",
            "notes": [
                "使用 OpenAI-compatible chat/completions 协议。",
                "适合作为 transient failure 备用链路。",
                "JSON 输出同样经过通用清洗与对象提取。",
            ],
        }
    if style_text == "anthropic_messages" or provider_text == "anthropic":
        return {
            "id": "anthropic_messages_json",
            "label": "Anthropic Messages 适配",
            "notes": ["使用 Anthropic Messages 协议。", "JSON 输出经过通用清洗。"],
        }
    return {
        "id": "generic_json",
        "label": "通用 JSON 适配",
        "notes": ["直接解析 JSON；失败时尝试清洗 Markdown 代码块和提取对象。"],
    }


def strip_markdown_code_fence(text: str) -> str:
    value = str(text or "").strip()
    if not value.startswith("```"):
        return value
    lines = value.splitlines()
    if len(lines) >= 2 and lines[0].strip().startswith("```") and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]).strip()
    if value.endswith("```"):
        first_newline = value.find("\n")
        if first_newline >= 0:
            return value[first_newline + 1 : -3].strip()
    return value


def extract_first_json_object_text(text: str) -> str:
    value = str(text or "")
    start = value.find("{")
    if start < 0:
        return ""
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(value)):
        char = value[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return value[start : index + 1].strip()
    return ""


_TRUNCATION_REASONS = {"length", "max_tokens", "model_context_window_exceeded"}
_INTERRUPTED_TEXT_REASONS = _TRUNCATION_REASONS | {
    "content_filter", "refusal", "pause_turn", "tool_calls", "function_call", "tool_use",
}


def _stopped_for(response: dict[str, Any], reasons: set[str]) -> bool:
    diagnostics = response.get("response_diagnostics")
    return isinstance(diagnostics, dict) and any(
        diagnostics.get(key) in reasons for key in ("finish_reason", "stop_reason")
    )


def llm_text_response_is_interrupted(response: dict[str, Any]) -> bool:
    """Inspect provider completion metadata without interpreting the draft text."""
    return _stopped_for(response, _INTERRUPTED_TEXT_REASONS)


def llm_json_response_is_incomplete(response: dict[str, Any]) -> bool:
    """Distinguish a transport success from a completely generated JSON plan."""
    if _stopped_for(response, _TRUNCATION_REASONS):
        return True
    raw = strip_markdown_code_fence(str(response.get("response_text") or ""))
    start = raw.find("{")
    return (
        start >= 0
        and looks_like_repairable_json_object_prefix(raw[start:])
        and not extract_first_json_object_text(raw)
    )


def parse_complete_llm_json_response(response: dict[str, Any]) -> dict[str, Any] | None:
    """Require one unambiguous object; never select a fragment of a response."""
    if llm_json_response_is_incomplete(response):
        return None
    try:
        return decode_complete_json_object(str(response.get("response_text") or ""))
    except (json.JSONDecodeError, JSONBoundaryError):
        return None


class JSONBoundaryError(ValueError):
    """Controlled codes only; never include model keys or values in errors."""


def decode_complete_json_object(text: str) -> dict[str, Any]:
    def unique_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise JSONBoundaryError("duplicate_key")
            result[key] = value
        return result

    def invalid_constant(_):
        raise JSONBoundaryError("non_json_number")

    raw = strip_markdown_code_fence(text).strip()
    decoder = json.JSONDecoder(object_pairs_hook=unique_pairs, parse_constant=invalid_constant)
    if not raw.startswith("{"):
        # A complete array/scalar is not a wrapped object, even if it contains one.
        try:
            decoder.decode(raw)
        except json.JSONDecodeError:
            pass
        else:
            raise JSONBoundaryError("non_object")
    start = max(0, raw.find("{"))
    prefix = raw[:start].strip()
    parsed, end = decoder.raw_decode(raw, start)
    if not isinstance(parsed, dict):
        raise JSONBoundaryError("non_object")
    # Preserve plain explanatory wrappers, not JSON fragments, arrays, additional
    # fences, numbers or literals. An introductory label may end with a colon.
    for wrapper in (prefix.removesuffix(":"), raw[end:].strip()):
        if (re.search(r'[{}\[\]"`\\,:0-9]', wrapper)
                or re.search(r"\b(?:true|false|null|NaN|Infinity)\b", wrapper)):
            raise JSONBoundaryError("ambiguous_structure")
    return parsed


def llm_json_parse_evidence(response: dict[str, Any]) -> dict[str, Any]:
    """Bounded syntax evidence without retaining customer text or field values.

    Offsets refer to the fence-stripped response; no conflicting suffix is dropped.
    This is diagnostic only: it must never repair or authorize a response.
    """
    raw = str(response.get("response_text") or "")
    stripped = strip_markdown_code_fence(raw)
    candidate = stripped.strip()
    evidence: dict[str, Any] = {
        "response_sha256": hashlib.sha256(raw.encode()).hexdigest(),
        "response_chars": len(raw),
        "candidate_chars": len(candidate),
        "incomplete": llm_json_response_is_incomplete(response),
    }
    try:
        parsed = decode_complete_json_object(raw)
    except JSONBoundaryError as exc:
        evidence.update(kind="non_object" if str(exc) == "non_object" else "ambiguous_structure", error=str(exc))
    except json.JSONDecodeError as exc:
        start = max(0, exc.pos - 40)
        evidence.update(
            kind="invalid_json", error=exc.msg, position=exc.pos,
            line=exc.lineno, column=exc.colno, window_start=start,
            # Keep only JSON punctuation/whitespace, never names, numbers or prose.
            syntax_window="".join(c if c in '{}[],:"\\ \t\r\n' else "x"
                                  for c in candidate[start:exc.pos + 41]),
        )
    else:
        evidence.update(kind="object" if isinstance(parsed, dict) else "non_object",
                        top_level_type=type(parsed).__name__)
    return evidence


def parse_llm_json_object(text: str, *, allow_truncated_repair: bool = True) -> dict[str, Any] | None:
    candidates = []
    raw = str(text or "").strip()
    if raw:
        candidates.append(raw)
    fenced = strip_markdown_code_fence(raw)
    if fenced and fenced not in candidates:
        candidates.append(fenced)
    extracted = extract_first_json_object_text(fenced or raw)
    if extracted and extracted not in candidates:
        candidates.append(extracted)
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    if not allow_truncated_repair:
        return None
    repaired = repair_truncated_json_object_text(fenced or raw)
    if repaired:
        try:
            payload = json.loads(repaired)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            return payload
    return None


def repair_truncated_json_object_text(text: str) -> str:
    """Best-effort parser-side repair for model output cut off mid-JSON.

    The repaired text is only accepted if ``json.loads`` succeeds afterwards.
    This legacy helper closes syntax but cannot prove the reply is complete.
    Brain consumers must use parse_complete_llm_json_response before accepting
    a plan; a syntactically repaired fragment is not a complete model response.
    """

    value = str(text or "")
    start = value.find("{")
    if start < 0:
        return ""
    value = value[start:].rstrip()
    if not value:
        return ""
    if not looks_like_repairable_json_object_prefix(value):
        return ""
    candidates = [close_truncated_json_prefix(value)]
    for index in reversed(json_comma_positions(value)):
        candidates.append(close_truncated_json_prefix(value[:index]))
    for candidate in candidates:
        if not candidate:
            continue
        try:
            payload = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return candidate
    return candidates[0] if candidates and candidates[0] != value else ""


def looks_like_repairable_json_object_prefix(text: str) -> bool:
    """Avoid turning arbitrary prose into an empty JSON object.

    A truncation repair is only safe when the model emitted at least one
    object-field pattern.  Plain text such as "我改好了，但不是JSON" should fall
    through to same-capture retry instead of becoming ``{}``.
    """

    value = str(text or "").lstrip()
    if not value.startswith("{"):
        return False
    in_string = False
    escape = False
    last_string_end = -1
    for index, char in enumerate(value):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
                last_string_end = index
            continue
        if char == '"':
            in_string = True
            continue
        if char == ":" and last_string_end >= 0:
            between = value[last_string_end + 1 : index]
            if not between.strip():
                return True
    return False


def close_truncated_json_prefix(text: str) -> str:
    value = str(text or "").rstrip()
    if not value:
        return ""
    output: list[str] = []
    stack: list[str] = []
    in_string = False
    escape = False
    for char in value:
        output.append(char)
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            stack.append("}")
        elif char == "[":
            stack.append("]")
        elif char in ("}", "]"):
            if stack and stack[-1] == char:
                stack.pop()
            else:
                return ""
    if in_string:
        while output and output[-1] == "\\":
            output.pop()
        output.append('"')
    while output and output[-1] in {",", ":"}:
        output.pop()
    while stack:
        output.append(stack.pop())
    repaired = "".join(output).strip()
    return repaired if repaired != value else ""


def json_comma_positions(text: str) -> list[int]:
    positions: list[int] = []
    in_string = False
    escape = False
    for index, char in enumerate(str(text or "")):
        if in_string:
            if escape:
                escape = False
            elif char == "\\":  # noqa: SIM114 - explicit state machine is clearer here.
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == ",":
            positions.append(index)
    return positions
