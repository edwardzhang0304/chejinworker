"""C1 native guard -> durable outcome -> real HTTP/SQLite settlement/recovery.

Only Windows operations, OCR and the Hook peer use synthetic test boundaries.
No customer data, model, notification or physical WeChat action is used.
"""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.task import Task, TaskEvent
from app.models.worker import Worker
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_account_http import client
from chejin_worker_client import storage
from chejin_worker_client.api import ApiError
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from chejin_worker_client.hook_formal_c1 import HookFormalC1
from chejin_worker_client.c1_diagnostics import C1Diagnostics
from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as flow
from apps.wechat_ai_customer_service.tests import test_hook_c1_flow as native_cases


@pytest.fixture
def native_failure(tmp_path):
    case = native_cases.NativeGuardTests(); case.setUp()
    ops = case.ops
    ops.ensure_dpi_awareness_status = lambda: {'per_monitor_aware': True}
    ops.window_dpi_scale = lambda hwnd: 1
    ops.activate_window = Mock(side_effect=lambda *args, **kwargs: setattr(case, 'foreground', 22))
    calls = []
    def factory(prep, guard):
        calls.append(prep['task_id'])
        return flow.NativeUI(ops, 11, 99, tmp_path/'native', guard,
            diagnostics=C1Diagnostics(tmp_path/'native', prep['task_id']))
    yield factory, case, calls
    case.tearDown()


def fresh_dispatcher(rt, task_id):
    fresh = HookFormalRuntime(rt.client, rt.credentials, rt.gateway, rt.prepared, rt.private_root)
    fresh.active_flow_id = task_id
    fresh.active_task_id = task_id
    d = HookBusinessDispatcher(rt.client, rt.private_root, None, None, automatic_transcription_disabled=lambda: True)
    d.runtime = fresh
    return d


def inventory(rt):
    return rt.client.call(rt.credentials, 'POST', f'/workers/{rt.credentials.worker_id}/wechat/native-work',
        {**rt.account, 'retained_flow_id':rt.active_flow_id})


def assert_finished(w, task, rt):
    with SessionLocal() as db:
        saved = db.get(Task, task['id']); worker = db.get(Worker, w['id'])
        assert saved.status == 'failed'
        assert saved.error_code == 'WECHAT_UI_LAYOUT_UNRESOLVED'
        assert saved.failure_step == 'hook_c1_initialize'
        assert worker.run_status == 'faulted'
        assert not worker.inflight_flow_state
        events = list(db.scalars(select(TaskEvent).where(TaskEvent.task_id == task['id'], TaskEvent.event_type == 'failed')))
        assert len(events) == 1
    assert not storage.load_runtime_control().get('inflight_flow_id')
    root = rt.c1.namespace(task['id'])
    assert (root/'ui-started.json').exists()
    assert not (root/'submit-attempt.json').exists()
    assert json.loads((root/'outcome.json').read_text())['initialization_stopped'] is True


def test_popup_before_search_stays_faulted_and_next_task_is_blocked(identity_client, lab, tmp_path, native_failure):
    factory, case, calls = native_failure
    case.gui.EnumWindows = lambda callback, arg: [callback(handle, arg) for handle in (11, 22)]
    case.ops.capture_window_image = Mock(return_value=None)
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    outcome = rt.invite(task, factory)['outcome']
    assert outcome['error_code'] == 'CLOSE_WECHAT_POPUP_FIRST'
    assert outcome['guard_failures'][0]['observed']['blocking_window_details'][0]['hwnd'] == 22
    assert_finished(w, task, rt)
    assert client.post('/api/leads', json={'customer_name':'合成下一位客户', 'phones':['13800000022']}).status_code == 200
    with pytest.raises(ApiError) as blocked:
        rt.client.call(rt.credentials, 'GET', f"/workers/{w['id']}/tasks/pull")
    assert (blocked.value.status_code, blocked.value.code) == (409, 'WORKER_NEW_FLOW_NOT_ALLOWED')
    assert calls == [task['id']]
    case.ops.activate_window.assert_not_called()
    case.ops.win32api.mouse_event.assert_not_called()


def test_native_focus_stop_finishes_then_manual_recovery_accepts_next_customer(identity_client, lab, tmp_path, native_failure):
    factory, case, calls = native_failure
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    result = rt.invite(task, factory)
    assert result['outcome']['error_code'] == 'WINDOW_FOCUS_OR_GEOMETRY_CHANGED'
    assert result['outcome']['guard_failures'][0]['condition'] == 'foreground_changed'
    assert_finished(w, task, rt)
    case.ops.win32api.mouse_event.assert_not_called()
    case.foreground = 11  # Operator restores WeChat; accepting remains manual.
    rt.heartbeat(passive=True)
    response = rt.client.call(rt.credentials, 'POST', f"/workers/{w['id']}/run-status",
        {'client_instance_id':w['instance'], 'run_status':'running', 'recover_from_fault':True})
    assert response['run_status'] == 'running'
    lead = client.post('/api/leads', json={'customer_name':'合成下一位客户', 'phones':['13800000022']})
    assert lead.status_code == 200
    second = rt.client.call(rt.credentials,'GET',f"/workers/{w['id']}/tasks/pull")['task']
    assert second and second['id'] != task['id']
    # Next customer uses the existing controller; no extra invitation retry.
    ui = native_cases.ReplayUI(); ui.kind = 'not_found'
    original = ui.capture
    def capture(name):
        frame = original(name)
        if name == 'lookup':
            for row in frame.rows: row['text'] = row['text'].replace('13800000051','13800000022')
        return frame
    ui.capture = capture
    result2 = rt.invite(second, lambda *args:ui)
    assert result2['outcome']['status'] == 'not_found'
    assert len(calls) == 1


@pytest.mark.parametrize('point', ['before_stop','before_fail','after_fail','before_finish','after_finish'])
def test_native_init_outcome_recovers_after_http_failure_without_repeating_ui(
        identity_client, lab, tmp_path, native_failure, monkeypatch, point):
    factory, case, calls = native_failure
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    real_call = HookFormalClient.call
    suffix = '/run-status' if point == 'before_stop' else '/fail' if 'fail' in point else '/inflight-flow/finish'
    def outage(self, credentials, method, path, body=None, **kwargs):
        if path.endswith(suffix):
            if point.startswith('after'):
                real_call(self, credentials, method, path, body, **kwargs)
            raise ApiError('HOOK_BACKEND_NETWORK_FAILED', 'synthetic interruption', 0)
        return real_call(self, credentials, method, path, body, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient, 'call', outage)
        with pytest.raises(ApiError): rt.invite(task, factory)
    root = rt.c1.namespace(task['id'])
    original_outcome = (root/'outcome.json').read_bytes()
    d = fresh_dispatcher(rt,task['id'])
    if point == 'after_finish':
        # Server accepted finish; replay the original finish receipt idempotently.
        d.runtime.finish(task['id'],task['id'],json.loads((root/'preparation.json').read_text())['lease_fencing_token'])
    else:
        d._recover_invitation(inventory(d.runtime)['inflight_task'])
    assert_finished(w,task,d.runtime)
    assert (root/'outcome.json').read_bytes() == original_outcome
    assert len(calls) == 1
    case.ops.win32api.mouse_event.assert_not_called()


@pytest.mark.parametrize('kind', ['generic_factory','legacy_marker','submit_marker','outcome_write_failed'])
def test_uncertain_or_unpersisted_init_never_becomes_safe_from_absent_submit_file(
        identity_client, lab, tmp_path, native_failure, monkeypatch, kind):
    factory, case, calls = native_failure
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    import chejin_worker_client.hook_formal_c1 as formal
    original_save = formal._save
    def guarded_factory(prep, guard):
        if kind == 'generic_factory':
            raise flow.FlowStop('WINDOW_FOCUS_OR_GEOMETRY_CHANGED')
        if kind == 'submit_marker':
            (rt.c1.namespace(task['id'])/'submit-attempt.json').write_text('{}')
        return factory(prep, guard)
    def failed_save(path,value):
        if path.name == 'outcome.json': raise OSError('synthetic disk failure')
        return original_save(path,value)
    with monkeypatch.context() as patch:
        if kind == 'outcome_write_failed':patch.setattr(formal,'_save',failed_save)
        if kind == 'legacy_marker':
            # Reverse control: original execute_prepared lacks the typed catch.
            import inspect
            text=inspect.getsource(HookFormalC1.execute_prepared)
            import textwrap
            start=text.index('        try:\n            ui=create_ui()')
            end=text.index('        journal=SubmitJournal',start)
            text=text[:start]+'        ui=create_ui()\n'+text[end:]
            namespace=dict(vars(formal));exec(textwrap.dedent(text),namespace)
            patch.setattr(HookFormalC1,'execute_prepared',namespace['execute_prepared'])
        with pytest.raises((flow.FlowStop,ValueError,OSError)):rt.invite(task,guarded_factory)
    root=rt.c1.namespace(task['id'])
    assert not (root/'outcome.json').exists()
    d=fresh_dispatcher(rt,task['id'])
    with pytest.raises(ValueError,match='REQUIRES_ORIGINAL_EVIDENCE'):
        d._recover_invitation(inventory(d.runtime)['inflight_task'])
    with SessionLocal() as db:
        assert db.get(Task,task['id']).status == 'running'
        assert db.get(Worker,w['id']).inflight_flow_state
