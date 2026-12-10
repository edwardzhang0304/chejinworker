from __future__ import annotations

from contextlib import ExitStack
import argparse
import os
import json
from pathlib import Path
import sys

from .preflight import format_json, format_text, has_blocking_failures, run_preflight, write_report
from .single_instance import (
    SingleInstanceAlreadyRunning,
    acquire_single_instance,
    notify_already_running,
)


def emit_cli_output(value: str) -> None:
    """Windowed PyInstaller builds may intentionally have no stdout stream."""

    stream = getattr(sys, "stdout", None)
    if stream is None:
        return
    stream.write(str(value) + "\n")
    stream.flush()


def bootstrap_qt_plugins() -> None:
    if os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH"):
        return
    try:
        import PySide6

        plugins = Path(PySide6.__file__).resolve().parent / "plugins"
        platforms = plugins / "platforms"
        if (platforms / "qwindows.dll").exists():
            os.environ.setdefault("QT_PLUGIN_PATH", str(plugins))
            os.environ.setdefault("QT_QPA_PLATFORM_PLUGIN_PATH", str(platforms))
            os.environ.setdefault("QT_QPA_PLATFORM", "windows")
    except Exception:
        return


def run_bundled_omniauto_sidecar(argv: list[str]) -> int:
    """Dispatch the packaged sidecar inside the same frozen executable."""
    frozen_root = getattr(sys, "_MEIPASS", None)
    if not frozen_root:
        raise RuntimeError("bundled_omniauto_sidecar_requires_frozen_runtime")
    omniauto_root = Path(frozen_root) / "omniauto-rpa"
    if str(omniauto_root) not in sys.path:
        sys.path.insert(0, str(omniauto_root))
    from apps.wechat_ai_customer_service.adapters import (
        wechat_win32_ocr_sidecar,
    )

    if "--daemon" in argv:
        return int(wechat_win32_ocr_sidecar.run_daemon_loop())
    try:
        payload = wechat_win32_ocr_sidecar.run_sidecar_cli(argv)
    except Exception as exc:
        payload = wechat_win32_ocr_sidecar.exception_payload_for_sidecar(
            exc,
            state="win32_ocr_failed",
        )
    emit_cli_output(json.dumps(payload, ensure_ascii=True))
    return 0 if bool(payload.get("ok")) else 1


def run_bundled_vision_provider_worker() -> int:
    """Run the killable, stdin/stdout-only Vision provider child."""

    from .vision_provider_worker import main as provider_main

    return int(provider_main())


def run_bundled_omniauto_ocr_worker() -> int:
    """Run OmniAuto OCR outside the Qt GUI process."""

    from .omniauto_ocr_worker import main as ocr_main

    return int(ocr_main())


def run_bundled_omniauto_ocr_probe() -> int:
    from .omniauto_ocr_client import probe_omniauto_ocr_subprocess

    result = probe_omniauto_ocr_subprocess()
    diagnostic_path = os.environ.get("CHEJIN_PACKAGING_DIAGNOSTIC_PATH")
    if diagnostic_path:
        try:
            with Path(diagnostic_path).open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "pid": os.getpid(),
                            "argv": list(sys.argv),
                            "ocr_probe_result": result,
                        },
                        ensure_ascii=True,
                    )
                    + "\n"
                )
        except Exception:
            pass
    emit_cli_output(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") is True else 1


def _bundled_omniauto_root() -> Path:
    frozen_root = getattr(sys, "_MEIPASS", None)
    if not frozen_root:
        raise RuntimeError("bundled_omniauto_worker_requires_frozen_runtime")
    omniauto_root = Path(frozen_root) / "omniauto-rpa"
    if str(omniauto_root) not in sys.path:
        sys.path.insert(0, str(omniauto_root))
    return omniauto_root


def run_bundled_omniauto_vision_wechat_worker(argv: list[str]) -> int:
    """Run the Vision-owned WeChat desktop worker in the frozen executable."""

    _bundled_omniauto_root()
    from apps.wechat_ai_customer_service.optional_plugins.vision.integrations import (
        wechat_worker,
    )

    return int(wechat_worker.main(argv))


def _main(resources: ExitStack) -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--performance-sampler":
        from .performance_sampler import main as sampler_main
        return sampler_main(sys.argv[2:])
    if len(sys.argv) >= 2 and sys.argv[1] == "--omniauto-sidecar":
        return run_bundled_omniauto_sidecar(sys.argv[2:])
    if len(sys.argv) >= 2 and sys.argv[1] == "--vision-provider-worker":
        return run_bundled_vision_provider_worker()
    if len(sys.argv) >= 2 and sys.argv[1] == "--omniauto-ocr-worker":
        return run_bundled_omniauto_ocr_worker()
    if len(sys.argv) >= 2 and sys.argv[1] == "--omniauto-ocr-probe":
        return run_bundled_omniauto_ocr_probe()
    if len(sys.argv) >= 2 and sys.argv[1] == "--omniauto-vision-wechat-worker":
        return run_bundled_omniauto_vision_wechat_worker(sys.argv[2:])

    parser = argparse.ArgumentParser(prog="chejin-worker-client")
    parser.add_argument("--preflight", action="store_true", help="运行客户端环境预检后退出。")
    parser.add_argument("--preflight-format", choices=["text", "json"], default="text", help="预检输出格式。")
    parser.add_argument("--skip-backend", action="store_true", help="预检时跳过后端 readyz 检查。")
    parser.add_argument("--skip-wechat", action="store_true", help="预检时跳过微信桌面客户端探测。")
    parser.add_argument("--write-report", type=Path, default=None, help="把预检 JSON 报告写入指定路径。")
    parser.add_argument("--wechat-diagnostics", action="store_true", help="采集微信窗口诊断信息后退出。")
    parser.add_argument("--post-update-plan", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--post-rollback-plan", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--post-update-token", default=None, help=argparse.SUPPRESS)
    hook_commands = parser.add_mutually_exclusive_group()
    hook_commands.add_argument("--hook-configure", type=Path, help="导入本机 Hook 部署配置，不绑定客户或开始接单。")
    hook_commands.add_argument("--hook-prepare-profile", type=Path, help="新安装申请 RDV 并保存部署配置。")
    hook_commands.add_argument("--hook-profile-launch-info", type=Path, help="从部署文件生成统一启动参数。")
    hook_commands.add_argument("--hook-restore-profile", type=Path, help="恢复同一工作微信原有的安装配置。")
    hook_commands.add_argument("--hook-reprepare-profile", type=Path, help="后台解绑后准备新微信，保留业务记录。")
    hook_commands.add_argument("--hook-finish-reprepare", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--hook-profile-output", type=Path, default=None)
    hook_commands.add_argument("--hook-launch-info", action="store_true", help="读取统一工作微信启动配置。")
    hook_commands.add_argument("--hook-component-update", type=Path, help="保留原数据更新已核准的 Hook 组件。")
    hook_commands.add_argument("--hook-component-rollback", action="store_true", help="恢复本次组件更新的原 DLL 和配置。")
    parser.add_argument("--confirm-auto-text-disabled", action="store_true", help="确认微信自动语音转文字已关闭。")
    parser.add_argument("--python-memory-profile-seconds", type=int, choices=[30, 60, 120], default=0,
                        help="仅本次启动限时采集 Python 分配位置，不采集对象内容，默认关闭。")
    args = parser.parse_args()
    if (args.hook_component_update or args.hook_component_rollback) and (
            args.preflight or args.wechat_diagnostics or args.post_update_plan or args.post_rollback_plan or args.post_update_token):
        parser.error('Hook component maintenance requires the standalone guarded entry')

    if not args.preflight and not args.wechat_diagnostics and args.post_update_plan is None:
        try:
            instance_guard = acquire_single_instance()
        except SingleInstanceAlreadyRunning:
            notify_already_running()
            return 2
        resources.callback(instance_guard.release)
        if args.post_update_plan is None:
            from .config import CONFIG
            from .update_data_access import acquire_data_access
            try:
                access = acquire_data_access(CONFIG.app_dir)
            except RuntimeError as exc:
                from .client_update import update_root
                from .update_diagnostics import record_update_startup_failure

                record_update_startup_failure(
                    update_root() / "startup.json", phase="data_access_gate", exc=exc, exit_code=3,
                )
                return 3
            if access is not None:
                resources.callback(access.close)

    if args.post_update_plan is not None:
        from .update_diagnostics import record_update_startup_failure

        if not args.post_update_token:
            record_update_startup_failure(
                args.post_update_plan, phase="post_update_verification",
                exc=RuntimeError("UPDATE_STARTUP_TOKEN_MISSING"), exit_code=3,
            )
            return 3
        try:
            from .post_update_health import verify_post_update_startup
            from .update_startup_context import set_update_startup_context

            plan = verify_post_update_startup(
                args.post_update_plan.resolve(strict=True),
                str(args.post_update_token),
            )
            set_update_startup_context(
                {"mode": "updated", "plan": plan, "token": str(args.post_update_token)}
            )
        except Exception as exc:
            record_update_startup_failure(
                args.post_update_plan, phase="post_update_verification", exc=exc, exit_code=3,
            )
            return 3
    elif args.post_rollback_plan is not None:
        from .update_startup_context import set_update_startup_context

        set_update_startup_context(
            {
                "mode": "rolled_back",
                "plan_path": str(args.post_rollback_plan.resolve(strict=False)),
            }
        )

    if args.wechat_diagnostics:
        from .rpa_bridge import RpaBridge

        emit_cli_output(
            json.dumps(RpaBridge().diagnose_wechat(), ensure_ascii=False, indent=2)
        )
        return 0

    if args.preflight:
        checks = run_preflight(check_backend=not args.skip_backend, check_wechat=not args.skip_wechat)
        if args.write_report is not None:
            write_report(checks, args.write_report)
        emit_cli_output(
            format_json(checks)
            if args.preflight_format == "json"
            else format_text(checks)
        )
        return 1 if has_blocking_failures(checks) else 0

    if args.hook_configure or args.hook_launch_info or args.hook_component_update or args.hook_component_rollback or args.hook_prepare_profile or args.hook_profile_launch_info or args.hook_reprepare_profile or args.hook_restore_profile or args.hook_finish_reprepare:
        if args.hook_component_update or args.hook_component_rollback:
            from .hook_component_update import run_cli
            return run_cli(args)
        elif args.hook_reprepare_profile or args.hook_restore_profile or args.hook_finish_reprepare:
            from .hook_rdv_reprepare import run_cli
        elif args.hook_prepare_profile or args.hook_profile_launch_info:
            from .hook_rdv_setup import run_cli
        else:
            from .hook_installation import run_cli
        try:
            return run_cli(args)
        except (ValueError, OSError, RuntimeError) as exc:
            code = str(exc) if str(exc).startswith("HOOK_") and " " not in str(exc) else "HOOK_INSTALL_FAILED"
            if args.write_report is not None:
                args.write_report.write_text(json.dumps({"error_code": code}), encoding="utf-8")
            emit_cli_output(code)
            return 4

    from .release_transport import packaged_transport
    if packaged_transport() == 'hook':
        from .hook_installation import launch_information
        from .config import CONFIG
        from .startup_storage import read_for_startup
        try:
            launch = read_for_startup(launch_information)
            if CONFIG.api_base_url != launch['api_base_url']:
                raise ValueError('HOOK_INSTALL_BACKEND_INVALID')
        except (ValueError, OSError):
            # A fresh Hook EXE must never open OCR enrolment against a default backend.
            emit_cli_output('HOOK_INSTALL_REQUIRED: run start-hook.ps1 with the deployment profile first')
            if sys.platform == 'win32':
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, '请先使用配套 start-hook.ps1 导入本机部署配置。', '车金 Hook 安装未完成', 0x10)
            return 4

    bootstrap_qt_plugins()
    from .runtime_supervision import (
        install_runtime_supervision,
        mark_runtime_clean_exit,
    )

    install_runtime_supervision()
    from .performance_evidence import install as install_performance
    from .config import CONFIG
    performance = install_performance(CONFIG.app_dir) if packaged_transport() == 'hook' else None
    from .memory_capture import install as install_memory_capture
    memory_profile = install_memory_capture(CONFIG.app_dir, performance, args.python_memory_profile_seconds) if packaged_transport() == 'hook' else None
    try:
        if os.environ.get("CHEJIN_WORKER_UI_MODE") == "pyside":
            from .ui import run_app
        else:
            from .web_ui import run_app

        exit_code = run_app()
        mark_runtime_clean_exit(exit_code)
        if performance:performance.close(clean=exit_code == 0)
        return exit_code
    finally:
        if memory_profile:memory_profile.close()
        if performance and not performance.stop.is_set():performance.close(clean=False)
        from .update_data_access import clear_update_writer
        clear_update_writer()


def main() -> int:
    from .update_data_access import clear_update_writer
    with ExitStack() as resources:
        resources.callback(clear_update_writer)
        from .startup_storage import StartupCancelled
        try:
            return _main(resources)
        except StartupCancelled:
            return 2


if __name__ == "__main__":
    raise SystemExit(main())
