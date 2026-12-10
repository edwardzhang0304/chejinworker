"""Offline 0.10.35 component maintenance; no business calls or schema migration."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import uuid
import psutil

NEW_SHA = 'f78a1467205890f5daeb526e4b8b128b1a80a381bb5091fcd4587f7fa2bc4f93'
OLD_SHA = '095ca929f43fd59eeac654a955bab72c2b08148ffdfec31537f689d66895c91e'
WORKER_SHA = 'cab2776f8be86bcdc3f0bfd915499aefb5ef622bc0c349aafcc2e7fd3c990f0f'
SOURCE_SHA = '9b58b5a39d6c4ab31b91742d440d717ece1afc58'
REVISION = 'hook-component-20261110-' + NEW_SHA[:12]


def plain_path(path):
    path = Path(path).absolute()
    for part in (path, *path.parents):
        if part.is_symlink() or (hasattr(part, 'is_junction') and part.is_junction()):
            raise ValueError('HOOK_COMPONENT_REPARSE_PATH')
    return path


class ExistingStore:
    """Only open an existing database. The component transaction writes two settings."""
    def __init__(self, home):
        self.APP_DIR = plain_path(home)
        self.database = plain_path(self.APP_DIR / 'worker_client.sqlite3')
        if not self.database.is_file():
            raise ValueError('HOOK_COMPONENT_EXISTING_INSTALL_REQUIRED')

    @contextmanager
    def db_connection(self):
        db = sqlite3.connect(self.database.as_uri() + '?mode=rw', uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            yield db
        finally:
            db.close()

    def load_binding(self):
        with self.db_connection() as db:
            rows = db.execute('SELECT run_status FROM binding').fetchall()
        if len(rows) > 1:
            raise ValueError('HOOK_COMPONENT_BINDING_INVALID')
        return SimpleNamespace(run_status=rows[0]['run_status']) if rows else None


def check_worker(directory):
    directory = plain_path(directory)
    exe = plain_path(directory / 'CheJinWorkerClient.exe')
    identity_path = plain_path(directory / '_internal/runtime-build-identity.json')
    identity = json.loads(identity_path.read_text(encoding='utf-8'))
    if (identity.get('version') != '0.10.35' or identity.get('git_commit') != SOURCE_SHA
            or identity.get('transport') != 'hook'
            or hashlib.sha256(exe.read_bytes()).hexdigest() != WORKER_SHA):
        raise ValueError('HOOK_COMPONENT_WORKER_VERSION_MISMATCH')


def check_desktop_and_processes():
    if sys.platform != 'win32':
        raise ValueError('HOOK_COMPONENT_WINDOWS_REQUIRED')
    current = psutil.Process()
    from ctypes import wintypes
    import ctypes
    session = wintypes.DWORD()
    if not ctypes.windll.kernel32.ProcessIdToSessionId(current.pid, ctypes.byref(session)):
        raise ValueError('HOOK_COMPONENT_DESKTOP_UNVERIFIED')
    owners = set()
    for process in psutil.process_iter(['name', 'pid']):
        name = (process.info['name'] or '').lower()
        if name in {'chejinworkerclient.exe', 'chejinupdater.exe', 'wechat.exe', 'weixin.exe'}:
            raise ValueError('HOOK_COMPONENT_PROGRAM_RUNNING')
        if name == 'explorer.exe':
            other = wintypes.DWORD()
            if not ctypes.windll.kernel32.ProcessIdToSessionId(process.pid, ctypes.byref(other)):
                raise ValueError('HOOK_COMPONENT_DESKTOP_UNVERIFIED')
            if other.value == session.value:
                owners.add(process.username().casefold())
    if owners != {current.username().casefold()}:
        raise ValueError('HOOK_COMPONENT_DESKTOP_ACCOUNT_MISMATCH')


def maintain(home, worker_directory, candidate, *, rollback=False, confirmed=False):
    if not confirmed:
        raise ValueError('HOOK_AUTO_TEXT_CONFIRMATION_REQUIRED')
    check_worker(worker_directory)
    check_desktop_and_processes()
    from chejin_worker_client.single_instance import acquire_single_instance
    from chejin_worker_client.update_data_access import DataAccess, lock_path
    from chejin_worker_client.hook_component_update import (
        ComponentRelease, update_component, _settings, _validate_settings,
    )
    store = ExistingStore(home)
    with ExitStack() as guards:
        instance = acquire_single_instance()
        guards.callback(instance.release)
        guards.enter_context(DataAccess(lock_path(store.APP_DIR), True))
        with store.db_connection() as db:
            deployment = _validate_settings(_settings(db))
        # Do not follow junctions or let a saved path silently select a different target.
        plain_path(deployment.wechat_exe)
        plain_path(deployment.dll_path)
        plain_path(store.APP_DIR / 'transactions/hook/components' / NEW_SHA)
        check_desktop_and_processes()
        release = ComponentRelease(NEW_SHA, REVISION, (OLD_SHA,))
        evidence = {}
        result = update_component(candidate, rollback=rollback, automatic_text_disabled=True,
                                  diagnostics=evidence, release=release, store=store)
        return {**result, **evidence, 'worker_version': '0.10.35',
                'scope': 'DLL and two component settings only; no schema changes'}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--worker-directory', required=True, type=Path)
    parser.add_argument('--rollback', action='store_true')
    parser.add_argument('--confirm-auto-text-disabled', action='store_true')
    args = parser.parse_args()
    if not os.environ.get('LOCALAPPDATA'):
        print('HOOK_COMPONENT_LOCALAPPDATA_MISSING')
        return 4
    # Match the existing launcher; never inherit an unrelated CHEJIN_WORKER_HOME.
    home = plain_path(Path(os.environ['LOCALAPPDATA']) / 'CheJinWorkerHook')
    os.environ['CHEJIN_WORKER_HOME'] = str(home)
    os.environ['CHEJIN_RELEASE_TRANSPORT'] = 'hook'
    directory = Path(sys.executable).parent if getattr(sys, 'frozen', False) else Path(__file__).parent
    from chejin_worker_client.hook_component_update import _atomic, _json, _error_code
    from chejin_worker_client.failure_evidence import exception_details
    from chejin_worker_client.models import utc_now_iso
    report = home / 'artifacts/hook/component-updates' / ('maintenance-20261110-' + uuid.uuid4().hex + '.json')
    try:
        result = maintain(home, args.worker_directory, plain_path(directory / 'version.dll'),
                          rollback=args.rollback, confirmed=args.confirm_auto_text_disabled)
    except Exception as exc:
        result = {'status': 'failed', 'error_code': _error_code(exc), **exception_details(exc)}
    result['created_at'] = utc_now_iso()
    try:
        _atomic(plain_path(report), _json(result))
    except Exception:
        print('HOOK_COMPONENT_REPORT_WRITE_FAILED; keep this window open.')
        print(result.get('status'), result.get('error_code', ''))
        return 5
    print(result.get('status'), result.get('error_code', ''))
    print('Report: ' + str(report))
    return 0 if result['status'] in {'installed_pending_validation', 'rolled_back'} else 4


if __name__ == '__main__':
    raise SystemExit(main())
