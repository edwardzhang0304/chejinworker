"""Real local HTTP/SQLite, production C1 state/receipts; synthetic UI and Feishu.
No real customer, DLL, sales notification, or model call.
"""
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.base import utcnow
from app.models.task import Task, TaskEvent
from app.models.worker import Worker
from app.models.sales import Sales
from app.models.wechat import WechatSessionBinding
from app.models.c3 import Conversation
from app.services import feishu_service, friend_task_notification as notice
from app.services.feishu_adapter import FeishuAdapterError
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_account_http import client
from chejin_worker_client.api import ApiError
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import direct_ui
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI


@pytest.fixture
def sales_notifications(monkeypatch):
    adapter = Mock()
    adapter.lookup_open_id.return_value = 'ou_synthetic_sales'
    monkeypatch.setattr(feishu_service, 'get_feishu_adapter', lambda: adapter)
    return adapter


def events(task_id):
    with SessionLocal() as db:
        return list(db.scalars(select(TaskEvent).where(TaskEvent.task_id == task_id, TaskEvent.event_type == 'failed')))


def assert_terminal(w, task, *, cleanup=False):
    with SessionLocal() as db:
        t = db.get(Task, task['id']); worker = db.get(Worker, w['id'])
        assert t.status == 'failed' and t.error_code == notice.ERROR_CODE
        assert worker.run_status == ('faulted' if cleanup else 'running')
        assert not worker.inflight_flow_state
        assert not list(db.scalars(select(WechatSessionBinding).where(WechatSessionBinding.lead_id == t.lead_id)))
        assert not list(db.scalars(select(Conversation).where(Conversation.lead_id == t.lead_id)))
    assert len(events(task['id'])) == 1


@pytest.mark.parametrize('cleanup', [False, True, 'guard'])
def test_direct_add_fails_notifies_without_binding_and_next_customer_runs(identity_client, lab, tmp_path, sales_notifications, cleanup):
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    ui, native = direct_ui(); ui.cleanup = not cleanup
    if cleanup == 'guard':
        def lost_focus():
            ui.guard_failures = [{'phase':'cleanup', 'operation':'capture:header', 'reason':'foreground_changed'}]
            raise RuntimeError('WINDOW_FOCUS_OR_GEOMETRY_CHANGED')
        ui.clear_search = lost_focus
    result = rt.invite(task, lambda *args: ui)
    assert result['outcome']['status'] == 'direct_friend'
    assert_terminal(w, task, cleanup=cleanup)
    assert sales_notifications.send_text_message.call_count == 1
    recipient, text = sales_notifications.send_text_message.call_args.args
    assert recipient == 'ou_synthetic_sales' and task['id'] in text
    assert '未备注短码、未启用自动回复' in text
    assert 'remark' not in ui.texts
    assert events(task['id'])[0].extra_metadata['notify_status'] == 'succeeded'
    notice.recover_once(adapter=sales_notifications)
    assert sales_notifications.send_text_message.call_count == 1
    if cleanup:
        return
    # Same Worker immediately pulls and completes another real C1 flow.
    lead = client.post('/api/leads', json={'customer_name':'第二位合成客户','phones':['13800000022']})
    assert lead.status_code == 200
    pulled = rt.client.call(rt.credentials, 'GET', f"/workers/{w['id']}/tasks/pull")
    second = pulled['task']; assert second and second['id'] != task['id']
    def factory(prep, guard):
        class UI(ReplayUI):
            def __init__(self): super().__init__(); self.clipboard_field_events=[]
            def capture(self, name):
                guard(); frame=super().capture(name)
                if name == 'lookup':
                    for row in frame.rows: row['text']=row['text'].replace('13800000051',prep['primary_phone'])
                return frame
            def replace(self, frame, text):
                guard(); super().replace(frame,text)
                if frame.name.startswith('fields'):
                    self.clipboard_field_events.append(dict(copy_calls=1,paste_calls=1,clipboard_match=True,completion_guard_passed=True))
        return UI()
    next_result = rt.invite(second, factory)
    assert next_result['settlement']['task']['result_code'] == 'invite_sent'
    assert sales_notifications.send_text_message.call_count == 1


def test_lost_failure_response_recovers_original_task_without_ui_or_repeat_notification(identity_client, lab, tmp_path, sales_notifications, monkeypatch):
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    original = HookFormalClient.call
    def lost_response(self, *args, **kwargs):
        value = original(self, *args, **kwargs)
        if args[2].endswith('/fail'):
            raise ApiError('HOOK_BACKEND_NETWORK_FAILED','synthetic lost response',0)
        return value
    ui, native = direct_ui()
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient, 'call', lost_response)
        with pytest.raises(ApiError): rt.invite(task, lambda *args: ui)
    actions = list(ui.actions)
    fresh = HookFormalRuntime(rt.client, rt.credentials, rt.gateway, rt.prepared, rt.private_root)
    fresh.active_flow_id = task['id']; fresh.active_task_id = task['id']
    inventory = fresh.client.call(fresh.credentials,'POST',f"/workers/{w['id']}/wechat/native-work",fresh.account)
    dispatcher = HookBusinessDispatcher(rt.client, rt.private_root, None, None, automatic_transcription_disabled=lambda:True)
    dispatcher.runtime = fresh
    dispatcher._recover_invitation(inventory['inflight_task'])
    assert_terminal(w, task)
    assert ui.actions == actions
    assert sales_notifications.send_text_message.call_count == 1


@pytest.mark.parametrize('failure', ['missing_recipient','provider_unknown','interrupted_send'])
def test_notification_failure_never_stops_worker_or_resends(identity_client, lab, tmp_path, sales_notifications, failure):
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    if failure == 'missing_recipient':
        with SessionLocal() as db:
            db.scalar(select(Sales).where(Sales.worker_id == w['id'])).feishu_user_id=None; db.commit()
    elif failure == 'provider_unknown':
        sales_notifications.send_text_message.side_effect=FeishuAdapterError('TIMEOUT','synthetic timeout',result_unknown=True)
    ui, _ = direct_ui(); rt.invite(task, lambda *args:ui)
    if failure == 'interrupted_send':
        with SessionLocal() as db:
            event=db.get(TaskEvent, events(task['id'])[0].id)
            event.extra_metadata={'notify_status':'sending','notify_attempted_at':(utcnow()-timedelta(hours=1)).isoformat()}
            db.commit()
    before=sales_notifications.send_text_message.call_count
    notice.recover_once(adapter=sales_notifications)
    notice.recover_once(adapter=sales_notifications)
    assert_terminal(w, task)
    assert sales_notifications.send_text_message.call_count == before
    assert events(task['id'])[0].extra_metadata['notify_status'] == 'failed'


def test_pending_outbox_survives_restart(identity_client, lab, tmp_path, sales_notifications, monkeypatch):
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    ui, _ = direct_ui()
    with monkeypatch.context() as patch:
        patch.setattr(notice,'dispatch',lambda *args, **kwargs:'not_claimed')
        rt.invite(task, lambda *args:ui)
    assert sales_notifications.send_text_message.call_count == 0
    assert events(task['id'])[0].extra_metadata['notify_status'] == 'pending'
    notice.recover_once(adapter=sales_notifications)
    assert sales_notifications.send_text_message.call_count == 1
    assert_terminal(w, task)


@pytest.mark.parametrize('old_startup', [False, True])
def test_real_lifespan_isolates_notification_discovery_and_periodic_recovers_once(
        identity_client, lab, tmp_path, sales_notifications, monkeypatch, caplog, old_startup):
    from fastapi.testclient import TestClient
    from sqlalchemy.exc import OperationalError
    from app import main as app_main
    from app.services import clock_reference, c3_recovery

    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    ui, _ = direct_ui()
    with monkeypatch.context() as patch:
        patch.setattr(notice, 'dispatch', lambda *args, **kwargs: 'not_claimed')
        rt.invite(task, lambda *args: ui)
    assert events(task['id'])[0].extra_metadata['notify_status'] == 'pending'
    original_session = notice.SessionLocal

    class LookupFailure:
        def __enter__(self):
            self.db = original_session()
            return self
        def __exit__(self, *args):
            self.db.close()
        def scalars(self, *args, **kwargs):
            raise OperationalError('synthetic notification lookup', {}, RuntimeError('private-must-not-log'))

    # Preserve real lifespan/initialization/shutdown. Only external clock I/O
    # and automatic thread scheduling are disabled; _run below is production.
    monkeypatch.setattr(clock_reference.ClockReference, 'start', lambda self: None)
    monkeypatch.setattr(clock_reference.ClockReference, 'stop', lambda self: None)
    monkeypatch.setattr(c3_recovery.C3BatchRecoveryLoop, 'start', lambda self: None)
    later_recovery = Mock(wraps=app_main.recover_handoff_notifications)
    monkeypatch.setattr(app_main, 'recover_handoff_notifications', later_recovery)
    application = app_main.create_app()
    with monkeypatch.context() as fault:
        fault.setattr(notice, 'SessionLocal', LookupFailure)
        if old_startup:
            # Reverse control: the pre-fix direct invocation must abort startup.
            fault.setattr(app_main, '_run_recovery_stage', lambda stage, recover: recover())
            with pytest.raises(OperationalError):
                with TestClient(application):
                    pytest.fail('old startup unexpectedly succeeded')
            assert not hasattr(application.state, 'c3_batch_recovery')
            later_recovery.assert_not_called()
        else:
            with TestClient(application) as running:
                assert running.get('/healthz').status_code == 200
                later_recovery.assert_called_once()
                loop = application.state.c3_batch_recovery
                after = Mock(wraps=c3_recovery.recover_stale_reply_sends_once)
                fault.setattr(c3_recovery, 'recover_stale_reply_sends_once', after)
                # One actual periodic pass under the same discovery fault:
                # later stages still run and the pending row remains untouched.
                fault.setattr(loop._stop_event, 'wait', lambda timeout: loop._stop_event.set())
                loop._run()
                after.assert_called_once()
                assert events(task['id'])[0].extra_metadata['notify_status'] == 'pending'
            assert loop._stop_event.is_set()
            assert 'friend_task_notifications' in caplog.text and 'OperationalError' in caplog.text
            assert 'private-must-not-log' not in caplog.text
    assert sales_notifications.send_text_message.call_count == 0
    if old_startup:
        return
    # Restored DB, same production periodic entry, no manual dispatch shortcut.
    for _ in range(2):
        loop._stop_event.clear()
        with monkeypatch.context() as scheduling:
            scheduling.setattr(loop._stop_event, 'wait', lambda timeout: loop._stop_event.set())
            loop._run()
    assert sales_notifications.send_text_message.call_count == 1
    assert events(task['id'])[0].extra_metadata['notify_status'] == 'succeeded'
    assert_terminal(w, task)
    # Healthy startup is also exercised after recovery and must not resend.
    with TestClient(app_main.create_app()) as healthy:
        assert healthy.get('/healthz').status_code == 200
    assert sales_notifications.send_text_message.call_count == 1


def test_real_lifespan_and_periodic_never_resend_interrupted_notification(
        identity_client, lab, tmp_path, sales_notifications, monkeypatch):
    from fastapi.testclient import TestClient
    from app import main as app_main
    from app.services import clock_reference, c3_recovery
    from test_notification_recovery_boundaries import database_fault

    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    ui, _ = direct_ui()
    # Fail persistence after the provider call, using the real producer/claim.
    # This leaves a real durable sending record, not a fabricated outbox item.
    with database_fault(lambda sql, params: sql.startswith('update task_events')
                        and any(isinstance(p, str) and '"notify_status": "succeeded"' in p for p in params)):
        rt.invite(task, lambda *args: ui)
    event = events(task['id'])[0]
    assert event.extra_metadata['notify_status'] == 'sending'
    assert sales_notifications.send_text_message.call_count == 1
    monkeypatch.setattr(clock_reference.ClockReference, 'start', lambda self: None)
    monkeypatch.setattr(clock_reference.ClockReference, 'stop', lambda self: None)
    monkeypatch.setattr(c3_recovery.C3BatchRecoveryLoop, 'start', lambda self: None)
    with TestClient(app_main.create_app()) as healthy:
        assert healthy.get('/healthz').status_code == 200
    assert events(task['id'])[0].extra_metadata['notify_status'] == 'sending'
    later = utcnow()+timedelta(hours=1)
    monkeypatch.setattr(notice, 'utcnow', lambda: later)
    application = app_main.create_app()
    with TestClient(application) as healthy:
        assert healthy.get('/healthz').status_code == 200
        loop = application.state.c3_batch_recovery
        monkeypatch.setattr(loop._stop_event, 'wait', lambda timeout: loop._stop_event.set())
        loop._run()
    saved = events(task['id'])[0].extra_metadata
    assert saved['notify_status'] == 'failed'
    assert saved['notify_error_code'] == 'FEISHU_NOTIFY_RESULT_UNKNOWN'
    assert sales_notifications.send_text_message.call_count == 1
    assert_terminal(w, task)
