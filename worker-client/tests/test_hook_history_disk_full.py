"""Crash and disk-full regressions for immutable history data on a paused Worker."""
import errno
import hashlib
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from chejin_worker_client import hook_retention, storage
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from chejin_worker_client.hook_retention import HistoryArtifactBudget
from chejin_worker_client.shared_rules import hook_contract_rules as rules


# Start an independent writer. Fail after the OS file contains the first 64
# bytes, before any finally/exception handler can run in the crash variant.
WRITE_PREFIX = """
import errno, os, sys
from pathlib import Path
from unittest.mock import patch
from chejin_worker_client.hook_retention import HistoryArtifactBudget
from chejin_worker_client.shared_rules import hook_contract_rules as rules
root = Path(sys.argv[1])
value = {'raw_utf8':'x'*256}
target = root/'history-captures'/(rules.digest(value)+'.json')
budget = HistoryArtifactBudget(root, maximum_bytes=1024, retention_days=30)
original_open = Path.open
class FullStream:
    def __init__(self, stream):
        self.stream = stream
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return self.stream.__exit__(*args)
    def write(self, data):
        assert len(data) == 271
        self.stream.write(data[:64])
        self.stream.flush()
        assert os.fstat(self.stream.fileno()).st_size == 64
        if sys.argv[2] == 'crash':
            os._exit(73)
        raise OSError(errno.ENOSPC, 'volume full after 64 bytes')
def failing_open(path, *args, **kwargs):
    stream = original_open(path, *args, **kwargs)
    if path.suffix == '.part' and args[0] == 'xb':
        return FullStream(stream)
    return stream
with patch.object(Path, 'open', failing_open):
    try:
        budget.save(target, value)
    except ValueError as exc:
        assert str(exc) == 'HOOK_HISTORY_STORAGE_CAPACITY_EXCEEDED'
        assert exc.__cause__.errno == errno.ENOSPC and not budget.ready
    else:
        raise AssertionError('disk-full injection did not run')
assert not target.exists()
"""


@pytest.mark.parametrize('interrupt', ['enospc', 'crash'])
def test_271_byte_history_survives_short_write_and_restart(tmp_path, monkeypatch, interrupt):
    value = {'raw_utf8': 'x'*256}
    data = rules.canonical(value).encode()
    target = tmp_path/'history-captures'/(rules.digest(value)+'.json')
    monkeypatch.setattr(storage, 'APP_DIR', tmp_path)
    monkeypatch.setattr(storage, 'DB_FILE', tmp_path/'worker.sqlite3')
    write = subprocess.run([sys.executable, '-c', WRITE_PREFIX, str(tmp_path), interrupt], timeout=30)
    assert write.returncode == (73 if interrupt == 'crash' else 0)
    assert not target.exists()
    stage, = (tmp_path/'history-writes/history-captures').glob('*.part')
    assert stage.stat().st_size == (64 if interrupt == 'crash' else 0)

    restarted = HistoryArtifactBudget(tmp_path, maximum_bytes=1024, retention_days=30)
    assert stage.stat().st_size == 0
    restarted.begin_capture(allow_retire=False)
    dispatcher = HookBusinessDispatcher(None, tmp_path, None, None, automatic_transcription_disabled=True)
    dispatcher.runtime = NS(history_budget=restarted, active_flow_id=None)
    runner = NS(binding=NS(run_status='paused'), stop_event=threading.Event())
    for free, ready in ((100, False), (270, False), (271, True)):
        monkeypatch.setattr(hook_retention.shutil, 'disk_usage', lambda _: NS(free=free))
        dispatcher._inbox_cleanup_due = dispatcher._history_recheck_due = 0
        dispatcher.tick(runner, NS(connection=NS(prepared=None)))
        assert dispatcher.history_storage_ready() is ready
        assert runner.binding.run_status == 'paused' and not target.exists()
        if not ready:
            with pytest.raises(ValueError, match='CAPACITY_EXCEEDED'):
                restarted.save(target, value)
            assert stage.exists()
    restarted.save(target, value)
    assert target.read_bytes() == data and len(data) == 271 and not stage.exists()
    assert runner.binding.run_status == 'paused'
    inode = target.stat().st_ino
    restarted.save(target, value)
    assert target.stat().st_ino == inode and restarted.used == 271


def test_can_repair_only_a_provable_old_capture_prefix(tmp_path):
    value = {'raw_utf8': 'x'*256}
    data = rules.canonical(value).encode()
    path = tmp_path/'history-captures'/(hashlib.sha256(data).hexdigest()+'.json')
    path.parent.mkdir()
    path.write_bytes(data[:64])
    budget = HistoryArtifactBudget(tmp_path, maximum_bytes=271, retention_days=30)
    budget.save(path, value)
    assert path.read_bytes() == data and budget.used == 271
    for target, partial in ((path, b'unrelated'), (path.with_name('another.json'), data[:64]),
                            (tmp_path/'history-receipts/confirmed.json', data[:64])):
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(partial)
        with pytest.raises(ValueError, match='EVIDENCE_CHANGED'):
            budget.save(target, value)
        assert target.read_bytes() == partial


def test_full_disk_at_publish_keeps_receipt_private_until_retry(tmp_path, monkeypatch):
    """Flush can succeed before the filesystem rejects the directory update."""
    value = {'stored': True, 'source': 'complete synthetic receipt'}
    receipt = tmp_path/'history-receipts/receipt.json'
    data = rules.canonical(value).encode()
    budget = HistoryArtifactBudget(tmp_path, maximum_bytes=10, retention_days=30)

    def fail_before_publish(src, dst):
        assert Path(src).read_bytes() == data and Path(dst) == receipt
        raise OSError(errno.ENOSPC, 'directory update refused')

    with monkeypatch.context() as m:
        m.setattr(os, 'replace', fail_before_publish)
        with pytest.raises(ValueError, match='CAPACITY_EXCEEDED'):
            budget.save(receipt, value, settlement=True)
    assert not receipt.exists() and not budget.ready
    restarted = HistoryArtifactBudget(tmp_path, maximum_bytes=10, retention_days=30)
    with monkeypatch.context() as m:
        m.setattr(hook_retention.shutil, 'disk_usage', lambda _: NS(free=1))
        restarted.begin_capture(allow_retire=True)
        assert not restarted.ready
        with pytest.raises(ValueError, match='CAPACITY_EXCEEDED'):
            restarted.save(receipt, value, settlement=True)
    restarted.begin_capture(allow_retire=True)
    changed = dict(value, source='another synthetic receipt!')
    assert len(rules.canonical(changed).encode()) == len(data)
    with pytest.raises(ValueError, match='EVIDENCE_CHANGED'):
        restarted.save(receipt, changed, settlement=True)
    restarted.save(receipt, value, settlement=True)
    assert receipt.read_bytes() == data and restarted.used == 0
    assert not list(restarted.staging.rglob('*.part'))
