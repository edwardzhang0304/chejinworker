"""Pure text normalization helpers for the Windows WeChat Win32/OCR adapter."""

from __future__ import annotations

import re
from typing import Any


LOGIN_WINDOW_MAX_WIDTH = 560
LOGIN_WINDOW_MAX_HEIGHT = 680
C2_FORMAL_REMARK_CODE_RE = re.compile(r"CJ[A-Z0-9]{6}", re.IGNORECASE)
C2_GROUP_MEMBER_SUFFIX_RE = re.compile(r"[\(（]\s*\d{1,4}\s*[\)）]\s*$")
C2_FUZZY_MEMBER_SUFFIX_RE = re.compile(
    r"(?:[\(（]\s*(?:[0-9OoIlSs|]{1,4}|\.{2,3}|…)\s*[\)）]?|[0-9OoIlSs|]{1,4}\s*[\)）])\s*$"
)


def normalize_ocr_text(text: Any) -> str:
    clean = str(text or "").replace("\u3000", " ").strip()
    clean = re.sub(r"\s+", " ", clean)
    return clean


def normalize_session_name(text: str) -> str:
    clean = normalize_ocr_text(text)
    clean = re.sub(r"^[：:.\s]+", "", clean).strip()
    return clean


def strip_chat_unread_suffix(text: str) -> str:
    clean = normalize_ocr_text(text)
    if not clean:
        return ""
    return re.sub(r"\s*[\(（]\s*\d{1,4}\s*[\)）]\s*$", "", clean).strip()


def extract_c2_remark_codes(*values: Any) -> list[str]:
    found: list[str] = []
    for value in values:
        for match in C2_FORMAL_REMARK_CODE_RE.finditer(str(value or "")):
            code = match.group(0).upper()
            if code not in found:
                found.append(code)
    return found[:10]


def classify_c2_conversation_title(raw_title: Any, remark_code: Any) -> dict[str, Any]:
    raw = normalize_ocr_text(raw_title)
    title = strip_session_time_suffix(raw)
    code = normalize_ocr_text(remark_code).upper()
    compact_raw = re.sub(r"[^A-Z0-9]", "", title.upper())
    compact_code = re.sub(r"[^A-Z0-9]", "", code)
    short_code_confirmed = bool(compact_code and compact_code in compact_raw)
    exact_member_suffix = C2_GROUP_MEMBER_SUFFIX_RE.search(title)

    if exact_member_suffix:
        return {
            "conversation_type": "group",
            "reason": "member_count_suffix_confirmed",
            "raw_title": raw,
            "remark_code": code,
            "short_code_confirmed": short_code_confirmed,
            "member_count_suffix": exact_member_suffix.group(0).strip(),
            "admission_allowed": False,
        }
    if not title:
        reason = "title_ocr_empty"
    elif not short_code_confirmed:
        reason = "remark_code_not_confirmed_in_raw_title"
    elif C2_FUZZY_MEMBER_SUFFIX_RE.search(title):
        reason = "member_count_suffix_ambiguous"
    else:
        return {
            "conversation_type": "private",
            "reason": "remark_code_confirmed_without_member_count_suffix",
            "raw_title": raw,
            "remark_code": code,
            "short_code_confirmed": True,
            "member_count_suffix": "",
            "admission_allowed": True,
        }
    return {
        "conversation_type": "unknown",
        "reason": reason,
        "raw_title": raw,
        "remark_code": code,
        "short_code_confirmed": short_code_confirmed,
        "member_count_suffix": "",
        "admission_allowed": False,
    }


def joined_chat_title_rows(items: list[dict[str, Any]]) -> list[str]:
    """Join adjacent OCR pieces on one title line; never join sidebar/body rows.

    Callers must first select the chat-header ROI. Kept shared by OCR and Hook;
    normalization/matching policy remains the responsibility of the caller.
    """
    center_y = lambda row: float(row.get("center_y", (row["top"] + row["bottom"]) / 2))
    ordered = sorted(items, key=lambda row: (center_y(row), float(row.get("left") or 0)))
    joined: list[str] = []
    parts: list[str] = []
    right = -1.0
    y = -999.0
    for row in ordered:
        left = float(row.get("left") or 0)
        row_right = float(row.get("right") or 0)
        row_y = center_y(row)
        text = str(row.get("text") or "")
        if parts and abs(row_y - y) <= 12 and left >= right - 4 and left - right <= 64:
            parts.append(text)
            right = max(right, row_right)
            continue
        if parts:
            joined.append("".join(parts))
        parts = [text]
        right, y = row_right, row_y
    if parts:
        joined.append("".join(parts))
    return joined


def normalize_chat_title_for_match(text: str) -> str:
    clean = strip_chat_unread_suffix(normalize_session_name(text))
    if not clean:
        return ""
    compact = re.sub(r"[\s:：\-_·|]+", "", clean).strip().lower()
    if not compact:
        return ""
    prefixes = (
        "当前会话",
        "聊天对象",
        "与",
        "和",
        "跟",
        "chatwith",
        "conversationwith",
        "with",
    )
    suffixes = (
        "的聊天",
        "聊天窗口",
        "聊天",
        "会话",
        "对话",
        "chatwindow",
        "conversation",
        "chat",
    )
    changed = True
    while changed and compact:
        changed = False
        for token in prefixes:
            if compact.startswith(token) and len(compact) > len(token):
                compact = compact[len(token) :]
                changed = True
        for token in suffixes:
            if compact.endswith(token) and len(compact) > len(token):
                compact = compact[: -len(token)]
                changed = True
    return compact.strip()


def canonical_session_name(text: str) -> str:
    clean = normalize_session_name(text)
    if not clean:
        return ""
    collapsed = re.sub(r"[\s_\-:：()\[\]（）]+", "", clean).lower()
    if is_file_transfer_session_alias(clean, collapsed=collapsed):
        return "__file_transfer_assistant__"
    return collapsed


def is_file_transfer_session_alias(text: str, *, collapsed: str | None = None) -> bool:
    clean = normalize_session_name(text)
    if not clean:
        return False
    compact = re.sub(r"\s+", "", clean)
    if compact.startswith("文件传输助"):
        return True
    if compact.startswith("文件传输") and re.search(r"(\.{1,3}|…|今天|昨天|前天|\d{1,2}:\d{2})", compact):
        return True
    if compact in {"文件传输", "文件传输助手", "仅传输文件"}:
        return True
    english = collapsed
    if english is None:
        english = re.sub(r"[^a-z]", "", clean.lower())
    if not english:
        return False
    return english in {
        "filetransferassistant",
        "filetransfer",
        "transferassistant",
    }


def normalize_message_content(text: str) -> str:
    return str(text or "").strip()


def quick_login_like(ocr_items: list[dict[str, Any]], *, geometry: dict[str, Any]) -> bool:
    width = int(geometry.get("width") or 0)
    height = int(geometry.get("height") or 0)
    texts = [normalize_ocr_text(item.get("text")) for item in ocr_items if normalize_ocr_text(item.get("text"))]
    joined = "\n".join(texts)
    login_tokens = ("进入微信", "切换账号", "仅传输文件")
    has_login_tokens = sum(1 for token in login_tokens if token in joined) >= 2
    likely_login_size = width <= LOGIN_WINDOW_MAX_WIDTH and height <= LOGIN_WINDOW_MAX_HEIGHT
    return bool(has_login_tokens and likely_login_size)


def session_name_matches(name: str, target: str, *, exact: bool) -> bool:
    normalized_name = normalize_session_name(name)
    normalized_target = normalize_session_name(target)
    if not normalized_name or not normalized_target:
        return False
    stripped_name = strip_session_time_suffix(normalized_name)
    canonical_name = canonical_session_name(normalized_name)
    canonical_target = canonical_session_name(normalized_target)
    if canonical_name and canonical_target and canonical_name == canonical_target:
        return True
    stripped_canonical_name = canonical_session_name(stripped_name)
    if stripped_canonical_name and canonical_target and stripped_canonical_name == canonical_target:
        return True
    if exact:
        if normalized_name == normalized_target or stripped_name == normalized_target:
            return True
        wrapped_name = normalize_chat_title_for_match(normalized_name)
        stripped_wrapped_name = normalize_chat_title_for_match(stripped_name)
        wrapped_target = normalize_chat_title_for_match(normalized_target)
        return bool(
            wrapped_target
            and (
                (wrapped_name and wrapped_name == wrapped_target)
                or (stripped_wrapped_name and stripped_wrapped_name == wrapped_target)
            )
        )
    return normalized_target in normalized_name or normalized_name in normalized_target


def strip_session_time_suffix(name: str) -> str:
    normalized = normalize_session_name(name)
    if not normalized:
        return ""
    patterns = (
        r"(?:[.．…]{1,}|…)?(?:今天|昨天|前天)?\d{1,2}:\d{2}$",
        r"(?:今天|昨天|前天)$",
        r"(?:星期|周)[一二三四五六日天]$",
        r"\d{4}[/-]\d{1,2}[/-]\d{1,2}$",
        r"\d{1,2}[/-]\d{1,2}$",
    )
    stripped = normalized
    changed = True
    while changed:
        changed = False
        for pattern in patterns:
            updated = re.sub(pattern, "", stripped).strip()
            if updated != stripped:
                stripped = updated
                changed = True
    return stripped or normalized


def is_session_name_candidate(text: str) -> bool:
    if not text:
        return False
    candidate = strip_session_time_suffix(text)
    if not candidate:
        return False
    if is_file_transfer_session_alias(candidate):
        return True
    if len(candidate) > 28:
        return False
    if candidate.startswith("["):
        return False
    if "搜索" in candidate or candidate in {"?", "？", "+", "..."}:
        return False
    if re.fullmatch(r"(\d{1,2}:\d{2}|\d{1,2}/\d{1,2}|星期.|(今天|昨天|前天)\s*\d{1,2}:\d{2})", candidate):
        return False
    if "..." in candidate or "…" in candidate:
        return False
    return True


def is_c2_session_title_candidate(text: Any) -> bool:
    """Keep a structurally located C2 title when its formal identity is present.

    A WeChat sidebar may truncate only the display-name suffix.  The C2 remark
    code remains the authoritative identity, so generic title heuristics such
    as ellipsis rejection must only run when no valid code is present.
    """

    clean = normalize_ocr_text(text)
    if not clean:
        return False
    if re.fullmatch(r"\d{1,4}", clean):
        return False
    return bool(extract_c2_remark_codes(clean)) or is_session_name_candidate(clean)


def is_session_time_text(text: str) -> bool:
    return bool(
        re.fullmatch(
            r"(\d{1,2}:\d{2}|\d{1,2}/\d{1,2}|星期.|(今天|昨天|前天)\s*\d{1,2}:\d{2})",
            str(text or "").strip(),
        )
    )


def is_message_noise(text: str) -> bool:
    if re.fullmatch(r"(\d{1,2}:\d{2}|\d{1,2}/\d{1,2}|(今天|昨天|前天)\s*\d{1,2}:\d{2}|星期.\s*\d{1,2}:\d{2}|星期.)", text):
        return True
    if text in {"发送", "按住 Alt 说话"}:
        return True
    return False


def infer_conversation_type(name: str) -> str:
    if is_file_transfer_session_alias(name):
        return "file_transfer"
    if re.search(r"(群|群聊|测试|chatroom|room)", name, re.IGNORECASE):
        return "group"
    return "private"
