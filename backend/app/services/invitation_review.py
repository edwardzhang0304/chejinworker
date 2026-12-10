from sqlalchemy import select
from app.models.task import Task, TaskEvidence
from app.services.audit_service import write_log
from app.services.task_ownership import unclaimed_add_friend


def has_late_match(db, lead_id):
    return (
        db.scalar(
            select(TaskEvidence.id)
            .join(Task)
            .where(
                Task.lead_id == lead_id,
                TaskEvidence.evidence_type == "late_friend_match",
            )
            .limit(1)
        )
        is not None
    )


def late_match(db, task, worker, payload, proof, peer, actor):
    old = db.scalar(
        select(TaskEvidence).where(
            TaskEvidence.task_id == task.id,
            TaskEvidence.evidence_type == "late_friend_match",
        )
    )
    if old:
        return {"late_match": True, "review_required": True}
    db.add(
        TaskEvidence(
            task_id=task.id,
            worker_id=worker.id,
            evidence_type="late_friend_match",
            extra_metadata={
                "original_account": payload.self_wxid,
                "peer": peer,
                "submission_id": proof.id,
                "snapshot_sha256": payload.raw_evidence_digest,
            },
        )
    )
    from app.services.task_service import cancel_task

    descendants = (
        select(Task.id)
        .where(Task.original_task_id == task.id, Task.lead_id == task.lead_id)
        .cte("followup_tasks", recursive=True)
    )
    descendants = descendants.union(
        select(Task.id).where(
            Task.original_task_id == descendants.c.id, Task.lead_id == task.lead_id
        )
    )
    for successor in db.scalars(
        select(Task)
        .where(Task.id.in_(select(descendants.c.id)), Task.deleted_at.is_(None))
        .order_by(Task.id)
        .with_for_update()
    ):
        if unclaimed_add_friend(successor):
            cancel_task(
                db, successor.id, "原销售微信已核实好友通过，撤销本次待加动作", actor
            )
        else:
            write_log(
                db,
                actor,
                event_type="late_friend_review",
                module="assignment",
                target_type="task",
                target_id=successor.id,
                lead_id=task.lead_id,
                metadata={
                    "prior_task": task.id,
                    "reason": "原号迟到通过，新任务已有动作，核对原回执",
                },
            )
    db.flush()
    return {"late_match": True, "review_required": True}
