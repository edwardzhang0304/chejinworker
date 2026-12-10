from collections import defaultdict
from datetime import timedelta
from sqlalchemy import select
from sqlalchemy.orm import defer, load_only
from app.models.audit import OperationLog
from app.models.base import utcnow
from app.models.lead import Lead
from app.models.task import Task, TaskEvidence
from app.models.wechat import WechatSessionBinding
from app.services.contact_search import not_found_matches_plan, unsubmitted_search_reason
from app.services.dashboard.facts import invitation_facts, friend_pass_facts


def inspect_leads(db, leads, *, as_of=None):
    as_of = as_of or utcnow()
    ids = [lead.id for lead in leads]
    if not ids:
        return {}
    tasks = list(
        db.scalars(
            select(Task)
            .where(Task.lead_id.in_(ids), Task.task_type == "add_friend")
            .order_by(Task.created_at.desc(), Task.id.desc())
        )
    )
    by_task = {t.id: t for t in tasks}
    rows = list(
        db.scalars(
            select(TaskEvidence)
            .options(defer(TaskEvidence.content))
            .join(Task)
            .where(
                Task.lead_id.in_(ids),
                TaskEvidence.evidence_type.in_(
                    (
                        "hook_invite_submission",
                        "hook_contact_search",
                        "late_friend_match",
                        "hook_invite_preparation",
                    )
                ),
            )
        )
    )
    evidence = {(e.task_id, e.evidence_type): e for e in rows}
    facts, origins = invitation_facts(
        by_task, [r for r in rows if r.evidence_type == "hook_invite_submission"]
    )
    sent = {f.task_id: f for f in facts}
    bindings = list(
        db.scalars(
            select(WechatSessionBinding).where(WechatSessionBinding.lead_id.in_(ids))
        )
    )
    _, passed, _ = friend_pass_facts(bindings, origins)
    bound = {
        b.lead_id for b in bindings if b.bind_status == "bound" and not b.deleted_at
    }
    historical_failures = {
        log.target_id: log
        for log in db.scalars(
            select(OperationLog).where(
                OperationLog.event_type == "task_failure_receipt_confirmed",
                OperationLog.target_id.in_(by_task),
                OperationLog.module == "tasks",
            )
        )
    }
    finished = {
        log.target_id: log for log in db.scalars(
            select(OperationLog).where(OperationLog.target_id.in_(by_task),
                OperationLog.target_type == "worker_flow", OperationLog.event_type == "worker_inflight_finished")
        )
    }
    attempts = defaultdict(list)
    for task in tasks:
        key = lambda name: evidence.get((task.id, name))
        prep = key("hook_invite_preparation")
        trace = key("hook_contact_search")
        steps = trace.extra_metadata.get("steps", []) if trace else []
        source = None
        eligible = False
        log = historical_failures.get(task.id)
        receipt = (log.before_data or {}) if log else {}
        settlement = (log.after_data or {}) if log else {}
        observation = {}
        original_search = (
            trace and prep and trace.worker_id == prep.worker_id == task.worker_id
            and trace.extra_metadata.get("preparation_id") == prep.id
        )
        if original_search:
            observation = trace.extra_metadata.get("observation") or {}
        basis = observation.get("basis")
        settled_failure = (
            task.status == "failed"
            and prep
            and prep.worker_id == task.worker_id
            and prep.extra_metadata.get("schema_version")
            == "hook-invite-preparation-v1"
            and not key("hook_invite_submission")
            and log
            and log.operator_id == task.worker_id
            and receipt.get("task_id") == receipt.get("flow_id") == task.id
            and receipt.get("worker_id") == task.worker_id
            and receipt.get("client_instance_id")
            and receipt["client_instance_id"]
            == prep.extra_metadata.get("client_instance_id")
            and receipt.get("lease_fencing_token")
            and receipt["lease_fencing_token"]
            == prep.extra_metadata.get("lease_fencing_token")
            and settlement.get("status") == "failed"
            and receipt.get("failure_step") == "hook_c1"
            and receipt.get("error_code")
            == settlement.get("error_code")
            == task.error_code
        )
        finish = finished.get(task.id)
        finish_data = (finish.after_data or {}) if finish else {}
        terminal_receipt = (
            finish and finish.operator_id == task.worker_id and finish_data.get("flow_id") == task.id
            and finish_data.get("terminal_kind") == "task_terminal"
            and finish_data.get("client_instance_id") == receipt.get("client_instance_id")
            and finish_data.get("bound_at") == receipt.get("bound_at")
        )
        confirmed_cancel = (
            basis == "cancelled_before_submit"
            and task.error_code == "INVITE_REMARK_UNCONFIRMED"
        )
        # Scope the original search outcome to this settled task and flow. The
        # layout error (also used by OCR) and failure remark alone prove nothing.
        search_receipt_matches = (
            settled_failure and terminal_receipt and original_search and not observation
            and receipt.get("bound_at")
            and task.result_code is None and task.failure_step == "hook_c1"
            and prep.extra_metadata.get("task_id") == task.id
            and prep.extra_metadata.get("worker_id") == task.worker_id
            and receipt["lease_fencing_token"] == task.lease_fencing_token
            and receipt.get("failure_remark") == settlement.get("failure_remark") == task.failure_remark
        )
        unsubmitted_reason = (
            unsubmitted_search_reason(prep, steps, task.error_code, receipt.get("failure_remark"))
            if search_receipt_matches else None
        )
        reason = task.failure_remark or task.block_code
        if task.id in passed or key("late_friend_match"):
            progress, source = "已添加", "本次申请通过"
        elif task.result_code == "already_friend":
            progress, source = "已添加", "原本就是好友"
        elif settled_failure and basis == "matching_chat_title_and_added_notice":
            progress, source = "已添加", "点击后直接成为好友"
        elif task.id in sent:
            eligible = as_of >= sent[task.id].latest + timedelta(days=7)
            progress = "已过期" if eligible else "已发送待通过"
        elif unsubmitted_reason:
            progress, eligible = "发送失败", True
            reason = unsubmitted_reason
        elif (
            # The failure receipt can arrive before the Worker finishes the flow.
            settled_failure and terminal_receipt and (not trace or steps)
            and all(s.get("cleanup") == "search_empty_verified" for s in steps)
            and (confirmed_cancel or not_found_matches_plan(prep, steps, task.error_code))
        ):
            progress, eligible = "发送失败", True
        elif task.status in {"pending", "blocked", "running"}:
            progress = {
                "pending": "排队中",
                "blocked": "任务阻塞",
                "running": "处理中",
            }[task.status]
        elif (
            settled_failure and terminal_receipt
            and task.error_code == "EXISTING_FRIEND_IDENTITY_UNCONFIRMED"
            and task.result_code is None
            # Older Workers settled this specific failure before search steps existed.
            and (
                not trace
                or (original_search and steps and steps[-1].get("result") == "existing_friend_unconfirmed")
            )
        ):
            progress, eligible = "好友身份待核对", True
        else:
            progress = "结果待核对"
        attempts[task.lead_id].append(
            {
                "task_id": task.id,
                "sales_id": task.sales_id,
                "sales_wechat": prep.extra_metadata.get("self_wxid") if prep else None,
                "progress": progress,
                "source": source,
                "observation_basis": basis,
                "reason": reason,
                "steps": steps,
                "sent_at": sent[task.id].latest if task.id in sent else None,
                "eligible": eligible,
            }
        )
    result = {}
    for lead in leads:
        history = attempts[lead.id]
        current = next(
            (a for a in history if a["progress"] == "已添加"),
            history[0] if history else {},
        )
        progress = current.get("progress", "待分配" if not lead.sales_id else "未执行")
        eligible = (
            bool(current.get("eligible")) if history else lead.status == "unassigned"
        )
        if lead.id in bound:
            progress, eligible = "已添加", False
        if any(
            by_task[a["task_id"]].status in {"pending", "running", "blocked"}
            for a in history
        ):
            eligible = False
        if lead.status == "invalid" or lead.deleted_at:
            eligible = False
        can_reassign = bool(history) and eligible
        result[lead.id] = {
            "progress": progress,
            "observation_basis": current.get("observation_basis"),
            "outcome_reason": current.get("reason"),
            "source": current.get("source")
            or ("待核实" if progress == "已添加" else None),
            "eligible": eligible,
            "can_reassign": can_reassign,
            "display_status": "reassignable" if can_reassign else lead.status,
            "reason": None
            if eligible
            else (
                "线索无效或已删除"
                if lead.status == "invalid" or lead.deleted_at
                else progress
            ),
            "history": history,
        }
    return result


def invitation_status_page(db, ordered_leads, display_status, offset, size):
    # First assignments have no invitation history. Keep them in the other
    # status views even when there is no prior task to join.
    if display_status == "reassignable":
        previous_invitation = select(Task.id).where(
            Task.lead_id == Lead.id, Task.task_type == "add_friend"
        ).exists()
        ordered_leads = ordered_leads.where(previous_invitation)
    candidates = ordered_leads.options(
        load_only(Lead.id, Lead.status, Lead.sales_id, Lead.deleted_at)
    ).execution_options(yield_per=200)
    as_of = utcnow()
    page_facts = {}
    total = 0
    for batch in db.scalars(candidates).partitions():
        facts = inspect_leads(db, batch, as_of=as_of)
        for lead in batch:
            invitation = facts[lead.id]
            if invitation["display_status"] == display_status:
                if offset <= total < offset + size:
                    page_facts[lead.id] = invitation
                total += 1
    return page_facts, total
