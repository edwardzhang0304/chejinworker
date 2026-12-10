"""Operations endpoints with a real database and the same formal Worker used by sales."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
import pytest
from sqlalchemy import select, func
from app.core.database import SessionLocal
from app.models.task import Task, TaskEvidence
from app.models.lead import AssignmentRoundRobinState
from app.models.wechat import MessageEvent
from app.services import reply_bank
from app.services.c3_service import _new_model_query_snapshot
from test_hook_fault_recovery_http import clean, local_storage, runtime_for
from test_hook_account_client import identity_client
from test_welcome_settings import draft_model
from test_hook_gateway import lab
from test_hook_account_http import client, worker
from apps.wechat_ai_customer_service.tests.test_hook_c1_flow import ReplayUI


def data(method, path, **kw):
    response = client.request(method, "/api" + path, **kw)
    assert response.status_code == 200, response.text
    return response.json()["data"]


def sale(name, phone, mode="daily"):
    return data(
        "POST", "/sales", json={"sales_name": name, "phone": phone, "work_mode": mode}
    )["id"]


def lead(name, **kw):
    return data("POST", "/leads", json={"customer_name": name, **kw})["id"]


@pytest.mark.parametrize("same_batch", [True, False])
def test_simultaneous_confirmations_create_one_invitation(same_batch):
    lead_id = lead("待重新分配", wechats=["parallel-confirm"])
    sales_id = sale("接手销售", "13800000058")
    item = data("POST", "/assignment/preview", json={"lead_ids": [lead_id]})["items"][0]
    assert item["eligible"]
    command = {"lead_ids": [lead_id], "sales_id": sales_id,
               "expected_tasks": {lead_id: item["previous_task"]}, "batch_id": str(uuid4())}
    other = command if same_batch else {**command, "batch_id": str(uuid4())}
    barrier = Barrier(2)

    def confirm(payload):
        barrier.wait(timeout=10)
        return data("POST", "/assignment/confirm", json=payload)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(confirm, [command, other])
    if same_batch:
        assert first == second and first["succeeded"] == 1
    else:
        assert sorted(r["items"][0]["status"] for r in (first, second)) == ["skipped", "succeeded"]
    with SessionLocal() as db:
        task = db.scalars(select(Task).where(Task.lead_id == lead_id)).one()
        assert task.task_type == "add_friend" and task.sales_id == sales_id


def test_assign_batch_modes_duplicate_request_and_contact_conflicts():
    a = sale("甲", "13800000059", "reply_only")
    x = lead("甲线索", wechats=["Ab_c-99"])
    y = lead("乙线索", phones=["13800000052"])
    b = sale("乙", "13800000060")
    active = lead("丙线索", phones=["13800000061"])
    conflict = client.post(
        "/api/leads",
        json={
            "customer_name": "跨档",
            "phones": ["13800000052"],
            "wechats": ["Ab_c-99"],
        },
    )
    assert (
        conflict.status_code == 409
        and conflict.json()["code"] == "LEAD_CONTACT_CONFLICT"
    )
    preview = data("POST", "/assignment/preview", json={"lead_ids": [x, y, active]})
    assert {s["id"] for s in preview["sales"]} == {b}
    assert [i["eligible"] for i in preview["items"]] == [True, True, False]
    command = {
        "lead_ids": [x, y, active],
        "sales_id": b,
        "expected_tasks": {x: None, y: None},
        "batch_id": str(uuid4()),
    }
    with SessionLocal() as db:
        cursor = db.get(AssignmentRoundRobinState, 1).current_sales_id
    res = data("POST", "/assignment/confirm", json=command)
    assert (res["succeeded"], res["skipped"]) == (2, 1)
    assert (
        data("POST", "/assignment/confirm", json=command)
        == data("GET", "/assignment/batches/" + command["batch_id"])
        == res
    )
    data("PUT", "/sales/" + b, json={"work_mode": "reply_only"})
    z = lead("第四条", wechats=["Wx-998"])
    assert data("GET", "/leads/" + z)["sales_id"] is None
    assert data("GET", "/leads/" + x)["sales_id"] == b
    with SessionLocal() as db:
        assert (
            db.scalar(select(func.count()).select_from(Task).where(Task.lead_id == x))
            == 1
        )
        assert db.get(AssignmentRoundRobinState, 1).current_sales_id == cursor
    data("PUT", "/sales/" + a, json={"work_mode": "daily"})
    assert data("GET", "/sales/" + a)["work_mode"] == "daily"


@pytest.mark.parametrize(
    "kind",
    [
        "新增问题",
        "改进答法",
        "新增答法",
        "对话示例",
        "同义旧题",
        "建议拆题",
        "修改题意",
        "待补充",
    ],
)
def test_draft_suggestion_preview_publish_rollback_and_frozen_batch(monkeypatch, kind):
    base = "/reply-settings"
    bank = data("GET", base)
    q = bank["questions"][0]
    applied = data(
        "POST", base + "/questions/price/apply", json={"version": bank["version"]}
    )
    with SessionLocal() as db:
        snapshot = _new_model_query_snapshot(
            SimpleNamespace(native_self_wxid="wxid_test"), db
        )
    q["examples"] = [{"ask": "报价含过户费吗", "reply": "我核对费用政策"}]
    draft = data(
        "PUT", base + "/question", json={"version": applied["version"], "question": q}
    )
    proposal = {
        "kind": kind,
        "target": "price",
        "title": "过户费用",
        "category": "费用",
        "basis": q["examples"][0]["ask"],
        "reason": "需查正式政策",
        "text": "先问车型",
        "second": "月供如何计算",
        "original": q["options"][0],
    }
    monkeypatch.setattr(
        reply_bank, "ask_model", lambda ins, ctx: {"suggestions": [proposal, proposal]}
    )
    suggested = data(
        "POST",
        base + "/questions/price/analyze",
        json={"version": draft["version"], "note": "请分析"},
    )
    assert len(suggested["suggestions"]) == 1
    s = suggested["suggestions"][0]
    if kind == "待补充":
        assert (
            client.post(
                "/api" + base + "/suggestions/" + s["id"],
                json={"version": suggested["version"], "suggestion": s},
            ).status_code
            == 400
        )
        s["text"] = "首次先了解车型，再次议价由销售核实"
    accepted = data(
        "POST",
        base + "/suggestions/" + s["id"],
        json={"version": suggested["version"], "suggestion": s},
    )
    assert accepted["history"] == applied["history"]
    monkeypatch.setattr(
        reply_bank,
        "ask_model",
        lambda ins, ctx: {"current": "请稍候", "trial": "我先核实"},
    )
    q = accepted["questions"][0]
    q["selected"] = q["options"][-1]
    assert (
        data("POST", base + "/preview", json={"question": q, "customer": "客户原话"})[
            "trial"
        ]
        == "我先核实"
    )
    revised = data(
        "PUT", base + "/question", json={"version": accepted["version"], "question": q}
    )
    published = data(
        "POST", base + "/questions/price/apply", json={"version": revised["version"]}
    )
    assert published["history"]["price"][0]["examples"] == q["examples"]
    assert snapshot["operator_reply_rules"][0]["examples"] == []
    restored = data(
        "POST",
        base + "/questions/price/apply",
        json={"version": published["version"], "rollback": 1},
    )
    assert restored["history"]["price"][0]["examples"] == []
    assert (
        client.put(
            "/api" + base + "/question", json={"version": 0, "question": q}
        ).status_code
        == 409
    )


def test_read_only_chat_server_sales_scope_and_history():
    w = worker()
    a = data("GET", "/sales")["items"][0]["id"]
    b = sale("其他销售", "13800000062")
    with SessionLocal() as db:
        for i, src in enumerate(["customer", "human", "ai", "unresolved"]):
            db.add(
                MessageEvent(
                    conversation_id="thread",
                    sales_id=a,
                    worker_id=w["id"],
                    rpa_session_key="x",
                    read_run_id="batch",
                    dedupe_key=str(i),
                    sender_role="customer" if i == 0 else "self",
                    message_type="text",
                    content=str(i),
                    occurred_at=datetime.now(timezone.utc) + timedelta(seconds=i),
                    raw_payload={
                        "sender_source": src,
                        **({"ai_reply_action_id": "action"} if src == "ai" else {}),
                    },
                )
            )
        db.commit()
    assert data("GET", f"/sales/{a}/chats")["items"][0]["profile"] is None
    page = data("GET", f"/sales/{a}/chats/thread?page_size=2")
    assert [m["who"] for m in page["items"]] == ["AI 回复", "销售方发出"]
    older = data(
        "GET",
        f"/sales/{a}/chats/thread",
        params={"before": page["items"][0]["id"], "page_size": 2},
    )
    assert [m["who"] for m in older["items"]] == ["客户", "销售本人"]
    assert client.get(f"/api/sales/{b}/chats/thread").status_code == 404


class SearchUI(ReplayUI):
    def __init__(self, outcomes):
        super().__init__()
        self.outcomes = outcomes
        self.queries = []
        self.clipboard_field_events = []

    def replace(self, frame, text):
        super().replace(frame, text)
        if self.last == "focus_main_search":
            self.queries.append(text)
            self.kind = self.outcomes[len(self.queries) - 1]
        if frame.name.startswith("fields"):
            self.clipboard_field_events.append(
                dict(
                    copy_calls=1,
                    paste_calls=1,
                    clipboard_match=True,
                    completion_guard_passed=True,
                )
            )

    def capture(self, name):
        frame = super().capture(name)
        if name == "lookup":
            for row in frame.rows:
                if row["text"] == "13800000051":
                    row["text"] = self.texts["query"]
        return frame


@pytest.mark.parametrize(
    "phones,kinds,final",
    [
        ([], ["not_found"], "WECHAT_NOT_FOUND"),
        (["13800000051"], ["not_found", "not_found"], "CONTACTS_NOT_FOUND"),
        (["13800000051"], ["not_found", "new_contact"], "invite_sent"),
        (["13800000051"], ["new_contact"], "invite_sent"),
    ],
)
def test_worker_performs_actual_step_selection_settles_and_continues(
    identity_client, lab, tmp_path, phones, kinds, final
):
    w, t, rt = runtime_for(identity_client, lab, tmp_path)
    lid = t["business_object"]["lead"]["id"]
    data("PUT", "/leads/" + lid, json={"phones": phones, "wechats": ["Ab_C-019"]})
    pull = f"/workers/{w['id']}/tasks/pull"
    legacy = data(
        "GET",
        pull,
        headers={
            "X-Worker-Token": w["worker_token"],
            "X-Client-Instance-Id": w["instance"],
        },
    )
    assert not legacy["task"]
    task = rt.client.call(rt.credentials, "GET", pull)["task"]
    ui = SearchUI(kinds)
    result = rt.invite(task, lambda *args: ui)
    assert [s["result"] for s in result["outcome"]["search_steps"]] == [
        "submitted_pending_recipient" if k == "new_contact" else k for k in kinds
    ]
    assert (
        data("GET", "/tasks/" + task["id"])["contact_search_steps"]
        == result["outcome"]["search_steps"]
    )
    if final.endswith("NOT_FOUND"):
        proof = json.loads(
            (rt.c1.namespace(task["id"]) / "backend-result-receipt.json").read_text()
        )
        assert proof["failure_receipt"]["error_code"] == proof["error_code"] == final
    assert ui.queries == (phones + ["Ab_C-019"])[: len(kinds)]
    assert ui.actions.count("confirm_invite_once") == int(final == "invite_sent")
    with SessionLocal() as db:
        saved = db.get(Task, t["id"])
        assert (saved.error_code or saved.result_code) == final
        trace = db.scalar(
            select(TaskEvidence).where(
                TaskEvidence.task_id == t["id"],
                TaskEvidence.evidence_type == "hook_contact_search",
            )
        )
        assert len(trace.extra_metadata["steps"]) == len(kinds)
    assert len(data("GET", "/leads/" + lid)["invitation"]["history"]) == 1
    lead("下一单", phones=["13800000047"])
    next_task = rt.client.call(rt.credentials, "GET", pull)["task"]
    assert next_task and next_task["id"] != t["id"]
    assert (
        rt.invite(next_task, lambda *args: SearchUI(["not_found"]))["outcome"]["status"]
        == "not_found"
    )


def test_resume_after_durable_phone_cleanup_and_refuse_repeat_after_submit(
    identity_client, lab, tmp_path, monkeypatch
):
    from chejin_worker_client import hook_formal_c1 as c1
    from chejin_worker_client.hook_dispatcher import HookBusinessDispatcher
    from chejin_worker_client.hook_formal_runtime import HookFormalRuntime

    w, t, rt = runtime_for(identity_client, lab, tmp_path)
    lid = t["business_object"]["lead"]["id"]
    data("PUT", "/leads/" + lid, json={"wechats": ["Wx_Second-99"]})
    original = c1._save

    def stop_after_phone(path, value):
        original(path, value)
        if path.name == "search-phone-not-found.json":
            raise InterruptedError("simulated process restart")

    monkeypatch.setattr(c1, "_save", stop_after_phone)
    ui = SearchUI(["not_found"])
    task = rt.client.call(rt.credentials, "GET", f"/workers/{w['id']}/tasks/pull")[
        "task"
    ]
    with pytest.raises(InterruptedError):
        rt.invite(task, lambda *args: ui)
    assert (
        ui.queries == ["13800000051"]
        and not (rt.c1.namespace(t["id"]) / "submit-attempt.json").exists()
    )
    monkeypatch.setattr(c1, "_save", original)
    fresh = HookFormalRuntime(
        rt.client, rt.credentials, rt.gateway, rt.prepared, rt.private_root
    )
    fresh.active_task_id = fresh.active_flow_id = t["id"]
    second = SearchUI(["new_contact"])
    dispatcher = HookBusinessDispatcher(
        rt.client,
        rt.private_root,
        lambda *args: second,
        None,
        automatic_transcription_disabled=lambda: True,
    )
    dispatcher.runtime = fresh
    claimed = data("GET", "/tasks/" + t["id"])
    dispatcher._recover_invitation(claimed)
    assert (
        second.queries == ["Wx_Second-99"]
        and second.actions.count("confirm_invite_once") == 1
    )
    with SessionLocal() as db:
        assert db.get(Task, t["id"]).result_code == "invite_sent"


@pytest.mark.parametrize("bind_before_confirm", [True, False])
def test_seven_day_manual_reassignment_with_concurrent_acceptance(
    monkeypatch, bind_before_confirm
):
    from app.models.base import utcnow
    from test_hook_business_http import body, post, submitted

    w, t, account, _, preparation = submitted()
    lid = t["business_object"]["lead"]["id"]
    assert data("GET", "/leads/" + lid)["invitation"]["progress"] == "已发送待通过"
    with SessionLocal() as db:
        proof = db.scalar(
            select(TaskEvidence).where(
                TaskEvidence.task_id == t["id"],
                TaskEvidence.evidence_type == "hook_invite_submission",
            )
        )
        confirmed_at = proof.created_at.replace(tzinfo=timezone.utc)
    import app.services.lead_invitations as invitations

    boundary = confirmed_at + timedelta(days=7)
    monkeypatch.setattr(
        invitations, "utcnow", lambda: boundary - timedelta(microseconds=1)
    )
    other = sale("第二位", "13800000018")
    command = {
        "lead_ids": [lid],
        "sales_id": other,
        "expected_tasks": {lid: t["id"]},
        "batch_id": str(uuid4()),
    }
    assert not data("GET", "/leads/" + lid)["invitation"]["eligible"]
    assert data("POST", "/assignment/confirm", json=command)["skipped"] == 1
    monkeypatch.setattr(invitations, "utcnow", lambda: boundary)
    assert data("POST", "/assignment/preview", json={"lead_ids": [lid]})["items"][0][
        "eligible"
    ]
    with SessionLocal() as db:
        assert (
            db.scalar(select(func.count()).select_from(Task).where(Task.lead_id == lid))
            == 1
        )
    binding = body(t, account, preparation)
    path = f"/workers/{w['id']}/wechat/native-bindings"
    if bind_before_confirm:
        assert post(w, path, binding).status_code == 200
    command["batch_id"] = str(uuid4())
    assignment = data("POST", "/assignment/confirm", json=command)
    assert data("POST", "/assignment/confirm", json=command) == assignment
    with SessionLocal() as db:
        assert db.scalar(
            select(func.count()).select_from(Task).where(Task.lead_id == lid)
        ) == (1 if bind_before_confirm else 2)
    if bind_before_confirm:
        assert assignment["skipped"] == 1
        return
    successor = assignment["items"][0]["task_id"]
    binding = body(t, account, preparation)
    path = f"/workers/{w['id']}/wechat/native-bindings"
    assert post(w, path, binding).json()["data"]["late_match"]
    with SessionLocal() as db:
        assert db.get(Task, successor).status == "cancelled"
    assert data("GET", "/leads/" + lid)["invitation"]["progress"] == "已添加"


def test_query_readback_runs_only_when_ocr_cannot_confirm():
    from apps.wechat_ai_customer_service.adapters.wechat_win32_ocr.hook_c1_flow import (
        lookup,
        FlowStop,
    )
    from unittest.mock import Mock

    ui = SearchUI(["not_found"])
    ui.texts["query"] = "Wx_Ab-99"
    frame = ui.capture("lookup")
    row = next(r for r in frame.rows if r["text"] == ui.texts["query"])
    bounds = [row["left"] - 1, row["top"] - 1, row["right"] + 1, row["bottom"] + 1]
    copied = Mock(return_value=True)
    lookup(frame, ui.texts["query"], search_bounds=bounds, copy_query=copied)
    copied.assert_not_called()
    row["confidence"] = 0.79
    lookup(frame, ui.texts["query"], search_bounds=bounds, copy_query=copied)
    copied.assert_called_once()
    row["text"] = "Wx_Ab-98"
    copied.reset_mock()
    copied.return_value = False
    with pytest.raises(FlowStop, match="SEARCH_QUERY_UNCONFIRMED"):
        lookup(frame, ui.texts["query"], search_bounds=bounds, copy_query=copied)
    copied.assert_called_once()


def test_model_http_preview_and_live_reply_share_published_preferences(draft_model):
    from apps.wechat_ai_customer_service.workflows.customer_service_brain import (
        call_recorded_brain_llm,
    )

    state, calls, brain = draft_model
    bank = data("GET", "/reply-settings")
    question = bank["questions"][0]
    question["examples"] = [
        {"ask": "这台车落地多少", "reply": "标价12万元，先核实过户政策"},
        {"ask": "能试驾吗", "reply": "无关示例"},
    ]
    saved = data(
        "PUT",
        "/reply-settings/question",
        json={"version": bank["version"], "question": question},
    )
    data(
        "POST",
        "/reply-settings/questions/price/apply",
        json={"version": saved["version"]},
    )
    state["body"] = json.dumps(
        {"current": "需要核实", "trial": "先核实当前售价"}, ensure_ascii=False
    )
    preview = {"question": question, "customer": "这台车落地多少"}
    assert (
        data("POST", "/reply-settings/preview", json=preview)["trial"]
        == "先核实当前售价"
    )
    assert preview["customer"] in calls[-1][1]["messages"][-1]["content"]
    state["finish"] = "length"
    assert client.post("/api/reply-settings/preview", json=preview).status_code == 503
    state.update(body="我先核实", finish="stop")
    with SessionLocal() as db:
        frozen = _new_model_query_snapshot(
            SimpleNamespace(native_self_wxid="wxid_test"), db
        )
    frozen["current_message"] = {"clean_text": preview["customer"]}
    messages = [
        {"role": "system", "content": "正式政策优先"},
        {"role": "user", "content": preview["customer"]},
    ]
    for stage in ("understanding", "reply"):
        result = call_recorded_brain_llm(
            brain_input=frozen,
            sampling_settings=brain,
            sampling_stage=stage,
            provider=brain["provider"],
            api_key="local-test-only",
            base_url=brain["base_url"],
            model=brain["model"],
            messages=messages,
            max_tokens=64,
            timeout=5,
            allow_fallback=False,
        )
        assert result["ok"], result
        wire = calls[-1][1]["messages"]
        assert wire[0] == messages[0]
        context = wire[-1]["content"]
        assert question["selected"] in context
        assert "12万元" not in context and "无关示例" not in context
        assert ("先核实过户政策" in context) == (stage == "reply")
    assert messages[-1]["content"] == preview["customer"]


def test_publishing_one_answer_is_private_to_its_deployment(monkeypatch):
    from app.core.config import get_settings

    for tenant in ("self", "customer-a", "customer-b", "customer-c"):
        monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", tenant)
        bank = data("GET", "/reply-settings")
        assert bank["history"] == {}
        question, other = bank["questions"]
        other["title"] = "未应用的问题"
        data("PUT", "/reply-settings/question", json={"version": 0, "question": other})
        question["selected"] = "本单位接待方式" + tenant
        question["options"].append(question["selected"])
        data(
            "PUT", "/reply-settings/question", json={"version": 1, "question": question}
        )
        data("POST", "/reply-settings/questions/price/apply", json={"version": 2})
    for tenant in ("self", "customer-a", "customer-b", "customer-c"):
        monkeypatch.setattr(get_settings(), "omniauto_knowledge_tenant", tenant)
        bank = data("GET", "/reply-settings")
        assert list(bank["history"]) == ["price"]
        with SessionLocal() as db:
            assert [r["method"] for r in reply_bank.effective(db)] == [
                "本单位接待方式" + tenant
            ]
        assert data("GET", "/welcome-settings")["version"] == 0


def test_phone_result_with_failed_cleanup_keeps_wechat_unchecked(
    identity_client, lab, tmp_path
):
    from app.errors import AppError
    from app.schemas.contact_search import SearchStep
    from app.services.contact_search import retain_steps

    worker_info, task_info, runtime = runtime_for(identity_client, lab, tmp_path)
    lid = task_info["business_object"]["lead"]["id"]
    data("PUT", "/leads/" + lid, json={"wechats": ["WX_second-123"]})
    task = runtime.client.call(
        runtime.credentials, "GET", f"/workers/{worker_info['id']}/tasks/pull"
    )["task"]
    ui = SearchUI(["not_found"])
    ui.cleanup = False
    runtime.invite(task, lambda *args: ui)
    assert len(ui.queries) == 1 and "confirm_invite_once" not in ui.actions
    detail = data("GET", "/tasks/" + task["id"])
    assert detail["error_code"] == "CONTACT_SEARCH_INTERRUPTED"
    steps = [SearchStep.model_validate(s) for s in detail["contact_search_steps"]]
    assert [s.type for s in steps] == ["phone"]
    with SessionLocal() as db:
        for code in ("PHONE_NOT_FOUND", "CONTACTS_NOT_FOUND"):
            with pytest.raises(AppError) as err:
                retain_steps(db, db.get(Task, task["id"]), steps, failure_code=code)
            assert err.value.code == "CONTACT_SEARCH_INCOMPLETE"


@pytest.mark.parametrize(
    "missing", [None, "preparation", "receipt", "unknown", "already_friend"]
)
def test_phone_only_old_worker_settlement_drives_manual_assignment(missing):
    from app.models.audit import OperationLog
    from test_hook_business_http import claimed, post

    w, task, _, headers, _ = claimed()
    lid, tid = task["business_object"]["lead"]["id"], task["id"]
    code = "UNKNOWN_SEND_RESULT" if missing == "unknown" else "PHONE_NOT_FOUND"
    if missing == "already_friend":
        res = post(
            w,
            f"/tasks/{tid}/already-friend",
            {"settlement_only": True, "remark": "已有好友关系"},
            headers,
        )
    else:
        res = post(
            w,
            f"/tasks/{tid}/fail",
            {
                "settlement_only": True,
                "error_code": code,
                "failure_step": "hook_c1",
                "failure_remark": "旧版本回执",
            },
            headers,
        )
    assert res.status_code == 200, res.text
    command = {
        "lead_ids": [lid],
        "sales_id": sale("接手销售", "13800000056"),
        "expected_tasks": {lid: tid},
        "batch_id": str(uuid4()),
    }
    assert not data("GET", "/leads/" + lid)["invitation"]["eligible"]
    early = data("POST", "/assignment/confirm", json={**command, "batch_id": str(uuid4())})
    assert (early["succeeded"], early["skipped"]) == (0, 1)
    with SessionLocal() as db:
        assert db.scalars(select(Task.id).where(Task.lead_id == lid)).all() == [tid]
    finish = post(w, f"/workers/{w['id']}/inflight-flow/finish",
                  {"flow_id": tid, "terminal_kind": "task_terminal"}, headers)
    assert finish.status_code == 200, finish.text
    with SessionLocal() as db:
        if missing == "preparation":
            db.delete(
                db.scalar(
                    select(TaskEvidence).where(
                        TaskEvidence.evidence_type == "hook_invite_preparation"
                    )
                )
            )
        if missing == "receipt":
            db.delete(
                db.scalar(
                    select(OperationLog).where(
                        OperationLog.event_type == "task_failure_receipt_confirmed"
                    )
                )
            )
        db.commit()
    expected = missing is None
    detail = data("GET", "/leads/" + lid)["invitation"]
    row = next(item for item in data("GET", "/leads")["items"] if item["id"] == lid)
    assert row["friend_progress"] == detail["progress"]
    if expected:
        assert row["friend_progress"] == "发送失败"
    assert detail["eligible"] == expected
    assert (
        data("POST", "/assignment/preview", json={"lead_ids": [lid]})["items"][0][
            "eligible"
        ]
        == expected
    )
    result = data("POST", "/assignment/confirm", json=command)
    assert result["succeeded"] == int(expected)
    assert data("POST", "/assignment/confirm", json=command) == result
    with SessionLocal() as db:
        assert db.scalar(
            select(func.count()).select_from(Task).where(Task.lead_id == lid)
        ) == 1 + int(expected)


@pytest.mark.parametrize(
    "phones,wechats,code",
    [
        (["13800000051"], [], "PHONE_NOT_FOUND"),
        ([], ["WX_case-09"], "WECHAT_NOT_FOUND"),
        (["13800000051"], ["WX_case-09"], "CONTACTS_NOT_FOUND"),
    ],
)
def test_formal_not_found_writes_verified_visual_receipt(
    tmp_path, phones, wechats, code
):
    from chejin_worker_client import storage
    from chejin_worker_client.hook_backend import HookWorkerCredentials
    from chejin_worker_client.hook_formal_c1 import HookC1ResultReceipts, HookFormalC1
    from chejin_worker_client.hook_formal_client import HookFormalClient
    from test_hook_business_http import claimed, post

    w, task, account = claimed(pending=True)
    tid = task["id"]
    lid = task["business_object"]["lead"]["id"]
    data("PUT", "/leads/" + lid, json={"phones": phones, "wechats": wechats})
    credentials = HookWorkerCredentials(w["id"], w["worker_token"], w["instance"])

    # In-process HTTP transport keeps preparation, settlement and readback on
    # the production handlers without a listening server.
    class LocalClient(HookFormalClient):
        def call(
            self,
            credentials,
            method,
            path,
            body=None,
            *,
            task_id=None,
            token=None,
            flow_id=None,
        ):
            headers = {"X-Contact-Search": "phone-wechat-v1"}
            if task_id:
                headers["X-Inflight-Flow-Id"] = flow_id or task_id
            if token:
                headers["X-Task-Lease-Fencing-Token"] = str(token)
            response = post(w, path, body, headers)
            assert response.status_code == 200, response.text
            return response.json()["data"]

    local = LocalClient("http://127.0.0.1/api")
    local.call(
        credentials,
        "POST",
        f"/workers/{w['id']}/inflight-flow/start",
        {"flow_id": tid, "flow_kind": "task"},
    )
    storage.begin_runtime_flow(tid, "task")
    current = local.call(
        credentials, "POST", f"/tasks/{tid}/claim", {"worker_id": w["id"]}, task_id=tid
    )
    token = current["lease_fencing_token"]
    controller = HookFormalC1(local, credentials, tmp_path / "invites")
    prep = controller.prepare(tid, token, account)
    ui = SearchUI(["not_found"] * (len(phones) + len(wechats)))
    controller.execute_prepared(tid, token, prep, lambda: ui)
    receipts = HookC1ResultReceipts(
        SimpleNamespace(
            c1=controller, credentials=credentials, account=account, client=local
        )
    )
    settled = receipts.settle_saved(current)
    proof = json.loads(
        (controller.namespace(tid) / "backend-result-receipt.json").read_text()
    )
    assert proof["failure_receipt"] == settled["failure_receipt"]
    assert proof["status"] == "failed" and proof["error_code"] == code
    assert not data("GET", "/leads/" + lid)["invitation"]["eligible"]
    local.call(credentials, "POST", f"/workers/{w['id']}/inflight-flow/finish",
               {"flow_id": tid, "terminal_kind": "task_terminal"}, task_id=tid, token=token)
    assert data("GET", "/leads/" + lid)["invitation"]["eligible"] is True
