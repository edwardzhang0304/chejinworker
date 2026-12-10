"""Production flow/HTTP/SQLite/recovery with lookup -> chat native fixtures.

Feishu and Windows are simulated. No real recipient, model or customer send.
"""
import threading
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.wechat import WechatSessionBinding
from app.models.c3 import Conversation
from app.services import friend_task_notification as notice
from app.services.feishu_adapter import FeishuAdapterError
from chejin_worker_client import storage
from chejin_worker_client.api import ApiError
from chejin_worker_client.models import Binding
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_account_http import client
from test_hook_direct_friend_http import sales_notifications, events
from test_hook_existing_friend_http import saved_task
from apps.wechat_ai_customer_service.tests.test_hook_lookup_chat import LookupChatUI, icon_chat_frame
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI


def next_customer(rt,w,previous):
    assert client.post('/api/leads',json={'customer_name':'下一位合成客户','phones':['13800000022']}).status_code==200
    task=rt.client.call(rt.credentials,'GET',f"/workers/{w['id']}/tasks/pull")['task']
    assert task and task['id']!=previous
    def factory(prep,guard):
        class UI(ReplayUI):
            def __init__(self):
                super().__init__();self.clipboard_field_events=[]
                for r in self.frames['lookup'].rows:
                    r['text']=r['text'].replace('13800000051',prep['primary_phone'])
            def replace(self,frame,text):
                guard();super().replace(frame,text)
                if frame.name.startswith('fields'):
                    self.clipboard_field_events.append(dict(copy_calls=1,paste_calls=1,
                        clipboard_match=True,completion_guard_passed=True))
        return UI()
    result=rt.invite(task,factory)
    assert result['settlement']['task']['result_code']=='invite_sent'
    assert saved_task(w,task)[3:] == ('running',{})


def assert_failed_locally(w,task,rt,ui,sales_notifications):
    assert saved_task(w,task)==('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED','running',{})
    assert not storage.load_runtime_control().get('inflight_flow_id')
    assert not storage.load_runtime_control().get('pause_requested')
    assert ui.actions==['focus_main_search','network_lookup','search_cleanup']
    assert 'remark' not in ui.texts
    assert not (rt.c1.namespace(task['id'])/'submit-attempt.json').exists()
    assert len(events(task['id']))==1
    assert sales_notifications.send_text_message.call_count==1
    with SessionLocal() as db:
        assert not list(db.scalars(select(WechatSessionBinding)))
        assert not list(db.scalars(select(Conversation)))


@pytest.mark.parametrize('history',[True,False])
def test_lookup_chat_fails_only_task_and_next_invitation_completes(identity_client,lab,tmp_path,sales_notifications,history):
    from test_contact_settlement_projection import facts
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=LookupChatUI(history=history)
    result=rt.invite(task,lambda *args:ui)
    assert result['outcome']['existing_friend_observation']['basis']=='network_lookup_opened_chat'
    assert_failed_locally(w,task,rt,ui,sales_notifications)
    invitation = facts(task['business_object']['lead']['id'])
    assert invitation['progress'] == '好友身份待核对' and invitation['eligible']
    recipient,text=sales_notifications.send_text_message.call_args.args
    assert recipient=='ou_synthetic_sales' and '未改备注、未新增自动回复托管' in text
    next_customer(rt,w,task['id'])
    notice.recover_once(adapter=sales_notifications)
    assert sales_notifications.send_text_message.call_count==1


def test_icon_nickname_lookup_notifies_once_and_finishes_next_customer(
        identity_client, lab, tmp_path, sales_notifications):
    worker, task, runtime = runtime_for(identity_client, lab, tmp_path)
    ui = LookupChatUI(history=False)
    ui.chat = icon_chat_frame()
    result = runtime.invite(task, lambda *args: ui)
    assert result['outcome']['cleanup'] == 'search_empty_verified'
    assert_failed_locally(worker, task, runtime, ui, sales_notifications)
    next_customer(runtime, worker, task['id'])
    notice.recover_once(adapter=sales_notifications)
    assert sales_notifications.send_text_message.call_count == 1


@pytest.mark.parametrize('endpoint',['/fail','/inflight-flow/finish'])
def test_lost_response_restart_replays_only_receipt(identity_client,lab,tmp_path,sales_notifications,monkeypatch,endpoint):
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=LookupChatUI();original=HookFormalClient.call
    def lose(self,*args,**kwargs):
        value=original(self,*args,**kwargs)
        if args[2].endswith(endpoint):raise ApiError('HOOK_BACKEND_NETWORK_FAILED','synthetic lost response',0)
        return value
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient,'call',lose)
        with pytest.raises(ApiError):rt.invite(task,lambda *args:ui)
    actions=list(ui.actions);root=rt.c1.namespace(task['id']);evidence=(root/'outcome.json').read_bytes()
    fresh=HookFormalRuntime(rt.client,rt.credentials,rt.gateway,rt.prepared,rt.private_root)
    fresh.prepared.account=fresh.heartbeat(passive=True)
    runner=SimpleNamespace(binding=Binding(w['id'],w['worker_token'],w['instance'],'running'),
        stop_event=threading.Event(),api=SimpleNamespace(),current_task=None)
    services=SimpleNamespace(connection=SimpleNamespace(prepared=fresh.prepared,gateway=fresh.gateway),
        _credentials=fresh.credentials,startup_window_ready_for=lambda _:False)
    dispatcher=HookBusinessDispatcher(rt.client,rt.private_root,None,None,automatic_transcription_disabled=lambda:True)
    dispatcher.runtime=fresh
    dispatcher.tick(runner,services)
    assert ui.actions==actions and (root/'outcome.json').read_bytes()==evidence
    assert_failed_locally(w,task,fresh,ui,sales_notifications)
    del fresh.lifecycle_runner
    next_customer(fresh,w,task['id'])
    notice.recover_once(adapter=sales_notifications)
    assert sales_notifications.send_text_message.call_count==1


@pytest.mark.parametrize('case',['old_classifier','query_retained','cleanup','capture','wrong_query_proof'])
def test_real_faults_and_unproven_result_still_stop(identity_client,lab,tmp_path,sales_notifications,case,monkeypatch):
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as f
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=LookupChatUI()
    if case=='old_classifier':ui.existing_chat_after_lookup=lambda card:(card,None)
    elif case=='query_retained':ui.retained_query=True
    elif case=='cleanup':ui.cleanup=False
    elif case=='capture':ui.native.capture=Mock(side_effect=f.FlowStop('ROI_CAPTURE_FAILED'))
    elif case=='wrong_query_proof':
        observe=ui.existing_chat_after_lookup
        def wrong(card):
            current, observation=observe(card)
            return current, {**observation,'query_sha256':'a'*64}
        ui.existing_chat_after_lookup=wrong
    rt.invite(task,lambda *args:ui)
    state=saved_task(w,task)
    assert state[0]=='failed' and state[3:] == ('faulted',{})
    assert state[2]==('EXISTING_FRIEND_IDENTITY_UNCONFIRMED' if case=='cleanup' else 'WECHAT_UI_LAYOUT_UNRESOLVED')
    assert sales_notifications.send_text_message.call_count==(1 if case=='cleanup' else 0)


def test_unknown_notice_not_repeated_or_stopping_worker(identity_client,lab,tmp_path,sales_notifications):
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    sales_notifications.send_text_message.side_effect=FeishuAdapterError('TIMEOUT','synthetic',result_unknown=True)
    ui=LookupChatUI();rt.invite(task,lambda *args:ui)
    assert_failed_locally(w,task,rt,ui,sales_notifications)
    notice.recover_once(adapter=sales_notifications)
    assert sales_notifications.send_text_message.call_count==1
    next_customer(rt,w,task['id'])


def test_operator_pause_during_lookup_is_not_resumed_by_cleanup(identity_client,lab,tmp_path,sales_notifications):
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=LookupChatUI();cleanup=ui.clear_search
    def pause():
        rt.client.call(rt.credentials,'POST',f"/workers/{w['id']}/run-status",
            {'client_instance_id':rt.credentials.client_instance_id,'run_status':'paused'})
        storage.save_binding(Binding(w['id'],w['worker_token'],w['instance'],'paused'))
        storage.request_runtime_pause();cleanup()
    ui.clear_search=pause
    rt.invite(task,lambda *args:ui)
    assert saved_task(w,task)==('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED','paused',{})
    assert storage.load_runtime_control()['pause_requested']
    assert sales_notifications.send_text_message.call_count==1
    with pytest.raises(ApiError) as exc:
        rt.client.call(rt.credentials,'GET',f"/workers/{w['id']}/tasks/pull")
    assert exc.value.code=='WORKER_NEW_FLOW_NOT_ALLOWED'
