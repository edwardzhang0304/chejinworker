from __future__ import annotations
from .performance_evidence import cleanup_measurement
from .storage_maintenance import safe_path

import json
import re
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable


RETENTION_MARKER_NAME = ".chejin-retention.json"
FLOW_DIR_NAME_RE = re.compile(r"^\d{8}_\d{6}(?:_|$)")


@dataclass(frozen=True)
class ArtifactCleanupResult:
    deleted_directories: int = 0
    deleted_files: int = 0
    released_bytes: int = 0
    retained_bytes: int = 0


@dataclass(frozen=True)
class _FlowDirectory:
    path: Path
    modified_at: datetime
    size_bytes: int
    file_count: int
    critical: bool


def _safe_root(app_dir: Path, artifacts_root: Path | None = None) -> Path:
    app_dir = app_dir.parent.resolve() / app_dir.name
    expected = (app_dir / "artifacts").resolve()
    resolved = (artifacts_root or expected).resolve()
    if resolved != expected or not safe_path(app_dir / "artifacts", app_dir):
        raise ValueError("ARTIFACT_CLEANUP_ROOT_OUTSIDE_WORKER_HOME")
    return resolved


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _startup_retention(folder: Path) -> str | None:
    # The startup inspector writes these terminal diagnostic reports. It never
    # creates a sales task or an invitation receipt. Also recognize old installs.
    matched = re.fullmatch(r"startup-(search|window-observation)-[0-9a-f]{32}", folder.name)
    if not matched:
        return None
    filename = "startup-check.json" if matched[1] == "search" else "window-observation.json"
    path = folder / "diagnostics" / filename
    try:
        if not safe_path(path, folder) or path.stat().st_size > 2 * 1024 * 1024:
            return None
        report = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(report, dict) or report.get("task_id") != folder.name:
        return None
    if report.get("status") == "passed":
        return "success"
    return "critical" if report.get("status") == "failed" else None


def _flow_directories(root: Path) -> list[Path]:
    candidates: set[Path] = set()
    for category in ("rpa_probes", "ui_failures"):
        category_root = root / category
        if category_root.is_dir():
            candidates.update(child for child in category_root.iterdir()
                              if child.is_dir() and not child.is_symlink())
    c2_root = root / "wechat_c2"
    for category in ("sessions", "messages", "voice"):
        category_root = c2_root / category
        if not category_root.is_dir():
            continue
        candidates.update(
            child
            for child in category_root.iterdir()
            if child.is_dir() and not child.is_symlink()
        )
    tasks_root = root / "tasks"
    if tasks_root.is_dir():
        candidates.update(folder for folder in tasks_root.iterdir()
                          if folder.is_dir() and not folder.is_symlink() and _startup_retention(folder))
        for child in tasks_root.rglob("*"):
            parts = child.relative_to(tasks_root).parts
            # Hook owns these subtrees. An OCR-shaped date or marker inside
            # them cannot bypass the invitation/diagnostic owner's decision.
            if (parts[0].startswith(("startup-search-", "startup-window-observation-"))
                    or (len(parts) > 1 and parts[1] in {"screenshots", "ocr", "diagnostics"})
                    or (len(parts) == 1 and any((child/name).exists() for name in ("screenshots", "ocr", "diagnostics")))):
                continue
            if (
                child.is_dir()
                and not child.is_symlink()
                and (
                    FLOW_DIR_NAME_RE.match(child.name)
                    or (child / RETENTION_MARKER_NAME).is_file()
                )
            ):
                candidates.add(child)
    return sorted(candidates)


def _directory_stats(path: Path) -> tuple[int, int, datetime]:
    size_bytes = 0
    file_count = 0
    latest_timestamp = path.stat().st_mtime
    for item in path.rglob("*"):
        if item.is_symlink() or not item.is_file():
            continue
        stat = item.stat()
        size_bytes += int(stat.st_size)
        file_count += 1
        latest_timestamp = max(latest_timestamp, stat.st_mtime)
    return (
        size_bytes,
        file_count,
        datetime.fromtimestamp(latest_timestamp, tz=timezone.utc),
    )


def _is_critical(path: Path) -> bool:
    marker = path / RETENTION_MARKER_NAME
    if not marker.is_file():
        return _startup_retention(path) != "success"
    try:
        payload = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return True
    return str(payload.get("retention_class") or "").strip().lower() != "success"


def record_artifact_outcome(artifact_dir: Path | None, result: dict) -> bool:
    if artifact_dir is None or not artifact_dir.is_dir():
        return True
    error_code = str(result.get("error_code") or "").strip()
    send_result = str(result.get("send_result") or "").strip().lower()
    critical = (
        result.get("ok") is not True
        or bool(error_code)
        or send_result in {"unknown", "failed"}
    )
    marker = {
        "version": 1,
        "retention_class": "critical" if critical else "success",
        "error_code": error_code or None,
        "send_result": send_result or None,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        (artifact_dir / RETENTION_MARKER_NAME).write_text(
            json.dumps(marker, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
    except Exception as exc:
        try:
            from .storage import append_log

            append_log(
                "WARN",
                "artifact_retention_marker_failed",
                "证据留存标记写入失败，业务动作结果保持不变。",
                error_code=type(exc).__name__,
                metadata={
                    "artifact_dir": str(artifact_dir),
                    "retention_class": marker["retention_class"],
                },
            )
        except Exception as capture_exc:
            from .failure_evidence import record_capture_failure

            record_capture_failure("artifact_retention_marker_failed", capture_exc)
        return False
    return True


@cleanup_measurement
def cleanup_artifacts(
    *,
    app_dir: Path,
    artifacts_root: Path | None = None,
    success_retention_days: int = 7,
    critical_retention_days: int = 30,
    max_bytes: int = 2 * 1024 * 1024 * 1024,
    protected_paths: Iterable[Path] = (),
    now: datetime | None = None,
) -> ArtifactCleanupResult:
    root = _safe_root(app_dir, artifacts_root)
    if not root.exists():
        return ArtifactCleanupResult()
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    protected = {
        path.resolve()
        for path in protected_paths
        if _is_relative_to(path.resolve(), root)
    }
    flows: list[_FlowDirectory] = []
    candidates = _flow_directories(root)
    parents_with_child_flows = {parent for path in candidates for parent in path.parents}
    for path in candidates:
        if path in parents_with_child_flows:
            continue  # A nested flow has its own outcome and retention window.
        resolved = path.resolve()
        if not _is_relative_to(resolved, root) or not safe_path(path, root):
            continue
        if any(resolved.is_relative_to(item) or item.is_relative_to(resolved) for item in protected):
            continue
        size_bytes, file_count, modified_at = _directory_stats(resolved)
        flows.append(
            _FlowDirectory(
                path=resolved,
                modified_at=modified_at,
                size_bytes=size_bytes,
                file_count=file_count,
                critical=_is_critical(resolved),
            )
        )

    deleted: set[Path] = set()
    released_bytes = 0
    deleted_files = 0

    def remove(flow: _FlowDirectory) -> None:
        nonlocal released_bytes, deleted_files
        if flow.path in deleted:
            return
        shutil.rmtree(flow.path)
        deleted.add(flow.path)
        released_bytes += flow.size_bytes
        deleted_files += flow.file_count

    for flow in sorted(flows, key=lambda item: item.modified_at):
        retention_days = (
            max(0, int(critical_retention_days))
            if flow.critical
            else max(0, int(success_retention_days))
        )
        if current - flow.modified_at >= timedelta(days=retention_days):
            remove(flow)

    remaining = [flow for flow in flows if flow.path not in deleted]
    retained_bytes = sum(flow.size_bytes for flow in remaining)
    capacity = max(0, int(max_bytes))
    if retained_bytes > capacity:
        eviction_order = sorted(
            remaining,
            key=lambda item: (item.critical, item.modified_at),
        )
        for flow in eviction_order:
            if retained_bytes <= capacity:
                break
            remove(flow)
            retained_bytes -= flow.size_bytes

    # Only prune ancestors emptied by this sweep. Other owners use empty
    # directories during capture, export and update preparation.
    parents = {parent for flow in deleted for parent in flow.parents
               if parent != root and parent.is_relative_to(root)}
    for directory in sorted(parents, key=lambda path: len(path.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            pass

    return ArtifactCleanupResult(
        deleted_directories=len(deleted),
        deleted_files=deleted_files,
        released_bytes=released_bytes,
        retained_bytes=max(0, retained_bytes),
    )
