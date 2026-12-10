"""Check the operations list against the actual invitation receipts and manual assignment."""
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.database import SessionLocal
from app.models.audit import OperationLog
from app.models.task import Task
from app.models.worker import Worker
from app.services import lead_invitations
from chejin_worker_client import storage
from chejin_worker_client.api import ApiError
from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
from chejin_worker_client.hook_formal_client import HookFormalClient
from test_hook_account_client import identity_client
from test_hook_account_http import worker as create_worker
from test_hook_business_http import body, claimed, clean, post, submitted
from test_hook_direct_friend_http import sales_notifications
from test_hook_fault_recovery_http import local_storage, runtime_for
from test_hook_gateway import lab
from test_phase3_operations import SearchUI, data, lead, sale


def filtered(**params):
    return data("GET", "/leads", params={"reassignable_only": True, **params})


def settle_failure(worker, task_id, headers, code, step, remark="测试回执"):
    receipt = post(worker, f"/tasks/{task_id}/fail", {
        "settlement_only": True, "error_code": code, "failure_step": "hook_c1",
        "failure_remark": remark,
        "search_steps": [{"type": "phone", "result": step, "cleanup": "search_empty_verified"}],
    }, headers)
    assert receipt.status_code == 200, receipt.text
    finish = post(worker, f"/workers/{worker['id']}/inflight-flow/finish", {
        "flow_id": task_id, "terminal_kind": "task_terminal",
    }, headers)
    assert finish.status_code == 200, finish.text


@pytest.mark.parametrize(("code", "step", "progress", "eligible"), [
    ("PHONE_NOT_FOUND", "not_found", "发送失败", True),
    ("WECHAT_UI_LAYOUT_UNRESOLVED", "stopped_before_lookup", "发送失败", True),
    ("EXISTING_FRIEND_IDENTITY_UNCONFIRMED", "existing_friend_unconfirmed", "好友身份待核对", True),
    ("UNKNOWN_SEND_RESULT", "submission_unknown", "结果待核对", False),
    ("WECHAT_UI_LAYOUT_UNRESOLVED", "stopped", "结果待核对", False),
])
def test_filter_agrees_with_detail_and_preview(code, step, progress, eligible):
    worker, task, _, headers, _ = claimed()
    lead_id = task["business_object"]["lead"]["id"]
    settle_failure(worker, task["id"], headers, code, step)

    result = filtered()
    assert [item["id"] for item in result["items"]] == ([lead_id] if eligible else [])
    assert result["total"] == int(eligible)
    row, = data("GET", "/leads")["items"]
    assert row["can_reassign"] is eligible
    full_detail = data("GET", f"/leads/{lead_id}")
    assert row["display_status"] == full_detail["display_status"] == ("reassignable" if eligible else "assigned")
    detail = full_detail["invitation"]
    assert detail["progress"] == progress
    assert detail["history"][0]["steps"][0]["result"] == step
    assert detail["history"][0]["reason"]
    preview = data("POST", "/assignment/preview", json={"lead_ids": [lead_id]})
    assert preview["items"][0]["eligible"] is eligible


def test_filter_changes_at_seven_days_and_on_actual_acceptance(monkeypatch):
    worker, task, account, _, preparation = submitted()
    lead_id = task["business_object"]["lead"]["id"]
    history = data("GET", f"/leads/{lead_id}")["invitation"]["history"]
    boundary = datetime.fromisoformat(history[0]["sent_at"]) + timedelta(days=7)
    monkeypatch.setattr(lead_invitations, "utcnow", lambda: boundary - timedelta(microseconds=1))
    assert filtered()["total"] == 0
    assert data("GET", "/leads/stats")["assigned_count"] == 1
    monkeypatch.setattr(lead_invitations, "utcnow", lambda: boundary)
    assert [row["id"] for row in filtered()["items"]] == [lead_id]
    assert data("GET", "/leads/stats")["assigned_count"] == 0
    accepted = post(worker, f"/workers/{worker['id']}/wechat/native-bindings",
                    body(task, account, preparation))
    assert accepted.status_code == 200, accepted.text
    assert filtered()["total"] == 0
    assert data("GET", "/leads/stats")["assigned_count"] == 1
    assert data("GET", f"/leads/{lead_id}")["invitation"]["progress"] == "已添加"


@pytest.mark.parametrize(("remark", "conflict", "eligible"), [
    ("搜索结果待核对，本次未提交好友申请。", False, True),
    ("搜索结果待核对。", False, False),
    ("搜索结果待核对，本次未提交好友申请。", True, False),
])
def test_legacy_lookup_stop_requires_consistent_non_submission_receipt(remark, conflict, eligible):
    worker, task, _, headers, _ = claimed()
    task_id = task["id"]
    lead_id = task["business_object"]["lead"]["id"]
    settle_failure(worker, task_id, headers, "LOOKUP_RESULT_UNCONFIRMED", "stopped", remark)
    if conflict:
        with SessionLocal() as db:
            log = db.scalars(select(OperationLog).where(
                OperationLog.event_type == "task_failure_receipt_confirmed", OperationLog.target_id == task_id,
            )).one()
            log.before_data = {**log.before_data, "failure_remark": "发送结果未知"}
            db.commit()

    matched = data("GET", "/leads", params={"display_status": "reassignable"})
    assert [row["id"] for row in matched["items"]] == ([lead_id] if eligible else [])
    preview, = data("POST", "/assignment/preview", json={"lead_ids": [lead_id]})["items"]
    assert preview["eligible"] is eligible
    command = {"lead_ids": [lead_id], "sales_id": sale("接手销售", "13800000054"),
               "expected_tasks": {lead_id: task_id}, "batch_id": str(uuid4())}
    result = data("POST", "/assignment/confirm", json=command)
    assert result["succeeded"] == int(eligible)
    assert data("POST", "/assignment/confirm", json=command) == result
    with SessionLocal() as db:
        new_tasks = db.scalars(select(Task.id).where(Task.original_task_id == task_id)).all()
        assert len(new_tasks) == int(eligible)


def test_not_found_can_only_be_reassigned_after_original_flow_finishes(
    identity_client, lab, tmp_path, monkeypatch, sales_notifications,
):
    worker, task, runtime = runtime_for(identity_client, lab, tmp_path)
    original = task["id"]
    lead_id = task["business_object"]["lead"]["id"]
    receiver = sale("接手销售", "13800000055")
    next_worker = create_worker("接手销售的 Worker", bind_sales=False)
    data("POST", f"/sales/{receiver}/worker-binding", json={"worker_id": next_worker["id"]})
    command = {"lead_ids": [lead_id], "sales_id": receiver, "expected_tasks": {lead_id: original},
               "batch_id": str(uuid4())}
    original_call = HookFormalClient.call

    def disconnect_on_finish(self, credentials, method, path, *args, **kwargs):
        if path.endswith("/inflight-flow/finish"):
            raise ApiError("HOOK_BACKEND_NETWORK_FAILED", "模拟结案时断网", 0)
        return original_call(self, credentials, method, path, *args, **kwargs)

    ui = SearchUI(["not_found"])
    with monkeypatch.context() as patch:
        patch.setattr(HookFormalClient, "call", disconnect_on_finish)
        with pytest.raises(ApiError, match="模拟结案时断网"):
            runtime.invite(task, lambda *_: ui)
    assert storage.load_runtime_control()["inflight_flow_id"] == original
    with SessionLocal() as db:
        assert db.get(Worker, worker["id"]).inflight_flow_state["flow_id"] == original
        assert db.get(Task, original).error_code == "PHONE_NOT_FOUND"
    row, = data("GET", "/leads")["items"]
    preview, = data("POST", "/assignment/preview", json={"lead_ids": [lead_id]})["items"]
    total_before = filtered()["total"]
    before = data("POST", "/assignment/confirm", json=command)
    assert (total_before, row["can_reassign"], preview["eligible"], before["succeeded"]) == (
        0, False, False, 0,
    )
    with SessionLocal() as db:
        assert db.scalars(select(Task.id).where(Task.lead_id == lead_id)).all() == [original]

    inventory = runtime.client.call(
        runtime.credentials, "POST", f"/workers/{worker['id']}/wechat/native-work",
        {**runtime.account, "retained_flow_id": original},
    )
    dispatcher = HookBusinessDispatcher(runtime.client, runtime.private_root, None, None,
                                       automatic_transcription_disabled=lambda: True)
    dispatcher.runtime = runtime
    dispatcher._recover_invitation(inventory["inflight_task"])
    assert not storage.load_runtime_control().get("inflight_flow_id")
    assert [item["id"] for item in filtered()["items"]] == [lead_id]
    preview, = data("POST", "/assignment/preview", json={"lead_ids": [lead_id]})["items"]
    assert preview["eligible"] and preview["previous_task"] == original
    assert data("POST", "/assignment/confirm", json=command) == before
    command = {**command, "batch_id": str(uuid4())}
    after = data("POST", "/assignment/confirm", json=command)
    assert after["succeeded"] == 1
    assert data("POST", "/assignment/confirm", json=command) == after
    assert filtered()["total"] == 0
    with SessionLocal() as db:
        old, new = db.scalars(select(Task).where(Task.lead_id == lead_id).order_by(Task.created_at)).all()
        assert (old.id, old.status, old.error_code) == (original, "failed", "PHONE_NOT_FOUND")
        assert (new.original_task_id, new.status, new.sales_id, new.worker_id) == (
            old.id, "pending", receiver, next_worker["id"],
        )


def test_filter_paginates_matches_before_confirm_and_removes_reassigned_lead():
    first_assignment = lead("首次分配", wechats=["first-assignment"])
    worker, first, account, headers, _ = claimed()
    first_id = first["business_object"]["lead"]["id"]
    settle_failure(worker, first["id"], headers, "PHONE_NOT_FOUND", "not_found")
    second_id = lead("第二位可改派", phones=["13800000047"])
    with SessionLocal() as db:
        task = db.scalars(select(Task).where(Task.lead_id == second_id)).one()
        second_task, sales_id = task.id, task.sales_id
    started = post(worker, f"/workers/{worker['id']}/inflight-flow/start",
                   {"flow_id": second_task, "flow_kind": "task"})
    assert started.status_code == 200, started.text
    headers = {"X-Inflight-Flow-Id": second_task}
    claim = post(worker, f"/tasks/{second_task}/claim", {"worker_id": worker["id"]}, headers)
    assert claim.status_code == 200, claim.text
    headers["X-Task-Lease-Fencing-Token"] = str(claim.json()["data"]["lease_fencing_token"])
    prepared = post(worker, f"/tasks/{second_task}/hook-invite/prepare", account, headers)
    assert prepared.status_code == 200, prepared.text
    settle_failure(worker, second_task, headers, "EXISTING_FRIEND_IDENTITY_UNCONFIRMED",
                   "existing_friend_unconfirmed")
    newest = lead("最新任务在途", phones=["13800000046"])
    assert data("GET", "/leads", params={"page_size": 1})["items"][0]["id"] == newest
    assert data("POST", "/assignment/preview", json={"lead_ids": [first_assignment]})["items"][0]["eligible"]

    for page, expected in [(1, [second_id]), (2, [first_id]), (3, [])]:
        result = filtered(page_size=1, page=page)
        assert result["total"] == 2
        assert [row["id"] for row in result["items"]] == expected
    matched = filtered(keyword="第二位", sales_id=sales_id, status="assigned")
    assert [row["id"] for row in matched["items"]] == [second_id]
    assert filtered(sales_id=sale("其他销售", "13800000056"))["total"] == 0
    assert filtered(status="unassigned")["total"] == 0
    all_leads = data("GET", "/leads")
    assert all_leads["total"] == 4
    assert {row["id"] for row in all_leads["items"] if row["can_reassign"]} == {first_id, second_id}

    data("POST", f"/leads/{first_id}/mark-invalid", json={"invalid_reason": "duplicate_or_mistaken"})
    assert filtered()["total"] == 1
    assert filtered(status="invalid")["items"] == []
    for status, expected_id in {
        "invalid": first_id, "assigned": newest, "reassignable": second_id, "unassigned": first_assignment,
    }.items():
        result = data("GET", "/leads", params={"display_status": status})
        assert result["total"] == 1
        assert [(row["id"], row["display_status"]) for row in result["items"]] == [(expected_id, status)]
        assert data("GET", f"/leads/{expected_id}")["display_status"] == status
    assert data("GET", "/leads/stats")["assigned_count"] == 1
    # Existing clients may still filter on the stored assignment status.
    assert data("GET", "/leads", params={"status": "assigned"})["total"] == 2
    assert filtered(display_status="assigned")["total"] == 0
    assert data("GET", "/leads", params={
        "display_status": "reassignable", "keyword": "第二位", "sales_id": sales_id,
    })["total"] == 1
    data("POST", f"/leads/{first_id}/restore")
    assert filtered()["total"] == 2
    for page, expected in [(1, [first_id]), (2, [second_id]), (3, [])]:
        result = data("GET", "/leads", params={"display_status": "reassignable", "page_size": 1, "page": page})
        assert result["total"] == 2
        assert [row["id"] for row in result["items"]] == expected

    command = {"batch_id": str(uuid4()), "lead_ids": [second_id], "sales_id": sales_id,
               "expected_tasks": {second_id: second_task}}
    confirmed = data("POST", "/assignment/confirm", json=command)
    assert confirmed["succeeded"] == 1
    assert data("POST", "/assignment/confirm", json=command) == confirmed
    assert filtered()["total"] == 1
    assert [row["id"] for row in filtered()["items"]] == [first_id]
    for page, expected in [(1, [second_id]), (2, [newest]), (3, [])]:
        result = data("GET", "/leads", params={"display_status": "assigned", "page_size": 1, "page": page})
        assert result["total"] == 2
        assert [row["id"] for row in result["items"]] == expected
    attempts = data("GET", f"/leads/{second_id}")["invitation"]["history"]
    assert data("GET", "/leads/stats")["assigned_count"] == 2
    assert [(item["task_id"], item["progress"]) for item in attempts] == [
        (confirmed["items"][0]["task_id"], "排队中"), (second_task, "好友身份待核对"),
    ]
    with SessionLocal() as db:
        new_task = db.scalars(select(Task).where(Task.original_task_id == second_task)).one()
        assert (new_task.id, new_task.status) == (attempts[0]["task_id"], "pending")
