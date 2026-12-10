"""Two processes: an unrelated SQLite writer and a cold, offscreen Worker window."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from chejin_worker_client import storage
from chejin_worker_client.models import Binding

CLIENT = Path(__file__).resolve().parents[1]


def _window_child(root):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QMessageBox
    from chejin_worker_client.web_ui import WorkerWebWindow
    from chejin_worker_client import sqlite_contention

    # Only accelerate SQLite's own wait. Connect/initialize, the modal dialog
    # and its Retry action use the production implementation.
    native_connect = sqlite3.connect
    def connect(*args, **kwargs):
        kwargs['timeout'] = .1
        return native_connect(*args, **kwargs)
    sqlite3.connect = connect
    app = QApplication([])
    def observe_dialog():
        dialog = app.activeModalWidget()
        if isinstance(dialog, QMessageBox):
            if not (root/'visible.json').exists():
                (root/'visible.json').write_text(json.dumps([dialog.windowTitle(), dialog.text()]))
            if (root/'released').exists():
                dialog.button(QMessageBox.StandardButton.Retry).click()
    timer = QTimer()
    timer.timeout.connect(observe_dialog)
    timer.start(30)
    window = WorkerWebWindow(auto_start_runtime=False)
    assert window.binding.worker_id=='synthetic-worker'
    assert sqlite_contention.stop_marker().exists()
    assert not window._runtime_services_started
    (root/'window-ready').touch()


def test_cold_window_stays_visible_until_operator_retries_after_unlock(tmp_path, monkeypatch):
    pytest.importorskip('PySide6.QtWebEngineWidgets')
    root = tmp_path/'worker'
    monkeypatch.setattr(storage, 'APP_DIR', root)
    monkeypatch.setattr(storage, 'DB_FILE', root/'worker_client.sqlite3')
    storage.save_binding(Binding('synthetic-worker','synthetic-token','fixture','running'))
    marker = root/'sqlite-stop-pending'
    marker.touch()
    env = dict(os.environ, CHEJIN_WORKER_HOME=str(root), PYTHONPATH=str(CLIENT),
               QT_QPA_PLATFORM='offscreen', QTWEBENGINE_CHROMIUM_FLAGS='--disable-gpu')
    with sqlite3.connect(storage.DB_FILE) as writer:
        writer.execute('BEGIN IMMEDIATE')
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), str(root)],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            deadline = time.monotonic()+20
            while not (root/'visible.json').exists() and proc.poll() is None and time.monotonic()<deadline:
                time.sleep(.03)
            if proc.poll() is not None:
                pytest.fail(proc.communicate()[0])
            title, text = json.loads((root/'visible.json').read_text())
            assert all(word in text for word in ('停止接单','数据库','占用','故障诊断','重试','手动'))
            assert marker.exists() and not (root/'window-ready').exists()
            writer.commit()
            (root/'released').touch()
            output = proc.communicate(timeout=25)[0]
            assert proc.returncode==0, output
            assert (root/'window-ready').exists()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()


if __name__ == '__main__':
    _window_child(Path(sys.argv[1]))


def test_packaged_launcher_cancel_while_locked_keeps_pause_and_skips_runtime(tmp_path, monkeypatch):
    from chejin_worker_client import config, main, release_transport, startup_storage
    from types import SimpleNamespace

    root = tmp_path/'worker'
    monkeypatch.setattr(storage, 'APP_DIR', root)
    monkeypatch.setattr(storage, 'DB_FILE', root/'worker_client.sqlite3')
    monkeypatch.setattr(config, 'CONFIG', SimpleNamespace(app_dir=root))
    storage.save_binding(Binding('fixture','synthetic-token','fixture','running'))
    monkeypatch.setattr(storage, '_initialized_database_identity', None)
    monkeypatch.setattr(release_transport, 'packaged_transport', lambda: 'hook')
    monkeypatch.setattr(sys, 'argv', ['worker'])
    monkeypatch.setattr(main, 'bootstrap_qt_plugins', lambda: pytest.fail("cancel started runtime"))
    seen = []
    monkeypatch.setattr(startup_storage, '_retry_requested', lambda: seen.append(True) or False)
    native_connect = sqlite3.connect
    def short_wait(*args, **kwargs):
        return native_connect(*args, timeout=.03, **kwargs)
    with native_connect(storage.DB_FILE) as writer:
        writer.execute('BEGIN IMMEDIATE')
        monkeypatch.setattr(sqlite3, 'connect', short_wait)
        assert main.main() == 2
        assert seen == [True] and (root/'sqlite-stop-pending').exists()
