"""Contract checks for pure Win32/OCR text normalization extraction."""

from __future__ import annotations

from pathlib import Path
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from apps.wechat_ai_customer_service.adapters import wechat_win32_ocr_sidecar as sidecar  # noqa: E402
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import text_normalization  # noqa: E402


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


TEXTS = [
    "",
    "  销售丁  ",
    "：新数据测试",
    ". 文件传输助手",
    "文件传输..昨天02:57",
    "文件传输.…．昨天23:05",
    "文件传输助手（12）",
    "WeChat File Transfer",
    "当前会话：销售丁的聊天",
    "Chat with File Transfer Assistant",
    "星期三",
    "今天 12:20",
    "[图片]",
    "搜索",
    "新数据测试昨天",
]


def test_text_module_exports_expected_helpers() -> None:
    for name in (
        "normalize_ocr_text",
        "normalize_session_name",
        "strip_chat_unread_suffix",
        "extract_c2_remark_codes",
        "classify_c2_conversation_title",
        "normalize_chat_title_for_match",
        "canonical_session_name",
        "is_file_transfer_session_alias",
        "normalize_message_content",
        "quick_login_like",
        "session_name_matches",
        "strip_session_time_suffix",
        "is_session_name_candidate",
        "is_c2_session_title_candidate",
        "is_session_time_text",
        "is_message_noise",
        "infer_conversation_type",
    ):
        assert_true(callable(getattr(text_normalization, name, None)), f"text helper missing: {name}")


def test_normalization_helpers_match_sidecar() -> None:
    for text in TEXTS:
        assert_true(text_normalization.normalize_ocr_text(text) == sidecar.normalize_ocr_text(text), f"ocr text mismatch: {text!r}")
        assert_true(text_normalization.normalize_session_name(text) == sidecar.normalize_session_name(text), f"session name mismatch: {text!r}")
        assert_true(text_normalization.strip_chat_unread_suffix(text) == sidecar.strip_chat_unread_suffix(text), f"unread suffix mismatch: {text!r}")
        assert_true(text_normalization.normalize_chat_title_for_match(text) == sidecar.normalize_chat_title_for_match(text), f"title match mismatch: {text!r}")
        assert_true(text_normalization.canonical_session_name(text) == sidecar.canonical_session_name(text), f"canonical mismatch: {text!r}")
        assert_true(text_normalization.normalize_message_content(text) == sidecar.normalize_message_content(text), f"message content mismatch: {text!r}")
        assert_true(text_normalization.strip_session_time_suffix(text) == sidecar.strip_session_time_suffix(text), f"time suffix mismatch: {text!r}")
        assert_true(text_normalization.is_session_name_candidate(text) == sidecar.is_session_name_candidate(text), f"name candidate mismatch: {text!r}")
        assert_true(text_normalization.is_c2_session_title_candidate(text) == sidecar.is_c2_session_title_candidate(text), f"C2 title candidate mismatch: {text!r}")
        assert_true(text_normalization.is_session_time_text(text) == sidecar.is_session_time_text(text), f"time text mismatch: {text!r}")
        assert_true(text_normalization.is_message_noise(text) == sidecar.is_message_noise(text), f"message noise mismatch: {text!r}")
        assert_true(text_normalization.infer_conversation_type(text) == sidecar.infer_conversation_type(text), f"conversation type mismatch: {text!r}")


def test_file_transfer_aliases_match_sidecar() -> None:
    samples = [
        "文件传输助手",
        "文件传输助",
        "文件传输..昨天02:57",
        "文件传输.…．昨天23:05",
        "仅传输文件",
        "File Transfer Assistant",
        "file-transfer",
        "transfer assistant",
        "销售丁",
    ]
    for text in samples:
        assert_true(
            text_normalization.is_file_transfer_session_alias(text) == sidecar.is_file_transfer_session_alias(text),
            f"file-transfer alias mismatch: {text!r}",
        )


def test_session_name_matching_matches_sidecar() -> None:
    pairs = [
        ("销售丁", "销售丁"),
        ("销售丁昨天", "销售丁"),
        ("新数据测试昨天", "新数据测试"),
        ("文件传输..昨天02:57", "文件传输助手"),
        ("文件传输.…．昨天23:05", "文件传输助手"),
        ("当前会话：销售丁的聊天", "销售丁"),
        ("销售丁", "聪"),
        ("客户A", "客户B"),
        ("", "销售丁"),
    ]
    for name, target in pairs:
        for exact in (False, True):
            assert_true(
                text_normalization.session_name_matches(name, target, exact=exact)
                == sidecar.session_name_matches(name, target, exact=exact),
                f"session match mismatch: {(name, target, exact)}",
            )


def test_quick_login_like_matches_sidecar() -> None:
    samples = [
        (
            [{"text": "进入微信"}, {"text": "切换账号"}, {"text": "仅传输文件"}],
            {"width": 368, "height": 484},
        ),
        (
            [{"text": "进入微信"}, {"text": "切换账号"}],
            {"width": 981, "height": 860},
        ),
        (
            [{"text": "文件传输助手"}, {"text": "搜索"}],
            {"width": 368, "height": 484},
        ),
    ]
    for ocr_items, geometry in samples:
        assert_true(
            text_normalization.quick_login_like(ocr_items, geometry=geometry)
            == sidecar.quick_login_like(ocr_items, geometry=geometry),
            f"quick-login mismatch: {(ocr_items, geometry)}",
        )


def test_c2_conversation_title_admission_contract() -> None:
    cases = [
        ("张三-CJ30A2BC", "CJ30A2BC", "private", True),
        ("群英客户-CJ30A2BC", "CJ30A2BC", "private", True),
        ("销售讨论-CJ30A2BC(5)", "CJ30A2BC", "group", False),
        ("销售讨论-CJ30A2BC（ 25 ）", "CJ30A2BC", "group", False),
        ("张三-CJ30A2BC(5", "CJ30A2BC", "unknown", False),
        ("CJ30A2BC (...)", "CJ30A2BC", "unknown", False),
        ("张三-CJ30A2BC…", "CJ30A2BC", "private", True),
        ("CJABC123虾丸子大...11:05", "CJ30A2BC", "private", True),
        ("张三-CJABC12", "CJ30A2BC", "unknown", False),
    ]
    for raw_title, remark_code, expected_type, expected_allowed in cases:
        extracted = text_normalization.classify_c2_conversation_title(raw_title, remark_code)
        facade = sidecar.classify_c2_conversation_title(raw_title, remark_code)
        assert_true(extracted == facade, f"C2 title facade mismatch: {(raw_title, remark_code)}")
        assert_true(extracted["conversation_type"] == expected_type, f"C2 title type mismatch: {extracted}")
        assert_true(extracted["admission_allowed"] is expected_allowed, f"C2 title admission mismatch: {extracted}")


def test_c2_remark_code_extraction_contract() -> None:
    assert_true(
        text_normalization.extract_c2_remark_codes("张三-CJDB9FB6", "CJDB9FB6") == ["CJDB9FB6"],
        "C2 remark code extraction should be stable and deduplicated",
    )
    fixed_cases = {
        "CJP6M3R7Alice...": ["CJ2DD408"],
        "CJ2DD408-VIP...": ["CJ2DD408"],
        "AliceCJP6M3R7...": ["CJ2DD408"],
        "CJP6M3R712:22": ["CJ2DD408"],
    }
    for raw_title, expected in fixed_cases.items():
        assert_true(
            text_normalization.extract_c2_remark_codes(raw_title) == expected,
            f"fixed C2 remark code boundary mismatch: {raw_title}",
        )
    assert_true(
        text_normalization.extract_c2_remark_codes("CJ50F3F6") == ["CJ50F3F6"],
        "standalone fixed-width C2 remark code must remain valid",
    )
    assert_true(text_normalization.extract_c2_remark_codes("张三") == [], "non-code title must stay empty")


def main() -> int:
    tests = [
        test_text_module_exports_expected_helpers,
        test_normalization_helpers_match_sidecar,
        test_file_transfer_aliases_match_sidecar,
        test_session_name_matching_matches_sidecar,
        test_quick_login_like_matches_sidecar,
        test_c2_conversation_title_admission_contract,
        test_c2_remark_code_extraction_contract,
    ]
    passed = 0
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
        passed += 1
    print(f"All {passed} WeChat Win32/OCR text normalization checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
