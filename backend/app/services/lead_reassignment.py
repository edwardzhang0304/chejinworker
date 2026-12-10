from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from app.errors import AppError
from app.enums import AssignmentType
from app.models.base import utcnow
from app.models.lead import Lead, LeadAssignment
from app.models.operations import ReassignmentBatch
from app.services.assignment_service import available_sales
from app.services.audit_service import write_log
from app.services.followup_eligibility import lock_leads
from app.services.lead_invitations import inspect_leads
from app.services.task_service import create_add_friend_task


def preview(db, ids):
    leads = list(db.scalars(select(Lead).where(Lead.id.in_(ids))))
    data = inspect_leads(db, leads)
    by_id = {lead.id: lead for lead in leads}
    return {
        "sales": [{"id": s.id, "name": s.sales_name} for s in available_sales(db, lock=False)],
        "items": [
            {
                "id": i,
                "name": by_id[i].customer_name,
                "sales": by_id[i].sales.sales_name if by_id[i].sales else None,
                "previous_task": data[i]["history"][0]["task_id"]
                if data[i]["history"]
                else None,
                **{k: v for k, v in data[i].items() if k != "history"},
            }
            if i in data
            else {
                "id": i,
                "name": "线索不存在",
                "eligible": False,
                "reason": "线索不存在",
            }
            for i in ids
        ],
    }


def prior(db, key, actor):
    row = db.get(ReassignmentBatch, key)
    if row and row.operator_id != str(actor.operator_id):
        raise AppError("BATCH_NOT_FOUND", "找不到本次操作", 404)
    return row


def confirm(db, ids, sales_id, key, actor, expected_tasks):
    command = {
        "lead_ids": sorted(ids),
        "sales_id": sales_id,
        "expected_tasks": expected_tasks,
    }
    # Claim the confirmation before reading eligibility. Concurrent retries
    # share its committed result; a new batch still checks the latest task.
    row = ReassignmentBatch(
        id=key, operator_id=str(actor.operator_id), request=command, result={}
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        recorded = prior(db, key, actor)
        if recorded and recorded.request == command:
            return recorded.result
        raise AppError(
            "BATCH_KEY_CONFLICT", "该确认编号已用于另一批操作", 409
        ) from None
    leads = lock_leads(db, ids)
    sales = next((s for s in available_sales(db) if s.id == sales_id), None)
    facts = inspect_leads(db, list(leads.values()))
    result = {
        "batch_id": key,
        "sales_name": sales.sales_name if sales else None,
        "succeeded": 0,
        "skipped": 0,
        "failed": 0,
        "items": [],
    }
    for lead_id in ids:
        lead = leads.get(lead_id)
        item = {
            "id": lead_id,
            "name": lead.customer_name if lead else "线索不存在",
            "status": "skipped",
        }
        if not lead or not facts[lead_id]["eligible"]:
            item["reason"] = facts.get(lead_id, {}).get("reason") or "线索不存在"
        elif lead_id not in expected_tasks or expected_tasks[lead_id] != (
            facts[lead_id]["history"][0]["task_id"]
            if facts[lead_id]["history"]
            else None
        ):
            item["reason"] = "未在预览确认范围内，或原任务已变化"
        elif not sales:
            item.update(status="failed", reason="接手销售已停用或已切换为仅回复")
        else:
            try:
                with db.begin_nested():
                    original = lead.sales_id
                    lead.sales_id, lead.assigned_at, lead.status, lead.assign_status = (
                        sales.id,
                        utcnow(),
                        "assigned",
                        "assigned",
                    )
                    lead.assign_failure_reason = None
                    db.add(
                        LeadAssignment(
                            lead_id=lead_id,
                            from_sales_id=original,
                            to_sales_id=sales.id,
                            operator_id=str(actor.operator_id),
                            assignment_type=AssignmentType.manual.value,
                            assignment_status="succeeded",
                            remark="运营指定销售",
                        )
                    )
                    task = create_add_friend_task(
                        db, lead_id=lead_id, sales_id=sales.id, actor=actor
                    )
                    if not task["created"]:
                        raise AppError("ACTIVE_TASK", "已有在途任务", 409)
                    if facts[lead_id]["history"]:
                        from app.models.task import Task, TaskEvidence

                        predecessor = facts[lead_id]["history"][0]["task_id"]
                        db.get(Task, task["task"]["id"]).original_task_id = predecessor
                        db.add(
                            TaskEvidence(
                                task_id=task["task"]["id"],
                                evidence_type="manual_reassignment",
                                extra_metadata={
                                    "previous_task": predecessor,
                                    "batch_id": key,
                                },
                            )
                        )
                    write_log(
                        db,
                        actor,
                        event_type="lead_manual_assigned",
                        module="assignment",
                        target_type="lead",
                        target_id=lead_id,
                        lead_id=lead_id,
                        metadata={
                            "batch_id": key,
                            "sales_id": sales.id,
                            "task_id": task["task"]["id"],
                        },
                    )
                    item.update(status="succeeded", task_id=task["task"]["id"])
            except AppError as exc:
                item.update(status="failed", reason=exc.message)
        result[item["status"]] += 1
        result["items"].append(item)
    row.result = result
    db.commit()
    return result


def list_batches(db, actor, page, size):
    rows = list(
        db.scalars(
            select(ReassignmentBatch)
            .where(ReassignmentBatch.operator_id == str(actor.operator_id))
            .order_by(ReassignmentBatch.created_at.desc(), ReassignmentBatch.id.desc())
            .offset((page - 1) * size)
            .limit(size + 1)
        )
    )
    return {
        "items": [
            {
                "id": b.id,
                "count": len(b.request["lead_ids"]),
                "sales": b.result.get("sales_name") or "待核对",
                "at": b.created_at,
            }
            for b in rows[:size]
        ],
        "has_more": len(rows) > size,
    }
