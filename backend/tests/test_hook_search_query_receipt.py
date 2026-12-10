"""Query failure through production HTTP settlement and restart, no real WeChat."""
import json
from pathlib import Path

import pytest
from app.core.database import SessionLocal
from app.models.task import Task
from app.models.worker import Worker
from test_hook_fault_recovery_http import (clean, local_storage, runtime_for, identity_client, lab, client)
from chejin_worker_client import storage
from chejin_worker_client.api import ApiError
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI


def query_ui(prep, guard, *, cleanup=True, fail=True):
    class UI(ReplayUI):
        def guard(self, *args):
            guard()
            super().guard(*args)
        def capture(self, label):
            frame = super().capture(label)
            if label == 'lookup':
                for row in frame.rows:
                    row['text'] = row['text'].replace('13800000051', ('Q' if fail else '') + prep['primary_phone'])
            return frame
    ui = UI()
    ui.cleanup = cleanup
    ui.kind = 'not_found'
    return ui


def test_legacy_query_readback_failure_still_allows_reassignment(identity_client, lab, tmp_path, monkeypatch):
    from test_contact_settlement_projection import facts
    _, task, rt = runtime_for(identity_client, lab, tmp_path)
    call = HookFormalClient.call

    def legacy_receipt(self, credentials, method, path, payload=None, **kwargs):
        if path.endswith("/fail"):
            assert payload["error_code"] == "SEARCH_QUERY_UNCONFIRMED"
            step, = payload["search_steps"]
            assert step["result"] == "stopped_before_lookup"
            payload = {**payload, "search_steps": [{**step, "result": "stopped"}]}
        return call(self, credentials, method, path, payload, **kwargs)

    monkeypatch.setattr(HookFormalClient, "call", legacy_receipt)
    rt.invite(task, lambda prep, guard: query_ui(prep, guard))
    decision = facts(task["business_object"]["lead"]["id"])
    assert decision["progress"] == "发送失败" and decision["eligible"]


@pytest.mark.parametrize('cleanup', [True, False])
def test_query_failure_settles_original_and_only_unsafe_cleanup_stops_all(identity_client, lab, tmp_path, cleanup):
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    seen = []
    def factory(prep, guard):
        ui = query_ui(prep, guard, cleanup=cleanup)
        seen.append(ui)
        return ui
    result = rt.invite(task, factory)
    out = result['outcome']
    assert out['error_code'] == 'SEARCH_QUERY_UNCONFIRMED'
    assert not out['submit_attempted']
    assert 'network_lookup' not in seen[0].actions
    assert out['cleanup'] == ('search_empty_verified' if cleanup else 'failed_preserve_business_outcome')
    root = rt.c1.namespace(task['id'])
    before = (root/'outcome.json').read_bytes()
    assert not (root/'submit-attempt.json').exists()
    assert not storage.load_runtime_control()['inflight_flow_id']
    with SessionLocal() as db:
        assert db.get(Task, task['id']).status == 'failed'
        assert db.get(Task, task['id']).error_code == ('SEARCH_QUERY_UNCONFIRMED' if cleanup else 'WECHAT_UI_LAYOUT_UNRESOLVED')
        worker = db.get(Worker, w['id'])
        assert worker.run_status == ('running' if cleanup else 'faulted')
        assert not worker.inflight_flow_state
    if cleanup:
        created = client.post('/api/leads', json={'customer_name':'Synthetic next query', 'phones':['13800000022']})
        assert created.status_code == 200, created.text
        pulled = client.get(f"/api/workers/{w['id']}/tasks/pull", headers={
            'X-Worker-Token': w['worker_token'], 'X-Client-Instance-Id': w['instance']})
        next_task = pulled.json()['data']['task']
        assert next_task and next_task['id'] != task['id']
        rt.invite(next_task, lambda prep, guard: query_ui(prep, guard, fail=False))
        with SessionLocal() as db:
            assert db.get(Task, next_task['id']).error_code == 'PHONE_NOT_FOUND'
            assert db.get(Worker, w['id']).run_status == 'running'
            assert not db.get(Worker, w['id']).inflight_flow_state
    assert (root/'outcome.json').read_bytes() == before
    assert len(seen) == 1


@pytest.mark.parametrize('lost_after_commit', [False, True])
def test_query_failure_lost_receipt_restarts_without_ui_or_automatic_resume(identity_client, lab, tmp_path, monkeypatch, lost_after_commit):
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    call = HookFormalClient.call
    def disconnected(self, credentials, method, path, body=None, **kwargs):
        if path.endswith('/fail'):
            if lost_after_commit: call(self, credentials, method, path, body, **kwargs)
            raise ApiError('HOOK_BACKEND_NETWORK_FAILED', 'controlled lost receipt', 0)
        return call(self, credentials, method, path, body, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient, 'call', disconnected)
        with pytest.raises(ApiError): rt.invite(task, query_ui)
    assert storage.load_runtime_control()['inflight_flow_id'] == task['id']
    root = rt.c1.namespace(task['id'])
    before = {p.name:p.read_bytes() for p in root.iterdir() if p.is_file()}
    rt.c1_results.set_run_status('paused')
    fresh = HookFormalRuntime(rt.client, rt.credentials, rt.gateway, rt.prepared, rt.private_root)
    fresh.active_flow_id = fresh.active_task_id = task['id']
    inventory = fresh.client.call(fresh.credentials, 'POST', f"/workers/{w['id']}/wechat/native-work",
        {**fresh.account, 'retained_flow_id':task['id']})
    d = HookBusinessDispatcher(rt.client, rt.private_root, None, None, automatic_transcription_disabled=lambda:True)
    d.runtime = fresh
    monkeypatch.setattr(fresh.c1, 'execute_prepared', lambda *a, **kw:pytest.fail('recovery reopened UI'))
    d._recover_invitation(inventory['inflight_task'])
    with SessionLocal() as db:
        assert db.get(Task, task['id']).error_code == 'SEARCH_QUERY_UNCONFIRMED'
        assert db.get(Worker, w['id']).run_status == 'paused'
        assert not db.get(Worker, w['id']).inflight_flow_state
    assert not storage.load_runtime_control()['inflight_flow_id']
    assert all((root/name).read_bytes() == value for name,value in before.items())
    assert not (root/'submit-attempt.json').exists()


@pytest.mark.parametrize("replaced", [False, True])
def test_lookup_notice_settles_original_and_checks_next_task(identity_client, lab, tmp_path, replaced):
    from types import SimpleNamespace
    from PIL import Image, ImageDraw
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as flow

    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    clicks = []

    def factory(prep, guard):
        ui = query_ui(prep, guard, fail=False)
        capture, click, cleanup = ui.capture, ui.click, ui.clear_search
        image = Image.new('RGB', (260, 163), 'white')
        ImageDraw.Draw(image).rectangle((80, 106, 180, 138), fill=(243, 243, 243))
        popup = 22
        ui.main = 11
        ui.lookup_visible_windows = {ui.main}
        ui.card_hwnd = popup
        ui.identity_guard = guard
        gui = SimpleNamespace(GetClassName=lambda h: 'SyntheticNotice', IsWindow=lambda h: h == ui.current,
                              IsWindowVisible=lambda h: h == ui.current)
        ui.ops = SimpleNamespace(win32gui=gui)
        ui.dismiss_not_found_popup = flow.NativeUI.dismiss_not_found_popup.__get__(ui)

        def observe(label):
            if label not in ('card', 'not_found_notice'):
                return capture(label)
            message = '无法找到该用户，请检查你填写的账号是否正确。'
            if replaced and label == 'not_found_notice':
                message = '操作频繁，请稍后再试。'
            rows = [dict(text=message, confidence=.99, left=15, top=32, right=245, bottom=68),
                    dict(text='确定', confidence=.99, left=113, top=115, right=145, bottom=132)]
            return flow.Frame(image, rows, label, popup)

        def operate(frame, target, action):
            if action == 'network_lookup':
                ui.lookup_click_completed = True
                ui.current = popup
            if action == 'dismiss_not_found_notice':
                assert ui.current == popup and target['point'] == [129, 123]
                clicks.append(action)
                ui.current = ui.main
            click(frame, target, action)

        def clear():
            assert ui.current == ui.main
            clicks.append('cleanup')
            cleanup()

        ui.capture = observe
        ui.click = operate
        ui.clear_search = clear
        return ui

    rt.invite(task, factory)
    assert clicks == ([] if replaced else ['dismiss_not_found_notice', 'cleanup'])
    with SessionLocal() as db:
        record = db.get(Task, task['id'])
        assert record.status == 'failed' and record.error_code == 'PHONE_NOT_FOUND'
        assert db.get(Worker, w['id']).run_status == ('faulted' if replaced else 'running')
    if not replaced:
        created = client.post('/api/leads', json={'customer_name': 'Synthetic next lookup', 'phones': ['13800000022']})
        assert created.status_code == 200
        next_task = client.get(f"/api/workers/{w['id']}/tasks/pull", headers={
            'X-Worker-Token': w['worker_token'], 'X-Client-Instance-Id': w['instance']}).json()['data']['task']
        assert next_task and next_task['id'] != task['id']
