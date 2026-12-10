"""Terminal HTTP commit races a real renewal thread; original runtime end-to-end."""
from threading import Event
import pytest
from sqlalchemy import select
from conftest import authenticated_admin_dependency
from test_hook_send_health_race import scenario, case, clean, identity_client, lab
from test_hook_interleaved_reply import append_customer, finish_new_turn
from test_hook_customer_refusal_closure import HookFormalClient, human_takeover
from test_hook_fault_recovery_http import runtime_for
from test_hook_direct_friend_http import sales_notifications
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI
from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import direct_ui
from app.core.database import SessionLocal
from app.models.task import Task
from app.models.worker import Worker
from app.models.c3 import SentAck
from chejin_worker_client.task_runner import TaskLeaseGuard
from chejin_worker_client import storage


def install_renewal_at_commit(monkeypatch):
    committed, attempting, finished = Event(), Event(), Event()
    observed = []
    calls_after_commit = []
    original_call = HookFormalClient.call
    guards = []
    def scheduled(guard):
        guards.append(guard)
        if committed.wait(10):
            attempting.set()
            try:
                observed.append((guard._renew_once(), guard.error_code, guard.terminal_event.is_set()
                    if hasattr(guard,'terminal_event') else False))
            finally:
                finished.set()
    def call(client, credentials, method, path, body=None, **kwargs):
        if committed.is_set() and path.endswith('/lease/renew'):
            calls_after_commit.append(path)
        result = original_call(client, credentials, method, path, body, **kwargs)
        if any(path.endswith(suffix) for suffix in ('/settle','/not-triggered','/fail','/submitted','/native-recovery')):
            committed.set()
            assert attempting.wait(10)
        return result
    monkeypatch.setattr(TaskLeaseGuard, '_renew_loop', scheduled)
    monkeypatch.setattr(HookFormalClient, 'call', call)
    return committed, finished, observed, calls_after_commit, guards


@pytest.fixture
def renewal_at_commit(monkeypatch):
    return install_renewal_at_commit(monkeypatch)


def assert_clean_completion(probe, task_id):
    committed, finished, observed, calls, guards = probe
    assert committed.is_set() and finished.wait(10)
    assert observed == [(False, None, True)]
    assert not calls
    assert not guards[0].lost_event.is_set()
    assert not [row for row in storage.read_logs() if row.get('event')=='task_lease_renew_failed'
                and row.get('task_id')==task_id]


@pytest.mark.parametrize('question', ['好，你帮我确认', '麻烦再核实一下看车时间'])
def test_completed_reply_retires_renewal_and_next_input_is_answered_once(scenario, monkeypatch, question):
    c = scenario
    # Patch is scoped to the first task: the next customer input runs the normal scheduler/lease loop.
    with monkeypatch.context() as patch:
        probe = install_renewal_at_commit(patch)
        assert c.rt.reply_once(c.binding, c.data, history=c.history)['status']=='sent'
        assert_clean_completion(probe, c.data['task']['id'])
    with SessionLocal() as db:
        assert db.get(Task, c.data['task']['id']).status=='completed'
        assert db.get(Worker, c.w['id']).run_status=='running'
        assert len(list(db.scalars(select(SentAck))))==1
    append_customer(c,question,callback=True)
    finish_new_turn(c,[question])
    assert sum(r[0]=='/SendTextMsg' for r in c.server.requests)==2


def test_no_trigger_settlement_also_retires_renewal(scenario, monkeypatch, renewal_at_commit):
    c=scenario
    original=c.rt.barrier
    def takeover(binding):
        human_takeover(c)
        return original(binding)
    monkeypatch.setattr(c.rt,'barrier',takeover)
    result=c.rt.reply_once(c.binding,c.data,history=c.history)
    assert result['status']=='not_triggered'
    assert_clean_completion(renewal_at_commit,c.data['task']['id'])
    assert not [r for r in c.server.requests if r[0]=='/SendTextMsg']
    with SessionLocal() as db:
        assert db.get(Worker,c.w['id']).run_status=='running'


@pytest.mark.parametrize('kind', ['submitted','direct_friend'])
def test_friend_result_retires_renewal_without_stopping_worker(identity_client,lab,tmp_path,
        sales_notifications,renewal_at_commit,kind):
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    def factory(prep,guard):
        if kind=='direct_friend':return direct_ui()[0]
        class UI(ReplayUI):
            def __init__(self):super().__init__();self.clipboard_field_events=[]
            def capture(self,name):
                guard();return super().capture(name)
            def replace(self,frame,text):
                guard();super().replace(frame,text)
                if frame.name.startswith('fields'):
                    self.clipboard_field_events.append(dict(copy_calls=1,paste_calls=1,clipboard_match=True,completion_guard_passed=True))
        return UI()
    rt.invite(task,factory)
    assert_clean_completion(renewal_at_commit,task['id'])
    with SessionLocal() as db:
        assert db.get(Task,task['id']).status==('completed' if kind=='submitted' else 'failed')
        worker=db.get(Worker,w['id'])
        assert worker.run_status=='running' and not worker.inflight_flow_state
    assert sales_notifications.send_text_message.call_count==(1 if kind=='direct_friend' else 0)


def test_refused_send_claim_closes_without_late_renewal(scenario, monkeypatch, renewal_at_commit):
    c=scenario
    original=HookFormalClient.native_send_claim
    def refuse(client,*args, **kwargs):
        human_takeover(c)
        return original(client,*args, **kwargs)
    monkeypatch.setattr(HookFormalClient,'native_send_claim',refuse)
    result=c.rt.reply_once(c.binding,c.data,history=c.history)
    assert result['status']=='not_triggered'
    assert_clean_completion(renewal_at_commit,c.data['task']['id'])
    assert not [r for r in c.server.requests if r[0]=='/SendTextMsg']
    with SessionLocal() as db:
        worker=db.get(Worker,c.w['id'])
        assert worker.run_status=='running' and not worker.inflight_flow_state
