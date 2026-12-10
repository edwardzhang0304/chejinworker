from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy.orm import Session

from app.api.response import ok
from app.core.auth import require_admin_auth
from app.core.database import get_db
from app.core.request_context import ActorContext, get_actor_context, worker_actor_context
from app.enums import TaskResultCode, TaskType
from app.errors import AppError
from app.schemas.task import (
    TaskCancelRequest,
    TaskClaimRequest,
    TaskCommentRequest,
    TaskCompleteRequest,
    TaskCreate,
    TaskEvidenceRequest,
    TaskFailRequest,
    TaskLeaseRenewRequest,
    TaskStepRequest,
)
from app.services import task_service, worker_service


router = APIRouter(tags=["tasks"])


@router.get("/tasks")
def list_tasks(
    task_type: str | None = None,
    status: str | None = None,
    result_code: str | None = None,
    error_code: str | None = None,
    block_code: str | None = None,
    sales_id: str | None = None,
    worker_id: str | None = None,
    keyword: str | None = None,
    created_from: str | None = None,
    created_to: str | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok(
        task_service.list_tasks(
            db,
            task_type=task_type,
            status=status,
            result_code=result_code,
            error_code=error_code,
            block_code=block_code,
            sales_id=sales_id,
            worker_id=worker_id,
            keyword=keyword,
            created_from=created_from,
            created_to=created_to,
            page=page,
            page_size=page_size,
        )
    )


@router.post("/tasks")
def create_task(
    payload: TaskCreate,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        if payload.task_type != TaskType.add_friend:
            raise AppError("TASK_TYPE_NOT_SUPPORTED", "当前阶段仅支持 add_friend 任务", 400)
        data = task_service.create_add_friend_task(
            db,
            lead_id=payload.lead_id,
            sales_id=payload.sales_id,
            worker_id=payload.worker_id,
            remark=payload.remark,
            actor=actor,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get("/tasks/{task_id}")
def get_task(
    task_id: str,
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok(task_service.task_to_detail(task_service.get_task_or_404(db, task_id)))


@router.get("/tasks/{task_id}/events")
def get_task_events(
    task_id: str,
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok({"items": task_service.task_events(db, task_id)})


@router.post("/tasks/{task_id}/comments")
def add_comment(
    task_id: str,
    payload: TaskCommentRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        data = task_service.add_comment(db, task_id, payload.content, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/cancel")
def cancel_task(
    task_id: str,
    payload: TaskCancelRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        data = task_service.cancel_task(db, task_id, payload.reason, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/claim")
def claim_task(
    task_id: str,
    payload: TaskClaimRequest,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        worker = worker_service.authenticate_worker_client(
            db, payload.worker_id, x_worker_token, x_client_instance_id
        )
        inflight = dict(worker.inflight_flow_state or {})
        # A paused worker with no registered flow must reach the normal claim
        # readiness gate so callers receive WORKER_OFFLINE/NOT_ACCEPTING_TASKS
        # instead of an unrelated continuation-token error. Any presented
        # flow, or any registered flow, still requires exact continuation
        # validation below.
        if x_inflight_flow_id or inflight.get("flow_id"):
            worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
        allow_c2_draining_reply = bool(
            worker.run_status == "paused"
            and inflight.get("status") == "draining"
            and inflight.get("flow_id") == x_inflight_flow_id
            and inflight.get("flow_kind") == "c2_read"
            and payload.claim_source == "c2_conversation_flow"
            and payload.conversation_id
        )
        allow_exact_registered_task = bool(
            worker.run_status == "paused"
            and inflight.get("status") == "draining"
            and inflight.get("flow_id") == x_inflight_flow_id == task_id
            and inflight.get("flow_kind") in {"task", "chat_reply"}
        )
        actor = worker_actor_context(request, worker_id=worker.id, worker_name=worker.worker_name)
        data = task_service.claim_task(
            db,
            task_id,
            payload.worker_id,
            payload.current_step,
            payload.remark,
            actor,
            require_worker_ready=True,
            supports_wechat_search=request.headers.get("X-Contact-Search") == "phone-wechat-v1",
            allow_registered_draining_flow=(
                allow_c2_draining_reply or allow_exact_registered_task
            ),
            claim_source=payload.claim_source,
            conversation_id=payload.conversation_id,
            client_instance_id=x_client_instance_id,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/lease/renew")
def renew_task_lease(
    task_id: str,
    payload: TaskLeaseRenewRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker = worker_service.authenticate_worker_client(
            db,
            task.worker_id or "",
            x_worker_token,
            x_client_instance_id,
        )
        worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
        data = task_service.renew_task_lease(
            db,
            task_id,
            worker_id=worker.id,
            client_instance_id=x_client_instance_id,
            lease_fencing_token=payload.lease_fencing_token,
            current_step=payload.current_step,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/step")
def update_step(
    task_id: str,
    payload: TaskStepRequest,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_task_lease_fencing_token: int | None = Header(default=None, alias="X-Task-Lease-Fencing-Token"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker = worker_service.authenticate_worker_client(db, task.worker_id or "", x_worker_token, x_client_instance_id)
        worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
        task_service.validate_task_lease(
            task,
            worker_id=worker.id,
            client_instance_id=x_client_instance_id,
            lease_fencing_token=x_task_lease_fencing_token,
        )
        actor = worker_actor_context(request, worker_id=worker.id, worker_name=worker.worker_name)
        data = task_service.update_step(db, task_id, payload.current_step, payload.remark, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/invite-sent")
def invite_sent(
    task_id: str,
    payload: TaskCompleteRequest,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_task_lease_fencing_token: int | None = Header(default=None, alias="X-Task-Lease-Fencing-Token"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker = worker_service.authenticate_worker_client(db, task.worker_id or "", x_worker_token, x_client_instance_id)
        worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
        actor = worker_actor_context(request, worker_id=worker.id, worker_name=worker.worker_name)
        if payload.settlement_only:
            data = task_service.settle_add_friend_success(
                db, task_id, worker.id, x_client_instance_id,
                x_inflight_flow_id, x_task_lease_fencing_token,
                TaskResultCode.invite_sent, payload.remark, actor,
            )
            from app.services.contact_search import retain_steps
            retain_steps(db, task, payload.search_steps)
            db.commit()
            return ok(data)
        task_service.validate_task_lease(
            task,
            worker_id=worker.id,
            client_instance_id=x_client_instance_id,
            lease_fencing_token=x_task_lease_fencing_token,
        )
        data = task_service.complete_task(db, task_id, TaskResultCode.invite_sent, payload.remark, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/already-friend")
def already_friend(
    task_id: str,
    payload: TaskCompleteRequest,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_task_lease_fencing_token: int | None = Header(default=None, alias="X-Task-Lease-Fencing-Token"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker = worker_service.authenticate_worker_client(db, task.worker_id or "", x_worker_token, x_client_instance_id)
        worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
        actor = worker_actor_context(request, worker_id=worker.id, worker_name=worker.worker_name)
        if payload.settlement_only:
            data = task_service.settle_add_friend_success(
                db, task_id, worker.id, x_client_instance_id,
                x_inflight_flow_id, x_task_lease_fencing_token,
                TaskResultCode.already_friend, payload.remark, actor,
            )
            from app.services.contact_search import retain_steps
            retain_steps(db, task, payload.search_steps)
            db.commit()
            return ok(data)
        task_service.validate_task_lease(
            task,
            worker_id=worker.id,
            client_instance_id=x_client_instance_id,
            lease_fencing_token=x_task_lease_fencing_token,
        )
        data = task_service.complete_task(db, task_id, TaskResultCode.already_friend, payload.remark, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/fail")
def fail_task(
    task_id: str,
    payload: TaskFailRequest,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_task_lease_fencing_token: int | None = Header(default=None, alias="X-Task-Lease-Fencing-Token"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker = worker_service.authenticate_worker_client(db, task.worker_id or "", x_worker_token, x_client_instance_id)
        if "pre_send_read_failure" in payload.evidence or "historical_text_correction_pending" in payload.evidence:
            from app.services.pre_send_read_recovery import settle
            data = settle(db, worker=worker, payload=payload, task_id=task_id,
                          flow_id=x_inflight_flow_id, client_instance_id=x_client_instance_id,
                          lease_fencing_token=x_task_lease_fencing_token)
            db.commit()
            return ok(data)
        worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
        actor = worker_actor_context(request, worker_id=worker.id, worker_name=worker.worker_name)
        if payload.error_code == task_service.TECHNICAL_BUBBLE_GROUPING_ERROR:
            from app.services.reply_read_failure import settle
            data = settle(db, worker=worker, task_id=task_id,
                          client_instance_id=x_client_instance_id, flow_id=x_inflight_flow_id,
                          fencing=x_task_lease_fencing_token, payload=payload, actor=actor)
            db.commit()
            return ok(data)
        is_pending_reply_recovery = (
            task.task_type == "chat_reply"
            and task.status == "pending"
        )
        if payload.settlement_only:
            data = task_service.settle_add_friend_failure(
                db, task_id, worker.id, x_client_instance_id,
                x_inflight_flow_id, x_task_lease_fencing_token,
                payload.error_code, payload.failure_step, payload.failure_remark, actor,
            )
            from app.services.contact_search import retain_steps
            retain_steps(db, task, payload.search_steps, failure_code=payload.error_code, observation=payload.contact_observation)
            db.commit()
            return ok(data)
        if not is_pending_reply_recovery:
            task_service.validate_task_lease(
                task,
                worker_id=worker.id,
                client_instance_id=x_client_instance_id,
                lease_fencing_token=x_task_lease_fencing_token,
            )
        data = task_service.fail_task(
            db,
            task_id,
            payload.error_code,
            payload.failure_step,
            payload.failure_remark,
            actor,
            allow_pending_chat_reply_recovery=True,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/tasks/{task_id}/evidences")
def add_task_evidence(
    task_id: str,
    payload: TaskEvidenceRequest,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker_id = task.worker_id
        worker = worker_service.authenticate_worker_client(db, worker_id or "", x_worker_token, x_client_instance_id)
        worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
        worker_id = worker.id
        data = task_service.add_evidence(
            db,
            task_id,
            worker_id=worker_id,
            evidence_type=payload.evidence_type,
            file_name=payload.file_name,
            storage_url=payload.storage_url,
            content=payload.content,
            error_code=payload.error_code,
            remark=payload.remark,
            metadata=payload.metadata,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


from app.schemas.hook_business import HookAccountAction, HookInviteSubmission

@router.post('/tasks/{task_id}/hook-invite/prepare')
def prepare_hook_invite(task_id: str, payload: HookAccountAction, request: Request, db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None, alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None, alias='X-Client-Instance-Id'),
        x_inflight_flow_id: str | None = Header(default=None, alias='X-Inflight-Flow-Id'),
        x_task_lease_fencing_token: int | None = Header(default=None, alias='X-Task-Lease-Fencing-Token')):
    from app.services.hook_business_service import prepare_invite
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker = worker_service.authenticate_worker_client(db, task.worker_id or '', x_worker_token, x_client_instance_id)
        data = prepare_invite(db, worker, x_client_instance_id, task_id, payload, x_inflight_flow_id, x_task_lease_fencing_token,
                              supports_wechat=request.headers.get('X-Contact-Search')=='phone-wechat-v1')
        db.commit(); return ok(data)
    except Exception:
        db.rollback(); raise

@router.post('/tasks/{task_id}/hook-invite/submitted')
def submitted_hook_invite(task_id: str, payload: HookInviteSubmission, request: Request, db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None, alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None, alias='X-Client-Instance-Id'),
        x_inflight_flow_id: str | None = Header(default=None, alias='X-Inflight-Flow-Id'),
        x_task_lease_fencing_token: int | None = Header(default=None, alias='X-Task-Lease-Fencing-Token')):
    from app.services.hook_business_service import submit_invite
    try:
        task = task_service.get_task_or_404(db, task_id)
        worker = worker_service.authenticate_worker_client(db, task.worker_id or '', x_worker_token, x_client_instance_id)
        actor = worker_actor_context(request, worker_id=worker.id, worker_name=worker.worker_name)
        data = submit_invite(db, worker, x_client_instance_id, task_id, payload, x_inflight_flow_id, x_task_lease_fencing_token, actor)
        db.commit(); return ok(data)
    except Exception:
        db.rollback(); raise
