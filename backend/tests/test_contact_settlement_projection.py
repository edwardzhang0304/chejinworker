"""Formal C1, real local HTTP/storage, synthetic WeChat and Feishu."""
from uuid import uuid4
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import select, func
from app.core.database import SessionLocal
from app.models.audit import OperationLog
from app.models.c3 import Conversation, ReplyAction
from app.models.task import Task, TaskEvidence
from app.models.wechat import WechatSessionBinding
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_hook_gateway import lab
from test_hook_direct_friend_http import sales_notifications
from test_hook_add_returns_main import AddReturnsMainUI
from test_hook_remark_copy_http import RemarkUI, Clipboard, readback
from test_hook_business_http import submitted, post, body
from test_phase3_operations import data, sale
from apps.wechat_ai_customer_service.tests.test_hook_direct_friend import direct_ui
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI


def facts(lead):
    row = next(i for i in data('GET', '/leads')['items'] if i['id'] == lead)
    detail = data('GET', f'/leads/{lead}')['invitation']
    preview = data('POST', '/assignment/preview', json={'lead_ids': [lead]})['items'][0]
    assert row['friend_progress'] == preview['progress'] == detail['progress']
    assert row['friend_source'] == preview['source'] == detail['source']
    assert row['friend_observation_basis'] == preview['observation_basis'] == detail['observation_basis']
    assert detail['eligible'] == preview['eligible']
    assert row['can_reassign'] == preview['can_reassign'] == detail['can_reassign']
    return detail


def count(db, model):
    return db.scalar(select(func.count()).select_from(model))


@pytest.mark.parametrize('actual_friend',[False, True])
def test_observed_friend_requires_matching_target(identity_client, lab, tmp_path, sales_notifications, actual_friend):
    w, task, rt = runtime_for(identity_client, lab, tmp_path)
    instances = []
    def factory(prep, _):
        ui = direct_ui()[0] if actual_friend else AddReturnsMainUI(prep, tmp_path/'ui')
        instances.append(ui)
        return ui
    try:
        outcome = rt.invite(task, factory)['outcome']
        assert not outcome['submit_attempted'] and not outcome['ai_admission']
        assert outcome['cleanup'] == 'search_empty_verified'
        assert sales_notifications.send_text_message.call_count == 1
        lid = task['business_object']['lead']['id']
        detail = facts(lid)
        assert detail['progress'] == ('已添加' if actual_friend else '结果待核对')
        assert detail['source'] == ('点击后直接成为好友' if actual_friend else None)
        assert not detail['eligible']
        assert detail['observation_basis'] == outcome['direct_friend_observation']['basis']
        assert data('GET', '/dashboard')['metrics']['friend_passes']['value'] == 0
        with SessionLocal() as db:
            assert count(db, Conversation) == count(db, ReplyAction) == count(db, WechatSessionBinding) == 0
            # Historical Worker reports contain only the step and error code.
            trace = db.scalar(select(TaskEvidence).where(TaskEvidence.evidence_type=='hook_contact_search'))
            trace.extra_metadata = {k:v for k,v in trace.extra_metadata.items() if k != 'observation'}
            db.commit()
        assert facts(lid)['progress'] == '结果待核对'
    finally:
        if not actual_friend and instances:
            instances[0].close()


def test_request_accepted_remains_separate_from_direct_contact():
    w,t,account,headers,prep = submitted()
    path = f"/workers/{w['id']}/wechat/native-bindings"
    r = post(w,path,body(t,account,prep))
    assert r.status_code == 200, r.text
    detail = facts(t['business_object']['lead']['id'])
    assert (detail['progress'],detail['source']) == ('已添加','本次申请通过')
    assert data('GET', '/dashboard')['metrics']['friend_passes']['value'] == 1


@pytest.mark.parametrize('scenario',['settled','missing_failure','missing_finish','uncertain_submit','cleanup_failed'])
def test_cancelled_remark_requires_settlement_to_reassign(identity_client,lab,tmp_path,sales_notifications,monkeypatch,scenario):
    clipboard = Clipboard()
    monkeypatch.setitem(sys.modules,'win32clipboard',SimpleNamespace())
    monkeypatch.setattr(readback,'_TextClipboard',lambda cb,gui:clipboard)
    w,task,rt = runtime_for(identity_client,lab,tmp_path)
    tid=task['id']
    lid=task['business_object']['lead']['id']
    ui=RemarkUI(clipboard,'wrong',monkeypatch)
    ui.cleanup = scenario!='cleanup_failed'
    outcome=rt.invite(task,lambda *_:ui)['outcome']
    assert not outcome['submit_attempted'] and ui.actions.count('confirm_invite_once') == 0
    assert outcome['invite_cancelled'] and sales_notifications.send_text_message.call_count == 1
    other=sale('接手销售','13800000018')
    with SessionLocal() as db:
        if scenario.startswith('missing_'):
            event = 'worker_inflight_finished' if scenario=='missing_finish' else 'task_failure_receipt_confirmed'
            db.delete(db.scalars(select(OperationLog).where(OperationLog.event_type==event, OperationLog.target_id==tid)).one())
        elif scenario=='uncertain_submit':
            trace=db.scalars(select(TaskEvidence).where(TaskEvidence.task_id==tid, TaskEvidence.evidence_type=='hook_contact_search')).one()
            trace.extra_metadata = {k:v for k,v in trace.extra_metadata.items() if k!='observation'}
        db.commit()
    detail=facts(lid)
    assert detail['eligible'] == (scenario=='settled')
    assert detail['progress'] == ('发送失败' if scenario=='settled' else '结果待核对')
    command={'lead_ids':[lid],'sales_id':other,'expected_tasks':{lid:tid},'batch_id':str(uuid4())}
    confirmed=data('POST','/assignment/confirm',json=command)
    assert data('POST','/assignment/confirm',json=command) == confirmed
    assert confirmed['succeeded'] == int(scenario=='settled')
    with SessionLocal() as db:
        tasks=list(db.scalars(select(Task).where(Task.lead_id==lid).order_by(Task.created_at)))
        assert len(tasks)==1+int(scenario=='settled')
        assert tasks[0].status=='failed' and tasks[0].worker_id==w['id']
        if scenario=='settled':
            assert tasks[1].original_task_id==tid and tasks[1].sales_id==other
            assert facts(lid)['history'][1]['progress']=='发送失败'


def test_exact_target_fences_observation_and_legacy_receipt_replay():
    import hashlib
    from test_hook_business_http import claimed
    w,t,_,headers,prep=claimed()
    tid=t['id']; path=f'/tasks/{tid}/fail'
    payload=dict(settlement_only=True,error_code='FRIEND_ADDED_WITHOUT_VERIFICATION',
                 failure_step='hook_c1',failure_remark='人工核对',
                 search_steps=[dict(type='phone',result='direct_friend',cleanup='search_empty_verified')])
    observation=dict(basis='matching_chat_title_and_added_notice',query_sha256='f'*64)
    assert post(w,path,{**payload,'contact_observation':observation},headers).status_code==409
    with SessionLocal() as db:
        assert db.get(Task,tid).status=='running'
        assert not db.scalar(select(TaskEvidence).where(TaskEvidence.evidence_type=='hook_contact_search'))
    assert post(w,path,payload,headers).status_code==200
    lid=t['business_object']['lead']['id']
    assert facts(lid)['progress']=='结果待核对'
    observation['query_sha256']=hashlib.sha256(prep['primary_phone'].encode()).hexdigest()
    assert post(w,path,{**payload,'contact_observation':observation},headers).status_code==200
    assert post(w,path,payload,headers).status_code==200
    assert facts(lid)['source']=='点击后直接成为好友'
    changed={**observation,'basis':'add_contact_returned_to_main_without_form'}
    assert post(w,path,{**payload,'contact_observation':changed},headers).status_code==409
    assert facts(lid)['source']=='点击后直接成为好友'


@pytest.mark.parametrize("case", ["original_sales", "unclassified_card", "legacy_layout", "missing_unsent_receipt",
                                  "conflicting_receipt", "matching_unknown_remarks", "bound_friend", "friend_step",
                                  "missing_finish", "wrong_preparation", "wrong_contact", "open_form", "unknown",
                                  "submission_evidence"])
def test_stopped_search_requires_original_terminal_receipts(identity_client, lab, tmp_path, case):
    _, task, runtime = runtime_for(identity_client, lab, tmp_path)
    lead_id = task["business_object"]["lead"]["id"]
    task_id = task["id"]
    ui = ReplayUI()
    after_lookup = case in {"unclassified_card", "matching_unknown_remarks", "bound_friend"}
    ui.fail = "card" if after_lookup else "lookup"
    outcome = runtime.invite(task, lambda *_: ui)["outcome"]
    assert outcome["status"] == "stopped" and outcome["cleanup"] == "search_empty_verified"
    assert outcome["submit_attempted"] is False and "confirm_invite_once" not in ui.actions
    assert ("network_lookup" in ui.actions) == after_lookup
    with SessionLocal() as db:
        original = db.get(Task, task_id)
        assert original.error_code == "WECHAT_UI_LAYOUT_UNRESOLVED"
        sales_id = original.sales_id
        trace = db.scalars(select(TaskEvidence).where(
            TaskEvidence.task_id == task_id, TaskEvidence.evidence_type == "hook_contact_search"
        )).one()
        metadata = trace.extra_metadata
        step = metadata["steps"][0]
        assert step["result"] == ("stopped" if after_lookup else "stopped_before_lookup")
        if case in {"legacy_layout", "missing_unsent_receipt", "conflicting_receipt", "matching_unknown_remarks"}:
            failure = db.scalars(select(OperationLog).where(
                OperationLog.target_id == task_id, OperationLog.event_type == "task_failure_receipt_confirmed"
            )).one()
            assert failure.before_data["failure_remark"] == failure.after_data["failure_remark"] == original.failure_remark
            assert original.failure_remark == "加好友未提交；原始结果已保留"
            if case in {"legacy_layout", "missing_unsent_receipt"}:
                # The old Worker did not retain where the lookup stopped.
                trace.extra_metadata = {**metadata, "steps": [{**step, "result": "stopped"}]}
            if case == "missing_unsent_receipt":
                failure.before_data = {**failure.before_data, "failure_remark": None}
                failure.after_data = {**failure.after_data, "failure_remark": None}
                original.failure_remark = None
            elif case == "conflicting_receipt":
                failure.before_data = {**failure.before_data, "failure_remark": "提交结果未知"}
            elif case == "matching_unknown_remarks":
                failure.before_data = {**failure.before_data, "failure_remark": "提交结果未知"}
                failure.after_data = {**failure.after_data, "failure_remark": "提交结果未知"}
                original.failure_remark = "提交结果未知"
        elif case == "bound_friend":
            db.add(WechatSessionBinding(lead_id=lead_id, worker_id=original.worker_id, sales_id=sales_id,
                                        display_name="已绑定客户", bind_status="bound"))
        elif case == "friend_step":
            trace.extra_metadata = {**metadata, "steps": [{**step, "result": "existing_friend_unconfirmed"}]}
        elif case == "missing_finish":
            db.delete(db.scalars(select(OperationLog).where(
                OperationLog.target_id == task_id, OperationLog.event_type == "worker_inflight_finished"
            )).one())
        elif case == "wrong_preparation":
            trace.extra_metadata = {**metadata, "preparation_id": str(uuid4())}
        elif case == "wrong_contact":
            trace.extra_metadata = {**metadata, "steps": [{**step, "type": "wechat"}]}
        elif case == "unknown":
            trace.extra_metadata = {**metadata, "steps": [{**step, "result": "submission_unknown"}]}
        elif case == "open_form":
            trace.extra_metadata = {**metadata, "steps": [{**step, "cleanup": "deferred_invite_dialog_unconfirmed"}]}
        elif case == "submission_evidence":
            db.add(TaskEvidence(task_id=task_id, evidence_type="hook_invite_submission", extra_metadata={}))
        db.commit()
    eligible = case in {"original_sales", "unclassified_card", "legacy_layout"}
    if eligible:
        data("POST", f"/leads/{lead_id}/mark-invalid", json={"invalid_reason": "duplicate_or_mistaken"})
        assert not facts(lead_id)["eligible"]
        data("POST", f"/leads/{lead_id}/restore")
    decision = facts(lead_id)
    assert decision["eligible"] is eligible
    expected_progress = "发送失败" if eligible else "结果待核对"
    if case == "bound_friend":
        expected_progress = "已添加"
    assert decision["progress"] == expected_progress
    if case in {"unclassified_card", "legacy_layout"}:
        assert "在联网查找前" not in decision["outcome_reason"]
    matching = data("GET", "/leads", params={"display_status": "reassignable"})
    assert [item["id"] for item in matching["items"]] == ([lead_id] if eligible else [])
    if case == "unclassified_card":
        sales_id = sale("另一位接手销售", "13800000019")
    command = {"lead_ids": [lead_id], "expected_tasks": {lead_id: task_id},
               "sales_id": sales_id, "batch_id": str(uuid4())}
    first = data("POST", "/assignment/confirm", json=command)
    assert first["succeeded"] == int(eligible)
    assert data("POST", "/assignment/confirm", json=command) == first
    assert data("POST", "/assignment/confirm", json={**command, "batch_id": str(uuid4())})["succeeded"] == 0
    assert data("GET", "/leads", params={"display_status": "reassignable"})["total"] == 0
    with SessionLocal() as db:
        tasks = list(db.scalars(select(Task).where(Task.lead_id == lead_id).order_by(Task.created_at)))
        assert len(tasks) == 1 + int(eligible)
        assert tasks[0].status == "failed"
        if eligible:
            assert (tasks[1].original_task_id, tasks[1].sales_id) == (task_id, sales_id)


def test_unknown_after_final_click_blocks_reassignment(identity_client, lab, tmp_path):
    _, task, runtime = runtime_for(identity_client, lab, tmp_path)
    lead_id = task["business_object"]["lead"]["id"]
    ui = ReplayUI()
    ui.fail = "observe"
    with pytest.raises(ValueError, match="HOOK_INVITATION_OUTCOME_UNKNOWN_REQUIRES_SETTLEMENT"):
        runtime.invite(task, lambda *_: ui)
    assert ui.actions.count("confirm_invite_once") == 1
    assert not facts(lead_id)["eligible"]
    command = {"lead_ids": [lead_id], "expected_tasks": {lead_id: task["id"]},
               "sales_id": sale("接手销售", "13800000020"), "batch_id": str(uuid4())}
    assert data("POST", "/assignment/confirm", json=command)["succeeded"] == 0
    with SessionLocal() as db:
        assert db.scalars(select(Task.id).where(Task.lead_id == lead_id)).all() == [task["id"]]
