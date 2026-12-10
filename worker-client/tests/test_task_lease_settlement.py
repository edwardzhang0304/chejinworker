"""Real threads at renewal/terminal boundaries, without external services."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

import pytest
from chejin_worker_client.api import ApiError
from chejin_worker_client.models import Binding, Task
from chejin_worker_client.task_runner import TaskLeaseGuard
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime


@pytest.fixture
def lease(monkeypatch):
    logs = []
    monkeypatch.setattr('chejin_worker_client.task_runner.append_log', lambda *a, **kw: logs.append((a, kw)))
    task = Task(id='synthetic-task', task_type='chat_reply', status='running', lease_fencing_token=7,
                lease_expires_at=(datetime.now(timezone.utc)+timedelta(seconds=90)).isoformat())
    def renew(*a, **kw):
        return task
    guard = TaskLeaseGuard(api=SimpleNamespace(renew_task_lease=renew),
        binding=Binding('worker', 'token', 'instance', 'running'), task=task, current_step=lambda:'send_confirm')
    runtime = HookFormalRuntime.__new__(HookFormalRuntime)
    runtime._task_lease_guard = guard
    return guard, runtime, logs


def terminal(guard, **updates):
    return {'task': {'id':guard.task.id, 'status':'completed', 'lease_fencing_token':7, **updates}}


def test_terminal_response_excludes_waiting_renewal_and_future_physical_work(lease):
    guard, runtime, logs = lease
    committed, release, renewing = Event(), Event(), Event()
    calls = []
    guard.api.renew_task_lease = lambda *a, **kw: calls.append('renew')
    def settle():
        committed.set()
        assert release.wait(5)
        return terminal(guard)
    def renew():
        renewing.set()
        return guard._renew_once()
    with ThreadPoolExecutor(max_workers=2) as pool:
        closing = pool.submit(runtime.settle_task, guard.task.id, settle)
        try:
            assert committed.wait(5)
            pending = pool.submit(renew)
            assert renewing.wait(5)
            assert not pending.done()
        finally:
            release.set()
        assert closing.result(5)['task']['status'] == 'completed'
        assert pending.result(5) is False
    assert guard.terminal_event.is_set() and guard.cancel_requested()
    assert guard.error_code is None and not guard.lost_event.is_set()
    assert calls == [] and logs == []


def test_inflight_renewal_finishes_before_terminal_request(lease):
    guard, runtime, logs = lease
    entered, release, settling = Event(), Event(), Event()
    calls = []
    def renew(*a, **kw):
        entered.set()
        assert release.wait(5)
        calls.append('renew')
        return guard.task
    guard.api.renew_task_lease = renew
    def settle():
        settling.set()
        return runtime.settle_task(guard.task.id, lambda: (calls.append('settle') or terminal(guard)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        renewing = pool.submit(guard._renew_once)
        try:
            assert entered.wait(5)
            closing = pool.submit(settle)
            assert settling.wait(5)
            assert calls == []
        finally:
            release.set()
        assert renewing.result(5)
        closing.result(5)
    assert calls == ['renew', 'settle'] and not logs
    assert guard._renew_once() is False and guard.error_code is None


@pytest.mark.parametrize('updates', [{'id':'other-task'}, {'lease_fencing_token':8}, {'status':'running'}, {'status':'unknown'}])
def test_unconfirmed_terminal_response_does_not_retire_lease(lease, updates):
    guard, runtime, logs = lease
    runtime.settle_task(guard.task.id, lambda: terminal(guard, **updates))
    assert not guard.terminal_event.is_set()
    assert guard._renew_once() and not guard.cancel_requested()


@pytest.mark.parametrize('code', ['TASK_LEASE_NOT_RUNNING', 'TASK_LEASE_EXPIRED', 'TASK_LEASE_FENCING_STALE'])
def test_real_lease_loss_and_unconfirmed_settlement_still_stop_actions(lease, code):
    guard, runtime, logs = lease
    def lost_response():
        raise TimeoutError('synthetic lost terminal response')
    with pytest.raises(TimeoutError):
        runtime.settle_task(guard.task.id, lost_response)
    assert not guard.terminal_event.is_set()
    def reject(*a, **kw):
        raise ApiError(code, 'synthetic authoritative rejection', 409)
    guard.api.renew_task_lease = reject
    assert not guard._renew_once() and guard.cancel_requested()
    assert guard.error_code == code
    assert len(logs) == 1 and logs[0][0][1] == 'task_lease_renew_failed'


def test_settlement_cannot_hide_prior_loss_or_target_another_task(lease):
    guard, runtime, logs = lease
    with pytest.raises(ValueError, match='IDENTITY_MISMATCH'):
        runtime.settle_task('other-task', lambda: pytest.fail('must not call backend'))
    guard._mark_lost('TASK_LEASE_FENCING_STALE', 'synthetic')
    runtime.settle_task(guard.task.id, lambda: terminal(guard))
    assert guard.cancel_requested() and guard.lost_event.is_set()
    assert guard.error_code == 'TASK_LEASE_FENCING_STALE' and len(logs) == 1


def test_physical_cancel_guard_does_not_wait_for_renewal_http(lease):
    guard, runtime, logs = lease
    entered, release = Event(), Event()
    def renew(*a, **kw):
        entered.set()
        assert release.wait(5)
        return guard.task
    guard.api.renew_task_lease = renew
    with ThreadPoolExecutor(max_workers=2) as pool:
        renewing = pool.submit(guard._renew_once)
        try:
            assert entered.wait(5)
            assert pool.submit(guard.cancel_requested).result(timeout=1) is False
        finally:
            release.set()
        assert renewing.result(5)
    assert not logs
