"""C1 real identity verifier -> HTTP settlement -> finish -> next customer.
Synthetic native/OCR/Hook and Feishu only; no production data or network.
"""
from unittest.mock import Mock
from uuid import uuid4
import pytest
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models.audit import OperationLog
from app.models.lead import LeadAssignment
from app.models.sales import Sales
from app.models.task import Task, TaskEvidence
from app.models.worker import Worker
from app.services import friend_task_notification as notice
from chejin_worker_client import storage
from chejin_worker_client.api import ApiError
from chejin_worker_client.models import Binding
from chejin_worker_client.hook_formal_client import HookFormalClient
from chejin_worker_client.hook_formal_runtime import HookFormalRuntime
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_account_http import client, worker
from test_hook_direct_friend_http import sales_notifications, events
from apps.wechat_ai_customer_service.tests.test_hook_existing_friend import ExistingFriendUI
from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import direct_ui


def saved_task(w, task):
    with SessionLocal() as db:
        t = db.get(Task, task['id']); worker=db.get(Worker,w['id'])
        return t.status,t.result_code,t.error_code,worker.run_status,worker.inflight_flow_state


def assert_next_customer(rt, w, previous_id):
    assert client.post('/api/leads',json={'customer_name':'下一位合成客户','phones':['13800000022']}).status_code == 200
    second = rt.client.call(rt.credentials,'GET',f"/workers/{w['id']}/tasks/pull")['task']
    assert second and second['id'] != previous_id
    result = rt.invite(second,lambda prep,guard:ExistingFriendUI(phone=prep['primary_phone']))
    assert result['settlement']['result_code'] == 'already_friend'
    assert saved_task(w,second)[:4] == ('completed','already_friend',None,'running')
    assert not saved_task(w,second)[4]


@pytest.mark.parametrize('match', [True,False])
def test_real_verifier_settles_and_next_customer_runs(identity_client,lab,tmp_path,sales_notifications,match):
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=ExistingFriendUI(title=None if match else '其他客户')
    result=rt.invite(task,lambda *args:ui)
    state=saved_task(w,task)
    assert state[:4] == (('completed','already_friend',None,'running') if match else
        ('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED','running'))
    assert not state[4]
    assert not storage.load_runtime_control().get('inflight_flow_id')
    root=rt.c1.namespace(task['id'])
    original=(root/'outcome.json').read_bytes()
    assert not (root/'submit-attempt.json').exists()
    assert ui.actions == ['focus_main_search','network_lookup','open_existing_chat','search_cleanup']
    assert ui.captures.count('chat_header') == 1
    assert sales_notifications.send_text_message.call_count == (0 if match else 1)
    assert_next_customer(rt,w,task['id'])
    assert (root/'outcome.json').read_bytes() == original
    notice.recover_once(adapter=sales_notifications)
    assert sales_notifications.send_text_message.call_count == (0 if match else 1)


@pytest.mark.parametrize('case',['identity_cleanup','capture','open_chat'])
def test_real_device_failures_still_stop(identity_client,lab,tmp_path,sales_notifications,case):
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr import hook_c1_flow as f
    from test_contact_settlement_projection import facts
    from test_phase3_operations import data
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=ExistingFriendUI(title='其他客户');ui.cleanup = case != 'identity_cleanup'
    if case == 'capture':ui.native.capture=Mock(side_effect=f.FlowStop('ROI_CAPTURE_FAILED'))
    if case == 'open_chat':ui.fail='open_existing_chat'
    outcome=rt.invite(task,lambda *args:ui)['outcome']
    state=saved_task(w,task)
    assert state[0] == 'failed' and state[3] == 'faulted' and not state[4]
    assert state[2] == 'EXISTING_FRIEND_IDENTITY_UNCONFIRMED'
    assert outcome['existing_friend_observation']['basis'] == 'contact_card_chat_button'
    if case != 'identity_cleanup':
        assert outcome['error_code'] == ('ROI_CAPTURE_FAILED' if case == 'capture' else 'PHYSICAL_CLICK_FAILED')
    lid = task['business_object']['lead']['id']
    detail = facts(lid)
    assert detail['progress'] == '好友身份待核对' and detail['eligible']
    target_worker = w if case == 'capture' else worker('接手销售', '13800000018')
    with SessionLocal() as db:
        assert db.scalars(select(Task.id).where(Task.lead_id == lid)).all() == [task['id']]
        original_sales = db.get(Task, task['id']).sales_id
        target_sales = db.scalars(select(Sales.id).where(Sales.worker_id == target_worker['id'])).one()
    command = {
        'lead_ids': [lid], 'sales_id': target_sales,
        'expected_tasks': {lid: task['id']}, 'batch_id': str(uuid4()),
    }
    reply = data('POST', '/assignment/confirm', json=command)
    assert reply['succeeded'] == 1
    assert data('POST', '/assignment/confirm', json=command) == reply
    stale = data('POST', '/assignment/confirm', json={**command, 'batch_id': str(uuid4())})
    assert stale['skipped'] == 1
    with SessionLocal() as db:
        tasks = list(db.scalars(select(Task).where(Task.lead_id == lid).order_by(Task.created_at)))
        assert len(tasks) == 2
        original, queued = tasks
        assert (original.status, original.error_code) == ('failed', 'EXISTING_FRIEND_IDENTITY_UNCONFIRMED')
        assert (queued.task_type, queued.status, queued.original_task_id) == ('add_friend', 'pending', original.id)
        assert (queued.id, queued.sales_id, queued.worker_id) == (reply['items'][0]['task_id'], target_sales, target_worker['id'])
        assignment = db.scalars(select(LeadAssignment).where(
            LeadAssignment.lead_id == lid, LeadAssignment.assignment_type == 'manual'
        )).one()
        log = db.scalars(select(OperationLog).where(
            OperationLog.lead_id == lid, OperationLog.event_type == 'lead_manual_assigned'
        )).one()
        assert assignment.operator_id and log.operator_id == assignment.operator_id
        assert (assignment.from_sales_id, assignment.to_sales_id) == (original_sales, target_sales)
        assert (log.extra_metadata['batch_id'], log.extra_metadata['task_id']) == (command['batch_id'], queued.id)
    assert saved_task(w,task)[3:] == ('faulted', {})


@pytest.mark.parametrize('case', ['legacy_no_steps', 'uncertain_step', 'submission_evidence', 'missing_failure', 'missing_finish'])
def test_manual_reassignment_respects_friend_receipt_evidence(identity_client, lab, tmp_path, sales_notifications, monkeypatch, case):
    from test_contact_settlement_projection import facts
    from test_phase3_operations import data
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    call = HookFormalClient.call

    def send_receipt(self, credentials, method, path, payload=None, **kwargs):
        if path.endswith('/fail'):
            assert payload['error_code'] == 'EXISTING_FRIEND_IDENTITY_UNCONFIRMED'
            if case == 'legacy_no_steps':
                payload = {k: v for k, v in payload.items() if k != 'search_steps'}
            elif case == 'uncertain_step':
                step, = payload['search_steps']
                payload = {**payload, 'search_steps': [{**step, 'result': 'submission_unknown'}]}
        return call(self, credentials, method, path, payload, **kwargs)

    monkeypatch.setattr(HookFormalClient, 'call', send_receipt)
    rt.invite(task, lambda *_: ExistingFriendUI(title='其他客户'))
    lid = task['business_object']['lead']['id']
    with SessionLocal() as db:
        original = db.get(Task, task['id'])
        sales_id = original.sales_id
        if case == 'submission_evidence':
            db.add(TaskEvidence(task_id=original.id, worker_id=w['id'], evidence_type='hook_invite_submission',
                                extra_metadata={}))
            db.commit()
        elif case in {'missing_failure', 'missing_finish'}:
            event = 'task_failure_receipt_confirmed' if case == 'missing_failure' else 'worker_inflight_finished'
            db.delete(db.scalars(select(OperationLog).where(
                OperationLog.target_id == original.id, OperationLog.event_type == event
            )).one())
            db.commit()
    decision = facts(lid)
    eligible = case == 'legacy_no_steps'
    assert decision['eligible'] is eligible
    assert decision['progress'] == ('好友身份待核对' if eligible else '结果待核对')
    confirmed = data('POST', '/assignment/confirm', json={
        'lead_ids': [lid], 'sales_id': sales_id, 'expected_tasks': {lid: task['id']}, 'batch_id': str(uuid4()),
    })
    assert confirmed['succeeded'] == int(eligible)
    with SessionLocal() as db:
        tasks = db.scalars(select(Task).where(Task.lead_id == lid)).all()
        assert len(tasks) == 1 + int(eligible)


@pytest.mark.parametrize('branch',['existing_match','existing_unknown','direct'])
def test_finish_preserves_sales_pause(identity_client,lab,tmp_path,sales_notifications,branch):
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=direct_ui()[0] if branch=='direct' else ExistingFriendUI(title='其他客户' if branch=='existing_unknown' else None)
    original_cleanup=ui.clear_search
    def pause_before_cleanup():
        # Sales pauses while the current action drains; task completion cannot resume them.
        rt.client.call(rt.credentials,'POST',f"/workers/{w['id']}/run-status",
            {'client_instance_id':rt.credentials.client_instance_id,'run_status':'paused'})
        storage.save_binding(Binding(w['id'],w['worker_token'],w['instance'],'paused'))
        storage.request_runtime_pause()
        original_cleanup()
    ui.clear_search=pause_before_cleanup
    rt.invite(task,lambda *args:ui)
    assert saved_task(w,task)[3:] == ('paused',{})
    assert storage.load_binding().run_status == 'paused'
    assert storage.load_runtime_control()['pause_requested']
    assert not storage.load_runtime_control().get('inflight_flow_id')
    assert client.post('/api/leads',json={'customer_name':'暂停后的合成客户','phones':['13800000022']}).status_code == 200
    with pytest.raises(ApiError) as blocked:
        rt.client.call(rt.credentials,'GET',f"/workers/{w['id']}/tasks/pull")
    assert blocked.value.code == 'WORKER_NEW_FLOW_NOT_ALLOWED'


def test_lost_receipt_restart_finishes_without_reclick_or_renotify(identity_client,lab,tmp_path,sales_notifications,monkeypatch):
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=ExistingFriendUI(title='其他客户')
    original=HookFormalClient.call
    def lose_response(self,*args,**kwargs):
        value=original(self,*args,**kwargs)
        if args[2].endswith('/fail'):raise ApiError('HOOK_BACKEND_NETWORK_FAILED','synthetic lost response',0)
        return value
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient,'call',lose_response)
        with pytest.raises(ApiError):rt.invite(task,lambda *args:ui)
    actions=list(ui.actions);root=rt.c1.namespace(task['id']);evidence=(root/'outcome.json').read_bytes()
    fresh=HookFormalRuntime(rt.client,rt.credentials,rt.gateway,rt.prepared,rt.private_root)
    fresh.active_flow_id=fresh.active_task_id=task['id']
    inventory=fresh.client.call(fresh.credentials,'POST',f"/workers/{w['id']}/wechat/native-work",fresh.account)
    dispatcher=HookBusinessDispatcher(rt.client,rt.private_root,None,None,automatic_transcription_disabled=lambda:True)
    dispatcher.runtime=fresh
    dispatcher._recover_invitation(inventory['inflight_task'])
    assert saved_task(w,task)==('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED','running',{})
    assert ui.actions==actions and (root/'outcome.json').read_bytes()==evidence
    assert len(events(task['id']))==1 and sales_notifications.send_text_message.call_count==1
    assert_next_customer(fresh,w,task['id'])


@pytest.mark.parametrize('case', ['wrapped_prefix', 'wrapped_suffix', 'low_title_suffix', 'low_card_suffix'])
def test_partial_identity_real_flow_notifies_and_continues(identity_client,lab,tmp_path,sales_notifications,case):
    from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import row
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    name='合成测试客户'
    ui=ExistingFriendUI(name=name,wrapped=True)
    if case == 'wrapped_prefix': ui.title_rows[0]['text']=name[:3]
    elif case == 'wrapped_suffix': ui.title_rows[0]['text']=name[3:]
    elif case == 'low_card_suffix':
        ui.frames['card'].rows[1]['confidence']=.5
        ui.title_rows[0]['text']=name[:3]
    else:
        first=ui.title_rows[0]
        ui.title_rows.append(row('另一个人',25,left=first['right']+8,confidence=.5))
    rt.invite(task,lambda *args:ui)
    assert saved_task(w,task)==('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED','running',{})
    assert len(events(task['id']))==1
    assert sales_notifications.send_text_message.call_count==1
    assert not storage.load_runtime_control().get('inflight_flow_id')
    assert_next_customer(rt,w,task['id'])


@pytest.mark.parametrize('point',['before_finish','after_finish'])
@pytest.mark.parametrize('status',['running','paused','faulted'])
def test_confirmed_failure_finish_outage_recovers_via_dispatcher_tick(
        identity_client,lab,tmp_path,sales_notifications,monkeypatch,point,status):
    import threading
    from types import SimpleNamespace
    w,task,rt=runtime_for(identity_client,lab,tmp_path)
    ui=ExistingFriendUI(title='其他客户')
    original=HookFormalClient.call
    def outage(self,*args,**kwargs):
        if args[2].endswith('/inflight-flow/finish'):
            if status!='running':rt.c1_results.set_run_status(status)
            if point=='after_finish':original(self,*args,**kwargs)
            raise ApiError('HOOK_BACKEND_NETWORK_FAILED','synthetic finish interruption',0)
        return original(self,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient,'call',outage)
        with pytest.raises(ApiError):rt.invite(task,lambda *args:ui)
    root=rt.c1.namespace(task['id']); evidence=(root/'outcome.json').read_bytes(); actions=list(ui.actions)
    assert saved_task(w,task)[:3]==('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED')
    fresh=HookFormalRuntime(rt.client,rt.credentials,rt.gateway,rt.prepared,rt.private_root)
    # Use the official inventory/adoption/recovery entry, including the case
    # where the server has finished but the local finish acknowledgement was lost.
    fresh.prepared.account=fresh.heartbeat(passive=True)
    runner=SimpleNamespace(binding=Binding(w['id'],w['worker_token'],w['instance'],status),
        stop_event=threading.Event(),api=SimpleNamespace(),current_task=None)
    services=SimpleNamespace(connection=SimpleNamespace(prepared=fresh.prepared,gateway=fresh.gateway),
        _credentials=fresh.credentials,startup_window_ready_for=lambda _:False)
    d=HookBusinessDispatcher(rt.client,rt.private_root,None,None,automatic_transcription_disabled=lambda:True)
    d.runtime=fresh
    d.tick(runner,services)
    assert saved_task(w,task)==('failed',None,'EXISTING_FRIEND_IDENTITY_UNCONFIRMED',status,{})
    assert not storage.load_runtime_control().get('inflight_flow_id')
    assert ui.actions==actions and (root/'outcome.json').read_bytes()==evidence
    assert len(events(task['id']))==1 and sales_notifications.send_text_message.call_count==1
    assert runner.binding.run_status==status
    if status=='running':
        del fresh.lifecycle_runner  # Subsequent headless task still uses the real runtime.
        assert_next_customer(fresh,w,task['id'])
    else:
        assert storage.load_runtime_control()['pause_requested']
        with pytest.raises(ApiError) as blocked:
            fresh.client.call(fresh.credentials,'GET',f"/workers/{w['id']}/tasks/pull")
        assert blocked.value.code=='WORKER_NEW_FLOW_NOT_ALLOWED'
