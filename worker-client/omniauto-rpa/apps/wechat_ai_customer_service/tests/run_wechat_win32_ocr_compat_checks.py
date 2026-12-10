"""Regression checks for the WeChat Win32/OCR compatibility adapter."""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import types
from unittest.mock import patch

from PIL import Image, ImageDraw


PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
WORKER_CLIENT_ROOT = PROJECT_ROOT.parent
if (
    (WORKER_CLIENT_ROOT / "chejin_worker_client").is_dir()
    and str(WORKER_CLIENT_ROOT) not in sys.path
):
    sys.path.insert(0, str(WORKER_CLIENT_ROOT))
SIDECAR_SCRIPT = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr_sidecar.py"

from apps.wechat_ai_customer_service.adapters.wechat_connector import (  # noqa: E402
    RPALockTimeoutError,
    WeChatConnector,
    add_friend_rpa_env,
    blind_send_without_ocr,
    compat_args,
    enqueue_simulated_inbound_message,
    guarded_send_confirmation_fallback,
    inject_simulated_inbound_messages,
    interactive_rpa_probe_env,
    parse_json_object,
    pop_simulated_inbound_message,
    rpa_payload_has_invalid_window_handle,
    rpa_payload_is_tray_hidden,
    rpa_payload_needs_interactive_confirmation,
    rpa_payload_needs_render_recovery,
    send_rpa_env,
    verify_send_from_messages,
    wechat_rpa_lock,
)
import apps.wechat_ai_customer_service.adapters.wechat_connector as wechat_connector_module  # noqa: E402
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (  # noqa: E402
    active_chat_matches,
    add_friend_ocr_compact,
    add_friend_login_or_security_block,
    add_friend_surface_readiness,
    add_friend_optional_field_fill_enabled,
    add_friend_virtual_key_for_digit,
    adapt_humanized_input_settings,
    auxiliary_wechat_shell_like,
    blind_target_confirmation_guard,
    blocking_screen_reason,
    build_message_observations_v3,
    capabilities_payload,
    classify_message_side,
    clear_add_friend_sidebar_search_box,
    classify_add_friend_ocr_surface,
    detect_session_subview_back_target,
    detect_blank_render,
    allow_blind_target_confirmation,
    find_add_friend_action_item,
    find_add_friend_search_result_item,
    likely_foreign_overlay_capture,
    normalize_add_friend_query,
    normalize_chat_title_for_match,
    parse_messages_from_ocr,
    parse_sessions_from_ocr,
    quick_login_like,
    send_rate_decision,
    session_name_matches,
    session_row_click_candidate_points,
    session_row_click_x,
    select_uia_edit_control,
    select_uia_send_button,
    humanized_chunk_text,
    add_friend_human_pause,
    type_add_friend_phone_query_like_human,
    type_add_friend_search_query,
    humanized_input_settings,
    input_text_region_state,
    input_region_visual_delta_confirms,
    input_region_soft_blank_noise,
    is_message_noise,
    find_visual_self_voice_context_anchor_target,
    find_voice_context_menu_anchor_target,
    find_voice_duration_context_anchor_target,
    find_voice_transcribe_menu_collapse_item_target,
    find_voice_transcribe_menu_item_target,
    find_voice_transcribe_target,
    jitter_client_click_surface_point,
    jitter_voice_transcribe_click_point,
    sendinput_safe_text,
    sendinput_utf16_units,
    voice_transcribe_click_candidate_points,
    voice_duration_context_click_target,
    voice_duration_text_like,
    voice_target_center_y,
    voice_transcribe_visual_button_score,
    merge_message_history_snapshots,
    message_anchor_match_type,
    message_probe_tokens,
    sidecar_message_content_key,
    normalize_anchor_reply_key,
    normalize_send_trigger_mode,
    normalize_wechat_window,
    non_retryable_input_failure,
    type_text_with_sendinput_unicode,
    ensure_visible_wechat_window,
    select_primary_visible_main_window,
    use_passive_probe_mode,
    validate_capture_geometry,
    validate_active_send_target,
    validate_send_geometry,
    scroll_to_latest_before_read_enabled,
    sidebar_visible_list_enhanced_ocr_items,
    active_ui_action_budget_decision,
    send_input_confirm_attempt_count,
    safe_send_trigger,
)
import apps.wechat_ai_customer_service.admin_backend.services.wechat_startup_check as startup_check  # noqa: E402
import apps.wechat_ai_customer_service.workflows.preflight as preflight  # noqa: E402
from apps.wechat_ai_customer_service.admin_backend.services.wechat_startup_check import evaluate_wechat_capability  # noqa: E402


class FakeControl:
    def __init__(self, *, name: str, control_type: str, rect: object, class_name: str = "") -> None:
        self.Name = name
        self.ControlTypeName = control_type
        self.BoundingRectangle = rect
        self.ClassName = class_name


class FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


_production_parse_sessions_from_ocr = parse_sessions_from_ocr
_production_parse_messages_from_ocr = parse_messages_from_ocr
_production_active_chat_matches = active_chat_matches
_production_find_voice_transcribe_target = find_voice_transcribe_target
_production_find_voice_duration_context_anchor_target = find_voice_duration_context_anchor_target
_production_find_visual_self_voice_context_anchor_target = find_visual_self_voice_context_anchor_target
_production_find_voice_context_menu_anchor_target = find_voice_context_menu_anchor_target
_production_input_text_region_state = input_text_region_state


class _CompatStructuralImage:
    """Pixel source that drives the real production layout builder."""

    def __init__(self, width: int, height: int, *, sidebar_edge: int | None = None) -> None:
        self.size = (width, height)
        self.width = width
        self.height = height
        if sidebar_edge is None:
            if width < 700:
                sidebar_edge = int(width * 0.55)
            elif width <= 1000:
                sidebar_edge = int(width * 0.40)
            else:
                sidebar_edge = int(width * 0.375)
        self.verticals = (int(width * 0.12), int(sidebar_edge))
        input_edge_ratio = 0.90 if width < 700 and height > width * 1.20 else 0.80
        self.horizontals = (int(height * 0.12), int(height * input_edge_ratio))

    def getpixel(self, point: tuple[int, int]) -> tuple[int, int, int]:
        x, y = point
        if any(x == boundary - 1 for boundary in self.verticals):
            return (20, 20, 20)
        if any(x == boundary + 1 for boundary in self.verticals):
            return (230, 230, 230)
        if any(y == boundary - 1 for boundary in self.horizontals):
            return (20, 20, 20)
        if any(y == boundary + 1 for boundary in self.horizontals):
            return (230, 230, 230)
        return (120, 120, 120)


def _compat_layout_regions(
    width: int,
    height: int,
    *,
    sidebar_edge: int | None = None,
) -> dict[str, object]:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    result = sidecar_mod.win32_ocr_layout.build_structural_layout_regions(
        _CompatStructuralImage(width, height, sidebar_edge=sidebar_edge)
    )
    assert_true(bool(result.get("ok")), f"production layout builder rejected compatibility frame: {result}")
    return result


def _compat_layout_snapshot(
    image_size: tuple[int, int],
    *,
    hwnd: int = 1001,
    frame_id: str | None = None,
    sidebar_edge: int | None = None,
) -> dict[str, object]:
    width, height = image_size
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    layout = _compat_layout_regions(width, height, sidebar_edge=sidebar_edge)
    return sidecar_mod.win32_ocr_layout.build_layout_snapshot(
        hwnd=hwnd,
        frame_id=frame_id or f"compat-{width}x{height}",
        capture_mode=sidecar_mod.win32_ocr_layout.CAPTURE_MODE_WINDOW_VISIBLE_SCREEN,
        image_size=image_size,
        capture_screen_origin=[0, 0],
        window_rect=[0, 0, width, height],
        client_rect=[0, 0, max(1, width - 18), max(1, height - 40)],
        client_screen_origin=[9, 32],
        dpi_scale=1.0,
        regions=layout["regions"],
        anchors=layout["anchors"],
        confidence=layout["confidence"],
        conflicts=layout["conflicts"],
        executable=bool(layout.get("ok")),
    )


def _empty_send_context_guard(
    sidecar_mod: object,
    image_size: tuple[int, int] = (980, 860),
) -> dict[str, object]:
    layout_snapshot = _compat_layout_snapshot(image_size)
    raw_guard = sidecar_mod.build_send_context_guard(
        [],
        layout_evidence={
            "ok": True,
            "layout_snapshot_id": layout_snapshot["layout_snapshot_id"],
            "message_viewport_bounds": list(
                layout_snapshot["message_viewport_bounds"]
            ),
        },
    )
    from chejin_worker_client.task_runner import (
        _bind_worker_continuity_contract_to_send_guard,
    )

    return _bind_worker_continuity_contract_to_send_guard(
        raw_guard,
        [],
        checkpoint={"committed_tail": []},
        checkpoint_comparison={"matched_pairs": []},
        empty_welcome_baseline=True,
    )


def _register_compat_image_layout(sidecar_mod: object, image: object, *, hwnd: int = 1001) -> dict[str, object]:
    image_size = tuple(getattr(image, "size", (0, 0))[:2])
    snapshot = _compat_layout_snapshot(
        image_size,
        hwnd=hwnd,
        frame_id=f"compat-image-{id(image)}",
    )
    sidecar_mod._LAYOUT_SNAPSHOT_STORE.put(snapshot)
    sidecar_mod._LATEST_LAYOUT_SNAPSHOT_BY_HWND[int(hwnd)] = snapshot["layout_snapshot_id"]
    sidecar_mod._LAYOUT_SNAPSHOT_ID_BY_IMAGE_ID[id(image)] = snapshot["layout_snapshot_id"]
    return snapshot


def _compat_session_click_contract(
    sidecar_mod: object,
    session: dict[str, object],
    *,
    image_size: tuple[int, int] = (980, 860),
    hwnd: int = 1001,
) -> dict[str, object]:
    """Attach the same dynamic row contract emitted by the production parser."""

    snapshot = _compat_layout_snapshot(image_size, hwnd=hwnd)
    sidecar_mod._LAYOUT_SNAPSHOT_STORE.put(snapshot)
    sidecar_mod._LATEST_LAYOUT_SNAPSHOT_BY_HWND[int(hwnd)] = snapshot["layout_snapshot_id"]
    row = dict(session)
    session_list = list(snapshot["session_list_bounds"])
    row["click_bounds"] = [
        int(session_list[0]),
        max(int(session_list[1]), int(row.get("top") or row.get("center_y") or 0) - 20),
        int(session_list[2]),
        min(int(session_list[3]), int(row.get("bottom") or row.get("center_y") or 0) + 20),
    ]
    row["layout_snapshot_id"] = snapshot["layout_snapshot_id"]
    return row


def parse_sessions_from_ocr(
    ocr_items: list[dict[str, object]],
    image_size: tuple[int, int],
    *,
    screenshot: object | None = None,
    layout_snapshot: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    return _production_parse_sessions_from_ocr(
        ocr_items,
        image_size,
        screenshot=screenshot,
        layout_snapshot=layout_snapshot or _compat_layout_snapshot(image_size),
    )


def parse_messages_from_ocr(
    ocr_items: list[dict[str, object]],
    image_size: tuple[int, int],
    *,
    target: str,
    screenshot: object | None = None,
    layout_snapshot: dict[str, object] | None = None,
) -> list[dict[str, object]]:
    return _production_parse_messages_from_ocr(
        ocr_items,
        image_size,
        target=target,
        screenshot=screenshot,
        layout_snapshot=layout_snapshot or _compat_layout_snapshot(image_size),
    )


def active_chat_matches(
    ocr_items: list[dict[str, object]],
    image_size: tuple[int, int],
    *,
    target: str,
    exact: bool,
    layout_snapshot: dict[str, object] | None = None,
) -> bool:
    return _production_active_chat_matches(
        ocr_items,
        image_size,
        target=target,
        exact=exact,
        layout_snapshot=layout_snapshot or _compat_layout_snapshot(image_size),
    )


def _dynamic_message_side(item: dict[str, object], image_size: tuple[int, int]) -> str:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    snapshot = _compat_layout_snapshot(image_size)
    boundary_x = int(snapshot["message_viewport_bounds"][0])
    return str(
        sidecar_mod.classify_message_side_details(
            item,
            width=image_size[0],
            boundary_x=boundary_x,
        ).get("side")
        or "unknown"
    )


def find_voice_transcribe_target(
    ocr_items: list[dict[str, object]],
    image_size: tuple[int, int],
    *,
    allow_inferred: bool = True,
    layout_snapshot: dict[str, object] | None = None,
) -> dict[str, object] | None:
    return _production_find_voice_transcribe_target(
        ocr_items,
        image_size,
        allow_inferred=allow_inferred,
        layout_snapshot=layout_snapshot or _compat_layout_snapshot(image_size),
    )


def find_voice_duration_context_anchor_target(
    ocr_items: list[dict[str, object]],
    image_size: tuple[int, int],
    *,
    excluded_anchor_keys: set[str] | None = None,
    layout_snapshot: dict[str, object] | None = None,
) -> dict[str, object] | None:
    return _production_find_voice_duration_context_anchor_target(
        ocr_items,
        image_size,
        excluded_anchor_keys=excluded_anchor_keys,
        layout_snapshot=layout_snapshot or _compat_layout_snapshot(image_size),
    )


def find_visual_self_voice_context_anchor_target(
    image: object,
    image_size: tuple[int, int],
    ocr_items: list[dict[str, object]] | None = None,
    excluded_anchor_keys: set[str] | None = None,
    parsed_messages: list[dict[str, object]] | None = None,
) -> dict[str, object] | None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    _register_compat_image_layout(sidecar_mod, image)
    return _production_find_visual_self_voice_context_anchor_target(
        image,
        image_size,
        ocr_items,
        excluded_anchor_keys,
        parsed_messages,
    )


def find_voice_context_menu_anchor_target(
    image: object,
    ocr_items: list[dict[str, object]],
    image_size: tuple[int, int],
    *,
    excluded_anchor_keys: set[str] | None = None,
    parsed_messages: list[dict[str, object]] | None = None,
) -> dict[str, object] | None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    _register_compat_image_layout(sidecar_mod, image)
    return _production_find_voice_context_menu_anchor_target(
        image,
        ocr_items,
        image_size,
        excluded_anchor_keys=excluded_anchor_keys,
        parsed_messages=parsed_messages,
    )


def input_text_region_state(
    screenshot: object,
    ocr_items: list[dict[str, object]],
    *,
    geometry: dict[str, object],
) -> dict[str, object]:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    _register_compat_image_layout(sidecar_mod, screenshot)
    return _production_input_text_region_state(screenshot, ocr_items, geometry=geometry)


def make_ocr_item(text: str, left: int, top: int, right: int, bottom: int) -> dict[str, object]:
    return {
        "text": text,
        "left": float(left),
        "top": float(top),
        "right": float(right),
        "bottom": float(bottom),
        "center_x": (left + right) / 2.0,
        "center_y": (top + bottom) / 2.0,
        "confidence": 0.92,
    }


def run_sidecar_script_without_pythonpath(
    args: list[str],
    *,
    cwd: Path | str,
    timeout: int = 20,
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    return subprocess.run(
        [sys.executable, str(SIDECAR_SCRIPT), *args],
        cwd=str(cwd),
        env=env,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=timeout,
        check=False,
    )


def test_sidecar_script_bootstraps_project_root_without_pythonpath() -> None:
    with tempfile.TemporaryDirectory() as temp:
        result = run_sidecar_script_without_pythonpath(["--help"], cwd=temp)
    assert_true(
        result.returncode == 0,
        f"sidecar script should bootstrap project root before absolute apps imports: rc={result.returncode}, stderr={result.stderr[-500:]}",
    )


def test_sidecar_help_exposes_stable_actions_and_flags() -> None:
    with tempfile.TemporaryDirectory() as temp:
        result = run_sidecar_script_without_pythonpath(["--help"], cwd=temp)
    assert_true(result.returncode == 0, f"sidecar --help failed: rc={result.returncode}, stderr={result.stderr[-500:]}")
    help_text = result.stdout
    for action in (
        "status",
        "capabilities",
        "sessions",
        "messages",
        "send",
        "recover-render",
        "add-friend-entry-click-plan-windows",
    ):
        assert_true(action in help_text, f"sidecar --help should expose stable action {action}: {help_text[:800]}")
    for flag in (
        "--target",
        "--session-key",
        "--text",
        "--phone",
        "--wechat",
        "--verify-message",
        "--remark-name",
        "--remark-code",
        "--calibration-only",
        "--history-load-times",
        "--history-mode",
        "--anchor-id",
        "--anchor-content-key",
        "--reply-content-key",
        "--restore-to-latest",
        "--no-restore-to-latest",
        "--artifact-dir",
        "--daemon",
    ):
        assert_true(flag in help_text, f"sidecar --help should expose stable flag {flag}: {help_text[:800]}")


def test_sidecar_contract_validation_failure_is_json_without_window_probe() -> None:
    with tempfile.TemporaryDirectory() as temp:
        result = run_sidecar_script_without_pythonpath(
            ["add-friend-entry-click-plan-windows", "--phone", "13800000051", "--artifact-dir", temp],
            cwd=temp,
        )
    assert_true(result.returncode == 1, f"invalid add_friend payload should fail with rc=1: rc={result.returncode}, stdout={result.stdout}")
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"sidecar failure stdout should remain JSON: {exc}; stdout={result.stdout!r}") from exc
    assert_true(payload.get("ok") is False, f"invalid payload should fail: {payload}")
    assert_true(payload.get("state") == "task_payload_invalid", f"invalid payload state mismatch: {payload}")
    assert_true(payload.get("task_status") == "failed", f"invalid payload task_status mismatch: {payload}")
    assert_true(payload.get("error_code") == "TASK_PAYLOAD_INVALID", f"invalid payload error_code mismatch: {payload}")
    assert_true(payload.get("current_step") == "payload_validation", f"invalid payload current_step mismatch: {payload}")
    assert_true(payload.get("wechat_ui_action_attempted") is False, f"validation failure must not touch WeChat UI: {payload}")
    assert_true(
        payload.get("window_probe", {}).get("reason") == "task_payload_invalid_before_window_probe",
        f"validation failure should occur before window probe: {payload}",
    )
    assert_true(
        payload.get("server_report_payload", {}).get("task.error_code") == "TASK_PAYLOAD_INVALID",
        f"server report should keep invalid-payload error code: {payload}",
    )


def test_sidecar_facade_exports_contract_surface() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_module

    for action in (
        "status",
        "capabilities",
        "sessions",
        "messages",
        "send",
        "recover-render",
        "add-friend-entry-click-plan-windows",
    ):
        assert_true(action in sidecar_module.SIDECAR_ACTION_CHOICES, f"sidecar action choice missing: {action}")
    required_exports = (
        "main",
        "run_action",
        "run_sidecar_cli",
        "args_for_daemon_request",
        "parse_sessions_from_ocr",
        "parse_messages_from_ocr",
        "validate_capture_geometry",
        "validate_send_geometry",
        "validate_active_send_target",
        "normalize_wechat_window",
        "add_friend_surface_readiness",
        "add_friend_entry_click_plan_payload",
        "send_payload",
    )
    for name in required_exports:
        exported = getattr(sidecar_module, name, None)
        assert_true(callable(exported), f"sidecar facade should keep callable export {name}")


def test_run_sidecar_cli_accepts_visible_session_candidate() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_module

    captured = {}

    def fake_run_action(args):
        captured["action"] = args.action
        captured["visible_session_candidate"] = args.visible_session_candidate
        return {"ok": True, "state": "chat_target_confirmed"}

    original = sidecar_module.run_action
    sidecar_module.run_action = fake_run_action
    try:
        payload = sidecar_module.run_sidecar_cli(
            [
                "open-chat",
                "--target",
                "CJR8S5K3虾丸子大",
                "--remark-code",
                "CJDB9FB6",
                "--target-mode",
                "visible",
                "--visible-session-candidate",
                '{"name":"CJDB9FB6\\u867e\\u4e38","center_y":143.5}',
            ]
        )
    finally:
        sidecar_module.run_action = original
    assert_true(payload.get("ok") is True, f"CLI should accept visible-session candidate: {payload}")
    assert_true(captured.get("action") == "open-chat", f"unexpected captured action: {captured}")
    assert_true("CJDB9FB6" in str(captured.get("visible_session_candidate")), f"candidate should reach run_action: {captured}")


def test_run_sidecar_cli_accepts_chat_fact_roi_ocr() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_module

    captured = {}

    def fake_run_action(args):
        captured["action"] = args.action
        captured["chat_fact_roi_ocr"] = args.chat_fact_roi_ocr
        return {"ok": True, "state": "messages_ocr"}

    original = sidecar_module.run_action
    sidecar_module.run_action = fake_run_action
    try:
        payload = sidecar_module.run_sidecar_cli(
            [
                "messages",
                "--target",
                "CJ50F3F6",
                "--chat-fact-roi-ocr",
            ]
        )
    finally:
        sidecar_module.run_action = original
    assert_true(payload.get("ok") is True, f"CLI should accept ROI OCR: {payload}")
    assert_true(captured.get("action") == "messages", f"unexpected action: {captured}")
    assert_true(captured.get("chat_fact_roi_ocr") is True, f"ROI flag lost: {captured}")


def test_run_sidecar_cli_accepts_same_frame_full_ocr_evidence() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_module

    captured = {}
    evidence = {
        "frame_id": "frame-cli-replay",
        "screenshot_path": "C:/evidence/frame.png",
    }

    def fake_run_action(args):
        captured["action"] = args.action
        captured["same_frame_full_ocr_evidence"] = (
            args.same_frame_full_ocr_evidence
        )
        return {"ok": True, "state": "messages_ocr"}

    original = sidecar_module.run_action
    sidecar_module.run_action = fake_run_action
    try:
        payload = sidecar_module.run_sidecar_cli(
            [
                "messages",
                "--target",
                "CJ50F3F6",
                "--same-frame-full-ocr-evidence",
                json.dumps(evidence),
            ]
        )
    finally:
        sidecar_module.run_action = original
    assert_true(payload.get("ok") is True, f"CLI replay evidence failed: {payload}")
    assert_true(captured.get("action") == "messages", f"unexpected action: {captured}")
    assert_true(
        json.loads(str(captured.get("same_frame_full_ocr_evidence") or "{}"))
        == evidence,
        f"same-frame evidence lost: {captured}",
    )


def test_voice_daemon_request_preserves_formal_action_identity() -> None:
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (
        args_for_daemon_request,
    )

    argv = args_for_daemon_request(
        {
            "action": "voice-transcribe",
            "canonical_voice_action_id": "voice-action-1",
            "reserved_worker_stable_id": "worker-message-9",
        }
    )
    assert_true(
        argv[argv.index("--canonical-voice-action-id") + 1]
        == "voice-action-1",
        f"canonical action id lost: {argv}",
    )
    assert_true(
        argv[argv.index("--reserved-worker-stable-id") + 1]
        == "worker-message-9",
        f"reserved worker id lost: {argv}",
    )


def test_messages_daemon_request_preserves_chat_fact_roi_ocr_mode() -> None:
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (
        args_for_daemon_request,
    )

    argv = args_for_daemon_request(
        {
            "action": "messages",
            "target": "CJ50F3F6",
            "chat_fact_roi_ocr": True,
        }
    )
    assert_true(
        "--chat-fact-roi-ocr" in argv,
        f"daemon must preserve the pre-send ROI OCR request: {argv}",
    )
    open_chat_argv = args_for_daemon_request(
        {
            "action": "open-chat",
            "target": "CJ50F3F6",
            "chat_fact_roi_ocr": True,
        }
    )
    assert_true(
        "--chat-fact-roi-ocr" in open_chat_argv,
        "daemon must preserve the ROI mode for the reusable locate frame: "
        f"{open_chat_argv}",
    )
    replay_evidence = {
        "frame_id": "frame-daemon-replay",
        "screenshot_path": "C:/evidence/frame.png",
    }
    replay_argv = args_for_daemon_request(
        {
            "action": "messages",
            "target": "CJ50F3F6",
            "same_frame_full_ocr_evidence": replay_evidence,
        }
    )
    serialized = replay_argv[
        replay_argv.index("--same-frame-full-ocr-evidence") + 1
    ]
    assert_true(
        json.loads(serialized) == replay_evidence,
        f"daemon must preserve same-frame evidence: {replay_argv}",
    )

def test_parse_sessions_from_ocr() -> None:
    items = [
        {"text": "Q搜索", "confidence": 0.99, "left": 110, "right": 170, "top": 55, "bottom": 80, "center_x": 140, "center_y": 68},
        {"text": "文件传输助手", "confidence": 0.99, "left": 155, "right": 260, "top": 117, "bottom": 140, "center_x": 205, "center_y": 128},
        {"text": "星期三", "confidence": 0.99, "left": 280, "right": 322, "top": 119, "bottom": 138, "center_x": 301, "center_y": 128},
        {"text": "您想今天定，我完全理...", "confidence": 0.96, "left": 154, "right": 316, "top": 143, "bottom": 165, "center_x": 235, "center_y": 154},
        {"text": "销售丁", "confidence": 0.99, "left": 154, "right": 195, "top": 198, "bottom": 221, "center_x": 174, "center_y": 209},
        {"text": "[图片]", "confidence": 0.96, "left": 154, "right": 200, "top": 225, "bottom": 247, "center_x": 177, "center_y": 236},
        {"text": "新数据测试", "confidence": 0.99, "left": 154, "right": 247, "top": 361, "bottom": 385, "center_x": 200, "center_y": 373},
        {"text": "[文件] recorder_expor...", "confidence": 0.96, "left": 157, "right": 321, "top": 388, "bottom": 408, "center_x": 239, "center_y": 398},
    ]
    sessions = parse_sessions_from_ocr(items, (641, 919))
    names = [item["name"] for item in sessions]
    assert_true(names == ["文件传输助手", "销售丁", "新数据测试"], f"unexpected sessions: {names}")
    assert_true(
        sessions[0].get("preview") == "您想今天定，我完全理...",
        f"session preview should be parsed from the same row: {sessions[0]}",
    )


def test_sessions_payload_reports_unresolved_layout_instead_of_empty_success() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    image = Image.new("RGB", (980, 860), "white")
    search_item = {
        "text": "Q搜索",
        "left": 105.0,
        "right": 169.0,
        "top": 58.0,
        "bottom": 85.0,
        "center_x": 137.0,
        "center_y": 71.5,
        "confidence": 0.907,
    }
    unresolved = {
        "valid": False,
        "layout_snapshot_id": "layout-unresolved",
        "layout_builder": {
            "ok": False,
            "confidence": 0.0,
            "conflicts": ["shared_header_boundary_missing"],
        },
    }
    originals = {
        "win32gui": sidecar_mod.win32gui,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "session_list_ocr_items": sidecar_mod.session_list_ocr_items,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "quick_login_like": sidecar_mod.quick_login_like,
        "blocking_screen_reason": sidecar_mod.blocking_screen_reason,
        "layout_snapshot_for_image": sidecar_mod.layout_snapshot_for_image,
    }
    try:
        sidecar_mod.capture_wechat = lambda *_args, **_kwargs: (image, "sessions.png")
        sidecar_mod.run_ocr = lambda _image: [search_item]
        sidecar_mod.session_list_ocr_items = lambda *_args, **_kwargs: ([search_item], 0)
        sidecar_mod.get_window_geometry = lambda _hwnd: {
            "left": 0,
            "top": 0,
            "right": 980,
            "bottom": 860,
            "width": 980,
            "height": 860,
        }
        sidecar_mod.quick_login_like = lambda *_args, **_kwargs: False
        sidecar_mod.blocking_screen_reason = lambda *_args, **_kwargs: ""
        sidecar_mod.layout_snapshot_for_image = lambda _image: unresolved
        payload = sidecar_mod.sessions_payload(1001, {"ok": True})
        assert_true(payload.get("ok") is False, f"invalid layout became an empty success: {payload}")
        assert_true(payload.get("state") == "sessions_layout_unresolved", f"wrong state: {payload}")
        assert_true(payload.get("error_code") == "WECHAT_UI_LAYOUT_UNRESOLVED", f"wrong error: {payload}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_sidebar_visible_list_enhanced_ocr_recovers_pinned_gray_sessions() -> None:
    image = Image.new("RGB", (980, 860), "white")
    scale = 2.0
    layout_snapshot = _compat_layout_snapshot((980, 860))
    crop_left, crop_top, _crop_right, _crop_bottom = layout_snapshot["session_list_bounds"]

    def fake_ocr_runner(_image):
        assert_true(
            _image.size
            == (
                int((layout_snapshot["session_list_bounds"][2] - crop_left) * scale),
                int((layout_snapshot["session_list_bounds"][3] - crop_top) * scale),
            ),
            f"enhanced OCR used the wrong source crop: {_image.size}",
        )
        return [
            {
                "text": "CJR8S5K3虾丸子大...",
                "confidence": 0.997,
                "left": (154 - crop_left) * scale,
                "right": (330 - crop_left) * scale,
                "top": (117 - crop_top) * scale,
                "bottom": (140 - crop_top) * scale,
                "center_x": (242 - crop_left) * scale,
                "center_y": (128.5 - crop_top) * scale,
            },
            {
                "text": "CJTOP02第二个置顶",
                "confidence": 0.991,
                "left": (154 - crop_left) * scale,
                "right": (324 - crop_left) * scale,
                "top": (198 - crop_top) * scale,
                "bottom": (221 - crop_top) * scale,
                "center_x": (239 - crop_left) * scale,
                "center_y": (209.5 - crop_top) * scale,
            },
        ]

    full_ocr_items = [
        {"text": "★钢岚、奶哥1群", "confidence": 0.99, "left": 154, "right": 300, "top": 274, "bottom": 298, "center_x": 227, "center_y": 286},
    ]
    enhanced = sidebar_visible_list_enhanced_ocr_items(
        image,
        (980, 860),
        ocr_runner=fake_ocr_runner,
        layout_snapshot=layout_snapshot,
    )
    sessions = parse_sessions_from_ocr(full_ocr_items + enhanced, (980, 860), screenshot=image)
    names = [item["name"] for item in sessions]
    assert_true(names[:2] == ["CJR8S5K3虾丸子大...", "CJTOP02第二个置顶"], f"enhanced OCR should recover all pinned gray rows: {names}")
    assert_true(enhanced and enhanced[0].get("ocr_source") == "sidebar_visible_list_enhanced", f"enhanced OCR source should be marked: {enhanced}")
    assert_true(
        round(float(enhanced[0].get("left") or 0), 3) == 154.0
        and round(float(enhanced[0].get("center_y") or 0), 3) == 128.5,
        f"enhanced OCR coordinates were not mapped back to the source frame: {enhanced[0]}",
    )
    assert_true(
        "layout_snapshot_id" not in enhanced[0] and "executable" not in enhanced[0],
        f"enhanced OCR must not create click authority: {enhanced[0]}",
    )


def test_parse_sessions_detects_visual_unread_red_dot() -> None:
    image = Image.new("RGB", (641, 919), "white")
    draw = ImageDraw.Draw(image)
    draw.ellipse((124, 112, 144, 132), fill=(250, 81, 81))
    items = [
        {"text": "销售丁", "confidence": 0.99, "left": 154, "right": 195, "top": 117, "bottom": 140, "center_x": 174, "center_y": 128},
        {"text": "服务号", "confidence": 0.99, "left": 154, "right": 215, "top": 198, "bottom": 221, "center_x": 184, "center_y": 209},
    ]
    sessions = parse_sessions_from_ocr(items, (641, 919), screenshot=image)
    assert_true(sessions[0].get("unread_badge") == "visual_red_dot", f"red dot should become unread signal: {sessions}")
    assert_true(not sessions[1].get("unread_badge"), f"nearby rows should not inherit unread dot: {sessions}")


def test_parse_sessions_normalizes_truncated_file_transfer() -> None:
    items = [
        {"text": "文件传输..昨天02:57", "confidence": 0.93, "left": 156, "right": 302, "top": 117, "bottom": 140, "center_x": 229, "center_y": 128},
        {"text": "销售丁", "confidence": 0.99, "left": 154, "right": 195, "top": 198, "bottom": 221, "center_x": 174, "center_y": 209},
    ]
    sessions = parse_sessions_from_ocr(items, (981, 860))
    names = [item["name"] for item in sessions]
    assert_true(names[:2] == ["文件传输助手", "销售丁"], f"truncated file-transfer alias should normalize: {names}")


def test_parse_sessions_normalizes_file_transfer_with_mixed_ellipsis_time() -> None:
    items = [
        {"text": "Q搜索", "confidence": 0.99, "left": 120, "right": 170, "top": 55, "bottom": 80, "center_x": 145, "center_y": 68},
        {"text": "文件传输.…．昨天23:05", "confidence": 0.93, "left": 154, "right": 316, "top": 117, "bottom": 140, "center_x": 235, "center_y": 128},
        {"text": "[OmniAuto自测] 在的...", "confidence": 0.96, "left": 154, "right": 322, "top": 143, "bottom": 165, "center_x": 238, "center_y": 154},
        {"text": "销售丁", "confidence": 0.99, "left": 154, "right": 195, "top": 198, "bottom": 221, "center_x": 174, "center_y": 209},
    ]
    sessions = parse_sessions_from_ocr(items, (980, 860))
    names = [item["name"] for item in sessions]
    assert_true(names[:2] == ["文件传输助手", "销售丁"], f"mixed ellipsis file-transfer alias should normalize: {names}")


def test_parse_sessions_strips_standalone_relative_day_suffix() -> None:
    items = [
        {"text": "新数据测试昨天", "confidence": 0.93, "left": 154, "right": 286, "top": 117, "bottom": 140, "center_x": 220, "center_y": 128},
        {"text": "销售丁", "confidence": 0.99, "left": 154, "right": 195, "top": 198, "bottom": 221, "center_x": 174, "center_y": 209},
    ]
    sessions = parse_sessions_from_ocr(items, (981, 860))
    names = [item["name"] for item in sessions]
    assert_true(names[:2] == ["新数据测试", "销售丁"], f"standalone relative day suffix should normalize: {names}")


def test_parse_sessions_keeps_truncated_remark_code_title_with_time_suffix() -> None:
    items = [
        {"text": "CJDB9FB6 虾丸子大...13:09", "confidence": 0.949, "left": 154, "right": 373, "top": 117, "bottom": 141, "center_x": 263.5, "center_y": 129.0},
        {"text": "0114桃李天下内.Q", "confidence": 0.88, "left": 153, "right": 328, "top": 200, "bottom": 223, "center_x": 240, "center_y": 211.5},
        {"text": "只争朝夕：还有...", "confidence": 0.91, "left": 154, "right": 328, "top": 225, "bottom": 247, "center_x": 241, "center_y": 236},
    ]
    sessions = parse_sessions_from_ocr(items, (980, 860))
    names = [item["name"] for item in sessions]
    assert_true(names[0] == "CJDB9FB6 虾丸子大", f"truncated code title with time should survive session parsing: {sessions}")
    assert_true(
        sessions[0]["c2_remark_code_candidates"] == ["CJDB9FB6"],
        f"time suffix cleanup must preserve private short-code admission: {sessions}",
    )
    assert_true(
        sessions[0]["conversation_type"] == "private",
        f"cleaned short-code title must remain private: {sessions}",
    )
    assert_true("只争朝夕：还有..." not in names, f"preview text with ellipsis should not become a session title: {sessions}")


def test_parse_sessions_preserves_duplicate_display_names_with_session_keys() -> None:
    items = [
        {"text": "销售丁", "confidence": 0.99, "left": 154, "right": 195, "top": 117, "bottom": 140, "center_x": 174, "center_y": 128},
        {"text": "您好", "confidence": 0.96, "left": 154, "right": 195, "top": 143, "bottom": 165, "center_x": 174, "center_y": 154},
        {"text": "销售丁", "confidence": 0.99, "left": 154, "right": 195, "top": 198, "bottom": 221, "center_x": 174, "center_y": 209},
        {"text": "晚上好", "confidence": 0.96, "left": 154, "right": 215, "top": 225, "bottom": 247, "center_x": 184, "center_y": 236},
    ]
    sessions = parse_sessions_from_ocr(items, (641, 919))
    xucong = [item for item in sessions if item.get("name") == "销售丁"]
    assert_true(len(xucong) == 2, f"duplicate display names should be preserved for ambiguity handling: {sessions}")
    assert_true(bool(xucong[0].get("session_key")), f"first duplicate should carry session key: {xucong}")
    assert_true(bool(xucong[1].get("session_key")), f"second duplicate should carry session key: {xucong}")
    assert_true(
        xucong[0].get("session_key") != xucong[1].get("session_key"),
        f"duplicate display names should not collapse to the same session key: {xucong}",
    )


def test_add_friend_query_normalization_prefers_phone_digits() -> None:
    assert_true(normalize_add_friend_query(phone="138 0000-0003", wechat="wxid_demo") == "13800000051", "phone digits should be the primary add_friend query")
    assert_true(normalize_add_friend_query(phone="", wechat=" wxid_demo ") == "wxid_demo", "wechat id should be used when phone is empty")
    assert_true(add_friend_ocr_compact(" 网络查找手机 / QQ号 ") == "网络查找手机/qq号", "OCR text should compact consistently")


def test_add_friend_search_result_detection_from_ocr() -> None:
    items = [
        {"text": "搜索", "confidence": 0.98, "left": 120, "right": 170, "top": 62, "bottom": 86, "center_x": 145, "center_y": 74},
        {"text": "网络查找手机/QQ号：13800000051", "confidence": 0.98, "left": 225, "right": 520, "top": 170, "bottom": 205, "center_x": 372, "center_y": 187},
        {"text": "13800000051", "confidence": 0.98, "left": 260, "right": 386, "top": 250, "bottom": 276, "center_x": 323, "center_y": 263},
    ]
    result = find_add_friend_search_result_item(items, "13800000051", (980, 860))
    assert_true(result is not None, f"phone search result should be detected: {items}")
    assert_true("13800000051" in str(result.get("text")), f"result should carry the searched phone: {result}")


def test_add_friend_surface_classification() -> None:
    add_entry_items = [
        {"text": "挂杌山兮", "confidence": 0.98, "left": 410, "right": 510, "top": 250, "bottom": 280, "center_x": 460, "center_y": 265},
        {"text": "添加到通讯录", "confidence": 0.99, "left": 430, "right": 560, "top": 520, "bottom": 555, "center_x": 495, "center_y": 538},
    ]
    add_entry = classify_add_friend_ocr_surface(add_entry_items, (980, 860))
    assert_true(add_entry.get("state") == "add_contact_entry", f"add contact entry should be classified: {add_entry}")
    assert_true(find_add_friend_action_item(add_entry_items, ("添加到通讯录",), (980, 860)) is not None, "add button should be located")

    invite_items = [
        {"text": "发送添加朋友申请", "confidence": 0.99, "left": 260, "right": 450, "top": 180, "bottom": 215, "center_x": 355, "center_y": 197},
        {"text": "备注名", "confidence": 0.98, "left": 260, "right": 340, "top": 318, "bottom": 345, "center_x": 300, "center_y": 332},
        {"text": "发送", "confidence": 0.99, "left": 808, "right": 880, "top": 760, "bottom": 795, "center_x": 844, "center_y": 778},
    ]
    invite = classify_add_friend_ocr_surface(invite_items, (980, 860))
    assert_true(invite.get("state") == "invite_form", f"invite form should be classified: {invite}")

    already_items = [
        {"text": "发消息", "confidence": 0.99, "left": 430, "right": 500, "top": 550, "bottom": 580, "center_x": 465, "center_y": 565},
        {"text": "音视频通话", "confidence": 0.99, "left": 515, "right": 630, "top": 550, "bottom": 580, "center_x": 572, "center_y": 565},
    ]
    already = classify_add_friend_ocr_surface(already_items, (980, 860))
    assert_true(already.get("result_code") == "already_friend", f"already-friend state should become result_code: {already}")

    windows_profile_items = [
        {"text": "朋友资料", "confidence": 0.99, "left": 68, "right": 142, "top": 290, "bottom": 312, "center_x": 105, "center_y": 301},
        {"text": "发消息", "confidence": 0.99, "left": 93, "right": 142, "top": 794, "bottom": 813, "center_x": 117, "center_y": 803},
        {"text": "语音聊天", "confidence": 0.99, "left": 182, "right": 246, "top": 795, "bottom": 813, "center_x": 214, "center_y": 804},
        {"text": "视频聊天", "confidence": 0.99, "left": 278, "right": 342, "top": 795, "bottom": 813, "center_x": 310, "center_y": 804},
    ]
    windows_profile = classify_add_friend_ocr_surface(windows_profile_items, (428, 577))
    assert_true(windows_profile.get("result_code") == "already_friend", f"Windows friend profile should become already_friend: {windows_profile}")

    not_found_items = [
        {"text": "该用户不存在", "confidence": 0.99, "left": 330, "right": 500, "top": 300, "bottom": 330, "center_x": 415, "center_y": 315},
    ]
    not_found = classify_add_friend_ocr_surface(not_found_items, (980, 860))
    assert_true(not_found.get("error_code") == "PHONE_NOT_FOUND", f"not found state should map to PHONE_NOT_FOUND: {not_found}")


def test_add_friend_surface_readiness_blocks_blank_or_empty_ocr() -> None:
    blank = Image.new("RGB", (980, 860), "white")
    readiness = add_friend_surface_readiness(blank, [], {"width": 980, "height": 860}, stage="after_search")
    assert_true(readiness.get("ok") is False, f"blank add_friend surface should be blocked: {readiness}")
    assert_true(readiness.get("error_code") == "WECHAT_RENDER_NOT_READY", f"blank surface should not become PHONE_NOT_FOUND: {readiness}")

    sparse = Image.new("RGB", (980, 860), "white")
    sparse_items = [{"text": "Weixin", "confidence": 0.98, "left": 10, "right": 80, "top": 10, "bottom": 34, "center_x": 45, "center_y": 22}]
    sparse_readiness = add_friend_surface_readiness(sparse, sparse_items, {"width": 980, "height": 860}, stage="before_search")
    assert_true(sparse_readiness.get("ok") is False, f"title-only WeChat shell should be blocked: {sparse_readiness}")
    assert_true(sparse_readiness.get("error_code") == "WECHAT_RENDER_NOT_READY", f"title-only shell should be render-not-ready: {sparse_readiness}")

    not_found_items = [{"text": "该用户不存在", "confidence": 0.98, "left": 320, "right": 500, "top": 290, "bottom": 322, "center_x": 410, "center_y": 306}]
    not_found_readiness = add_friend_surface_readiness(sparse, not_found_items, {"width": 980, "height": 860}, stage="after_search")
    assert_true(not_found_readiness.get("ok") is True, f"single business error text should remain classifiable: {not_found_readiness}")

    login_items = [{"text": "全，请重新登录。", "confidence": 0.99, "left": 180, "right": 303, "top": 213, "bottom": 232, "center_x": 241, "center_y": 222}]
    login_geometry = {"width": 368, "height": 484}
    login_block = add_friend_login_or_security_block(login_items, geometry=login_geometry)
    assert_true(login_block.get("detected") is True, f"login prompt should be detected: {login_block}")
    login_readiness = add_friend_surface_readiness(sparse, login_items, login_geometry, stage="entry_before_click")
    assert_true(login_readiness.get("ok") is False, f"login prompt must stop before clicking: {login_readiness}")
    assert_true(login_readiness.get("error_code") == "WECHAT_WINDOW_NOT_READY", f"login prompt should map to window-not-ready: {login_readiness}")

    security_items = [{"text": "账号安全，操作频繁，请稍后再试", "confidence": 0.99, "left": 430, "right": 720, "top": 260, "bottom": 288, "center_x": 575, "center_y": 274}]
    security_readiness = add_friend_surface_readiness(sparse, security_items, {"width": 980, "height": 860}, stage="entry_before_click")
    assert_true(security_readiness.get("ok") is False, f"security prompt must stop before clicking: {security_readiness}")
    assert_true(security_readiness.get("error_code") == "ACCOUNT_RESTRICTED", f"security prompt should map to restricted: {security_readiness}")

    sidebar_preview_items = [
        {"text": "文件传输助手", "confidence": 0.98, "left": 155, "right": 270, "top": 116, "bottom": 140, "center_x": 212, "center_y": 128},
        {"text": "【低压发送安全验证】", "confidence": 0.98, "left": 161, "right": 313, "top": 144, "bottom": 164, "center_x": 237, "center_y": 154},
    ]
    preview_layout = _compat_layout_snapshot((981, 860))
    preview_block = add_friend_login_or_security_block(
        sidebar_preview_items,
        geometry={"width": 981, "height": 860},
        layout_snapshot=preview_layout,
    )
    assert_true(preview_block.get("detected") is False, f"sidebar chat preview must not become a security block: {preview_block}")
    preview_readiness = add_friend_surface_readiness(
        sparse,
        sidebar_preview_items,
        {"width": 981, "height": 860},
        stage="entry_before_click",
        layout_snapshot=preview_layout,
    )
    assert_true(preview_readiness.get("ok") is True, f"sidebar security words should not block add_friend: {preview_readiness}")

    chat_explanation_items = [
        {"text": "销售丁", "confidence": 0.99, "left": 352, "right": 398, "top": 56, "bottom": 82, "center_x": 375, "center_y": 69},
        {
            "text": "遇到登录、安全验证、操作频繁、账号异常等状态",
            "confidence": 0.99,
            "left": 466,
            "right": 856,
            "top": 472,
            "bottom": 495,
            "center_x": 661,
            "center_y": 483,
        },
    ]
    chat_explanation_block = add_friend_login_or_security_block(
        chat_explanation_items,
        geometry={"width": 981, "height": 860},
        layout_snapshot=preview_layout,
    )
    assert_true(
        chat_explanation_block.get("detected") is False,
        f"normal chat explanation about security prompts must not block add_friend: {chat_explanation_block}",
    )
    chat_explanation_readiness = add_friend_surface_readiness(
        sparse,
        chat_explanation_items,
        {"width": 981, "height": 860},
        stage="entry_before_click",
    )
    assert_true(
        chat_explanation_readiness.get("ok") is True,
        f"main-chat security discussion should stay readable for add_friend: {chat_explanation_readiness}",
    )


def test_connector_add_friend_builds_win32_ocr_request() -> None:
    class FakeAddFriendConnector(WeChatConnector):
        def __init__(self) -> None:
            object.__setattr__(self, "calls", [])

        def call_compat_sidecar(self, args: list[str], *, allow_failure: bool = False, primary_payload: dict[str, Any] | None = None, env_overrides: dict[str, str] | None = None) -> dict[str, Any]:
            self.calls.append({"args": list(args), "allow_failure": allow_failure, "env": dict(env_overrides or {})})
            return {"ok": True, "state": "completed", "result_code": "invite_sent"}

    connector = FakeAddFriendConnector()
    result = connector.add_friend(
        phone="13800000051",
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P-6889",
        remark_code="CJ8K2P",
    )
    assert_true(result.get("ok") is True and result.get("result_code") == "invite_sent", f"unexpected add_friend result: {result}")
    assert_true(len(connector.calls) == 1, f"C1 must not add a normalize/verify sidecar call: {connector.calls}")
    args = connector.calls[0]["args"]
    assert_true(
        args[:3] == [
            "add-friend-entry-click-plan-windows",
            "--phone",
            "13800000051",
        ],
        f"add_friend must enter the production C1 action without a second window policy: {args}",
    )
    assert_true("normalize-window" not in args and "--window-policy" not in args, f"C1 reintroduced a window gate: {args}")
    assert_true("--verify-message" in args and "我是车金二手车张伟" in args, f"verify_message should pass through: {args}")
    assert_true("--remark-name" in args and "客户-CJ8K2P-6889" in args, f"remark_name should pass through: {args}")
    assert_true("--remark-code" in args and "CJ8K2P" in args, f"remark_code should pass through: {args}")
    assert_true("--remark" not in args and "--greeting" not in args and "--sales-name" not in args, f"removed add_friend flags must not pass through: {args}")
    assert_true(result.get("wxauto4_reserve_status", {}).get("state") == "wxauto4_reserve_skipped_for_add_friend", f"wxauto reserve should be skipped for add_friend: {result}")


def test_add_friend_rpa_env_does_not_create_a_second_window_policy() -> None:
    previous_recovery = os.environ.get("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO")
    try:
        os.environ.pop("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO", None)
        env = add_friend_rpa_env()
        assert_true(env.get("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO") == "0", f"add_friend must not auto-recover blank render by default: {env}")
        assert_true(
            "WECHAT_WIN32_OCR_WINDOW_NORMALIZE" not in env,
            f"connector must inherit the Sidecar normalization policy instead of redefining it: {env}",
        )
        assert_true(
            "WECHAT_WIN32_OCR_WINDOW_FIXED_ORIGIN" not in env,
            f"connector must not inject its own origin policy: {env}",
        )
        assert_true(env.get("WECHAT_WIN32_OCR_PASSIVE_PROBE") == "0", f"add_friend still needs an explicit foreground action env: {env}")
    finally:
        if previous_recovery is None:
            os.environ.pop("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO", None)
        else:
            os.environ["WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO"] = previous_recovery


def test_add_friend_entry_click_script_keeps_render_recovery_opt_in() -> None:
    script_path = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "scripts" / "run_wechat_add_friend_entry_click_plan_windows.ps1"
    script = script_path.read_text(encoding="utf-8")
    assert_true("[switch]$AllowRenderRecovery" in script, "entry-click script should make render recovery an explicit operator choice")
    assert_true('WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO = $(if ($AllowRenderRecovery) { "1" } else { "0" })' in script, "entry-click script should default render recovery to off")
    assert_true("[switch]$NormalizeWindow" not in script, "mandatory normalization must not be operator-disableable")
    assert_true("WECHAT_WIN32_OCR_WINDOW_NORMALIZE" not in script, "the retired normalization switch must not return")
    for removed in ["run_wechat_add_friend_live.ps1", "run_wechat_add_friend_plan.ps1", "run_wechat_add_friend_entry_plan.ps1"]:
        assert_true(not (script_path.parent / removed).exists(), f"removed add_friend script should not exist: {removed}")


def test_add_friend_menu_click_handles_stale_dialog_hwnd() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    target = {
        "name": "add_friend_menu_entry",
        "source": "ocr_popup_menu_item",
        "x": 320,
        "y": 150,
        "click_bounds": [280, 120, 380, 180],
        "click_screen_bounds": [280, 120, 380, 180],
    }
    layout_regions = {
        "left_nav_bounds": [0, 0, 120, 860],
        "sidebar_bounds": [120, 0, 390, 860],
        "sidebar_header_bounds": [120, 0, 390, 150],
        "session_list_bounds": [120, 150, 390, 860],
        "chat_header_bounds": [390, 0, 980, 120],
        "message_viewport_bounds": [390, 120, 980, 700],
        "toolbar_bounds": [390, 790, 980, 860],
        "input_bounds": [390, 700, 980, 790],
    }
    originals = {
        "add_friend_paced_pause": sidecar_mod.add_friend_paced_pause,
        "human_screen_hover": sidecar_mod.human_screen_hover,
        "human_screen_click_in_bounds": sidecar_mod.human_screen_click_in_bounds,
        "wait_for_add_friend_dialog_window": sidecar_mod.wait_for_add_friend_dialog_window,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "capture_wechat_window_visible_screen": sidecar_mod.capture_wechat_window_visible_screen,
        "draw_add_friend_screen_annotation": sidecar_mod.draw_add_friend_screen_annotation,
        "get_window_client_geometry": sidecar_mod.get_window_client_geometry,
        "window_dpi_scale": sidecar_mod.window_dpi_scale,
        "activate_window": sidecar_mod.activate_window,
        "ensure_left_button_released": sidecar_mod.ensure_left_button_released,
        "win32gui": sidecar_mod.win32gui,
        "layout_store": sidecar_mod._LAYOUT_SNAPSHOT_STORE,
        "latest_layout": dict(sidecar_mod._LATEST_LAYOUT_SNAPSHOT_BY_HWND),
    }
    try:
        sidecar_mod.win32gui = type(
            "ForegroundWin32Gui",
            (),
            {
                "GetForegroundWindow": staticmethod(lambda: 1001),
                "GetAncestor": staticmethod(lambda candidate, _flag: candidate),
            },
        )()
        snapshot = sidecar_mod.win32_ocr_layout.build_layout_snapshot(
            hwnd=1001,
            frame_id="compat-menu-frame",
            capture_mode=sidecar_mod.win32_ocr_layout.CAPTURE_MODE_WINDOW_VISIBLE_SCREEN,
            image_size=(980, 860),
            capture_screen_origin=[0, 0],
            window_rect=geometry,
            client_rect=[0, 0, 962, 820],
            client_screen_origin=[9, 32],
            dpi_scale=1.0,
            regions=layout_regions,
            anchors=[],
            confidence=0.95,
            executable=True,
        )
        sidecar_mod._LAYOUT_SNAPSHOT_STORE = sidecar_mod.win32_ocr_layout.LayoutSnapshotStore()
        sidecar_mod._LAYOUT_SNAPSHOT_STORE.put(snapshot)
        sidecar_mod._LATEST_LAYOUT_SNAPSHOT_BY_HWND.clear()
        sidecar_mod._LATEST_LAYOUT_SNAPSHOT_BY_HWND[1001] = snapshot["layout_snapshot_id"]
        target["layout_snapshot_id"] = snapshot["layout_snapshot_id"]
        sidecar_mod.add_friend_paced_pause = lambda *_args, **_kwargs: 0.0
        sidecar_mod.human_screen_hover = lambda *_args, **_kwargs: {"ok": True}
        sidecar_mod.human_screen_click_in_bounds = lambda *_args, **_kwargs: {"ok": True}
        sidecar_mod.activate_window = lambda *_args, **_kwargs: None
        sidecar_mod.ensure_left_button_released = lambda *_args, **_kwargs: None
        sidecar_mod.wait_for_add_friend_dialog_window = lambda **_kwargs: {"ok": True, "hwnd": 2002}
        sidecar_mod.get_window_geometry = lambda hwnd: (_ for _ in ()).throw(RuntimeError("invalid hwnd")) if int(hwnd) == 2002 else dict(geometry)
        sidecar_mod.get_window_client_geometry = lambda _hwnd: {"left": 0, "top": 0, "right": 962, "bottom": 820, "width": 962, "height": 820, "screen_left": 9, "screen_top": 32}
        sidecar_mod.window_dpi_scale = lambda _hwnd: 1.0
        sidecar_mod.capture_wechat_window_visible_screen = lambda hwnd, **_kwargs: (screenshot, f"capture_{hwnd}.png")
        sidecar_mod.draw_add_friend_screen_annotation = lambda *_args, **_kwargs: "annotated.png"
        with tempfile.TemporaryDirectory() as artifact_dir:
            result = sidecar_mod.click_add_friend_menu_entry_and_capture(1001, Path(artifact_dir), menu_targets=[target])
        assert_true(result.get("clicked") is False, f"stale dialog hwnd should not be treated as clicked: {result}")
        assert_true(result.get("menu_clicked") is True, f"menu click itself should be preserved: {result}")
        assert_true(result.get("reason") == "add_friend_dialog_window_handle_invalid_after_menu_click", f"unexpected stale hwnd reason: {result}")
        assert_true(result.get("next_hwnd") == 0, f"stale next hwnd should be cleared: {result}")
        assert_true(result.get("readiness", {}).get("dialog_handle_invalid") is True, f"readiness should record stale hwnd: {result}")
    finally:
        for name, value in originals.items():
            if name in {"layout_store", "latest_layout"}:
                continue
            setattr(sidecar_mod, name, value)
        sidecar_mod._LAYOUT_SNAPSHOT_STORE = originals["layout_store"]
        sidecar_mod._LATEST_LAYOUT_SNAPSHOT_BY_HWND.clear()
        sidecar_mod._LATEST_LAYOUT_SNAPSHOT_BY_HWND.update(originals["latest_layout"])


def test_add_friend_uses_serialized_human_pacing() -> None:
    sidecar = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr_sidecar.py"
    add_friend_windows = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr" / "add_friend_windows.py"
    source = sidecar.read_text(encoding="utf-8")
    implementation_source = source + "\n" + add_friend_windows.read_text(encoding="utf-8")
    assert_true(callable(add_friend_human_pause), "add_friend human pacing helper should be importable")
    assert_true(callable(clear_add_friend_sidebar_search_box), "add_friend slow clear helper should be importable")
    assert_true("clear_add_friend_sidebar_search_box(" in implementation_source and "target_hint=query" in implementation_source, "add_friend should use slow serialized search clearing")
    assert_true("clear_sidebar_search_box_without_select_all(hwnd, search_x, search_y, target_hint=query)" not in implementation_source, "add_friend must not use fast shared search clearing")
    assert_true(
        'add_friend_wait_before_ocr("after_search_input_before_ocr")' in implementation_source
        or "add_friend_wait_before_ocr('after_search_input_before_ocr')" in implementation_source,
        "add_friend must pause between keyboard input and OCR",
    )
    assert_true(
        'add_friend_human_pause(650, 1450, reason="before_mouse_click")' in implementation_source
        or "add_friend_human_pause(650, 1450, reason='before_mouse_click')" in implementation_source,
        "add_friend must pause before mouse click",
    )
    assert_true(
        'add_friend_human_pause(900, 1900, reason="after_mouse_click")' in implementation_source
        or "add_friend_human_pause(900, 1900, reason='after_mouse_click')" in implementation_source,
        "add_friend must pause after mouse click",
    )
    flow_source = (PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "add_friend_flow.py").read_text(encoding="utf-8")
    assert_true("max_attempts = 1" in flow_source, "add_friend plus entry should use exactly one click attempt")
    assert_true("WECHAT_WIN32_OCR_PLUS_ENTRY_CLICK_MAX_ATTEMPTS" not in flow_source, "add_friend plus entry attempts must not be expanded by env overrides")
    assert_true('add_friend_surface_readiness(before_shot' in flow_source, "add_friend must preflight full-window readiness before clicking")


def test_add_friend_query_input_uses_digit_key_presses_by_default() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_pause = sidecar_mod.add_friend_human_pause
    pressed: list[int] = []
    try:
        sidecar_mod.add_friend_human_pause = lambda *_args, **_kwargs: 0.0
        result = type_add_friend_phone_query_like_human(
            1001,
            "138 0000 0003",
            key_press_func=lambda key: pressed.append(int(key)),
            window_guard_func=lambda: {"ok": True},
        )
        assert_true(result.get("ok") is True, f"phone query input should pass: {result}")
        assert_true(result.get("method") == "add_friend_digit_keys", f"phone query must use digit key method: {result}")
        assert_true(pressed == [ord(char) for char in "13800000051"], f"unexpected digit keys: {pressed}")
        assert_true(add_friend_virtual_key_for_digit("8") == ord("8"), "digit key mapping should use visible digit VK")
    finally:
        sidecar_mod.add_friend_human_pause = original_pause


def test_add_friend_query_blocks_non_numeric_sendinput_without_opt_in() -> None:
    previous = os.environ.get("WECHAT_WIN32_OCR_ADD_FRIEND_ALLOW_SENDINPUT_QUERY")
    try:
        os.environ.pop("WECHAT_WIN32_OCR_ADD_FRIEND_ALLOW_SENDINPUT_QUERY", None)
        result = type_add_friend_search_query(1001, "wxid_demo")
        assert_true(result.get("ok") is False, f"non-numeric query should not default to SendInput: {result}")
        assert_true(result.get("reason") == "non_numeric_query_requires_explicit_sendinput_opt_in", f"unexpected reason: {result}")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_ADD_FRIEND_ALLOW_SENDINPUT_QUERY", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ADD_FRIEND_ALLOW_SENDINPUT_QUERY"] = previous


def test_add_friend_optional_field_fill_disabled_by_default() -> None:
    previous = os.environ.get("WECHAT_WIN32_OCR_ADD_FRIEND_FILL_OPTIONAL_FIELDS")
    try:
        os.environ.pop("WECHAT_WIN32_OCR_ADD_FRIEND_FILL_OPTIONAL_FIELDS", None)
        assert_true(add_friend_optional_field_fill_enabled() is False, "optional text fill should be disabled by default")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_ADD_FRIEND_FILL_OPTIONAL_FIELDS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ADD_FRIEND_FILL_OPTIONAL_FIELDS"] = previous


def test_message_probe_tokens_prefer_semantic_body_after_live_marker() -> None:
    text = "【常规验收20260531_0401_post_aipool_twosession-R1】你好，我预算12万左右，想买省心家用二手车，主要上下班和周末带娃，先看哪类？"
    tokens = message_probe_tokens(text)
    assert_true("预算12万左右" in tokens, f"semantic budget token should be preferred: {tokens}")
    assert_true(any("省心家用" in token or "心家用二手车" in token for token in tokens), f"semantic product token should be preferred: {tokens}")
    assert_true(
        not any("常规验收" in token for token in tokens[:3]),
        f"bracketed live marker should be fallback, not primary: {tokens}",
    )


def test_parse_messages_from_ocr() -> None:
    items = [
        {"text": "新数据测试(2)", "confidence": 0.99, "left": 350, "right": 450, "top": 55, "bottom": 80, "center_x": 400, "center_y": 68},
        {"text": "星期三03:02", "confidence": 0.99, "left": 516, "right": 609, "top": 594, "bottom": 614, "center_x": 562, "center_y": 604},
        {"text": "高频漏采实盘测试 订测试耗材1", "confidence": 0.98, "left": 441, "right": 640, "top": 652, "bottom": 672, "center_x": 540, "center_y": 662},
        {"text": "1个 1元", "confidence": 0.98, "left": 439, "right": 520, "top": 674, "bottom": 698, "center_x": 480, "center_y": 686},
    ]
    messages = parse_messages_from_ocr(items, (641, 919), target="新数据测试")
    assert_true(len(messages) == 1, f"unexpected message count: {messages}")
    assert_true("订测试耗材1" in messages[0]["content"], f"message content not merged: {messages}")
    assert_true(messages[0]["sender"] == "self", f"right-side message should be self: {messages}")


def _v0957_text_row(
    text: str,
    *,
    left: int,
    right: int,
    top: int,
    bottom: int,
    **extra: object,
) -> dict[str, object]:
    return {
        "text": text,
        "confidence": float(extra.pop("confidence", 0.99)),
        "left": left,
        "right": right,
        "top": top,
        "bottom": bottom,
        "center_x": (left + right) / 2.0,
        "center_y": (top + bottom) / 2.0,
        **extra,
    }


def _v0957_avatar_alignment(role: str = "", *, bounds: list[int] | None = None) -> dict[str, object]:
    customer = {"present": False, "foreground_bounds": []}
    self_side = {"present": False, "foreground_bounds": []}
    if role in {"customer", "self"}:
        evidence = {
            "present": True,
            "foreground_bounds": list(bounds or ([400, 770, 430, 800] if role == "customer" else [900, 770, 930, 800])),
        }
        if role == "customer":
            customer = evidence
        else:
            self_side = evidence
    return {
        "role": role,
        "source": "wechat_avatar_row_structure_v2" if role else "",
        "customer": customer,
        "self": self_side,
        "ambiguous": False,
    }


def _v0957_parse_private_rows(
    rows: list[dict[str, object]],
    *,
    avatars_by_top: dict[int, dict[str, object]],
    target: str = "CJC19A9A",
) -> list[dict[str, object]]:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    screenshot = Image.new("RGB", (980, 1080), "white")
    layout_snapshot = _compat_layout_snapshot(screenshot.size)

    def avatar_for_row(
        _screenshot: object,
        bounds: list[float],
        _image_size: tuple[int, int],
        **_kwargs: object,
    ) -> dict[str, object]:
        return dict(avatars_by_top.get(int(bounds[1]), _v0957_avatar_alignment()))

    with patch.object(sidecar_mod, "message_row_avatar_role_details", side_effect=avatar_for_row):
        return parse_messages_from_ocr(
            rows,
            screenshot.size,
            target=target,
            screenshot=screenshot,
            layout_snapshot=layout_snapshot,
        )


def test_v0957_private_multiline_customer_uses_one_avatar_anchored_bubble() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    rows = [
        _v0957_text_row(
            "你不用帮我找你库里有的，我是要你给我根据市场的",
            left=431,
            right=833,
            top=778,
            bottom=798,
            confidence=0.998,
        ),
        _v0957_text_row(
            "公开信息，找几款合适的型号推给我，不要反复问重",
            left=429,
            right=834,
            top=802,
            bottom=822,
            confidence=0.997,
        ),
        _v0957_text_row("复的问题", left=427, right=504, top=824, bottom=848, confidence=1.0),
    ]
    original_classifier = sidecar_mod.classify_message_side_details
    weak_geometry_conflicts: list[str] = []

    def weak_geometry_can_disagree(item: dict[str, object], **kwargs: object) -> dict[str, object]:
        if str(item.get("text") or "").startswith("公开信息"):
            weak_geometry_conflicts.append(str(item.get("text") or ""))
            return {
                "side": "self",
                "confidence": 0.55,
                "algorithm": "wechat_win32_bubble_role_v2",
                "evidence": ["forced_weak_self_for_v0957_regression"],
            }
        return original_classifier(item, **kwargs)

    with patch.object(sidecar_mod, "classify_message_side_details", side_effect=weak_geometry_can_disagree):
        messages = _v0957_parse_private_rows(
            rows,
            avatars_by_top={778: _v0957_avatar_alignment("customer", bounds=[397, 775, 427, 805])},
        )

    expected = "\n".join(str(row["text"]) for row in rows)
    assert_true(len(messages) == 1, f"three OCR rows must become one private message: {messages}")
    assert_true(messages[0]["sender_role"] == "customer", f"the explicit customer avatar must lock the bubble role: {messages}")
    assert_true(messages[0]["content"] == expected, f"normalized content must retain every OCR line: {messages}")
    assert_true(messages[0]["content_raw_ocr"] == expected, f"raw OCR must remain complete and unedited: {messages}")
    assert_true(
        len(weak_geometry_conflicts) == 1,
        f"the incident must exercise a continuation row whose weak geometry says self: {weak_geometry_conflicts}",
    )
    assert_true(
        "private_multiline_bubble_role_locked" in set(messages[0].get("sender_role_evidence") or []),
        f"the same-frame avatar lock must be auditable: {messages}",
    )
    assert_true(
        "private_multiline_weak_geometry_disagrees=self" in set(messages[0].get("sender_role_evidence") or []),
        f"the contradictory weak geometry must remain diagnostic evidence: {messages}",
    )


def test_v0957_private_multiline_self_and_single_line_roles_remain_stable() -> None:
    self_rows = [
        _v0957_text_row("这是销售回复的第一行", left=595, right=868, top=420, bottom=440),
        _v0957_text_row("这是同一气泡的第二行", left=610, right=866, top=444, bottom=464),
    ]
    self_messages = _v0957_parse_private_rows(
        self_rows,
        avatars_by_top={420: _v0957_avatar_alignment("self", bounds=[890, 416, 924, 450])},
    )
    assert_true(len(self_messages) == 1, f"anchored multiline self text must remain one message: {self_messages}")
    assert_true(self_messages[0]["sender_role"] == "self", f"self avatar must lock the whole bubble: {self_messages}")

    single_rows = [
        _v0957_text_row("单行客户文字", left=431, right=610, top=500, bottom=522),
        _v0957_text_row("单行销售文字", left=690, right=868, top=570, bottom=592),
    ]
    single_messages = _v0957_parse_private_rows(
        single_rows,
        avatars_by_top={
            500: _v0957_avatar_alignment("customer", bounds=[397, 496, 427, 526]),
            570: _v0957_avatar_alignment("self", bounds=[890, 566, 924, 596]),
        },
    )
    assert_true([item["sender_role"] for item in single_messages] == ["customer", "self"], f"single-line roles changed: {single_messages}")

    mixed_text_rows = [
        _v0957_text_row("家用 SUV，English words 也要保留", left=431, right=790, top=640, bottom=662),
        _v0957_text_row("第二行：10 万以内。", left=430, right=690, top=666, bottom=688),
    ]
    mixed_text_messages = _v0957_parse_private_rows(
        mixed_text_rows,
        avatars_by_top={640: _v0957_avatar_alignment("customer", bounds=[397, 636, 427, 666])},
    )
    expected_mixed_text = "\n".join(str(item["text"]) for item in mixed_text_rows)
    assert_true(
        len(mixed_text_messages) == 1
        and mixed_text_messages[0]["content_raw_ocr"] == expected_mixed_text,
        f"Chinese punctuation and English spaces must survive multiline grouping: {mixed_text_messages}",
    )


def test_v0957_repeated_same_avatar_crop_merges_but_distinct_avatars_do_not() -> None:
    rows = [
        _v0957_text_row("同一头像被两个裁剪重复看到一", left=431, right=760, top=300, bottom=320),
        _v0957_text_row("同一头像被两个裁剪重复看到二", left=430, right=760, top=324, bottom=344),
    ]
    same_avatar = _v0957_parse_private_rows(
        rows,
        avatars_by_top={
            300: _v0957_avatar_alignment("customer", bounds=[397, 296, 427, 326]),
            324: _v0957_avatar_alignment("customer", bounds=[397, 297, 427, 327]),
        },
    )
    assert_true(len(same_avatar) == 1, f"overlapping detections of one avatar component must not split a bubble: {same_avatar}")

    distinct_avatar = _v0957_parse_private_rows(
        rows,
        avatars_by_top={
            300: _v0957_avatar_alignment("customer", bounds=[397, 296, 427, 326]),
            324: _v0957_avatar_alignment("customer", bounds=[397, 330, 427, 360]),
        },
    )
    assert_true(len(distinct_avatar) == 2, f"two explicit same-role avatar components must remain two messages: {distinct_avatar}")


def test_v0957_private_multiline_rejects_missing_conflicting_and_out_of_bounds_evidence() -> None:
    adjacent = [
        _v0957_text_row("没有头像的第一行", left=431, right=700, top=300, bottom=320),
        _v0957_text_row("没有头像的第二行", left=430, right=700, top=324, bottom=344),
    ]
    assert_true(
        _v0957_parse_private_rows(adjacent, avatars_by_top={}) == [],
        "avatar-free adjacent text must not become a formal private customer/self message",
    )

    conflicting = [
        _v0957_text_row("客户一条", left=431, right=650, top=400, bottom=420),
        _v0957_text_row("销售一条", left=650, right=868, top=424, bottom=444),
    ]
    conflict_messages = _v0957_parse_private_rows(
        conflicting,
        avatars_by_top={
            400: _v0957_avatar_alignment("customer", bounds=[397, 396, 427, 426]),
            424: _v0957_avatar_alignment("self", bounds=[890, 420, 924, 450]),
        },
    )
    assert_true([item["sender_role"] for item in conflict_messages] == ["customer", "self"], f"opposite roles must not merge: {conflict_messages}")

    for label, second in (
        ("gap", _v0957_text_row("超出行距", left=431, right=700, top=335, bottom=355)),
        ("edge", _v0957_text_row("超出边缘差", left=464, right=700, top=324, bottom=344)),
    ):
        messages = _v0957_parse_private_rows(
            [adjacent[0], second],
            avatars_by_top={300: _v0957_avatar_alignment("customer", bounds=[397, 296, 427, 326])},
        )
        assert_true(len(messages) == 1, f"{label} boundary violation must not merge into the anchored message: {messages}")
        assert_true(str(second["text"]) not in messages[0]["content"], f"{label} boundary violation leaked into content: {messages}")


def test_v0957_private_text_group_does_not_absorb_media_or_cards() -> None:
    first = _v0957_text_row("普通文字气泡", left=431, right=650, top=300, bottom=320)
    forbidden_rows = [
        _v0957_text_row('3"', left=431, right=485, top=324, bottom=344, row_kind="voice", message_type="voice"),
        _v0957_text_row("图片候选", left=431, right=600, top=324, bottom=344, row_kind="image", message_type="image", image_candidate=True),
        _v0957_text_row("系统提示", left=431, right=600, top=324, bottom=344, row_kind="system", message_type="system", is_system_message=True),
        _v0957_text_row("文件卡片", left=431, right=600, top=324, bottom=344, row_kind="file", message_type="file", is_file_card=True),
        _v0957_text_row("【引用：旧消息】", left=431, right=650, top=324, bottom=344, row_kind="quote", message_type="quote", is_quote_card=True),
    ]
    for forbidden in forbidden_rows:
        messages = _v0957_parse_private_rows(
            [first, forbidden],
            avatars_by_top={300: _v0957_avatar_alignment("customer", bounds=[397, 296, 427, 326])},
        )
        assert_true(messages and messages[0]["content"] == first["text"], f"non-text row was absorbed into private text: {forbidden} -> {messages}")


def test_v0957_group_chat_never_calls_private_multiline_rule() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    rows = [
        _v0957_text_row("群聊第一行", left=431, right=650, top=300, bottom=320),
        _v0957_text_row("群聊第二行", left=430, right=650, top=324, bottom=344),
    ]
    with patch.object(
        sidecar_mod,
        "message_line_continues_anchored_text_bubble",
        side_effect=AssertionError("private multiline grouping must not run for group chats"),
    ):
        messages = _v0957_parse_private_rows(
            rows,
            avatars_by_top={300: _v0957_avatar_alignment("customer", bounds=[397, 296, 427, 326])},
            target="车金测试群",
        )
    assert_true(
        not any("private_multiline_bubble_role_locked" in set(item.get("sender_role_evidence") or []) for item in messages),
        f"private-chat grouping evidence leaked into a group chat: {messages}",
    )


def test_v0957_mutation_disabling_avatar_continuation_reproduces_incident() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    rows = [
        _v0957_text_row("长文第一行", left=431, right=700, top=300, bottom=320),
        _v0957_text_row("长文第二行", left=430, right=700, top=324, bottom=344),
    ]
    avatars = {300: _v0957_avatar_alignment("customer", bounds=[397, 296, 427, 326])}
    production = _v0957_parse_private_rows(rows, avatars_by_top=avatars)
    with patch.object(sidecar_mod, "message_line_continues_anchored_text_bubble", return_value=False):
        mutated = _v0957_parse_private_rows(rows, avatars_by_top=avatars)
    assert_true(len(production) == 1 and "长文第二行" in production[0]["content"], f"production fix did not preserve the full bubble: {production}")
    assert_true(not mutated or "长文第二行" not in mutated[0]["content"], f"mutation did not reproduce the missing-line incident: {mutated}")


def test_parse_messages_strips_voice_duration_prefix_after_transcription() -> None:
    items = [
        {"text": '5"', "confidence": 0.66, "left": 440, "right": 489, "top": 547, "bottom": 573, "center_x": 464.5, "center_y": 560},
        {
            "text": "我想买一辆便宜的、好用的、省油的，代步用，上班",
            "confidence": 0.99,
            "left": 437,
            "right": 846,
            "top": 599,
            "bottom": 622,
            "center_x": 641.5,
            "center_y": 610.5,
        },
        {"text": "用。", "confidence": 0.90, "left": 435, "right": 469, "top": 620, "bottom": 649, "center_x": 452, "center_y": 634.5},
    ]
    messages = parse_messages_from_ocr(items, (980, 860), target="销售丁")
    assert_true(len(messages) == 1, f"transcribed voice should remain one message: {messages}")
    assert_true(messages[0]["type"] == "voice", f"transcribed voice must be typed as voice, not text: {messages}")
    assert_true(messages[0]["sender"] == "customer", f"private peer voice transcript should be customer-owned: {messages}")
    assert_true(messages[0]["sender_role"] == "customer", f"private peer voice transcript role should be customer: {messages}")
    assert_true(
        messages[0]["content"] == "我想买一辆便宜的、好用的、省油的，代步用，上班\n用。",
        f"voice duration prefix should be removed from content: {messages}",
    )
    assert_true(messages[0].get("voice_duration") == 5, f"transcribed voice duration should be retained: {messages}")
    assert_true("5\"" in messages[0]["content_raw_ocr"], f"raw OCR should retain the duration for audit: {messages}")
    assert_true("voice_duration_prefix_removed" in messages[0]["quality_flags"], f"cleanup should be auditable: {messages}")

    light_mode_items = [
        {"text": ')3"', "confidence": 0.58, "left": 440, "right": 489, "top": 432, "bottom": 458, "center_x": 464.5, "center_y": 445.0},
        {
            "text": "有没有10万以内的电车或者混动车？",
            "confidence": 0.99,
            "left": 440,
            "right": 714,
            "top": 486,
            "bottom": 506,
            "center_x": 577,
            "center_y": 496,
        },
    ]
    light_messages = parse_messages_from_ocr(light_mode_items, (980, 860), target="销售丁")
    assert_true(len(light_messages) == 1, f"light-mode malformed duration should stay with transcript: {light_messages}")
    assert_true(light_messages[0]["type"] == "voice", f"light-mode transcribed voice must be typed as voice: {light_messages}")
    assert_true(
        light_messages[0]["content"] == "有没有10万以内的电车或者混动车？",
        f"malformed duration prefix should be removed: {light_messages}",
    )
    assert_true(light_messages[0].get("voice_duration") == 3, f"light-mode voice duration should be retained: {light_messages}")
    assert_true(light_messages[0]["sender"] == "customer", f"voice transcript should remain customer-owned: {light_messages}")
    assert_true("voice_duration_prefix_removed" in light_messages[0]["quality_flags"], f"cleanup should be auditable: {light_messages}")


def test_parse_messages_skips_file_card_footer_noise() -> None:
    footer_only = [
        {"text": "微信电脑版", "confidence": 0.99, "left": 434, "right": 541, "top": 96, "bottom": 118, "center_x": 487.5, "center_y": 107},
    ]
    assert_true(
        parse_messages_from_ocr(footer_only, (980, 860), target="销售丁") == [],
        "standalone WeChat file-card footer must not become customer text",
    )

    file_card = [
        {"text": "gamil账号.txt", "confidence": 0.99, "left": 437, "right": 560, "top": 210, "bottom": 235, "center_x": 498.5, "center_y": 222.5},
        {"text": "7.5K", "confidence": 0.98, "left": 438, "right": 484, "top": 258, "bottom": 280, "center_x": 461, "center_y": 269},
        {"text": "微信电脑版", "confidence": 0.99, "left": 437, "right": 542, "top": 305, "bottom": 328, "center_x": 489.5, "center_y": 316.5},
    ]
    assert_true(
        parse_messages_from_ocr(file_card, (980, 860), target="销售丁") == [],
        "file-card filename/size/footer group must not enter Brain context",
    )


def test_parse_messages_marks_unconverted_voice_as_voice_placeholder() -> None:
    unread_items = [
        {"text": '3"', "confidence": 0.72, "left": 440, "right": 489, "top": 616, "bottom": 641, "center_x": 464.5, "center_y": 628.5},
        {"text": "转文字", "confidence": 0.92, "left": 441, "right": 505, "top": 656, "bottom": 682, "center_x": 473.0, "center_y": 669.0},
    ]
    unread_messages = parse_messages_from_ocr(unread_items, (980, 860), target="xucong")
    assert_true(len(unread_messages) == 1, f"unread voice bubble should be one placeholder message: {unread_messages}")
    assert_true(unread_messages[0]["type"] == "voice", f"unread voice must be typed as voice, not text: {unread_messages}")
    assert_true(unread_messages[0].get("voice_duration") == 3, f"unread voice duration should be captured for evidence: {unread_messages}")
    assert_true("untranscribed_voice_placeholder" in unread_messages[0]["quality_flags"], f"unread voice placeholder should be auditable: {unread_messages}")
    assert_true("转文字" not in unread_messages[0]["content"], f"convert button must not become content: {unread_messages}")

    read_items = [
        {"text": '7"', "confidence": 0.76, "left": 440, "right": 489, "top": 616, "bottom": 641, "center_x": 464.5, "center_y": 628.5},
    ]
    read_messages = parse_messages_from_ocr(read_items, (980, 860), target="xucong")
    assert_true(len(read_messages) == 1, f"read voice bubble without convert button should be one placeholder: {read_messages}")
    assert_true(read_messages[0]["type"] == "voice", f"read voice must be typed as voice, not text: {read_messages}")
    assert_true(read_messages[0].get("voice_duration") == 7, f"read voice duration should be captured for evidence: {read_messages}")
    assert_true("untranscribed_voice_placeholder" in read_messages[0]["quality_flags"], f"read voice placeholder should be auditable: {read_messages}")


def test_parse_messages_labels_private_left_side_as_customer() -> None:
    item = {
        "text": "private-left-text",
        "confidence": 0.99,
        "left": 485,
        "right": 620,
        "top": 234,
        "bottom": 277,
        "center_x": 552.5,
        "center_y": 255.5,
    }
    messages = parse_messages_from_ocr([item], (980, 860), target="xucong")
    assert_true(messages, f"private peer message should be captured: {messages}")
    assert_true(messages[0]["sender"] == "customer", f"private peer message should be customer-owned: {messages}")
    assert_true(messages[0]["sender_role"] == "customer", f"private peer role should be customer: {messages}")


def test_parse_messages_keeps_group_left_side_unknown() -> None:
    item = {
        "text": "group-left-text",
        "confidence": 0.99,
        "left": 485,
        "right": 620,
        "top": 234,
        "bottom": 277,
        "center_x": 552.5,
        "center_y": 255.5,
    }
    messages = parse_messages_from_ocr([item], (980, 860), target="sales chatroom")
    assert_true(messages, f"group peer message should be captured: {messages}")
    assert_true(messages[0]["sender"] == "unknown", f"group peer message must not be private-customer-owned: {messages}")
    assert_true(messages[0]["sender_role"] == "unknown", f"group peer role should remain unknown without speaker metadata: {messages}")


def test_parse_messages_keeps_low_visible_bubble_lines() -> None:
    items = [
        {"text": "长订单第一行", "confidence": 0.98, "left": 440, "right": 610, "top": 712, "bottom": 736, "center_x": 525, "center_y": 724},
        {"text": "末尾价格 324元", "confidence": 0.98, "left": 440, "right": 610, "top": 782, "bottom": 806, "center_x": 525, "center_y": 794},
        {"text": "发送", "confidence": 0.99, "left": 560, "right": 610, "top": 850, "bottom": 876, "center_x": 585, "center_y": 863},
    ]
    messages = parse_messages_from_ocr(items, (641, 919), target="新数据测试")
    content = "\n".join(item["content"] for item in messages)
    assert_true("末尾价格 324元" in content, f"low visible bubble line should be retained: {messages}")
    assert_true("发送" not in content, f"send button noise should still be filtered: {messages}")


def test_parse_messages_excludes_left_input_draft_residue() -> None:
    items = [
        {"text": "客户刚才问的车还能看吗", "confidence": 0.98, "left": 410, "right": 650, "top": 610, "bottom": 635, "center_x": 525, "center_y": 622},
        {"text": "[二会话快测]金融这块不能先口头定死，", "confidence": 0.98, "left": 394, "right": 770, "top": 690, "bottom": 718, "center_x": 582, "center_y": 704},
    ]
    messages = parse_messages_from_ocr(items, (980, 860), target="新数据测试")
    content = "\n".join(item["content"] for item in messages)
    assert_true("客户刚才问的车还能看吗" in content, f"normal chat bubble should be retained: {messages}")
    assert_true("二会话快测" not in content, f"input draft residue must not become chat content: {messages}")


def test_parse_messages_classifies_wide_right_bubbles_as_self() -> None:
    items = [
        {"text": "从9万以内、自动挡、倒车影像配置优先、日常家", "confidence": 0.99, "left": 469, "right": 857, "top": 173, "bottom": 196, "center_x": 663, "center_y": 184.5},
        {"text": "用代步这个条件看，可以先排在前面。", "confidence": 0.99, "left": 469, "right": 760, "top": 198, "bottom": 221, "center_x": 614.5, "center_y": 209.5},
        {"text": "顺序排清楚。", "confidence": 0.99, "left": 474, "right": 575, "top": 223, "bottom": 246, "center_x": 524.5, "center_y": 234.5},
    ]
    messages = parse_messages_from_ocr(items, (980, 860), target="文件传输助手")
    assert_true(len(messages) == 1, f"wide right bubble lines should stay merged: {messages}")
    assert_true(messages[0]["sender"] == "self", f"wide right bubble should be self: {messages}")
    assert_true(
        _dynamic_message_side(items[0], (980, 860)) == "self",
        "left-edge cue should classify long self bubbles even when center is near threshold",
    )


def test_parse_messages_classifies_light_and_dark_left_bubbles_as_non_self() -> None:
    light_peer = {
        "text": "light-peer-short",
        "confidence": 0.99,
        "left": 485,
        "right": 548,
        "top": 234,
        "bottom": 277,
        "center_x": 516.5,
        "center_y": 255.5,
    }
    assert_true(
        _dynamic_message_side(light_peer, (980, 860)) != "self",
        "light left-side peer text must not become self only because its left crosses the old threshold",
    )
    light_messages = parse_messages_from_ocr([light_peer], (980, 860), target="CJWIN01")
    assert_true(light_messages, f"light peer bubble should be captured: {light_messages}")
    assert_true(light_messages[0]["sender"] != "self", f"light peer bubble should not be self: {light_messages}")
    assert_true(
        "legacy_left_hint_downgraded_without_right_structure" in set(light_messages[0].get("sender_role_evidence") or []),
        f"light peer evidence should record the downgraded legacy left hint: {light_messages}",
    )

    dark_peer_items = [
        {
            "text": "dark-peer-line-1",
            "confidence": 0.99,
            "left": 455,
            "right": 550,
            "top": 566,
            "bottom": 590,
            "center_x": 502.5,
            "center_y": 578,
        },
        {
            "text": "dark-peer-line-2",
            "confidence": 0.99,
            "left": 455,
            "right": 688,
            "top": 591,
            "bottom": 618,
            "center_x": 571.5,
            "center_y": 604.5,
        },
    ]
    assert_true(
        _dynamic_message_side(dark_peer_items[0], (964, 852)) != "self",
        "dark left-side peer text must not become self only because its left crosses the old threshold",
    )
    dark_messages = parse_messages_from_ocr(dark_peer_items, (964, 852), target="dark-mode-peer")
    assert_true(len(dark_messages) == 1, f"dark peer lines should merge as one message: {dark_messages}")
    assert_true(dark_messages[0]["sender"] != "self", f"dark peer bubble should not be self: {dark_messages}")
    assert_true("dark-peer-line-1" in dark_messages[0]["content"], f"dark peer content should be retained: {dark_messages}")
    assert_true("dark-peer-line-2" in dark_messages[0]["content"], f"dark peer content should be retained: {dark_messages}")


def test_parse_messages_classifies_light_and_dark_right_bubbles_as_self() -> None:
    light_self = {
        "text": "light-self-message",
        "confidence": 0.99,
        "left": 716,
        "right": 870,
        "top": 164,
        "bottom": 208,
        "center_x": 793,
        "center_y": 186,
    }
    assert_true(_dynamic_message_side(light_self, (980, 860)) == "self", "light right-side self bubble should stay self")
    light_messages = parse_messages_from_ocr([light_self], (980, 860), target="CJWIN01")
    assert_true(light_messages and light_messages[0]["sender"] == "self", f"light self bubble should be self: {light_messages}")
    assert_true(
        "right_self_lane_reached" in set(light_messages[0].get("sender_role_evidence") or []),
        f"light self evidence should include right lane reach: {light_messages}",
    )

    dark_self = {
        "text": "https://example.invalid/zh",
        "confidence": 0.99,
        "left": 608,
        "right": 868,
        "top": 443,
        "bottom": 489,
        "center_x": 738,
        "center_y": 466,
    }
    assert_true(_dynamic_message_side(dark_self, (964, 852)) == "self", "dark right-side self bubble should stay self")
    dark_messages = parse_messages_from_ocr([dark_self], (964, 852), target="dark-mode-peer")
    assert_true(dark_messages and dark_messages[0]["sender"] == "self", f"dark self bubble should be self: {dark_messages}")
    assert_true(
        dark_messages[0].get("sender_role_algorithm") == "wechat_win32_bubble_role_v2",
        f"sender-role algorithm version should be recorded: {dark_messages}",
    )


def test_parse_messages_does_not_let_role_v2_leak_input_or_cross_bubble_state() -> None:
    draft_like = {
        "text": "draft-like-wide-text",
        "confidence": 0.99,
        "left": 394,
        "right": 770,
        "top": 690,
        "bottom": 718,
        "center_x": 582,
        "center_y": 704,
    }
    assert_true(
        _dynamic_message_side(draft_like, (980, 860)) != "self",
        "wide input draft text must not be self without right-side text start alignment",
    )
    draft_messages = parse_messages_from_ocr([draft_like], (980, 860), target="draft-guard")
    assert_true(not draft_messages, f"input draft residue should be excluded from message capture: {draft_messages}")

    items = [
        {
            "text": "self-first-line",
            "confidence": 0.99,
            "left": 716,
            "right": 870,
            "top": 164,
            "bottom": 208,
            "center_x": 793,
            "center_y": 186,
        },
        {
            "text": "peer-after-gap",
            "confidence": 0.99,
            "left": 485,
            "right": 548,
            "top": 234,
            "bottom": 277,
            "center_x": 516.5,
            "center_y": 255.5,
        },
    ]
    messages = parse_messages_from_ocr(items, (980, 860), target="cross-bubble-guard")
    assert_true(len(messages) == 2, f"separate bubbles should not merge across a visible gap: {messages}")
    assert_true(messages[0]["sender"] == "self", f"first right-side bubble should be self: {messages}")
    assert_true(messages[1]["sender"] != "self", f"second left/peer bubble must not inherit self: {messages}")


def test_parse_messages_outputs_message_envelope_fields() -> None:
    items = [
        {"text": "销售丁", "confidence": 0.99, "left": 390, "right": 443, "top": 210, "bottom": 232, "center_x": 416, "center_y": 221},
        {"text": "[引用 张老师：旧订单 试剂盒 9盒 1元]", "confidence": 0.96, "left": 390, "right": 688, "top": 236, "bottom": 258, "center_x": 539, "center_y": 247},
        {"text": "枪头 2盒 30元", "confidence": 0.98, "left": 390, "right": 558, "top": 262, "bottom": 286, "center_x": 474, "center_y": 274},
    ]
    messages = parse_messages_from_ocr(items, (980, 860), target="实验订货群")
    assert_true(len(messages) == 1, f"speaker/quote/current bubble should remain one cleaned message: {messages}")
    message = messages[0]
    assert_true(message.get("content") == "枪头 2盒 30元", f"content should be body-only: {message}")
    assert_true(message.get("content_body") == "枪头 2盒 30元", f"content_body should be body-only: {message}")
    assert_true(message.get("speaker_name") == "销售丁", f"speaker should be metadata: {message}")
    assert_true(message.get("quoted_fragments"), f"quote fragment should be retained: {message}")
    assert_true("quote_contamination" in set(message.get("quality_flags") or []), f"quote risk should be flagged: {message}")
    assert_true(str(message.get("captured_at") or "").count(":") >= 2, f"captured_at should include seconds: {message}")
    assert_true(isinstance(message.get("message_envelope"), dict), f"message envelope should be attached: {message}")
    assert_true(str(message.get("canonical_input_id") or "").startswith("canonical_"), f"canonical input id should be attached: {message}")
    assert_true(str(message.get("canonical_visual_id") or "").startswith("canonical_visual_"), f"canonical visual id should be attached: {message}")
    assert_true(str(message.get("frame_visual_id") or "").startswith("frame_visual_"), f"frame visual id should be attached: {message}")
    envelope = message.get("message_envelope") or {}
    assert_true(envelope.get("schema_version") == 2, f"message envelope should use schema v2: {envelope}")
    assert_true(str(envelope.get("observation_id") or "").startswith("observation_"), f"observation id should be attached: {envelope}")
    assert_true(bool(envelope.get("source_message_key")), f"source message key should be attached: {envelope}")
    assert_true(
        envelope.get("canonical_input_id") == message.get("canonical_input_id"),
        f"record and envelope canonical input ids should match: {message}",
    )
    assert_true(
        envelope.get("frame_visual_id") == message.get("frame_visual_id"),
        f"record and envelope frame visual ids should match: {message}",
    )


def test_c2_observations_are_standalone_without_business_contract_file() -> None:
    observations = build_message_observations_v3(
        [
            {
                "id": "message-1",
                "sender_role": "contact",
                "type": "text",
                "content": "hello",
                "frame_visual_id": "frame_visual_test",
                "canonical_visual_id": "canonical_visual_forbidden",
                "canonical_input_id": "canonical_input_forbidden",
                "source_message_key": "legacy-frame-derived-key",
                "avatar_alignment": {"role": "customer"},
                "sender_role_evidence": [],
                "quality_flags": [],
            }
        ]
    )
    assert_true(len(observations) == 1, f"unexpected observation count: {observations}")
    observation = observations[0]
    assert_true(observation.get("schema_version") == 3, f"unexpected observation schema: {observation}")
    assert_true(observation.get("sender_role") == "customer", f"contact should normalize to customer: {observation}")
    assert_true(observation.get("row_kind") == "text_bubble", f"text should map to text bubble: {observation}")
    source = observation.get("source_message") or {}
    assert_true(source.get("frame_visual_id") == "frame_visual_test", f"frame-local diagnostic id should be transported: {source}")
    assert_true("canonical_visual_id" not in source, f"legacy visual id must not enter formal C2 transport: {source}")
    assert_true("canonical_input_id" not in source, f"legacy input id must not enter formal C2 transport: {source}")
    assert_true("source_message_key" not in source, f"OmniAuto must not assign Worker's durable source key: {source}")


def test_messages_frame_reuses_screenshot_and_falls_back_to_same_frame_title_roi() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    image = Image.new("RGB", (965, 852), (247, 247, 247))
    items = [make_ocr_item("发送", 870, 790, 930, 820)]
    title_items = [make_ocr_item("DEMO1234 Contact", 430, 48, 650, 78)]
    snapshot = {
        "screenshot": image,
        "screenshot_path": "messages.png",
        "ocr_items": items,
        "messages": [],
        "visible_untranscribed_voice": {"detected": False},
    }
    _register_compat_image_layout(sidecar_mod, image, hwnd=101)
    with patch.object(sidecar_mod, "capture_message_history_snapshots", return_value=[snapshot]), patch.object(
        sidecar_mod,
        "get_window_geometry",
        return_value={"width": 965, "height": 852, "left": 0, "top": 0, "right": 965, "bottom": 852},
    ), patch.object(sidecar_mod, "run_ocr_on_screen_region", return_value=title_items) as title_roi_ocr, patch.object(
        sidecar_mod,
        "capture_wechat",
    ) as capture:
        payload = sidecar_mod.messages_payload(
            101,
            {},
            target="DEMO1234 Contact",
            history_load_times=0,
            confirm_target="DEMO1234",
        )

    assert_true(payload.get("ok") is True, f"messages frame should pass target confirmation: {payload}")
    guard = payload.get("target_confirmation") or {}
    timing = guard.get("timing") or {}
    assert_true(guard.get("ok") is True, f"title ROI should confirm the target: {guard}")
    assert_true(timing.get("validate_active_send_target_frame_reused") is True, f"frame should be reused: {timing}")
    assert_true(timing.get("validate_active_send_target_supplied_frame_title_roi_match") is True, f"title ROI should match: {timing}")
    assert_true(title_roi_ocr.call_count == 1, "title ROI OCR should run exactly once")
    assert_true(title_roi_ocr.call_args.args[0] is image, "title ROI OCR should reuse the messages image")
    assert_true(capture.call_count == 0, "target confirmation must not capture a second image")


def test_send_fact_roi_message_miss_falls_back_on_same_frame() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    image = Image.new("RGB", (980, 860), "white")
    _register_compat_image_layout(sidecar_mod, image, hwnd=101)
    geometry = {
        "left": 0,
        "top": 0,
        "right": 980,
        "bottom": 860,
        "width": 980,
        "height": 860,
    }
    message = {
        "id": "customer-1",
        "type": "text",
        "message_type": "text",
        "sender": "customer",
        "sender_role": "customer",
        "content": "想看十万左右的车",
        "bubble_rect": [410, 200, 650, 240],
        "avatar_alignment": {"role": "customer", "confirmed": True},
    }
    layout_evidence = {
        "ok": True,
        "message_viewport_bounds": [382, 86, 980, 679],
    }
    expected_guard = sidecar_mod.build_send_context_guard(
        sidecar_mod.build_message_observations_v3([message]),
        screenshot=image,
        layout_evidence=layout_evidence,
    )
    calls = {"full_images": []}

    def parse_messages(items, *_args, **_kwargs):
        return [message] if items and items[0].get("source") == "full" else []

    def full_ocr(frame, *_args, **_kwargs):
        calls["full_images"].append(frame)
        return [{"source": "full"}]

    with patch.object(
        sidecar_mod,
        "run_ocr_for_chat_fact_frame",
        return_value=(
            [{"source": "roi"}],
            {
                "source": "chat_fact_roi",
                "regions": [
                    "chat_header_bounds",
                    "message_viewport_bounds",
                    "input_bounds",
                ],
                "ocr_call_count": 3,
            },
        ),
    ), patch.object(sidecar_mod, "run_ocr_traced", side_effect=full_ocr), patch.object(
        sidecar_mod,
        "validate_active_send_target",
        return_value={
            "ok": True,
            "reason": "target_confirmed",
            "confirmation_confidence": "active_title_strict",
            "geometry": geometry,
        },
    ), patch.object(sidecar_mod, "active_send_guard_is_strong", return_value=True), patch.object(
        sidecar_mod,
        "get_window_geometry",
        return_value=geometry,
    ), patch.object(
        sidecar_mod,
        "parse_current_chat_frame_messages",
        side_effect=parse_messages,
    ), patch.object(
        sidecar_mod,
        "basic_chat_layout_evidence",
        return_value=layout_evidence,
    ), patch.object(
        sidecar_mod,
        "input_text_region_state",
        return_value={"has_visible_text": False},
    ):
        snapshot = sidecar_mod.build_send_fact_snapshot_from_frame(
            101,
            target="CJ50F3F6",
            text="AI回复",
            exact=False,
            artifact_dir=None,
            label="compat_same_frame_fallback",
            screenshot=image,
            screenshot_path="same-frame.png",
            expected_context_guard=expected_guard,
        )

    assert_true(snapshot.get("message_count") == 1, f"full OCR should recover the missing row: {snapshot}")
    assert_true(calls["full_images"] == [image], f"fallback must reuse the exact same image: {calls}")
    plan = snapshot.get("ocr_plan") or {}
    assert_true(plan.get("source") == "full_fallback", f"fallback source missing: {plan}")
    assert_true(
        plan.get("fallback_reason") == "message_context_evidence_insufficient",
        f"message evidence reason missing: {plan}",
    )


def test_input_text_detection_bounds_excludes_toolbar_from_click_surface() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    image = Image.new("RGB", (980, 860), "white")
    snapshot = _register_compat_image_layout(sidecar_mod, image, hwnd=101)
    click_bounds = sidecar_mod.win32_ocr_layout.required_region(
        snapshot,
        "input_bounds",
    )
    text_bounds = sidecar_mod.win32_ocr_layout.input_text_detection_bounds(
        snapshot
    )

    assert_true(text_bounds[0] > click_bounds[0], f"left inset missing: {(click_bounds, text_bounds)}")
    assert_true(text_bounds[2] < click_bounds[2], f"right inset missing: {(click_bounds, text_bounds)}")
    assert_true(text_bounds[3] < click_bounds[3], f"toolbar exclusion missing: {(click_bounds, text_bounds)}")
    assert_true(click_bounds == snapshot["input_bounds"], "text detection must not shrink the click surface")


def test_reused_frame_skips_title_roi_when_full_ocr_already_matches() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    image = Image.new("RGB", (965, 852), (247, 247, 247))
    full_items = [
        make_ocr_item("DEMO1234 Contact", 430, 48, 650, 78),
        make_ocr_item("发送", 870, 790, 930, 820),
    ]
    _register_compat_image_layout(sidecar_mod, image, hwnd=101)
    with patch.object(
        sidecar_mod,
        "get_window_geometry",
        return_value={"width": 965, "height": 852, "left": 0, "top": 0, "right": 965, "bottom": 852},
    ), patch.object(sidecar_mod, "run_ocr_on_screen_region") as title_roi_ocr, patch.object(
        sidecar_mod,
        "capture_wechat",
    ) as capture:
        guard = sidecar_mod.validate_active_send_target(
            101,
            "DEMO1234",
            exact=False,
            screenshot=image,
            ocr_items=full_items,
            screenshot_path="messages.png",
        )

    timing = guard.get("timing") or {}
    assert_true(guard.get("ok") is True, f"full OCR should confirm the target: {guard}")
    assert_true(timing.get("validate_active_send_target_frame_reused") is True, f"frame should be reused: {timing}")
    assert_true("validate_active_send_target_supplied_frame_title_roi_match" not in timing, f"extra title OCR should be skipped: {timing}")
    assert_true(title_roi_ocr.call_count == 0, "title ROI OCR should not run on the normal path")
    assert_true(capture.call_count == 0, "normal target confirmation must not capture a second image")


def test_reused_frame_title_roi_still_blocks_wrong_target() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    image = Image.new("RGB", (965, 852), (247, 247, 247))
    full_items = [make_ocr_item("发送", 870, 790, 930, 820)]
    wrong_title_items = [make_ocr_item("Another Contact", 430, 48, 560, 78)]
    _register_compat_image_layout(sidecar_mod, image, hwnd=101)
    with patch.object(
        sidecar_mod,
        "get_window_geometry",
        return_value={"width": 965, "height": 852, "left": 0, "top": 0, "right": 965, "bottom": 852},
    ), patch.object(sidecar_mod, "run_ocr_on_screen_region", return_value=wrong_title_items) as title_roi_ocr, patch.object(
        sidecar_mod,
        "capture_wechat",
    ) as capture:
        guard = sidecar_mod.validate_active_send_target(
            101,
            "DEMO1234",
            exact=False,
            screenshot=image,
            ocr_items=full_items,
            screenshot_path="messages.png",
        )

    timing = guard.get("timing") or {}
    assert_true(guard.get("ok") is False, f"wrong title must be blocked: {guard}")
    assert_true(guard.get("reason") == "target_title_not_confirmed", f"unexpected guard reason: {guard}")
    assert_true(timing.get("validate_active_send_target_supplied_frame_title_roi_match") is False, f"wrong title ROI should not match: {timing}")
    assert_true(title_roi_ocr.call_count == 1, "missing full-frame title should trigger one ROI OCR")
    assert_true(capture.call_count == 0, "wrong-title confirmation must not capture a second image")


def test_voice_prepare_frame_blocks_action_when_target_is_wrong() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    image = Image.new("RGB", (965, 852), (247, 247, 247))
    _register_compat_image_layout(sidecar_mod, image, hwnd=101)
    guard = {"ok": False, "online": True, "reason": "target_title_not_confirmed"}
    with patch.object(sidecar_mod, "capture_wechat", return_value=(image, "voice_before.png")) as capture, patch.object(
        sidecar_mod,
        "run_ocr",
        return_value=[],
    ), patch.object(
        sidecar_mod,
        "get_window_geometry",
        return_value={"width": 965, "height": 852, "left": 0, "top": 0, "right": 965, "bottom": 852},
    ), patch.object(
        sidecar_mod,
        "validate_active_send_target",
        return_value=guard,
    ) as validate:
        payload = sidecar_mod.prepare_voice_action_payload(
            101,
            {},
            target="DEMO1234 Contact",
            confirm_target="DEMO1234",
        )

    assert_true(payload.get("ok") is False, f"wrong voice target must be blocked: {payload}")
    assert_true(payload.get("error_code") == "TARGET_NOT_CONFIRMED_FOR_VOICE_TRANSCRIBE", f"unexpected error: {payload}")
    assert_true(capture.call_count == 1, "voice flow should capture exactly one before frame")
    assert_true(validate.call_args.kwargs.get("screenshot") is image, "voice guard should reuse the before frame")
    assert_true(payload.get("ui_action_performed") is False, "prepare rejection must remain zero-action")


def test_history_snapshot_merge_orders_and_dedupes() -> None:
    latest = {
        "messages": [
            {"id": "b03-new", "sender": "self", "content": "[GAP-B03] 连续补充\n第3点"},
            {"id": "b04", "sender": "self", "content": "[GAP-B04] 连续补充\n第4点"},
        ]
    }
    older = {
        "messages": [
            {"id": "b01", "sender": "self", "content": "[GAP-B01] 连续补充\n第1点"},
            {"id": "b02", "sender": "self", "content": "[GAP-B02] 连续补充\n第2点"},
            {"id": "b03-old", "sender": "self", "content": "[GAP-B03]连续补充\n第3点"},
        ]
    }
    merged = merge_message_history_snapshots([latest, older])
    contents = [item["content"] for item in merged]
    assert_true(contents == ["[GAP-B01] 连续补充\n第1点", "[GAP-B02] 连续补充\n第2点", "[GAP-B03]连续补充\n第3点", "[GAP-B04] 连续补充\n第4点"], f"unexpected merged order: {merged}")


def test_history_snapshot_merge_preserves_repeated_short_messages() -> None:
    latest = {
        "messages": [
            {"id": "probe-old-visible", "sender": "unknown", "content": "在？"},
            {"id": "probe-new-visible", "sender": "unknown", "content": "在？"},
        ]
    }
    older = {
        "messages": [
            {"id": "probe-old-history", "sender": "unknown", "content": "在？"},
        ]
    }
    merged = merge_message_history_snapshots([latest, older])
    ids = [item["id"] for item in merged]
    contents = [item["content"] for item in merged]
    assert_true(ids == ["probe-old-history", "probe-new-visible"], f"short repeated probes should preserve the latest distinct occurrence: {merged}")
    assert_true(contents == ["在？", "在？"], f"short repeated probes should keep both visible occurrences: {merged}")


def test_anchor_match_supports_content_and_reply_keys() -> None:
    customer_message = {"id": "ocr-different", "sender": "customer", "type": "text", "content": "上一轮\n已经处理"}
    key = sidecar_message_content_key(customer_message)
    assert_true(key.endswith("上一轮已经处理"), f"content key should normalize OCR line breaks: {key!r}")
    assert_true(
        message_anchor_match_type(
            customer_message,
            anchor_ids=set(),
            anchor_content_keys={key},
            reply_content_keys=set(),
        )
        == "message_content_key",
        "customer content key should locate an anchor",
    )
    reply_message = {"id": "reply-1", "sender": "self", "type": "text", "content": "这台可以先重点看，车况和预算都更贴近。"}
    reply_key = normalize_anchor_reply_key("这台可以先重点看车况和预算都更贴近")
    assert_true(
        message_anchor_match_type(
            reply_message,
            anchor_ids=set(),
            anchor_content_keys=set(),
            reply_content_keys={reply_key},
        )
        == "reply_content_key",
        "self reply content key should locate a reply boundary",
    )


def test_message_noise_filters_relative_timestamps() -> None:
    assert_true(is_message_noise("昨天23:57"), "relative timestamp should be filtered")
    assert_true(is_message_noise("今天 08:01"), "relative timestamp with space should be filtered")


def test_connector_helpers() -> None:
    args = compat_args(["sessions", "--fresh"])
    assert_true(args == ["sessions"], f"--fresh should be omitted for compat sidecar: {args}")
    previous = os.environ.get("WECHAT_WIN32_OCR_ARTIFACT_DIR")
    try:
        os.environ["WECHAT_WIN32_OCR_ARTIFACT_DIR"] = "runtime/wechat_debug_artifacts"
        with_artifact = compat_args(["send", "--target", "文件传输助手", "--text", "你好"])
        assert_true(
            with_artifact[-2:] == ["--artifact-dir", "runtime/wechat_debug_artifacts"],
            f"compat args should append artifact dir when configured: {with_artifact}",
        )
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_ARTIFACT_DIR", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ARTIFACT_DIR"] = previous
    payload = parse_json_object("library log\n{\"ok\": true, \"nested\": {\"a\": 1}}")
    assert_true(payload == {"ok": True, "nested": {"a": 1}}, f"failed to parse logged JSON: {payload}")
    skip_guard = compat_args(
        ["send", "--target", "文件传输助手", "--text", "你好", "--skip-send-rate-guard"]
    )
    assert_true(
        "--skip-send-rate-guard" in skip_guard,
        f"compat args should preserve loopback guard flag: {skip_guard}",
    )


def test_send_geometry_guard() -> None:
    unsafe = {"width": 650, "height": 1100}
    safe = {"width": 801, "height": 1149}
    assert_true(validate_send_geometry(unsafe)["ok"] is False, "small WeChat window should be blocked")
    validation = validate_send_geometry(safe)
    assert_true(validation["ok"] is True, f"safe geometry should pass validation: {validation}")
    assert_true("input_point" not in validation and "send_point" not in validation, f"geometry guard must not plan fixed clicks: {validation}")


def test_send_and_input_regions_come_from_current_layout_snapshot() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    first = _compat_layout_snapshot((980, 860))
    second = _compat_layout_snapshot((1470, 1032))
    first_input = sidecar_mod.win32_ocr_layout.required_region(first, "input_bounds")
    second_input = sidecar_mod.win32_ocr_layout.required_region(second, "input_bounds")
    assert_true(first_input != second_input, f"input region must follow current frame geometry: {(first_input, second_input)}")
    for current, bounds in ((first, first_input), (second, second_input)):
        sidebar = sidecar_mod.win32_ocr_layout.required_region(current, "sidebar_bounds")
        assert_true(bounds[0] >= sidebar[2], f"dynamic input region overlaps sidebar: {(bounds, sidebar)}")
        assert_true(bounds[2] <= current["image_width"] and bounds[3] <= current["image_height"], f"dynamic input region exceeds frame: {bounds}")


def test_client_click_surface_jitter_has_enough_entropy() -> None:
    previous = {
        "WECHAT_WIN32_OCR_CLICK_SURFACE_INPUT_JITTER_X": os.environ.get("WECHAT_WIN32_OCR_CLICK_SURFACE_INPUT_JITTER_X"),
        "WECHAT_WIN32_OCR_CLICK_SURFACE_INPUT_JITTER_Y": os.environ.get("WECHAT_WIN32_OCR_CLICK_SURFACE_INPUT_JITTER_Y"),
    }
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_geometry = sidecar_mod.get_window_geometry
    try:
        for key in previous:
            os.environ.pop(key, None)
        sidecar_mod.get_window_geometry = lambda _hwnd: {"width": 980, "height": 860}
        surface_points = [jitter_client_click_surface_point(1001, 637, 715) for _ in range(80)]
        finals = [tuple(item[:2]) for item in surface_points]
        roles = {str(item[2].get("role") or "") for item in surface_points}
        assert_true(
            roles == {"bounded_target"},
            f"jitter must not infer a privileged click role from legacy pixel coordinates: {roles}",
        )
        assert_true(len(set(finals)) >= 18, f"surface jitter should protect fixed caller points: {len(set(finals))}")
        assert_true(all(item[2].get("original") == [637, 715] for item in surface_points), "surface jitter should keep original point in metadata")
    finally:
        sidecar_mod.get_window_geometry = original_geometry
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_voice_transcribe_target_prefers_visible_convert_button() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": "转文字",
            "left": 578.0,
            "top": 314.0,
            "right": 626.0,
            "bottom": 342.0,
            "center_x": 602.0,
            "center_y": 328.0,
            "confidence": 0.91,
        },
        {
            "text": "转文字",
            "left": 578.0,
            "top": 614.0,
            "right": 626.0,
            "bottom": 642.0,
            "center_x": 602.0,
            "center_y": 628.0,
            "confidence": 0.91,
        }
    ]
    target = find_voice_transcribe_target(items, image_size)
    assert_true(target is not None, "visible voice-to-text button should be detected")
    assert_true(target.get("source") == "ocr_transcribe_button", f"target should come from OCR button: {target}")
    assert_true((target.get("item") or {}).get("center_y") == 628.0, f"visible buttons must be processed bottom-to-top: {target}")
    points = voice_transcribe_click_candidate_points(target)
    assert_true(len(points) >= 10, f"voice transcribe button should expose a 10-point pool: {points}")
    bounds = target.get("click_bounds") or []
    assert_true(all(bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3] for x, y in points), f"points must stay in bounds: {target}")


def test_voice_transcribe_target_processes_unconverted_voice_bottom_up() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": '2"',
            "left": 442.0,
            "top": 456.0,
            "right": 487.0,
            "bottom": 482.0,
            "center_x": 464.5,
            "center_y": 469.0,
            "confidence": 0.76,
        },
        {
            "text": "你好，你在吗？",
            "left": 436.0,
            "top": 507.0,
            "right": 558.0,
            "bottom": 534.0,
            "center_x": 497.0,
            "center_y": 520.0,
            "confidence": 0.99,
        },
        {
            "text": '4"',
            "left": 442.0,
            "top": 573.0,
            "right": 487.0,
            "bottom": 594.0,
            "center_x": 464.5,
            "center_y": 583.5,
            "confidence": 0.74,
        },
        {
            "text": '9"',
            "left": 442.0,
            "top": 653.0,
            "right": 487.0,
            "bottom": 674.0,
            "center_x": 464.5,
            "center_y": 663.5,
            "confidence": 0.74,
        },
    ]
    assert_true(voice_duration_text_like('4"'), "quoted duration should be recognized")
    assert_true(voice_duration_text_like("02"), "OCR duration without quote should be tolerated")
    assert_true(voice_duration_text_like('2" (c'), "duration with voice-icon OCR noise should be recognized")
    assert_true(not voice_duration_text_like("我想买车"), "normal transcript should not look like a duration")
    assert_true(
        find_voice_transcribe_target(items, image_size, allow_inferred=False) is None,
        "duration-only OCR must not be treated as a visible voice-to-text menu item",
    )
    anchor = find_voice_duration_context_anchor_target(items, image_size)
    assert_true(anchor is not None, "bottommost unconverted voice duration should provide a context-menu anchor")
    assert_true(anchor.get("source") == "voice_duration_context_menu_anchor", f"target should be a right-click anchor: {anchor}")
    assert_true((anchor.get("item") or {}).get("text") == '9"', f"converted 2s voice must be skipped, then process bottom-to-top: {anchor}")
    anchor_points = voice_transcribe_click_candidate_points(anchor)
    assert_true(len(set(anchor_points)) >= 10, f"context-menu anchor should expose distinct candidate points: {anchor_points}")


def test_voice_transcribe_context_anchor_can_skip_already_transcribed_anchor() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": '4"',
            "left": 442.0,
            "top": 453.0,
            "right": 487.0,
            "bottom": 474.0,
            "center_x": 464.5,
            "center_y": 463.5,
            "confidence": 0.74,
        },
        {
            "text": '9"',
            "left": 442.0,
            "top": 573.0,
            "right": 487.0,
            "bottom": 594.0,
            "center_x": 464.5,
            "center_y": 583.5,
            "confidence": 0.74,
        },
    ]
    first = find_voice_duration_context_anchor_target(items, image_size)
    assert_true(first is not None, f"first anchor should exist: {first}")
    assert_true((first.get("item") or {}).get("text") == '9"', f"first pass should choose the bottom voice: {first}")
    skipped = {str(first.get("anchor_key") or "")}
    second = find_voice_duration_context_anchor_target(items, image_size, excluded_anchor_keys=skipped)
    assert_true(second is not None, f"second anchor should exist after skipping first: {second}")
    assert_true((second.get("item") or {}).get("text") == '4"', f"already-transcribed bottom anchor should be skipped: {second}")


def test_voice_transcribe_mixed_candidates_keep_bottom_up_order() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": '4"',
            "left": 442.0,
            "top": 453.0,
            "right": 487.0,
            "bottom": 474.0,
            "center_x": 464.5,
            "center_y": 463.5,
            "confidence": 0.74,
        },
        {
            "text": "转文字",
            "left": 578.0,
            "top": 614.0,
            "right": 626.0,
            "bottom": 642.0,
            "center_x": 602.0,
            "center_y": 628.0,
            "confidence": 0.91,
        },
    ]
    visible = find_voice_transcribe_target(items, image_size, allow_inferred=False)
    anchor = find_voice_duration_context_anchor_target(items, image_size)
    assert_true(visible is not None and anchor is not None, f"mixed visible/context candidates should both exist: {visible}, {anchor}")
    assert_true(
        voice_target_center_y(visible) > voice_target_center_y(anchor),
        f"main loop should prefer the lower visible button before the upper context anchor: {visible}, {anchor}",
    )


def test_voice_transcribe_self_voice_uses_context_menu_anchor() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": '2"',
            "left": 790.0,
            "top": 500.0,
            "right": 834.0,
            "bottom": 526.0,
            "center_x": 812.0,
            "center_y": 513.0,
            "confidence": 0.82,
        }
    ]
    assert_true(find_voice_transcribe_target(items, image_size, allow_inferred=False) is None, "duration text is not a visible convert button")
    target = find_voice_duration_context_anchor_target(items, image_size)
    assert_true(target is not None, "right-side self voice duration should provide a context-menu anchor")
    bounds = target.get("click_bounds") or []
    assert_true(bounds[0] <= items[0]["left"] <= bounds[2], f"self voice anchor should cover the voice bubble: {target}")
    assert_true(bounds[0] > 385, f"self voice inferred button should stay inside chat surface: {target}")
    assert_true(bounds[2] <= 880, f"self voice anchor must not include the avatar area: {target}")
    points = voice_transcribe_click_candidate_points(target)
    assert_true(points and max(x for x, _y in points) <= 880, f"self voice jitter pool must stay off avatar: {points}")


def test_voice_transcribe_target_covers_left_and_right_voice_states() -> None:
    image_size = (980, 860)
    scenarios = [
        {
            "name": "left_unread_with_convert_button",
            "items": [
                {"text": '2"', "left": 462.0, "top": 428.0, "right": 506.0, "bottom": 454.0, "center_x": 484.0, "center_y": 441.0, "confidence": 0.9},
                {"text": "转文字", "left": 616.0, "top": 426.0, "right": 664.0, "bottom": 454.0, "center_x": 640.0, "center_y": 440.0, "confidence": 0.92},
            ],
            "expect_source": "ocr_transcribe_button",
        },
        {
            "name": "left_read_without_convert_button",
            "items": [
                {"text": '7"', "left": 462.0, "top": 500.0, "right": 506.0, "bottom": 526.0, "center_x": 484.0, "center_y": 513.0, "confidence": 0.9},
            ],
            "expect_context_anchor": True,
        },
        {
            "name": "left_read_already_transcribed",
            "items": [
                {"text": '2"', "left": 462.0, "top": 560.0, "right": 506.0, "bottom": 586.0, "center_x": 484.0, "center_y": 573.0, "confidence": 0.9},
                {"text": "不噜不噜不噜", "left": 464.0, "top": 602.0, "right": 588.0, "bottom": 628.0, "center_x": 526.0, "center_y": 615.0, "confidence": 0.96},
            ],
            "expect_none": True,
        },
        {
            "name": "right_unread_with_convert_button",
            "items": [
                {"text": '2"', "left": 790.0, "top": 428.0, "right": 834.0, "bottom": 454.0, "center_x": 812.0, "center_y": 441.0, "confidence": 0.9},
                {"text": "转文字", "left": 690.0, "top": 426.0, "right": 738.0, "bottom": 454.0, "center_x": 714.0, "center_y": 440.0, "confidence": 0.92},
            ],
            "expect_source": "ocr_transcribe_button",
        },
        {
            "name": "right_read_without_convert_button",
            "items": [
                {"text": '7"', "left": 790.0, "top": 500.0, "right": 834.0, "bottom": 526.0, "center_x": 812.0, "center_y": 513.0, "confidence": 0.9},
            ],
            "expect_context_anchor": True,
        },
        {
            "name": "right_read_already_transcribed",
            "items": [
                {"text": '2"', "left": 790.0, "top": 560.0, "right": 834.0, "bottom": 586.0, "center_x": 812.0, "center_y": 573.0, "confidence": 0.9},
                {"text": "不噜不噜不噜", "left": 684.0, "top": 602.0, "right": 832.0, "bottom": 628.0, "center_x": 758.0, "center_y": 615.0, "confidence": 0.96},
            ],
            "expect_none": True,
        },
    ]
    for scenario in scenarios:
        target = find_voice_transcribe_target(scenario["items"], image_size, allow_inferred=False)
        if scenario.get("expect_none"):
            assert_true(target is None, f"{scenario['name']} should not click already transcribed voice: {target}")
            anchor = find_voice_duration_context_anchor_target(scenario["items"], image_size)
            assert_true(anchor is None, f"{scenario['name']} should not provide a context-menu anchor: {anchor}")
            continue
        if scenario.get("expect_context_anchor"):
            assert_true(target is None, f"{scenario['name']} should not invent a visible button: {target}")
            anchor = find_voice_duration_context_anchor_target(scenario["items"], image_size)
            assert_true(anchor is not None, f"{scenario['name']} should provide a context-menu anchor")
            assert_true(anchor.get("source") == "voice_duration_context_menu_anchor", f"{scenario['name']} anchor source mismatch: {anchor}")
            continue
        assert_true(target is not None, f"{scenario['name']} should find voice transcribe target")
        assert_true(target.get("source") == scenario["expect_source"], f"{scenario['name']} source mismatch: {target}")


def test_voice_transcribe_click_jitter_uses_candidate_pool() -> None:
    image_size = (980, 860)
    target = find_voice_duration_context_anchor_target(
        [
            {
                "text": '4"',
                "left": 442.0,
                "top": 573.0,
                "right": 487.0,
                "bottom": 594.0,
                "center_x": 464.5,
                "center_y": 583.5,
                "confidence": 0.74,
            }
        ],
        image_size,
    )
    assert_true(target is not None, "voice context-menu anchor should be found")
    bounds = target.get("click_bounds") or []
    samples = [jitter_voice_transcribe_click_point(target, {"width": 980, "height": 860})[0:2] for _ in range(80)]
    assert_true(len(set(samples)) >= 24, f"voice transcribe click should not repeat one point: {len(set(samples))}")
    assert_true(all(bounds[0] <= x <= bounds[2] and bounds[1] <= y <= bounds[3] for x, y in samples), f"jitter samples must stay inside button bounds: {samples}")


def test_voice_transcribe_visual_self_voice_bubble_anchor_when_ocr_misses_duration() -> None:
    image_size = (980, 860)
    image = Image.new("RGB", image_size, (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 384, 860), fill=(238, 238, 238))
    draw.rounded_rectangle((772, 528, 880, 572), radius=8, fill=(149, 236, 154))
    draw.rectangle((918, 526, 964, 574), fill=(45, 65, 85))
    draw.rectangle((922, 530, 941, 550), fill=(218, 184, 92))
    draw.rectangle((942, 551, 960, 570), fill=(98, 151, 112))
    anchor = find_visual_self_voice_context_anchor_target(image, image_size)
    assert_true(anchor is not None, f"right-side green voice bubble should provide a context-menu anchor: {anchor}")
    assert_true(anchor.get("source") == "visual_self_voice_bubble_context_menu_anchor", f"visual anchor source mismatch: {anchor}")
    bounds = anchor.get("click_bounds") or []
    detected = anchor.get("item") or {}
    assert_true(detected.get("left") <= 772 and detected.get("right") >= 880, f"visual detection should cover the green voice bubble: {anchor}")
    detected = anchor.get("item") or {}
    assert_true(
        int(detected.get("left") or 0) <= bounds[0] < bounds[2] <= int(detected.get("right") or 0),
        f"safe click bounds should stay inside the currently detected green voice bubble: {anchor}",
    )
    combined = find_voice_context_menu_anchor_target(image, [], image_size)
    assert_true(combined is not None, "combined context anchor finder should fall back to visual self voice bubble")


def test_voice_transcribe_visual_self_anchor_is_not_expanded_to_avatar_edge() -> None:
    image_size = (980, 860)
    image = Image.new("RGB", image_size, (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 384, 860), fill=(238, 238, 238))
    draw.rounded_rectangle((829, 610, 919, 654), radius=8, fill=(149, 236, 154))
    anchor = find_visual_self_voice_context_anchor_target(image, image_size)
    assert_true(anchor is not None, f"right-edge green voice bubble should provide a visual context anchor: {anchor}")
    original_bounds = anchor.get("click_bounds") or []
    click_anchor = voice_duration_context_click_target(anchor, image_size)
    assert_true(click_anchor is not None, f"visual context anchor should remain clickable: {anchor}")
    assert_true(click_anchor.get("source") == "visual_self_voice_bubble_context_menu_anchor", f"visual source should be preserved: {click_anchor}")
    assert_true(click_anchor.get("click_bounds") == original_bounds, f"visual anchor bounds must not be expanded toward avatar/window edge: {click_anchor}")
    points = voice_transcribe_click_candidate_points(click_anchor)
    assert_true(points, f"visual anchor should expose candidate points: {click_anchor}")
    assert_true(max(x for x, _y in points) <= original_bounds[2], f"candidate points must stay inside visual bubble bounds: {points}")


def test_voice_transcribe_visual_self_anchor_skips_green_text_bubble() -> None:
    image_size = (980, 860)
    image = Image.new("RGB", image_size, (245, 245, 245))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 384, 860), fill=(238, 238, 238))
    draw.rounded_rectangle((724, 610, 919, 654), radius=8, fill=(149, 236, 154))
    items = [
        {
            "text": "不需要就是问问",
            "left": 735.0,
            "top": 619.0,
            "right": 866.0,
            "bottom": 649.0,
            "center_x": 800.5,
            "center_y": 634.0,
            "confidence": 0.9992,
        }
    ]
    anchor = find_visual_self_voice_context_anchor_target(image, image_size, items)
    assert_true(anchor is None, f"visual fallback must not right-click an ordinary green text bubble: {anchor}")


def test_voice_transcribe_duration_anchor_accepts_icon_noise() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": '2" (c',
            "left": 812.0,
            "top": 410.0,
            "right": 862.0,
            "bottom": 435.0,
            "center_x": 837.0,
            "center_y": 422.5,
            "confidence": 0.7253,
        },
        {
            "text": "不需要就是问问",
            "left": 735.0,
            "top": 619.0,
            "right": 866.0,
            "bottom": 649.0,
            "center_x": 800.5,
            "center_y": 634.0,
            "confidence": 0.9992,
        },
    ]
    anchor = find_voice_duration_context_anchor_target(items, image_size)
    assert_true(anchor is not None, f"noisy self voice duration should provide a context-menu anchor: {anchor}")
    assert_true((anchor.get("item") or {}).get("text") == '2" (c', f"ordinary text bubble must not win over noisy duration: {anchor}")


def test_voice_transcribe_context_menu_item_does_not_require_chat_surface() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": "语音转文字",
            "left": 310.0,
            "top": 336.0,
            "right": 398.0,
            "bottom": 362.0,
            "center_x": 354.0,
            "center_y": 349.0,
            "confidence": 0.91,
        }
    ]
    target = find_voice_transcribe_menu_item_target(
        items,
        image_size,
        anchor={"item": {"center_y": 330.0}},
    )
    assert_true(target is not None, "context-menu voice-to-text item should be clickable even outside chat surface")
    assert_true(target.get("source") == "ocr_context_menu_transcribe_item", f"context-menu source mismatch: {target}")
    click_bounds = target.get("click_bounds") or []
    assert_true(
        len(click_bounds) == 4 and click_bounds[0] >= 310 and click_bounds[2] <= 398,
        f"context-menu click bounds must stay inside the matched menu item: {target}",
    )


def test_voice_transcribe_context_menu_collapse_marks_already_transcribed() -> None:
    image_size = (980, 860)
    items = [
        {
            "text": "收起文字",
            "left": 846.0,
            "top": 511.0,
            "right": 930.0,
            "bottom": 543.0,
            "center_x": 888.0,
            "center_y": 527.0,
            "confidence": 0.91,
        }
    ]
    transcribe_target = find_voice_transcribe_menu_item_target(
        items,
        image_size,
        anchor={"item": {"center_y": 518.0}},
    )
    collapse_target = find_voice_transcribe_menu_collapse_item_target(
        items,
        image_size,
        anchor={"item": {"center_y": 518.0}},
    )
    assert_true(transcribe_target is None, f"collapse menu must not be clicked as convert action: {transcribe_target}")
    assert_true(collapse_target is not None, f"collapse menu should mark voice as already transcribed: {collapse_target}")
    assert_true(collapse_target.get("source") == "ocr_context_menu_collapse_text_item", f"collapse menu source mismatch: {collapse_target}")


def test_voice_transcribe_visual_button_score_rejects_dark_background_red_dot() -> None:
    image = Image.new("RGB", (120, 48), (30, 30, 31))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((36, 8, 112, 38), radius=12, fill=(51, 51, 52))
    draw.text((52, 15), "TXT", fill=(185, 185, 185))
    visible = voice_transcribe_visual_button_score(image, [32, 6, 116, 42])
    assert_true(visible.get("visible"), f"button-like grey pill should be visible: {visible}")

    blank = Image.new("RGB", (120, 48), (30, 30, 31))
    draw_blank = ImageDraw.Draw(blank)
    draw_blank.ellipse((54, 20, 60, 26), fill=(202, 46, 56))
    hidden = voice_transcribe_visual_button_score(blank, [32, 6, 116, 42])
    assert_true(not hidden.get("visible"), f"red dot on dark chat background must not look like a button: {hidden}")


def test_input_region_visual_delta_confirmation() -> None:
    before = {"has_visible_text": False, "ocr_hits": 0, "dark_ratio": 0.001}
    after = {"has_visible_text": True, "ocr_hits": 0, "dark_ratio": 0.025}
    result = input_region_visual_delta_confirms(before, after, {"ok": True, "method": "sendinput_unicode", "typed_chars": 32})
    assert_true(result["ok"] is True, f"visual delta should confirm fresh typed text: {result}")

    stale_before = {"has_visible_text": True, "ocr_hits": 1, "dark_ratio": 0.02}
    stale = input_region_visual_delta_confirms(stale_before, after, {"ok": True, "method": "sendinput_unicode", "typed_chars": 32})
    assert_true(stale["ok"] is False, f"pre-existing input text must not be blindly sent: {stale}")


def test_input_fast_visual_confirm_keeps_before_ocr_and_skips_after_ocr() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = {
        "WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM": os.environ.get("WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"),
        "WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR": os.environ.get("WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR"),
        "WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS": os.environ.get("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"),
    }
    originals = {
        "activate_window": sidecar_mod.activate_window,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "input_text_region_state": sidecar_mod.input_text_region_state,
        "human_client_click": sidecar_mod.human_client_click,
        "client_click": sidecar_mod.client_click,
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "type_text_with_sendinput_unicode": sidecar_mod.type_text_with_sendinput_unicode,
        "input_region_visual_delta_confirms": sidecar_mod.input_region_visual_delta_confirms,
        "time_sleep": sidecar_mod.time.sleep,
    }
    calls = {"capture": [], "ocr": 0, "region": [], "click": 0}
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    layout_snapshot = _compat_layout_snapshot((980, 860))
    click_bounds = tuple(layout_snapshot["input_bounds"])
    roi_bounds = tuple(
        sidecar_mod.win32_ocr_layout.input_text_detection_bounds(layout_snapshot)
    )
    roi_size = (roi_bounds[2] - roi_bounds[0], roi_bounds[3] - roi_bounds[1])
    assert_true(
        roi_bounds[3] < click_bounds[3],
        f"draft OCR must stop above the bottom toolbar: {(roi_bounds, click_bounds)}",
    )
    try:
        os.environ["WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"] = "1"
        os.environ["WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR"] = "1"
        os.environ["WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"] = "1"
        sidecar_mod.activate_window = lambda *_args, **_kwargs: True
        sidecar_mod.time.sleep = lambda _seconds: None
        sidecar_mod.recover_send_window_guard = lambda *_args, **_kwargs: {"ok": True, "reason": "window_valid"}

        def fake_capture(_hwnd, artifact_dir=None, label="capture"):
            calls["capture"].append(label)
            image = Image.new("RGB", (980, 860), "white")
            _register_compat_image_layout(sidecar_mod, image, hwnd=int(_hwnd))
            return image, f"{label}.png"

        def fake_run_ocr(_screenshot):
            calls["ocr"] += 1
            return []

        def fake_region(_screenshot, ocr_items, *, geometry):
            calls["region"].append(len(ocr_items))
            if len(calls["region"]) == 1:
                return {
                    "has_visible_text": False,
                    "ocr_hits": len(ocr_items),
                    "dark_ratio": 0.001,
                    "reason": "input_region_blank",
                    "bounds": list(roi_bounds),
                    "click_bounds": list(click_bounds),
                }
            return {
                "has_visible_text": True,
                "ocr_hits": len(ocr_items),
                "dark_ratio": 0.025,
                "reason": "ocr_or_dark_pixels",
                "bounds": list(roi_bounds),
                "click_bounds": list(click_bounds),
            }

        def fake_clear(_hwnd, *, points, geometry, before_state, artifact_dir=None, attempt=1):
            assert_true(before_state.get("has_visible_text") is False, f"before OCR state should be checked: {before_state}")
            return {"ok": True, "after": before_state, "reason": "already_blank"}

        sidecar_mod.capture_wechat = fake_capture
        sidecar_mod.run_ocr = fake_run_ocr
        sidecar_mod.input_text_region_state = fake_region
        sidecar_mod.human_client_click = lambda *_args, **_kwargs: calls.__setitem__("click", calls["click"] + 1)
        sidecar_mod.client_click = lambda *_args, **_kwargs: calls.__setitem__("click", calls["click"] + 1)
        sidecar_mod.type_text_with_sendinput_unicode = lambda *_args, **_kwargs: {
            "ok": True,
            "method": "sendinput_unicode",
            "typed_chars": 8,
            "chunks": 1,
        }
        sidecar_mod.input_region_visual_delta_confirms = lambda before, after, input_result: {
            "ok": True,
            "reason": "input_area_visual_delta",
            "before": before,
            "after": after,
            "typed_chars": input_result.get("typed_chars"),
        }
        result = sidecar_mod.paste_text_with_confirmation(
            1001,
            "你好呀",
            points={"input_point": [637, 715], "send_point": [919, 816]},
            geometry=geometry,
            settings={"enabled": True, "method": "sendinput_unicode"},
        )
        assert_true(result.get("ok") is True, f"fast visual input confirmation should pass: {result}")
        assert_true(result.get("confirmed_by") == "input_area_visual_delta_fast", f"should use fast visual confirm: {result}")
        assert_true(calls["ocr"] == 1, f"before-input OCR should remain, after-input OCR should be skipped: {calls}")
        assert_true(calls["click"] == 1, f"single input click expected: {calls}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true(
            "paste_text_with_confirmation_duration_seconds" in timing,
            f"paste timing should expose total confirmation duration: {result}",
        )
        assert_true("before_ocr_duration_seconds" in timing, f"before-input OCR timing should be present: {timing}")
        assert_true("input_operation_duration_seconds" in timing, f"input operation timing should be present: {timing}")
        assert_true("fast_visual_confirm_duration_seconds" in timing, f"fast visual timing should be present: {timing}")
        assert_true("after_ocr_duration_seconds" not in timing, f"fast visual path should skip after OCR timing: {timing}")
        assert_true(
            timing.get("paste_text_with_confirmation_ocr_call_count") == 1,
            f"OCR trace should expose the before-input call: {timing}",
        )
        ocr_calls = timing.get("paste_text_with_confirmation_ocr_calls")
        assert_true(isinstance(ocr_calls, list) and len(ocr_calls) == 1, f"OCR calls should be listed: {timing}")
        assert_true(
            ocr_calls[0].get("purpose") == "input_before_draft_check_roi",
            f"input OCR purpose should be auditable: {ocr_calls}",
        )
        assert_true(ocr_calls[0].get("region") == "roi", f"input OCR should use ROI: {ocr_calls}")
        assert_true(ocr_calls[0].get("width") == roi_size[0] and ocr_calls[0].get("height") == roi_size[1], f"OCR size missing: {ocr_calls}")
    finally:
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for name, value in originals.items():
            if name == "time_sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_input_after_roi_confirmation_uses_input_region_ocr_without_full_ocr() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = {
        "WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR": os.environ.get("WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR"),
        "WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM": os.environ.get("WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"),
        "WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS": os.environ.get("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"),
    }
    originals = {
        "activate_window": sidecar_mod.activate_window,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "human_client_click": sidecar_mod.human_client_click,
        "client_click": sidecar_mod.client_click,
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "type_text_with_sendinput_unicode": sidecar_mod.type_text_with_sendinput_unicode,
        "time_sleep": sidecar_mod.time.sleep,
    }
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    roi_bounds = tuple(
        sidecar_mod.win32_ocr_layout.input_text_detection_bounds(
            _compat_layout_snapshot((980, 860))
        )
    )
    roi_size = (roi_bounds[2] - roi_bounds[0], roi_bounds[3] - roi_bounds[1])
    calls: dict[str, object] = {"ocr_sizes": [], "click": 0}
    try:
        os.environ["WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR"] = "1"
        os.environ["WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"] = "0"
        os.environ["WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"] = "1"
        sidecar_mod.activate_window = lambda *_args, **_kwargs: True
        sidecar_mod.time.sleep = lambda _seconds: None
        sidecar_mod.recover_send_window_guard = lambda *_args, **_kwargs: {"ok": True, "reason": "window_valid"}
        def fake_capture(_hwnd, artifact_dir=None, label="capture"):
            image = Image.new("RGB", (980, 860), "white")
            _register_compat_image_layout(sidecar_mod, image, hwnd=int(_hwnd))
            return image, f"{label}.png"

        sidecar_mod.capture_wechat = fake_capture

        def fake_run_ocr(image):
            sizes = calls["ocr_sizes"]
            assert isinstance(sizes, list)
            sizes.append(tuple(image.size))
            if tuple(image.size) == roi_size:
                return [
                    {
                        "text": "你好呀",
                        "left": 40,
                        "top": 20,
                        "right": 210,
                        "bottom": 48,
                        "center_x": 125,
                        "center_y": 34,
                    }
                ]
            return []

        def fake_clear(_hwnd, *, points, geometry, before_state, artifact_dir=None, attempt=1):
            assert_true(before_state.get("has_visible_text") is False, f"before input should be blank: {before_state}")
            return {"ok": True, "after": before_state, "reason": "already_blank"}

        sidecar_mod.run_ocr = fake_run_ocr
        sidecar_mod.human_client_click = lambda *_args, **_kwargs: calls.__setitem__("click", int(calls["click"]) + 1)
        sidecar_mod.client_click = lambda *_args, **_kwargs: calls.__setitem__("click", int(calls["click"]) + 1)
        sidecar_mod.type_text_with_sendinput_unicode = lambda *_args, **_kwargs: {
            "ok": True,
            "method": "sendinput_unicode",
            "typed_chars": 3,
            "chunks": 1,
        }
        result = sidecar_mod.paste_text_with_confirmation(
            1001,
            "你好呀",
            points={"input_point": [637, 715], "send_point": [919, 816]},
            geometry=geometry,
            settings={"enabled": True, "method": "sendinput_unicode"},
        )
        assert_true(result.get("ok") is True, f"ROI input confirmation should pass: {result}")
        assert_true(result.get("confirmed_by") == "ocr_input_area", f"ROI token should confirm input: {result}")
        assert_true(calls["ocr_sizes"] == [roi_size, roi_size], f"should use before ROI then after ROI only: {calls}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true(timing.get("before_ocr_source") == "roi", f"before input should use ROI source: {timing}")
        assert_true(timing.get("after_ocr_source") == "roi", f"ROI source should be visible: {timing}")
        assert_true(timing.get("after_ocr_roi_bounds") == list(roi_bounds), f"ROI bounds should be visible: {timing}")
        ocr_calls = timing.get("paste_text_with_confirmation_ocr_calls")
        assert_true(isinstance(ocr_calls, list) and len(ocr_calls) == 2, f"OCR trace should include before+ROI: {timing}")
        assert_true(ocr_calls[0].get("purpose") == "input_before_draft_check_roi", f"before OCR should be ROI: {ocr_calls}")
        assert_true(ocr_calls[1].get("purpose") == "input_after_token_confirm_roi", f"after OCR should be ROI: {ocr_calls}")
        assert_true(ocr_calls[1].get("region") == "roi", f"after OCR trace should be marked ROI: {ocr_calls}")
        assert_true(ocr_calls[1].get("width") == roi_size[0] and ocr_calls[1].get("height") == roi_size[1], f"ROI size should be auditable: {ocr_calls}")
    finally:
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for name, value in originals.items():
            if name == "time_sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_input_after_roi_confirmation_falls_back_to_full_ocr_when_token_missing() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = {
        "WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR": os.environ.get("WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR"),
        "WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM": os.environ.get("WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"),
        "WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS": os.environ.get("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"),
    }
    originals = {
        "activate_window": sidecar_mod.activate_window,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "human_client_click": sidecar_mod.human_client_click,
        "client_click": sidecar_mod.client_click,
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "type_text_with_sendinput_unicode": sidecar_mod.type_text_with_sendinput_unicode,
        "time_sleep": sidecar_mod.time.sleep,
    }
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    roi_bounds = tuple(
        sidecar_mod.win32_ocr_layout.input_text_detection_bounds(
            _compat_layout_snapshot((980, 860))
        )
    )
    roi_size = (roi_bounds[2] - roi_bounds[0], roi_bounds[3] - roi_bounds[1])
    calls: dict[str, object] = {"ocr_sizes": [], "full_calls": 0, "click": 0}
    try:
        os.environ["WECHAT_WIN32_OCR_INPUT_CONFIRM_ROI_OCR"] = "1"
        os.environ["WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"] = "0"
        os.environ["WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"] = "1"
        sidecar_mod.activate_window = lambda *_args, **_kwargs: True
        sidecar_mod.time.sleep = lambda _seconds: None
        sidecar_mod.recover_send_window_guard = lambda *_args, **_kwargs: {"ok": True, "reason": "window_valid"}
        def fake_capture(_hwnd, artifact_dir=None, label="capture"):
            image = Image.new("RGB", (980, 860), "white")
            _register_compat_image_layout(sidecar_mod, image, hwnd=int(_hwnd))
            return image, f"{label}.png"

        sidecar_mod.capture_wechat = fake_capture

        def fake_run_ocr(image):
            sizes = calls["ocr_sizes"]
            assert isinstance(sizes, list)
            size = tuple(image.size)
            sizes.append(size)
            if size == (980, 860):
                calls["full_calls"] = int(calls["full_calls"]) + 1
                return [
                    {
                        "text": "你好呀",
                        "left": roi_bounds[0] + 40,
                        "top": roi_bounds[1] + 20,
                        "right": roi_bounds[0] + 210,
                        "bottom": roi_bounds[1] + 48,
                        "center_x": roi_bounds[0] + 125,
                        "center_y": roi_bounds[1] + 34,
                    }
                ]
            return []

        def fake_clear(_hwnd, *, points, geometry, before_state, artifact_dir=None, attempt=1):
            assert_true(before_state.get("has_visible_text") is False, f"before input should be blank: {before_state}")
            return {"ok": True, "after": before_state, "reason": "already_blank"}

        sidecar_mod.run_ocr = fake_run_ocr
        sidecar_mod.human_client_click = lambda *_args, **_kwargs: calls.__setitem__("click", int(calls["click"]) + 1)
        sidecar_mod.client_click = lambda *_args, **_kwargs: calls.__setitem__("click", int(calls["click"]) + 1)
        sidecar_mod.type_text_with_sendinput_unicode = lambda *_args, **_kwargs: {
            "ok": True,
            "method": "sendinput_unicode",
            "typed_chars": 3,
            "chunks": 1,
        }
        result = sidecar_mod.paste_text_with_confirmation(
            1001,
            "你好呀",
            points={"input_point": [637, 715], "send_point": [919, 816]},
            geometry=geometry,
            settings={"enabled": True, "method": "sendinput_unicode"},
        )
        assert_true(result.get("ok") is True, f"full OCR fallback should pass: {result}")
        assert_true(result.get("confirmed_by") == "ocr_input_area", f"fallback token should confirm input: {result}")
        assert_true(calls["ocr_sizes"] == [roi_size, roi_size, (980, 860)], f"fallback should run old full OCR after ROI misses: {calls}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true(timing.get("before_ocr_source") == "roi", f"before input should use ROI source: {timing}")
        assert_true(timing.get("after_ocr_source") == "roi_full_fallback", f"fallback source should be visible: {timing}")
        assert_true("after_ocr_full_fallback_duration_seconds" in timing, f"fallback timing should be visible: {timing}")
        ocr_calls = timing.get("paste_text_with_confirmation_ocr_calls")
        assert_true(isinstance(ocr_calls, list) and len(ocr_calls) == 3, f"OCR trace should include before+ROI+fallback: {timing}")
        assert_true(ocr_calls[0].get("purpose") == "input_before_draft_check_roi", f"before purpose should be ROI: {ocr_calls}")
        assert_true(ocr_calls[2].get("purpose") == "input_after_token_confirm_fallback_full", f"fallback purpose should be auditable: {ocr_calls}")
        assert_true(ocr_calls[2].get("region") == "full", f"fallback OCR should remain full image: {ocr_calls}")
    finally:
        for key, value in previous_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        for name, value in originals.items():
            if name == "time_sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_input_region_soft_blank_noise_allows_post_clear_progress() -> None:
    noise_after_clear = {
        "has_visible_text": True,
        "ocr_hits": 0,
        "dark_ratio": 0.027106,
        "mean": 244.856,
    }
    assert_true(
        input_region_soft_blank_noise(noise_after_clear) is True,
        "low-dark high-mean zero-OCR residue after draft clearing should be treated as soft blank noise",
    )
    ocr_residue = {
        "has_visible_text": True,
        "ocr_hits": 1,
        "dark_ratio": 0.027106,
        "mean": 244.856,
    }
    assert_true(
        input_region_soft_blank_noise(ocr_residue) is False,
        "any OCR-visible residue must not be treated as blank because it can be an unsent draft fragment",
    )
    likely_draft = {
        "has_visible_text": True,
        "ocr_hits": 0,
        "dark_ratio": 0.047955,
        "mean": 241.007,
    }
    assert_true(
        input_region_soft_blank_noise(likely_draft) is False,
        "heavier pre-clear draft-like pixels must still trigger guarded clearing",
    )


def test_dynamic_input_region_excludes_message_viewport() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    current = _compat_layout_snapshot((980, 860))
    viewport = sidecar_mod.win32_ocr_layout.required_region(current, "message_viewport_bounds")
    input_bounds = sidecar_mod.win32_ocr_layout.required_region(current, "input_bounds")
    assert_true(viewport[3] <= input_bounds[1], f"message viewport overlaps dynamic input region: {(viewport, input_bounds)}")




def test_send_rate_guard() -> None:
    state = {"events": [{"target": "新数据测试", "at": 100.0}]}
    limited = send_rate_decision(
        state,
        target="新数据测试",
        now_ts=120.0,
        min_interval_seconds=30,
        burst_window_seconds=600,
        burst_limit=5,
    )
    assert_true(limited["ok"] is False and limited["reason"] == "min_interval_not_elapsed", f"expected interval block: {limited}")
    burst = send_rate_decision(
        {"events": [{"target": "新数据测试", "at": value} for value in (100, 150, 200, 250, 300)]},
        target="新数据测试",
        now_ts=350.0,
        min_interval_seconds=0,
        burst_window_seconds=600,
        burst_limit=5,
    )
    assert_true(burst["ok"] is False and burst["reason"] == "burst_limit_reached", f"expected burst block: {burst}")


def test_wechat_rpa_lock_recovers_stale_lock_and_times_out_on_live_lock() -> None:
    import json
    import tempfile
    import time

    original_lock_path = wechat_connector_module.WECHAT_RPA_LOCK_PATH
    with tempfile.TemporaryDirectory() as tmp:
        lock_path = Path(tmp) / "wechat_rpa.lock"
        wechat_connector_module.WECHAT_RPA_LOCK_PATH = lock_path
        try:
            lock_path.write_text(
                json.dumps({"pid": 99999999, "action": "dead", "created_at": time.time()}),
                encoding="utf-8",
            )
            with wechat_rpa_lock("fresh_after_stale", timeout_seconds=1.0, stale_seconds=60.0) as lock_meta:
                payload = json.loads(lock_path.read_text(encoding="utf-8"))
                assert_true(payload.get("action") == "fresh_after_stale", f"stale lock should be replaced: {payload}")
                assert_true(
                    isinstance(lock_meta, dict) and "waited_seconds" in lock_meta and "attempts" in lock_meta,
                    f"lock metadata should expose wait/attempt observability: {lock_meta}",
                )
            assert_true(not lock_path.exists(), "lock should be released after context exit")

            lock_path.write_text(
                json.dumps({"pid": os.getpid(), "action": "live", "created_at": time.time()}),
                encoding="utf-8",
            )
            timed_out = False
            timeout_meta: dict[str, object] = {}
            try:
                with wechat_rpa_lock("blocked_by_live", timeout_seconds=0.35, stale_seconds=60.0):
                    pass
            except RPALockTimeoutError as exc:
                timed_out = True
                timeout_meta = dict(exc.meta or {})
            assert_true(timed_out, "live lock should timeout instead of breaking a healthy owner")
            assert_true(
                timeout_meta.get("action") == "blocked_by_live" and float(timeout_meta.get("waited_seconds") or 0.0) > 0.0,
                f"timeout should include lock wait metadata: {timeout_meta}",
            )
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
            assert_true(payload.get("action") == "live", f"live lock should be preserved: {payload}")
        finally:
            wechat_connector_module.WECHAT_RPA_LOCK_PATH = original_lock_path


def test_uia_control_selection_prefers_chatbox() -> None:
    snapshot = _compat_layout_snapshot((801, 1149))
    screen_input_bounds = list(snapshot["input_bounds"])
    sidebar_header = list(snapshot["sidebar_header_bounds"])
    input_left, input_top, input_right, input_bottom = screen_input_bounds
    edit = FakeControl(name="", control_type="EditControl", rect=FakeRect(input_left + 20, input_top + 12, input_right - 20, input_bottom - 28))
    search = FakeControl(name="搜索", control_type="EditControl", rect=FakeRect(sidebar_header[0] + 8, sidebar_header[1] + 8, sidebar_header[2] - 8, sidebar_header[3] - 8))
    send = FakeControl(name="发送", control_type="ButtonControl", rect=FakeRect(input_right - 96, input_bottom - 34, input_right - 18, input_bottom - 8))
    attach = FakeControl(name="文件", control_type="ButtonControl", rect=FakeRect(input_left + 12, input_bottom - 34, input_left + 48, input_bottom - 8))
    assert_true(select_uia_edit_control([search, edit], screen_input_bounds) is edit, "chat edit should beat search box")
    assert_true(select_uia_send_button([attach, send], screen_input_bounds) is send, "send button should be selected by name")


def test_startup_capability_decision() -> None:
    offline = evaluate_wechat_capability(
        {"online": False, "scheme": "wechat_not_ready", "receive": {"ok": False}, "send": {"ok": False}},
        require_send=True,
        module_name="微信自动客服",
    )
    assert_true(offline["ok"] is False and offline["detail"] == "wechat_not_ready", f"offline should block startup: {offline}")
    minimized = evaluate_wechat_capability(
        {
            "online": False,
            "scheme": "win32_ocr_window_geometry_invalid",
            "state": "main_window_geometry_invalid",
            "reason": "window_offscreen_or_minimized",
            "receive": {"ok": False},
            "send": {"ok": False},
        },
        require_send=True,
        module_name="微信自动客服",
    )
    assert_true(
        minimized["ok"] is False
        and minimized["detail"] == "wechat_window_minimized"
        and "未检测到" not in str(minimized.get("message") or ""),
        f"minimized window should not be reported as missing WeChat: {minimized}",
    )
    tray_hidden = evaluate_wechat_capability(
        {
            "online": False,
            "scheme": "win32_ocr_window_in_tray",
            "state": "main_window_in_tray",
            "reason": "wechat_window_in_tray",
            "receive": {"ok": False},
            "send": {"ok": False},
        },
        require_send=True,
        module_name="微信自动客服",
    )
    assert_true(
        tray_hidden["ok"] is False
        and tray_hidden["detail"] == "wechat_window_in_tray"
        and "手动点开微信主窗口" in str(tray_hidden.get("message") or ""),
        f"tray-hidden WeChat should require manual open: {tray_hidden}",
    )

    receive_only = {
        "online": True,
        "scheme": "win32_ocr_receive_only",
        "adapter": "win32_ocr",
        "receive": {"ok": True},
        "send": {"ok": False},
    }
    recorder = evaluate_wechat_capability(receive_only, require_send=False, module_name="AI智能记录员")
    service = evaluate_wechat_capability(receive_only, require_send=True, module_name="微信自动客服")
    assert_true(recorder["ok"] is True, f"recorder can run with receive-only transport: {recorder}")
    assert_true(service["ok"] is False and service["detail"] == "wechat_send_unavailable", f"customer service requires send: {service}")

    wxauto = evaluate_wechat_capability({"online": True, "adapter": "wxauto4", "scheme": "wxauto4"}, require_send=True, module_name="微信自动客服")
    assert_true(wxauto["ok"] is True and wxauto["scheme"] == "wxauto4", f"wxauto4 should pass startup: {wxauto}")


def test_startup_self_check_uses_interactive_probe_env() -> None:
    original_connector = startup_check.WeChatConnector
    observed: dict[str, object] = {}

    class FakeConnector:
        def capabilities(self, *, interactive: bool = False) -> dict[str, object]:
            observed["interactive"] = interactive
            return {
                "ok": True,
                "online": True,
                "adapter": "win32_ocr",
                "scheme": "win32_ocr_guarded_click",
                "receive": {"ok": True},
                "send": {"ok": True},
            }

    try:
        startup_check.WeChatConnector = FakeConnector
        result = startup_check.run_wechat_startup_self_check(require_send=True, module_name="微信自动客服")
        assert_true(result["ok"] is True, f"interactive startup self-check should pass: {result}")
        assert_true(observed["interactive"] is True, f"startup should explicitly request interactive probe: {observed}")
    finally:
        startup_check.WeChatConnector = original_connector


def test_connector_interactive_capabilities_passes_probe_env() -> None:
    observed: dict[str, object] = {}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            observed["args"] = list(args)
            observed["env_overrides"] = dict(env_overrides or {})
            return {
                "ok": True,
                "online": True,
                "adapter": "win32_ocr",
                "scheme": "win32_ocr_guarded_click",
                "receive": {"ok": True},
                "send": {"ok": True},
            }

    payload = StubConnector().capabilities(interactive=True)
    env_overrides = observed.get("env_overrides") if isinstance(observed.get("env_overrides"), dict) else {}
    expected_env = interactive_rpa_probe_env()
    assert_true(payload.get("ok") is True, f"interactive capabilities should pass: {payload}")
    assert_true(observed.get("args") == ["capabilities"], f"capabilities action should be used: {observed}")
    assert_true(env_overrides == expected_env, f"interactive probe env should be explicit: {observed}")


def test_connector_interactive_status_passes_probe_env() -> None:
    observed: dict[str, object] = {}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            observed["args"] = list(args)
            observed["env_overrides"] = dict(env_overrides or {})
            return {
                "ok": True,
                "online": True,
                "adapter": "win32_ocr",
                "state": "main_window_compat",
            }

    payload = StubConnector().status(interactive=True)
    env_overrides = observed.get("env_overrides") if isinstance(observed.get("env_overrides"), dict) else {}
    assert_true(payload.get("ok") is True, f"interactive status should pass: {payload}")
    assert_true(observed.get("args") == ["status"], f"status action should be used: {observed}")
    assert_true(env_overrides == interactive_rpa_probe_env(), f"interactive status env should be explicit: {observed}")


def test_connector_fresh_session_discovery_passes_probe_env() -> None:
    observed: dict[str, object] = {}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            observed["args"] = list(args)
            observed["env_overrides"] = dict(env_overrides or {})
            return {
                "ok": True,
                "online": True,
                "adapter": "win32_ocr",
                "state": "sessions_ocr",
                "sessions": [{"name": "文件传输助手"}],
            }

    payload = StubConnector().list_sessions(fresh=True)
    env_overrides = observed.get("env_overrides") if isinstance(observed.get("env_overrides"), dict) else {}
    assert_true(payload.get("ok") is True, f"fresh session discovery should pass: {payload}")
    assert_true(observed.get("args") == ["sessions", "--fresh"], f"fresh discovery should preserve sessions args: {observed}")
    assert_true(env_overrides == interactive_rpa_probe_env(), f"fresh discovery should request interactive probe env: {observed}")


def test_connector_passive_session_poll_keeps_probe_env_empty() -> None:
    observed: dict[str, object] = {}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            observed["args"] = list(args)
            observed["env_overrides"] = dict(env_overrides or {})
            return {
                "ok": True,
                "online": True,
                "adapter": "win32_ocr",
                "state": "sessions_ocr",
                "sessions": [{"name": "文件传输助手"}],
            }

    payload = StubConnector().list_sessions(fresh=False)
    env_overrides = observed.get("env_overrides") if isinstance(observed.get("env_overrides"), dict) else {}
    assert_true(payload.get("ok") is True, f"passive session poll should pass: {payload}")
    assert_true(observed.get("args") == ["sessions"], f"passive poll should keep basic sessions args: {observed}")
    assert_true(env_overrides == {}, f"passive session poll should remain non-invasive: {observed}")


def test_connector_interactive_capabilities_reports_tray_hidden_window_without_restore() -> None:
    observed: dict[str, object] = {"calls": [], "reserve_calls": 0}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            calls = observed["calls"]
            assert isinstance(calls, list)
            calls.append({"args": list(args), "env": dict(env_overrides or {})})
            return {
                "ok": False,
                "online": False,
                "adapter": "win32_ocr",
                "scheme": "win32_ocr_window_in_tray",
                "state": "main_window_in_tray",
                "reason": "wechat_window_in_tray",
                "window_probe": {"main_count": 1, "visible_main_count": 0},
                "receive": {"ok": False},
                "send": {"ok": False},
                "manual_action_required": "open_wechat_main_window",
            }

        def call_reserve_sidecar(self, args, *, allow_failure=False, primary_payload=None):  # type: ignore[override]
            observed["reserve_calls"] = int(observed.get("reserve_calls") or 0) + 1
            return {"ok": False, "online": False, "adapter": "wxauto4", "state": "wxauto4_reserve_disabled"}

    payload = StubConnector().capabilities(interactive=True)
    calls = observed["calls"]
    assert isinstance(calls, list)
    assert_true(payload.get("ok") is False and payload.get("state") == "main_window_in_tray", f"tray-hidden window should block startup: {payload}")
    assert_true(len(calls) == 1, f"tray-hidden window must not be auto-restored/retried: {observed}")
    assert_true(calls[0]["env"] == interactive_rpa_probe_env(), f"first interactive call should use restore env: {observed}")
    assert_true(payload.get("manual_action_required") == "open_wechat_main_window", f"manual action should be explicit: {payload}")
    assert_true(rpa_payload_is_tray_hidden(payload) is True, f"helper should detect tray-hidden payload: {payload}")
    assert_true(observed.get("reserve_calls") == 0, f"wxauto4 reserve should not mask tray-hidden RPA state: {observed}")


def test_connector_passive_status_does_not_recover_minimized_window() -> None:
    observed: dict[str, object] = {"calls": [], "reserve_calls": 0}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            calls = observed["calls"]
            assert isinstance(calls, list)
            calls.append({"args": list(args), "env": dict(env_overrides or {})})
            return {
                "ok": False,
                "online": False,
                "adapter": "win32_ocr",
                "state": "main_window_geometry_invalid",
                "reason": "window_offscreen_or_minimized",
                "geometry": {"left": -32000, "top": -32000, "width": 199, "height": 34},
            }

        def call_reserve_sidecar(self, args, *, allow_failure=False, primary_payload=None):  # type: ignore[override]
            observed["reserve_calls"] = int(observed.get("reserve_calls") or 0) + 1
            return {"ok": False, "online": False, "adapter": "wxauto4", "state": "wxauto4_reserve_disabled"}

    payload = StubConnector().status(interactive=False)
    calls = observed["calls"]
    assert isinstance(calls, list)
    assert_true(payload.get("ok") is False, f"passive status should stay passive on recoverable failure: {payload}")
    assert_true(len(calls) == 1 and calls[0]["env"] == {}, f"passive status should not do interactive retry: {observed}")
    assert_true(observed.get("reserve_calls") == 1, f"reserve status should still be recorded for diagnostics: {observed}")


def test_interactive_probe_does_not_restore_tray_hidden_window() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_probe = sidecar_mod.probe_wechat_windows
    original_restore = sidecar_mod.restore_wechat_window
    calls = {"restore": 0}
    try:
        sidecar_mod.probe_wechat_windows = lambda: {
            "windows": [{"hwnd": 1001, "title": "微信", "class_name": "Qt51514QWindowIcon", "visible": False}],
            "visible_windows": [],
            "main_windows": [{"hwnd": 1001, "title": "微信", "class_name": "Qt51514QWindowIcon", "visible": False}],
            "visible_main_windows": [],
            "visible_count": 0,
            "main_count": 1,
            "visible_main_count": 0,
        }

        def fake_restore(_probe):
            calls["restore"] += 1
            return {"hwnd": 1001}

        sidecar_mod.restore_wechat_window = fake_restore
        probe = sidecar_mod.ensure_visible_wechat_window(interactive=True)
        assert_true(probe.get("main_window_in_tray") is True, f"tray-hidden state should be explicit: {probe}")
        assert_true(probe.get("manual_action_required") == "open_wechat_main_window", f"manual action should be required: {probe}")
        assert_true(calls["restore"] == 0, f"tray-hidden WeChat must not be auto-restored: {calls}")
    finally:
        sidecar_mod.probe_wechat_windows = original_probe
        sidecar_mod.restore_wechat_window = original_restore


def test_connector_interactive_status_reports_blank_render_without_auto_recovery_by_default() -> None:
    observed: dict[str, object] = {"calls": [], "reserve_calls": 0}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            calls = observed["calls"]
            assert isinstance(calls, list)
            calls.append({"args": list(args), "env": dict(env_overrides or {})})
            if len(calls) == 1:
                return {
                    "ok": False,
                    "online": False,
                    "adapter": "win32_ocr",
                    "scheme": "win32_ocr_blank_render",
                    "state": "blank_render_detected",
                    "reason": "blank_render",
                    "render_probe": {"detected": True, "reason": "blank_white_like"},
                }
            if list(args) == ["recover-render"]:
                return {
                    "ok": True,
                    "online": True,
                    "adapter": "win32_ocr",
                    "state": "main_window_compat",
                    "render_recovery": {"ok": True, "attempted": True},
                }
            return {
                "ok": True,
                "online": True,
                "adapter": "win32_ocr",
                "state": "main_window_compat",
            }

        def call_reserve_sidecar(self, args, *, allow_failure=False, primary_payload=None):  # type: ignore[override]
            observed["reserve_calls"] = int(observed.get("reserve_calls") or 0) + 1
            return {"ok": False, "online": False, "adapter": "wxauto4", "state": "wxauto4_reserve_disabled"}

    payload = StubConnector().status(interactive=True)
    calls = observed["calls"]
    assert isinstance(calls, list)
    assert_true(payload.get("ok") is False, f"blank render should stop and report by default: {payload}")
    assert_true(
        [item["args"] for item in calls] == [["status"]],
        f"blank render must not auto close/reopen WeChat by default: {observed}",
    )
    recovery = payload.get("rpa_recovery") if isinstance(payload.get("rpa_recovery"), dict) else {}
    assert_true(
        recovery.get("mode") == "render_recovery_disabled_stop_and_report",
        f"blank render should report disabled recovery mode: {payload}",
    )
    assert_true(observed.get("reserve_calls") == 0, f"wxauto4 reserve should not run after blank render stop: {observed}")


def test_connector_capabilities_skips_reserve_after_blank_render_stop() -> None:
    observed: dict[str, object] = {"calls": [], "reserve_calls": 0}

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            calls = observed["calls"]
            assert isinstance(calls, list)
            calls.append({"args": list(args), "env": dict(env_overrides or {})})
            return {
                "ok": False,
                "online": False,
                "adapter": "win32_ocr",
                "scheme": "win32_ocr_blank_render",
                "state": "blank_render_detected",
                "reason": "blank_render",
            }

        def call_reserve_sidecar(self, args, *, allow_failure=False, primary_payload=None):  # type: ignore[override]
            observed["reserve_calls"] = int(observed.get("reserve_calls") or 0) + 1
            return {"ok": True, "online": True, "adapter": "wxauto4", "state": "wxauto4_reserve_ready"}

    payload = StubConnector().capabilities(interactive=True)
    assert_true(payload.get("ok") is False, f"blank render should not be masked by reserve adapter: {payload}")
    assert_true(observed.get("reserve_calls") == 0, f"blank render stop should skip reserve probing: {observed}")
    recovery = payload.get("rpa_recovery") if isinstance(payload.get("rpa_recovery"), dict) else {}
    assert_true(
        recovery.get("mode") == "render_recovery_disabled_stop_and_report",
        f"capabilities should expose render-stop recovery metadata: {payload}",
    )


def test_connector_interactive_status_recovers_blank_render_when_explicitly_enabled() -> None:
    observed: dict[str, object] = {"calls": [], "reserve_calls": 0}
    previous = os.environ.get("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO")

    class StubConnector(WeChatConnector):
        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            calls = observed["calls"]
            assert isinstance(calls, list)
            calls.append({"args": list(args), "env": dict(env_overrides or {})})
            if len(calls) == 1:
                return {
                    "ok": False,
                    "online": False,
                    "adapter": "win32_ocr",
                    "scheme": "win32_ocr_blank_render",
                    "state": "blank_render_detected",
                    "reason": "blank_render",
                    "render_probe": {"detected": True, "reason": "blank_white_like"},
                }
            if list(args) == ["recover-render"]:
                return {
                    "ok": True,
                    "online": True,
                    "adapter": "win32_ocr",
                    "state": "main_window_compat",
                    "render_recovery": {"ok": True, "attempted": True},
                }
            return {
                "ok": True,
                "online": True,
                "adapter": "win32_ocr",
                "state": "main_window_compat",
            }

        def call_reserve_sidecar(self, args, *, allow_failure=False, primary_payload=None):  # type: ignore[override]
            observed["reserve_calls"] = int(observed.get("reserve_calls") or 0) + 1
            return {"ok": False, "online": False, "adapter": "wxauto4", "state": "wxauto4_reserve_disabled"}

    try:
        os.environ["WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO"] = "1"
        payload = StubConnector().status(interactive=True)
        calls = observed["calls"]
        assert isinstance(calls, list)
        assert_true(payload.get("ok") is True, f"explicit blank render recovery should pass: {payload}")
        assert_true(
            [item["args"] for item in calls] == [["status"], ["recover-render"], ["status"]],
            f"explicit blank render recovery should run tray redraw before retry: {observed}",
        )
        recovery = payload.get("rpa_recovery") if isinstance(payload.get("rpa_recovery"), dict) else {}
        assert_true(
            recovery.get("mode") == "interactive_blank_render_tray_redraw",
            f"explicit recovery mode should be preserved: {payload}",
        )
        assert_true(observed.get("reserve_calls") == 0, f"wxauto4 reserve should not run after recovery: {observed}")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO", None)
        else:
            os.environ["WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO"] = previous


def test_sidecar_recover_render_reports_disabled_by_default() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    initial = {
        "ok": False,
        "online": False,
        "adapter": "win32_ocr",
        "state": "blank_render_detected",
        "reason": "blank_render",
    }
    originals = {
        "status_payload": sidecar_mod.status_payload,
        "trigger_wechat_tray_redraw": sidecar_mod.trigger_wechat_tray_redraw,
    }
    previous = os.environ.get("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO")
    calls: list[str] = []
    try:
        os.environ.pop("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO", None)
        sidecar_mod.status_payload = lambda hwnd, probe, artifact_dir=None: initial
        sidecar_mod.trigger_wechat_tray_redraw = lambda hwnd, probe: calls.append("redraw") or {"ok": True}
        payload = sidecar_mod.recover_blank_render_payload(1001, {"selected_main_window": {"hwnd": 1001}})
        json.dumps(payload, ensure_ascii=True)
        assert_true(payload.get("ok") is False, f"disabled recovery should preserve failure payload: {payload}")
        recovery = payload.get("render_recovery") if isinstance(payload.get("render_recovery"), dict) else {}
        assert_true(
            recovery.get("reason") == "auto_render_recovery_disabled",
            f"sidecar should not auto recover blank render by default: {payload}",
        )
        assert_true(calls == [], f"default recovery must not close/reopen WeChat: {calls}")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO", None)
        else:
            os.environ["WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO"] = previous
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_sidecar_recover_render_enters_visible_quick_login_when_explicitly_enabled() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    initial = {
        "ok": False,
        "online": False,
        "adapter": "win32_ocr",
        "state": "blank_render_detected",
        "reason": "blank_render",
    }
    final = {
        "ok": True,
        "online": True,
        "adapter": "win32_ocr",
        "state": "main_window_compat",
    }
    probe_after_redraw = {
        "visible_main_windows": [
            {"hwnd": 1001, "title": "微信"},
            {"hwnd": 2002, "title": "微信"},
        ],
    }
    calls: list[str] = []
    previous = os.environ.get("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO")
    originals = {
        "status_payload": sidecar_mod.status_payload,
        "reserve_render_recovery": sidecar_mod.reserve_render_recovery,
        "trigger_wechat_tray_redraw": sidecar_mod.trigger_wechat_tray_redraw,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
        "probe_wechat_windows": sidecar_mod.probe_wechat_windows,
        "ensure_visible_wechat_window": sidecar_mod.ensure_visible_wechat_window,
        "select_primary_visible_main_window": sidecar_mod.select_primary_visible_main_window,
        "activate_window": sidecar_mod.activate_window,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "ensure_quick_login_if_available": sidecar_mod.ensure_quick_login_if_available,
    }
    status_calls: list[int] = []
    try:
        os.environ["WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO"] = "1"

        def fake_status_payload(_hwnd, _probe, artifact_dir=None):
            status_calls.append(1)
            return initial if len(status_calls) == 1 else final

        sidecar_mod.status_payload = fake_status_payload
        sidecar_mod.reserve_render_recovery = lambda: {"ok": True, "guard_enabled": True}
        sidecar_mod.trigger_wechat_tray_redraw = lambda hwnd, probe: calls.append("redraw") or {"ok": True, "mode": "stub"}
        sidecar_mod.humanized_action_sleep = lambda _min_ms, _max_ms: None
        sidecar_mod.probe_wechat_windows = lambda: probe_after_redraw
        sidecar_mod.ensure_visible_wechat_window = lambda interactive=True: {"visible_main_windows": [{"hwnd": 3003, "title": "微信"}]}
        sidecar_mod.select_primary_visible_main_window = lambda probe: {"hwnd": 3003, "title": "微信"}
        sidecar_mod.activate_window = lambda hwnd: calls.append(f"activate:{hwnd}")
        sidecar_mod.get_window_geometry = lambda hwnd: (
            {"left": 0, "top": 0, "right": 785, "bottom": 688, "width": 785, "height": 688}
            if int(hwnd) == 1001
            else {"left": 620, "top": 266, "right": 914, "bottom": 653, "width": 294, "height": 387}
        )

        def fake_quick_login(hwnd, artifact_dir=None, auto_enter=False):
            calls.append(f"quick:{hwnd}:{auto_enter}")
            return {
                "attempted": True,
                "detected": True,
                "auto_enter_enabled": bool(auto_enter),
                "reason": "quick_login_enter_clicked",
            }

        sidecar_mod.ensure_quick_login_if_available = fake_quick_login
        payload = sidecar_mod.recover_blank_render_payload(1001, {"selected_main_window": {"hwnd": 1001}})
        assert_true(payload.get("ok") is True, f"recovery should pass after quick-login enter: {payload}")
        recovery = payload.get("render_recovery") if isinstance(payload.get("render_recovery"), dict) else {}
        quick = recovery.get("quick_login") if isinstance(recovery.get("quick_login"), dict) else {}
        assert_true(quick.get("attempted") is True, f"recovery should record quick-login attempt: {payload}")
        assert_true("quick:2002:True" in calls, f"quick-login should target the small visible window: {calls}")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO", None)
        else:
            os.environ["WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO"] = previous
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_startup_evaluates_nested_rpa_geometry_failure() -> None:
    payload = {
        "ok": False,
        "online": False,
        "adapter": "none",
        "scheme": "wechat_not_ready",
        "state": "no_supported_wechat_transport",
        "primary_status": {
            "ok": False,
            "online": False,
            "adapter": "win32_ocr",
            "scheme": "win32_ocr_window_geometry_invalid",
            "state": "main_window_geometry_invalid",
            "reason": "window_offscreen_or_minimized",
            "geometry": {"left": -32000, "top": -32000, "width": 199, "height": 34},
        },
        "reserve_status": {"ok": False, "online": False, "adapter": "wxauto4", "state": "wxauto4_reserve_disabled"},
    }
    decision = evaluate_wechat_capability(payload, require_send=True, module_name="微信自动客服")
    assert_true(decision.get("detail") == "wechat_window_minimized", f"nested RPA geometry reason should be preserved: {decision}")
    assert_true("未检测到" not in str(decision.get("message") or ""), f"minimized window should not be called missing: {decision}")
    assert_true(rpa_payload_needs_interactive_confirmation(payload["primary_status"]) is True, "recoverable geometry helper should trigger")
    tray_payload = {
        "ok": False,
        "online": False,
        "adapter": "win32_ocr",
        "scheme": "win32_ocr_window_in_tray",
        "state": "main_window_in_tray",
        "reason": "wechat_window_in_tray",
    }
    assert_true(
        rpa_payload_is_tray_hidden(tray_payload) is True,
        "tray-hidden WeChat should be classified separately",
    )
    assert_true(
        rpa_payload_needs_interactive_confirmation(tray_payload) is False,
        "tray-hidden WeChat should not trigger automatic restore retry",
    )
    blank_payload = {
        "ok": False,
        "online": False,
        "adapter": "win32_ocr",
        "scheme": "win32_ocr_blank_render",
        "state": "blank_render_detected",
        "reason": "blank_render",
    }
    assert_true(
        rpa_payload_needs_interactive_confirmation(blank_payload) is True,
        "blank render should be classified as interactively recoverable",
    )
    sparse_shell_payload = {
        "ok": False,
        "online": False,
        "adapter": "win32_ocr",
        "scheme": "win32_ocr_auxiliary_shell",
        "state": "auxiliary_shell_window_detected",
        "reason": "auxiliary_shell_window",
        "shell_probe": {"detected": True, "reason": "sparse_auxiliary_shell", "ocr_count": 0},
    }
    assert_true(
        rpa_payload_needs_render_recovery(sparse_shell_payload) is True,
        "sparse auxiliary shell should be classified as render recovery, not normal chat failure",
    )
    assert_true(
        rpa_payload_needs_interactive_confirmation(sparse_shell_payload) is True,
        "sparse auxiliary shell should trigger interactive recovery when user starts the module",
    )


def test_preflight_uses_interactive_status_probe() -> None:
    observed: dict[str, object] = {}
    original_connector = preflight.WeChatConnector
    original_build_review_queue = preflight.build_review_queue
    original_load_config = preflight.load_config
    original_check_local_config = preflight.check_local_config
    original_parse_targets = preflight.parse_targets
    original_resolve_path = preflight.resolve_path

    class Target:
        name = "文件传输助手"

    class FakeConnector:
        sidecar_python = Path(__file__)
        sidecar_script = Path(__file__)
        compat_sidecar_script = Path(__file__)

        def wxauto4_reserve_enabled(self) -> bool:
            return False

        def status(self, *, interactive: bool = False) -> dict[str, object]:
            observed["status_interactive"] = interactive
            return {"ok": True, "online": True, "adapter": "win32_ocr", "compat_reason": "rpa_primary"}

        def list_sessions(self) -> dict[str, object]:
            observed["list_sessions_called"] = True
            return {"ok": True, "sessions": [{"name": "文件传输助手"}]}

    try:
        preflight.WeChatConnector = FakeConnector  # type: ignore[assignment]
        preflight.build_review_queue = lambda **_kwargs: {"counts": {}}  # type: ignore[assignment]
        preflight.load_config = lambda _path: {"rpa_humanized_send": {}}  # type: ignore[assignment]
        preflight.check_local_config = lambda _path, _config: {"checks": [], "warnings": [], "errors": []}  # type: ignore[assignment]
        preflight.parse_targets = lambda _config: [Target()]  # type: ignore[assignment]
        preflight.resolve_path = lambda _value: Path(__file__)  # type: ignore[assignment]
        result = preflight.run_preflight(Path("fake.json"), extra_targets=[], skip_wechat=False)
    finally:
        preflight.WeChatConnector = original_connector
        preflight.build_review_queue = original_build_review_queue
        preflight.load_config = original_load_config
        preflight.check_local_config = original_check_local_config
        preflight.parse_targets = original_parse_targets
        preflight.resolve_path = original_resolve_path

    assert_true(result.get("ok") is True, f"preflight should pass with interactive RPA status: {result}")
    assert_true(observed.get("status_interactive") is True, f"preflight should request interactive status: {observed}")
    assert_true(observed.get("list_sessions_called") is True, f"preflight should still validate sessions: {observed}")


def test_adaptive_window_points() -> None:
    for width, height in ((760, 780), (1600, 980), (1920, 1080), (2560, 1440)):
        result = _compat_layout_regions(width, height)
        regions = result["regions"]
        sidebar = regions["sidebar_bounds"]
        header = regions["sidebar_header_bounds"]
        sessions = regions["session_list_bounds"]
        assert_true(sidebar[0] < sidebar[2], f"sidebar must be discovered from pixels: {result}")
        assert_true(header[0] >= sidebar[0] and header[2] <= sidebar[2], f"header must stay in sidebar: {result}")
        assert_true(sessions[1] == header[3], f"session list must begin at discovered header edge: {result}")
        assert_true(sessions[3] == height, f"session list must extend to current frame bottom: {result}")


def test_session_match_and_click_x() -> None:
    geometry = {"width": 980, "height": 860}
    session = {"name": "文件传输助手", "left": 152, "right": 276, "top": 260, "bottom": 324, "center_y": 292}
    default_x = int((session["left"] + session["right"]) / 2)
    click_x = session_row_click_x(session, geometry, default_x=default_x)
    assert_true(170 <= click_x <= 352, f"session click should stay inside sidebar: {click_x}")
    assert_true(session_name_matches("文件传输助手", "文件传输助手", exact=True), "exact match should pass")
    assert_true(session_name_matches("文件传输助手(2)", "文件传输助手", exact=False), "fuzzy match should pass")
    assert_true(session_name_matches("File Transfer Assistant", "文件传输助手", exact=True), "alias exact match should pass")
    assert_true(session_name_matches("新数据测试昨天10:39", "新数据测试", exact=True), "OCR-merged session time should be stripped")
    assert_true(session_name_matches("新数据测试昨天", "新数据测试", exact=True), "OCR-merged standalone day should be stripped")
    assert_true(session_name_matches("销售丁星期四", "销售丁", exact=True), "OCR-merged weekday suffix should be stripped")
    assert_true(session_name_matches("文件传输站", "文件传输助手", exact=True) is False, "unrelated exact mismatch should fail")


def test_session_click_candidate_points_spread_across_row() -> None:
    geometry = {"width": 785, "height": 688}
    session = {
        "name": "新数据测试",
        "left": 154,
        "right": 247,
        "top": 88,
        "bottom": 168,
        "center_y": 128,
        "click_bounds": [154, 88, 247, 168],
    }
    points = session_row_click_candidate_points(session, geometry, default_x=200)
    assert_true(len(points) >= 10, f"session row should expose at least 10 click candidates: {points}")
    assert_true(len(set(points)) >= 10, f"candidate points should be distinct: {points}")
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    assert_true(max(xs) - min(xs) >= 34, f"candidate x spread should avoid fixed-pixel clicks: {points}")
    assert_true(max(ys) - min(ys) >= 18, f"candidate y spread should avoid fixed-line clicks: {points}")
    assert_true(all(154 <= x <= 247 and 88 <= y <= 670 for x, y in points), f"points must stay inside the current OCR row bounds: {points}")


def test_active_chat_matches_file_transfer_alias() -> None:
    items = [
        {"text": "File Transfer Assistant", "confidence": 0.99, "left": 412, "right": 668, "top": 62, "bottom": 92, "center_x": 540, "center_y": 76},
    ]
    ok = active_chat_matches(items, (980, 860), target="文件传输助手", exact=True)
    assert_true(ok, "header alias should match file transfer target")


def test_active_chat_matches_wrapped_title_text() -> None:
    items = [
        {"text": "与文件传输助手的聊天", "confidence": 0.99, "left": 420, "right": 705, "top": 66, "bottom": 96, "center_x": 562, "center_y": 81},
    ]
    ok = active_chat_matches(items, (980, 860), target="文件传输助手", exact=True)
    assert_true(ok, "wrapped title text should match exact target")
    assert_true(
        normalize_chat_title_for_match("与文件传输助手的聊天") == normalize_chat_title_for_match("文件传输助手"),
        "wrapped title normalization should collapse to target identity",
    )


def test_active_chat_matches_ignores_group_speaker_label_below_title_roi() -> None:
    items = [
        {"text": "新数据测试", "confidence": 0.99, "left": 420, "right": 540, "top": 62, "bottom": 92, "center_x": 480, "center_y": 76},
        {"text": "销售丁", "confidence": 0.99, "left": 410, "right": 460, "top": 126, "bottom": 152, "center_x": 435, "center_y": 139},
        {"text": "晚上好", "confidence": 0.99, "left": 420, "right": 520, "top": 158, "bottom": 184, "center_x": 470, "center_y": 171},
    ]
    assert_true(active_chat_matches(items, (785, 688), target="新数据测试", exact=True), "real title should still match")
    assert_true(
        active_chat_matches(items, (785, 688), target="销售丁", exact=True) is False,
        "group speaker labels in the chat body must not authorize a send to that speaker",
    )


def test_active_chat_matches_rejects_other_chat_body_sender_as_title() -> None:
    items = [
        {"text": "新数据测试", "confidence": 0.99, "left": 420, "right": 540, "top": 62, "bottom": 92, "center_x": 480, "center_y": 76},
        {"text": "销售丁", "confidence": 0.99, "left": 410, "right": 460, "top": 116, "bottom": 140, "center_x": 435, "center_y": 128},
        {"text": "在吗", "confidence": 0.99, "left": 420, "right": 480, "top": 148, "bottom": 176, "center_x": 450, "center_y": 162},
    ]
    assert_true(active_chat_matches(items, (785, 688), target="新数据测试", exact=True), "actual chat title should match")
    assert_true(
        active_chat_matches(items, (785, 688), target="销售丁", exact=True) is False,
        "a body sender name in another active chat must not authorize send-to-target fast path",
    )


def test_active_chat_matches_unread_badge_and_roi_edge() -> None:
    items = [
        {
            "text": "新数据测试(2)",
            "confidence": 0.99,
            "left": 353,
            "right": 471,
            "top": 56,
            "bottom": 81,
            "center_x": 412,
            "center_y": 68,
        },
        {
            "text": "销售丁",
            "confidence": 0.99,
            "left": 421,
            "right": 459,
            "top": 293,
            "bottom": 314,
            "center_x": 440,
            "center_y": 303,
        },
    ]
    assert_true(
        active_chat_matches(items, (785, 688), target="新数据测试", exact=True),
        "active title should tolerate unread suffix and small OCR ROI drift",
    )
    assert_true(
        active_chat_matches(items, (785, 688), target="销售丁", exact=True) is False,
        "body speaker labels below title ROI must not authorize the wrong session",
    )


def test_active_chat_matches_real_981_title_left_edge() -> None:
    items = [
        {
            "text": "销售丁",
            "confidence": 0.99,
            "left": 356,
            "right": 391,
            "top": 58,
            "bottom": 78,
            "center_x": 373,
            "center_y": 68,
        },
        {
            "text": "销售丁",
            "confidence": 0.99,
            "left": 420,
            "right": 462,
            "top": 385,
            "bottom": 410,
            "center_x": 441,
            "center_y": 398,
        },
        {
            "text": "在吗",
            "confidence": 0.99,
            "left": 420,
            "right": 470,
            "top": 620,
            "bottom": 645,
            "center_x": 445,
            "center_y": 632,
        },
    ]
    assert_true(
        active_chat_matches(
            items,
            (981, 860),
            target="销售丁",
            exact=True,
            layout_snapshot=_compat_layout_snapshot((981, 860), sidebar_edge=350),
        ),
        "real 981px WeChat header title near the body split should confirm active chat",
    )


def test_quick_login_detection() -> None:
    items = [
        {"text": "Meta_xc", "confidence": 0.99, "left": 120, "right": 200, "top": 100, "bottom": 128, "center_x": 160, "center_y": 114},
        {"text": "进入微信", "confidence": 0.99, "left": 90, "right": 220, "top": 280, "bottom": 322, "center_x": 155, "center_y": 301},
        {"text": "仅传输文件", "confidence": 0.99, "left": 170, "right": 255, "top": 342, "bottom": 368, "center_x": 212, "center_y": 355},
        {"text": "切换账号", "confidence": 0.99, "left": 70, "right": 150, "top": 342, "bottom": 368, "center_x": 110, "center_y": 355},
    ]
    geometry = {"width": 368, "height": 484}
    assert_true(quick_login_like(items, geometry=geometry), "quick-login card should be detected")
    assert_true(quick_login_like(items, geometry={"width": 980, "height": 860}) is False, "large window should not be treated as quick-login")


def test_quick_login_auto_enter_uses_human_client_click() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 776, "top": 333, "right": 1144, "bottom": 817, "width": 368, "height": 484}
    screenshot = Image.new("RGB", (368, 484), color=(30, 30, 30))
    items = [
        {"text": "Meta_xc", "confidence": 0.99, "left": 120, "right": 200, "top": 100, "bottom": 128, "center_x": 160, "center_y": 114},
        {"text": "进入微信", "confidence": 0.99, "left": 72, "right": 296, "top": 337, "bottom": 381, "center_x": 184, "center_y": 359},
        {"text": "切换账号", "confidence": 0.99, "left": 91, "right": 159, "top": 413, "bottom": 435, "center_x": 125, "center_y": 424},
        {"text": "仅传输文件", "confidence": 0.99, "left": 188, "right": 278, "top": 413, "bottom": 435, "center_x": 233, "center_y": 424},
    ]
    calls: list[tuple[int, int, int]] = []
    originals = {
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "human_client_click": sidecar_mod.human_client_click,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    try:
        sidecar_mod.capture_wechat = lambda hwnd, artifact_dir=None, label="quick_login_probe": (screenshot, "quick.png")
        sidecar_mod.run_ocr = lambda image: list(items)
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.human_client_click = lambda hwnd, x, y, **_kwargs: calls.append((int(hwnd), int(x), int(y)))
        sidecar_mod.humanized_action_sleep = lambda _min_ms, _max_ms: None
        result = sidecar_mod.ensure_quick_login_if_available(2002, auto_enter=True)
        assert_true(result.get("attempted") is True, f"quick login should be clicked: {result}")
        assert_true(calls == [(2002, 184, 359)], f"quick login should use human client click at OCR button center: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_blocking_screen_ignores_normal_chat_login_words() -> None:
    chat_items = [
        {"text": "销售丁", "confidence": 0.99, "left": 420, "right": 470, "top": 62, "bottom": 92, "center_x": 445, "center_y": 76},
        {"text": "文件传输助手", "confidence": 0.99, "left": 153, "right": 266, "top": 116, "bottom": 140, "center_x": 210, "center_y": 128},
        {"text": "发送", "confidence": 0.99, "left": 900, "right": 946, "top": 800, "bottom": 832, "center_x": 923, "center_y": 816},
        {"text": "我刚才登录VPS服务端，为什么发了两次验证码？", "confidence": 0.99, "left": 430, "right": 810, "top": 220, "bottom": 250, "center_x": 620, "center_y": 235},
        {"text": "后面扫码确认一下也可以", "confidence": 0.99, "left": 430, "right": 720, "top": 270, "bottom": 300, "center_x": 575, "center_y": 285},
        {"text": "这是一条发送阶段安全验证测试消息", "confidence": 0.99, "left": 430, "right": 790, "top": 320, "bottom": 350, "center_x": 610, "center_y": 335},
    ]
    assert_true(
        blocking_screen_reason(chat_items) == "",
        "normal chat text containing login/scan/security words should not block RPA read",
    )

    login_items = [
        {"text": "进入微信", "confidence": 0.99, "left": 90, "right": 220, "top": 280, "bottom": 322, "center_x": 155, "center_y": 301},
        {"text": "切换账号", "confidence": 0.99, "left": 70, "right": 150, "top": 342, "bottom": 368, "center_x": 110, "center_y": 355},
    ]
    assert_true(
        blocking_screen_reason(login_items) == "login_or_qr",
        "real login-card text should still block RPA read",
    )


def test_blocking_screen_detects_wechat_storage_full_dialog() -> None:
    items = [
        {"text": "存储空间已满"},
        {"text": "C盘存储空间已满，无法继续使用微信。"},
        {"text": "请清理出足够存储空间后再继续使用微信。"},
    ]
    reason = blocking_screen_reason(items)
    assert_true(
        reason.startswith("blocking_text:"),
        f"WeChat storage-full dialog should stop live RPA before clicking: {reason}",
    )


def test_service_subview_back_target_detection() -> None:
    items = [
        {"text": "<服务号", "confidence": 0.99, "left": 104, "right": 188, "top": 62, "bottom": 92, "center_x": 146, "center_y": 77},
        {"text": "丰巢", "confidence": 0.99, "left": 154, "right": 204, "top": 162, "bottom": 188, "center_x": 179, "center_y": 175},
    ]
    point = detect_session_subview_back_target(
        items,
        (981, 860),
        layout_snapshot=_compat_layout_snapshot((981, 860)),
    )
    assert_true(isinstance(point, dict), f"service subview back point should be detected: {point}")
    assert_true(70 <= int(point.get("x") or 0) <= 170, f"back x should stay in sidebar header: {point}")


def test_service_container_wrong_target_is_hard_stop() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    items = [
        {"text": "<服务号", "confidence": 0.99, "left": 104, "right": 188, "top": 62, "bottom": 92, "center_x": 146, "center_y": 77},
        {"text": "丰巢", "confidence": 0.99, "left": 154, "right": 204, "top": 162, "bottom": 188, "center_x": 179, "center_y": 175},
    ]
    service_layout = _compat_layout_snapshot((981, 860))
    probe = sidecar_mod.active_service_container_wrong_target(
        items,
        (981, 860),
        target="文件传输助手",
        layout_snapshot=service_layout,
    )
    assert_true(probe.get("detected") is True, f"service container page should be detected as wrong target: {probe}")
    surface_image = Image.new("RGB", (981, 860), "white")
    _register_compat_image_layout(sidecar_mod, surface_image)
    surface = sidecar_mod.target_switch_surface_state(
        surface_image,
        items,
        geometry={"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860},
        target="文件传输助手",
    )
    assert_true(surface.get("ok") is False, f"service container surface must block target switch: {surface}")
    assert_true(surface.get("reason") == "service_container_wrong_target", f"unexpected reason: {surface}")
    assert_true(sidecar_mod.target_switch_validation_is_hard_stop(surface), f"service container must be hard stop: {surface}")
    allowed = sidecar_mod.active_service_container_wrong_target(items, (981, 860), target="服务号")
    assert_true(allowed.get("detected") is False, f"explicit service container target should not be rejected: {allowed}")


def test_service_container_visible_sidebar_row_is_not_hard_stop() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    items = [
        {"text": "销售丁", "confidence": 0.99, "left": 96, "right": 150, "top": 112, "bottom": 144, "center_x": 123, "center_y": 128},
        {"text": "服务号", "confidence": 0.99, "left": 96, "right": 166, "top": 202, "bottom": 232, "center_x": 131, "center_y": 217},
        {"text": "发送", "confidence": 0.99, "left": 914, "right": 956, "top": 792, "bottom": 822, "center_x": 935, "center_y": 807},
    ]
    probe = sidecar_mod.active_service_container_wrong_target(
        items,
        (981, 860),
        target="文件传输助手",
        layout_snapshot=_compat_layout_snapshot((981, 860)),
    )
    assert_true(probe.get("detected") is False, f"normal sidebar service row must not hard-stop: {probe}")


def test_validate_active_send_target_blocks_service_container_wrong_target() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (981, 860), "white")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    service_items = [
        {"text": "<服务号", "confidence": 0.99, "left": 104, "right": 188, "top": 62, "bottom": 92, "center_x": 146, "center_y": 77},
        {"text": "丰巢", "confidence": 0.99, "left": 154, "right": 204, "top": 162, "bottom": 188, "center_x": 179, "center_y": 175},
        {"text": "发送", "confidence": 0.99, "left": 914, "right": 956, "top": 792, "bottom": 822, "center_x": 935, "center_y": 807},
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr_for_active_send_target": sidecar_mod.run_ocr_for_active_send_target,
        "quick_login_like": sidecar_mod.quick_login_like,
        "auxiliary_wechat_shell_like": sidecar_mod.auxiliary_wechat_shell_like,
        "blocking_screen_reason": sidecar_mod.blocking_screen_reason,
    }
    try:
        _register_compat_image_layout(sidecar_mod, screenshot)
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_wechat = lambda *_args, **_kwargs: (screenshot, "service-container.png")
        sidecar_mod.run_ocr_for_active_send_target = lambda *_args, **_kwargs: (list(service_items), "full", None)
        sidecar_mod.quick_login_like = lambda *_args, **_kwargs: False
        sidecar_mod.auxiliary_wechat_shell_like = lambda *_args, **_kwargs: {"detected": False}
        sidecar_mod.blocking_screen_reason = lambda _items: ""
        payload = sidecar_mod.validate_active_send_target(1001, "文件传输助手", exact=True)
        assert_true(payload.get("ok") is False, f"service container should fail validation: {payload}")
        assert_true(payload.get("reason") == "service_container_wrong_target", f"wrong reason: {payload}")
        assert_true(payload.get("state") == "wrong_target_service_container_detected", f"wrong state: {payload}")
        assert_true(sidecar_mod.target_switch_validation_is_hard_stop(payload), f"validation should be hard stop: {payload}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_connector_rpa_priority_and_wxauto_reserve_toggle() -> None:
    class StubConnector(WeChatConnector):
        def __init__(self, *, reserve_enabled: bool, rpa_ok: bool, reserve_ok: bool) -> None:
            super().__init__()
            self._reserve_enabled = reserve_enabled
            self._rpa_ok = rpa_ok
            self._reserve_ok = reserve_ok

        def wxauto4_reserve_enabled(self) -> bool:
            return self._reserve_enabled

        def call_compat_sidecar(self, args, *, allow_failure=False, primary_payload=None, env_overrides=None):  # type: ignore[override]
            if self._rpa_ok:
                return {"ok": True, "online": True, "adapter": "win32_ocr", "state": "stub_rpa_ok"}
            return {"ok": False, "online": False, "adapter": "win32_ocr", "state": "stub_rpa_fail"}

        def call_reserve_sidecar(self, args, *, allow_failure=False, primary_payload=None):  # type: ignore[override]
            if self._reserve_enabled is False:
                return {
                    "ok": False,
                    "online": False,
                    "adapter": "wxauto4",
                    "state": "wxauto4_reserve_disabled",
                }
            if self._reserve_ok:
                return {"ok": True, "online": True, "adapter": "wxauto4", "state": "stub_wxauto_ok"}
            return {"ok": False, "online": False, "adapter": "wxauto4", "state": "stub_wxauto_fail"}

    rpa_primary = StubConnector(reserve_enabled=False, rpa_ok=True, reserve_ok=False)
    rpa_status = rpa_primary.status()
    assert_true(rpa_status["adapter"] == "win32_ocr", f"RPA should be primary adapter: {rpa_status}")

    reserve_disabled = StubConnector(reserve_enabled=False, rpa_ok=False, reserve_ok=True)
    disabled_status = reserve_disabled.status()
    assert_true(
        disabled_status.get("wxauto4_reserve_status", {}).get("state") == "wxauto4_reserve_disabled",
        f"reserve should remain disabled by default: {disabled_status}",
    )

    reserve_enabled = StubConnector(reserve_enabled=True, rpa_ok=False, reserve_ok=True)
    reserve_status = reserve_enabled.status()
    assert_true(reserve_status.get("adapter") == "wxauto4", f"wxauto4 reserve should activate only when enabled: {reserve_status}")


def test_send_verify_handles_split_multiline_messages() -> None:
    expected = "你好，在吗？\n[live-regression:20260523180041:1:1]"
    payload = {
        "messages": [
            {"sender": "unknown", "content": "你好，在吗？"},
            {"sender": "self", "content": "[live-regression:20260523180041:1:1]"},
        ]
    }
    assert_true(
        verify_send_from_messages(payload, expected_text=expected),
        "split multiline messages should be considered verified",
    )


def test_send_verify_tolerates_common_ocr_noise_on_long_self_reply() -> None:
    expected = "哥，10万左右接娃通勤，先看这两台比较合适。大众Polo 4.58万，自动挡，小巧好停，日常市区通勤挺合适。丰田凯美瑞 8.98万，预算内空间更宽敞，接娃家用会更从容些。"
    payload = {
        "messages": [
            {
                "sender": "self",
                "content": "哥，10万左右接娃通勤，先看这两台比较合适。大众Polo4.58万，自动挡，小I巧好停，日常市区通勤挺合适。丰田凯美瑞8.98万，预算内空间更宽,接娃家用会更从容些。",
            }
        ]
    }
    assert_true(
        verify_send_from_messages(payload, expected_text=expected),
        "post-send verification should tolerate common OCR glyph/punctuation noise on long self replies",
    )
    unrelated = {"messages": [{"sender": "self", "content": "这是一条完全无关的短消息"}]}
    assert_true(
        verify_send_from_messages(unrelated, expected_text=expected) is False,
        "OCR-tolerant verification must not accept unrelated content",
    )


def test_blind_send_without_ocr_verification_fallback() -> None:
    send = {
        "ok": True,
        "send_result": {
            "post_send_guard": {"reason": "target_confirm_skipped_no_ocr"},
        },
    }
    messages = {"ok": True, "state": "messages_ocr", "messages": []}
    assert_true(
        blind_send_without_ocr(send, messages),
        "blind send fallback should accept empty-message verification payload",
    )


def test_guarded_send_confirmation_fallback() -> None:
    send = {
        "ok": True,
        "send_result": {
            "ok": True,
            "pre_send_guard": {"ok": True, "reason": "target_confirmed", "confirmation_confidence": "active_title_strict"},
            "post_send_guard": {"ok": True, "reason": "send_window_readable_after_send"},
            "click": {
                "paste": {
                    "ok": True,
                    "confirmed_by": "clipboard_copyback",
                }
            },
        },
    }
    messages = {"ok": True, "state": "messages_ocr", "messages": []}
    assert_true(
        guarded_send_confirmation_fallback(send, messages),
        "guard-confirmed send should allow fallback when OCR replay misses fresh bubble",
    )
    visual_send = {
        "ok": True,
        "send_result": {
            "ok": True,
            "pre_send_guard": {"ok": True, "reason": "target_confirmed", "confirmation_confidence": "active_title_strict"},
            "post_send_guard": {"ok": True, "reason": "send_window_readable_after_send"},
            "click": {
                "paste": {
                    "ok": True,
                    "confirmed_by": "input_area_visual_delta_fast",
                }
            },
        },
    }
    assert_true(
        guarded_send_confirmation_fallback(visual_send, messages),
        "visual-delta fast confirmation should be treated as guarded send confirmation",
    )
    missing_pre_guard = {
        "ok": True,
        "send_result": {
            "ok": True,
            "post_send_guard": {"ok": True, "reason": "target_confirmed"},
            "click": {"paste": {"ok": True, "confirmed_by": "ocr_input_area"}},
        },
    }
    assert_true(
        guarded_send_confirmation_fallback(missing_pre_guard, messages) is False,
        "fast confirmation must require pre-send target confirmation",
    )
    blocked = {"ok": True, "state": "login_window_detected", "messages": []}
    assert_true(
        guarded_send_confirmation_fallback(send, blocked) is False,
        "guard fallback should not pass when login window is detected",
    )


def test_fast_send_confirmation_skips_slow_message_read_when_guard_is_strong() -> None:
    class FastVerifyConnector(WeChatConnector):
        def __init__(self) -> None:
            self.messages_called = 0

        def send_text(self, target: str, text: str, exact: bool = True, *, skip_send_rate_guard: bool = False) -> dict:
            return {
                "ok": True,
                "send_result": {
                    "ok": True,
                    "pre_send_guard": {"ok": True, "reason": "target_confirmed", "confirmation_confidence": "active_title_strict"},
                    "post_send_guard": {"ok": True, "reason": "send_window_readable_after_send"},
                    "click": {"paste": {"ok": True, "confirmed_by": "ocr_input_area"}},
                },
            }

        def get_messages(self, target: str, exact: bool = True, history_load_times: int = 0) -> dict:
            self.messages_called += 1
            return {"ok": True, "state": "messages_ocr", "messages": []}

    previous = os.environ.get("WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION")
    os.environ["WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION"] = "1"
    try:
        connector = FastVerifyConnector()
        result = connector.send_text_and_verify("文件传输助手", "您好")
        assert_true(bool(result.get("verified")), "fast confirmation should verify strong guarded sends")
        assert_true(
            result.get("verification_mode") == "send_guard_confirmed_fast",
            "fast confirmation should be explicitly labeled",
        )
        assert_true(connector.messages_called == 0, "fast confirmation should skip full OCR message read")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION", None)
        else:
            os.environ["WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION"] = previous


def test_invalid_window_handle_is_hard_stop_not_recovery() -> None:
    payload = {
        "ok": False,
        "online": False,
        "state": "win32_ocr_failed",
        "error": "error(1400, 'GetWindowRect', '无效的窗口句柄。')",
    }
    assert_true(
        rpa_payload_has_invalid_window_handle(payload),
        "invalid Win32 hwnd should be classified explicitly",
    )
    assert_true(
        rpa_payload_needs_interactive_confirmation(payload) is False,
        "invalid hwnd should not be treated as a recoverable interactive probe",
    )


def test_daemon_invalid_window_handle_is_hard_stop() -> None:
    payload = {
        "ok": False,
        "online": False,
        "state": "daemon_dispatch_failed",
        "error": "error(1400, 'GetWindowRect', '无效的窗口句柄。')",
    }
    assert_true(
        rpa_payload_has_invalid_window_handle(payload),
        "invalid hwnd surfaced through daemon_dispatch_failed should be classified explicitly",
    )


def test_sidecar_exception_payload_marks_invalid_window_handle() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    payload = sidecar_mod.exception_payload_for_sidecar(
        RuntimeError("error(1400, 'GetWindowRect', '无效的窗口句柄。')"),
        state="daemon_dispatch_failed",
    )
    assert_true(payload.get("ok") is False, f"exception payload should fail: {payload}")
    assert_true(payload.get("reason") == "window_handle_invalid", f"invalid hwnd reason should be explicit: {payload}")
    assert_true(payload.get("risk_stop_recommended") is True, f"invalid hwnd should request hard stop: {payload}")
    assert_true(rpa_payload_has_invalid_window_handle(payload), f"connector should classify sidecar payload: {payload}")


def test_send_text_invalid_window_handle_skips_wxauto4_reserve() -> None:
    class InvalidHwndConnector(WeChatConnector):
        def __init__(self) -> None:
            super().__init__()
            self.reserve_calls = 0

        def call_compat_sidecar(self, args, allow_failure=False, env_overrides=None):  # type: ignore[override]
            return {
                "ok": False,
                "online": False,
                "state": "win32_ocr_failed",
                "error": "error(1400, 'GetWindowRect', '无效的窗口句柄。')",
            }

        def call_reserve_sidecar(self, args, *, allow_failure=False, primary_payload=None):  # type: ignore[override]
            self.reserve_calls += 1
            return {"ok": True, "online": True, "adapter": "wxauto4", "state": "unexpected_reserve_call"}

    connector = InvalidHwndConnector()
    result = connector.send_text("文件传输助手", "您好", exact=True)
    assert_true(result.get("ok") is False, f"invalid hwnd send should fail: {result}")
    assert_true(result.get("risk_stop_recommended") is True, f"invalid hwnd should request hard stop: {result}")
    assert_true(
        result.get("risk_stop_reason") == "win32_invalid_window_handle",
        f"invalid hwnd reason should be explicit: {result}",
    )
    assert_true(connector.reserve_calls == 0, f"wxauto4 reserve should be skipped after hard stop: {result}")
    assert_true(
        result.get("wxauto4_reserve_status", {}).get("state") == "wxauto4_reserve_skipped_due_to_rpa_hard_stop",
        f"reserve skip should be recorded: {result}",
    )


def test_foreign_overlay_capture_filter_and_blind_target_gate() -> None:
    foreign = [
        {"text": "apps/wechat_ai_customer_servic"},
        {"text": "15个文件已更改+1550-351"},
        {"text": "New project"},
    ]
    assert_true(likely_foreign_overlay_capture(foreign), "codex overlay OCR should be recognized as foreign capture")
    old = os.environ.get("WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND")
    os.environ.pop("WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND", None)
    try:
        assert_true(
            allow_blind_target_confirmation("文件传输助手") is False,
            "file transfer blind target confirmation should be disabled by default",
        )
        os.environ["WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND"] = "1"
        assert_true(
            allow_blind_target_confirmation("文件传输助手"),
            "file transfer blind target confirmation should require explicit opt-in",
        )
    finally:
        if old is None:
            os.environ.pop("WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND"] = old
    assert_true(
        allow_blind_target_confirmation("销售丁") is False,
        "non-file-transfer sessions should not allow blind target confirmation",
    )


def test_blind_target_confirmation_uses_sidebar_match_when_title_missing() -> None:
    items = [
        {"text": "文件传输助手", "confidence": 0.99, "left": 156, "right": 272, "top": 130, "bottom": 152, "center_x": 214, "center_y": 141},
        {"text": "周六下午三点到店", "confidence": 0.98, "left": 498, "right": 664, "top": 642, "bottom": 672, "center_x": 581, "center_y": 657},
    ]
    old = os.environ.get("WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND")
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    _register_compat_image_layout(sidecar_mod, screenshot)
    os.environ.pop("WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND", None)
    try:
        default_blocked = blind_target_confirmation_guard(
            target="文件传输助手",
            exact=True,
            ocr_items=items,
            image_size=(980, 860),
            geometry={"width": 980, "height": 860},
            screenshot_path="",
            screenshot=screenshot,
        )
        assert_true(
            bool(default_blocked.get("ok")) is False,
            f"file-transfer blind fallback should be disabled by default: {default_blocked}",
        )
        os.environ["WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND"] = "1"
        guard = blind_target_confirmation_guard(
            target="文件传输助手",
            exact=True,
            ocr_items=items,
            image_size=(980, 860),
            geometry={"width": 980, "height": 860},
            screenshot_path="",
            screenshot=screenshot,
        )
        assert_true(bool(guard.get("ok")), f"file-transfer blind fallback should pass when explicitly enabled: {guard}")
        assert_true(
            guard.get("reason") == "target_confirm_skipped_title_ocr_drift",
            f"fallback reason should be explicit for diagnostics: {guard}",
        )
        assert_true(
            guard.get("confirmation_confidence") == "weak_sidebar_only" and not guard.get("confirmed_target"),
            f"blind fallback must not masquerade as confirmed target: {guard}",
        )
        blocked = blind_target_confirmation_guard(
            target="销售丁",
            exact=True,
            ocr_items=items,
            image_size=(980, 860),
            geometry={"width": 980, "height": 860},
            screenshot_path="",
            screenshot=screenshot,
        )
        assert_true(bool(blocked.get("ok")) is False, f"non-file-transfer target should not use blind fallback: {blocked}")
    finally:
        if old is None:
            os.environ.pop("WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ALLOW_BLIND_FILE_TRANSFER_SEND"] = old


def test_chat_regions_follow_structural_layout_boundaries() -> None:
    current = _compat_layout_snapshot((980, 860))
    chat_header = current["chat_header_bounds"]
    viewport = current["message_viewport_bounds"]
    sidebar_header = current["sidebar_header_bounds"]
    assert_true(chat_header[3] <= viewport[1], f"chat header must end above message viewport: {(chat_header, viewport)}")
    assert_true(chat_header[0] >= sidebar_header[2], f"chat header must start after dynamic sidebar: {(chat_header, sidebar_header)}")


def test_file_transfer_simulated_inbound_fallback() -> None:
    enqueue_simulated_inbound_message(target="文件传输助手", text="回环测试消息")
    payload = {"ok": True, "state": "messages_ocr", "messages": []}
    patched = inject_simulated_inbound_messages(payload, target="文件传输助手")
    messages = patched.get("messages") if isinstance(patched, dict) else []
    assert_true(isinstance(messages, list) and len(messages) == 1, f"loopback fallback should inject one message: {patched}")
    assert_true(messages[0].get("source_adapter") == "win32_loopback", f"injected message should be loopback typed: {messages}")
    enqueue_simulated_inbound_message(target="文件传输助手", text="回环测试消息2")
    with_existing = inject_simulated_inbound_messages(
        {"ok": True, "state": "messages_ocr", "messages": [{"id": "legacy", "content": "旧消息", "sender": "self"}]},
        target="文件传输助手",
    )
    with_existing_messages = with_existing.get("messages") if isinstance(with_existing, dict) else []
    assert_true(
        isinstance(with_existing_messages, list) and len(with_existing_messages) == 2,
        f"loopback fallback should append even when OCR has existing messages: {with_existing}",
    )
    assert_true(
        with_existing_messages[-1].get("source_adapter") == "win32_loopback",
        f"appended fallback should stay loopback typed: {with_existing_messages}",
    )
    untouched = inject_simulated_inbound_messages({"ok": True, "state": "messages_ocr", "messages": []}, target="销售丁")
    assert_true(untouched.get("messages") == [], f"non-file-transfer target should not receive loopback fallback: {untouched}")


def test_fast_confirmation_still_enqueues_file_transfer_loopback() -> None:
    while pop_simulated_inbound_message("文件传输助手") is not None:
        pass

    class FastConfirmConnector(WeChatConnector):
        def __init__(self) -> None:
            super().__init__()
            self.messages_reads = 0

        def send_text(self, target: str, text: str, exact: bool = True, *, skip_send_rate_guard: bool = False) -> dict:
            assert_true(skip_send_rate_guard, "file-transfer loopback should skip the transport rate guard only for simulated inbound")
            return {
                "ok": True,
                "send_result": {
                    "ok": True,
                    "pre_send_guard": {"ok": True, "reason": "target_confirmed", "confirmation_confidence": "active_title_strict"},
                    "post_send_guard": {"ok": True, "reason": "send_window_readable_after_send"},
                    "click": {"paste": {"ok": True, "confirmed_by": "ocr_input_area"}},
                },
            }

        def get_messages(self, target: str, exact: bool = True, **_kwargs) -> dict:
            self.messages_reads += 1
            return {"ok": True, "state": "messages_ocr", "messages": []}

    previous = os.environ.get("WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION")
    try:
        os.environ["WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION"] = "1"
        connector = FastConfirmConnector()
        result = connector.send_text_and_verify(
            "文件传输助手",
            "快速确认回环测试",
            exact=True,
            simulate_inbound_file_transfer=True,
        )
        assert_true(result.get("verified") is True, f"fast confirmation should verify send: {result}")
        assert_true(connector.messages_reads == 0, "fast confirmation should still skip slow message reads")
        patched = inject_simulated_inbound_messages(
            {"ok": True, "state": "messages_ocr", "messages": []},
            target="文件传输助手",
        )
        messages = patched.get("messages") if isinstance(patched, dict) else []
        assert_true(isinstance(messages, list) and len(messages) == 1, f"loopback message should be enqueued: {patched}")
        assert_true(messages[0].get("content") == "快速确认回环测试", f"unexpected loopback content: {messages}")
    finally:
        while pop_simulated_inbound_message("文件传输助手") is not None:
            pass
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION", None)
        else:
            os.environ["WECHAT_WIN32_OCR_FAST_SEND_CONFIRMATION"] = previous


def test_probe_modes_separate_passive_reads_from_active_business_actions() -> None:
    previous = os.environ.get("WECHAT_WIN32_OCR_PASSIVE_PROBE")
    try:
        os.environ["WECHAT_WIN32_OCR_PASSIVE_PROBE"] = "1"
        assert_true(use_passive_probe_mode("status"), "status should support passive probe mode")
        assert_true(use_passive_probe_mode("capabilities"), "capabilities should support passive probe mode")
        assert_true(use_passive_probe_mode("calibration-status"), "calibration status must remain passive")
        assert_true(use_passive_probe_mode("sessions"), "sessions should support passive probe mode")
        for action in (
            "open-chat",
            "messages",
            "voice-transcribe",
            "recover-render",
            "send",
            "add-friend-entry-click-plan-windows",
        ):
            assert_true(
                not use_passive_probe_mode(action),
                f"{action} must activate the calibrated WeChat HWND before its first UI action",
            )
        assert_true(not use_passive_probe_mode("normalize-window"), "startup normalization remains the only interactive window action")
        os.environ["WECHAT_WIN32_OCR_PASSIVE_PROBE"] = "0"
        assert_true(use_passive_probe_mode("status"), "status must remain passive even when a stale env override is present")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_PASSIVE_PROBE", None)
        else:
            os.environ["WECHAT_WIN32_OCR_PASSIVE_PROBE"] = previous


def test_low_disturbance_read_and_action_budget_defaults() -> None:
    previous_scroll = os.environ.get("WECHAT_WIN32_OCR_SCROLL_TO_LATEST_BEFORE_READ")
    previous_budget = os.environ.get("WECHAT_WIN32_OCR_UI_ACTION_BUDGET_ENABLED")
    try:
        os.environ.pop("WECHAT_WIN32_OCR_SCROLL_TO_LATEST_BEFORE_READ", None)
        assert_true(
            scroll_to_latest_before_read_enabled() is False,
            "message reads should not scroll to latest before every capture by default",
        )
        os.environ["WECHAT_WIN32_OCR_SCROLL_TO_LATEST_BEFORE_READ"] = "1"
        assert_true(scroll_to_latest_before_read_enabled() is True, "explicit env override should keep compatibility")
        os.environ["WECHAT_WIN32_OCR_UI_ACTION_BUDGET_ENABLED"] = "0"
        decision = active_ui_action_budget_decision(action="unit_test", reserve=False)
        assert_true(decision.get("ok") is True and decision.get("enabled") is False, "UI action budget should be disable-able for diagnostics")
    finally:
        if previous_scroll is None:
            os.environ.pop("WECHAT_WIN32_OCR_SCROLL_TO_LATEST_BEFORE_READ", None)
        else:
            os.environ["WECHAT_WIN32_OCR_SCROLL_TO_LATEST_BEFORE_READ"] = previous_scroll
        if previous_budget is None:
            os.environ.pop("WECHAT_WIN32_OCR_UI_ACTION_BUDGET_ENABLED", None)
        else:
            os.environ["WECHAT_WIN32_OCR_UI_ACTION_BUDGET_ENABLED"] = previous_budget


def test_rpa_action_pacing_covers_keyboard_mouse_and_window_image_clicks() -> None:
    source_path = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr_sidecar.py"
    source = source_path.read_text(encoding="utf-8")
    assert_true(
        "def coordinate_rpa_action" in source,
        "RPA should have one shared action pacing coordinator",
    )
    assert_true(
        "WECHAT_WIN32_OCR_UI_ACTION_KIND_SWITCH_GAP_MS" in source
        and "WECHAT_WIN32_OCR_UI_ACTION_NEAR_POINT_GAP_MS" in source,
        "RPA action pacing should expose kind-switch and near-point repeat controls",
    )
    image_click_body = source[source.find("def human_window_image_click") : source.find("def client_to_screen")]
    assert_true(
        "_map_window_image_target" in image_click_body
        and "layout_snapshot_id" in image_click_body,
        "window-image clicks should pass through the current layout snapshot coordinate mapper",
    )
    key_body = source[source.find("def key_press") : source.find("def is_wechat_main_window")]
    hotkey_body = source[source.find("def hotkey") : source.find("def key_press")]
    sendinput_body = source[source.find("def sendinput_unicode_unit") : source.find("def type_text_with_sendinput_unicode")]
    assert_true("coordinate_rpa_action" in key_body, "single key presses should be paced")
    assert_true("coordinate_rpa_action" in hotkey_body, "hotkeys should be paced")
    assert_true("coordinate_rpa_action" in sendinput_body, "SendInput unicode units should be paced")
    budget_body = source[source.find("def active_ui_action_budget_decision") : source.find("def record_ui_action")]
    assert_true(
        "metadata" in budget_body and "coordinate_rpa_action" in budget_body,
        "UI action budget should coordinate pacing with point metadata",
    )


def test_passive_probe_window_discovery_is_non_interactive() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_probe = sidecar_mod.probe_wechat_windows
    original_focus = sidecar_mod.focus_wechat_window
    original_restore = sidecar_mod.restore_wechat_window
    calls = {"focus": 0, "restore": 0}
    try:
        def fake_probe():
            return {
                "visible_main_windows": [{"hwnd": 1}],
                "windows": [{"hwnd": 1}],
            }

        def fake_focus(_probe):
            calls["focus"] += 1
            return {"hwnd": 1}

        def fake_restore(_probe):
            calls["restore"] += 1
            return {"hwnd": 1}

        sidecar_mod.probe_wechat_windows = fake_probe
        sidecar_mod.focus_wechat_window = fake_focus
        sidecar_mod.restore_wechat_window = fake_restore

        passive_probe = ensure_visible_wechat_window(interactive=False)
        active_probe = ensure_visible_wechat_window(interactive=True)
        assert_true(bool(passive_probe.get("visible_main_windows")), f"passive probe should still discover windows: {passive_probe}")
        assert_true(bool(active_probe.get("visible_main_windows")), f"interactive probe should discover windows: {active_probe}")
        assert_true(calls["focus"] == 1, f"focus should be skipped for passive and called once for interactive: {calls}")
        assert_true(calls["restore"] == 0, f"restore should not run when visible window exists: {calls}")
    finally:
        sidecar_mod.probe_wechat_windows = original_probe
        sidecar_mod.focus_wechat_window = original_focus
        sidecar_mod.restore_wechat_window = original_restore


def test_interactive_probe_restores_offscreen_visible_window() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "probe_wechat_windows": sidecar_mod.probe_wechat_windows,
        "focus_wechat_window": sidecar_mod.focus_wechat_window,
        "restore_wechat_window": sidecar_mod.restore_wechat_window,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "time_sleep": sidecar_mod.time.sleep,
    }
    calls = {"probe": 0, "focus": 0, "restore": 0}

    def fake_probe():
        calls["probe"] += 1
        if calls["probe"] == 1:
            return {
                "windows": [{"hwnd": 1001, "title": "微信"}],
                "visible_main_windows": [{"hwnd": 1001, "title": "微信"}],
            }
        return {
            "windows": [{"hwnd": 1002, "title": "微信"}],
            "visible_main_windows": [{"hwnd": 1002, "title": "微信"}],
        }

    def fake_get_window_geometry(hwnd):
        if int(hwnd) == 1001:
            return {"left": -32000, "top": -32000, "right": -31801, "bottom": -31966, "width": 199, "height": 34}
        return {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}

    def fake_focus(probe):
        calls["focus"] += 1
        return dict((probe.get("visible_main_windows") or [{}])[0])

    def fake_restore(_probe):
        calls["restore"] += 1
        return {"hwnd": 1001, "title": "微信"}

    try:
        sidecar_mod.probe_wechat_windows = fake_probe
        sidecar_mod.get_window_geometry = fake_get_window_geometry
        sidecar_mod.focus_wechat_window = fake_focus
        sidecar_mod.restore_wechat_window = fake_restore
        sidecar_mod.time.sleep = lambda *_args, **_kwargs: None
        probe = ensure_visible_wechat_window(interactive=True)
        assert_true(calls["restore"] == 1, f"offscreen visible window should trigger restore: {calls}")
        assert_true(calls["focus"] == 1, f"restored window should be focused: {calls}")
        assert_true(
            int((probe.get("visible_main_windows") or [{}])[0].get("hwnd") or 0) == 1002,
            f"probe should refresh after restore: {probe}",
        )
    finally:
        sidecar_mod.probe_wechat_windows = originals["probe_wechat_windows"]
        sidecar_mod.focus_wechat_window = originals["focus_wechat_window"]
        sidecar_mod.restore_wechat_window = originals["restore_wechat_window"]
        sidecar_mod.get_window_geometry = originals["get_window_geometry"]
        sidecar_mod.time.sleep = originals["time_sleep"]


def test_capture_geometry_guard_and_window_selection() -> None:
    bad_geometry = {"left": -32000, "top": -32000, "width": 199, "height": 34}
    good_geometry = {"left": 0, "top": 0, "width": 980, "height": 860}
    bad_check = validate_capture_geometry(bad_geometry)
    good_check = validate_capture_geometry(good_geometry)
    assert_true(bad_check.get("ok") is False, f"offscreen/tiny geometry should be rejected: {bad_check}")
    assert_true(good_check.get("ok") is True, f"normal geometry should pass capture guard: {good_check}")

    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_get_window_geometry = sidecar_mod.get_window_geometry
    try:
        geometry_map = {
            1001: {"left": -32000, "top": -32000, "width": 199, "height": 34},
            1002: {"left": 0, "top": 0, "width": 980, "height": 860},
        }

        def fake_get_window_geometry(hwnd):
            return geometry_map.get(int(hwnd), {"left": 0, "top": 0, "width": 0, "height": 0})

        sidecar_mod.get_window_geometry = fake_get_window_geometry
        selected = select_primary_visible_main_window(
            {
                "visible_main_windows": [
                    {"hwnd": 1001, "title": "微信"},
                    {"hwnd": 1002, "title": "微信"},
                ]
            }
        )
        assert_true(int((selected or {}).get("hwnd") or 0) == 1002, f"selection should prefer healthy window geometry: {selected}")
    finally:
        sidecar_mod.get_window_geometry = original_get_window_geometry


def test_window_selection_prefers_real_wechat_title_over_weixin_shell() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_get_window_geometry = sidecar_mod.get_window_geometry
    original_activate = sidecar_mod.activate_window
    original_foreground_match = sidecar_mod.foreground_window_matches_target
    calls: list[int] = []
    try:
        sidecar_mod.get_window_geometry = lambda hwnd: {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
        sidecar_mod.activate_window = lambda hwnd: calls.append(int(hwnd))
        sidecar_mod.foreground_window_matches_target = lambda hwnd: {
            "ok": True,
            "reason": "foreground_matches_target",
            "hwnd": int(hwnd or 0),
            "foreground_hwnd": int(hwnd or 0),
        }
        probe = {
            "windows": [
                {"hwnd": 1001, "title": "Weixin", "class_name": "Qt51514QWindowIcon", "visible": True},
                {"hwnd": 1002, "title": "微信", "class_name": "Qt51514QWindowIcon", "visible": True},
            ],
            "visible_main_windows": [
                {"hwnd": 1001, "title": "Weixin", "class_name": "Qt51514QWindowIcon", "visible": True},
                {"hwnd": 1002, "title": "微信", "class_name": "Qt51514QWindowIcon", "visible": True},
            ],
        }
        selected = select_primary_visible_main_window(probe)
        assert_true(int((selected or {}).get("hwnd") or 0) == 1002, f"should prefer real 微信 window: {selected}")
        focused = sidecar_mod.focus_wechat_window(probe)
        assert_true(int((focused or {}).get("hwnd") or 0) == 1002, f"focus should use selected real window: {focused}")
        restored = sidecar_mod.restore_wechat_window(probe)
        assert_true(int((restored or {}).get("hwnd") or 0) == 1002, f"restore should prefer real window: {restored}")
        assert_true(calls == [1002, 1002], f"unexpected activation calls: {calls}")
    finally:
        sidecar_mod.get_window_geometry = original_get_window_geometry
        sidecar_mod.activate_window = original_activate
        sidecar_mod.foreground_window_matches_target = original_foreground_match


def test_window_selection_prefers_large_actionable_window_over_quick_login_title() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_get_window_geometry = sidecar_mod.get_window_geometry
    previous_probe = os.environ.get("WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE")
    try:
        os.environ["WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE"] = "0"
        geometry_map = {
            1001: {"left": 775, "top": 331, "right": 1143, "bottom": 815, "width": 368, "height": 484},
            1002: {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860},
        }
        sidecar_mod.get_window_geometry = lambda hwnd: geometry_map[int(hwnd)]
        selected = select_primary_visible_main_window(
            {
                "visible_main_windows": [
                    {"hwnd": 1001, "title": "微信", "class_name": "Qt51514QWindowIcon", "visible": True},
                    {"hwnd": 1002, "title": "Weixin", "class_name": "Qt51514QWindowIcon", "visible": True},
                ]
            }
        )
        assert_true(
            int((selected or {}).get("hwnd") or 0) == 1002,
            f"selection should prefer large actionable main window over small quick-login/title window: {selected}",
        )
    finally:
        if previous_probe is None:
            os.environ.pop("WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE", None)
        else:
            os.environ["WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE"] = previous_probe
        sidecar_mod.get_window_geometry = original_get_window_geometry


def test_window_selection_prefers_readable_window_over_larger_blank_window() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_get_window_geometry = sidecar_mod.get_window_geometry
    original_capture = sidecar_mod.capture_wechat
    original_run_ocr = sidecar_mod.run_ocr
    previous_probe = os.environ.get("WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE")
    try:
        os.environ["WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE"] = "1"
        geometry_map = {
            1001: {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860},
            1002: {"left": 0, "top": 0, "right": 785, "bottom": 688, "width": 785, "height": 688},
        }
        blank = Image.new("RGB", (981, 860), color=(255, 255, 255))
        ImageDraw.Draw(blank).rectangle((0, 0, 980, 859), outline=(118, 118, 118), width=8)
        chat = Image.new("RGB", (785, 688), color=(245, 245, 245))

        sidecar_mod.get_window_geometry = lambda hwnd: geometry_map[int(hwnd)]
        sidecar_mod.capture_wechat = lambda hwnd, artifact_dir=None, label="window_select_probe": (
            blank if int(hwnd) == 1001 else chat,
            f"{hwnd}.png",
        )
        sidecar_mod.run_ocr = lambda image: [] if image is blank else [
            {"text": "Q搜索", "left": 100, "right": 170, "top": 60, "bottom": 84},
            {"text": "文件传输助手", "left": 155, "right": 260, "top": 118, "bottom": 140},
            {"text": "发送", "left": 710, "right": 752, "top": 638, "bottom": 664},
        ]
        selected = select_primary_visible_main_window(
            {
                "visible_main_windows": [
                    {"hwnd": 1001, "title": "微信", "class_name": "Qt51514QWindowIcon", "visible": True},
                    {"hwnd": 1002, "title": "微信", "class_name": "Qt51514QWindowIcon", "visible": True},
                ]
            }
        )
        assert_true(
            int((selected or {}).get("hwnd") or 0) == 1002,
            f"selection should prefer readable chat surface over larger blank render: {selected}",
        )
        assert_true(
            int((selected or {}).get("content_health_score") or 0) > 0,
            f"readable selected window should expose positive content health score: {selected}",
        )
    finally:
        if previous_probe is None:
            os.environ.pop("WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE", None)
        else:
            os.environ["WECHAT_WIN32_OCR_MULTI_WINDOW_CONTENT_PROBE"] = previous_probe
        sidecar_mod.get_window_geometry = original_get_window_geometry
        sidecar_mod.capture_wechat = original_capture
        sidecar_mod.run_ocr = original_run_ocr


def test_dismiss_blank_foreground_minimizes_only_blank_wechat_window() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    blank = Image.new("RGB", (785, 688), color=(255, 255, 255))
    originals = {
        "win32gui": sidecar_mod.win32gui,
        "win32process": sidecar_mod.win32process,
        "process_executable_path": sidecar_mod.process_executable_path,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "ensure_left_button_released": sidecar_mod.ensure_left_button_released,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    calls: list[tuple[int, int]] = []

    class FakeGui:
        @staticmethod
        def GetForegroundWindow():
            return 1001

        @staticmethod
        def ShowWindow(hwnd, command):
            calls.append((int(hwnd), int(command)))

    class FakeProcess:
        @staticmethod
        def GetWindowThreadProcessId(hwnd):
            return (1, 28280)

    try:
        sidecar_mod.win32gui = FakeGui
        sidecar_mod.win32process = FakeProcess
        sidecar_mod.process_executable_path = lambda pid: "D:\\Program Files\\Tencent\\WeChat\\Weixin.exe"
        sidecar_mod.get_window_geometry = lambda hwnd: {"left": 0, "top": 0, "right": 785, "bottom": 688, "width": 785, "height": 688}
        sidecar_mod.capture_wechat = lambda hwnd, artifact_dir=None, label="foreground_blank_dismissal_probe": (blank, "blank.png")
        sidecar_mod.run_ocr = lambda image: []
        sidecar_mod.ensure_left_button_released = lambda: None
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0
        result = sidecar_mod.dismiss_blank_foreground_window_before_activation(1002)
        assert_true(result.get("attempted") is True and result.get("ok") is True, f"blank foreground should be dismissed: {result}")
        assert_true(calls == [(1001, sidecar_mod.win32con.SW_MINIMIZE)], f"blank foreground should be minimized once: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_auxiliary_wechat_shell_is_blocked() -> None:
    shell = auxiliary_wechat_shell_like([{"text": "Weixin"}], geometry={"width": 784, "height": 688})
    assert_true(shell.get("detected") is True, f"title-only shell should be blocked: {shell}")
    chat = auxiliary_wechat_shell_like(
        [{"text": "文件传输助手"}, {"text": "Q搜索"}, {"text": "您好"}],
        geometry={"width": 784, "height": 688},
    )
    assert_true(chat.get("detected") is False, f"real chat surface should pass: {chat}")


def test_normalize_wechat_window_uses_current_monitor_work_area_and_dpi_bucket() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    if not hasattr(sidecar_mod.ctypes, "windll"):
        return
    original_get_window_geometry = sidecar_mod.get_window_geometry
    original_get_window_client_geometry = sidecar_mod.get_window_client_geometry
    original_win32gui = sidecar_mod.win32gui
    if sidecar_mod.win32gui is None:
        sidecar_mod.win32gui = types.SimpleNamespace(MoveWindow=lambda *_args, **_kwargs: None)
    original_move_window = sidecar_mod.win32gui.MoveWindow
    original_windll = sidecar_mod.ctypes.windll
    previous_fixed_origin = os.environ.get("WECHAT_WIN32_OCR_WINDOW_FIXED_ORIGIN")
    geometry_state = {"left": -180, "top": 80, "right": 800, "bottom": 940, "width": 980, "height": 860}
    calls: list[tuple[int, int, int, int]] = []

    class FakeUser32:
        @staticmethod
        def MonitorFromWindow(_hwnd: int, _flags: int) -> int:
            return 77

        @staticmethod
        def GetMonitorInfoW(_monitor: int, info_pointer: Any) -> int:
            info = info_pointer._obj
            info.rcWork.left = 0
            info.rcWork.top = 0
            info.rcWork.right = 1920
            info.rcWork.bottom = 1200
            return 1

    class FakeWindll:
        user32 = FakeUser32()

    def fake_get_window_geometry(_hwnd: int) -> dict[str, int]:
        return dict(geometry_state)

    def fake_get_window_client_geometry(_hwnd: int) -> dict[str, int]:
        return {
            "left": int(geometry_state["left"]),
            "top": int(geometry_state["top"]),
            "right": int(geometry_state["right"]),
            "bottom": int(geometry_state["bottom"]),
            "width": int(geometry_state["width"]),
            "height": int(geometry_state["height"]),
        }

    def fake_move_window(_hwnd: int, left: int, top: int, width: int, height: int, _repaint: bool) -> None:
        calls.append((left, top, width, height))
        geometry_state.update(
            {
                "left": left,
                "top": top,
                "right": left + width,
                "bottom": top + height,
                "width": width,
                "height": height,
            }
        )

    try:
        os.environ.pop("WECHAT_WIN32_OCR_WINDOW_FIXED_ORIGIN", None)
        sidecar_mod.get_window_geometry = fake_get_window_geometry
        sidecar_mod.get_window_client_geometry = fake_get_window_client_geometry
        sidecar_mod.win32gui.MoveWindow = fake_move_window
        sidecar_mod.ctypes.windll = FakeWindll()
        result = normalize_wechat_window(1001)
        assert_true(result.get("ok") is True, f"normalization should pass: {result}")
        assert_true(result.get("applied") is True, f"offscreen same-size window must be moved: {result}")
        assert_true(calls == [(12, 12, 800, 852)], f"unexpected move call: {calls}")
        assert_true((result.get("after") or {}).get("left") == 12, f"window should use monitor-safe left margin: {result}")
        assert_true((result.get("after") or {}).get("top") == 12, f"window should use monitor-safe top margin: {result}")
        assert_true((result.get("work_area") or {}).get("source") == "MonitorFromWindow_GetMonitorInfoW", f"window must use its current monitor work area: {result}")
    finally:
        if previous_fixed_origin is None:
            os.environ.pop("WECHAT_WIN32_OCR_WINDOW_FIXED_ORIGIN", None)
        else:
            os.environ["WECHAT_WIN32_OCR_WINDOW_FIXED_ORIGIN"] = previous_fixed_origin
        sidecar_mod.get_window_geometry = original_get_window_geometry
        sidecar_mod.get_window_client_geometry = original_get_window_client_geometry
        sidecar_mod.win32gui.MoveWindow = original_move_window
        sidecar_mod.win32gui = original_win32gui
        sidecar_mod.ctypes.windll = original_windll


def test_capabilities_success_exposes_top_level_geometry() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    screenshot = Image.new("RGB", (980, 860), "white")
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_capture_geometry": sidecar_mod.validate_capture_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "quick_login_like": sidecar_mod.quick_login_like,
        "detect_blank_render": sidecar_mod.detect_blank_render,
        "blocking_screen_reason": sidecar_mod.blocking_screen_reason,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "inspect_uia_send_capability": sidecar_mod.inspect_uia_send_capability,
    }
    try:
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.validate_capture_geometry = lambda current: {"ok": True, "reason": "capture_geometry_ok", "geometry": current}
        sidecar_mod.capture_wechat = lambda hwnd, artifact_dir=None, label="capabilities": (screenshot, "capabilities.png")
        sidecar_mod.run_ocr = lambda image: [{"text": "文件传输助手", "left": 100, "top": 100, "right": 240, "bottom": 130}]
        sidecar_mod.quick_login_like = lambda items, geometry=None: False
        sidecar_mod.detect_blank_render = lambda image, items, geometry=None: {"detected": False}
        sidecar_mod.blocking_screen_reason = lambda items: ""
        sidecar_mod.validate_send_geometry = lambda current: {"ok": True, "reason": "geometry_ok", "geometry": current}
        sidecar_mod.inspect_uia_send_capability = lambda hwnd, current: {"ok": False, "reason": "uia_unavailable"}
        payload = capabilities_payload(1001, {"passive_probe": True}, artifact_dir=None)
        assert_true(payload.get("ok") is True, f"capabilities should pass: {payload}")
        assert_true(payload.get("geometry") == geometry, f"success payload should expose geometry: {payload}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_blank_render_detection_for_empty_white_capture() -> None:
    screenshot = Image.new("RGB", (980, 860), color=(255, 255, 255))
    detected = detect_blank_render(screenshot, [], geometry={"width": 980, "height": 860})
    assert_true(detected.get("detected") is True, f"blank render should be detected for pure white capture: {detected}")
    assert_true(detected.get("reason") == "blank_white_like", f"unexpected blank reason: {detected}")
    not_detected_with_ocr = detect_blank_render(
        screenshot,
        [{"text": "微信", "left": 12, "top": 8, "right": 58, "bottom": 26}],
        geometry={"width": 980, "height": 860},
    )
    assert_true(
        not_detected_with_ocr.get("detected") is False,
        f"blank render should not trigger when OCR sees visible text: {not_detected_with_ocr}",
    )


def test_blank_render_detection_for_bordered_white_capture() -> None:
    screenshot = Image.new("RGB", (981, 860), color=(255, 255, 255))
    draw = ImageDraw.Draw(screenshot)
    draw.rectangle((0, 0, 980, 859), outline=(118, 118, 118), width=8)
    detected = detect_blank_render(screenshot, [], geometry={"width": 981, "height": 860})
    assert_true(
        detected.get("detected") is True,
        f"bordered white render stall should be detected even when border raises stddev: {detected}",
    )
    assert_true(
        detected.get("reason") == "blank_bordered_white_like",
        f"bordered blank render reason should be explicit: {detected}",
    )


def test_send_guard_blocks_blank_render_before_file_transfer_blind_send() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    screenshot = Image.new("RGB", (980, 860), color=(255, 255, 255))
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
    }
    try:
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.validate_send_geometry = lambda current: {"ok": True, "reason": "geometry_ok", "geometry": current}
        sidecar_mod.capture_wechat = lambda hwnd, artifact_dir=None, label="send_guard": (screenshot, "blank.png")
        sidecar_mod.run_ocr = lambda image: []
        guard = validate_active_send_target(1001, "文件传输助手", exact=True)
        assert_true(guard.get("ok") is False, f"blank render must block blind file-transfer send: {guard}")
        assert_true(guard.get("reason") == "blank_render", f"blank render reason should be explicit: {guard}")
        assert_true("blind_send" not in guard, f"blank render should not be marked as blind-send-safe: {guard}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_humanized_chunk_text_and_settings() -> None:
    previous = {
        name: os.environ.get(name)
        for name in (
            "WECHAT_WIN32_OCR_HUMANIZED_INPUT_ENABLED",
            "WECHAT_WIN32_OCR_HUMANIZED_INPUT_METHOD",
            "WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHUNK_MIN_CHARS",
            "WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHUNK_MAX_CHARS",
            "WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHAR_DELAY_MIN_MS",
            "WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHAR_DELAY_MAX_MS",
            "WECHAT_WIN32_OCR_HUMANIZED_TYPING_TYPO_PROBABILITY",
        )
    }
    try:
        os.environ["WECHAT_WIN32_OCR_HUMANIZED_INPUT_ENABLED"] = "1"
        os.environ["WECHAT_WIN32_OCR_HUMANIZED_INPUT_METHOD"] = "clipboard_chunks"
        os.environ["WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHUNK_MIN_CHARS"] = "3"
        os.environ["WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHUNK_MAX_CHARS"] = "3"
        os.environ["WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHAR_DELAY_MIN_MS"] = "0"
        os.environ["WECHAT_WIN32_OCR_HUMANIZED_TYPING_CHAR_DELAY_MAX_MS"] = "0"
        os.environ["WECHAT_WIN32_OCR_HUMANIZED_TYPING_TYPO_PROBABILITY"] = "0"
        settings = humanized_input_settings()
        assert_true(settings.get("enabled") is True, f"humanized input should be enabled: {settings}")
        assert_true(settings.get("method") == "clipboard_chunks", f"method should be parsed: {settings}")
        chunks = humanized_chunk_text("abcdefghij", min_chars=3, max_chars=3)
        assert_true(chunks == ["abc", "def", "ghi", "j"], f"chunking should be deterministic under fixed size: {chunks}")
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def test_adaptive_humanized_input_speed_profiles() -> None:
    base = {
        "enabled": True,
        "method": "sendinput_unicode",
        "chunk_min_chars": 2,
        "chunk_max_chars": 6,
        "char_delay_min_ms": 50,
        "char_delay_max_ms": 180,
        "micro_pause_every_chars": 18,
        "micro_pause_min_ms": 220,
        "micro_pause_max_ms": 650,
        "typo_probability": 0.22,
        "typo_max": 1,
        "send_pre_delay_min_ms": 280,
        "send_pre_delay_max_ms": 1300,
        "send_post_input_delay_min_ms": 120,
        "send_post_input_delay_max_ms": 460,
        "adaptive_speed_enabled": True,
    }
    short = adapt_humanized_input_settings(base, "这台车今天能看吗？")
    assert_true(short.get("speed_profile") == "short_natural", f"short reply should use natural profile: {short}")
    assert_true(5 <= int(short.get("chunk_min_chars") or 0) <= 12, f"short chunks should remain human-sized: {short}")
    assert_true(28 <= int(short.get("char_delay_min_ms") or 0) <= 125, f"short char delay should not be superhuman: {short}")
    assert_true(18 <= int(short.get("micro_pause_every_chars") or 0) <= 60, f"short pauses should remain natural: {short}")
    assert_true(
        int(short.get("send_post_input_delay_min_ms") or 0) >= 120,
        f"short profile should keep a non-zero post-input pause: {short}",
    )
    assert_true(
        int(short.get("send_post_input_delay_max_ms") or 0) == 300,
        f"short profile should not inherit overly wide default post-input pause: {short}",
    )

    long_text = "这边先帮您确认几个点。" * 40
    long_profile = adapt_humanized_input_settings(base, long_text)
    assert_true(long_profile.get("speed_profile") == "long_natural_capped", f"long reply should use natural capped profile: {long_profile}")
    assert_true(int(long_profile.get("chunk_max_chars") or 0) <= 12, f"long chunks should remain bounded: {long_profile}")
    assert_true(28 <= int(long_profile.get("char_delay_min_ms") or 0) <= 95, f"long char delay should stay human-like: {long_profile}")

    disabled = dict(base)
    disabled["adaptive_speed_enabled"] = False
    unchanged = adapt_humanized_input_settings(disabled, "这台车今天能看吗？")
    assert_true(unchanged.get("speed_profile") is None, f"disabled adaptive profile should not mutate speed: {unchanged}")


def test_adaptive_humanized_input_clamps_live_wide_waits_by_profile() -> None:
    live_wide = {
        "enabled": True,
        "method": "sendinput_unicode",
        "chunk_min_chars": 2,
        "chunk_max_chars": 7,
        "char_delay_min_ms": 45,
        "char_delay_max_ms": 145,
        "micro_pause_every_chars": 18,
        "micro_pause_min_ms": 180,
        "micro_pause_max_ms": 480,
        "typo_probability": 0.12,
        "typo_max": 1,
        "send_pre_delay_min_ms": 500,
        "send_pre_delay_max_ms": 1300,
        "send_post_input_delay_min_ms": 450,
        "send_post_input_delay_max_ms": 1200,
        "send_trigger_delay_min_ms": 720,
        "send_trigger_delay_max_ms": 2100,
        "send_after_trigger_delay_min_ms": 420,
        "send_after_trigger_delay_max_ms": 1250,
        "adaptive_speed_enabled": True,
    }
    short = adapt_humanized_input_settings(live_wide, "你好呀，有什么可以帮您的吗？")
    assert_true(short.get("speed_profile") == "short_natural", f"short reply should use short profile: {short}")
    assert_true(short.get("send_post_input_delay_min_ms") == 140, f"short post-input min should be profiled: {short}")
    assert_true(short.get("send_post_input_delay_max_ms") == 300, f"short post-input max should be profiled: {short}")
    assert_true(short.get("send_trigger_delay_min_ms") == 360, f"short trigger min should be profiled: {short}")
    assert_true(short.get("send_trigger_delay_max_ms") == 1050, f"short trigger max should be profiled: {short}")
    assert_true(short.get("send_after_trigger_delay_min_ms") == 180, f"short after-trigger min should be profiled: {short}")
    assert_true(short.get("send_after_trigger_delay_max_ms") == 520, f"short after-trigger max should be profiled: {short}")

    long_profile = adapt_humanized_input_settings(live_wide, "这边先帮您确认几个点。" * 40)
    assert_true(long_profile.get("speed_profile") == "long_natural_capped", f"long reply should use long profile: {long_profile}")
    assert_true(long_profile.get("send_trigger_delay_max_ms") == 1600, f"long trigger window should stay wider: {long_profile}")


def test_sendinput_unicode_text_entry_helpers() -> None:
    settings = {
        "chunk_min_chars": 2,
        "chunk_max_chars": 2,
        "char_delay_min_ms": 0,
        "char_delay_max_ms": 0,
        "micro_pause_every_chars": 0,
        "micro_pause_min_ms": 0,
        "micro_pause_max_ms": 0,
        "typo_probability": 0.0,
        "typo_max": 0,
    }
    sent_units: list[int] = []
    result = type_text_with_sendinput_unicode("你\n好AB", settings, send_unit_func=sent_units.append)
    expected_text = "你 好AB"
    assert_true(result.get("ok") is True, f"sendinput unicode helper should succeed: {result}")
    assert_true(result.get("method") == "sendinput_unicode", f"method should be explicit: {result}")
    assert_true(result.get("normalized_newlines") is True, f"newlines should be normalized: {result}")
    assert_true(sent_units == sendinput_utf16_units(expected_text), f"typed utf16 units should match: {sent_units}")
    assert_true(sendinput_safe_text("a\r\nb\t c") == "a b c", "sendinput text should avoid accidental line-send")


def test_sendinput_unicode_aborts_when_window_guard_fails() -> None:
    settings = {
        "chunk_min_chars": 2,
        "chunk_max_chars": 2,
        "char_delay_min_ms": 0,
        "char_delay_max_ms": 0,
        "micro_pause_every_chars": 0,
        "micro_pause_min_ms": 0,
        "micro_pause_max_ms": 0,
        "typo_probability": 0.0,
        "typo_max": 0,
    }
    sent_units: list[int] = []
    calls = {"count": 0}

    def guard() -> dict[str, object]:
        calls["count"] += 1
        if calls["count"] >= 2:
            return {"ok": False, "reason": "unit_window_lost"}
        return {"ok": True}

    result = type_text_with_sendinput_unicode(
        "ABCDEFGH",
        settings,
        send_unit_func=sent_units.append,
        window_guard_func=guard,
    )
    assert_true(result.get("ok") is False, f"typing should abort on window loss: {result}")
    assert_true(result.get("reason") == "window_lost_during_sendinput", f"abort reason should be explicit: {result}")
    assert_true(len(sent_units) == 0, f"no unit should be typed after an immediate focus guard failure: {sent_units}")


def test_send_trigger_mode_defaults_to_enter_only() -> None:
    assert_true(normalize_send_trigger_mode(None) == "enter_only", "formal send should use the operator-configured Enter trigger")
    assert_true(normalize_send_trigger_mode("click_only") == "enter_only", "legacy click mode must migrate to Enter")
    assert_true(normalize_send_trigger_mode("enter_then_click") == "enter_only", "legacy dual trigger should migrate to Enter only")
    assert_true(normalize_send_trigger_mode("bad") == "enter_only", "bad trigger mode should fall back to Enter")


def test_safe_send_trigger_persists_journal_before_enter() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    original_win32api = sidecar_mod.win32api
    if sidecar_mod.win32api is None:
        sidecar_mod.win32api = types.SimpleNamespace(keybd_event=lambda *_args: None)
    originals = {
        "humanized_sleep_ms": sidecar_mod.humanized_sleep_ms,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
        "coordinate_rpa_action": sidecar_mod.coordinate_rpa_action,
        "ensure_left_button_released": sidecar_mod.ensure_left_button_released,
        "keybd_event": sidecar_mod.win32api.keybd_event,
        "key_press": sidecar_mod.key_press,
        "human_client_click": sidecar_mod.human_client_click,
    }
    calls = {"sleep": [], "action": [], "key": [], "release": 0, "click": 0, "journal": 0}
    try:
        sidecar_mod.humanized_sleep_ms = lambda low, high: calls["sleep"].append((int(low), int(high))) or 0.0
        sidecar_mod.humanized_action_sleep = lambda low, high=None: calls["sleep"].append((int(low), int(high or low))) or 0.0
        sidecar_mod.coordinate_rpa_action = lambda action, metadata=None: calls["action"].append((action, metadata or {})) or {"ok": True}
        sidecar_mod.ensure_left_button_released = lambda: calls.__setitem__("release", calls["release"] + 1)
        sidecar_mod.win32api.keybd_event = lambda key, *_args: calls["key"].append(int(key))
        sidecar_mod.key_press = lambda key: calls["key"].append(int(key))
        sidecar_mod.human_client_click = lambda *_args, **_kwargs: calls.__setitem__("click", calls["click"] + 1)
        result = safe_send_trigger(
            1001,
            trigger_mode="enter_only",
            settings={
                "enabled": True,
                "send_trigger_delay_min_ms": 520,
                "send_trigger_delay_max_ms": 1500,
                "send_after_trigger_delay_min_ms": 260,
                "send_after_trigger_delay_max_ms": 820,
            },
            focus_guard_func=lambda: {"ok": True, "reason": "window_valid"},
            before_physical_trigger=lambda: calls.__setitem__("journal", calls["journal"] + 1),
        )
        assert_true(result.get("ok") is True, f"Enter send should run: {result}")
        assert_true(calls["click"] == 0, f"Enter path must not click the send button: {calls}")
        assert_true(calls["journal"] == 1, f"journal must persist before Enter: {calls}")
        assert_true(calls["key"] == [sidecar_mod.win32con.VK_RETURN], f"Enter must be pressed exactly once: {calls}")
        assert_true(
            (520, 1500) not in calls["sleep"],
            f"the physical trigger must not wait after the final context frame: {calls}",
        )
        assert_true(
            (260, 820) in calls["sleep"],
            f"post-trigger confirmation pacing should remain: {calls}",
        )
    finally:
        for name, value in originals.items():
            if name == "keybd_event":
                sidecar_mod.win32api.keybd_event = value
            else:
                setattr(sidecar_mod, name, value)
        sidecar_mod.win32api = original_win32api




def test_input_text_region_state_distinguishes_blank_and_text() -> None:
    geometry = {"left": 0, "top": 0, "width": 980, "height": 860}
    blank = Image.new("RGB", (980, 860), "white")
    blank_state = input_text_region_state(blank, [], geometry=geometry)
    assert_true(blank_state.get("has_visible_text") is False, f"blank input should stay retry-safe: {blank_state}")
    blank_with_boundary_ocr = input_text_region_state(
        blank,
        [
            {"text": "按您说的9万", "left": 400, "top": 678, "right": 560, "bottom": 695},
            {"text": "发送", "left": 870, "top": 792, "right": 930, "bottom": 820},
        ],
        geometry=geometry,
    )
    assert_true(
        blank_with_boundary_ocr.get("has_visible_text") is False,
        f"OCR boundary drift on a white input area should not block typing: {blank_with_boundary_ocr}",
    )
    dark_blank = Image.new("RGB", (980, 860), (30, 30, 30))
    dark_blank_state = input_text_region_state(dark_blank, [], geometry=geometry)
    assert_true(
        dark_blank_state.get("has_visible_text") is False,
        f"dark-mode blank input should stay retry-safe: {dark_blank_state}",
    )
    dark_blank_with_boundary_ocr = input_text_region_state(
        dark_blank,
        [
            {
                "text": "销售丁",
                "left": 356,
                "top": 670,
                "right": 410,
                "bottom": 705,
            }
        ],
        geometry=geometry,
    )
    assert_true(
        dark_blank_with_boundary_ocr.get("has_visible_text") is False,
        f"dark-mode blank input with boundary OCR noise should stay retry-safe: {dark_blank_with_boundary_ocr}",
    )
    dark_text_image = dark_blank.copy()
    ImageDraw.Draw(dark_text_image).rectangle([400, 710, 560, 735], fill="white")
    dark_text_state = input_text_region_state(dark_text_image, [], geometry=geometry)
    assert_true(
        dark_text_state.get("has_visible_text") is True,
        f"bright strokes on dark input should still block duplicate typing: {dark_text_state}",
    )
    text_image = blank.copy()
    ImageDraw.Draw(text_image).rectangle([400, 710, 560, 735], fill="black")
    text_state = input_text_region_state(
        text_image,
        [
            {
                "text": "奇骏和哈弗H6哪个更",
                "left": 400,
                "top": 710,
                "right": 560,
                "bottom": 735,
            }
        ],
        geometry=geometry,
    )
    assert_true(text_state.get("has_visible_text") is True, f"OCR text should block duplicate retry: {text_state}")


def test_focused_blank_input_ignores_caret_and_toolbar_pixels() -> None:
    geometry = {"left": 0, "top": 0, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    draw = ImageDraw.Draw(image)
    # Reproduce the V16.112 UAT frame: a two-pixel focused caret in the edit
    # surface and toolbar glyph fragments beginning at y=798.
    draw.rectangle([408, 709, 409, 731], fill=(40, 120, 80))
    draw.rectangle([413, 798, 451, 801], fill="black")
    draw.rectangle([520, 798, 558, 801], fill="black")
    draw.rectangle([610, 798, 657, 801], fill="black")
    state = input_text_region_state(
        image,
        [
            {"text": "工具", "left": 413, "top": 798, "right": 451, "bottom": 815},
            {"text": "发送", "left": 870, "top": 792, "right": 930, "bottom": 820},
        ],
        geometry=geometry,
    )
    assert_true(
        state.get("has_visible_text") is False,
        f"focused empty input must not treat caret/toolbar as a draft: {state}",
    )
    assert_true(
        state.get("caret_like_dark_pixels") is True,
        f"the focused caret should be explicit diagnostic evidence: {state}",
    )
    assert_true(
        state.get("ocr_hits") == 0,
        f"toolbar OCR must stay outside editable draft evidence: {state}",
    )


def test_short_visual_draft_still_blocks_automatic_typing() -> None:
    geometry = {"left": 0, "top": 0, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    ImageDraw.Draw(image).rectangle([430, 710, 438, 724], fill="black")
    state = input_text_region_state(
        image,
        [
            {
                "text": "1",
                "left": 428,
                "top": 708,
                "right": 441,
                "bottom": 726,
            }
        ],
        geometry=geometry,
    )
    assert_true(
        state.get("has_visible_text") is True,
        f"a short human draft must continue to block automatic typing: {state}",
    )
    assert_true(
        state.get("ocr_evidence", [{}])[0].get("text") == "1",
        f"draft OCR text and coordinates must remain auditable: {state}",
    )


def test_send_rpa_env_enables_strict_focus_single_confirm_and_blank_retry() -> None:
    previous = os.environ.get("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS")
    previous_retry = os.environ.get("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY")
    previous_strict = os.environ.get("WECHAT_WIN32_OCR_STRICT_SEND_FOCUS_GUARD")
    previous_fast_visual = os.environ.get("WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM")
    try:
        os.environ.pop("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS", None)
        os.environ.pop("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY", None)
        os.environ.pop("WECHAT_WIN32_OCR_STRICT_SEND_FOCUS_GUARD", None)
        os.environ["WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"] = "1"
        env = send_rpa_env()
        assert_true(env.get("WECHAT_WIN32_OCR_AGGRESSIVE_FOCUS") == "1", f"send env should force focus: {env}")
        assert_true(env.get("WECHAT_WIN32_OCR_ATTACH_THREAD_INPUT") == "1", f"send env should attach input: {env}")
        assert_true(env.get("WECHAT_WIN32_OCR_STRICT_SEND_FOCUS_GUARD") == "1", f"send env should guard foreground focus: {env}")
        assert_true(env.get("WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND") == "1", f"send env should allow unknown-foreground guarded degrade: {env}")
        assert_true(
            env.get("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY") == "1",
            f"send env should allow one blank-input focus recovery without row reclicks: {env}",
        )
        assert_true(env.get("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS") == "1", f"send env should use one confirmed input attempt: {env}")
        assert_true(env.get("WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM") == "1", f"send env should propagate fast visual input confirm: {env}")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"] = previous
        if previous_retry is None:
            os.environ.pop("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY", None)
        else:
            os.environ["WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY"] = previous_retry
        if previous_strict is None:
            os.environ.pop("WECHAT_WIN32_OCR_STRICT_SEND_FOCUS_GUARD", None)
        else:
            os.environ["WECHAT_WIN32_OCR_STRICT_SEND_FOCUS_GUARD"] = previous_strict
        if previous_fast_visual is None:
            os.environ.pop("WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM", None)
        else:
            os.environ["WECHAT_WIN32_OCR_INPUT_FAST_VISUAL_CONFIRM"] = previous_fast_visual


def test_activate_window_debounces_aggressive_refocus() -> None:
    source_path = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr_sidecar.py"
    activation_path = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr" / "window_activation.py"
    source = source_path.read_text(encoding="utf-8")
    activation_source = activation_path.read_text(encoding="utf-8")
    activate_body = source[source.find("def activate_window") : source.find("def configure_dpi_awareness")]
    activation_body = activation_source[
        activation_source.find("def activate_window_with_dependencies") :
    ]
    assert_true(
        "WECHAT_WIN32_OCR_ACTIVATE_DEBOUNCE_SECONDS" in source,
        "activate_window should debounce repeated foreground activations",
    )
    assert_true(
        'and not aggressive_focus' not in activate_body + activation_body,
        "aggressive focus must still skip when WeChat is already foreground",
    )
    assert_true(
        "WECHAT_WIN32_OCR_FOCUS_CLICK_FALLBACK" in source,
        "activate_window should expose focus click fallback env switch for strict-focus lock scenarios",
    )
    assert_true(
        "focus_click_fallback_enabled()" in activation_body,
        "activate_window should optionally use click fallback when foreground lock blocks SetForegroundWindow",
    )


def test_non_retryable_input_failure_detects_focus_loss() -> None:
    result = {
        "ok": False,
        "reason": "window_lost_during_sendinput",
        "window_guard": {"ok": False, "reason": "foreground_not_wechat_target"},
    }
    assert_true(non_retryable_input_failure(result), f"focus loss must not be retried: {result}")


def test_foreground_guard_zero_hwnd_cannot_be_bypassed_by_legacy_env() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous = os.environ.get("WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND")
    win32gui_mod = sidecar_mod.win32gui
    if win32gui_mod is None:
        return
    originals = {
        "GetForegroundWindow": getattr(win32gui_mod, "GetForegroundWindow"),
        "GetAncestor": getattr(win32gui_mod, "GetAncestor"),
    }
    try:
        os.environ["WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND"] = "1"
        setattr(win32gui_mod, "GetForegroundWindow", lambda: 0)
        setattr(win32gui_mod, "GetAncestor", lambda _hwnd, _flag: 0)
        result = sidecar_mod.foreground_window_matches_target(1001)
        assert_true(result.get("ok") is False, f"foreground=0 must never authorize a click: {result}")
        assert_true(str(result.get("reason") or "") == "foreground_not_wechat_target", f"unexpected reason: {result}")
    finally:
        setattr(win32gui_mod, "GetForegroundWindow", originals["GetForegroundWindow"])
        setattr(win32gui_mod, "GetAncestor", originals["GetAncestor"])
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND"] = previous


def test_foreground_guard_zero_hwnd_blocks_when_disabled() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous = os.environ.get("WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND")
    win32gui_mod = sidecar_mod.win32gui
    if win32gui_mod is None:
        return
    originals = {
        "GetForegroundWindow": getattr(win32gui_mod, "GetForegroundWindow"),
        "GetAncestor": getattr(win32gui_mod, "GetAncestor"),
    }
    try:
        os.environ["WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND"] = "0"
        setattr(win32gui_mod, "GetForegroundWindow", lambda: 0)
        setattr(win32gui_mod, "GetAncestor", lambda _hwnd, _flag: 0)
        result = sidecar_mod.foreground_window_matches_target(1001)
        assert_true(result.get("ok") is False, f"foreground=0 should be blocked when disabled: {result}")
        assert_true(str(result.get("reason") or "") == "foreground_not_wechat_target", f"unexpected reason: {result}")
    finally:
        setattr(win32gui_mod, "GetForegroundWindow", originals["GetForegroundWindow"])
        setattr(win32gui_mod, "GetAncestor", originals["GetAncestor"])
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ALLOW_UNKNOWN_FOREGROUND"] = previous


def test_recover_send_window_guard_does_not_activate_foreground_mismatch() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "basic_send_window_guard": sidecar_mod.basic_send_window_guard,
        "activate_window": sidecar_mod.activate_window,
        "sleep": sidecar_mod.time.sleep,
    }
    calls = {"guard": 0, "activate": 0, "sleeps": []}
    try:
        def fake_guard(_hwnd: int) -> dict[str, object]:
            calls["guard"] += 1
            if calls["guard"] <= 2:
                return {"ok": False, "reason": "foreground_not_wechat_target"}
            return {"ok": True, "reason": "window_valid"}

        def fake_activate(_hwnd: int) -> None:
            calls["activate"] += 1

        sidecar_mod.basic_send_window_guard = fake_guard
        sidecar_mod.activate_window = fake_activate
        sidecar_mod.time.sleep = lambda seconds: calls["sleeps"].append(seconds)
        result = sidecar_mod.recover_send_window_guard(1001, max_attempts=2)
        assert_true(result.get("ok") is False, f"foreground mismatch must fail without recovery: {result}")
        assert_true(calls["guard"] == 1, f"foreground guard must run exactly once: {calls}")
        assert_true(calls["activate"] == 0, f"business action must not activate WeChat: {calls}")
        assert_true(calls["sleeps"] == [], f"business action must not run recovery delays: {calls}")
    finally:
        sidecar_mod.basic_send_window_guard = originals["basic_send_window_guard"]
        sidecar_mod.activate_window = originals["activate_window"]
        sidecar_mod.time.sleep = originals["sleep"]


def test_recover_send_window_guard_stops_after_two_failed_attempts() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "basic_send_window_guard": sidecar_mod.basic_send_window_guard,
        "activate_window": sidecar_mod.activate_window,
        "sleep": sidecar_mod.time.sleep,
    }
    calls = {"guard": 0, "activate": 0, "sleeps": []}
    try:
        def fake_guard(_hwnd: int) -> dict[str, object]:
            calls["guard"] += 1
            return {
                "ok": False,
                "reason": "foreground_not_wechat_target",
                "foreground_window": {"title": f"other-{calls['guard']}"},
            }

        sidecar_mod.basic_send_window_guard = fake_guard
        sidecar_mod.activate_window = lambda _hwnd: calls.__setitem__("activate", calls["activate"] + 1)
        sidecar_mod.time.sleep = lambda seconds: calls["sleeps"].append(seconds)
        result = sidecar_mod.recover_send_window_guard(1001, max_attempts=2)
        assert_true(result.get("ok") is False, f"focus recovery must fail closed: {result}")
        assert_true(calls["guard"] == 1, f"legacy max_attempts must not trigger retries: {calls}")
        assert_true(calls["activate"] == 0, f"business action must not activate WeChat: {calls}")
        assert_true(calls["sleeps"] == [], f"business action must not wait for activation recovery: {calls}")
        foreground = result.get("foreground_window") if isinstance(result.get("foreground_window"), dict) else {}
        assert_true(foreground.get("title") == "other-1", f"single foreground evidence must be preserved: {result}")
    finally:
        sidecar_mod.basic_send_window_guard = originals["basic_send_window_guard"]
        sidecar_mod.activate_window = originals["activate_window"]
        sidecar_mod.time.sleep = originals["sleep"]


def test_recover_send_window_guard_does_not_retry_non_focus_failures() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "basic_send_window_guard": sidecar_mod.basic_send_window_guard,
        "activate_window": sidecar_mod.activate_window,
    }
    calls = {"activate": 0}
    try:
        sidecar_mod.basic_send_window_guard = lambda _hwnd: {"ok": False, "reason": "window_not_visible"}
        sidecar_mod.activate_window = lambda _hwnd: calls.__setitem__("activate", calls["activate"] + 1)
        result = sidecar_mod.recover_send_window_guard(1001, max_attempts=2)
        assert_true(result.get("ok") is False, f"expected guard to fail: {result}")
        assert_true(str(result.get("reason") or "") == "window_not_visible", f"unexpected guard reason: {result}")
        assert_true(calls["activate"] == 0, f"non-focus failures should not trigger recovery activate: {calls}")
    finally:
        sidecar_mod.basic_send_window_guard = originals["basic_send_window_guard"]
        sidecar_mod.activate_window = originals["activate_window"]


def test_send_payload_stops_before_input_after_two_focus_recovery_failures() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "capture_send_fact_snapshot": sidecar_mod.capture_send_fact_snapshot,
    }
    calls = {"attempts": [], "capture": 0}
    try:
        def fail_focus(_hwnd, *, max_attempts=1):
            calls["attempts"].append(max_attempts)
            return {
                "ok": False,
                "reason": "foreground_not_wechat_target",
                "focus_recovery_attempts": max_attempts,
                "foreground_window": {"title": "QQ"},
            }

        def unexpected_capture(*_args, **_kwargs):
            calls["capture"] += 1
            raise AssertionError("send baseline must not run without WeChat focus")

        sidecar_mod.recover_send_window_guard = fail_focus
        sidecar_mod.capture_send_fact_snapshot = unexpected_capture
        result = sidecar_mod.send_payload(
            1001,
            {"windows": [], "visible_main_windows": []},
            target="CJ219394",
            text="焦点恢复失败时不得输入",
            exact=True,
            validated_guard={
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "confirmation_confidence": "active_title_strict",
            },
        )
        assert_true(result.get("ok") is False, f"focus failure must stop send: {result}")
        assert_true(result.get("state") == "send_guard_blocked", f"unexpected state: {result}")
        assert_true(result.get("action_phase") == "not_attempted", f"focus failure must be zero-input: {result}")
        assert_true(calls["attempts"] == [2], f"pre-send recovery must be bounded to two attempts: {calls}")
        assert_true(calls["capture"] == 0, f"send flow advanced after failed focus guard: {calls}")
    finally:
        sidecar_mod.recover_send_window_guard = originals["recover_send_window_guard"]
        sidecar_mod.capture_send_fact_snapshot = originals["capture_send_fact_snapshot"]


def test_blank_input_focus_retry_keeps_single_confirm_semantics() -> None:
    previous_attempts = os.environ.get("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS")
    previous_retry = os.environ.get("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY")
    try:
        os.environ["WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"] = "1"
        os.environ.pop("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY", None)
        assert_true(send_input_confirm_attempt_count(3) == 2, "blank-only focus retry should add one safe focus attempt")
        os.environ["WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY"] = "0"
        assert_true(send_input_confirm_attempt_count(3) == 1, "blank focus retry must be configurable off")
        os.environ["WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"] = "3"
        os.environ.pop("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY", None)
        assert_true(send_input_confirm_attempt_count(3) == 3, "explicit retry budget should be preserved")
    finally:
        if previous_attempts is None:
            os.environ.pop("WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_SEND_INPUT_CONFIRM_ATTEMPTS"] = previous_attempts
        if previous_retry is None:
            os.environ.pop("WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY", None)
        else:
            os.environ["WECHAT_WIN32_OCR_BLANK_INPUT_FOCUS_RETRY"] = previous_retry
















def test_validate_active_send_target_exposes_internal_timing() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = os.environ.get("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    ocr_items = [
        {
            "text": "新数据测试-CJ50F3F6",
            "left": 502,
            "top": 32,
            "right": 590,
            "bottom": 56,
            "center_x": 546,
            "center_y": 44,
            "confidence": 0.99,
        }
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "quick_login_like": sidecar_mod.quick_login_like,
        "auxiliary_wechat_shell_like": sidecar_mod.auxiliary_wechat_shell_like,
        "blocking_screen_reason": sidecar_mod.blocking_screen_reason,
        "active_chat_matches": sidecar_mod.active_chat_matches,
        "active_chat_title_evidence": sidecar_mod.active_chat_title_evidence,
    }
    try:
        os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = "0"
        _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_wechat = lambda _hwnd, artifact_dir=None, label="": (image, "send_guard.png")
        sidecar_mod.run_ocr = lambda _image: list(ocr_items)
        sidecar_mod.quick_login_like = lambda _items, geometry=None: False
        sidecar_mod.auxiliary_wechat_shell_like = lambda _items, geometry=None: {"detected": False}
        sidecar_mod.blocking_screen_reason = lambda _items: ""
        sidecar_mod.active_chat_matches = lambda _items, _size, *, target, exact, **_kwargs: True
        sidecar_mod.active_chat_title_evidence = lambda _items, _size, *, target, exact, **_kwargs: {
            "matched": True,
            "conversation_type": "private",
            "reason": "private_title_confirmed",
            "raw_title": target,
            "short_code_confirmed": True,
            "admission_allowed": True,
        }
        result = sidecar_mod.validate_active_send_target(1001, "新数据测试-CJ50F3F6", exact=True)
        assert_true(result.get("ok") is True, f"target should be confirmed: {result}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true("validate_active_send_target_duration_seconds" in timing, f"overall validation timing missing: {timing}")
        assert_true("validate_active_send_target_capture_duration_seconds" in timing, f"capture timing missing: {timing}")
        assert_true("validate_active_send_target_ocr_duration_seconds" in timing, f"OCR timing missing: {timing}")
        assert_true("validate_active_send_target_active_match_duration_seconds" in timing, f"active title timing missing: {timing}")
        assert_true(timing.get("validate_active_send_target_ocr_count") == 1, f"OCR count should be observable: {timing}")
        assert_true(timing.get("validate_active_send_target_active_match") is True, f"active match should be observable: {timing}")
        assert_true(
            timing.get("validate_active_send_target_ocr_call_count") == 1,
            f"OCR trace call count should be observable: {timing}",
        )
        ocr_calls = timing.get("validate_active_send_target_ocr_calls")
        assert_true(isinstance(ocr_calls, list) and len(ocr_calls) == 1, f"OCR calls should be listed: {timing}")
        assert_true(
            ocr_calls[0].get("purpose") == "active_send_target_validation",
            f"active target OCR purpose should be auditable: {ocr_calls}",
        )
        assert_true(
            ocr_calls[0].get("width") == 981 and ocr_calls[0].get("height") == 860,
            f"active target OCR size should be auditable: {ocr_calls}",
        )
    finally:
        if previous_env is None:
            os.environ.pop("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = previous_env
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_validate_active_send_target_accepts_right_panel_roi_without_full_ocr() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = os.environ.get("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    layout_snapshot = _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    expected_roi_size = (
        int(layout_snapshot["input_bounds"][2]) - int(layout_snapshot["chat_header_bounds"][0]),
        int(layout_snapshot["input_bounds"][3]) - int(layout_snapshot["chat_header_bounds"][1]),
    )
    calls = {"ocr": []}
    roi_items = [
        {"text": "新数据测试", "left": 172, "top": 58, "right": 260, "bottom": 78, "center_x": 216, "center_y": 68, "confidence": 0.99},
        {"text": "发送", "left": 570, "top": 792, "right": 618, "bottom": 824, "center_x": 594, "center_y": 808, "confidence": 0.99},
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
    }
    previous_seed = dict(sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED)
    try:
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = "1"
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_wechat = lambda _hwnd, artifact_dir=None, label="": (image, "send_guard.png")

        def fake_run_ocr(_image):
            calls["ocr"].append(getattr(_image, "size", (0, 0)))
            return list(roi_items)

        sidecar_mod.run_ocr = fake_run_ocr
        result = sidecar_mod.validate_active_send_target(1001, "新数据测试", exact=True)
        assert_true(result.get("ok") is True, f"ROI target confirmation should pass: {result}")
        assert_true(calls["ocr"] == [expected_roi_size], f"ROI path should use the dynamic chat panel: {calls}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true(timing.get("validate_active_send_target_ocr_source") == "roi", f"ROI source should be explicit: {timing}")
        assert_true(timing.get("validate_active_send_target_roi_decision") == "accepted", f"ROI decision missing: {timing}")
        ocr_calls = timing.get("validate_active_send_target_ocr_calls")
        assert_true(isinstance(ocr_calls, list) and ocr_calls[0].get("region") == "roi", f"ROI trace missing: {timing}")
    finally:
        if previous_env is None:
            os.environ.pop("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = previous_env
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_validate_active_send_target_roi_falls_back_when_surface_is_weak() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = os.environ.get("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    layout_snapshot = _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    expected_roi_size = (
        int(layout_snapshot["input_bounds"][2]) - int(layout_snapshot["chat_header_bounds"][0]),
        int(layout_snapshot["input_bounds"][3]) - int(layout_snapshot["chat_header_bounds"][1]),
    )
    calls = {"ocr": []}
    roi_items = [
        {"text": "新数据测试", "left": 172, "top": 58, "right": 260, "bottom": 78, "center_x": 216, "center_y": 68, "confidence": 0.99},
    ]
    full_items = [
        {"text": "新数据测试", "left": 502, "top": 58, "right": 590, "bottom": 78, "center_x": 546, "center_y": 68, "confidence": 0.99},
        {"text": "发送", "left": 900, "top": 792, "right": 948, "bottom": 824, "center_x": 924, "center_y": 808, "confidence": 0.99},
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
    }
    try:
        os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = "1"
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_wechat = lambda _hwnd, artifact_dir=None, label="": (image, "send_guard.png")

        def fake_run_ocr(_image):
            size = getattr(_image, "size", (0, 0))
            calls["ocr"].append(size)
            return list(roi_items if size[0] < 981 else full_items)

        sidecar_mod.run_ocr = fake_run_ocr
        result = sidecar_mod.validate_active_send_target(1001, "新数据测试", exact=True)
        assert_true(result.get("ok") is True, f"fallback full OCR should confirm target: {result}")
        assert_true(calls["ocr"] == [expected_roi_size, (981, 860)], f"weak dynamic ROI should fall back to full OCR: {calls}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true(timing.get("validate_active_send_target_ocr_source") == "full_fallback", f"fallback source missing: {timing}")
        assert_true(timing.get("validate_active_send_target_roi_decision") == "fallback_uncertain", f"fallback decision missing: {timing}")
    finally:
        if previous_env is None:
            os.environ.pop("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = previous_env
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_validate_active_send_target_roi_rejects_visible_wrong_chat_without_full_ocr() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = os.environ.get("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR")
    previous_seed = dict(sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED)
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    layout_snapshot = _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    expected_roi_size = (
        int(layout_snapshot["input_bounds"][2]) - int(layout_snapshot["chat_header_bounds"][0]),
        int(layout_snapshot["input_bounds"][3]) - int(layout_snapshot["chat_header_bounds"][1]),
    )
    calls = {"ocr": []}
    roi_items = [
        {"text": "销售丁", "left": 172, "top": 58, "right": 220, "bottom": 78, "center_x": 196, "center_y": 68, "confidence": 0.99},
        {"text": "发送", "left": 570, "top": 792, "right": 618, "bottom": 824, "center_x": 594, "center_y": 808, "confidence": 0.99},
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
    }
    try:
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = "1"
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_wechat = lambda _hwnd, artifact_dir=None, label="": (image, "send_guard.png")

        def fake_run_ocr(_image):
            calls["ocr"].append(getattr(_image, "size", (0, 0)))
            return list(roi_items)

        sidecar_mod.run_ocr = fake_run_ocr
        result = sidecar_mod.validate_active_send_target(1001, "新数据测试", exact=True)
        assert_true(result.get("ok") is False, f"wrong active chat should stay blocked: {result}")
        assert_true(result.get("reason") == "target_title_not_confirmed", f"wrong target reason should be explicit: {result}")
        assert_true(calls["ocr"] == [expected_roi_size], f"visible wrong chat should not need full OCR fallback: {calls}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true(timing.get("validate_active_send_target_ocr_source") == "roi_rejected", f"ROI reject source missing: {timing}")
        assert_true(timing.get("validate_active_send_target_roi_decision") == "rejected_without_full_fallback", f"ROI reject decision missing: {timing}")
        assert_true(
            sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED == {},
            "ROI-only active-target OCR must not seed open_chat main-list reuse",
        )
    finally:
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.update(previous_seed)
        if previous_env is None:
            os.environ.pop("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = previous_env
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_validate_active_send_target_roi_falls_back_on_soft_blocking_text() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_env = os.environ.get("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    layout_snapshot = _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    expected_roi_size = (
        int(layout_snapshot["input_bounds"][2]) - int(layout_snapshot["chat_header_bounds"][0]),
        int(layout_snapshot["input_bounds"][3]) - int(layout_snapshot["chat_header_bounds"][1]),
    )
    calls = {"ocr": []}
    roi_items = [
        {"text": "新数据测试", "left": 172, "top": 58, "right": 260, "bottom": 78, "center_x": 216, "center_y": 68, "confidence": 0.99},
        {"text": "发送", "left": 570, "top": 792, "right": 618, "bottom": 824, "center_x": 594, "center_y": 808, "confidence": 0.99},
        {"text": "安全验证", "left": 190, "top": 360, "right": 290, "bottom": 398, "center_x": 240, "center_y": 379, "confidence": 0.99},
    ]
    full_items = [
        {"text": "新数据测试", "left": 502, "top": 58, "right": 590, "bottom": 78, "center_x": 546, "center_y": 68, "confidence": 0.99},
        {"text": "发送", "left": 900, "top": 792, "right": 948, "bottom": 824, "center_x": 924, "center_y": 808, "confidence": 0.99},
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
    }
    try:
        os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = "1"
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_wechat = lambda _hwnd, artifact_dir=None, label="": (image, "send_guard.png")

        def fake_run_ocr(_image):
            size = getattr(_image, "size", (0, 0))
            calls["ocr"].append(size)
            return list(roi_items if size[0] < 981 else full_items)

        sidecar_mod.run_ocr = fake_run_ocr
        result = sidecar_mod.validate_active_send_target(1001, "新数据测试", exact=True)
        assert_true(result.get("ok") is True, f"soft-blocking ROI should require full OCR confirmation: {result}")
        assert_true(calls["ocr"] == [expected_roi_size, (981, 860)], f"soft-blocking ROI must not be accepted directly: {calls}")
        timing = result.get("timing") if isinstance(result.get("timing"), dict) else {}
        assert_true(timing.get("validate_active_send_target_roi_soft_blocking_text") is True, f"soft blocking should be auditable: {timing}")
        assert_true(timing.get("validate_active_send_target_ocr_source") == "full_fallback", f"fallback source missing: {timing}")
    finally:
        if previous_env is None:
            os.environ.pop("WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR", None)
        else:
            os.environ["WECHAT_WIN32_OCR_ACTIVE_SEND_TARGET_ROI_OCR"] = previous_env
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_validate_active_send_target_seeds_only_safe_surface_ocr() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    ocr_items = [
        {
            "text": "安全验证",
            "left": 480,
            "top": 32,
            "right": 560,
            "bottom": 56,
            "center_x": 520,
            "center_y": 44,
            "confidence": 0.99,
        }
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "quick_login_like": sidecar_mod.quick_login_like,
        "auxiliary_wechat_shell_like": sidecar_mod.auxiliary_wechat_shell_like,
        "blocking_screen_reason": sidecar_mod.blocking_screen_reason,
    }
    previous_seed = dict(sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED)
    try:
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_wechat = lambda _hwnd, artifact_dir=None, label="": (image, "send_guard.png")
        sidecar_mod.run_ocr = lambda _image: list(ocr_items)
        sidecar_mod.quick_login_like = lambda _items, geometry=None: False
        sidecar_mod.auxiliary_wechat_shell_like = lambda _items, geometry=None: {"detected": False}
        sidecar_mod.blocking_screen_reason = lambda _items: "security_check"
        result = sidecar_mod.validate_active_send_target(1001, "新数据测试", exact=True)
        assert_true(result.get("ok") is False, f"blocking surface should fail validation: {result}")
        assert_true(
            sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED == {},
            "blocking/security OCR must not become an open_chat seed",
        )
    finally:
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.update(previous_seed)
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)




def test_open_chat_reuses_prevalidation_ocr_seed_for_initial_main_list() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_ttl = os.environ.get("WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    seeded_items = [
        {
            "text": "新数据测试",
            "left": 82,
            "top": 142,
            "right": 160,
            "bottom": 166,
            "center_x": 121,
            "center_y": 154,
            "confidence": 0.99,
        }
    ]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "active_chat_matches": sidecar_mod.active_chat_matches,
        "parse_sessions_from_ocr": sidecar_mod.parse_sessions_from_ocr,
        "activate_session_candidate": sidecar_mod.activate_session_candidate,
        "detect_session_subview_back_target": sidecar_mod.detect_session_subview_back_target,
    }
    previous_state = dict(sidecar_mod._LAST_RPA_ACTION_STATE)
    previous_seed = dict(sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED)
    previous_open_timing = dict(sidecar_mod._LAST_OPEN_CHAT_TIMING)
    calls = {"main_list": 0, "activate": 0}
    try:
        os.environ["WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS"] = "4"
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.ensure_main_session_list = lambda *_args, **_kwargs: calls.__setitem__("main_list", calls["main_list"] + 1) or (image, [])
        sidecar_mod.target_switch_surface_state = lambda *_args, **_kwargs: {"ok": True}
        sidecar_mod.active_chat_matches = lambda *_args, **_kwargs: False
        sidecar_mod.parse_sessions_from_ocr = lambda items, _size, screenshot=None: [
            {"name": "新数据测试", "center_y": 154, "session_key": "wx:rpa:v1:new-data"}
        ] if items else []
        sidecar_mod.activate_session_candidate = lambda *_args, **_kwargs: calls.__setitem__("activate", calls["activate"] + 1) or True
        sidecar_mod.detect_session_subview_back_target = lambda *_args, **_kwargs: None
        sidecar_mod.remember_target_ready_prevalidation_ocr_seed(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            screenshot=image,
            ocr_items=seeded_items,
            geometry=geometry,
            screenshot_path="seed.png",
        )
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        assert_true(opened is True, "seeded OCR should allow open_chat to activate candidate")
        assert_true(calls["main_list"] == 0, f"seed reuse should skip initial main-list capture/OCR: {calls}")
        assert_true(calls["activate"] == 1, f"candidate should still be activated once: {calls}")
        timing = dict(sidecar_mod._LAST_OPEN_CHAT_TIMING)
        assert_true(timing.get("open_chat_main_list_prevalidation_ocr_seed_reused") is True, f"seed reuse should be auditable: {timing}")
        assert_true(timing.get("open_chat_main_list_prevalidation_ocr_seed_count") == 1, f"seed count should be recorded: {timing}")
    finally:
        if previous_ttl is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS"] = previous_ttl
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod._LAST_RPA_ACTION_STATE.update(previous_state)
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.update(previous_seed)
        sidecar_mod._LAST_OPEN_CHAT_TIMING.clear()
        sidecar_mod._LAST_OPEN_CHAT_TIMING.update(previous_open_timing)
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_prevalidation_ocr_seed_respects_target_and_geometry() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_ttl = os.environ.get("WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    ocr_items = [{"text": "新数据测试", "left": 80, "right": 160, "top": 140, "bottom": 166, "center_x": 120, "center_y": 153}]
    previous_state = dict(sidecar_mod._LAST_RPA_ACTION_STATE)
    previous_seed = dict(sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED)
    original_get_window_geometry = sidecar_mod.get_window_geometry
    try:
        os.environ["WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS"] = "4"
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.remember_target_ready_prevalidation_ocr_seed(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            screenshot=image,
            ocr_items=ocr_items,
            geometry=geometry,
        )
        wrong_target = sidecar_mod.consume_target_ready_prevalidation_ocr_seed(
            hwnd=1001,
            target="销售丁",
            exact=True,
            geometry=geometry,
        )
        assert_true(wrong_target is None, "seed must not match a different target")
        sidecar_mod.remember_target_ready_prevalidation_ocr_seed(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            screenshot=image,
            ocr_items=ocr_items,
            geometry=geometry,
        )
        changed_geometry = {"left": 0, "top": 0, "right": 1200, "bottom": 860, "width": 1200, "height": 860}
        wrong_geometry = sidecar_mod.consume_target_ready_prevalidation_ocr_seed(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            geometry=changed_geometry,
        )
        assert_true(wrong_geometry is None, "seed must not match changed geometry")
    finally:
        if previous_ttl is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS"] = previous_ttl
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod._LAST_RPA_ACTION_STATE.update(previous_state)
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.update(previous_seed)
        sidecar_mod.get_window_geometry = original_get_window_geometry


def test_open_chat_discards_prevalidation_ocr_seed_for_session_subview() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_ttl = os.environ.get("WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS")
    geometry = {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860}
    image = Image.new("RGB", (981, 860), "white")
    _register_compat_image_layout(sidecar_mod, image, hwnd=1001)
    fallback_items = [{"text": "新数据测试", "left": 80, "right": 160, "top": 140, "bottom": 166, "center_x": 120, "center_y": 153}]
    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "active_chat_matches": sidecar_mod.active_chat_matches,
        "parse_sessions_from_ocr": sidecar_mod.parse_sessions_from_ocr,
        "activate_session_candidate": sidecar_mod.activate_session_candidate,
        "detect_session_subview_back_target": sidecar_mod.detect_session_subview_back_target,
    }
    previous_state = dict(sidecar_mod._LAST_RPA_ACTION_STATE)
    previous_seed = dict(sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED)
    previous_open_timing = dict(sidecar_mod._LAST_OPEN_CHAT_TIMING)
    calls = {"main_list": 0}
    try:
        os.environ["WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS"] = "4"
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.ensure_main_session_list = lambda *_args, **_kwargs: calls.__setitem__("main_list", calls["main_list"] + 1) or (image, list(fallback_items))
        sidecar_mod.target_switch_surface_state = lambda *_args, **_kwargs: {"ok": True}
        sidecar_mod.active_chat_matches = lambda *_args, **_kwargs: False
        sidecar_mod.parse_sessions_from_ocr = lambda items, _size, screenshot=None: [
            {"name": "新数据测试", "center_y": 154, "session_key": "wx:rpa:v1:new-data"}
        ] if items else []
        sidecar_mod.activate_session_candidate = lambda *_args, **_kwargs: True
        sidecar_mod.detect_session_subview_back_target = lambda *_args, **_kwargs: {"x": 108, "y": 124}
        sidecar_mod.remember_target_ready_prevalidation_ocr_seed(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            screenshot=image,
            ocr_items=fallback_items,
            geometry=geometry,
        )
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        assert_true(opened is True, "fallback main-list scan should still open the chat")
        assert_true(calls["main_list"] == 1, f"session subview seed must fall back to main-list scan: {calls}")
        timing = dict(sidecar_mod._LAST_OPEN_CHAT_TIMING)
        assert_true(timing.get("open_chat_main_list_prevalidation_ocr_seed_reused") is False, f"seed should be discarded: {timing}")
        assert_true(timing.get("open_chat_main_list_prevalidation_ocr_seed_discarded") == "session_subview", f"discard reason missing: {timing}")
    finally:
        if previous_ttl is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_READY_PREVALIDATION_OCR_SEED_SECONDS"] = previous_ttl
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod._LAST_RPA_ACTION_STATE.update(previous_state)
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.clear()
        sidecar_mod._TARGET_READY_PREVALIDATION_OCR_SEED.update(previous_seed)
        sidecar_mod._LAST_OPEN_CHAT_TIMING.clear()
        sidecar_mod._LAST_OPEN_CHAT_TIMING.update(previous_open_timing)
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_target_ready_switch_validation_cache_respects_target_and_geometry() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_ttl = os.environ.get("WECHAT_WIN32_OCR_TARGET_READY_SWITCH_VALIDATION_CACHE_SECONDS")
    previous_state = dict(sidecar_mod._LAST_RPA_ACTION_STATE)
    original_get_window_geometry = sidecar_mod.get_window_geometry
    try:
        os.environ["WECHAT_WIN32_OCR_TARGET_READY_SWITCH_VALIDATION_CACHE_SECONDS"] = "4"
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod.get_window_geometry = lambda _hwnd: {
            "left": 0,
            "top": 0,
            "right": 981,
            "bottom": 860,
            "width": 981,
            "height": 860,
        }
        validation = {
            "ok": True,
            "online": True,
            "reason": "target_confirmed",
            "requested_target": "新数据测试",
            "confirmed_target": "新数据测试",
            "confirmation_confidence": "active_title_strict",
            "geometry": {"left": 0, "top": 0, "right": 981, "bottom": 860, "width": 981, "height": 860},
        }
        sidecar_mod.remember_target_switch_validation(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            session_key="wx:rpa:v1:new-data",
            validation=validation,
        )
        matched = sidecar_mod.consume_recent_target_switch_validation(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            session_key="wx:rpa:v1:new-data",
        )
        assert_true(isinstance(matched, dict), f"same target/session/geometry should match: {matched}")
        wrong_target = sidecar_mod.consume_recent_target_switch_validation(
            hwnd=1001,
            target="销售丁",
            exact=True,
            session_key="wx:rpa:v1:new-data",
        )
        assert_true(wrong_target is None, "cache must not match a different target")
        sidecar_mod._LAST_RPA_ACTION_STATE["target_ready_last_switch_validation"]["validation"]["geometry"] = {
            "left": 0,
            "top": 0,
            "right": 1200,
            "bottom": 860,
            "width": 1200,
            "height": 860,
        }
        wrong_geometry = sidecar_mod.consume_recent_target_switch_validation(
            hwnd=1001,
            target="新数据测试",
            exact=True,
            session_key="wx:rpa:v1:new-data",
        )
        assert_true(wrong_geometry is None, "cache must not match changed window geometry")
    finally:
        if previous_ttl is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_READY_SWITCH_VALIDATION_CACHE_SECONDS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_READY_SWITCH_VALIDATION_CACHE_SECONDS"] = previous_ttl
        sidecar_mod._LAST_RPA_ACTION_STATE.clear()
        sidecar_mod._LAST_RPA_ACTION_STATE.update(previous_state)
        sidecar_mod.get_window_geometry = original_get_window_geometry




def test_send_payload_uses_single_fresh_baseline_before_typing() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    empty_context_guard = _empty_send_context_guard(sidecar_mod)
    originals = {
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_send_fact_snapshot": sidecar_mod.capture_send_fact_snapshot,
        "reserve_send_rate": sidecar_mod.reserve_send_rate,
        "send_with_visual_input": sidecar_mod.send_with_visual_input,
        "validate_post_send_target": sidecar_mod.validate_post_send_target,
        "confirm_reply_sent": sidecar_mod.confirm_reply_sent,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    calls = {"validate_active": 0, "capture": 0, "focus_recovery_attempts": []}
    try:
        def pass_validate(*_args, **_kwargs):
            calls["validate_active"] += 1
            return {
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "confirmation_confidence": "active_title_strict",
                "geometry": dict(geometry),
                "screenshot_path": "send_guard.png",
            }

        sidecar_mod.validate_active_send_target = pass_validate
        def pass_focus_guard(_hwnd, max_attempts=1):
            calls["focus_recovery_attempts"].append(max_attempts)
            return {"ok": True, "reason": "window_valid"}

        sidecar_mod.recover_send_window_guard = pass_focus_guard
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _g: {"ok": True}
        def capture_snapshot(*_args, **_kwargs):
            calls["capture"] += 1
            return {
                "ok": True,
                "validation": pass_validate(),
                "input_region": {"has_visible_text": False},
                "matching_self_message_count": 0,
                "observations": [],
                "send_context_guard": dict(empty_context_guard),
            }

        sidecar_mod.capture_send_fact_snapshot = capture_snapshot
        sidecar_mod.reserve_send_rate = lambda **_kwargs: {"ok": True, "reason": "rate_ok"}
        sidecar_mod.send_with_visual_input = lambda *_args, **_kwargs: {
            "ok": True,
            "method": "visual_input.sendinput_unicode+keyboard_enter",
            "physical_send_triggered": True,
        }
        sidecar_mod.validate_post_send_target = lambda *_args, **_kwargs: {
            "ok": True,
            "online": True,
            "reason": "target_confirmed",
            "geometry": dict(geometry),
            "post_send_fast_guard": True,
            "screenshot_path": "",
        }
        sidecar_mod.confirm_reply_sent = lambda *_args, **_kwargs: {
            "ok": True,
            "reason": "matching_new_self_bubble_and_empty_input",
            "matching_self_message_count": 1,
        }
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0
        payload = sidecar_mod.send_payload(
            1001,
            {"windows": [], "visible_main_windows": []},
            target="新数据测试",
            text="您好",
            exact=True,
            expected_context_guard=dict(empty_context_guard),
            validated_guard={
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "geometry": dict(geometry),
            },
        )
        assert_true(payload.get("ok") is True, f"send payload should succeed with one fresh baseline: {payload}")
        send_result = payload.get("send_result") if isinstance(payload.get("send_result"), dict) else {}
        assert_true(
            str(send_result.get("validation_source") or "") == "single_frame_send_baseline",
            f"send payload should mark the single-frame validation source: {send_result}",
        )
        assert_true(calls["validate_active"] == 2, f"the baseline and post-send frame should each validate once: {calls}")
        assert_true(calls["capture"] == 2, f"send should use one baseline and one post-send frame: {calls}")
        assert_true(calls["focus_recovery_attempts"] == [2], f"pre-send focus recovery must allow exactly two retries: {calls}")
        pre_guard = send_result.get("pre_send_guard") if isinstance(send_result.get("pre_send_guard"), dict) else {}
        assert_true(pre_guard.get("single_frame_send_baseline") is True, f"pre-send guard should record baseline reuse: {pre_guard}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_send_payload_exposes_optional_timing_without_contract_changes() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    empty_context_guard = _empty_send_context_guard(sidecar_mod)
    originals = {
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_send_fact_snapshot": sidecar_mod.capture_send_fact_snapshot,
        "reserve_send_rate": sidecar_mod.reserve_send_rate,
        "send_with_visual_input": sidecar_mod.send_with_visual_input,
        "validate_post_send_target": sidecar_mod.validate_post_send_target,
        "confirm_reply_sent": sidecar_mod.confirm_reply_sent,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    try:
        sidecar_mod.validate_active_send_target = lambda *_args, **_kwargs: {
            "ok": True,
            "online": True,
            "reason": "target_confirmed",
            "confirmation_confidence": "active_title_strict",
            "geometry": dict(geometry),
            "screenshot_path": "send_guard.png",
        }
        sidecar_mod.recover_send_window_guard = lambda *_args, **_kwargs: {"ok": True, "reason": "window_valid"}
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_send_fact_snapshot = lambda *_args, **_kwargs: {
            "ok": True,
            "validation": {
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "confirmation_confidence": "active_title_strict",
                "geometry": dict(geometry),
            },
            "input_region": {"has_visible_text": False},
            "matching_self_message_count": 0,
            "observations": [],
            "send_context_guard": dict(empty_context_guard),
        }
        sidecar_mod.reserve_send_rate = lambda **_kwargs: {"ok": True, "reason": "rate_ok"}
        sidecar_mod.send_with_visual_input = lambda *_args, **_kwargs: {
            "ok": True,
            "method": "visual_input.sendinput_unicode+keyboard_enter",
            "physical_send_triggered": True,
            "timing": {
                "input_focus_started_at": "2026-06-19T00:00:00",
                "input_focus_finished_at": "2026-06-19T00:00:00",
                "input_focus_duration_seconds": 0.01,
                "typing_started_at": "2026-06-19T00:00:00",
                "typing_finished_at": "2026-06-19T00:00:00",
                "typing_duration_seconds": 0.02,
                "send_trigger_started_at": "2026-06-19T00:00:00",
                "send_trigger_finished_at": "2026-06-19T00:00:00",
                "send_trigger_duration_seconds": 0.03,
            },
        }
        sidecar_mod.validate_post_send_target = lambda *_args, **_kwargs: {
            "ok": True,
            "online": True,
            "reason": "send_window_readable_after_send",
            "geometry": dict(geometry),
            "post_send_fast_guard": True,
        }
        sidecar_mod.confirm_reply_sent = lambda *_args, **_kwargs: {
            "ok": True,
            "reason": "matching_new_self_bubble_and_empty_input",
            "matching_self_message_count": 1,
        }
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0

        payload = sidecar_mod.send_payload(
            1001,
            {"windows": [], "visible_main_windows": []},
            target="新数据测试",
            text="您好",
            exact=True,
            expected_context_guard=dict(empty_context_guard),
        )
        assert_true(payload.get("ok") is True, f"send payload should still succeed: {payload}")
        timing = payload.get("timing") if isinstance(payload.get("timing"), dict) else {}
        send_result = payload.get("send_result") if isinstance(payload.get("send_result"), dict) else {}
        nested_timing = send_result.get("timing") if isinstance(send_result.get("timing"), dict) else {}
        for field in [
            "pre_send_guard_duration_seconds",
            "rate_guard_duration_seconds",
            "post_send_guard_duration_seconds",
            "send_payload_duration_seconds",
        ]:
            assert_true(field in timing, f"top-level timing should expose {field}: {timing}")
            assert_true(field in nested_timing, f"send_result timing should expose {field}: {nested_timing}")
        for field in [
            "visual_observed_send_duration_seconds",
            "visual_input_focus_duration_seconds",
            "visual_typing_duration_seconds",
            "visual_send_trigger_duration_seconds",
        ]:
            assert_true(field in timing, f"top-level timing should expose {field}: {timing}")
            assert_true(field in nested_timing, f"send_result timing should expose {field}: {nested_timing}")
        assert_true(str(payload.get("state") or "") == "send_win32_rpa", f"state contract changed unexpectedly: {payload}")
        assert_true(isinstance(send_result.get("pre_send_guard"), dict), f"pre_send_guard contract missing: {send_result}")
        assert_true(isinstance(send_result.get("post_send_guard"), dict), f"post_send_guard contract missing: {send_result}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_send_payload_reuses_strict_guard_input_region_seed_for_before_check() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    empty_context_guard = _empty_send_context_guard(sidecar_mod)
    originals = {
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_send_fact_snapshot": sidecar_mod.capture_send_fact_snapshot,
        "reserve_send_rate": sidecar_mod.reserve_send_rate,
        "send_with_visual_input": sidecar_mod.send_with_visual_input,
        "validate_post_send_target": sidecar_mod.validate_post_send_target,
        "confirm_reply_sent": sidecar_mod.confirm_reply_sent,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    previous_seed = dict(getattr(sidecar_mod, "_INPUT_REGION_PRECHECK_OCR_SEED", {}) or {})
    calls: dict[str, object] = {"seed": None}
    try:
        sidecar_mod._INPUT_REGION_PRECHECK_OCR_SEED = {
            "hwnd": 1001,
            "target": "新数据测试",
            "exact": True,
            "geometry": dict(geometry),
            "screenshot_size": [980, 860],
            "input_region": {
                "has_visible_text": False,
                "reason": "input_region_blank",
                "bounds": [394, 680, 885, 802],
                "ocr_hits": 0,
            },
            "screenshot_path": "send_guard.png",
            "created_monotonic": sidecar_mod.time.monotonic(),
        }
        sidecar_mod.validate_active_send_target = lambda *_args, **_kwargs: {
            "ok": True,
            "online": True,
            "reason": "target_confirmed",
            "confirmation_confidence": "active_title_strict",
            "geometry": dict(geometry),
            "screenshot_path": "send_guard.png",
        }
        sidecar_mod.recover_send_window_guard = lambda *_args, **_kwargs: {"ok": True, "reason": "window_valid"}
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _geometry: {"ok": True}
        sidecar_mod.capture_send_fact_snapshot = lambda *_args, **_kwargs: {
            "ok": True,
            "validation": {
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "confirmation_confidence": "active_title_strict",
                "geometry": dict(geometry),
            },
            "input_region": {"has_visible_text": False, "reason": "input_region_blank"},
            "matching_self_message_count": 0,
            "observations": [],
            "send_context_guard": dict(empty_context_guard),
        }
        sidecar_mod.reserve_send_rate = lambda **_kwargs: {"ok": True, "reason": "rate_ok"}

        def fake_send_with_visual_input(*_args, **kwargs):
            calls["seed"] = kwargs.get("before_input_region_seed")
            return {
                "ok": True,
                "method": "visual_input.sendinput_unicode+keyboard_enter",
                "physical_send_triggered": True,
                "timing": {
                    "paste_before_ocr_seed_reused": True,
                    "paste_before_ocr_source": "send_baseline",
                    "typing_duration_seconds": 0.25,
                },
            }

        sidecar_mod.send_with_visual_input = fake_send_with_visual_input
        sidecar_mod.validate_post_send_target = lambda *_args, **_kwargs: {
            "ok": True,
            "online": True,
            "reason": "send_window_readable_after_send",
            "geometry": dict(geometry),
            "post_send_fast_guard": True,
        }
        sidecar_mod.confirm_reply_sent = lambda *_args, **_kwargs: {
            "ok": True,
            "reason": "matching_new_self_bubble_and_empty_input",
            "matching_self_message_count": 1,
        }
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0
        payload = sidecar_mod.send_payload(
            1001,
            {"windows": [], "visible_main_windows": []},
            target="新数据测试",
            text="您好",
            exact=True,
            expected_context_guard=dict(empty_context_guard),
        )
        assert_true(payload.get("ok") is True, f"send payload should pass: {payload}")
        seed = calls["seed"]
        assert_true(isinstance(seed, dict), f"input region seed should be passed internally: {calls}")
        assert_true(seed.get("input_region", {}).get("has_visible_text") is False, f"seed should keep blank input state: {seed}")
        timing = payload.get("timing") if isinstance(payload.get("timing"), dict) else {}
        assert_true(timing.get("input_region_precheck_seed_reused") is True, f"send timing should expose seed reuse: {timing}")
        assert_true(timing.get("visual_paste_before_ocr_seed_reused") is True, f"visual input timing should expose seed reuse: {timing}")
        assert_true(timing.get("visual_paste_before_ocr_source") == "send_baseline", f"visual input source should be baseline: {timing}")
    finally:
        sidecar_mod._INPUT_REGION_PRECHECK_OCR_SEED = previous_seed
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_send_payload_blocks_stale_single_frame_baseline_when_active_target_changed() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    originals = {
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "recover_send_window_guard": sidecar_mod.recover_send_window_guard,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_send_geometry": sidecar_mod.validate_send_geometry,
        "capture_send_fact_snapshot": sidecar_mod.capture_send_fact_snapshot,
        "reserve_send_rate": sidecar_mod.reserve_send_rate,
        "send_with_visual_input": sidecar_mod.send_with_visual_input,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    calls = {"capture": 0, "send": 0}
    try:
        def stale_snapshot(*_args, **_kwargs):
            calls["capture"] += 1
            return {
                "ok": False,
                "validation": {
                    "ok": False,
                    "online": True,
                    "reason": "target_title_not_confirmed",
                    "geometry": dict(geometry),
                    "error": "active chat drifted",
                },
            }

        sidecar_mod.capture_send_fact_snapshot = stale_snapshot
        sidecar_mod.recover_send_window_guard = lambda _hwnd, max_attempts=1: {"ok": True, "reason": "window_valid"}
        sidecar_mod.get_window_geometry = lambda _hwnd: dict(geometry)
        sidecar_mod.validate_send_geometry = lambda _g: {"ok": True}
        sidecar_mod.reserve_send_rate = lambda **_kwargs: {"ok": True, "reason": "rate_ok"}
        sidecar_mod.send_with_visual_input = lambda *_args, **_kwargs: calls.__setitem__("send", calls["send"] + 1) or {"ok": True}
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0
        payload = sidecar_mod.send_payload(
            1001,
            {"windows": [], "visible_main_windows": []},
            target="新数据测试",
            text="您好",
            exact=True,
            validated_guard={
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "geometry": dict(geometry),
            },
        )
        assert_true(payload.get("ok") is False, f"stale baseline should block send: {payload}")
        assert_true(str(payload.get("state") or "") == "send_baseline_target_unconfirmed", f"unexpected state: {payload}")
        assert_true(calls["capture"] == 1 and calls["send"] == 0, f"must stop on the baseline before typing: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_activate_session_candidate_single_click_on_unconfirmed_target() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    session = _compat_session_click_contract(
        sidecar_mod,
        {"name": "新数据测试", "center_y": 188, "left": 95, "right": 190, "top": 166, "bottom": 210},
    )
    originals = {
        "choose_session_row_click_point": sidecar_mod.choose_session_row_click_point,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
        "human_window_image_click": sidecar_mod.human_window_image_click,
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "validate_active_selected_session_target": sidecar_mod.validate_active_selected_session_target,
    }
    calls = {"click": 0, "validate": 0}
    try:
        sidecar_mod.choose_session_row_click_point = lambda *args, **kwargs: (180, 188, {"candidate_count": 10})
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0
        sidecar_mod.human_window_image_click = lambda *_args, **_kwargs: (calls.__setitem__("click", calls["click"] + 1) or {"ok": True})

        def fake_validate(*_args, **_kwargs):
            calls["validate"] += 1
            return {
                "ok": False,
                "online": True,
                "reason": "target_title_not_confirmed",
                "confirmation_confidence": "none",
        }

        sidecar_mod.validate_active_send_target = fake_validate
        sidecar_mod.validate_active_selected_session_target = lambda *_args, **_kwargs: {
            "ok": False,
            "online": True,
            "reason": "selected_session_not_confirmed",
            "confirmation_confidence": "none",
        }
        previous = os.environ.get("WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS")
        os.environ["WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS"] = "2"
        opened = sidecar_mod.activate_session_candidate(
            1001,
            session,
            target="新数据测试",
            exact=True,
            geometry=geometry,
            default_click_x=180,
        )
        assert_true(opened is False, f"unconfirmed click should not open target: {opened}")
        assert_true(calls["click"] == 1, f"target activation must not retry physical clicks: {calls}")
        assert_true(calls["validate"] == 2, f"target activation should only passively re-read after the click: {calls}")
    finally:
        if "previous" in locals():
            if previous is None:
                os.environ.pop("WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS", None)
            else:
                os.environ["WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS"] = previous
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_activate_session_candidate_passive_confirm_without_second_click() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    session = _compat_session_click_contract(
        sidecar_mod,
        {"name": "新数据测试", "center_y": 188, "left": 95, "right": 190, "top": 166, "bottom": 210},
    )
    originals = {
        "choose_session_row_click_point": sidecar_mod.choose_session_row_click_point,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
        "human_window_image_click": sidecar_mod.human_window_image_click,
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "validate_active_selected_session_target": sidecar_mod.validate_active_selected_session_target,
    }
    previous = os.environ.get("WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS")
    calls = {"click": 0, "validate": 0}
    try:
        os.environ["WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS"] = "2"
        sidecar_mod.choose_session_row_click_point = lambda *args, **kwargs: (180, 188, {"candidate_count": 10})
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0
        sidecar_mod.human_window_image_click = lambda *_args, **_kwargs: (calls.__setitem__("click", calls["click"] + 1) or {"ok": True})

        def fake_validate(*_args, **_kwargs):
            calls["validate"] += 1
            if calls["validate"] < 2:
                return {
                    "ok": False,
                    "online": True,
                    "reason": "target_title_not_confirmed",
                    "confirmation_confidence": "none",
                }
            return {
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "confirmation_confidence": "active_title_strict",
            }

        sidecar_mod.validate_active_send_target = fake_validate
        sidecar_mod.validate_active_selected_session_target = lambda *_args, **_kwargs: {
            "ok": False,
            "online": True,
            "reason": "selected_session_not_confirmed",
            "confirmation_confidence": "none",
        }
        opened = sidecar_mod.activate_session_candidate(
            1001,
            session,
            target="新数据测试",
            exact=True,
            geometry=geometry,
            default_click_x=180,
        )
        assert_true(opened is True, f"passive confirmation should allow a settled target: {opened}")
        assert_true(calls["click"] == 1, f"passive confirmation must not add a second physical click: {calls}")
        assert_true(calls["validate"] == 2, f"should re-read without extra click until target settles: {calls}")
    finally:
        if previous is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SWITCH_PASSIVE_CONFIRM_ATTEMPTS"] = previous
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_activate_session_candidate_blocks_service_container_wrong_target_before_click() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    originals = {
        "human_client_click": sidecar_mod.human_client_click,
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    calls = {"click": 0, "validate": 0}
    try:
        sidecar_mod.human_client_click = lambda *_args, **_kwargs: calls.__setitem__("click", calls["click"] + 1)
        sidecar_mod.validate_active_send_target = (
            lambda *_args, **_kwargs: calls.__setitem__("validate", calls["validate"] + 1) or {"ok": False}
        )
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: 0.0
        opened = sidecar_mod.activate_session_candidate(
            1001,
            {"name": "服务号", "center_y": 188, "left": 95, "right": 166},
            target="文件传输助手",
            exact=True,
            geometry=geometry,
            default_click_x=260,
        )
        timing = dict(sidecar_mod._LAST_SESSION_ACTIVATION_TIMING)
        assert_true(opened is False, f"service container candidate should not open target: {opened}")
        assert_true(calls == {"click": 0, "validate": 0}, f"service container candidate must stop before click: {calls}")
        assert_true(
            timing.get("reason") == "service_container_candidate_wrong_target",
            f"wrong activation reason: {timing}",
        )
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_c2_visible_locate_can_switch_away_from_service_container_page() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "open_chat": sidecar_mod.open_chat,
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
    }
    calls = {"open_chat": 0, "validate": 0}
    try:
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: None

        def fake_validate(*_args, **_kwargs):
            calls["validate"] += 1
            return {
                "ok": True,
                "online": True,
                "reason": "target_confirmed",
                "confirmation_confidence": "active_title_strict",
                "conversation_type": "private",
                "conversation_type_evidence": {
                    "matched": True,
                    "conversation_type": "private",
                    "short_code_confirmed": True,
                    "admission_allowed": True,
                },
            }

        sidecar_mod.validate_active_send_target = fake_validate
        sidecar_mod.open_chat = (
            lambda *_args, **_kwargs: calls.__setitem__("open_chat", calls["open_chat"] + 1) or True
        )
        result = sidecar_mod.locate_chat_target_for_c2(
            1001,
            target="CJR8S5K3虾丸子大",
            session_key="wx:rpa:v1:cjr8",
            remark_code="CJDB9FB6",
            target_mode="visible",
            exact=False,
            artifact_dir=None,
            sidecar_run_id="unit-c2-visible",
            failure_state="target_not_confirmed",
            failure_error_code="TARGET_NOT_CONFIRMED",
        )
        assert_true(result.get("ok") is True, f"visible locate should recover from service page: {result}")
        assert_true(calls["open_chat"] == 1, f"visible locate must attempt row activation: {calls}")
        assert_true(calls["validate"] == 1, f"visible locate should merge the outer precheck into open_chat: {calls}")
        assert_true(
            result.get("targeting", {}).get("visible_precheck", {}).get("reason")
            == "merged_into_open_chat_fresh_rescan",
            f"visible locate should expose merged precheck evidence: {result}",
        )
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_open_chat_does_not_search_after_visible_candidate_unconfirmed() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    originals = {
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "active_chat_matches": sidecar_mod.active_chat_matches,
        "parse_sessions_from_ocr": sidecar_mod.parse_sessions_from_ocr,
        "activate_session_candidate": sidecar_mod.activate_session_candidate,
        "clear_sidebar_search_box_without_select_all": sidecar_mod.clear_sidebar_search_box_without_select_all,
    }
    calls = {"activate": 0, "clear": 0}
    try:
        sidecar_mod.ensure_main_session_list = lambda hwnd, artifact_dir=None: (
            screenshot,
            [{"text": "新数据测试", "left": 95, "top": 172, "right": 190, "bottom": 204, "center_y": 188}],
        )
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.target_switch_surface_state = lambda *args, **kwargs: {"ok": True, "reason": "surface_ready"}
        sidecar_mod.active_chat_matches = lambda *args, **kwargs: False
        sidecar_mod.parse_sessions_from_ocr = lambda *args, **kwargs: [
            {"name": "新数据测试", "center_y": 188, "left": 95, "right": 190}
        ]
        sidecar_mod.activate_session_candidate = (
            lambda *args, **kwargs: calls.__setitem__("activate", calls["activate"] + 1) or False
        )
        sidecar_mod.clear_sidebar_search_box_without_select_all = (
            lambda *args, **kwargs: calls.__setitem__("clear", calls["clear"] + 1)
        )
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        assert_true(opened is False, f"unconfirmed visible candidate should stop this attempt: {opened}")
        assert_true(calls["activate"] == 1, f"visible candidate should be clicked once: {calls}")
        assert_true(calls["clear"] == 0, f"failed visible candidate must not fall through to search: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_activate_session_candidate_accepts_selected_session_confirmation() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    session = _compat_session_click_contract(
        sidecar_mod,
        {"name": "CJDB9FB6 虾丸子大人", "center_y": 142, "left": 120, "right": 260, "session_key": "wx:rpa:v1:cjr8"},
    )
    originals = {
        "humanized_action_sleep": sidecar_mod.humanized_action_sleep,
        "human_window_image_click": sidecar_mod.human_window_image_click,
        "human_client_click": sidecar_mod.human_client_click,
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "validate_active_selected_session_target": sidecar_mod.validate_active_selected_session_target,
        "target_switch_validation_is_hard_stop": sidecar_mod.target_switch_validation_is_hard_stop,
    }
    clicks: list[tuple[str, int, int]] = []
    try:
        sidecar_mod.humanized_action_sleep = lambda *_args, **_kwargs: None
        sidecar_mod.human_window_image_click = lambda _hwnd, x, y, **_kwargs: (clicks.append(("window_image", x, y)) or {"ok": True})
        sidecar_mod.human_client_click = lambda _hwnd, x, y, **_kwargs: clicks.append(("client", x, y))
        sidecar_mod.validate_active_send_target = lambda *_args, **_kwargs: {
            "ok": False,
            "online": True,
            "reason": "blank_render",
            "confirmation_confidence": "failed_active_title",
        }
        sidecar_mod.validate_active_selected_session_target = lambda *_args, **_kwargs: {
            "ok": True,
            "online": True,
            "reason": "selected_session_confirmed",
            "confirmation_confidence": "selected_session_list",
        }
        sidecar_mod.target_switch_validation_is_hard_stop = lambda _validation: False

        opened = sidecar_mod.activate_session_candidate(
            1001,
            session,
            target="CJDB9FB6",
            exact=False,
            geometry=geometry,
            default_click_x=150,
        )

        timing = dict(sidecar_mod._LAST_SESSION_ACTIVATION_TIMING)
        assert_true(opened is True, f"selected left-session confirmation should open C2 target: {timing}")
        assert_true(clicks, "candidate row should still be clicked")
        assert_true(clicks[0][0] == "window_image", f"visible session row should use screenshot coordinates: {clicks}")
        assert_true(
            timing.get("activation_confirmation_confidence") == "selected_session_list",
            f"selected-session confidence should be auditable: {timing}",
        )
        assert_true(
            timing.get("activation_click_method") == "human_window_image_click",
            f"activation click method should be auditable: {timing}",
        )
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_c2_open_chat_with_session_key_short_circuits_when_current_target_confirmed() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "validate_active_send_target": sidecar_mod.validate_active_send_target,
        "open_chat": sidecar_mod.open_chat,
        "target_switch_validation_is_hard_stop": sidecar_mod.target_switch_validation_is_hard_stop,
    }
    calls = {"validate": 0, "open_chat": 0}
    try:
        sidecar_mod.validate_active_send_target = lambda *_args, **_kwargs: calls.__setitem__("validate", calls["validate"] + 1) or {
            "ok": True,
            "online": True,
            "reason": "active_title_confirmed",
            "confirmation_confidence": "active_title_strict",
            "conversation_type": "private",
            "conversation_type_evidence": {
                "matched": True,
                "conversation_type": "private",
                "short_code_confirmed": True,
                "admission_allowed": True,
            },
        }
        sidecar_mod.open_chat = lambda *_args, **_kwargs: calls.__setitem__("open_chat", calls["open_chat"] + 1) or True
        sidecar_mod.target_switch_validation_is_hard_stop = lambda _validation: False

        result = sidecar_mod.locate_chat_target_for_c2(
            1001,
            target="CJDB9FB6 虾丸子大人",
            session_key="wx:rpa:v1:cjr8",
            remark_code="CJDB9FB6",
            target_mode="visible",
            exact=False,
            artifact_dir=None,
            sidecar_run_id="unit-locate",
            failure_state="target_not_confirmed",
            failure_error_code="TARGET_NOT_CONFIRMED",
        )

        assert_true(result.get("ok") is True, f"already active C2 target should be accepted: {result}")
        assert_true(calls["open_chat"] == 1, f"unified fresh open_chat check should run once: {calls}")
        assert_true(calls["validate"] == 1, f"mock open_chat without strict proof should use one fallback guard: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_open_chat_blocks_search_when_initial_ocr_unavailable() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    originals = {
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "clear_sidebar_search_box_without_select_all": sidecar_mod.clear_sidebar_search_box_without_select_all,
    }
    calls = {"clear": 0}
    try:
        sidecar_mod.ensure_main_session_list = lambda hwnd, artifact_dir=None: (screenshot, [])
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.target_switch_surface_state = lambda *args, **kwargs: {
            "ok": True,
            "online": True,
            "reason": "surface_no_ocr_not_blank",
            "ocr_count": 0,
        }
        sidecar_mod.clear_sidebar_search_box_without_select_all = (
            lambda *args, **kwargs: calls.__setitem__("clear", calls["clear"] + 1)
        )
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        assert_true(opened is False, f"unreadable OCR should not open/search target: {opened}")
        assert_true(calls["clear"] == 0, f"OCR unavailable must block search clicks: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_open_chat_search_fallback_disabled_by_default() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    _register_compat_image_layout(sidecar_mod, screenshot, hwnd=1001)
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    previous_search_fallback = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK")
    originals = {
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "active_chat_matches": sidecar_mod.active_chat_matches,
        "parse_sessions_from_ocr": sidecar_mod.parse_sessions_from_ocr,
        "clear_sidebar_search_box_without_select_all": sidecar_mod.clear_sidebar_search_box_without_select_all,
        "type_sidebar_search_query": sidecar_mod.type_sidebar_search_query,
    }
    calls = {"clear": 0, "type": 0}
    try:
        os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK", None)
        sidecar_mod.ensure_main_session_list = lambda hwnd, artifact_dir=None: (
            screenshot,
            [
                {"text": "搜索", "left": 150, "top": 34, "right": 210, "bottom": 66, "center_x": 180, "center_y": 50},
                {"text": "文件传输助手", "left": 130, "top": 120, "right": 260, "bottom": 150, "center_y": 135},
            ],
        )
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.target_switch_surface_state = lambda *args, **kwargs: {"ok": True, "reason": "surface_ready"}
        sidecar_mod.active_chat_matches = lambda *args, **kwargs: False
        sidecar_mod.parse_sessions_from_ocr = lambda *args, **kwargs: []
        sidecar_mod.clear_sidebar_search_box_without_select_all = (
            lambda *args, **kwargs: calls.__setitem__("clear", calls["clear"] + 1)
        )
        sidecar_mod.type_sidebar_search_query = (
            lambda *args, **kwargs: calls.__setitem__("type", calls["type"] + 1) or {"ok": True}
        )
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        assert_true(opened is False, f"default search fallback should not open hidden target: {opened}")
        assert_true(calls == {"clear": 0, "type": 0}, f"default path must not touch search/header: {calls}")
    finally:
        if previous_search_fallback is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK"] = previous_search_fallback
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_open_chat_search_fallback_clicks_visible_result_without_enter_when_enabled() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    _register_compat_image_layout(sidecar_mod, screenshot, hwnd=1001)
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    previous_search_fallback = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK")
    previous_enter_fallback = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK")
    originals = {
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "active_chat_matches": sidecar_mod.active_chat_matches,
        "parse_sessions_from_ocr": sidecar_mod.parse_sessions_from_ocr,
        "clear_sidebar_search_box_without_select_all": sidecar_mod.clear_sidebar_search_box_without_select_all,
        "type_sidebar_search_query": sidecar_mod.type_sidebar_search_query,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr": sidecar_mod.run_ocr,
        "activate_session_candidate": sidecar_mod.activate_session_candidate,
        "key_press": sidecar_mod.key_press,
        "sleep": sidecar_mod.time.sleep,
    }
    calls = {"clear": 0, "type": 0, "activate": 0, "key_return": 0}
    parse_call_count = {"count": 0}
    try:
        os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK"] = "1"
        os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK"] = "0"
        sidecar_mod.ensure_main_session_list = lambda hwnd, artifact_dir=None: (
            screenshot,
            [
                {"text": "搜索", "left": 150, "top": 34, "right": 210, "bottom": 66, "center_x": 180, "center_y": 50},
                {"text": "文件传输助手", "left": 130, "top": 120, "right": 260, "bottom": 150, "center_y": 135},
            ],
        )
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.target_switch_surface_state = lambda *args, **kwargs: {"ok": True, "reason": "surface_ready"}
        sidecar_mod.active_chat_matches = lambda *args, **kwargs: False

        def fake_parse_sessions(items, image_size, screenshot=None):
            parse_call_count["count"] += 1
            if parse_call_count["count"] == 1:
                return []
            return [{"name": "新数据测试", "center_y": 188, "left": 95, "right": 190}]

        sidecar_mod.parse_sessions_from_ocr = fake_parse_sessions
        sidecar_mod.clear_sidebar_search_box_without_select_all = (
            lambda hwnd, search_x, search_y, target_hint="", geometry=None, artifact_dir=None: calls.__setitem__("clear", calls["clear"] + 1)
            or {"ok": True, "method": "test_clear"}
        )
        sidecar_mod.type_sidebar_search_query = (
            lambda hwnd, target: calls.__setitem__("type", calls["type"] + 1) or {"ok": True, "method": "sendinput_unicode"}
        )
        sidecar_mod.capture_wechat = lambda hwnd, artifact_dir=None, label="open_chat": (screenshot, f"{label}.png")
        sidecar_mod.run_ocr = lambda image: [
            {"text": "新数据测试", "left": 95, "top": 172, "right": 190, "bottom": 204, "center_y": 188}
        ]
        sidecar_mod.activate_session_candidate = (
            lambda *args, **kwargs: calls.__setitem__("activate", calls["activate"] + 1) or True
        )

        def fake_key_press(key: int) -> None:
            if key == sidecar_mod.win32con.VK_RETURN:
                calls["key_return"] += 1

        sidecar_mod.key_press = fake_key_press
        sidecar_mod.time.sleep = lambda seconds: None
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        assert_true(opened is True, f"visible search result should open target chat: {calls}")
        assert_true(calls["clear"] == 1 and calls["type"] == 1, f"search should run once: {calls}")
        assert_true(calls["activate"] == 1, f"visible result should be clicked once: {calls}")
        assert_true(calls["key_return"] == 0, f"default search fallback must not press Enter: {calls}")
    finally:
        if previous_search_fallback is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK"] = previous_search_fallback
        if previous_enter_fallback is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK"] = previous_enter_fallback
        for name, value in originals.items():
            if name == "sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_open_chat_search_fallback_stops_after_single_search_attempt_by_default() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    _register_compat_image_layout(sidecar_mod, screenshot, hwnd=1001)
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    previous_search_fallback = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK")
    previous_enter_fallback = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK")
    previous_retry_fallback = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_RETRY_AFTER_SEARCH")
    originals = {
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "active_chat_matches": sidecar_mod.active_chat_matches,
        "parse_sessions_from_ocr": sidecar_mod.parse_sessions_from_ocr,
        "clear_sidebar_search_box_without_select_all": sidecar_mod.clear_sidebar_search_box_without_select_all,
        "type_sidebar_search_query": sidecar_mod.type_sidebar_search_query,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr_traced": sidecar_mod.run_ocr_traced,
        "activate_session_candidate": sidecar_mod.activate_session_candidate,
        "dismiss_sidebar_search_state": sidecar_mod.dismiss_sidebar_search_state,
        "key_press": sidecar_mod.key_press,
        "sleep": sidecar_mod.time.sleep,
    }
    calls = {"clear": 0, "type": 0, "capture": 0, "activate": 0, "dismiss": 0, "key_return": 0}
    try:
        os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK"] = "1"
        os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK"] = "0"
        os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_RETRY_AFTER_SEARCH", None)
        sidecar_mod.ensure_main_session_list = lambda hwnd, artifact_dir=None: (
            screenshot,
            [
                {"text": "搜索", "left": 150, "top": 34, "right": 210, "bottom": 66, "center_x": 180, "center_y": 50},
                {"text": "文件传输助手", "left": 130, "top": 120, "right": 260, "bottom": 150, "center_y": 135},
            ],
        )
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.target_switch_surface_state = lambda *args, **kwargs: {"ok": True, "reason": "surface_ready"}
        sidecar_mod.active_chat_matches = lambda *args, **kwargs: False
        sidecar_mod.parse_sessions_from_ocr = lambda *args, **kwargs: []
        sidecar_mod.clear_sidebar_search_box_without_select_all = (
            lambda hwnd, search_x, search_y, target_hint="", geometry=None, artifact_dir=None: calls.__setitem__("clear", calls["clear"] + 1)
            or {"ok": True, "method": "test_clear"}
        )
        sidecar_mod.type_sidebar_search_query = (
            lambda hwnd, target: calls.__setitem__("type", calls["type"] + 1) or {"ok": True, "method": "clipboard"}
        )
        sidecar_mod.capture_wechat = (
            lambda hwnd, artifact_dir=None, label="open_chat": calls.__setitem__("capture", calls["capture"] + 1)
            or (screenshot, f"{label}.png")
        )
        sidecar_mod.run_ocr_traced = lambda image, purpose, region="full", source="": [
            {"text": "文件传输助手", "left": 86, "top": 120, "right": 210, "bottom": 150, "center_y": 135}
        ]
        sidecar_mod.activate_session_candidate = (
            lambda *args, **kwargs: calls.__setitem__("activate", calls["activate"] + 1) or True
        )
        sidecar_mod.dismiss_sidebar_search_state = (
            lambda *args, **kwargs: calls.__setitem__("dismiss", calls["dismiss"] + 1)
            or {"ok": True, "method": "test_dismiss"}
        )

        def fake_key_press(key: int) -> None:
            if key == sidecar_mod.win32con.VK_RETURN:
                calls["key_return"] += 1

        sidecar_mod.key_press = fake_key_press
        sidecar_mod.time.sleep = lambda seconds: None
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        timing = dict(sidecar_mod._LAST_OPEN_CHAT_TIMING)
        assert_true(opened is False, f"missing search result should stop without opening: {calls}")
        assert_true(calls["clear"] == 1 and calls["type"] == 1, f"search should run exactly once: {calls}")
        assert_true(calls["capture"] == 1, f"default path should not run retry capture: {calls}")
        assert_true(calls["activate"] == 0, f"default path should not click retry candidates: {calls}")
        assert_true(calls["dismiss"] == 1, f"failed search must dismiss search state once: {calls}")
        assert_true(calls["key_return"] == 0, f"enter fallback should remain disabled: {calls}")
        assert_true(
            timing.get("reason") == "target_not_found_after_single_search_attempt",
            f"unexpected stop reason: {timing}",
        )
        assert_true(
            (timing.get("open_chat_search_dismiss_result") or {}).get("ok") is True,
            f"search dismiss result should be recorded: {timing}",
        )
        assert_true("open_chat_retry_capture_ocr_seconds" not in timing, f"retry timing should be absent: {timing}")
    finally:
        if previous_search_fallback is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_FALLBACK"] = previous_search_fallback
        if previous_enter_fallback is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_ENTER_FALLBACK"] = previous_enter_fallback
        if previous_retry_fallback is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_RETRY_AFTER_SEARCH", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_RETRY_AFTER_SEARCH"] = previous_retry_fallback
        for name, value in originals.items():
            if name == "sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_open_chat_blocks_search_when_surface_is_blank() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    screenshot = Image.new("RGB", (980, 860), "white")
    _register_compat_image_layout(sidecar_mod, screenshot, hwnd=1001)
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    originals = {
        "ensure_main_session_list": sidecar_mod.ensure_main_session_list,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "clear_sidebar_search_box_without_select_all": sidecar_mod.clear_sidebar_search_box_without_select_all,
    }
    calls = {"clear": 0}
    try:
        sidecar_mod.ensure_main_session_list = lambda hwnd, artifact_dir=None: (screenshot, [])
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.target_switch_surface_state = lambda *args, **kwargs: {
            "ok": False,
            "online": False,
            "state": "blank_render_detected",
            "reason": "blank_render",
        }
        sidecar_mod.clear_sidebar_search_box_without_select_all = (
            lambda *args, **kwargs: calls.__setitem__("clear", calls["clear"] + 1)
        )
        opened = sidecar_mod.open_chat(1001, "新数据测试", exact=True)
        assert_true(opened is False, f"blank render should not open chat: {opened}")
        assert_true(calls["clear"] == 0, f"blank render must block search clicks: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_sidebar_search_clear_uses_window_image_click() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_escape = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_CLEAR_ESCAPE")
    originals = {
        "basic_send_window_guard": sidecar_mod.basic_send_window_guard,
        "capture_wechat": sidecar_mod.capture_wechat,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "hotkey": sidecar_mod.hotkey,
        "human_window_image_click": sidecar_mod.human_window_image_click,
        "human_window_image_click_in_bounds": sidecar_mod.human_window_image_click_in_bounds,
        "human_client_click": sidecar_mod.human_client_click,
        "key_press": sidecar_mod.key_press,
        "run_ocr_traced": sidecar_mod.run_ocr_traced,
        "sidebar_search_query_text": sidecar_mod.sidebar_search_query_text,
        "sidebar_search_state_detected": sidecar_mod.sidebar_search_state_detected,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "sleep": sidecar_mod.time.sleep,
    }
    calls: dict[str, object] = {"window_click": 0, "client_click": 0, "keys": []}
    try:
        os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_CLEAR_ESCAPE", None)
        sidecar_mod.basic_send_window_guard = lambda hwnd: {"ok": True, "reason": "foreground_ok"}
        def fake_capture(hwnd, *_args, **_kwargs):
            image = Image.new("RGB", (980, 860), "white")
            _register_compat_image_layout(sidecar_mod, image, hwnd=int(hwnd))
            return image, "search.png"

        sidecar_mod.capture_wechat = fake_capture
        sidecar_mod.get_window_geometry = lambda hwnd: {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
        sidecar_mod.hotkey = lambda *_keys: None
        sidecar_mod.human_window_image_click = (
            lambda hwnd, x, y: calls.__setitem__("window_click", int(calls["window_click"]) + 1)
        )
        sidecar_mod.human_window_image_click_in_bounds = (
            lambda hwnd, x, y, **kwargs: calls.__setitem__("window_click", int(calls["window_click"]) + 1)
            or {"ok": True, "x": x, "y": y, "bounds": kwargs.get("bounds")}
        )
        sidecar_mod.human_client_click = (
            lambda hwnd, x, y, **_kwargs: calls.__setitem__("client_click", int(calls["client_click"]) + 1)
        )
        sidecar_mod.key_press = lambda key: calls["keys"].append(key)  # type: ignore[union-attr]
        sidecar_mod.run_ocr_traced = lambda *_args, **_kwargs: [
            {
                "text": "搜索",
                "left": 150,
                "right": 212,
                "top": 50,
                "bottom": 80,
                "center_x": 181,
                "center_y": 65,
            }
        ]
        sidecar_mod.sidebar_search_query_text = lambda *_args, **_kwargs: ""
        sidecar_mod.sidebar_search_state_detected = lambda *_args, **_kwargs: {
            "detected": True,
            "reason": "search_box_active",
        }
        sidecar_mod.target_switch_surface_state = lambda *_args, **_kwargs: {
            "ok": True,
            "state": "chat_surface",
        }
        sidecar_mod.time.sleep = lambda seconds: None
        result = sidecar_mod.clear_sidebar_search_box_without_select_all(1001, 181, 64, target_hint="新数据测试")
        assert_true(result.get("ok") is True, f"search clear should report ok: {result}")
        assert_true(calls["window_click"] == 1, f"search box should use screenshot/window coordinates: {calls}")
        assert_true(calls["client_click"] == 0, f"search box should avoid client-coordinate click drift: {calls}")
        keys = calls["keys"]
        assert_true(isinstance(keys, list), f"keys should be captured: {calls}")
        assert_true(1 <= len(keys) <= 3, f"search clear should avoid mechanical key bursts: {calls}")
        assert_true(sidecar_mod.win32con.VK_ESCAPE not in keys, f"ESC must be opt-in for search clear: {calls}")
    finally:
        if previous_escape is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_CLEAR_ESCAPE", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_CLEAR_ESCAPE"] = previous_escape
        for name, value in originals.items():
            if name == "sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_sidebar_search_clear_checks_window_guard_before_keyboard() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    originals = {
        "basic_send_window_guard": sidecar_mod.basic_send_window_guard,
        "human_window_image_click": sidecar_mod.human_window_image_click,
        "key_press": sidecar_mod.key_press,
        "sleep": sidecar_mod.time.sleep,
    }
    calls = {"click": 0, "keys": 0}
    try:
        sidecar_mod.basic_send_window_guard = lambda hwnd: {"ok": False, "reason": "foreground_not_wechat_target"}
        sidecar_mod.human_window_image_click = lambda hwnd, x, y: (calls.__setitem__("click", calls["click"] + 1) or {"ok": True})
        sidecar_mod.key_press = lambda key: calls.__setitem__("keys", calls["keys"] + 1)
        sidecar_mod.time.sleep = lambda seconds: None
        result = sidecar_mod.clear_sidebar_search_box_without_select_all(1001, 122, 64, target_hint="新数据测试")
        assert_true(result.get("ok") is False, f"guard failure should block search clear: {result}")
        assert_true(result.get("reason") == "window_guard_failed_before_search_clear", f"wrong block reason: {result}")
        assert_true(calls == {"click": 0, "keys": 0}, f"guard failure must not click or type: {calls}")
    finally:
        for name, value in originals.items():
            if name == "sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_type_sidebar_search_query_defaults_to_clipboard_with_guard() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    previous_method = os.environ.get("WECHAT_WIN32_OCR_TARGET_SEARCH_INPUT_METHOD")
    originals = {
        "basic_send_window_guard": sidecar_mod.basic_send_window_guard,
        "clipboard_copy": sidecar_mod.clipboard_copy,
        "hotkey": sidecar_mod.hotkey,
        "type_text_with_sendinput_unicode": sidecar_mod.type_text_with_sendinput_unicode,
        "sleep": sidecar_mod.time.sleep,
    }
    calls = {"clipboard": 0, "hotkey": 0, "sendinput": 0}
    try:
        os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_INPUT_METHOD", None)
        sidecar_mod.basic_send_window_guard = lambda hwnd: {"ok": True, "reason": "foreground_ok"}
        sidecar_mod.clipboard_copy = lambda text: calls.__setitem__("clipboard", calls["clipboard"] + 1)
        sidecar_mod.hotkey = lambda modifier, key: calls.__setitem__("hotkey", calls["hotkey"] + 1)
        sidecar_mod.type_text_with_sendinput_unicode = (
            lambda *args, **kwargs: calls.__setitem__("sendinput", calls["sendinput"] + 1) or {"ok": True}
        )
        sidecar_mod.time.sleep = lambda seconds: None
        result = sidecar_mod.type_sidebar_search_query(1001, "文件传输助手")
        assert_true(result.get("ok") is True and result.get("method") == "clipboard", f"expected clipboard default: {result}")
        assert_true(calls == {"clipboard": 1, "hotkey": 1, "sendinput": 0}, f"default search input should not use sendinput: {calls}")
    finally:
        if previous_method is None:
            os.environ.pop("WECHAT_WIN32_OCR_TARGET_SEARCH_INPUT_METHOD", None)
        else:
            os.environ["WECHAT_WIN32_OCR_TARGET_SEARCH_INPUT_METHOD"] = previous_method
        for name, value in originals.items():
            if name == "sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_sidebar_search_state_detection_uses_focus_indicator_and_global_search_text() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    focused = Image.new("RGB", (980, 860), (32, 32, 32))
    draw = ImageDraw.Draw(focused)
    draw.rectangle([150, 53, 300, 86], outline=(12, 134, 85), width=2)
    normal = Image.new("RGB", (980, 860), (32, 32, 32))
    _register_compat_image_layout(sidecar_mod, focused, hwnd=1001)
    _register_compat_image_layout(sidecar_mod, normal, hwnd=1001)
    assert_true(
        sidecar_mod.sidebar_search_focus_indicator_detected(focused, geometry),
        "green focused search border should be detected",
    )
    assert_true(
        not sidecar_mod.sidebar_search_focus_indicator_detected(normal, geometry),
        "normal dark sidebar without green border should not be treated as search focus",
    )
    global_search = sidecar_mod.sidebar_search_state_detected(
        normal,
        [{"text": "搜一搜"}, {"text": "朋友圈"}],
        geometry=geometry,
    )
    assert_true(global_search.get("detected") is True, f"global search page should be detected: {global_search}")


def test_dismiss_sidebar_search_state_retries_until_search_focus_is_gone() -> None:
    sidecar_mod = sys.modules["apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar"]
    geometry = {"left": 0, "top": 0, "right": 980, "bottom": 860, "width": 980, "height": 860}
    focused = Image.new("RGB", (980, 860), (32, 32, 32))
    draw = ImageDraw.Draw(focused)
    draw.rectangle([98, 53, 274, 86], outline=(12, 134, 85), width=2)
    normal = Image.new("RGB", (980, 860), (32, 32, 32))
    originals = {
        "basic_send_window_guard": sidecar_mod.basic_send_window_guard,
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "key_press": sidecar_mod.key_press,
        "hotkey": sidecar_mod.hotkey,
        "human_window_image_click_in_bounds": sidecar_mod.human_window_image_click_in_bounds,
        "capture_wechat": sidecar_mod.capture_wechat,
        "run_ocr_traced": sidecar_mod.run_ocr_traced,
        "target_switch_surface_state": sidecar_mod.target_switch_surface_state,
        "sleep": sidecar_mod.time.sleep,
    }
    calls = {"keys": 0, "hotkeys": 0, "clicks": 0, "captures": 0}
    try:
        sidecar_mod.basic_send_window_guard = lambda hwnd: {"ok": True, "reason": "foreground_ok"}
        sidecar_mod.get_window_geometry = lambda hwnd: geometry
        sidecar_mod.key_press = lambda key: calls.__setitem__("keys", calls["keys"] + 1)
        sidecar_mod.hotkey = lambda *args: calls.__setitem__("hotkeys", calls["hotkeys"] + 1)
        sidecar_mod.human_window_image_click_in_bounds = (
            lambda *args, **kwargs: calls.__setitem__("clicks", calls["clicks"] + 1) or {"ok": True}
        )

        def fake_capture(hwnd, artifact_dir=None, label="open_chat"):
            calls["captures"] += 1
            image = focused if calls["captures"] <= 2 else normal
            _register_compat_image_layout(sidecar_mod, image, hwnd=int(hwnd))
            return image, f"{label}_{calls['captures']}.png"

        sidecar_mod.capture_wechat = fake_capture
        sidecar_mod.run_ocr_traced = lambda image, purpose, region="full", source="": (
            [
                {
                    "text": "搜索",
                    "left": 150,
                    "right": 212,
                    "top": 50,
                    "bottom": 80,
                    "center_x": 181,
                    "center_y": 65,
                }
            ]
        )
        sidecar_mod.target_switch_surface_state = lambda *args, **kwargs: {"ok": True, "reason": "surface_ready"}
        sidecar_mod.time.sleep = lambda seconds: None
        result = sidecar_mod.dismiss_sidebar_search_state(
            1001,
            target_hint="文件传输助手",
            geometry=geometry,
            artifact_dir="runtime/test",
        )
        assert_true(result.get("ok") is True, f"dismiss should succeed after focus clears: {result}")
        assert_true(result.get("attempts") == 1, f"dismiss should clear and verify in one guarded round: {result}")
        assert_true(
            calls == {"keys": 1, "hotkeys": 1, "clicks": 2, "captures": 4},
            f"dismiss should clear search then click a fresh blank header target without ESC: {calls}",
        )
    finally:
        for name, value in originals.items():
            if name == "sleep":
                sidecar_mod.time.sleep = value
            else:
                setattr(sidecar_mod, name, value)


def test_rpa_action_layer_avoids_fixed_sleep_cadence() -> None:
    source_path = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr_sidecar.py"
    activation_path = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr" / "window_activation.py"
    source = source_path.read_text(encoding="utf-8")
    activation_source = activation_path.read_text(encoding="utf-8")
    sidecar_action_functions = {
        "activate_session_candidate",
        "clear_sidebar_search_box_without_select_all",
        "confirm_input_token_via_clipboard",
        "ensure_left_button_released",
        "ensure_visible_wechat_window",
        "hotkey",
        "key_press",
        "normalize_wechat_window",
        "scroll_chat_history",
        "scroll_chat_to_latest",
    }
    activation_action_functions = {"activate_window_with_dependencies"}
    fixed_sleeps: list[str] = []
    helper_hits: set[str] = set()
    sources = (
        ("sidecar", ast.parse(source), sidecar_action_functions),
        ("window_activation", ast.parse(activation_source), activation_action_functions),
    )
    for label, tree, action_functions in sources:
        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef) or node.name not in action_functions:
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                if isinstance(call.func, ast.Name) and call.func.id == "humanized_action_sleep":
                    helper_hits.add(node.name)
                if isinstance(call.func, ast.Name) and call.func.id == "humanized_sleep_ms":
                    helper_hits.add(node.name)
                if isinstance(call.func, ast.Attribute) and call.func.attr == "humanized_action_sleep":
                    helper_hits.add(node.name)
                if isinstance(call.func, ast.Attribute) and call.func.attr == "humanized_sleep_ms":
                    helper_hits.add(node.name)
                if (
                    isinstance(call.func, ast.Attribute)
                    and call.func.attr == "sleep"
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "time"
                    and call.args
                    and isinstance(call.args[0], ast.Constant)
                    and isinstance(call.args[0].value, (int, float))
                ):
                    fixed_sleeps.append(f"{label}:{node.name}:{call.lineno}:{call.args[0].value}")
    assert_true(not fixed_sleeps, f"RPA action functions should not use fixed sleep cadence: {fixed_sleeps}")
    action_functions = sidecar_action_functions | activation_action_functions
    missing_helpers = sorted(action_functions - helper_hits - {"ensure_visible_wechat_window"})
    assert_true(not missing_helpers, f"RPA action functions should use humanized_action_sleep: {missing_helpers}")
    send_transaction_start = source.index("def execute_send_transaction(")
    send_transaction_end = source.index(
        "\ndef send_with_visual_input(",
        send_transaction_start,
    )
    send_transaction_source = source[
        send_transaction_start:send_transaction_end
    ]
    assert_true(
        "paste_text_with_confirmation(" in send_transaction_source
        and "safe_send_trigger(" in send_transaction_source,
        "send transaction should delegate pacing and the physical trigger to the shared action helpers",
    )
    paste_start = source.index("def paste_text_with_confirmation(")
    paste_end = source.index(
        "\ndef safe_send_trigger(",
        paste_start,
    )
    paste_source = source[paste_start:paste_end]
    assert_true(
        paste_source.index('"wait_before_final_send_frame"')
        < paste_source.index('label=f"send_input_probe_{attempt}"'),
        "the final send frame must be captured after post-input pacing",
    )




def test_scroll_actions_randomize_wheel_and_cursor_cadence() -> None:
    source_path = PROJECT_ROOT / "apps" / "wechat_ai_customer_service" / "adapters" / "wechat_win32_ocr_sidecar.py"
    source = source_path.read_text(encoding="utf-8")
    history_start = source.find("def scroll_chat_history")
    latest_start = source.find("def scroll_chat_to_latest")
    capture_start = source.find("def capture_wechat")
    history_source = source[history_start:latest_start]
    latest_source = source[latest_start:capture_start]
    assert_true(
        "_current_message_viewport_scroll_point(hwnd)" in history_source,
        "history scroll must derive its cursor from the current message viewport snapshot",
    )
    assert_true(
        'invalidate_layout_snapshot(hwnd, reason="scroll_started")' in history_source,
        "scroll must invalidate the frame whose message coordinates it changes",
    )
    assert_true("random.choice([-1, 0, 1])" in history_source, "history scroll should vary wheel units")
    assert_true('"cursor"' in history_source, "history scroll audit should record final cursor point")
    assert_true("actual_attempts" in latest_source, "scroll-to-latest should vary actual attempt count")
    assert_true("random.randint(5, 7)" in latest_source, "scroll-to-latest should vary wheel units")
    assert_true("humanized_action_sleep(85, 180)" in latest_source, "scroll-to-latest should avoid fixed cadence")


def main() -> int:
    tests = [
        test_sidecar_script_bootstraps_project_root_without_pythonpath,
        test_sidecar_help_exposes_stable_actions_and_flags,
        test_sidecar_contract_validation_failure_is_json_without_window_probe,
        test_sidecar_facade_exports_contract_surface,
        test_run_sidecar_cli_accepts_visible_session_candidate,
        test_run_sidecar_cli_accepts_chat_fact_roi_ocr,
        test_run_sidecar_cli_accepts_same_frame_full_ocr_evidence,
        test_voice_daemon_request_preserves_formal_action_identity,
        test_messages_daemon_request_preserves_chat_fact_roi_ocr_mode,
        test_parse_sessions_from_ocr,
        test_sessions_payload_reports_unresolved_layout_instead_of_empty_success,
        test_sidebar_visible_list_enhanced_ocr_recovers_pinned_gray_sessions,
        test_parse_sessions_detects_visual_unread_red_dot,
        test_parse_sessions_normalizes_truncated_file_transfer,
        test_parse_sessions_normalizes_file_transfer_with_mixed_ellipsis_time,
        test_parse_sessions_strips_standalone_relative_day_suffix,
        test_parse_sessions_keeps_truncated_remark_code_title_with_time_suffix,
        test_parse_sessions_preserves_duplicate_display_names_with_session_keys,
        test_add_friend_query_normalization_prefers_phone_digits,
        test_add_friend_search_result_detection_from_ocr,
        test_add_friend_surface_classification,
        test_add_friend_surface_readiness_blocks_blank_or_empty_ocr,
        test_connector_add_friend_builds_win32_ocr_request,
        test_add_friend_rpa_env_does_not_create_a_second_window_policy,
        test_add_friend_entry_click_script_keeps_render_recovery_opt_in,
        test_add_friend_menu_click_handles_stale_dialog_hwnd,
        test_add_friend_uses_serialized_human_pacing,
        test_add_friend_query_input_uses_digit_key_presses_by_default,
        test_add_friend_query_blocks_non_numeric_sendinput_without_opt_in,
        test_add_friend_optional_field_fill_disabled_by_default,
        test_message_probe_tokens_prefer_semantic_body_after_live_marker,
        test_parse_messages_from_ocr,
        test_v0957_private_multiline_customer_uses_one_avatar_anchored_bubble,
        test_v0957_private_multiline_self_and_single_line_roles_remain_stable,
        test_v0957_repeated_same_avatar_crop_merges_but_distinct_avatars_do_not,
        test_v0957_private_multiline_rejects_missing_conflicting_and_out_of_bounds_evidence,
        test_v0957_private_text_group_does_not_absorb_media_or_cards,
        test_v0957_group_chat_never_calls_private_multiline_rule,
        test_v0957_mutation_disabling_avatar_continuation_reproduces_incident,
        test_parse_messages_strips_voice_duration_prefix_after_transcription,
        test_parse_messages_skips_file_card_footer_noise,
        test_parse_messages_marks_unconverted_voice_as_voice_placeholder,
        test_parse_messages_labels_private_left_side_as_customer,
        test_parse_messages_keeps_group_left_side_unknown,
        test_parse_messages_keeps_low_visible_bubble_lines,
        test_parse_messages_excludes_left_input_draft_residue,
        test_parse_messages_classifies_wide_right_bubbles_as_self,
        test_parse_messages_classifies_light_and_dark_left_bubbles_as_non_self,
        test_parse_messages_classifies_light_and_dark_right_bubbles_as_self,
        test_parse_messages_does_not_let_role_v2_leak_input_or_cross_bubble_state,
        test_parse_messages_outputs_message_envelope_fields,
        test_c2_observations_are_standalone_without_business_contract_file,
        test_messages_frame_reuses_screenshot_and_falls_back_to_same_frame_title_roi,
        test_send_fact_roi_message_miss_falls_back_on_same_frame,
        test_input_text_detection_bounds_excludes_toolbar_from_click_surface,
        test_reused_frame_skips_title_roi_when_full_ocr_already_matches,
        test_reused_frame_title_roi_still_blocks_wrong_target,
        test_voice_prepare_frame_blocks_action_when_target_is_wrong,
        test_history_snapshot_merge_orders_and_dedupes,
        test_anchor_match_supports_content_and_reply_keys,
        test_message_noise_filters_relative_timestamps,
        test_connector_helpers,
        test_send_geometry_guard,
        test_send_and_input_regions_come_from_current_layout_snapshot,
        test_client_click_surface_jitter_has_enough_entropy,
        test_voice_transcribe_target_prefers_visible_convert_button,
        test_voice_transcribe_target_processes_unconverted_voice_bottom_up,
        test_voice_transcribe_context_anchor_can_skip_already_transcribed_anchor,
        test_voice_transcribe_mixed_candidates_keep_bottom_up_order,
        test_voice_transcribe_self_voice_uses_context_menu_anchor,
        test_voice_transcribe_target_covers_left_and_right_voice_states,
        test_voice_transcribe_click_jitter_uses_candidate_pool,
        test_voice_transcribe_visual_self_voice_bubble_anchor_when_ocr_misses_duration,
        test_voice_transcribe_visual_self_anchor_is_not_expanded_to_avatar_edge,
        test_voice_transcribe_visual_self_anchor_skips_green_text_bubble,
        test_voice_transcribe_duration_anchor_accepts_icon_noise,
        test_voice_transcribe_context_menu_item_does_not_require_chat_surface,
        test_voice_transcribe_context_menu_collapse_marks_already_transcribed,
        test_voice_transcribe_visual_button_score_rejects_dark_background_red_dot,
        test_send_rate_guard,
        test_wechat_rpa_lock_recovers_stale_lock_and_times_out_on_live_lock,
        test_uia_control_selection_prefers_chatbox,
        test_startup_capability_decision,
        test_startup_self_check_uses_interactive_probe_env,
        test_connector_interactive_capabilities_passes_probe_env,
        test_connector_interactive_status_passes_probe_env,
        test_connector_fresh_session_discovery_passes_probe_env,
        test_connector_passive_session_poll_keeps_probe_env_empty,
        test_connector_interactive_capabilities_reports_tray_hidden_window_without_restore,
        test_connector_passive_status_does_not_recover_minimized_window,
        test_interactive_probe_does_not_restore_tray_hidden_window,
        test_connector_interactive_status_reports_blank_render_without_auto_recovery_by_default,
        test_connector_capabilities_skips_reserve_after_blank_render_stop,
        test_connector_interactive_status_recovers_blank_render_when_explicitly_enabled,
        test_sidecar_recover_render_reports_disabled_by_default,
        test_sidecar_recover_render_enters_visible_quick_login_when_explicitly_enabled,
        test_startup_evaluates_nested_rpa_geometry_failure,
        test_preflight_uses_interactive_status_probe,
        test_adaptive_window_points,
        test_session_match_and_click_x,
        test_session_click_candidate_points_spread_across_row,
        test_active_chat_matches_file_transfer_alias,
        test_active_chat_matches_wrapped_title_text,
        test_active_chat_matches_ignores_group_speaker_label_below_title_roi,
        test_active_chat_matches_rejects_other_chat_body_sender_as_title,
        test_active_chat_matches_unread_badge_and_roi_edge,
        test_active_chat_matches_real_981_title_left_edge,
        test_chat_regions_follow_structural_layout_boundaries,
        test_file_transfer_simulated_inbound_fallback,
        test_fast_confirmation_still_enqueues_file_transfer_loopback,
        test_probe_modes_separate_passive_reads_from_active_business_actions,
        test_low_disturbance_read_and_action_budget_defaults,
        test_rpa_action_pacing_covers_keyboard_mouse_and_window_image_clicks,
        test_passive_probe_window_discovery_is_non_interactive,
        test_interactive_probe_restores_offscreen_visible_window,
        test_capture_geometry_guard_and_window_selection,
        test_window_selection_prefers_real_wechat_title_over_weixin_shell,
        test_window_selection_prefers_large_actionable_window_over_quick_login_title,
        test_window_selection_prefers_readable_window_over_larger_blank_window,
        test_dismiss_blank_foreground_minimizes_only_blank_wechat_window,
        test_auxiliary_wechat_shell_is_blocked,
        test_normalize_wechat_window_uses_current_monitor_work_area_and_dpi_bucket,
        test_capabilities_success_exposes_top_level_geometry,
        test_blank_render_detection_for_empty_white_capture,
        test_blank_render_detection_for_bordered_white_capture,
        test_send_guard_blocks_blank_render_before_file_transfer_blind_send,
        test_quick_login_detection,
        test_quick_login_auto_enter_uses_human_client_click,
        test_blocking_screen_ignores_normal_chat_login_words,
        test_blocking_screen_detects_wechat_storage_full_dialog,
        test_service_subview_back_target_detection,
        test_service_container_wrong_target_is_hard_stop,
        test_service_container_visible_sidebar_row_is_not_hard_stop,
        test_validate_active_send_target_blocks_service_container_wrong_target,
        test_connector_rpa_priority_and_wxauto_reserve_toggle,
        test_send_verify_handles_split_multiline_messages,
        test_send_verify_tolerates_common_ocr_noise_on_long_self_reply,
        test_blind_send_without_ocr_verification_fallback,
        test_guarded_send_confirmation_fallback,
        test_fast_send_confirmation_skips_slow_message_read_when_guard_is_strong,
        test_invalid_window_handle_is_hard_stop_not_recovery,
        test_daemon_invalid_window_handle_is_hard_stop,
        test_sidecar_exception_payload_marks_invalid_window_handle,
        test_send_text_invalid_window_handle_skips_wxauto4_reserve,
        test_foreign_overlay_capture_filter_and_blind_target_gate,
        test_blind_target_confirmation_uses_sidebar_match_when_title_missing,
        test_humanized_chunk_text_and_settings,
        test_adaptive_humanized_input_speed_profiles,
        test_adaptive_humanized_input_clamps_live_wide_waits_by_profile,
        test_sendinput_unicode_text_entry_helpers,
        test_sendinput_unicode_aborts_when_window_guard_fails,
        test_send_trigger_mode_defaults_to_enter_only,
        test_safe_send_trigger_persists_journal_before_enter,
        test_input_text_region_state_distinguishes_blank_and_text,
        test_focused_blank_input_ignores_caret_and_toolbar_pixels,
        test_short_visual_draft_still_blocks_automatic_typing,
        test_input_region_visual_delta_confirmation,
        test_input_fast_visual_confirm_keeps_before_ocr_and_skips_after_ocr,
        test_input_after_roi_confirmation_uses_input_region_ocr_without_full_ocr,
        test_input_after_roi_confirmation_falls_back_to_full_ocr_when_token_missing,
        test_input_region_soft_blank_noise_allows_post_clear_progress,
        test_dynamic_input_region_excludes_message_viewport,
        test_send_rpa_env_enables_strict_focus_single_confirm_and_blank_retry,
        test_activate_window_debounces_aggressive_refocus,
        test_non_retryable_input_failure_detects_focus_loss,
        test_foreground_guard_zero_hwnd_cannot_be_bypassed_by_legacy_env,
        test_foreground_guard_zero_hwnd_blocks_when_disabled,
        test_recover_send_window_guard_does_not_activate_foreground_mismatch,
        test_recover_send_window_guard_stops_after_two_failed_attempts,
        test_recover_send_window_guard_does_not_retry_non_focus_failures,
        test_send_payload_stops_before_input_after_two_focus_recovery_failures,
        test_blank_input_focus_retry_keeps_single_confirm_semantics,
        test_validate_active_send_target_exposes_internal_timing,
        test_validate_active_send_target_accepts_right_panel_roi_without_full_ocr,
        test_validate_active_send_target_roi_falls_back_when_surface_is_weak,
        test_validate_active_send_target_roi_rejects_visible_wrong_chat_without_full_ocr,
        test_validate_active_send_target_roi_falls_back_on_soft_blocking_text,
        test_validate_active_send_target_seeds_only_safe_surface_ocr,
        test_open_chat_reuses_prevalidation_ocr_seed_for_initial_main_list,
        test_prevalidation_ocr_seed_respects_target_and_geometry,
        test_open_chat_discards_prevalidation_ocr_seed_for_session_subview,
        test_send_payload_uses_single_fresh_baseline_before_typing,
        test_send_payload_exposes_optional_timing_without_contract_changes,
        test_send_payload_reuses_strict_guard_input_region_seed_for_before_check,
        test_send_payload_blocks_stale_single_frame_baseline_when_active_target_changed,
        test_activate_session_candidate_single_click_on_unconfirmed_target,
        test_activate_session_candidate_passive_confirm_without_second_click,
        test_activate_session_candidate_blocks_service_container_wrong_target_before_click,
        test_c2_visible_locate_can_switch_away_from_service_container_page,
        test_activate_session_candidate_accepts_selected_session_confirmation,
        test_open_chat_does_not_search_after_visible_candidate_unconfirmed,
        test_open_chat_blocks_search_when_initial_ocr_unavailable,
        test_open_chat_search_fallback_disabled_by_default,
        test_open_chat_search_fallback_clicks_visible_result_without_enter_when_enabled,
        test_open_chat_search_fallback_stops_after_single_search_attempt_by_default,
        test_open_chat_blocks_search_when_surface_is_blank,
        test_c2_open_chat_with_session_key_short_circuits_when_current_target_confirmed,
        test_sidebar_search_clear_uses_window_image_click,
        test_sidebar_search_clear_checks_window_guard_before_keyboard,
        test_type_sidebar_search_query_defaults_to_clipboard_with_guard,
        test_sidebar_search_state_detection_uses_focus_indicator_and_global_search_text,
        test_dismiss_sidebar_search_state_retries_until_search_focus_is_gone,
        test_rpa_action_layer_avoids_fixed_sleep_cadence,
        test_scroll_actions_randomize_wheel_and_cursor_cadence,
    ]
    passed = 0
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
        passed += 1
    print(f"All {passed} WeChat Win32/OCR compatibility checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
