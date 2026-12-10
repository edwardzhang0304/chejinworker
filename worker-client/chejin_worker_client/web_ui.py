from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from PySide6.QtCore import QEvent, QPoint, QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QBitmap, QColor, QGuiApplication, QPainter
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtWidgets import QFileDialog, QMainWindow

from . import __version__, runtime_startup, startup_check_state
from .api import WorkerApiClient
from .config import CONFIG
from .failure_evidence import exception_details, record_capture_failure, record_ui_failure
from .incident_evidence import export_diagnostic_bundle, incident_directory, latest_incident
from .models import Binding, RpaResult, RpaStep, Task, WorkerProfile, task_type_title
from .startup_storage import read_for_startup
from .qt_application import GuardedQApplication
from .rpa_bridge import RpaBridge
from .runtime_process_timeline import RuntimeProcessTimeline
from .startup_window_position import WORKER_WINDOW_SIZE, position_to_right_of_wechat, worker_size_for_available_area
from .storage import (
    append_log,
    clear_binding,
    is_accept_schedule_active,
    load_accept_schedule,
    load_binding,
    load_runtime_control,
    new_client_instance_id,
    read_logs,
    save_accept_schedule,
    save_binding,
)
from .task_runner import TaskRunner
from .update_coordinator import UpdateCoordinator
from .update_controls_preview import UpdateControlsPreview
from .update_startup_context import take_update_startup_context
from .ui_lock import lock_summary
from .ui_state_mapping import runtime_process_screen, runtime_step_title

WINDOW_WIDTH, WINDOW_HEIGHT = WORKER_WINDOW_SIZE
CLIENT_VERSION = f"V{__version__}"
TITLEBAR_HEIGHT = 28
WINDOW_CONTROL_WIDTH = 90
WINDOW_RADIUS = 10
TIMELINE_IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


def _format_time(value: str | None, *, backend_utc: bool = False) -> str:
    if not value:
        return "暂无"
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if backend_utc:
            if parsed.tzinfo is None:parsed=parsed.replace(tzinfo=timezone.utc)
            from chejin_worker_client.shared_rules import hook_time_rules
            return parsed.astimezone(hook_time_rules.BEIJING_TIMEZONE).strftime("%H:%M:%S")
        return parsed.astimezone().strftime("%H:%M:%S")
    except ValueError:
        return value[-8:] if len(value) >= 8 else value


def _timeline_image_url(value: str | None) -> str:
    """Return a local URL only for a real image inside Worker artifact storage."""

    if not value:
        return ""
    try:
        image_path = Path(value).expanduser().resolve(strict=True)
        artifact_root = (CONFIG.app_dir / "artifacts").resolve(strict=False)
        image_path.relative_to(artifact_root)
    except (OSError, RuntimeError, ValueError):
        return ""
    if not image_path.is_file() or image_path.suffix.lower() not in TIMELINE_IMAGE_SUFFIXES:
        return ""
    return QUrl.fromLocalFile(str(image_path)).toString()


def _timeline_screenshot(
    evidence_path: str | None,
    *,
    incident_id: str | None = None,
    sidecar_run_id: str | None = None,
) -> dict[str, str] | None:
    image_url = _timeline_image_url(evidence_path)
    if not image_url:
        return None
    return {
        "imageUrl": image_url,
        "caption": "真实执行截图",
        "evidencePath": str(evidence_path or ""),
        "incidentId": str(incident_id or ""),
        "sidecarRunId": str(sidecar_run_id or ""),
    }


def _task_model(task: Task | None) -> dict[str, str]:
    if not task:
        return {
            "id": "-",
            "title": "暂无任务",
            "statusText": "暂无任务",
            "customerName": "暂无客户",
            "phone": "-",
            "sellerName": "-",
            "noteCode": "-",
            "metaText": "当前没有正在执行的 Worker 任务。",
        }
    note_code = task.remark_code or "-"
    if task.task_type == "chat_reply":
        meta_text = f"{task.customer_name or '当前客户'} · AI 回复发送"
    else:
        meta_text = f"{task.customer_name or '未知客户'} · {task.phone or task.wechat or '-'} · {task.sales_name or '-'} · 备注短码：{note_code}"
    return {
        "id": task.id or "-",
        "title": task_type_title(task.task_type),
        "statusText": "接单中",
        "customerName": task.customer_name or "未知客户",
        "phone": task.phone or task.wechat or "-",
        "sellerName": task.sales_name or "-",
        "noteCode": note_code,
        "metaText": meta_text,
    }


def _log_rows() -> list[dict[str, str]]:
    def metadata_value(value: Any, key: str) -> str:
        if isinstance(value, dict):
            if value.get(key):
                return str(value[key])
            for child in value.values():
                found = metadata_value(child, key)
                if found:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = metadata_value(child, key)
                if found:
                    return found
        return ""

    rows: list[dict[str, str]] = []
    for row in read_logs(limit=200):
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        rows.append(
            {
                "time": _format_time(str(row.get("created_at") or "")),
                "level": str(row.get("level") or "-"),
                "task": str(row.get("task_id") or "-"),
                "content": str(row.get("message") or row.get("event") or ""),
                "event": str(row.get("event") or "-"),
                "errorCode": str(row.get("error_code") or "-"),
                "incidentId": metadata_value(metadata, "incident_id") or "-",
                "sidecarRunId": metadata_value(metadata, "sidecar_run_id") or "-",
                "evidencePath": metadata_value(metadata, "evidence_path") or "-",
            }
        )
    return rows


class WorkerWebBridge(QObject):
    stateChanged = Signal(str)

    def __init__(self, window: "WorkerWebWindow") -> None:
        super().__init__()
        self.window = window

    @Slot(result=str)
    def initialState(self) -> str:
        return self.window.state_json()

    @Slot(str)
    def reportUiFailure(self, payload: str) -> None:
        record_ui_failure(self.window, payload)

    @Slot(str)
    def changeScreen(self, screen: str) -> None:
        self.window.change_screen(screen)

    @Slot()
    def goBack(self) -> None:
        self.window.go_back()

    @Slot(str, str)
    def bindWorker(self, worker_id: str, worker_token: str) -> None:
        self.window.bind_worker(worker_id, worker_token)

    @Slot()
    def startAccepting(self) -> None:
        self.window.set_accepting(True)

    @Slot()
    def pauseAccepting(self) -> None:
        self.window.set_accepting(False)

    @Slot()
    def checkForUpdates(self) -> None:
        self.window.check_for_updates()

    @Slot()
    def syncComputerTime(self) -> None:
        self.window.sync_computer_time()

    @Slot(bool, str, str)
    def updateAcceptSchedule(self, enabled: bool, start: str, end: str) -> None:
        self.window.update_accept_schedule(enabled, start, end)

    @Slot()
    def triggerWechatScan(self) -> None:
        self.window.trigger_wechat_scan()

    @Slot(result=str)
    def exportLatestIncident(self) -> str:
        return self.window.export_latest_incident()

    @Slot(str, result=str)
    def exportIncident(self, incident_id: str) -> str:
        return self.window.export_incident(incident_id)

    @Slot(result=str)
    def openIncidentDirectory(self) -> str:
        return self.window.open_incident_directory()

    @Slot(int, int)
    def startWindowDrag(self, screen_x: int, screen_y: int) -> None:
        self.window.start_window_drag(screen_x, screen_y)

    @Slot(int, int)
    def moveWindowDrag(self, screen_x: int, screen_y: int) -> None:
        self.window.move_window_drag(screen_x, screen_y)

    @Slot()
    def endWindowDrag(self) -> None:
        self.window.end_window_drag()

    @Slot()
    def minimizeWindow(self) -> None:
        self.window.showMinimized()

    @Slot()
    def closeWindow(self) -> None:
        self.window.close()

    def emit_state(self) -> None:
        self.stateChanged.emit(self.window.state_json())


class WorkerWebWindow(QMainWindow):
    profile_signal = Signal(object)
    status_signal = Signal(str)
    task_signal = Signal(object)
    step_signal = Signal(object)
    result_signal = Signal(object)
    error_signal = Signal(str)
    storage_warning_signal = Signal(str)
    runtime_process_signal = Signal(object)
    fault_recovery_signal = Signal(object)
    update_state_signal = Signal(object)
    update_exit_signal = Signal()
    clock_sync_signal = Signal()

    def __init__(self, *, auto_start_runtime: bool = True) -> None:
        super().__init__()
        self.setWindowTitle("车金 Worker 客户端")
        self.setWindowFlags(Qt.WindowType.FramelessWindowHint | Qt.WindowType.Window)
        # Keep a solid native backing when Chromium has no frame to composite.
        # Rounded corners remain a window mask, not a transparent whole window.
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.setAutoFillBackground(True)
        palette = self.palette()
        palette.setColor(self.backgroundRole(), QColor(255, 255, 255))
        self.setPalette(palette)
        self._layout_screen = None
        self._screen_signal_connected = False
        self.setFixedSize(WINDOW_WIDTH, WINDOW_HEIGHT)
        self._fit_to_screen(QGuiApplication.primaryScreen())

        self.api = WorkerApiClient()
        self.rpa_bridge = RpaBridge()
        self.binding = read_for_startup(load_binding)
        self.profile: WorkerProfile | None = None
        self.accept_schedule = load_accept_schedule()
        from .hook_progress import HookProgressTimeline
        self.hook_progress_timeline = HookProgressTimeline()
        self.current_task: Task | None = None
        self.last_task: Task | None = None
        self.last_result: RpaResult | None = None
        self.connection_status = "connecting"
        self.active_page = "workbench"
        self.bind_error = ""
        self.notice = ""
        self.state_revision = 0
        self.step_history: list[dict[str, Any]] = []
        self.runtime_process_timeline = RuntimeProcessTimeline()
        self._drag_origin: QPoint | None = None
        self._startup_position_attempted = False
        self.update_state: dict[str, Any] = {}
        self._runtime_services_started = False

        from .hook_factory import create_hook_services
        self.runner = TaskRunner(
            self.api,
            self.rpa_bridge,
            hook_services=create_hook_services(self.api),
            on_profile=lambda value: self.profile_signal.emit(value),
            on_status=lambda value: self.status_signal.emit(value),
            on_task=lambda value: self.task_signal.emit(value),
            on_step=lambda value: self.step_signal.emit(value),
            on_result=lambda value: self.result_signal.emit(value),
            on_error=lambda value: self.error_signal.emit(value),
            can_pull_tasks=self.is_accept_schedule_active,
            on_runtime_process=lambda value: self.runtime_process_signal.emit(
                value
            ),
            on_fault_recovery=lambda value: self.fault_recovery_signal.emit(value),
        )
        self.update_coordinator = UpdateCoordinator(
            self.api,
            self.runner,
            binding_provider=lambda: self.binding,
            on_state=lambda value: self.update_state_signal.emit(value),
            request_normal_exit=lambda: self.update_exit_signal.emit(),
        )
        self.update_state = self.update_coordinator.state()
        from .clock_sync import ClockSync
        self.clock_sync = ClockSync(self.runner, CONFIG.app_dir,
                                    on_change=self.clock_sync_signal.emit)

        self.bridge = WorkerWebBridge(self)
        self.channel = QWebChannel(self)
        self.channel.registerObject("chejinBridge", self.bridge)

        self.view = QWebEngineView(self)
        from .performance_evidence import attach_renderer
        attach_renderer(self.view.page())
        from .window_render_evidence import WindowRenderEvidence
        self._render_evidence = WindowRenderEvidence(CONFIG.app_dir)
        QGuiApplication.instance().aboutToQuit.connect(self._render_evidence.close)
        self.installEventFilter(self)
        self.view.loadStarted.connect(lambda: self._record_render_event('load_started', 'view'))
        self.view.loadFinished.connect(lambda ok: self._record_render_event('load_finished', 'view', ok=ok))
        self.view.renderProcessTerminated.connect(lambda status, code: self._record_render_event(
            'renderer_terminated', 'view', exit_code=code, termination_status=status.value))
        self.view.renderProcessTerminated.connect(
            lambda status, code: record_ui_failure(self, json.dumps({
                "kind": "renderer_terminated", "exit_code": code,
            }))
        )
        self.view.loadFinished.connect(
            lambda ok: None if ok else record_ui_failure(self, '{"kind":"page_load_failed"}')
        )
        self.view.page().setWebChannel(self.channel)
        self.view.page().setBackgroundColor(QColor(255, 255, 255))
        self.view.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.view.installEventFilter(self)
        self.setCentralWidget(self.view)

        self._wire_signals()
        self._load_web_assets()
        if auto_start_runtime:
            self.start_runtime_services()

    def start_runtime_services(self) -> None:
        if not self._runtime_services_started and not self.clock_sync.runtime_ready(self.binding):
            if not getattr(self, '_clock_recovery_scheduled', False):
                self._clock_recovery_scheduled = True
                QTimer.singleShot(500, self._retry_clock_startup)
            return
        runtime_startup.start_runtime_services(self)

    def _retry_clock_startup(self) -> None:
        self._clock_recovery_scheduled = False
        self.start_runtime_services()

    def post_update_runtime_health_snapshot(self) -> dict[str, Any]:
        return runtime_startup.post_update_runtime_health_snapshot(self)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        handle = self.windowHandle()
        if handle is not None:
            if not self._screen_signal_connected:
                handle.screenChanged.connect(self._fit_to_screen)
                self._screen_signal_connected = True
            self._fit_to_screen(handle.screen())

    def _fit_to_screen(self, screen: Any) -> None:
        if screen is None:
            return
        if self._layout_screen is not screen:
            if self._layout_screen is not None:
                self._layout_screen.availableGeometryChanged.disconnect(self._available_area_changed)
            self._layout_screen = screen
            screen.availableGeometryChanged.connect(self._available_area_changed)
        available = screen.availableGeometry()
        services = getattr(getattr(self, 'runner', None), 'hook_services', None)
        size = worker_size_for_available_area(available.width(), available.height(), paired=services is not None)
        monitor = getattr(self, '_startup_native_monitor', None)
        if services is not None and monitor and screen.name() == monitor['name']:
            from .startup_window_position import window_pair_plan
            area = monitor['work_area']
            pair = window_pair_plan(area[2]-area[0], area[3]-area[1], monitor['dpi_scale'])
            size = tuple(min(round(value / screen.devicePixelRatio()), limit)
                         for value, limit in zip(pair['worker'], (available.width(), available.height())))
        if size != (self.width(), self.height()):
            self.setFixedSize(*size)
        x = min(max(self.x(), available.x()), available.x() + available.width() - self.width())
        y = min(max(self.y(), available.y()), available.y() + available.height() - self.height())
        if (x, y) != (self.x(), self.y()):
            self.move(x, y)
        self._record_render_event('screen', 'window')

    def _available_area_changed(self, _geometry: Any) -> None:
        self._fit_to_screen(self._layout_screen)

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._apply_rounded_mask()

    def _apply_rounded_mask(self) -> None:
        mask = QBitmap(self.size())
        mask.fill(Qt.GlobalColor.color0)
        painter = QPainter(mask)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setBrush(Qt.GlobalColor.color1)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawRoundedRect(self.rect(), WINDOW_RADIUS, WINDOW_RADIUS)
        painter.end()
        self.setMask(mask)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        kinds = {QEvent.Type.Show:'show', QEvent.Type.Hide:'hide', QEvent.Type.Move:'move',
                 QEvent.Type.Resize:'resize', QEvent.Type.WindowStateChange:'window_state'}
        if watched is self or watched is self.view:
            kind = kinds.get(event.type())
            if kind:self._record_render_event(kind, 'window' if watched is self else 'view')
        if watched is not self.view:
            return super().eventFilter(watched, event)
        if event.type() == QEvent.Type.MouseButtonPress and event.button() == Qt.MouseButton.LeftButton:
            pos = event.position().toPoint()
            if pos.y() <= TITLEBAR_HEIGHT:
                if pos.x() >= self.width() - WINDOW_CONTROL_WIDTH:
                    return self._handle_window_control_click(pos.x())
                self._drag_origin = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
                return True
        if event.type() == QEvent.Type.MouseMove and self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_origin)
            return True
        if event.type() in {QEvent.Type.MouseButtonRelease, QEvent.Type.Leave}:
            self._drag_origin = None
        return super().eventFilter(watched, event)

    def _record_render_event(self, event, surface, **values):
        recorder = getattr(self, '_render_evidence', None)
        if recorder is None:return
        recorder.record(event, surface, x=self.x(), y=self.y(), width=self.width(), height=self.height(),
                        visible=self.isVisible(), view_visible=self.view.isVisible(),
                        window_state=self.windowState().value, dpr=self.devicePixelRatioF(), **values)

    def _handle_window_control_click(self, x: int) -> bool:
        control_index = max(0, min(2, (x - (self.width() - WINDOW_CONTROL_WIDTH)) // 30))
        if control_index == 0:
            self.showMinimized()
        elif control_index == 2:
            self.close()
        return True

    def start_window_drag(self, screen_x: int, screen_y: int) -> None:
        self._drag_origin = QPoint(screen_x, screen_y) - self.frameGeometry().topLeft()

    def move_window_drag(self, screen_x: int, screen_y: int) -> None:
        if self._drag_origin is None:
            return
        self.move(QPoint(screen_x, screen_y) - self._drag_origin)

    def end_window_drag(self) -> None:
        self._drag_origin = None

    def _position_next_to_wechat_once(self) -> None:
        if self._startup_position_attempted:
            return
        services = getattr(self.runner, 'hook_services', None)
        if services is not None:
            probe_payload = services.startup_window_position_payload()
        else:
            probe_payload = self.rpa_bridge.last_probe_payload
        if not probe_payload:
            return
        geometry = probe_payload.get("geometry")
        if not isinstance(geometry, dict):
            return
        try:
            center = QPoint(
                (int(geometry["left"]) + int(geometry["right"])) // 2,
                (int(geometry["top"]) + int(geometry["bottom"])) // 2,
            )
            monitor = probe_payload.get('monitor')
            if services is not None and monitor:
                screen = next((s for s in QGuiApplication.screens() if s.name() == monitor['name']), None)
                if screen is None:
                    return  # No trustworthy native-to-Qt display mapping yet.
            else:
                screen = QGuiApplication.screenAt(center) or QGuiApplication.primaryScreen()
            available = screen.availableGeometry() if screen is not None else None
            device_pixel_ratio = (
                float(screen.devicePixelRatio())
                if screen is not None
                else 1.0
            )
            screen_bounds = (
                (
                    int(available.x()),
                    int(available.y()),
                    int(available.x() + available.width()),
                    int(available.y() + available.height()),
                )
                if available is not None
                else None
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            screen_bounds = None
        if screen_bounds is None:
            return
        if services is not None and monitor:
            self._startup_native_monitor = monitor
        self._fit_to_screen(screen)
        position = position_to_right_of_wechat(
            probe_payload,
            window_size=(self.width(), self.height()),
            screen_bounds=screen_bounds,
            native_device_pixel_ratio=device_pixel_ratio,
            native_monitor_origin=tuple(monitor['bounds'][:2]) if monitor else None,
            logical_monitor_origin=(screen.geometry().x(), screen.geometry().y()) if monitor else None,
        )
        if position is None:
            return
        if services is not None:
            from .hook_progress import emit_progress
            emit_progress(self.runner,'startup','worker_window')
        self.move(*position)
        self._startup_position_attempted = True
        if services is not None:
            emit_progress(self.runner,'startup','worker_window','done')

    def _wire_signals(self) -> None:
        self.profile_signal.connect(self.on_profile)
        self.status_signal.connect(self.on_status)
        self.task_signal.connect(self.on_task)
        self.step_signal.connect(self.on_step)
        self.result_signal.connect(self.on_result)
        self.error_signal.connect(self.on_error)
        self.storage_warning_signal.connect(lambda message: runtime_startup.show_storage_warning(self, message))
        self.runtime_process_signal.connect(self.on_runtime_process)
        self.fault_recovery_signal.connect(lambda _state: self._publish())
        self.update_state_signal.connect(self.on_update_state)
        self.update_exit_signal.connect(self._quit_for_update)
        self.clock_sync_signal.connect(self._publish)
        self._update_preview = UpdateControlsPreview(self.update_coordinator.check_admission, self)
        self._update_preview.changed.connect(self._publish)

    def _settings_update_model(self) -> dict[str, Any]:
        preview = getattr(self, '_update_preview', None)
        return self.update_coordinator.controls_state(
            self.update_state, preview.admission if preview is not None else None)

    def _sync_update_preview(self) -> None:
        preview = getattr(self, '_update_preview', None)
        if preview is None:
            return
        preview.set_context(
            self.active_page == 'settings' and not getattr(self, '_shutdown_in_progress', False),
            self.update_state, clock_busy=self.clock_sync.snapshot()['busy'])

    def _load_web_assets(self) -> None:
        index_file = Path(__file__).resolve().parent / "web_assets" / "index.html"
        self.view.load(QUrl.fromLocalFile(str(index_file)))

    def state_json(self) -> str:
        try:
            payload = json.dumps(self._state(), ensure_ascii=False)
        except Exception as exc:
            signature = f"{type(exc).__name__}:{exc}"
            if signature != getattr(
                self,
                "_last_state_projection_error",
                "",
            ):
                self._last_state_projection_error = signature
                try:
                    append_log(
                        "WARN",
                        "ui_state_projection_failed",
                        "Worker 界面状态投影失败；业务线程继续运行并保留上一份可用界面状态。",
                        error_code="UI_STATE_PROJECTION_FAILED",
                        metadata={
                            **exception_details(exc),
                            "current_step": self.runner.current_step or "",
                        },
                    )
                except Exception as capture_exc:
                    record_capture_failure("ui_state_projection_failed", capture_exc,
                                           error_code="UI_STATE_PROJECTION_FAILED")
            cached = str(
                getattr(self, "_last_successful_state_json", "") or ""
            )
            if cached:
                return cached
            return json.dumps(
                {
                    "screen": "bind" if not self.binding else "offline-empty",
                    "model": {
                        "workerId": self.binding.worker_id if self.binding else "",
                        "version": CLIENT_VERSION,
                        "schedule": dict(self.accept_schedule),
                        "status": {
                            "receiveState": "暂停接单",
                            "connectionState": "状态刷新暂不可用",
                            "currentStep": self.runner.current_step or "",
                        },
                        "listener": {},
                        "localLock": {
                            "locked": True,
                            "state": "unknown",
                            "error_code": "UI_STATE_PROJECTION_FAILED",
                        },
                        "task": None,
                        "runningSteps": [],
                        "completedSteps": [],
                        "failedSteps": [],
                        "scanRunningSteps": [],
                        "scanCompletedSteps": [],
                        "targetReadRunningSteps": [],
                        "targetReadCompletedSteps": [],
                        "replyRunningSteps": [],
                        "replyCompletedSteps": [],
                        "replyFailedSteps": [],
                        "customerProcessSteps": [],
                        "logs": [],
                        "latestIncident": {},
                        "update": {**self.update_state, "check_allowed": False,
                                   "status_text": "状态刷新暂不可用，无法确认更新条件"},
                    },
                    "bindError": self.bind_error,
                },
                ensure_ascii=False,
            )
        self._last_successful_state_json = payload
        self._last_state_projection_error = ""
        return payload

    def _state(self) -> dict[str, Any]:
        return {
            "revision": self.state_revision,
            "screen": self._screen(),
            "model": self._model(),
            "bindError": self.bind_error,
            "notice": self.notice,
        }

    def _startup_check_state(self) -> dict[str, Any]:
        # Projection only: GUI must not call a DLL, take a screenshot or wait on HTTP.
        services = getattr(self.runner, 'hook_services', None)
        if getattr(services, 'terminal_failure', None):
            return services.startup_check_state()
        sync = getattr(self, 'clock_sync', None)
        if sync is not None:
            state = sync.snapshot()
            if state['busy'] or state['state'] in {'stop_failed', 'restart_failed', 'evidence_failed'}:
                return {'state': 'checking', 'title': state['message'], 'message': '',
                        'canStart': False, 'canRecheck': False}
        if self.connection_status in {'offline', 'connecting'}:
            if self.connection_status == 'offline':
                return startup_check_state.failed('HOOK_BACKEND_NETWORK_FAILED')
        services = getattr(self.runner, 'hook_services', None)
        if services is not None:
            return services.startup_check_state()
        if self.profile is None:
            return startup_check_state.checking()
        if self.profile.rpa_component_status != 'ready':
            return startup_check_state.failed('WORKER_AUTOMATION_UNAVAILABLE')
        if self.profile.wechat_status != 'logged_in':
            return startup_check_state.failed('WORKER_WECHAT_DISCONNECTED')
        return startup_check_state.passed()

    def _screen(self) -> str:
        if self.active_page in {"settings", "schedule-settings", "logs"}:
            return self.active_page
        if not self.binding:
            return "bind"
        if getattr(getattr(self.runner, "hook_services", None), "terminal_failure", None):
            return "client-faulted"
        if self.binding.run_status == "faulted":
            return "client-faulted"
        if self.connection_status == "offline":
            has_local_process = bool(
                self.current_task
                or self.runner.current_step
                or self.step_history
                or self.last_result
            )
            return "offline" if has_local_process else "offline-empty"
        schedule_active = self.is_accept_schedule_active()
        if self.runner.flow_finish_wait_reason:
            return "running"
        if self.binding.run_status == "paused" and self.runner.layout_recovery_state()["blocked"] and not self._runtime_flow_active_for_display():
            return "paused-empty"
        if self.current_task and (self.binding.run_status == "paused" or not schedule_active):
            return "paused-running"
        if self.current_task:
            if (
                self.current_task.task_type == "chat_reply"
                and self.runtime_process_timeline.customer_steps
            ):
                return "target-read-running"
            return "running"
        background_screen = runtime_process_screen(self.runner.current_step)
        if background_screen:
            return background_screen
        if (
            self.binding.run_status == "paused"
            and not self._runtime_flow_active_for_display()
            and self.runtime_process_timeline.last_process_kind == "scan"
        ):
            return "paused-empty"
        if self.runtime_process_timeline.last_process_kind == "customer":
            if self.runtime_process_timeline.customer_active:
                return "target-read-running"
            if self.runtime_process_timeline.customer_terminal_state == "failed":
                return "ai-reply-failed"
            return "target-read-completed"
        if (
            self.runtime_process_timeline.last_process_kind == "scan"
            and self.runtime_process_timeline.scan_steps
        ):
            return "scan-completed"
        if self.last_result and self.last_result.ok:
            if self.last_task and self.last_task.task_type == "chat_reply":
                return "ai-reply-completed"
            return "paused-empty-2" if self.binding.run_status == "paused" else "completed"
        if self.last_result and not self.last_result.ok:
            return "ai-reply-failed" if self.last_task and self.last_task.task_type == "chat_reply" else "failed"
        if self._startup_check_state()["state"] == "failed":
            return "automation-unavailable"
        if self.profile and self.profile.rpa_component_status != "ready":
            return "automation-unavailable"
        if self.profile and self.profile.wechat_status != "logged_in":
            return "wechat-disconnected"
        if self.binding.run_status == "running" and schedule_active:
            return "accepting-wait"
        if self.binding.run_status == "running":
            return "schedule-paused"
        return "paused-empty"

    def _model(self) -> dict[str, Any]:
        run_status = self.binding.run_status if self.binding else "paused"
        display_task = self.current_task or self.last_task
        profile = self.profile
        offline = self.connection_status == "offline"
        schedule_active = self.is_accept_schedule_active()
        recovery = self.runner.fault_recovery_state()
        receive_state = (
            recovery['statusText']
            if run_status == "faulted"
            else "接单中"
            if run_status == "running" and schedule_active
            else "暂停接单"
        )
        hook=getattr(self.runner,'hook_services',None)
        startup=self._startup_check_state()
        terminal = bool(getattr(hook, "terminal_failure", None))
        if terminal:
            receive_state = "已停止接单"
        elif startup.get('state') == 'checking':
            receive_state = '检查中'
        elif hook is not None and run_status=='running' and schedule_active:
            if offline:receive_state='等待后台恢复'
            dispatcher=getattr(hook,'dispatcher',None)
            pending=dispatcher.pending_wait_snapshot() if hasattr(dispatcher,'pending_wait_snapshot') else getattr(dispatcher,'_pending_wait_phases',{})
            if any(pending.values()) or (startup.get('state')=='failed' and startup.get('title','').startswith(('等待后台','后台连接'))):
                receive_state='等待后台恢复'
            elif startup.get('state')=='failed':receive_state='检查未通过'
        return {
            "workerId": self.binding.worker_id if self.binding else "",
            "workerToken": self.binding.worker_token if self.binding else "",
            "version": CLIENT_VERSION,
            "schedule": dict(self.accept_schedule),
            "status": {
                "sellerName": self._seller_name(profile),
                "receiveState": (
                    receive_state
                    if run_status == "faulted"
                    else receive_state
                    if hook is not None and (run_status=='paused' or offline)
                    else "离线"
                    if offline
                    else receive_state
                ),
                "acceptingIntent":run_status=="running" and schedule_active and not terminal,
                "connectionState": "心跳已停止" if terminal else "连接异常" if offline else "连接正常",
                "lastHeartbeat": _format_time(profile.last_heartbeat_at if profile else None, backend_utc=getattr(self.runner,"hook_services",None) is not None),
                "automationState": "可用" if profile and profile.rpa_component_status == "ready" else "不可用",
                "wechatState": "已连接" if profile and profile.wechat_status == "logged_in" else "未连接",
                "currentStep": self.runner.current_step or (profile.current_step if profile else None) or "",
            },
            "listener": self._listener_model(),
            "localLock": lock_summary(),
            "task": self._task_model_for_screen(display_task, offline, run_status, recovery),
            "runningSteps": self._running_steps(),
            "completedSteps": self._completed_steps(),
            "failedSteps": self._failed_steps(),
            "scanRunningSteps": self._scan_running_steps(),
            "scanCompletedSteps": self._scan_completed_steps(),
            "targetReadRunningSteps": self._target_read_running_steps(),
            "targetReadCompletedSteps": self._target_read_completed_steps(),
            "replyRunningSteps": self._running_steps(),
            "replyCompletedSteps": self._completed_steps(),
            "replyFailedSteps": self._failed_steps(),
            "customerProcessSteps": (
                self.runtime_process_timeline.customer_model()
            ),
            "logs": _log_rows(),
            "latestIncident": latest_incident() or {},
            "update": self._settings_update_model() if self.active_page == 'settings' else dict(self.update_state),
            "faultRecovery": recovery,
            "startupCheck": startup,
            "clockSync": self.clock_sync.snapshot() if hasattr(self, 'clock_sync') and getattr(self.runner, 'hook_services', None) is not None else None,
            "hookProcessSteps": [] if terminal else self.hook_progress_timeline.model(historical=False) if hasattr(self, "hook_progress_timeline") else [],
            "layoutRecovery": self.runner.layout_recovery_state(),
        }

    def _listener_model(self) -> dict[str, Any]:
        stats = dict(getattr(self.runner, "c2_stats", {}) or {})
        return {
            "enabled": bool(CONFIG.c2_enabled),
            "lastScanAt": stats.get("last_scan_at"),
            "lastScanSessions": stats.get("last_scan_sessions") or 0,
            "lastBoundCount": stats.get("last_bound_count") or 0,
            "lastMessageReadAt": stats.get("last_message_read_at"),
            "lastIngestedCount": stats.get("last_ingested_count") or 0,
            "lastVisibleHitCount": stats.get("last_visible_hit_count") or 0,
            "lastStateTargetCount": stats.get("last_state_target_count") or 0,
            "lastError": stats.get("last_error"),
        }

    def _task_model_for_screen(
        self, task: Task | None, offline: bool, run_status: str, recovery: dict[str, Any],
    ) -> dict[str, str]:
        model = _task_model(task)
        if self.runner.flow_finish_wait_reason:
            model["statusText"] = "等待流程结束确认"
            model["metaText"] = self.runner.flow_finish_wait_reason
            return model
        if run_status == "faulted":
            model["statusText"] = recovery['statusText']
            model["metaText"] = recovery["reason"]
            return model
        if self.runner.run_status_sync_error and run_status == "paused":
            model["statusText"] = "暂停接单 · 同步失败"
            model["metaText"] = (
                "本地已停止接收新工作，当前客户继续安全处理；后端暂停状态正在重试同步。"
            )
            return model
        if task:
            if offline:
                model["statusText"] = "离线"
            elif run_status == "paused":
                if self._runtime_flow_active_for_display():
                    model["statusText"] = "正在暂停"
                    model["metaText"] = "正在暂停，当前客户处理完后停止"
                else:
                    model["statusText"] = "已暂停接单"
            return model
        if offline:
            model["statusText"] = "离线"
            model["metaText"] = "客户端当前无法连接后端，暂不领取新任务。"
        elif run_status == "running" and self.is_accept_schedule_active():
            model["statusText"] = "等待任务"
            model["metaText"] = "接单中，等待服务端分配任务。"
        elif run_status == "running":
            model["statusText"] = "非接单时段"
            model["metaText"] = "当前不在自动接单时段内，客户端保持连接但不领取新任务。"
        else:
            if self._runtime_flow_active_for_display():
                model["statusText"] = "正在暂停"
                model["metaText"] = "正在暂停，当前客户处理完后停止"
            else:
                model["statusText"] = "已暂停接单"
                model["metaText"] = "已停止领取新任务。"
        return model

    @staticmethod
    def _runtime_flow_active_for_display() -> bool:
        """Best-effort UI projection; storage failure must not imply offline."""
        try:
            return bool(load_runtime_control().get("inflight_flow_id"))
        except Exception:
            return False

    def is_accept_schedule_active(self) -> bool:
        return is_accept_schedule_active(self.accept_schedule)

    def _seller_name(self, profile: WorkerProfile | None) -> str:
        if profile and profile.bound_sales_name:
            return profile.bound_sales_name
        if profile and profile.worker_name:
            return profile.worker_name
        if self.binding and self.binding.worker_id:
            return "已绑定 Worker"
        return "未绑定"

    def _running_steps(self) -> list[dict[str, Any]]:
        if self.runner.flow_finish_wait_reason:
            return [{
                "state": "current", "title": "等待流程结束确认",
                "description": self.runner.flow_finish_wait_reason,
            }]
        steps = list(self.step_history)
        if self.current_task:
            raw_step = self.runner.current_step or self.current_task.current_step
            title = runtime_step_title(raw_step, f"正在执行{task_type_title(self.current_task.task_type)}")
            steps.append(
                {
                    "state": "current",
                    "title": title,
                    "description": (
                        f"Worker 正在执行"
                        f"{task_type_title(self.current_task.task_type)}任务。"
                    ),
                }
            )
        return steps or [{"state": "current", "title": "等待任务", "description": "接单中，等待服务端分配任务。"}]

    def _scan_running_steps(self) -> list[dict[str, Any]]:
        projected = self.runtime_process_timeline.scan_model()
        if projected:
            return projected
        if runtime_process_screen(self.runner.current_step) != "scan-running":
            return []
        return [
            {
                "state": "current",
                "title": runtime_step_title(self.runner.current_step, "正在扫描微信会话第一屏"),
                "description": "Worker 正在检查当前可见会话。",
            }
        ]

    def _scan_completed_steps(self) -> list[dict[str, Any]]:
        projected = self.runtime_process_timeline.scan_model()
        if projected:
            return projected
        stats = dict(getattr(self.runner, "c2_stats", {}) or {})
        if not stats.get("last_scan_at"):
            return []
        return [
            {"state": "done", "title": "扫描微信会话第一屏", "time": _format_time(str(stats.get("last_scan_at") or ""))},
            {
                "state": "done",
                "title": "扫描完成",
                "description": f"发现 {int(stats.get('last_scan_sessions') or 0)} 个会话。",
                "finalText": "等待下一轮检查",
            },
        ]

    def _target_read_running_steps(self) -> list[dict[str, Any]]:
        projected = self.runtime_process_timeline.customer_model()
        if projected:
            return projected
        if runtime_process_screen(self.runner.current_step) != "target-read-running":
            return []
        return [
            {
                "state": "current",
                "title": runtime_step_title(self.runner.current_step, "正在定位并读取目标会话"),
                "description": "Worker 正在读取当前目标的最新消息。",
            }
        ]

    def _target_read_completed_steps(self) -> list[dict[str, Any]]:
        projected = self.runtime_process_timeline.customer_model()
        if projected:
            return projected
        stats = dict(getattr(self.runner, "c2_stats", {}) or {})
        if not stats.get("last_message_read_at"):
            return []
        return [
            {"state": "done", "title": "读取目标会话", "time": _format_time(str(stats.get("last_message_read_at") or ""))},
            {
                "state": "done",
                "title": "读取完成",
                "description": f"已回传 {int(stats.get('last_ingested_count') or 0)} 条新消息。",
                "finalText": "消息已回传",
            },
        ]

    def _completed_steps(self) -> list[dict[str, Any]]:
        steps = list(self.step_history)
        if not self.last_result:
            return steps
        steps.append(
            {
                "state": "done",
                "title": "回传执行结果",
                "description": self.last_result.message if self.last_result else "任务已完成。",
                "finalText": "任务执行完成",
            }
        )
        return steps

    def _failed_steps(self) -> list[dict[str, Any]]:
        steps = list(self.step_history)
        if not self.last_result:
            return steps
        message = self.last_result.message if self.last_result else "任务执行失败。"
        code = self.last_result.error_code if self.last_result else "OTHER"
        metadata = self.last_result.evidence_metadata if self.last_result else {}
        incident_id = str(metadata.get("incident_id") or "")
        sidecar_run_id = str(metadata.get("sidecar_run_id") or "")
        screenshot = _timeline_screenshot(
            self.last_result.evidence_path if self.last_result else None,
            incident_id=incident_id,
            sidecar_run_id=sidecar_run_id,
        )
        steps.append(
            {
                "state": "error",
                "title": "任务执行失败",
                "description": f"{code} · {message}",
                "finalText": "任务执行失败",
                **({"screenshot": screenshot} if screenshot else {}),
            }
        )
        return steps

    def _publish(self) -> None:
        self._sync_update_preview()
        self.state_revision += 1
        self.bridge.emit_state()

    def change_screen(self, screen: str) -> None:
        if screen in {"settings", "schedule-settings", "logs"}:
            self.active_page = screen
        else:
            self.active_page = "workbench"
        self._publish()

    def go_back(self) -> None:
        self.active_page = "settings" if self.active_page in {"schedule-settings", "logs"} else "workbench"
        self._publish()

    def bind_worker(self, worker_id: str, worker_token: str) -> None:
        if self._clock_blocks_actions():
            return
        worker_id = worker_id.strip()
        worker_token = worker_token.strip()
        if not worker_id or not worker_token:
            self.bind_error = "Worker ID 和 Worker Token 必填。"
            self.notice = ""
            self._publish()
            return
        client_instance_id = self.binding.client_instance_id if self.binding else new_client_instance_id()
        try:
            self.runner.ensure_binding_restart_ready()
            profile = self.api.bind(worker_id, worker_token, client_instance_id)
            self.binding = Binding(worker_id=worker_id, worker_token=worker_token, client_instance_id=client_instance_id, run_status=profile.run_status)
            save_binding(self.binding)
            append_log("INFO", "worker_bound", "绑定 Worker 成功。")
            self.bind_error = ""
            self.notice = "绑定成功，已进入 Worker 工作台。"
            self.active_page = "workbench"
            self.on_profile(profile)
            self.runner.start(self.binding)
        except Exception as exc:
            self.bind_error = str(exc)
            self.notice = ""
            append_log("ERROR", "worker_bind_failed", str(exc))
            self._publish()

    def set_accepting(self, accepting: bool) -> None:
        if self._clock_blocks_actions():
            return
        if not self.binding:
            return
        services=getattr(self.runner,'hook_services',None)
        if accepting and services is not None and self._startup_check_state().get('canRecheck'):
            services.request_connection_recheck()
            self._publish()
            return
        if accepting and self.binding.run_status != "faulted" and not self._startup_check_state()["canStart"]:
            self._publish()
            return
        next_status = "running" if accepting else "paused"
        if not accepting:
            self.update_coordinator.note_operator_pause()
        self.runner.set_run_status(next_status)
        self._publish()

    def _clock_blocks_actions(self) -> bool:
        sync = getattr(self, 'clock_sync', None)
        if sync is not None and sync.blocks_actions():
            self.notice = sync.snapshot()['message'] or '电脑对时尚未结束'
            self._publish()
            return True
        return False

    def sync_computer_time(self) -> None:
        if getattr(self, '_shutdown_in_progress', False) or not self._runtime_services_started:
            return
        self.update_coordinator.note_operator_pause()
        self.clock_sync.start()

    def check_for_updates(self) -> None:
        if self._clock_blocks_actions():
            return
        self.update_coordinator.check_for_updates()
        self._publish()

    def update_accept_schedule(self, enabled: bool, start: str, end: str) -> None:
        self.accept_schedule = save_accept_schedule(enabled=enabled, start=start, end=end)
        append_log(
            "INFO",
            "accept_schedule_changed",
            f"自动接单时段{'开启' if self.accept_schedule['enabled'] else '关闭'}：{self.accept_schedule['start']} 至 {self.accept_schedule['end']}。",
        )
        self._publish()

    def trigger_wechat_scan(self) -> None:
        if self._clock_blocks_actions():
            return
        self.runner.request_immediate_scan()
        append_log("INFO", "c2_manual_scan_requested", "已触发手动立即扫描。")
        self._publish()

    def _export_incident(self, incident_id: str | None) -> str:
        # Native, nonmodal dialog and background collector shared with rescue mode.
        from .diagnostic_ui import DiagnosticDialog
        dialog = getattr(self, "_diagnostic_dialog", None)
        if dialog is None:
            dialog = DiagnosticDialog(CONFIG.app_dir, self)
            self._diagnostic_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.request_export(incident_id)
        return ""

    def export_latest_incident(self) -> str:
        return self._export_incident(None)

    def export_incident(self, incident_id: str) -> str:
        if not incident_id:
            self.on_error("缺少所选故障的编号。")
            return ""
        return self._export_incident(incident_id)

    def open_incident_directory(self) -> str:
        directory = incident_directory()
        try:
            if sys.platform == "win32":
                os.startfile(str(directory))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(directory)])
            else:
                subprocess.Popen(["xdg-open", str(directory)])
        except OSError as exc:
            append_log(
                "ERROR",
                "incident_directory_open_failed",
                str(exc),
                error_code="INCIDENT_DIRECTORY_OPEN_FAILED",
            )
            self.on_error("无法打开故障证据目录。")
            return ""
        return str(directory)

    @Slot(object)
    def on_profile(self, profile: WorkerProfile) -> None:
        self._position_next_to_wechat_once()
        self.profile = profile
        # The runner owns persisted run status. Queued Qt profile events may
        # predate a fault/pause or an explicit recovery; display must not write it.
        self._publish()

    @Slot(str)
    def on_status(self, status: str) -> None:
        self.connection_status = status
        self._position_next_to_wechat_once()
        if status == "invalid":
            clear_binding()
            self.binding = None
            self.runner.stop()
            self.bind_error = "绑定已失效，请重新绑定。"
            self.notice = ""
            self.active_page = "workbench"
        self._publish()

    @Slot(object)
    def on_task(self, task: Task | None) -> None:
        self.current_task = task
        if task:
            if not self.last_task or self.last_task.id != task.id or self.last_result:
                self.step_history.clear()
            self.last_task = task
            self.last_result = None
            if not self.step_history:
                self.step_history.append(
                    {
                        "state": "done",
                        "title": "任务已领取",
                        "description": (
                            f"Worker 已领取"
                            f"{task_type_title(task.task_type)}任务。"
                        ),
                    }
                )
        self._publish()

    @Slot(object)
    def on_step(self, step: RpaStep) -> None:
        screenshot = _timeline_screenshot(
            step.evidence_path,
            incident_id=step.incident_id,
            sidecar_run_id=step.sidecar_run_id,
        )
        self.step_history.append(
            {
                "state": "done",
                "title": step.title,
                "description": step.remark or step.current_step,
                **({"screenshot": screenshot} if screenshot else {}),
            }
        )
        self._publish()

    @Slot(object)
    def on_result(self, result: RpaResult | None) -> None:
        if not result:
            self.last_result = None
            self._publish()
            return
        self.last_result = result
        self._publish()

    @Slot(str)
    def on_error(self, message: str) -> None:
        if message:
            from .failure_evidence import record_failure
            record_failure("client_notice", error_code="", message=message)
        self._publish()

    @Slot(object)
    def on_runtime_process(self, event: dict[str, Any]) -> None:
        if isinstance(event, dict) and event.get('event') in {'hook_progress','hook_progress_group','hook_progress_control'}:
            from .hook_progress import HookProgressTimeline
            if not hasattr(self, 'hook_progress_timeline'): self.hook_progress_timeline = HookProgressTimeline()
            self.hook_progress_timeline.apply(event)
            from .hook_progress import forget_completed_progress_group
            for group in self.hook_progress_timeline.take_retired_groups():
                forget_completed_progress_group(getattr(self, 'runner', None), group)
        else:
            self.runtime_process_timeline.apply(event if isinstance(event, dict) else {})
        self._publish()

    @Slot(object)
    def on_update_state(self, state: dict[str, Any]) -> None:
        self.update_state = dict(state or {})
        self._publish()

    @Slot()
    def _quit_for_update(self) -> None:
        from .update_shutdown import request_update_close
        request_update_close(self)

    def closeEvent(self, event: Any) -> None:
        if self.clock_sync.snapshot()['busy']:
            self.notice = '对时尚未结束，请先处理 Windows 授权提示'
            self._publish()
            event.ignore()
            return
        from .update_shutdown import prepare_window_close
        preview = getattr(self, '_update_preview', None)
        if preview is not None:
            preview.set_context(False, {})
        if not prepare_window_close(self):
            self._sync_update_preview()
            event.ignore()
            return
        if preview is not None:
            preview.stop()
        super().closeEvent(event)


def run_app() -> int:
    app = GuardedQApplication(sys.argv)
    from .performance_evidence import attach_ui
    performance_timer = attach_ui(app)
    app.setApplicationName("车金 Worker 客户端")
    startup_update = take_update_startup_context()
    is_post_update = bool(
        startup_update and startup_update.get("mode") == "updated"
    )
    window = WorkerWebWindow(auto_start_runtime=not is_post_update)
    window.show()
    if is_post_update:
        from .update_progress import record_window_shown
        QTimer.singleShot(0, lambda: record_window_shown(startup_update))
        runtime_startup.schedule_post_update_startup(
            window, startup_update, QTimer.singleShot,
        )
    return app.exec()
