"""Smoke checks for the minimal WeChat add_friend live package."""

from __future__ import annotations

import sys
import tempfile
import json
from pathlib import Path
from unittest.mock import patch


PROJECT_ROOT = Path(__file__).resolve().parents[3]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def assert_true(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def test_required_files_exist() -> None:
    required = [
        "apps/__init__.py",
        "apps/wechat_ai_customer_service/__init__.py",
        "apps/wechat_ai_customer_service/README.md",
        "apps/wechat_ai_customer_service/docs/add_friend_rpa_pr_readiness_20260616.md",
        "apps/wechat_ai_customer_service/requirements-add-friend.txt",
        "apps/wechat_ai_customer_service/wechat_message_envelope.py",
        "apps/wechat_ai_customer_service/wechat_message_normalizer.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_actions.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_artifacts.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_contract.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_diagnostics.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_flow.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_flow_context.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_flow_events.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_layout.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_locator.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_ocr.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_pacing.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_payloads.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_result_mapping.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_routes.py",
        "apps/wechat_ai_customer_service/adapters/add_friend_screenshot.py",
        "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr_sidecar.py",
        "apps/wechat_ai_customer_service/adapters/wechat_connector.py",
        "apps/wechat_ai_customer_service/scripts/run_wechat_add_friend_entry_click_plan_windows.ps1",
        "apps/wechat_ai_customer_service/scripts/check_wechat_add_friend_entry_click_latest.ps1",
    ]
    for relative_path in required:
        assert_true((PROJECT_ROOT / relative_path).exists(), f"missing required file: {relative_path}")


def test_requirements_cover_live_imports() -> None:
    requirements = (PROJECT_ROOT / "apps/wechat_ai_customer_service/requirements-add-friend.txt").read_text(
        encoding="utf-8"
    )
    for package_name in ["pillow", "pywin32", "pyperclip", "rapidocr-onnxruntime", "psutil"]:
        assert_true(package_name in requirements.lower(), f"missing dependency: {package_name}")


def test_entry_click_script_defaults_are_low_disturbance() -> None:
    script = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/scripts/run_wechat_add_friend_entry_click_plan_windows.ps1"
    ).read_text(
        encoding="utf-8"
    )
    assert_true(
        "[switch]$NormalizeWindow" not in script
        and "WECHAT_WIN32_OCR_WINDOW_NORMALIZE" not in script,
        "the operator script must not create a second switch that can bypass mandatory normalization",
    )
    assert_true(
        "[switch]$AllowRenderRecovery" in script
        and 'WECHAT_WIN32_OCR_RENDER_RECOVERY_AUTO = $(if ($AllowRenderRecovery) { "1" } else { "0" })' in script,
        "render recovery must default to off",
    )
    for removed in [
        "run_wechat_add_friend_live.ps1",
        "run_wechat_add_friend_plan.ps1",
        "run_wechat_add_friend_entry_plan.ps1",
    ]:
        assert_true(
            not (PROJECT_ROOT / f"apps/wechat_ai_customer_service/scripts/{removed}").exists(),
            f"removed add_friend script should not exist: {removed}",
        )


def test_entry_click_script_is_main_review_entry() -> None:
    script = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/scripts/run_wechat_add_friend_entry_click_plan_windows.ps1"
    ).read_text(encoding="utf-8")
    assert_true('"add-friend-entry-click-plan-windows"' in script, "entry-click script must call the Windows main route")
    for token in ["VerifyMessage", "RemarkName", "RemarkCode", "--verify-message", "--remark-name", "--remark-code"]:
        assert_true(token in script, f"entry-click script must expose formal field: {token}")
    assert_true('"--sales-name"' not in script, "entry-click main route must not pass removed sales-name")
    assert_true('"--remark"' not in script, "entry-click main route must not pass removed remark")
    assert_true("add_friend_entry_click_review.html" in script, "entry-click script must write HTML review")
    assert_true("add_friend_entry_click_review.json" in script, "entry-click script must write JSON review")
    assert_true("runtime\\add_friend_entry_click_plan_windows\\latest" in script, "entry-click script must update the Windows adaptive latest report")
    assert_true("Start-Process -FilePath" in script, "review open command must use FilePath for Windows PowerShell")


def test_entry_click_latest_check_script_contract() -> None:
    script = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/scripts/check_wechat_add_friend_entry_click_latest.ps1"
    ).read_text(encoding="utf-8")
    for token in [
        "add_friend_entry_click_plan.json",
        "add_friend_entry_click_review.json",
        "ExpectedVerifyMessage",
        "ExpectedRemarkName",
        "ExpectedRemarkCode",
        "invite_sent",
        'ExpectedResultCode -ne "already_friend"',
        "add_friend.step_events.v1",
        "native_diagnostic_events",
        "diagnostic_events",
        "invite_confirm_after_click",
        "add_contact_search_terminal",
        "already_friend",
        "Route",
        "ArtifactScope",
        "add_friend_entry_click_plan_windows",
    ]:
        assert_true(token in script, f"latest check script missing contract token: {token}")
    assert_true("exit 1" in script and "exit 0" in script, "latest check script must be CI-friendly")


def test_add_friend_readme_formal_contract() -> None:
    readme = (PROJECT_ROOT / "apps/wechat_ai_customer_service/README.md").read_text(encoding="utf-8")
    readiness = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/docs/add_friend_rpa_pr_readiness_20260616.md"
    ).read_text(encoding="utf-8")
    for text, name in [(readme, "README"), (readiness, "readiness doc")]:
        assert_true("add-friend-entry-click-plan-windows" in text, f"{name} must name the stable add_friend route")
        assert_true("add-friend-entry-click-plan-windows" in text, f"{name} must name the Windows alias or handoff route")
        for token in ["verify_message", "remark_name", "remark_code", "TASK_PAYLOAD_INVALID", "invite_sent"]:
            assert_true(token in text, f"{name} missing formal contract token: {token}")
        assert_true("phone_or_wechat" in text, f"{name} must document phone_or_wechat")
        success_block = text.split("失败", 1)[0]
        assert_true(
            "already_friend" not in success_block,
            f"{name} must not list already_friend as a successful post-confirm result",
        )
    assert_true("-Remark " not in readme, "README Windows main-route example must not use legacy -Remark")
    assert_true("-Greeting " not in readme, "README Windows main-route example must not use legacy -Greeting")
    for token in [
        "Package Contents",
        "PR Description Draft",
        "Windows 2026-06-16 实机回归结论",
        "Windows real-machine regression completed for the formal happy path and formal field-contract failures",
        "check_wechat_add_friend_entry_click_latest.ps1",
    ]:
        assert_true(token in readiness, f"readiness doc missing PR handoff section: {token}")


def test_add_friend_artifact_layout_contract() -> None:
    from datetime import datetime

    from apps.wechat_ai_customer_service.adapters.add_friend_artifacts import (
        ADD_FRIEND_ENTRY_CLICK_PLAN_JSON,
        ADD_FRIEND_ENTRY_CLICK_REVIEW_HTML,
        ADD_FRIEND_ENTRY_CLICK_REVIEW_JSON,
        ADD_FRIEND_ENTRY_CLICK_STDERR_LOG,
        ADD_FRIEND_ENTRY_CLICK_STDOUT_JSON,
        ADD_FRIEND_LATEST_DIR,
        ADD_FRIEND_RUNTIME_DIR,
        ADD_FRIEND_WINDOWS_ARTIFACT_SCOPE,
        add_friend_artifact_manifest,
        add_friend_artifact_scope,
        add_friend_entry_click_artifact_paths,
        add_friend_latest_dir,
        add_friend_route_artifact_root,
        add_friend_timestamp_id,
        add_friend_timestamp_run_dir,
    )
    from apps.wechat_ai_customer_service.adapters.add_friend_routes import ADD_FRIEND_MAIN_ROUTE

    assert_true(ADD_FRIEND_RUNTIME_DIR == "runtime", f"runtime dir mismatch: {ADD_FRIEND_RUNTIME_DIR}")
    assert_true(ADD_FRIEND_LATEST_DIR == "latest", f"latest dir mismatch: {ADD_FRIEND_LATEST_DIR}")
    assert_true(ADD_FRIEND_WINDOWS_ARTIFACT_SCOPE == "add_friend_entry_click_plan_windows", "Windows artifact scope constant mismatch")
    assert_true(add_friend_artifact_scope(ADD_FRIEND_MAIN_ROUTE) == ADD_FRIEND_WINDOWS_ARTIFACT_SCOPE, "main route artifact scope mismatch")
    root = Path("C:/omniauto")
    route_root = add_friend_route_artifact_root(root, ADD_FRIEND_MAIN_ROUTE)
    assert_true(str(route_root).replace("\\", "/").endswith("runtime/add_friend_entry_click_plan_windows"), f"route root mismatch: {route_root}")
    run_dir = add_friend_timestamp_run_dir(root, ADD_FRIEND_MAIN_ROUTE, timestamp="20260616_120102")
    assert_true(str(run_dir).replace("\\", "/").endswith("runtime/add_friend_entry_click_plan_windows/20260616_120102"), f"run dir mismatch: {run_dir}")
    latest_dir = add_friend_latest_dir(root, ADD_FRIEND_MAIN_ROUTE)
    assert_true(str(latest_dir).replace("\\", "/").endswith("runtime/add_friend_entry_click_plan_windows/latest"), f"latest dir mismatch: {latest_dir}")
    assert_true(add_friend_timestamp_id(datetime(2026, 6, 16, 12, 1, 2)) == "20260616_120102", "timestamp format mismatch")
    paths = add_friend_entry_click_artifact_paths(run_dir)
    assert_true(paths["plan_json"].endswith(ADD_FRIEND_ENTRY_CLICK_PLAN_JSON), f"plan json path mismatch: {paths}")
    assert_true(paths["review_json"].endswith(ADD_FRIEND_ENTRY_CLICK_REVIEW_JSON), f"review json path mismatch: {paths}")
    assert_true(paths["review_html"].endswith(ADD_FRIEND_ENTRY_CLICK_REVIEW_HTML), f"review html path mismatch: {paths}")
    assert_true(paths["stdout_json"].endswith(ADD_FRIEND_ENTRY_CLICK_STDOUT_JSON), f"stdout path mismatch: {paths}")
    assert_true(paths["stderr_log"].endswith(ADD_FRIEND_ENTRY_CLICK_STDERR_LOG), f"stderr path mismatch: {paths}")
    manifest = add_friend_artifact_manifest(root, ADD_FRIEND_MAIN_ROUTE)
    assert_true(manifest.get("scope") == "add_friend_entry_click_plan_windows", f"manifest scope mismatch: {manifest}")
    script = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/scripts/run_wechat_add_friend_entry_click_plan_windows.ps1"
    ).read_text(encoding="utf-8")
    assert_true("runtime\\add_friend_entry_click_plan_windows\\$Timestamp" in script, "entry-click script timestamp dir must match artifact contract")
    assert_true("runtime\\add_friend_entry_click_plan_windows\\latest" in script, "entry-click script latest dir must match artifact contract")


def test_add_friend_route_manifest_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_routes import (
        ADD_FRIEND_MAIN_ROUTE,
        ADD_FRIEND_ROUTES,
        ADD_FRIEND_WINDOWS_MAIN_ROUTE,
        ADD_FRIEND_WINDOWS_ROUTE,
        add_friend_route_accepts_formal_fields,
        add_friend_route_accepts_query,
        add_friend_route_kind,
        add_friend_route_uses_passive_probe,
        is_add_friend_diagnostic_route,
        is_add_friend_legacy_route,
        is_add_friend_main_route,
        is_add_friend_route,
    )

    assert_true(ADD_FRIEND_MAIN_ROUTE == "add-friend-entry-click-plan-windows", f"unexpected main route: {ADD_FRIEND_MAIN_ROUTE}")
    assert_true(ADD_FRIEND_WINDOWS_ROUTE == "add-friend-entry-click-plan-windows", f"Windows route mismatch: {ADD_FRIEND_WINDOWS_ROUTE}")
    assert_true(ADD_FRIEND_WINDOWS_MAIN_ROUTE == ADD_FRIEND_WINDOWS_ROUTE, f"Windows main alias mismatch: {ADD_FRIEND_WINDOWS_MAIN_ROUTE}")
    assert_true(
        ADD_FRIEND_ROUTES == ("add-friend-entry-click-plan-windows",),
        f"expected only the Windows add_friend route: {ADD_FRIEND_ROUTES}",
    )
    assert_true(is_add_friend_main_route(ADD_FRIEND_MAIN_ROUTE), "Windows entry-click route must be the official main route")
    assert_true(is_add_friend_main_route(ADD_FRIEND_WINDOWS_ROUTE), "Windows route must be the official main route")
    assert_true(add_friend_route_kind(ADD_FRIEND_MAIN_ROUTE) == "windows", "main route kind mismatch")
    assert_true(add_friend_route_kind(ADD_FRIEND_WINDOWS_ROUTE) == "windows", "Windows route kind mismatch")
    assert_true(add_friend_route_accepts_formal_fields(ADD_FRIEND_MAIN_ROUTE), "main route must accept formal fields")
    assert_true(add_friend_route_accepts_query(ADD_FRIEND_MAIN_ROUTE), "main route must accept phone/wechat query")
    assert_true(add_friend_route_uses_passive_probe(ADD_FRIEND_MAIN_ROUTE) is False, "main route must focus WeChat before formal add_friend clicks")
    assert_true(add_friend_route_uses_passive_probe(ADD_FRIEND_WINDOWS_ROUTE) is False, "Windows route must focus WeChat before formal add_friend clicks")
    assert_true(not is_add_friend_diagnostic_route(ADD_FRIEND_MAIN_ROUTE), "main route must not be diagnostic")
    assert_true(not is_add_friend_diagnostic_route(ADD_FRIEND_WINDOWS_ROUTE), "Windows route must not be diagnostic")
    assert_true(not is_add_friend_legacy_route(ADD_FRIEND_MAIN_ROUTE), "main route must not be legacy")
    assert_true(not is_add_friend_legacy_route(ADD_FRIEND_WINDOWS_ROUTE), "Windows route must not be legacy")
    removed_public_route = "add-friend-entry-click-" + "plan"
    removed_reference_route = "add-friend-entry-click-plan-windows-" + "1080p-reference"
    for removed in ["add-friend", "add-friend-plan", "add-friend-entry-plan", removed_public_route, removed_reference_route]:
        assert_true(not is_add_friend_route(removed), f"removed add_friend action should not be a route: {removed}")
        assert_true(not is_add_friend_diagnostic_route(removed), f"removed add_friend action should not be diagnostic: {removed}")
        assert_true(not is_add_friend_legacy_route(removed), f"removed add_friend action should not be legacy: {removed}")


def test_entry_click_field_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_contract import (
        ADD_FRIEND_ENTRY_CLICK_REQUIRED_FIELDS,
        VALIDATION_ERROR_REMARK_CODE_MISSING,
        VALIDATION_ERROR_REQUIRED,
        add_friend_entry_click_contract_summary,
        normalize_add_friend_query,
        validate_add_friend_entry_click_contract,
    )
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (
        args_for_daemon_request,
        validate_add_friend_entry_click_contract as sidecar_validate_add_friend_entry_click_contract,
    )

    assert_true(
        ADD_FRIEND_ENTRY_CLICK_REQUIRED_FIELDS == ("phone_or_wechat", "verify_message", "remark_name", "remark_code"),
        f"formal required fields changed unexpectedly: {ADD_FRIEND_ENTRY_CLICK_REQUIRED_FIELDS}",
    )
    assert_true(
        normalize_add_friend_query(phone=" 138 0000 0003 ", wechat="wxid_should_not_win") == "13800000051",
        "phone digits should win over wechat id",
    )
    assert_true(
        normalize_add_friend_query(phone="", wechat=" wxid_demo ") == "wxid_demo",
        "wechat id should be used when phone is missing",
    )
    assert_true(
        normalize_add_friend_query(phone="  -  ", wechat="") == "",
        "blank add_friend query should stay blank",
    )
    missing_verify = validate_add_friend_entry_click_contract(
        phone="13800000051",
        verify_message="",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
    )
    assert_true(missing_verify.get("ok") is False, f"missing verify_message should fail: {missing_verify}")
    assert_true(
        any(
            error.get("field") == "verify_message" and error.get("code") == VALIDATION_ERROR_REQUIRED
            for error in missing_verify.get("validation_errors") or []
        ),
        f"missing verify_message error mismatch: {missing_verify}",
    )
    missing_query = validate_add_friend_entry_click_contract(
        phone="",
        wechat="",
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
    )
    assert_true(missing_query.get("ok") is False, f"missing phone/wechat should fail: {missing_query}")
    assert_true(
        any(
            error.get("field") == "phone_or_wechat" and error.get("code") == VALIDATION_ERROR_REQUIRED
            for error in missing_query.get("validation_errors") or []
        ),
        f"missing phone/wechat error mismatch: {missing_query}",
    )
    missing_remark = validate_add_friend_entry_click_contract(
        phone="13800000051",
        verify_message="我是车金二手车张伟",
        remark_name="",
        remark_code="CJ8K2P",
    )
    assert_true(missing_remark.get("ok") is False, f"missing remark_name should fail: {missing_remark}")
    missing_code = validate_add_friend_entry_click_contract(
        phone="13800000051",
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P",
        remark_code="",
    )
    assert_true(missing_code.get("ok") is False, f"missing remark_code should fail: {missing_code}")
    mismatched_code = validate_add_friend_entry_click_contract(
        phone="13800000051",
        verify_message="我是车金二手车张伟",
        remark_name="客户-OTHER",
        remark_code="CJ8K2P",
    )
    assert_true(mismatched_code.get("ok") is False, f"remark_name without remark_code should fail: {mismatched_code}")
    assert_true(mismatched_code.get("remark_code_valid") is False, f"mismatch should mark remark_code invalid: {mismatched_code}")
    assert_true(
        any(error.get("code") == VALIDATION_ERROR_REMARK_CODE_MISSING for error in mismatched_code.get("validation_errors") or []),
        f"mismatch should expose remark code error: {mismatched_code}",
    )
    valid = validate_add_friend_entry_click_contract(
        phone="138 0000 0003",
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
    )
    assert_true(valid.get("ok") is True, f"complete formal fields should pass: {valid}")
    assert_true(valid.get("query") == "13800000051", f"valid contract should expose normalized query: {valid}")
    assert_true(valid.get("remark_code_valid") is True, f"valid code should be marked valid: {valid}")
    assert_true(
        sidecar_validate_add_friend_entry_click_contract(
            phone="138 0000 0003",
            verify_message="我是车金二手车张伟",
            remark_name="客户-CJ8K2P",
            remark_code="CJ8K2P",
        )
        == valid,
        "sidecar must reuse the formal contract module",
    )
    summary = add_friend_entry_click_contract_summary(valid)
    assert_true(summary.get("required_fields") == list(ADD_FRIEND_ENTRY_CLICK_REQUIRED_FIELDS), f"summary required fields mismatch: {summary}")
    assert_true("legacy_fields" not in summary, f"summary must not expose removed legacy fields: {summary}")

    argv = args_for_daemon_request(
        {
            "action": "add-friend-entry-click-plan-windows",
            "phone": "13800000051",
            "verify_message": "我是车金二手车张伟",
            "remark_name": "客户-CJ8K2P",
            "remark_code": "CJ8K2P",
        }
    )
    assert_true("--verify-message" in argv and "我是车金二手车张伟" in argv, f"daemon argv should include verify_message: {argv}")
    assert_true("--remark-name" in argv and "客户-CJ8K2P" in argv, f"daemon argv should include remark_name: {argv}")
    assert_true("--remark-code" in argv and "CJ8K2P" in argv, f"daemon argv should include remark_code: {argv}")
    assert_true("--remark" not in argv, f"entry-click argv must not accept removed remark flag: {argv}")
    assert_true("--sales-name" not in argv and "--greeting" not in argv, f"entry-click argv must not accept removed flags: {argv}")


def test_add_friend_payload_builder_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_contract import validate_add_friend_entry_click_contract
    from apps.wechat_ai_customer_service.adapters.add_friend_payloads import (
        add_friend_add_contact_entry_not_found_payload,
        add_friend_after_confirm_payload,
        add_friend_invite_form_window_not_found_payload,
        add_friend_phone_not_found_payload,
        add_friend_task_payload_invalid,
    )
    from apps.wechat_ai_customer_service.adapters.add_friend_result_mapping import (
        ERROR_ACCOUNT_RESTRICTED,
        ERROR_ADD_CONTACT_ENTRY_NOT_FOUND,
        ERROR_INVITE_CONFIRM_CLICK_FAILED,
        ERROR_INVITE_FIELD_VERIFICATION_FAILED,
        ERROR_INVITE_FORM_WINDOW_NOT_FOUND,
        ERROR_PHONE_NOT_FOUND,
        ERROR_TASK_PAYLOAD_INVALID,
        RESULT_INVITE_SENT,
    )

    validation = validate_add_friend_entry_click_contract(
        phone="13800000051",
        verify_message="",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
    )
    payload = add_friend_task_payload_invalid(
        phone="138 0000 0003",
        wechat="wxid_should_not_win",
        validation=validation,
        plan_path="/tmp/add_friend_entry_click_plan.json",
        probe={"skipped": True, "reason": "task_payload_invalid_before_window_probe"},
    )
    assert_true(payload.get("ok") is False, f"invalid payload should fail: {payload}")
    assert_true(payload.get("state") == "task_payload_invalid", f"invalid payload state mismatch: {payload}")
    assert_true(payload.get("task_status") == "failed", f"invalid payload task_status mismatch: {payload}")
    assert_true(payload.get("error_code") == ERROR_TASK_PAYLOAD_INVALID, f"invalid payload error mismatch: {payload}")
    assert_true(payload.get("current_step") == "payload_validation", f"invalid payload step mismatch: {payload}")
    assert_true(payload.get("query") == "13800000051", f"invalid payload query mismatch: {payload}")
    assert_true(payload.get("server_report_payload") == {
        "task.status": "failed",
        "task.error_code": ERROR_TASK_PAYLOAD_INVALID,
        "task.current_step": "payload_validation",
    }, f"invalid payload server report mismatch: {payload}")
    assert_true(payload.get("window_probe", {}).get("skipped") is True, f"invalid payload probe mismatch: {payload}")
    assert_true(payload.get("legacy_remark_fallback") is False, f"invalid payload legacy fallback mismatch: {payload}")
    assert_true(payload.get("timings") == [], f"invalid payload should not invent timings: {payload}")

    invite_sent = add_friend_after_confirm_payload(
        confirm_ok=True,
        surface_text="等待验证",
        invite_form_detected=False,
        phone="138 0000 0003",
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
        remark_code_valid=True,
        timings=[{"name": "invite_confirm_click", "seconds": 0.2}],
    )
    assert_true(invite_sent.get("ok") is True, f"invite_sent payload should be ok: {invite_sent}")
    assert_true(invite_sent.get("task_status") == "completed", f"invite_sent status mismatch: {invite_sent}")
    assert_true(invite_sent.get("result_code") == RESULT_INVITE_SENT, f"invite_sent result mismatch: {invite_sent}")
    assert_true(invite_sent.get("error_code") == "", f"invite_sent error mismatch: {invite_sent}")
    assert_true(invite_sent.get("query") == "13800000051", f"invite_sent query mismatch: {invite_sent}")
    assert_true(invite_sent.get("remark_code_valid") is True, f"invite_sent remark code mismatch: {invite_sent}")
    assert_true(invite_sent.get("server_report_payload", {}).get("task.result_code") == RESULT_INVITE_SENT, f"invite_sent report mismatch: {invite_sent}")

    after_confirm = add_friend_after_confirm_payload(
        confirm_ok=True,
        surface_text="申请添加朋友 确定",
        invite_form_detected=True,
        phone="13800000051",
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
        remark_code_valid=True,
    )
    assert_true(after_confirm.get("task_status") == "completed", f"after-confirm status mismatch: {after_confirm}")
    assert_true(after_confirm.get("result_code") == RESULT_INVITE_SENT, f"after-confirm result mismatch: {after_confirm}")
    assert_true("already_friend" not in json.dumps(after_confirm, ensure_ascii=False), f"after-confirm must not emit already_friend: {after_confirm}")

    phone_not_found = add_friend_phone_not_found_payload(
        query="13800000051",
        not_found={"detected": True},
        screenshot_path="raw.png",
        annotated_path="annotated.png",
        ocr_items=[],
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
        remark_code_valid=True,
    )
    assert_true(phone_not_found.get("ok") is False, f"not-found payload should fail: {phone_not_found}")
    assert_true(phone_not_found.get("task_status") == "failed", f"not-found status mismatch: {phone_not_found}")
    assert_true(phone_not_found.get("error_code") == ERROR_PHONE_NOT_FOUND, f"not-found error mismatch: {phone_not_found}")
    assert_true(phone_not_found.get("current_step") == "searching_phone", f"not-found step mismatch: {phone_not_found}")

    restricted = add_friend_after_confirm_payload(
        confirm_ok=True,
        surface_text="操作频繁，请稍后再试",
        phone="13800000051",
    )
    assert_true(restricted.get("ok") is False, f"restricted payload should fail: {restricted}")
    assert_true(restricted.get("error_code") == ERROR_ACCOUNT_RESTRICTED, f"restricted error mismatch: {restricted}")
    assert_true(restricted.get("server_report_payload", {}).get("task.error_code") == ERROR_ACCOUNT_RESTRICTED, f"restricted report mismatch: {restricted}")

    confirm_failed = add_friend_after_confirm_payload(confirm_ok=False, surface_text="", phone="13800000051")
    assert_true(confirm_failed.get("ok") is False, f"confirm failure payload should fail: {confirm_failed}")
    assert_true(confirm_failed.get("error_code") == ERROR_INVITE_CONFIRM_CLICK_FAILED, f"confirm failure error mismatch: {confirm_failed}")
    assert_true(ERROR_INVITE_FIELD_VERIFICATION_FAILED == "INVITE_FIELD_VERIFICATION_FAILED", "field verification error code mismatch")

    entry_missing = add_friend_add_contact_entry_not_found_payload(phone="13800000051")
    assert_true(entry_missing.get("error_code") == ERROR_ADD_CONTACT_ENTRY_NOT_FOUND, f"entry missing error mismatch: {entry_missing}")
    assert_true(entry_missing.get("current_step") == "searching_contact", f"entry missing step mismatch: {entry_missing}")

    form_missing = add_friend_invite_form_window_not_found_payload(phone="13800000051")
    assert_true(form_missing.get("error_code") == ERROR_INVITE_FORM_WINDOW_NOT_FOUND, f"form missing error mismatch: {form_missing}")
    assert_true(form_missing.get("current_step") == "add_contact_entry_clicked", f"form missing step mismatch: {form_missing}")


def test_add_friend_step_event_report_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_diagnostics import (
        StepEventRecorder,
        make_step_event,
        write_step_event_report,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        output_dir = Path(tmpdir)
        event = make_step_event(
            step_id="entry_click",
            title="点击 + 入口",
            status="completed",
            state_before="main_window",
            state_after="plus_entry_popup_menu",
            ocr_items=[{"text": "添加朋友", "confidence": 0.98}],
            targets=[{"name": "plus_entry", "point": [350, 70]}],
            selected_target={"name": "plus_entry", "selected_reason": "primary_entry"},
            artifacts={"raw": "raw.png", "annotated": "annotated.png"},
            timing_ms=1234,
            result={"ok": True},
        )
        html_path = write_step_event_report(
            output_dir=output_dir,
            json_name="add_friend_entry_click_review.json",
            html_name="add_friend_entry_click_review.html",
            title="add_friend 入口点击复核报告",
            description="schema smoke",
            summary={"state": "add_friend_entry_click_plan"},
            events=[event],
        )
        report = json.loads((output_dir / "add_friend_entry_click_review.json").read_text(encoding="utf-8"))
        assert_true(report.get("schema") == "add_friend.step_events.v1", f"unexpected report schema: {report}")
        assert_true("rows" not in (report.get("summary") or {}), f"step event summary must not expose legacy rows: {report}")
        events = report.get("events")
        assert_true(isinstance(events, list) and len(events) == 1, f"events missing: {report}")
        required_fields = {
            "step_id",
            "title",
            "status",
            "state_before",
            "state_after",
            "ocr_items",
            "targets",
            "selected_target",
            "artifacts",
            "timing_ms",
            "result",
        }
        assert_true(required_fields.issubset(set(events[0])), f"event fields incomplete: {events[0]}")
        assert_true(Path(html_path).exists(), "step event HTML report should be written")

    recorder = StepEventRecorder()
    recorder.add(
        step_id="payload_validation",
        title="字段契约校验",
        status="ok",
        state_before="task_received",
        state_after="payload_valid",
        result={"ok": True},
    )
    recorded = recorder.to_list()
    assert_true(len(recorded) == 1, f"recorder should emit one event: {recorded}")
    assert_true(recorded[0].get("status") == "completed", f"recorder should normalize status: {recorded}")
    assert_true(recorded[0].get("step_id") == "payload_validation", f"recorder step_id mismatch: {recorded}")


def test_entry_click_validation_failure_report_uses_native_events() -> None:
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (
        add_friend_entry_click_validation_failure_payload,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        payload = add_friend_entry_click_validation_failure_payload(
            phone="13800000051",
            wechat="",
            verify_message="",
            remark_name="客户-CJ8K2P",
            remark_code="CJ8K2P",
            artifact_dir=tmpdir,
            probe={"skipped": True, "reason": "task_payload_invalid_before_window_probe"},
        )
        report = json.loads((Path(tmpdir) / "add_friend_entry_click_review.json").read_text(encoding="utf-8"))
        events = report.get("events") or []
        assert_true(payload.get("ok") is False, f"validation failure should fail: {payload}")
        assert_true(
            "diagnostic_events" in str(report.get("summary", {}).get("event_source") or ""),
            f"report should prefer native events: {report}",
        )
        assert_true(len(events) == 1, f"validation failure should emit one native event: {events}")
        assert_true(events[0].get("step_id") == "payload_validation", f"unexpected validation event id: {events}")
        assert_true(events[0].get("status") == "failed", f"validation event should fail: {events}")
        assert_true(
            events[0].get("result", {}).get("wechat_ui_action_attempted") is False,
            f"validation failure must not attempt WeChat UI: {events}",
        )

    with tempfile.TemporaryDirectory() as tmpdir:
        payload = add_friend_entry_click_validation_failure_payload(
            phone="",
            wechat="",
            verify_message="我是车金二手车张伟",
            remark_name="客户-CJ8K2P",
            remark_code="CJ8K2P",
            artifact_dir=tmpdir,
            probe={"skipped": True, "reason": "task_payload_invalid_before_window_probe"},
        )
        assert_true(payload.get("ok") is False, f"missing query validation failure should fail: {payload}")
        assert_true(payload.get("error_code") == "TASK_PAYLOAD_INVALID", f"missing query error mismatch: {payload}")
        assert_true(payload.get("current_step") == "payload_validation", f"missing query step mismatch: {payload}")
        assert_true(payload.get("window_probe", {}).get("skipped") is True, f"missing query probe mismatch: {payload}")
        assert_true(payload.get("wechat_ui_action_attempted") is False, f"missing query must not touch WeChat UI: {payload}")
        assert_true(
            any(error.get("field") == "phone_or_wechat" for error in payload.get("validation_errors") or []),
            f"missing query validation error mismatch: {payload}",
        )


def test_add_friend_flow_events_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_diagnostics import make_step_event
    from apps.wechat_ai_customer_service.adapters.add_friend_flow_events import (
        add_friend_entry_click_events_from_payload,
        add_friend_query_search_events_from_result,
    )

    target = {
        "name": "invite_confirm_button",
        "strategy": "window_region_geometry_fallback",
        "region": "invite_form.confirm",
        "bounds": [108, 748, 234, 817],
        "point": [171, 782],
        "confidence": 0.62,
    }
    payload = {
        "state": "add_friend_entry_click_plan",
        "before": {
            "screenshot_path": "before.png",
            "annotated_path": "before_annotated.png",
            "capture_mode": "screen_visible",
            "ocr_items": [{"text": "添加朋友"}],
            "planned_targets": [{"name": "plus_entry", "point": [350, 70]}],
            "popup_detection": {"detected": True},
        },
        "menu_click": {
            "clicked": True,
            "target": {"name": "add_friend_menu_entry", "point": [320, 150]},
            "screenshot_path": "menu.png",
            "annotated_path": "menu_annotated.png",
        },
        "query_search": {
            "ok": True,
            "state": "invite_sent",
            "query": "13800000051",
            "task_status": "completed",
            "result_code": "invite_sent",
            "current_step": "task_completed",
            "page": {
                "screenshot_path": "page.png",
                "annotated_path": "page_annotated.png",
                "ocr_items": [{"text": "搜索手机号/微信号"}],
                "targets": [{"name": "add_friend_search_input", "point": [180, 88]}],
                "input_empty_before_clear": {"ok": False, "digits": ["13800000022"]},
            },
            "clear_result": {"ok": True, "method": "ctrl_a_backspace_delete"},
            "clear_verify": {
                "screenshot_path": "clear.png",
                "annotated_path": "clear_annotated.png",
                "ocr_items": [{"text": "搜索手机号/微信号"}],
                "verify": {"ok": True, "placeholder_visible": True, "digits": []},
            },
            "input_attempts": [
                {
                    "attempt": 1,
                    "screenshot_path": "input.png",
                    "annotated_path": "input_annotated.png",
                    "verify": {"ok": True, "query": "13800000051"},
                }
            ],
            "result": {
                "screenshot_path": "result.png",
                "annotated_path": "result_annotated.png",
                "ocr_items": [{"text": "添加到通讯录"}],
            },
            "add_contact_result": {
                "state": "invite_sent",
                "task_status": "completed",
                "result_code": "invite_sent",
                "current_step": "task_completed",
                "before": {
                    "screenshot_path": "contact_before.png",
                    "annotated_path": "contact_before_annotated.png",
                    "ocr_items": [{"text": "添加到通讯录"}],
                    "targets": [{"name": "add_contact_entry_button", "point": [260, 320]}],
                },
                "after": {
                    "screenshot_path": "contact_after.png",
                    "annotated_path": "contact_after_annotated.png",
                    "ocr_items": [{"text": "申请添加朋友"}],
                    "targets": [target],
                },
                "invite_form": {
                    "state": "invite_sent",
                    "task_status": "completed",
                    "result_code": "invite_sent",
                    "current_step": "task_completed",
                    "verify_message": "我是车金二手车张伟",
                    "remark_name": "客户-CJ8K2P",
                    "remark_code": "CJ8K2P",
                    "remark_code_valid": True,
                    "before": {
                        "screenshot_path": "invite_before.png",
                        "annotated_path": "invite_before_annotated.png",
                        "ocr_items": [{"text": "申请添加朋友"}],
                        "targets": [target],
                    },
                    "filled": {
                        "screenshot_path": "invite_filled.png",
                        "annotated_path": "invite_filled_annotated.png",
                        "ocr_items": [{"text": "客户-CJ8K2P"}],
                        "targets": [target],
                    },
                    "after": {
                        "screenshot_path": "invite_after.png",
                        "annotated_path": "invite_after_annotated.png",
                        "ocr_items": [{"text": "等待验证"}],
                        "final_status": {"task_status": "completed", "result_code": "invite_sent"},
                    },
                },
            },
        },
        "after": {
            "screenshot_path": "after.png",
            "annotated_path": "after_annotated.png",
            "ocr_items": [{"text": "添加朋友"}],
            "planned_targets": [{"name": "add_friend_menu_entry", "point": [320, 150]}],
            "popup_detection": {"detected": True},
        },
    }
    events = add_friend_entry_click_events_from_payload(
        payload,
        existing_events=[
            make_step_event(
                step_id="payload_validation",
                title="字段契约校验",
                status="completed",
                state_before="task_received",
                state_after="payload_valid",
                result={"ok": True},
            )
        ],
    )
    event_ids = [event.get("step_id") for event in events]
    expected = {
        "payload_validation",
        "entry_before_capture",
        "add_friend_menu_click",
        "query_search_page",
        "query_search_input_clear_verify",
        "query_input_verify_attempt_1",
        "query_search_result",
        "add_contact_entry_before_click",
        "add_contact_entry_after_click",
        "invite_form_before_fill",
        "invite_form_after_fill_before_confirm",
        "invite_confirm_after_click",
    }
    assert_true(expected.issubset(set(event_ids)), f"flow events missing ids: {event_ids}")
    assert_true("final_popup_detection" not in event_ids, f"full add_friend flow must not append stale final popup event: {event_ids}")
    confirm_event = next(event for event in events if event.get("step_id") == "invite_confirm_after_click")
    assert_true(confirm_event.get("result", {}).get("result_code") == "invite_sent", f"confirm result mismatch: {confirm_event}")
    assert_true("already_friend" not in json.dumps(confirm_event, ensure_ascii=False), f"confirm event must not emit already_friend: {confirm_event}")
    invite_before = next(event for event in events if event.get("step_id") == "invite_form_before_fill")
    assert_true(invite_before.get("selected_target", {}).get("strategy") == "window_region_geometry_fallback", f"locator metadata missing: {invite_before}")
    native_query_events = add_friend_query_search_events_from_result(payload["query_search"])
    native_query_ids = [event.get("step_id") for event in native_query_events]
    assert_true("query_search_page" in native_query_ids, f"native query events missing search page: {native_query_ids}")
    assert_true("query_search_input_clear_verify" in native_query_ids, f"native query events missing clear verify: {native_query_ids}")
    assert_true("add_contact_entry_before_click" in native_query_ids, f"native query events missing add-contact: {native_query_ids}")
    assert_true("invite_confirm_after_click" in native_query_ids, f"native query events missing invite confirm: {native_query_ids}")


def test_add_friend_flow_context_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_flow_context import AddFriendFlowContext
    from apps.wechat_ai_customer_service.adapters.add_friend_routes import ADD_FRIEND_MAIN_ROUTE

    with tempfile.TemporaryDirectory() as tmpdir:
        flow = AddFriendFlowContext(
            project_root=tmpdir,
            route=ADD_FRIEND_MAIN_ROUTE,
            artifact_dir=Path(tmpdir) / "run",
        )
        flow.add_timing("payload_validation", seconds=0.123, stage="contract")
        flow.add_event(
            step_id="payload_validation",
            title="字段契约校验",
            status="failed",
            state_before="task_received",
            state_after="task_payload_invalid",
            result={"ok": False, "error_code": "TASK_PAYLOAD_INVALID", "wechat_ui_action_attempted": False},
        )

        def write_report(output_dir: Path, payload: dict[str, object]) -> str:
            report_path = output_dir / "add_friend_entry_click_review.html"
            report_path.write_text("ok", encoding="utf-8")
            return str(report_path)

        payload = flow.finalize_payload(
            {
                "ok": False,
                "state": "task_payload_invalid",
                "task_status": "failed",
                "error_code": "TASK_PAYLOAD_INVALID",
                "validation_errors": [{"field": "verify_message", "code": "REQUIRED"}],
                "plan_path": str(flow.plan_path),
            },
            report_writer=write_report,
        )
        assert_true(flow.plan_path.exists(), f"flow context should write plan json: {flow.plan_path}")
        assert_true(Path(str(payload.get("review_path") or "")).exists(), f"flow context should write review: {payload}")
        assert_true(payload.get("timings") == [{"name": "payload_validation", "seconds": 0.123, "stage": "contract"}], f"timings mismatch: {payload}")
        events = payload.get("diagnostic_events")
        native_events = payload.get("native_diagnostic_events")
        assert_true(isinstance(native_events, list) and len(native_events) == 1, f"native diagnostic events missing: {payload}")
        assert_true(isinstance(events, list) and len(events) == 1, f"diagnostic events missing: {payload}")
        assert_true(events[0].get("step_id") == "payload_validation", f"event id mismatch: {events}")
        saved = json.loads(flow.plan_path.read_text(encoding="utf-8"))
        assert_true(saved.get("native_diagnostic_events") == native_events, f"saved plan should include native events: {saved}")
        assert_true(saved.get("diagnostic_events") == events, f"saved plan should include finalized events: {saved}")


def test_add_friend_already_friend_terminal_event_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_flow_events import add_friend_query_search_events_from_result

    events = add_friend_query_search_events_from_result(
        {
            "ok": True,
            "state": "already_friend",
            "task_status": "completed",
            "result_code": "already_friend",
            "current_step": "searching_contact",
            "result": {
                "screenshot_path": "profile.png",
                "annotated_path": "profile_annotated.png",
                "ocr_items": [{"text": "发消息"}],
            },
            "add_contact_result": {
                "ok": True,
                "state": "already_friend",
                "task_status": "completed",
                "result_code": "already_friend",
                "current_step": "searching_contact",
                "screenshot_path": "profile.png",
                "annotated_path": "profile_annotated.png",
                "ocr_items": [{"text": "发消息"}],
                "result_basis": "search_result_profile_has_message_actions",
            },
        }
    )
    ids = [event.get("step_id") for event in events]
    assert_true("add_contact_search_terminal" in ids, f"already_friend should be a terminal event: {ids}")
    assert_true("add_contact_search_failure" not in ids, f"already_friend must not be labeled failure: {ids}")
    terminal = next(event for event in events if event.get("step_id") == "add_contact_search_terminal")
    assert_true(terminal.get("status") == "completed", f"already_friend terminal status mismatch: {terminal}")
    assert_true(terminal.get("result", {}).get("result_code") == "already_friend", f"already_friend result mismatch: {terminal}")


def _production_popup_layout_snapshot(image_size: tuple[int, int], *, hwnd: int = 3003) -> dict[str, object]:
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import window_layout

    width, height = image_size
    return window_layout.build_layout_snapshot(
        hwnd=hwnd,
        frame_id=f"add-friend-popup-{hwnd}-{width}x{height}",
        capture_mode=window_layout.CAPTURE_MODE_WINDOW_VISIBLE_SCREEN,
        image_size=image_size,
        capture_screen_origin=[100, 80],
        window_rect=[100, 80, 100 + width, 80 + height],
        client_rect=[0, 0, width, height],
        client_screen_origin=[100, 80],
        dpi_scale=1.25,
        regions={"surface_bounds": [0, 0, width, height]},
        anchors=[{"name": "popup_window_bounds", "confidence": 1.0}],
        confidence=1.0,
        executable=True,
        surface_kind="popup",
        required_region_names=window_layout.POPUP_LAYOUT_REGION_NAMES,
    )


def _run_already_friend_cleanup_case(*, close_click_ok: bool) -> tuple[dict[str, object], object]:
    from PIL import Image

    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import add_friend_windows

    image = Image.new("RGB", (468, 834), (255, 255, 255))
    popup_snapshot = _production_popup_layout_snapshot(image.size)
    already_friend_items = [
        {
            "text": "发消息",
            "left": 72,
            "top": 680,
            "right": 148,
            "bottom": 718,
            "center_x": 110,
            "center_y": 699,
            "confidence": 0.99,
        }
    ]

    class WindowApi:
        def __init__(self) -> None:
            self.exists = True

        def IsWindow(self, _hwnd: int) -> bool:
            return self.exists

        def IsWindowVisible(self, _hwnd: int) -> bool:
            return self.exists

    class FakeOps:
        def __init__(self) -> None:
            self.win32gui = WindowApi()
            self.click_names: list[str] = []
            self.click_hwnds: list[int] = []
            self.pause_reasons: list[str] = []

        def add_friend_paced_pause(self, *_args, **kwargs) -> float:
            self.pause_reasons.append(str(kwargs.get("reason") or ""))
            return 0.0

        def human_window_image_click_in_bounds(self, hwnd, *_args, **kwargs):
            self.click_names.append(str(kwargs.get("action_name") or ""))
            self.click_hwnds.append(int(hwnd))
            if close_click_ok:
                self.win32gui.exists = False
                return {"ok": True}
            return {"ok": False, "reason": "simulated_close_click_failure"}

        def capture_wechat_window_visible_screen(self, *_args, **_kwargs):
            raise AssertionError("a destroyed or failed-close dialog must not be recaptured")

        def layout_snapshot_for_image(self, _image):
            return popup_snapshot

        def run_ocr_on_screen_region(self, *_args, **_kwargs):
            raise AssertionError("a destroyed or failed-close dialog must not be re-OCRed")

    fake_ops = FakeOps()
    original_ops = add_friend_windows._SIDECAR_OPS
    try:
        add_friend_windows.bind_sidecar_ops(fake_ops)
        with (
            patch.object(add_friend_windows, "add_friend_search_result_add_contact_target", return_value=None),
            patch.object(add_friend_windows, "draw_add_friend_screen_annotation", return_value="annotated.png"),
        ):
            result = add_friend_windows.click_add_contact_entry_from_search_result(
                3003,
                Path(tempfile.mkdtemp(prefix="add-friend-already-friend-cleanup-test-")),
                result_shot=image,
                result_path="already-friend.png",
                result_items=already_friend_items,
                query="13800000051",
            )
    finally:
        add_friend_windows.bind_sidecar_ops(original_ops)
    return result, fake_ops


def test_already_friend_residual_dialog_is_closed_once() -> None:
    result, fake_ops = _run_already_friend_cleanup_case(close_click_ok=True)

    assert_true(result.get("ok") is True, f"already_friend must remain successful: {result}")
    assert_true(result.get("result_code") == "already_friend", f"unexpected result: {result}")
    assert_true(
        fake_ops.pause_reasons == [
            "after_already_friend_detection_before_cleanup",
            "after_already_friend_add_friend_dialog_close_before_verify",
        ],
        f"already_friend cleanup pacing mismatch: {fake_ops.pause_reasons}",
    )
    assert_true(
        fake_ops.click_names == ["already_friend_add_friend_dialog_close"]
        and fake_ops.click_hwnds == [3003],
        f"already_friend must close the proven dialog exactly once: "
        f"names={fake_ops.click_names}, hwnds={fake_ops.click_hwnds}",
    )
    cleanup = result.get("post_confirm_cleanup") or {}
    assert_true(
        cleanup.get("attempted") is True and cleanup.get("closed") is True,
        f"already_friend close evidence mismatch: {cleanup}",
    )
    assert_true(
        cleanup.get("detection_source") == "known_dialog_hwnd",
        f"the proven search/profile HWND must authorize sparse-page cleanup: {cleanup}",
    )


def test_already_friend_close_failure_does_not_hide_success_or_claim_closed() -> None:
    result, fake_ops = _run_already_friend_cleanup_case(close_click_ok=False)

    assert_true(result.get("ok") is True, f"already_friend fact must remain successful: {result}")
    assert_true(
        fake_ops.click_names == ["already_friend_add_friend_dialog_close"],
        f"failed cleanup must not retry the click: {fake_ops.click_names}",
    )
    cleanup = result.get("post_confirm_cleanup") or {}
    assert_true(
        cleanup.get("attempted") is True
        and cleanup.get("closed") is False
        and cleanup.get("reason") == "dialog_close_click_failed",
        f"failed cleanup evidence mismatch: {cleanup}",
    )


def test_sidecar_uses_flow_context_for_entry_click() -> None:
    sidecar = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr_sidecar.py"
    ).read_text(encoding="utf-8")
    add_friend_windows_source = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py"
    ).read_text(encoding="utf-8")
    entry_click_source = sidecar + "\n" + add_friend_windows_source
    flow_source = (PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/add_friend_flow.py").read_text(
        encoding="utf-8"
    )
    assert_true("StepEventRecorder" not in sidecar, "sidecar should use AddFriendFlowContext instead of direct StepEventRecorder")
    assert_true(
        "win32_ocr_add_friend_windows.add_friend_entry_click_plan_payload(" in sidecar,
        "sidecar should preserve a facade and delegate add_friend entry-click work to the Windows adapter",
    )
    assert_true(
        "run_add_friend_entry_click_plan_flow(" in entry_click_source,
        "sidecar/add_friend_windows should delegate entry-click orchestration to add_friend_flow",
    )
    assert_true(
        "def run_add_friend_entry_click_plan_flow(" in flow_source,
        "add_friend_flow should own the entry-click orchestration function",
    )
    assert_true(
        "flow = AddFriendFlowContext(" in flow_source,
        "add_friend_flow should create the flow context for entry-click",
    )
    assert_true(
        "flow = AddFriendFlowContext(" not in sidecar.split("def add_friend_entry_click_plan_payload", 1)[-1].split("def add_friend_failure_payload", 1)[0],
        "sidecar facade must not recreate entry-click flow context",
    )
    assert_true("class AddFriendOpsProtocol(Protocol):" in flow_source, "add_friend_flow should declare required sidecar ops")
    assert_true(
        "def run_add_friend_entry_click_plan_flow(\n    ops: AddFriendOpsProtocol," in flow_source,
        "entry-click flow should type ops with AddFriendOpsProtocol",
    )
    assert_true("def _build_entry_click_payload(" in flow_source, "entry-click flow should centralize payload assembly")
    assert_true(
        flow_source.count("_build_entry_click_payload(") == 5,
        "entry-click flow should have one helper definition and four branch calls",
    )
    assert_true(
        '"window_layout_calibration"' not in flow_source,
        "entry-click flow must not restore the retired per-business-frame global calibration step",
    )
    assert_true(
        '"startup_layout_calibration"' in flow_source,
        "entry-click flow should reference the process startup calibration as a first-class step",
    )
    assert_true("ERROR_PLUS_ENTRY_NOT_FOUND" in flow_source, "missing visual plus icon should be a first-class failure")
    assert_true("ERROR_PLUS_ENTRY_POPUP_NOT_DETECTED" in flow_source, "missing popup after plus click should be a first-class failure")
    assert_true("ERROR_ADD_FRIEND_MENU_CLICK_FAILED" in flow_source, "menu click failure should not be reported as plus popup failure")
    assert_true("human_window_image_click_in_bounds(" in flow_source, "plus click must clamp to selected target bounds")
    assert_true(
        "add_friend_startup_layout_calibration_annotated.png" in flow_source,
        "startup calibration should have its own region annotation artifact",
    )
    assert_true(
        '"entry_before_capture"' in flow_source and '"annotated": before_annotated' in flow_source,
        "entry-before capture should keep the plus-entry target annotation artifact",
    )
    assert_true(
        "WECHAT_WIN32_OCR_PLUS_ENTRY_CLICK_MAX_ATTEMPTS" not in flow_source,
        "plus entry click should not retry the same candidate point",
    )


def test_add_friend_flow_forwards_action_journal_on_every_query_path() -> None:
    import ast

    flow_path = PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/add_friend_flow.py"
    tree = ast.parse(flow_path.read_text(encoding="utf-8"))
    query_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "input_add_friend_query_and_search"
    ]
    assert_true(
        len(query_calls) == 2,
        f"expected exactly two add_friend query paths, got {[node.lineno for node in query_calls]}",
    )
    missing = [
        node.lineno
        for node in query_calls
        if not {"action_journal_path", "frame_seed"}.issubset(
            {keyword.arg for keyword in node.keywords}
        )
    ]
    assert_true(
        not missing,
        f"every add_friend query path must forward the journal and current dialog frame; missing at lines {missing}",
    )


def test_sidecar_uses_add_friend_payload_builders() -> None:
    sidecar = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr_sidecar.py"
    ).read_text(encoding="utf-8")
    add_friend_windows = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py"
    ).read_text(encoding="utf-8")
    implementation_source = sidecar + "\n" + add_friend_windows
    for token in [
        "add_friend_after_confirm_payload(",
        "add_friend_phone_not_found_payload(",
        "add_friend_add_contact_entry_not_found_payload(",
        "add_friend_invite_form_window_not_found_payload(",
    ]:
        assert_true(
            token in implementation_source,
            f"sidecar/add_friend_windows should route task result through payload builder: {token}",
        )
    assert_true(
        "add_friend_search_not_found_result(" not in implementation_source,
        "sidecar/add_friend_windows should not directly build search-not-found task result",
    )


def test_add_friend_preflight_blocks_unready_window() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    originals = {
        "get_window_geometry": sidecar_mod.get_window_geometry,
        "validate_capture_geometry": sidecar_mod.validate_capture_geometry,
        "run_add_friend_entry_click_plan_flow": sidecar_mod.run_add_friend_entry_click_plan_flow,
        "write_add_friend_entry_click_review": sidecar_mod.write_add_friend_entry_click_review,
    }
    calls = {"flow": 0}
    try:
        sidecar_mod.get_window_geometry = lambda _hwnd: {"left": 775, "top": 331, "right": 1143, "bottom": 815, "width": 368, "height": 484}
        sidecar_mod.validate_capture_geometry = lambda geometry: {"ok": False, "reason": "window_too_small_for_capture", "geometry": geometry}
        sidecar_mod.run_add_friend_entry_click_plan_flow = lambda *args, **kwargs: calls.__setitem__("flow", calls["flow"] + 1) or {"ok": True}
        sidecar_mod.write_add_friend_entry_click_review = lambda output_dir, payload: str(Path(output_dir) / "review.html")
        payload = sidecar_mod.add_friend_entry_click_plan_payload(
            1001,
            {"quick_login": {"detected": True, "reason": "quick_login_detected_no_auto_enter"}},
            phone="13800000051",
            verify_message="你好",
            remark_name="客户-CJ8K2P",
            remark_code="CJ8K2P",
            artifact_dir=str(PROJECT_ROOT / "runtime" / "add_friend_preflight_test"),
        )
        assert_true(payload.get("ok") is False, f"unready window should fail preflight: {payload}")
        assert_true(payload.get("state") == "wechat_window_not_ready", f"unexpected state: {payload}")
        assert_true(payload.get("error_code") == "WECHAT_WINDOW_NOT_READY", f"unexpected error: {payload}")
        assert_true(payload.get("current_step") == "preflight_window_ready", f"unexpected current step: {payload}")
        assert_true(calls["flow"] == 0, f"unready window must not enter click flow: {calls}")
    finally:
        for name, value in originals.items():
            setattr(sidecar_mod, name, value)


def test_add_friend_formal_preclick_requires_foreground_and_main_surface() -> None:
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (
        add_friend_focus_guard_ready,
        add_friend_pre_click_readiness_decision,
    )

    not_foreground = add_friend_pre_click_readiness_decision(
        focus_guard={"ok": False, "reason": "foreground_not_wechat_target"},
        surface_readiness={"ok": True, "state": "wechat_main_surface_ready"},
    )
    assert_true(not_foreground.get("ok") is False, f"foreground mismatch should block: {not_foreground}")
    assert_true(not_foreground.get("state") == "wechat_window_not_foreground", f"unexpected state: {not_foreground}")
    assert_true(not_foreground.get("no_clicks_performed") is True, f"must be a no-click block: {not_foreground}")

    degraded_focus = add_friend_focus_guard_ready({"ok": True, "reason": "foreground_guard_unavailable"})
    assert_true(degraded_focus.get("ok") is False, f"formal add_friend must not accept degraded focus: {degraded_focus}")

    wrong_surface = add_friend_pre_click_readiness_decision(
        focus_guard={"ok": True, "reason": "foreground_matches_target"},
        surface_readiness={
            "ok": False,
            "state": "wechat_main_surface_not_ready",
            "error_code": "WECHAT_WINDOW_NOT_READY",
            "reason": "sidebar_search_anchor_missing_or_non_wechat_content",
        },
    )
    assert_true(wrong_surface.get("ok") is False, f"wrong surface should block: {wrong_surface}")
    assert_true(wrong_surface.get("state") == "wechat_main_surface_not_ready", f"unexpected surface block: {wrong_surface}")

    ready = add_friend_pre_click_readiness_decision(
        focus_guard={"ok": True, "reason": "foreground_root_matches_target"},
        surface_readiness={"ok": True, "state": "wechat_main_surface_ready"},
    )
    assert_true(ready.get("ok") is True, f"foreground root + main surface should pass: {ready}")


def test_add_friend_calibration_mode_contract() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar_mod

    sidecar = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr_sidecar.py"
    ).read_text(encoding="utf-8")
    add_friend_windows = (
        PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py"
    ).read_text(encoding="utf-8")
    implementation_source = sidecar + "\n" + add_friend_windows
    assert_true("--calibration-only" in sidecar, "sidecar CLI must expose add_friend calibration-only mode")
    assert_true("calibration_only=bool" in sidecar, "run_action should pass calibration_only into add_friend payload")
    validation_call = implementation_source.split("validation = validate_add_friend_entry_click_contract(", 1)[-1].split(")", 1)[0]
    assert_true("calibration_only" not in validation_call, "calibration flag must not be passed to field contract validation")
    calibration_section = add_friend_windows.split("def add_friend_calibration_payload", 1)[-1].split("def click_add_friend_ocr_item", 1)[0]
    assert_true("human_window_image_click" not in calibration_section, "calibration payload must not click")
    assert_true("paste_invite_form_text" not in calibration_section, "calibration payload must not type/paste")
    assert_true("no_clicks_performed" in calibration_section, "calibration payload must mark no-click behavior")
    assert_true("add_friend_device_profile(" in calibration_section, "calibration should include device profile")
    assert_true(
        '"ok": calibration_ready' in calibration_section or "'ok': calibration_ready" in calibration_section,
        "calibration ok must follow readiness, not unconditional success",
    )

    argv = sidecar_mod.args_for_daemon_request(
        {
            "action": "add-friend-entry-click-plan-windows",
            "phone": "13800000022",
            "verify_message": "你好",
            "remark_name": "客户-CJ8K2P",
            "remark_code": "CJ8K2P",
            "calibration_only": True,
        }
    )
    assert_true("--calibration-only" in argv, f"daemon argv should pass calibration flag: {argv}")


def test_entry_click_task_outcome_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import add_friend_entry_click_task_outcome

    not_run = add_friend_entry_click_task_outcome(
        {
            "ok": False,
            "state": "query_not_run",
            "reason": "empty_query_or_menu_click_failed_or_dialog_hwnd_missing",
        }
    )
    assert_true(not_run.get("ok") is False, f"query_not_run must fail at task envelope: {not_run}")
    assert_true(not_run.get("task_status") == "failed", f"query_not_run task status mismatch: {not_run}")
    assert_true(not_run.get("current_step") == "query_not_run", f"query_not_run step mismatch: {not_run}")
    assert_true(not_run.get("server_report_payload", {}).get("task.status") == "failed", f"query_not_run report mismatch: {not_run}")

    invite_sent = add_friend_entry_click_task_outcome(
        {
            "ok": True,
            "task_status": "completed",
            "result_code": "invite_sent",
            "current_step": "task_completed",
            "server_report_payload": {
                "task.status": "completed",
                "task.result_code": "invite_sent",
                "task.current_step": "task_completed",
            },
        }
    )
    assert_true(invite_sent.get("ok") is True, f"invite_sent should be ok: {invite_sent}")
    assert_true(invite_sent.get("task_status") == "completed", f"invite_sent task status mismatch: {invite_sent}")
    assert_true(invite_sent.get("result_code") == "invite_sent", f"invite_sent result mismatch: {invite_sent}")

    contradictory = add_friend_entry_click_task_outcome(
        {
            "ok": True,
            "task_status": "failed",
            "result_code": "invite_sent",
            "error_code": "ACCOUNT_RESTRICTED",
            "current_step": "invite_confirm_clicked",
        }
    )
    assert_true(
        contradictory.get("ok") is False,
        f"explicit failure must override a stale click-success flag: {contradictory}",
    )
    assert_true(
        contradictory.get("task_status") == "failed",
        f"contradictory result must normalize to failed: {contradictory}",
    )
    assert_true(
        contradictory.get("result_code") == "",
        f"failed result must not retain invite_sent: {contradictory}",
    )
    assert_true(
        contradictory.get("server_report_payload", {}).get("task.status")
        == "failed",
        f"server report must use the same normalized terminal state: {contradictory}",
    )


def test_add_friend_actions_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_actions import (
        ACTION_COMPOSITE_INPUT,
        action_target_metadata,
        make_action_result,
        redacted_text_metadata,
    )

    target = {
        "name": "invite_remark_input",
        "label": "备注 input",
        "strategy": "window_region_geometry_fallback",
        "region": "invite_form.remark_name",
        "point": [128, 300],
        "bounds": [40, 265, 428, 335],
        "confidence": 0.62,
    }
    meta = action_target_metadata(target)
    assert_true(meta["point"] == [128, 300], f"action target point mismatch: {meta}")
    assert_true(meta["bounds"] == [40, 265, 428, 335], f"action target bounds mismatch: {meta}")
    redacted = redacted_text_metadata("客户-CJ8K2P")
    assert_true(redacted == {"text_length": 9, "is_empty": False}, f"redacted text metadata mismatch: {redacted}")
    action = make_action_result(
        action_id="invite_remark",
        action_type=ACTION_COMPOSITE_INPUT,
        status="ok",
        method="click_ctrl_a_backspace_clipboard_paste",
        target=target,
        text="客户-CJ8K2P",
        result={"ok": True},
    )
    assert_true(action.get("status") == "completed", f"action status mismatch: {action}")
    assert_true(action.get("input", {}).get("text_length") == 9, f"action input length mismatch: {action}")
    assert_true("客户-CJ8K2P" not in json.dumps(action, ensure_ascii=False), f"action result must not expose raw text: {action}")


def test_invite_form_locator_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_layout import invite_form_field_verification
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import add_friend_invite_form_targets

    image_size = (468, 834)
    popup_snapshot = _production_popup_layout_snapshot(image_size)
    assert_true(
        add_friend_invite_form_targets(image_size, layout_snapshot=popup_snapshot) == {},
        "invite form without current-frame semantic anchors must fail closed",
    )

    def ocr_item(text: str, left: int, top: int, right: int, bottom: int, confidence: float = 0.91) -> dict[str, object]:
        return {
            "text": text,
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "center_x": int((left + right) / 2),
            "center_y": int((top + bottom) / 2),
            "confidence": confidence,
        }

    semantic_targets = add_friend_invite_form_targets(
        image_size,
        [
            ocr_item("申请添加朋友", 182, 21, 288, 43, confidence=0.999),
            ocr_item("发送添加朋友申请", 38, 82, 182, 108),
            ocr_item("备注", 38, 276, 82, 304),
            ocr_item("确定", 112, 770, 166, 802),
        ],
        layout_snapshot=popup_snapshot,
    )
    for name in ["invite_greeting_textarea", "invite_remark_input", "invite_confirm_button"]:
        target = semantic_targets.get(name)
        assert_true(isinstance(target, dict), f"missing semantic invite form locator: {name}")
        assert_true(target.get("strategy") == "semantic_ocr_anchor_locator", f"fixed fallback returned: {target}")
        assert_true(target.get("fallback_used") is False, f"semantic target must not report fallback: {target}")
        assert_true(target.get("layout_snapshot_id") == popup_snapshot["layout_snapshot_id"], f"target lost frame identity: {target}")
        assert_true(isinstance(target.get("bounds"), list) and len(target["bounds"]) == 4, f"{name} bounds invalid: {target}")
        assert_true(target.get("click_bounds") == target.get("bounds"), f"{name} click bounds mismatch: {target}")
    assert_true(
        semantic_targets["invite_greeting_textarea"].get("strategy") == "semantic_ocr_anchor_locator",
        f"greeting should use semantic locator: {semantic_targets}",
    )
    assert_true(
        (semantic_targets["invite_greeting_textarea"].get("item") or {}).get("text")
        == "发送添加朋友申请",
        f"greeting must prefer the exact field label over the higher-confidence page title: {semantic_targets}",
    )
    assert_true(
        semantic_targets["invite_greeting_textarea"]["point"][1] > 130,
        f"greeting click must land inside the textarea, not on its top border: {semantic_targets}",
    )
    assert_true(
        semantic_targets["invite_remark_input"].get("fallback_used") is False,
        f"remark semantic target should not be fallback: {semantic_targets}",
    )
    assert_true(
        semantic_targets["invite_confirm_button"].get("source") == "ocr_invite_confirm_button_anchor",
        f"confirm should use OCR anchor: {semantic_targets}",
    )
    field_check = invite_form_field_verification(
        verify_message="我是车金二手车张伟",
        remark_name="客户-CJ8K2P",
        remark_code="CJ8K2P",
        ocr_items=[ocr_item("我是车金二手车张伟", 40, 122, 260, 152), ocr_item("客户-CJ8K2P", 40, 330, 180, 358)],
        field_bounds={"verify_message": [30, 110, 430, 210], "remark_name": [30, 290, 430, 360], "remark_code": [30, 290, 430, 360]},
    )
    assert_true(field_check.get("ok") is True, f"field verification should pass visible OCR text: {field_check}")
    multiline_check = invite_form_field_verification(
        verify_message="您好，我是车金二手车的C2Window，您刚咨询过二手车",
        remark_name="C1ADD01",
        remark_code="C1ADD01",
        ocr_items=[
            ocr_item("您好，我是车金二手车的C2Window，", 40, 122, 350, 150),
            ocr_item("您刚咨询过二手车", 40, 154, 220, 182),
            ocr_item("C1ADD01", 40, 320, 150, 348),
        ],
        field_bounds={
            "verify_message": [30, 110, 430, 210],
            "remark_name": [30, 290, 430, 360],
            "remark_code": [30, 290, 430, 360],
        },
    )
    assert_true(
        multiline_check.get("ok") is True,
        f"multiline greeting OCR fragments should be joined inside the field: {multiline_check}",
    )
    live_confusion_check = invite_form_field_verification(
        verify_message="您好，我是车金二手车的测试销售飞书UAT，您刚咨询过二手车",
        remark_name="CJAB17EF",
        remark_code="CJAB17EF",
        ocr_items=[
            ocr_item("您好，我是车金二手车的测试销售飞书UAT，", 40, 122, 350, 150),
            ocr_item("您刚咨询过二手车", 40, 154, 220, 182),
            ocr_item("CJAB2106", 40, 320, 150, 348, confidence=0.9567923471331596),
        ],
        field_bounds={
            "verify_message": [30, 110, 430, 210],
            "remark_name": [30, 290, 430, 360],
            "remark_code": [30, 290, 430, 360],
        },
    )
    assert_true(
        live_confusion_check.get("ok") is True,
        f"r4 restores the released eight-char shape/confidence check: {live_confusion_check}",
    )
    assert_true(
        (live_confusion_check.get("remark_code") or {}).get("matched_by")
        == "high_confidence_eight_char_code",
        f"r4 must retain the original OCR match reason: {live_confusion_check}",
    )
    low_confidence_code = invite_form_field_verification(
        verify_message="您好",
        remark_name="CJAB17EF",
        remark_code="CJAB17EF",
        ocr_items=[
            ocr_item("您好", 40, 122, 120, 150),
            ocr_item("CJAB2106", 40, 320, 150, 348, confidence=0.89),
        ],
        field_bounds={
            "verify_message": [30, 110, 430, 210],
            "remark_name": [30, 290, 430, 360],
            "remark_code": [30, 290, 430, 360],
        },
    )
    assert_true(low_confidence_code.get("ok") is False, f"low-confidence code must still fail: {low_confidence_code}")


def test_invite_form_input_click_failure_blocks_keyboard_actions() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar

    calls: list[object] = []
    original_click = sidecar.human_window_image_click_in_bounds
    original_pause = sidecar.add_friend_paced_pause
    original_hotkey = sidecar.hotkey
    original_key_press = sidecar.key_press
    original_clipboard_copy = sidecar.clipboard_copy
    try:
        sidecar.human_window_image_click_in_bounds = lambda *_args, **_kwargs: {
            "ok": False,
            "reason": "simulated_focus_click_failed",
        }
        sidecar.add_friend_paced_pause = lambda *_args, **_kwargs: 0.0
        sidecar.hotkey = lambda *args, **_kwargs: calls.append(("hotkey", args))
        sidecar.key_press = lambda *args, **_kwargs: calls.append(("key_press", args))
        sidecar.clipboard_copy = lambda text: calls.append(("clipboard_copy", text))
        target = {
            "name": "invite_remark_input",
            "x": 128,
            "y": 300,
            "click_bounds": [40, 265, 428, 335],
        }
        result = sidecar.paste_invite_form_text(1001, target, "客户-CJ8K2P", action_name="invite_remark")
    finally:
        sidecar.human_window_image_click_in_bounds = original_click
        sidecar.add_friend_paced_pause = original_pause
        sidecar.hotkey = original_hotkey
        sidecar.key_press = original_key_press
        sidecar.clipboard_copy = original_clipboard_copy
    assert_true(result.get("ok") is False, f"focus click failure should fail: {result}")
    assert_true(result.get("reason") == "field_click_failed", f"failure should be explicit: {result}")
    assert_true(calls == [], f"keyboard/clipboard actions must not run after failed field click: {calls}")


def test_invite_form_stable_first_field_preserves_snapshot_for_second_field() -> None:
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar

    calls: list[tuple[str, object]] = []
    original_click = sidecar.human_window_image_click_in_bounds
    original_pause = sidecar.add_friend_paced_pause
    original_hotkey = sidecar.hotkey
    original_key_press = sidecar.key_press
    original_clipboard_copy = sidecar.clipboard_copy
    try:
        sidecar.human_window_image_click_in_bounds = lambda *_args, **kwargs: (
            calls.append(("click", kwargs))
            or {"ok": True, "layout_snapshot_id": "invite-snapshot-1"}
        )
        sidecar.add_friend_paced_pause = lambda *_args, **_kwargs: 0.0
        sidecar.hotkey = lambda *args, **kwargs: calls.append(
            ("hotkey", {"args": args, "kwargs": kwargs})
        )
        sidecar.key_press = lambda *args, **kwargs: calls.append(
            ("key_press", {"args": args, "kwargs": kwargs})
        )
        sidecar.clipboard_copy = lambda text: calls.append(("clipboard_copy", text))
        result = sidecar.paste_invite_form_text(
            1001,
            {
                "name": "invite_greeting_textarea",
                "x": 230,
                "y": 145,
                "click_bounds": [36, 109, 430, 185],
                "layout_snapshot_id": "invite-snapshot-1",
            },
            "您好",
            action_name="invite_greeting",
            preserve_layout_snapshot=True,
        )
    finally:
        sidecar.human_window_image_click_in_bounds = original_click
        sidecar.add_friend_paced_pause = original_pause
        sidecar.hotkey = original_hotkey
        sidecar.key_press = original_key_press
        sidecar.clipboard_copy = original_clipboard_copy

    assert_true(result.get("ok") is True, f"stable first field input failed: {result}")
    click_kwargs = dict(calls[0][1])
    assert_true(
        click_kwargs.get("preserve_layout_snapshot") is True,
        f"first field click invalidated the stable form snapshot: {calls}",
    )
    keyboard_calls = [payload for name, payload in calls if name in {"hotkey", "key_press"}]
    assert_true(
        keyboard_calls
        and all((payload.get("kwargs") or {}).get("invalidate_layout") is False for payload in keyboard_calls),
        f"first field keyboard input invalidated the stable form snapshot: {calls}",
    )


def test_invite_form_field_verification_blocks_confirm_click() -> None:
    source = (PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py").read_text(encoding="utf-8")
    section = source.split("def fill_add_friend_invite_form_and_confirm", 1)[1].split("def type_add_friend_query_like_human_for_entry", 1)[0]
    field_check_index = section.find('if not field_verification.get("ok")')
    if field_check_index < 0:
        field_check_index = section.find("if not field_verification.get('ok')")
    confirm_click_index = section.find('action_name="invite_confirm_button_click"')
    if confirm_click_index < 0:
        confirm_click_index = section.find("action_name='invite_confirm_button_click'")
    assert_true(field_check_index >= 0, "invite form fill must hard-gate on field_verification.ok")
    assert_true(confirm_click_index >= 0, "invite confirm click section missing")
    assert_true(field_check_index < confirm_click_index, "field verification gate must run before confirm click")
    assert_true("INVITE_FIELD_VERIFICATION_FAILED" in section, "field verification failure must use explicit error code")
    assert_true(
        '"confirm": {"ok": False, "skipped": True' in section
        or "'confirm': {'ok': False, 'skipped': True" in section,
        "failed field verification must skip confirm click",
    )


def test_invite_form_failed_field_reads_actual_value_before_confirm() -> None:
    # Full behavior is exercised by test_invite_field_readback; retain this
    # package wiring check for the read-only fallback and final safety gate.
    source = (PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py").read_text(encoding="utf-8")
    section = source.split("def fill_add_friend_invite_form_and_confirm",1)[1].split("def type_add_friend_query_like_human_for_entry",1)[0]
    read_index=section.find("field_values = read_invite_fields")
    gate_index=section.find("if not field_verification.get('ok')")
    confirm_index=section.find("action_name='invite_confirm_button_click'")
    assert_true(0 <= read_index < gate_index < confirm_index, "actual-value read must precede confirm gate")
    assert_true("action_name='invite_greeting_retry'" not in section, "OCR alone cannot authorize overwriting a field")
    assert_true("action_name='invite_remark_retry'" not in section, "OCR alone cannot authorize overwriting a remark")


def test_invite_form_reuses_stable_snapshot_between_greeting_and_remark() -> None:
    from PIL import Image

    from apps.wechat_ai_customer_service.adapters.add_friend_layout import (
        invite_form_field_verification,
    )
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import (
        add_friend_windows,
    )

    image = Image.new("RGB", (468, 809), (255, 255, 255))

    class ConfirmReached(RuntimeError):
        pass

    class FakeOps:
        def __init__(self) -> None:
            self.snapshot_number = 1
            self.snapshot_valid = True
            self.capture_count = 0
            self.review_count = 0
            self.paste_calls: list[tuple[str, str, bool]] = []
            self.confirm_snapshot = ""

        @property
        def snapshot_id(self) -> str:
            return f"invite-snapshot-{self.snapshot_number}"

        def targets(self) -> dict[str, dict[str, object]]:
            snapshot_id = self.snapshot_id
            return {
                "invite_greeting_textarea": {
                    "name": "invite_greeting_textarea",
                    "x": 230,
                    "y": 145,
                    "click_bounds": [36, 109, 430, 185],
                    "layout_snapshot_id": snapshot_id,
                },
                "invite_remark_input": {
                    "name": "invite_remark_input",
                    "x": 130,
                    "y": 319,
                    "click_bounds": [34, 291, 430, 347],
                    "layout_snapshot_id": snapshot_id,
                },
                "invite_confirm_button": {
                    "name": "invite_confirm_button",
                    "x": 149,
                    "y": 751,
                    "click_bounds": [105, 725, 193, 780],
                    "layout_snapshot_id": snapshot_id,
                },
            }

        def add_friend_paced_pause(self, *_args, **_kwargs) -> float:
            return 0.0

        def capture_wechat_window_visible_screen(self, *_args, **_kwargs):
            self.capture_count += 1
            return image, "before.png"

        def run_ocr_on_screen_region(self, *_args, **_kwargs):
            return []

        def layout_snapshot_for_image(self, _image):
            return {
                "layout_snapshot_id": self.snapshot_id,
                "frame_id": f"frame-{self.snapshot_number}",
                "valid": self.snapshot_valid,
            }

        def layout_snapshot_metadata(self, _hwnd):
            return {"ok": True, "snapshot": self.layout_snapshot_for_image(image)}

        def paste_invite_form_text(
            self,
            _hwnd,
            target,
            _text,
            *,
            action_name,
            preserve_layout_snapshot=False,
        ):
            target_snapshot = str(target.get("layout_snapshot_id") or "")
            self.paste_calls.append(
                (str(action_name), target_snapshot, bool(preserve_layout_snapshot))
            )
            if not self.snapshot_valid or target_snapshot != self.snapshot_id:
                return {
                    "ok": False,
                    "error_code": "WECHAT_UI_LAYOUT_STALE",
                    "reason": "keyboard_input_started",
                }
            if not preserve_layout_snapshot:
                self.snapshot_valid = False
            return {"ok": True, "action_name": action_name}

        def capture_invite_form_field_review(self, *_args, **_kwargs):
            self.review_count += 1
            self.snapshot_number += 1
            self.snapshot_valid = True
            items = [
                {
                    "text": "您好",
                    "left": 40,
                    "top": 122,
                    "right": 120,
                    "bottom": 150,
                    "confidence": 0.99,
                }
            ]
            items.append(
                {
                    "text": "CJAB17EF",
                    "left": 40,
                    "top": 310,
                    "right": 150,
                    "bottom": 340,
                    "confidence": 0.9567923471331596,
                }
            )
            verification = invite_form_field_verification(
                verify_message="您好",
                remark_name="CJAB17EF",
                remark_code="CJAB17EF",
                ocr_items=items,
                field_bounds={
                    "verify_message": [30, 110, 430, 210],
                    "remark_name": [30, 290, 430, 360],
                    "remark_code": [30, 290, 430, 360],
                },
            )
            targets = self.targets()
            return {
                "shot": image,
                "screenshot_path": f"review-{self.review_count}.png",
                "annotated_path": f"review-{self.review_count}-annotated.png",
                "ocr_items": items,
                "ocr_seconds": 0.0,
                "targets_map": targets,
                "targets": list(targets.values()),
                "field_verification": verification,
            }

        def human_window_image_click_in_bounds(self, _hwnd, *_args, **kwargs):
            self.confirm_snapshot = str(kwargs.get("expected_snapshot_id") or "")
            if not self.snapshot_valid or self.confirm_snapshot != self.snapshot_id:
                raise AssertionError("confirm reused a stale invite snapshot")
            raise ConfirmReached("confirm reached with a fresh snapshot")

    fake_ops = FakeOps()
    original_ops = add_friend_windows._SIDECAR_OPS
    try:
        add_friend_windows.bind_sidecar_ops(fake_ops)
        with (
            patch.object(
                add_friend_windows,
                "add_friend_invite_form_targets",
                side_effect=lambda *_args, **_kwargs: fake_ops.targets(),
            ),
            patch.object(
                add_friend_windows,
                "draw_add_friend_screen_annotation",
                return_value="annotated.png",
            ),
        ):
            try:
                add_friend_windows.fill_add_friend_invite_form_and_confirm(
                    1001,
                    Path(tempfile.mkdtemp(prefix="add-friend-fresh-field-test-")),
                    verify_message="您好",
                    remark_name="CJAB17EF",
                    remark_code="CJAB17EF",
                    frame_seed={
                        "hwnd": 1001,
                        "screenshot": image,
                        "screenshot_path": "invite-candidate.png",
                        "ocr_items": [{"text": "申请添加朋友"}],
                        "layout_snapshot": fake_ops.layout_snapshot_for_image(image),
                        "layout_snapshot_id": "invite-snapshot-1",
                        "frame_id": "frame-1",
                    },
                )
            except ConfirmReached:
                pass
            else:
                raise AssertionError("fresh invite form flow did not reach confirm")
    finally:
        add_friend_windows.bind_sidecar_ops(original_ops)

    assert_true(
        fake_ops.paste_calls
        == [
            ("invite_greeting", "invite-snapshot-1", True),
            ("invite_remark", "invite-snapshot-1", False),
        ],
        f"stable invite fields did not reuse the same snapshot: {fake_ops.paste_calls}",
    )
    assert_true(fake_ops.review_count == 1, f"unexpected invite recapture count: {fake_ops.review_count}")
    assert_true(
        fake_ops.capture_count == 0,
        f"the discovered invite-form frame should be reused before filling: {fake_ops.capture_count}",
    )
    assert_true(
        fake_ops.confirm_snapshot == "invite-snapshot-2",
        f"confirm did not use final reviewed snapshot: {fake_ops.confirm_snapshot}",
    )


def test_discovered_search_dialog_frame_is_forwarded_without_recapture() -> None:
    from PIL import Image

    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import (
        add_friend_windows,
    )

    image = Image.new("RGB", (468, 520), (255, 255, 255))
    dialog_snapshot = {
        "layout_snapshot_id": "dialog-snapshot-1",
        "frame_id": "dialog-frame-1",
        "valid": True,
    }
    dialog_seed = {
        "hwnd": 2002,
        "screenshot": image,
        "screenshot_path": "dialog-candidate.png",
        "ocr_items": [{"text": "搜索手机号/微信号"}],
        "layout_snapshot": dialog_snapshot,
        "layout_snapshot_id": "dialog-snapshot-1",
        "frame_id": "dialog-frame-1",
    }

    class FakeOps:
        def add_friend_paced_pause(self, *_args, **_kwargs) -> float:
            return 0.0

        def human_window_image_hover(self, *_args, **_kwargs):
            return {"ok": True}

        def human_window_image_click_in_bounds(self, *_args, **_kwargs):
            return {"ok": True}

        def wait_for_add_friend_dialog_window(self, **_kwargs):
            return {
                "ok": True,
                "hwnd": 2002,
                "geometry": {"width": 468, "height": 520},
                "_frame_seed": dialog_seed,
            }

        def get_window_geometry(self, _hwnd):
            return {"width": 468, "height": 520}

        def layout_snapshot_metadata(self, _hwnd):
            return {"ok": True, "snapshot": dialog_snapshot}

        def capture_wechat_window_visible_screen(self, *_args, **_kwargs):
            raise AssertionError("discovered dialog frame was recaptured")

    fake_ops = FakeOps()
    original_ops = add_friend_windows._SIDECAR_OPS
    try:
        add_friend_windows.bind_sidecar_ops(fake_ops)
        with patch.object(
            add_friend_windows,
            "draw_add_friend_screen_annotation",
            return_value="dialog-annotated.png",
        ):
            result = add_friend_windows.click_add_friend_menu_entry_and_capture(
                1001,
                Path(tempfile.mkdtemp(prefix="add-friend-dialog-seed-test-")),
                menu_targets=[
                    {
                        "name": "add_friend_menu_entry",
                        "source": "ocr_popup_menu_item",
                        "x": 320,
                        "y": 150,
                        "click_bounds": [260, 120, 380, 180],
                        "layout_snapshot_id": "menu-snapshot-1",
                    }
                ],
            )
    finally:
        add_friend_windows.bind_sidecar_ops(original_ops)

    assert_true(result.get("clicked") is True, f"dialog frame reuse failed: {result}")
    assert_true(
        result.get("_next_frame_seed") is dialog_seed,
        "the exact discovered dialog frame must be handed to query input",
    )


def test_invite_confirm_uses_durable_action_journal_before_click() -> None:
    from PIL import Image

    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import (
        add_friend_windows,
    )

    image = Image.new("RGB", (468, 834), (255, 255, 255))
    popup_snapshot = _production_popup_layout_snapshot(image.size, hwnd=1001)
    targets_map = {
        "invite_greeting_textarea": {
            "name": "invite_greeting_textarea",
            "x": 120,
            "y": 220,
            "click_bounds": [40, 160, 428, 280],
            "layout_snapshot_id": popup_snapshot["layout_snapshot_id"],
        },
        "invite_remark_input": {
            "name": "invite_remark_input",
            "x": 120,
            "y": 340,
            "click_bounds": [40, 300, 428, 380],
            "layout_snapshot_id": popup_snapshot["layout_snapshot_id"],
        },
        "invite_confirm_button": {
            "name": "invite_confirm_button",
            "x": 360,
            "y": 790,
            "click_bounds": [300, 750, 430, 820],
            "layout_snapshot_id": popup_snapshot["layout_snapshot_id"],
        },
    }
    field_verification = {
        "ok": True,
        "verify_message": {"ok": True},
        "remark_name": {"ok": True},
        "remark_code": {"ok": True},
    }

    class FakeOps:
        def __init__(self) -> None:
            self.events: list[tuple[str, object]] = []
            self.capture_count = 0

        def add_friend_paced_pause(self, *_args, **_kwargs) -> float:
            return 0.0

        def capture_wechat_window_visible_screen(self, *_args, **_kwargs):
            self.capture_count += 1
            if self.capture_count == 1:
                return image, "before.png"
            self.events.append(("post_click_capture", None))
            raise RuntimeError("simulated post-click capture failure")

        def run_ocr_on_screen_region(self, *_args, **_kwargs):
            return []

        def paste_invite_form_text(self, *_args, **_kwargs):
            return {"ok": True}

        def capture_invite_form_field_review(self, *_args, **_kwargs):
            return {
                "shot": image,
                "screenshot_path": "filled.png",
                "annotated_path": "filled-annotated.png",
                "ocr_items": [],
                "ocr_seconds": 0.0,
                "targets_map": targets_map,
                "targets": list(targets_map.values()),
                "field_verification": field_verification,
            }

        def write_action_phase_journal(self, _path, phase, **payload) -> None:
            self.events.append(("journal", {"phase": phase, **payload}))

        def human_window_image_click_in_bounds(self, *_args, **_kwargs):
            self.events.append(("confirm_click", None))
            return {"ok": True}

    fake_ops = FakeOps()
    original_ops = add_friend_windows._SIDECAR_OPS
    try:
        add_friend_windows.bind_sidecar_ops(fake_ops)
        with (
            patch.object(
                add_friend_windows,
                "add_friend_invite_form_targets",
                return_value=targets_map,
            ),
            patch.object(
                add_friend_windows,
                "draw_add_friend_screen_annotation",
                return_value="annotated.png",
            ),
        ):
            try:
                add_friend_windows.fill_add_friend_invite_form_and_confirm(
                    1001,
                    Path(tempfile.mkdtemp(prefix="add-friend-confirm-test-")),
                    verify_message="您好",
                    remark_name="客户-CJ8K2P",
                    remark_code="CJ8K2P",
                    action_journal_path="action-journal.json",
                )
            except RuntimeError as exc:
                assert_true(
                    "post-click capture failure" in str(exc),
                    f"unexpected post-click failure: {exc!r}",
                )
            else:
                raise AssertionError("post-click diagnostic failure was not raised")
    finally:
        add_friend_windows.bind_sidecar_ops(original_ops)

    event_names = [name for name, _payload in fake_ops.events]
    assert_true(
        event_names == ["journal", "confirm_click", "journal", "post_click_capture"],
        f"unexpected irreversible-action ordering: {fake_ops.events}",
    )
    trigger = fake_ops.events[0][1]
    confirmed = fake_ops.events[2][1]
    assert_true(
        isinstance(trigger, dict) and trigger.get("phase") == "trigger_attempted",
        f"trigger_attempted must be durable before click: {trigger}",
    )
    assert_true(
        isinstance(confirmed, dict) and confirmed.get("phase") == "confirmed",
        f"confirmed must be durable after successful click: {confirmed}",
    )
    assert_true(
        confirmed.get("business_state") == "invite_sent"
        and confirmed.get("business_result_confirmed") is True,
        f"successful click must confirm invite_sent: {confirmed}",
    )
    terminal = confirmed.get("terminal_payload") or {}
    assert_true(
        terminal.get("ok") is True
        and terminal.get("task_status") == "completed"
        and terminal.get("result_code") == "invite_sent",
        f"post-click diagnostics must not downgrade invite_sent: {terminal}",
    )


def test_post_confirm_residual_dialog_uses_only_exact_top_title() -> None:
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr.add_friend_windows import (
        add_friend_residual_dialog_close_target,
    )

    image_size = (468, 834)
    popup_snapshot = _production_popup_layout_snapshot(image_size)
    sparse_title = [{
        "text": "添加朋友",
        "left": 188,
        "top": 12,
        "right": 280,
        "bottom": 42,
        "center_x": 234,
        "center_y": 27,
        "confidence": 0.99,
    }]
    target = add_friend_residual_dialog_close_target(
        sparse_title,
        image_size,
        layout_snapshot=popup_snapshot,
    )
    assert_true(target is not None, "sparse real add-friend page should be closable from its title")
    assert_true(
        target.get("click_bounds") == [412, 6, 462, 58],
        f"close target must stay inside the dialog title bar: {target}",
    )
    body_only = [{**sparse_title[0], "top": 260, "bottom": 292, "center_y": 276}]
    assert_true(
        add_friend_residual_dialog_close_target(body_only, image_size, layout_snapshot=popup_snapshot) is None,
        "body copy must not authorize a close click",
    )
    invite_form_title = [{**sparse_title[0], "text": "申请添加朋友"}]
    assert_true(
        add_friend_residual_dialog_close_target(invite_form_title, image_size, layout_snapshot=popup_snapshot) is None,
        "the invite form title must not be mistaken for the residual profile dialog",
    )


def _run_post_confirm_cleanup_case(
    *,
    close_click_ok: bool,
    window_disappears: bool,
    window_visible_after_click: bool = True,
) -> tuple[dict[str, object], object]:
    from PIL import Image

    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import add_friend_windows

    image = Image.new("RGB", (468, 834), (255, 255, 255))
    popup_snapshot = _production_popup_layout_snapshot(image.size, hwnd=1001)
    targets_map = {
        "invite_greeting_textarea": {"x": 120, "y": 220, "click_bounds": [40, 160, 428, 280], "layout_snapshot_id": popup_snapshot["layout_snapshot_id"]},
        "invite_remark_input": {"x": 120, "y": 340, "click_bounds": [40, 300, 428, 380], "layout_snapshot_id": popup_snapshot["layout_snapshot_id"]},
        "invite_confirm_button": {"x": 360, "y": 790, "click_bounds": [300, 750, 430, 820], "layout_snapshot_id": popup_snapshot["layout_snapshot_id"]},
    }

    class WindowApi:
        def __init__(self) -> None:
            self.exists = True
            self.visible = True

        def IsWindow(self, _hwnd: int) -> bool:
            return self.exists

        def IsWindowVisible(self, _hwnd: int) -> bool:
            return self.exists and self.visible

    class FakeOps:
        def __init__(self) -> None:
            self.capture_count = 0
            self.capture_hwnds: list[int] = []
            self.ocr_count = 0
            self.click_names: list[str] = []
            self.click_hwnds: list[int] = []
            self.journal_writes: list[dict[str, object]] = []
            self.win32gui = WindowApi()

        def add_friend_paced_pause(self, *_args, **_kwargs) -> float:
            return 0.0

        def capture_wechat_window_visible_screen(self, hwnd, *_args, **_kwargs):
            self.capture_count += 1
            self.capture_hwnds.append(int(hwnd))
            return image, f"capture-{self.capture_count}.png"

        def run_ocr_on_screen_region(self, *_args, **_kwargs):
            self.ocr_count += 1
            # Reproduce the live failure: the sparse post-confirm profile is
            # still open, but OCR never returns its title.
            return []

        def layout_snapshot_for_image(self, _image):
            return popup_snapshot

        def paste_invite_form_text(self, *_args, **_kwargs):
            return {"ok": True}

        def capture_invite_form_field_review(self, *_args, **_kwargs):
            return {
                "shot": image,
                "screenshot_path": "filled.png",
                "annotated_path": "filled-annotated.png",
                "ocr_items": [],
                "ocr_seconds": 0.0,
                "targets_map": targets_map,
                "targets": list(targets_map.values()),
                "field_verification": {
                    "ok": True,
                    "verify_message": {"ok": True},
                    "remark_name": {"ok": True},
                    "remark_code": {"ok": True},
                },
            }

        def write_action_phase_journal(self, _path, phase, **kwargs):
            self.journal_writes.append({"phase": phase, **kwargs})
            return {"ok": True}

        def human_window_image_click_in_bounds(self, hwnd, *_args, **kwargs):
            action_name = str(kwargs.get("action_name") or "")
            self.click_names.append(action_name)
            self.click_hwnds.append(int(hwnd))
            if action_name == "post_confirm_add_friend_dialog_close":
                if not close_click_ok:
                    return {"ok": False, "reason": "simulated_close_click_failure"}
                if window_disappears:
                    self.win32gui.exists = False
                    self.win32gui.visible = False
                else:
                    self.win32gui.visible = window_visible_after_click
            return {"ok": True}

    fake_ops = FakeOps()
    original_ops = add_friend_windows._SIDECAR_OPS
    try:
        add_friend_windows.bind_sidecar_ops(fake_ops)
        with (
            patch.object(add_friend_windows, "add_friend_invite_form_targets", return_value=targets_map),
            patch.object(add_friend_windows, "draw_add_friend_screen_annotation", return_value="annotated.png"),
        ):
            result = add_friend_windows.fill_add_friend_invite_form_and_confirm(
                1001,
                Path(tempfile.mkdtemp(prefix="add-friend-cleanup-test-")),
                verify_message="您好",
                remark_name="客户-CJ8K2P",
                remark_code="CJ8K2P",
                action_journal_path="action-journal.json",
                parent_dialog_hwnd=2002,
            )
    finally:
        add_friend_windows.bind_sidecar_ops(original_ops)

    return result, fake_ops


def test_post_confirm_residual_dialog_is_closed_once_when_title_ocr_misses() -> None:
    result, fake_ops = _run_post_confirm_cleanup_case(
        close_click_ok=True,
        window_disappears=True,
    )

    assert_true(result.get("ok") is True, f"invite result should remain successful: {result}")
    assert_true(
        fake_ops.click_names == ["invite_confirm_button_click", "post_confirm_add_friend_dialog_close"],
        f"residual dialog must be closed exactly once after confirm: {fake_ops.click_names}",
    )
    assert_true(
        fake_ops.capture_hwnds == [1001, 2002]
        and fake_ops.click_hwnds == [1001, 2002],
        f"post-confirm OCR and close must target the surviving parent dialog: "
        f"captures={fake_ops.capture_hwnds}, clicks={fake_ops.click_hwnds}",
    )
    cleanup = result.get("post_confirm_cleanup") or {}
    assert_true(
        cleanup.get("detected") is True
        and cleanup.get("attempted") is True
        and cleanup.get("closed") is True,
        f"cleanup evidence mismatch: {cleanup}",
    )
    assert_true(
        cleanup.get("detection_source") == "known_dialog_hwnd",
        f"known dialog HWND must authorize cleanup when title OCR misses: {cleanup}",
    )
    journal_terminal = (fake_ops.journal_writes[-1].get("terminal_payload") or {})
    assert_true(
        (journal_terminal.get("post_confirm_cleanup") or {}).get("state") == "closed",
        f"durable terminal evidence must record successful cleanup: {journal_terminal}",
    )


def test_post_confirm_close_click_failure_is_not_reported_as_closed() -> None:
    result, fake_ops = _run_post_confirm_cleanup_case(
        close_click_ok=False,
        window_disappears=False,
    )

    assert_true(result.get("ok") is True, f"irreversible invite result must remain successful: {result}")
    cleanup = result.get("post_confirm_cleanup") or {}
    assert_true(
        fake_ops.click_names == ["invite_confirm_button_click", "post_confirm_add_friend_dialog_close"],
        f"cleanup must be attempted exactly once: {fake_ops.click_names}",
    )
    assert_true(
        cleanup.get("attempted") is True
        and cleanup.get("closed") is False
        and cleanup.get("reason") == "dialog_close_click_failed",
        f"failed close click must remain an explicit unclosed result: {cleanup}",
    )
    journal_terminal = (fake_ops.journal_writes[-1].get("terminal_payload") or {})
    assert_true(
        (journal_terminal.get("post_confirm_cleanup") or {}).get("state") == "unclosed",
        f"durable terminal evidence must not hide cleanup failure: {journal_terminal}",
    )


def test_post_confirm_visible_window_is_not_reported_closed_when_verify_ocr_misses() -> None:
    result, _fake_ops = _run_post_confirm_cleanup_case(
        close_click_ok=True,
        window_disappears=False,
        window_visible_after_click=True,
    )

    assert_true(result.get("ok") is True, f"irreversible invite result must remain successful: {result}")
    cleanup = result.get("post_confirm_cleanup") or {}
    verification = cleanup.get("verification") or {}
    assert_true(
        cleanup.get("attempted") is True
        and cleanup.get("closed") is False
        and cleanup.get("reason") == "residual_dialog_still_visible",
        f"a surviving visible HWND must never be inferred closed from missing OCR: {cleanup}",
    )
    assert_true(
        verification.get("window_exists") is True
        and verification.get("window_visible") is True
        and verification.get("residual_target") is None,
        f"verification must preserve the OCR miss and live-window evidence: {verification}",
    )


def test_query_verify_invalid_dialog_handle_returns_structured_failure() -> None:
    source = (PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py").read_text(encoding="utf-8")
    section = source.split("def input_add_friend_query_and_search", 1)[1].split("def write_add_friend_entry_click_review", 1)[0]
    assert_true("dialog_handle_invalid_during_query_verify" in section, "query verify invalid hwnd must not traceback")
    assert_true(
        '"state": "dialog_handle_invalid"' in section or "'state': 'dialog_handle_invalid'" in section,
        "invalid dialog hwnd should become a structured failed state",
    )
    assert_true(
        '"current_step": "query_input_verify"' in section or "'current_step': 'query_input_verify'" in section,
        "invalid dialog hwnd should report the query verify step",
    )
    assert_true("add_friend_server_report_payload(" in section, "invalid dialog hwnd should keep server report payload")


def test_search_clear_reacquires_current_frame_target_and_fails_closed() -> None:
    from PIL import Image

    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import add_friend_windows

    image = Image.new("RGB", (468, 520), (245, 246, 248))
    snapshot = _production_popup_layout_snapshot(image.size, hwnd=4242)
    current_items = [
        {
            "text": "微信号/手机号",
            "left": 42,
            "top": 76,
            "right": 260,
            "bottom": 118,
            "center_x": 151,
            "center_y": 97,
            "confidence": 0.99,
        },
        {
            "text": "搜索",
            "left": 330,
            "top": 76,
            "right": 405,
            "bottom": 118,
            "center_x": 367,
            "center_y": 97,
            "confidence": 0.99,
        },
    ]

    class Constants:
        VK_ESCAPE = 27
        VK_BACK = 8
        VK_DELETE = 46

    class FakeOps:
        win32con = Constants()

        def __init__(self, *, resolved: bool) -> None:
            self.resolved = resolved
            self.clicks: list[dict[str, object]] = []
            self.keys: list[int] = []

        def add_friend_human_pause(self, *_args, **_kwargs) -> float:
            return 0.0

        def key_press(self, key: int) -> None:
            self.keys.append(int(key))

        def capture_wechat_window_visible_screen(self, *_args, **_kwargs):
            return image, "fresh.png"

        def layout_snapshot_for_image(self, _image):
            return snapshot if self.resolved else None

        def run_ocr_on_screen_region(self, *_args, **_kwargs):
            return current_items

        def human_window_image_click_in_bounds(self, hwnd, x, y, **kwargs):
            self.clicks.append({"hwnd": hwnd, "x": x, "y": y, **kwargs})
            return {"ok": True, "x": x, "y": y}

    original_ops = add_friend_windows._SIDECAR_OPS
    try:
        resolved_ops = FakeOps(resolved=True)
        add_friend_windows.bind_sidecar_ops(resolved_ops)
        result = add_friend_windows.clear_add_friend_sidebar_search_box(
            4242,
            9999,
            9999,
            target_hint="13800000051",
        )
        assert_true(result.get("ok") is True, f"fresh search target should be usable: {result}")
        assert_true(len(resolved_ops.clicks) == 1, f"expected one fresh-frame click: {resolved_ops.clicks}")
        click = resolved_ops.clicks[0]
        assert_true(
            (click.get("x"), click.get("y")) == (151, 97),
            f"stale 9999,9999 coordinates must be ignored: {click}",
        )
        assert_true(
            click.get("expected_snapshot_id") == snapshot.get("layout_snapshot_id"),
            f"click must be tied to the fresh popup snapshot: {click}",
        )

        unresolved_ops = FakeOps(resolved=False)
        add_friend_windows.bind_sidecar_ops(unresolved_ops)
        unresolved = add_friend_windows.clear_add_friend_sidebar_search_box(
            4242,
            123,
            97,
            target_hint="13800000051",
        )
        assert_true(
            unresolved.get("error_code") == "WECHAT_UI_LAYOUT_UNRESOLVED",
            f"unresolved fresh frame must fail closed: {unresolved}",
        )
        assert_true(not unresolved_ops.clicks, f"unresolved layout must perform zero clicks: {unresolved_ops.clicks}")
    finally:
        add_friend_windows.bind_sidecar_ops(original_ops)


def test_add_friend_search_targets_never_fall_back_to_unbounded_clicks() -> None:
    source = (
        PROJECT_ROOT
        / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py"
    ).read_text(encoding="utf-8")
    section = source.split("def input_add_friend_query_and_search", 1)[1].split(
        "def write_add_friend_entry_click_review", 1
    )[0]
    assert_true(
        "add_friend_search_input_bounds_missing" in section
        and "add_friend_search_button_bounds_missing" in section,
        "missing dynamic bounds must have explicit fail-closed states",
    )
    assert_true(
        "_ops().human_window_image_click(hwnd" not in section,
        "add-friend search must not retain an unbounded/fallback click path",
    )


def test_add_friend_primary_locator_contract() -> None:
    from PIL import Image, ImageDraw

    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (
        add_friend_menu_candidate_targets,
        add_friend_plus_entry_target,
        add_friend_query_visible_in_items,
        add_friend_search_result_add_contact_target,
        find_add_friend_page_search_targets,
    )
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import window_layout

    def ocr_item(text: str, left: int, top: int, right: int, bottom: int) -> dict[str, object]:
        return {
            "text": text,
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "center_x": int((left + right) / 2),
            "center_y": int((top + bottom) / 2),
            "confidence": 0.91,
        }

    def plus_icon_image() -> Image.Image:
        image, _point, _bounds, _snapshot = plus_icon_image_for_size(981, 860)
        return image

    def plus_icon_image_for_size(
        width: int,
        height: int,
        *,
        dpi_scale: float = 1.0,
    ) -> tuple[Image.Image, tuple[int, int], list[int], dict[str, object]]:
        image = Image.new("RGB", (width, height), (120, 120, 120))
        pixels = image.load()
        nav_x = int(width * 0.12)
        sidebar_x = int(width * 0.40)
        header_y = int(height * 0.12)
        input_y = int(height * 0.80)
        for x in (nav_x, sidebar_x):
            for y in range(height):
                pixels[x - 1, y] = (20, 20, 20)
                pixels[x + 1, y] = (230, 230, 230)
        for y in (header_y, input_y):
            for x in range(width):
                pixels[x, y - 1] = (20, 20, 20)
                pixels[x, y + 1] = (230, 230, 230)
        layout = window_layout.build_structural_layout_regions(image)
        assert_true(layout.get("ok"), f"real layout builder rejected plus frame: {layout}")
        header_bounds = list(layout["regions"]["sidebar_header_bounds"])
        header_width = header_bounds[2] - header_bounds[0]
        header_center_y = int((header_bounds[1] + header_bounds[3]) / 2)
        search_anchor = {
            "name": "sidebar_search_anchor",
            "text": "Q搜索",
            "bounds": [
                header_bounds[0] + max(4, int(header_width * 0.08)),
                header_center_y - 10,
                header_bounds[0] + max(28, int(header_width * 0.42)),
                header_center_y + 10,
            ],
            "confidence": 0.95,
        }
        snapshot = window_layout.build_layout_snapshot(
            hwnd=1001,
            frame_id=f"plus-{width}x{height}@{dpi_scale}",
            capture_mode=window_layout.CAPTURE_MODE_WINDOW_VISIBLE_SCREEN,
            image_size=(width, height),
            capture_screen_origin=[0, 0],
            window_rect=[0, 0, width, height],
            client_rect=[0, 0, width, height],
            client_screen_origin=[0, 0],
            dpi_scale=dpi_scale,
            regions=layout["regions"],
            anchors=[*layout["anchors"], search_anchor],
            confidence=layout["confidence"],
            conflicts=layout["conflicts"],
            executable=bool(layout.get("ok")),
        )
        bounds = list(snapshot["sidebar_header_bounds"])
        left, top, right, bottom = bounds
        center_x = min(right - 10, max(left + 18, right - 22))
        center_y = int((top + bottom) / 2)
        draw = ImageDraw.Draw(image)
        draw.line((center_x - 9, center_y, center_x + 9, center_y), fill=(45, 52, 64), width=3)
        draw.line((center_x, center_y - 9, center_x, center_y + 9), fill=(45, 52, 64), width=3)
        return image, (center_x, center_y), bounds, snapshot

    def small_add_friend_image() -> Image.Image:
        image = Image.new("RGB", (468, 520), (245, 246, 248))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((32, 72, 292, 122), radius=8, fill=(235, 238, 242), outline=(214, 220, 228), width=1)
        draw.rounded_rectangle((310, 72, 398, 122), radius=8, fill=(8, 189, 116), outline=(8, 189, 116), width=1)
        return image

    def assert_locator(target: dict[str, object], name: str) -> None:
        for field in [
            "strategy",
            "region",
            "candidates",
            "selected_reason",
            "bounds",
            "point",
            "confidence",
            "fallback_used",
            "fallback_reason",
            "locator",
        ]:
            assert_true(field in target, f"{name} locator missing field {field}: {target}")
        assert_true(target.get("x") == target["point"][0] and target.get("y") == target["point"][1], f"{name} legacy x/y mismatch: {target}")
        assert_true(target.get("click_bounds") == target.get("bounds"), f"{name} click bounds mismatch: {target}")

    primary_image, _primary_point, _primary_bounds, primary_snapshot = plus_icon_image_for_size(981, 860)
    plus_target = add_friend_plus_entry_target(
        {"width": 981, "height": 860, "left": 0, "top": 0, "right": 981, "bottom": 860},
        (981, 860),
        [ocr_item("搜索", 112, 60, 154, 82)],
        screenshot=primary_image,
        route_kind="windows",
        layout_snapshot=primary_snapshot,
    )
    assert_locator(plus_target, "plus_entry")
    assert_true(plus_target.get("strategy") == "gray_v0_9_20_region_reference_map", f"plus locator strategy mismatch: {plus_target}")
    assert_true(plus_target.get("source") == "startup_calibration_region_map", f"plus locator must use the startup-calibrated operation region: {plus_target}")
    assert_true(plus_target.get("executable") is True, f"calibrated plus mapping should be executable: {plus_target}")
    assert_true(plus_target.get("fallback_used") is False, f"plus locator must not execute fallback clicks: {plus_target}")
    primary_point = [int(plus_target.get("x") or 0), int(plus_target.get("y") or 0)]
    primary_click_bounds = [int(value) for value in plus_target.get("click_bounds") or []]
    assert_true(
        primary_click_bounds[0] <= primary_point[0] <= primary_click_bounds[2]
        and primary_click_bounds[1] <= primary_point[1] <= primary_click_bounds[3],
        f"plus locator point must stay inside the calibrated operation region: {plus_target}",
    )
    primary_metadata = plus_target.get("metadata") or {}
    primary_search_bounds = next(
        anchor["bounds"]
        for anchor in primary_snapshot["anchors"]
        if anchor.get("name") == "sidebar_search_anchor"
    )
    assert_true(
        primary_search_bounds[1]
        <= primary_point[1]
        <= primary_search_bounds[3],
        f"plus click must stay within search-box height: {plus_target}",
    )
    assert_true(
        primary_metadata.get("plus_vertical_constraint_bounds")
        == primary_search_bounds,
        f"plus vertical constraint evidence missing: {plus_target}",
    )
    assert_true(primary_metadata.get("actual_resolution") == [981, 860], f"actual resolution missing: {plus_target}")
    assert_true(primary_metadata.get("dynamic_sidebar_header_bounds") == primary_snapshot["sidebar_header_bounds"], f"dynamic header missing: {plus_target}")
    assert_true(primary_metadata.get("dpi_scale") == 1.0, f"DPI diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("window_rect") == [0, 0, 981, 860], f"window rect diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("client_rect") == [0, 0, 981, 860], f"client rect diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("client_screen_origin") == [0, 0], f"client origin diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("capture_screen_origin") == [0, 0], f"capture origin diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("layout_snapshot_id") == primary_snapshot["layout_snapshot_id"], f"snapshot diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("layout_confidence") == primary_snapshot["confidence"], f"layout confidence diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("layout_conflicts") == primary_snapshot["conflicts"], f"layout conflicts diagnostic missing: {plus_target}")
    assert_true((primary_metadata.get("dynamic_layout_bounds") or {}).get("sidebar_header_bounds") == primary_snapshot["sidebar_header_bounds"], f"dynamic bounds diagnostic missing: {plus_target}")
    assert_true(primary_metadata.get("final_click_point") == primary_point, f"final click diagnostic mismatch: {plus_target}")
    assert_true(primary_metadata.get("layout_conflicts") == [], f"startup calibration must have no layout conflicts: {plus_target}")
    assert_true((primary_metadata.get("reference_mapping") or {}).get("reference_name") == "plus_entry", f"plus reference mapping missing: {plus_target}")
    assert_true("diagnostic_references" not in plus_target, f"legacy coordinate diagnostics must be absent: {plus_target}")

    missing_search_snapshot = dict(primary_snapshot)
    missing_search_snapshot["anchors"] = [
        anchor
        for anchor in primary_snapshot["anchors"]
        if anchor.get("name") != "sidebar_search_anchor"
    ]
    missing_search_target = add_friend_plus_entry_target(
        {"width": 981, "height": 860, "left": 0, "top": 0, "right": 981, "bottom": 860},
        (981, 860),
        [],
        screenshot=primary_image,
        route_kind="windows",
        layout_snapshot=missing_search_snapshot,
    )
    assert_true(
        missing_search_target.get("executable") is False,
        f"plus click must fail closed without measured search-box height: {missing_search_target}",
    )
    assert_true(
        missing_search_target.get("point") == [0, 0],
        f"missing search anchor must not retain a click point: {missing_search_target}",
    )

    for width, height, dpi_scale in [
        (980, 720, 1.0),
        (980, 860, 1.0),
        (1225, 816, 1.25),
        (1225, 1032, 1.25),
        (1470, 1032, 1.5),
        (1470, 1290, 1.5),
        (1920, 1200, 1.25),
        (2560, 1440, 1.25),
        (3840, 2160, 1.5),
    ]:
        matrix_image, _expected_visual_point, safe_bounds, matrix_snapshot = plus_icon_image_for_size(
            width,
            height,
            dpi_scale=dpi_scale,
        )
        header_width = safe_bounds[2] - safe_bounds[0]
        header_center_y = int((safe_bounds[1] + safe_bounds[3]) / 2)
        matrix_search_item = ocr_item(
            "Q搜索",
            safe_bounds[0] + max(4, int(header_width * 0.08)),
            header_center_y - 10,
            safe_bounds[0] + max(28, int(header_width * 0.42)),
            header_center_y + 10,
        )
        matrix_target = add_friend_plus_entry_target(
            {"width": width, "height": height, "left": 0, "top": 0, "right": width, "bottom": height},
            (width, height),
            [matrix_search_item],
            screenshot=matrix_image,
            route_kind="windows",
            layout_snapshot=matrix_snapshot,
        )
        assert_locator(matrix_target, f"plus_entry_{width}x{height}")
        assert_true(matrix_target.get("source") == "startup_calibration_region_map", f"matrix plus locator must use startup region mapping: {matrix_target}")
        assert_true(matrix_target.get("executable") is True, f"matrix plus locator should be executable: {matrix_target}")
        assert_true(matrix_target.get("fallback_used") is False, f"matrix plus locator must not execute fallback: {matrix_target}")
        actual_point = [int(matrix_target.get("x") or 0), int(matrix_target.get("y") or 0)]
        matrix_search_bounds = next(
            anchor["bounds"]
            for anchor in matrix_snapshot["anchors"]
            if anchor.get("name") == "sidebar_search_anchor"
        )
        assert_true(
            safe_bounds[0] <= actual_point[0] <= safe_bounds[2] and safe_bounds[1] <= actual_point[1] <= safe_bounds[3],
            f"matrix plus locator outside calibrated safe bounds: {(width, height, actual_point, safe_bounds, matrix_target)}",
        )
        assert_true(
            matrix_search_bounds[1]
            <= actual_point[1]
            <= matrix_search_bounds[3],
            f"matrix plus click exceeds search-box height: {(width, height, actual_point, matrix_search_bounds)}",
        )
        assert_true(
            (matrix_target.get("metadata") or {}).get("reference_mapping", {}).get("region_name")
            == "sidebar_header_bounds",
            f"matrix plus locator must map within the startup sidebar header: {matrix_target}",
        )
        matrix_metadata = matrix_target.get("metadata") or {}
        assert_true(matrix_metadata.get("actual_resolution") == [width, height], f"matrix actual resolution missing: {matrix_target}")
        assert_true(matrix_metadata.get("dpi_scale") == dpi_scale, f"matrix DPI diagnostic missing: {matrix_target}")
        assert_true(matrix_metadata.get("dynamic_sidebar_header_bounds") == safe_bounds, f"matrix dynamic header missing: {matrix_target}")
        assert_true(matrix_metadata.get("final_click_point") == actual_point, f"matrix final click diagnostic mismatch: {matrix_target}")
        assert_true("diagnostic_references" not in matrix_target, f"matrix retained legacy coordinate diagnostics: {matrix_target}")

    fallback_plus_target = add_friend_plus_entry_target(
        {"width": 981, "height": 860, "left": 0, "top": 0, "right": 981, "bottom": 860},
        (981, 860),
        [],
        route_kind="windows",
    )
    assert_locator(fallback_plus_target, "plus_entry_fallback")
    assert_true(fallback_plus_target.get("source") == "dynamic_sidebar_header_bounds_missing", f"missing dynamic layout must fail closed: {fallback_plus_target}")
    assert_true(fallback_plus_target.get("executable") is False, f"missing visual plus must be non-executable: {fallback_plus_target}")
    assert_true(fallback_plus_target.get("fallback_used") is False, f"geometry fallback must not be executable: {fallback_plus_target}")
    assert_true(fallback_plus_target.get("point") == [0, 0], f"unresolved dynamic layout must not emit a click point: {fallback_plus_target}")

    for width, height in [(980, 720), (1225, 816), (1470, 1032), (2560, 1440)]:
        blank_image, blank_point, _blank_bounds, blank_snapshot = plus_icon_image_for_size(width, height)
        blank_draw = ImageDraw.Draw(blank_image)
        blank_draw.rectangle(
            (blank_point[0] - 12, blank_point[1] - 12, blank_point[0] + 12, blank_point[1] + 12),
            fill=(120, 120, 120),
        )
        blank_target = add_friend_plus_entry_target(
            {"width": width, "height": height, "left": 0, "top": 0, "right": width, "bottom": height},
            (width, height),
            [],
            screenshot=blank_image,
            route_kind="windows",
            layout_snapshot=blank_snapshot,
        )
        assert_locator(blank_target, f"plus_entry_blank_{width}x{height}")
        assert_true(blank_target.get("source") == "startup_calibration_region_map", f"blank matrix should still use the calibrated region map without OCR-reading '+': {blank_target}")
        assert_true(blank_target.get("executable") is True, f"blank matrix should not require direct '+' character or pixel recognition: {blank_target}")
        blank_actual = [int(blank_target.get("x") or 0), int(blank_target.get("y") or 0)]
        blank_bounds = [int(value) for value in blank_target.get("click_bounds") or []]
        blank_search_bounds = next(
            anchor["bounds"]
            for anchor in blank_snapshot["anchors"]
            if anchor.get("name") == "sidebar_search_anchor"
        )
        assert_true(
            blank_bounds[0] <= blank_actual[0] <= blank_bounds[2]
            and blank_bounds[1] <= blank_actual[1] <= blank_bounds[3],
            f"blank matrix mapping must stay inside the calibrated operation region: {blank_target}",
        )
        assert_true(
            blank_search_bounds[1]
            <= blank_actual[1]
            <= blank_search_bounds[3],
            f"blank plus click exceeds search-box height: {blank_target}",
        )
        assert_true(blank_target.get("fallback_used") is False, f"blank matrix fallback must stay disabled: {blank_target}")

    menu_targets = add_friend_menu_candidate_targets(
        [ocr_item("添加朋友", 270, 148, 336, 172)],
        (980, 860),
        plus_image_x=334,
        plus_image_y=70,
        include_expected=True,
        layout_snapshot=primary_snapshot,
    )
    menu_target = next(target for target in menu_targets if target.get("name") == "add_friend_menu_entry")
    assert_locator(menu_target, "add_friend_menu_entry")
    assert_true(menu_target.get("strategy") == "window_region_ocr_target", f"menu should prefer OCR target: {menu_target}")
    assert_true(menu_target.get("fallback_used") is False, f"menu OCR target should not mark fallback: {menu_target}")

    search_targets = find_add_friend_page_search_targets(
        [
            ocr_item("微信号/手机号", 430, 86, 540, 108),
            ocr_item("搜索", 700, 86, 744, 108),
        ],
        (980, 860),
        layout_snapshot=_production_popup_layout_snapshot((980, 860), hwnd=4101),
    )
    assert_locator(search_targets["input"], "add_friend_search_input")
    assert_locator(search_targets["button"], "add_friend_search_button")
    assert_true(search_targets["input"].get("strategy") == "window_region_ocr_target", f"search input should use OCR when available: {search_targets}")
    assert_true(search_targets["button"].get("strategy") == "window_region_ocr_target", f"search button should use OCR when available: {search_targets}")

    small_ocr_search_targets = find_add_friend_page_search_targets(
        [
            ocr_item("Q搜索微信号或者手机号", 50, 85, 258, 106),
            ocr_item("搜索", 327, 86, 364, 107),
        ],
        (468, 520),
        screenshot=small_add_friend_image(),
        layout_snapshot=_production_popup_layout_snapshot((468, 520), hwnd=4102),
    )
    assert_locator(small_ocr_search_targets["input"], "small_add_friend_ocr_search_input")
    assert_locator(small_ocr_search_targets["button"], "small_add_friend_ocr_search_button")
    assert_true(small_ocr_search_targets["input"].get("strategy") == "window_region_ocr_target", f"small dialog input should prefer OCR placeholder: {small_ocr_search_targets}")
    assert_true(small_ocr_search_targets["input"].get("fallback_used") is False, f"small dialog OCR input must not be fallback: {small_ocr_search_targets}")
    assert_true(small_ocr_search_targets["button"].get("strategy") == "window_region_ocr_target", f"small dialog button should prefer OCR button: {small_ocr_search_targets}")

    small_visual_search_targets = find_add_friend_page_search_targets(
        [],
        (468, 520),
        screenshot=small_add_friend_image(),
        layout_snapshot=_production_popup_layout_snapshot((468, 520), hwnd=4103),
    )
    assert_locator(small_visual_search_targets["input"], "small_add_friend_visual_search_input")
    assert_locator(small_visual_search_targets["button"], "small_add_friend_visual_search_button")
    assert_true(small_visual_search_targets["input"].get("strategy") == "visual_button_anchor_locator", f"small dialog should use visual button before fixed fallback: {small_visual_search_targets}")
    assert_true(small_visual_search_targets["button"].get("strategy") == "visual_button_locator", f"small dialog button should use visual locator: {small_visual_search_targets}")
    assert_true(small_visual_search_targets["input"].get("fallback_used") is False, f"visual input anchor must not be fixed fallback: {small_visual_search_targets}")

    try:
        find_add_friend_page_search_targets(
            [],
            (468, 520),
            layout_snapshot=_production_popup_layout_snapshot((468, 520), hwnd=4104),
        )
    except RuntimeError as exc:
        assert_true(
            "WECHAT_UI_LAYOUT_UNRESOLVED" in str(exc),
            f"missing semantic/visual search evidence must fail closed: {exc}",
        )
    else:
        raise AssertionError("missing semantic/visual search evidence must not use fixed fallback")

    exact_query = add_friend_query_visible_in_items("13800000051", [ocr_item("13800000051", 84, 85, 188, 106), ocr_item("搜索", 327, 86, 364, 107)])
    assert_true(exact_query.get("ok") is True, f"exact phone should verify: {exact_query}")
    residue_query = add_friend_query_visible_in_items("13800000051", [ocr_item("1380000000313866677777", 84, 85, 260, 106), ocr_item("搜索", 327, 86, 364, 107)])
    assert_true(residue_query.get("ok") is False, f"old+new phone residue must fail exact verification: {residue_query}")

    add_contact = add_friend_search_result_add_contact_target(
        [ocr_item("添加到通讯录", 600, 310, 720, 340)],
        (980, 860),
        layout_snapshot=_production_popup_layout_snapshot((980, 860), hwnd=4105),
    )
    assert_true(isinstance(add_contact, dict), f"add-contact target missing: {add_contact}")
    assert_locator(add_contact, "add_contact_entry_button")
    assert_true(add_contact.get("strategy") == "window_region_ocr_target", f"add-contact should use OCR target: {add_contact}")


def test_add_friend_live_window_paths_pass_screenshot_to_plus_locator() -> None:
    source = (PROJECT_ROOT / "apps/wechat_ai_customer_service/adapters/wechat_win32_ocr/add_friend_windows.py").read_text(encoding="utf-8")
    pre_click_section = source.split("def add_friend_pre_click_main_window_readiness", 1)[1].split("def add_friend_calibration_payload", 1)[0]
    calibration_section = source.split("def add_friend_calibration_payload", 1)[1].split("def click_add_friend_ocr_item", 1)[0]
    for name, section in [
        ("formal pre-click", pre_click_section),
        ("calibration", calibration_section),
    ]:
        assert_true(
            "finalize_add_friend_entry_layout_snapshot(" in section
            and "add_friend_plus_entry_target(" in section
            and "screenshot=screenshot" in section
            and "layout_snapshot=layout_snapshot" in section,
            f"{name} path must explicitly finalize the full-OCR layout before the visual plus locator",
        )


def test_add_friend_ocr_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_ocr import (
        compact_ocr_text,
        matched_ocr_tokens,
        normalize_ocr_text_value,
        ocr_item_text,
        ocr_surface_text,
        ocr_text_has_any,
    )

    assert_true(normalize_ocr_text_value("  添加\u3000朋友  ") == "添加 朋友", "OCR normalization should trim and normalize full-width spaces")
    assert_true(compact_ocr_text("  添 加\u3000朋 友  ") == "添加朋友", "OCR compact text mismatch")
    assert_true(ocr_item_text({"text": " 等 待 验 证 "}) == "等待验证", "OCR item text mismatch")
    surface = ocr_surface_text([{"text": "申请添加朋友"}, {"text": " 确 定 "}, {"missing": "ignored"}])
    assert_true(surface == "申请添加朋友\n确定", f"OCR surface mismatch: {surface}")
    assert_true(ocr_text_has_any(surface, ("发送添加朋友申请", "申请添加朋友")), "OCR token match should find application form")
    assert_true(matched_ocr_tokens("操作频繁，请稍后再试", ("操作频繁", "等待验证")) == ["操作频繁"], "OCR matched token mismatch")


def test_add_friend_pacing_tier_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_pacing import (
        DEFAULT_ADD_FRIEND_PACING_TIERS,
        normalize_pacing_tier,
        pacing_metadata,
        pacing_range,
    )

    for tier in ["critical_click", "input", "post_confirm_cleanup", "verify", "report", "default"]:
        assert_true(tier in DEFAULT_ADD_FRIEND_PACING_TIERS, f"missing pacing tier: {tier}")
        low, high = pacing_range(tier)
        assert_true(0 <= low <= high, f"invalid pacing range for {tier}: {(low, high)}")
        meta = pacing_metadata(tier, reason="smoke")
        assert_true(meta.get("tier") == tier, f"pacing metadata tier mismatch: {meta}")
        assert_true(meta.get("profile") == "balanced", f"pacing should default to balanced profile: {meta}")
    assert_true(pacing_range("report") == (0, 0), f"report tier should not wait: {pacing_range('report')}")
    assert_true(normalize_pacing_tier("missing") == "default", "unknown pacing tier should fallback to default")


def test_add_friend_result_mapping_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_result_mapping import (
        ERROR_ACCOUNT_RESTRICTED,
        ERROR_INVITE_CONFIRM_CLICK_FAILED,
        ERROR_PHONE_NOT_FOUND,
        RESULT_INVITE_SENT,
        add_friend_after_confirm_result,
        add_friend_search_not_found_result,
        add_friend_server_report_payload,
    )

    report = add_friend_server_report_payload(
        task_status="completed",
        result_code=RESULT_INVITE_SENT,
        current_step="task_completed",
    )
    assert_true(report == {
        "task.status": "completed",
        "task.result_code": RESULT_INVITE_SENT,
        "task.current_step": "task_completed",
    }, f"server report mismatch: {report}")

    invite_sent = add_friend_after_confirm_result(
        confirm_ok=True,
        surface_text="申请添加朋友 确定",
        invite_form_detected=True,
    )
    assert_true(invite_sent.get("task_status") == "completed", f"invite sent should complete: {invite_sent}")
    assert_true(invite_sent.get("result_code") == RESULT_INVITE_SENT, f"invite sent result mismatch: {invite_sent}")
    assert_true(invite_sent.get("result_code") != "already_friend", f"confirm path must not emit already_friend: {invite_sent}")

    restricted = add_friend_after_confirm_result(
        confirm_ok=True,
        surface_text="操作频繁，请稍后再试",
        invite_form_detected=False,
    )
    assert_true(restricted.get("error_code") == ERROR_ACCOUNT_RESTRICTED, f"restricted mapping mismatch: {restricted}")

    failed_click = add_friend_after_confirm_result(
        confirm_ok=False,
        surface_text="",
        invite_form_detected=False,
    )
    assert_true(failed_click.get("error_code") == ERROR_INVITE_CONFIRM_CLICK_FAILED, f"confirm failure mismatch: {failed_click}")

    not_found = add_friend_search_not_found_result(
        query="13800000051",
        not_found={"detected": True},
        screenshot_path="raw.png",
        annotated_path="annotated.png",
        ocr_items=[],
    )
    assert_true(not_found.get("error_code") == ERROR_PHONE_NOT_FOUND, f"not-found mapping mismatch: {not_found}")
    assert_true(not_found.get("server_report_payload", {}).get("task.error_code") == ERROR_PHONE_NOT_FOUND, f"not-found report mismatch: {not_found}")


def test_add_friend_screenshot_artifact_contract() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_screenshot import (
        normalize_region,
        sanitize_artifact_label,
        screenshot_artifact_filename,
        screenshot_artifact_metadata,
    )

    assert_true(sanitize_artifact_label(" add friend:before/点击 ") == "add_friend_before", "screenshot label sanitization mismatch")
    assert_true(screenshot_artifact_filename("add friend:before", timestamp_ms=123) == "add_friend_before_123.png", "screenshot filename mismatch")
    assert_true(normalize_region([20, 30, 10, 5]) == [10, 5, 20, 30], "screenshot region normalization mismatch")
    meta = screenshot_artifact_metadata(
        path="/tmp/a.png",
        label="add friend:before",
        capture_mode="window_visible",
        image_size=(468, 834),
        region=[20, 30, 10, 5],
    )
    assert_true(meta == {
        "path": "/tmp/a.png",
        "label": "add_friend_before",
        "capture_mode": "window_visible",
        "image_size": [468, 834],
        "region": [10, 5, 20, 30],
    }, f"screenshot metadata mismatch: {meta}")


def test_sidecar_add_friend_helpers_import() -> None:
    from apps.wechat_ai_customer_service.adapters.add_friend_contract import (
        normalize_add_friend_query as contract_normalize_add_friend_query,
    )
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar import (
        add_friend_optional_field_fill_enabled,
        args_for_daemon_request,
        classify_add_friend_after_confirm_surface,
        add_friend_surface_readiness,
        classify_add_friend_ocr_surface,
        normalize_add_friend_query,
        type_add_friend_phone_query_like_human,
        type_add_friend_search_query,
    )

    assert_true(
        normalize_add_friend_query(phone=" 138 0000 0003 ") == "13800000051",
        "phone query normalization failed",
    )
    assert_true(
        normalize_add_friend_query(phone="", wechat=" wxid_demo ")
        == contract_normalize_add_friend_query(phone="", wechat=" wxid_demo "),
        "sidecar query normalization must reuse contract behavior",
    )
    surface = classify_add_friend_ocr_surface([{"text": "添加朋友"}], (980, 860))
    assert_true(surface.get("state") == "add_contact_entry", f"unexpected surface: {surface}")
    invite_sent = classify_add_friend_after_confirm_surface([{"text": "等待验证"}], (468, 834), confirm_ok=True)
    assert_true(invite_sent.get("task_status") == "completed", f"unexpected final status: {invite_sent}")
    assert_true(invite_sent.get("result_code") == "invite_sent", f"unexpected final result: {invite_sent}")
    still_form = classify_add_friend_after_confirm_surface([{"text": "申请添加朋友"}, {"text": "确定"}], (468, 834), confirm_ok=True)
    assert_true(still_form.get("task_status") == "completed", f"unexpected still-form status: {still_form}")
    assert_true(still_form.get("result_code") == "invite_sent", f"still-form status should report invite_sent: {still_form}")
    restricted = classify_add_friend_after_confirm_surface([{"text": "操作频繁，请稍后再试"}], (468, 834), confirm_ok=True)
    assert_true(restricted.get("task_status") == "failed", f"restricted status should fail: {restricted}")
    assert_true(restricted.get("error_code") == "ACCOUNT_RESTRICTED", f"restricted error mismatch: {restricted}")
    failed_click = classify_add_friend_after_confirm_surface([], (468, 834), confirm_ok=False)
    assert_true(failed_click.get("error_code") == "INVITE_CONFIRM_CLICK_FAILED", f"confirm failure mismatch: {failed_click}")
    blank = add_friend_surface_readiness(
        {"detected": True},
        [],
        {"width": 980, "height": 860},
        stage="after_search",
    )
    assert_true(blank.get("ok") is False, f"blank surface should block add_friend: {blank}")
    non_wechat_ready = add_friend_surface_readiness(
        {"detected": False},
        [{"text": "127.0.0.1:8017", "left": 190, "top": 68, "right": 320, "bottom": 91, "center_x": 255, "center_y": 79}],
        {"width": 981, "height": 860},
        stage="calibration",
    )
    assert_true(non_wechat_ready.get("ok") is False, f"non-WeChat content should not calibrate as ready: {non_wechat_ready}")
    assert_true(non_wechat_ready.get("state") == "wechat_main_surface_not_ready", f"unexpected non-WeChat state: {non_wechat_ready}")
    from PIL import Image
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import window_layout

    readiness_image = Image.new("RGB", (981, 860), (120, 120, 120))
    readiness_pixels = readiness_image.load()
    for x in (118, 392):
        for y in range(860):
            readiness_pixels[x - 1, y] = (20, 20, 20)
            readiness_pixels[x + 1, y] = (230, 230, 230)
    for y in (103, 688, 722):
        for x in range(981):
            readiness_pixels[x, y - 1] = (20, 20, 20)
            readiness_pixels[x, y + 1] = (230, 230, 230)
    readiness_layout = window_layout.build_structural_layout_regions(readiness_image)
    assert_true(readiness_layout.get("ok"), f"production layout builder rejected readiness frame: {readiness_layout}")
    readiness_snapshot = window_layout.build_layout_snapshot(
        hwnd=1001,
        frame_id="add-friend-readiness",
        capture_mode=window_layout.CAPTURE_MODE_WINDOW_VISIBLE_SCREEN,
        image_size=readiness_image.size,
        capture_screen_origin=[0, 0],
        window_rect=[0, 0, 981, 860],
        client_rect=[0, 0, 981, 860],
        client_screen_origin=[0, 0],
        dpi_scale=1.0,
        regions=readiness_layout["regions"],
        anchors=readiness_layout["anchors"],
        confidence=readiness_layout["confidence"],
        conflicts=readiness_layout["conflicts"],
        executable=True,
    )
    wechat_ready = add_friend_surface_readiness(
        readiness_image,
        [{"text": "搜索", "left": 108, "top": 58, "right": 156, "bottom": 82, "center_x": 132, "center_y": 70, "confidence": 0.92}],
        {"width": 981, "height": 860},
        stage="calibration",
        layout_snapshot=readiness_snapshot,
    )
    assert_true(wechat_ready.get("ok") is True, f"search anchor should calibrate as ready: {wechat_ready}")
    pressed: list[int] = []
    import apps.wechat_ai_customer_service.adapters.wechat_win32_ocr_sidecar as sidecar

    original_pause = sidecar.add_friend_human_pause
    try:
        sidecar.add_friend_human_pause = lambda *_args, **_kwargs: 0.0
        typed = type_add_friend_phone_query_like_human(
            1001,
            "138 0000 0003",
            key_press_func=lambda key: pressed.append(int(key)),
            window_guard_func=lambda: {"ok": True},
        )
        assert_true(typed.get("ok") is True, f"digit query input should pass: {typed}")
        assert_true(typed.get("method") == "add_friend_digit_keys", f"unexpected input method: {typed}")
        assert_true(pressed == [ord(char) for char in "13800000051"], f"unexpected pressed keys: {pressed}")
    finally:
        sidecar.add_friend_human_pause = original_pause
    blocked = type_add_friend_search_query(1001, "wxid_demo")
    assert_true(blocked.get("ok") is False, f"non-numeric SendInput should be opt-in: {blocked}")
    assert_true(add_friend_optional_field_fill_enabled() is False, "optional text fill should be off by default")


def main() -> int:
    tests = [
        test_required_files_exist,
        test_requirements_cover_live_imports,
        test_entry_click_script_defaults_are_low_disturbance,
        test_entry_click_script_is_main_review_entry,
        test_entry_click_latest_check_script_contract,
        test_add_friend_readme_formal_contract,
        test_add_friend_artifact_layout_contract,
        test_add_friend_route_manifest_contract,
        test_entry_click_field_contract,
        test_add_friend_payload_builder_contract,
        test_add_friend_step_event_report_contract,
        test_entry_click_validation_failure_report_uses_native_events,
        test_add_friend_flow_events_contract,
        test_add_friend_flow_context_contract,
        test_add_friend_already_friend_terminal_event_contract,
        test_already_friend_residual_dialog_is_closed_once,
        test_already_friend_close_failure_does_not_hide_success_or_claim_closed,
        test_sidecar_uses_flow_context_for_entry_click,
        test_add_friend_flow_forwards_action_journal_on_every_query_path,
        test_sidecar_uses_add_friend_payload_builders,
        test_add_friend_preflight_blocks_unready_window,
        test_add_friend_formal_preclick_requires_foreground_and_main_surface,
        test_add_friend_calibration_mode_contract,
        test_entry_click_task_outcome_contract,
        test_add_friend_actions_contract,
        test_invite_form_locator_contract,
        test_invite_form_input_click_failure_blocks_keyboard_actions,
        test_invite_form_stable_first_field_preserves_snapshot_for_second_field,
        test_invite_form_field_verification_blocks_confirm_click,
        test_invite_form_failed_field_reads_actual_value_before_confirm,
        test_invite_form_reuses_stable_snapshot_between_greeting_and_remark,
        test_discovered_search_dialog_frame_is_forwarded_without_recapture,
        test_invite_confirm_uses_durable_action_journal_before_click,
        test_post_confirm_residual_dialog_uses_only_exact_top_title,
        test_post_confirm_residual_dialog_is_closed_once_when_title_ocr_misses,
        test_post_confirm_close_click_failure_is_not_reported_as_closed,
        test_post_confirm_visible_window_is_not_reported_closed_when_verify_ocr_misses,
        test_query_verify_invalid_dialog_handle_returns_structured_failure,
        test_search_clear_reacquires_current_frame_target_and_fails_closed,
        test_add_friend_search_targets_never_fall_back_to_unbounded_clicks,
        test_add_friend_primary_locator_contract,
        test_add_friend_live_window_paths_pass_screenshot_to_plus_locator,
        test_add_friend_ocr_contract,
        test_add_friend_pacing_tier_contract,
        test_add_friend_result_mapping_contract,
        test_add_friend_screenshot_artifact_contract,
        test_sidecar_add_friend_helpers_import,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"All {len(tests)} add_friend package smoke checks passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
