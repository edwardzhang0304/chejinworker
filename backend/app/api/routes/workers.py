from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.orm import Session

from app.api.response import ok
from app.core.auth import require_admin_auth
from app.core.database import get_db
from app.core.request_context import ActorContext, get_actor_context, worker_actor_context
from app.schemas.worker import (
    WorkerClientBindRequest,
    WorkerCreate,
    WorkerHeartbeat,
    WorkerInflightFlowFinishRequest,
    WorkerInflightFlowStartRequest,
    WorkerLegacyMediaRecoverySettleRequest,
    WorkerResetBindingRequest,
    WorkerRunStatusRequest,
    WorkerUpdate,
    WorkerVisionCredential,
)
from app.services import task_service, worker_service, worker_vision_credential_service
from app.errors import AppError


router = APIRouter(tags=["workers"])


@router.get("/workers")
def list_workers(
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok({"items": worker_service.list_workers(db)})


@router.post("/workers")
def create_worker(
    payload: WorkerCreate,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        data = worker_service.create_worker(db, payload, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get("/workers/{worker_id}")
def get_worker(
    worker_id: str,
    include_token: bool = True,
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok(worker_service.get_worker_detail(db, worker_id, include_token=include_token))


@router.put("/workers/{worker_id}")
def update_worker(
    worker_id: str,
    payload: WorkerUpdate,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        data = worker_service.update_worker(db, worker_id, payload, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/enable")
def enable_worker(
    worker_id: str,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        data = worker_service.set_worker_enabled(db, worker_id, True, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/disable")
def disable_worker(
    worker_id: str,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        data = worker_service.set_worker_enabled(db, worker_id, False, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/heartbeat")
def heartbeat_worker(
    worker_id: str,
    payload: WorkerHeartbeat,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
):
    try:
        data = worker_service.heartbeat_worker(db, worker_id, x_worker_token, payload,
            actor=worker_actor_context(request, worker_id=worker_id, worker_name="客户端操作"))
        db.commit()
        reference = getattr(request.app.state, "clock_reference", None)
        if reference is not None:
            data["clock_reference"] = reference.snapshot()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/client-bind")
def bind_worker_client(
    worker_id: str,
    payload: WorkerClientBindRequest,
    db: Session = Depends(get_db),
):
    try:
        data = worker_service.bind_worker_client(db, worker_id, payload)
        db.commit()
        return ok(data)
    except AppError as exc:
        if exc.code == "WORKER_CLIENT_ALREADY_BOUND":
            # Persist the verified conflict without granting the caller a binding.
            db.commit()
        else:
            db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/run-status")
def set_worker_run_status(
    worker_id: str,
    payload: WorkerRunStatusRequest,
    request: Request,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
):
    try:
        data = worker_service.set_worker_run_status(db, worker_id, x_worker_token, payload,
            actor=worker_actor_context(request, worker_id=worker_id, worker_name="客户端操作"))
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/inflight-flow/start")
def start_worker_inflight_flow(
    worker_id: str,
    payload: WorkerInflightFlowStartRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
):
    try:
        worker = worker_service.authenticate_worker_client(
            db, worker_id, x_worker_token, x_client_instance_id
        )
        data = worker_service.start_inflight_flow(db, worker, payload)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/inflight-flow/finish")
def finish_worker_inflight_flow(
    request: Request,
    worker_id: str,
    payload: WorkerInflightFlowFinishRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    try:
        worker = worker_service.authenticate_worker_client(
            db, worker_id, x_worker_token, x_client_instance_id
        )
        # The locked service validates the current Flow or its exact durable
        # settlement receipt; a paused client may replay a lost response.
        if x_inflight_flow_id != payload.flow_id:
            raise AppError("WORKER_INFLIGHT_FLOW_MISMATCH", "在途流程凭证不匹配", 409)
        actor = worker_actor_context(
            request, worker_id=worker.id, worker_name=worker.worker_name
        )
        data = worker_service.finish_inflight_flow(db, worker, payload, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/legacy-media-recovery/settle")
def settle_worker_legacy_media_recovery(
    request: Request,
    worker_id: str,
    payload: WorkerLegacyMediaRecoverySettleRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(
        default=None,
        alias="X-Client-Instance-Id",
    ),
):
    """Settle an upgrade-only media record without accepting a message."""

    try:
        worker = worker_service.authenticate_worker_client(
            db,
            worker_id,
            x_worker_token,
            x_client_instance_id,
        )
        actor = worker_actor_context(
            request,
            worker_id=worker.id,
            worker_name=worker.worker_name,
        )
        data = worker_service.settle_legacy_media_recovery(
            db,
            worker,
            payload,
            actor,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get("/workers/{worker_id}/tasks/pull")
def pull_worker_task(
    worker_id: str,
    x_contact_search: str | None = Header(default=None, alias="X-Contact-Search"),
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
):
    try:
        worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
        worker_service.validate_inflight_continuation(worker, None, new_work=True)
        data = task_service.pull_task_for_worker(db, worker, supports_wechat_search=x_contact_search == "phone-wechat-v1")
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/reset-binding")
def reset_worker_binding(
    worker_id: str,
    payload: WorkerResetBindingRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
    _admin_auth: None = Depends(require_admin_auth),
):
    try:
        data = worker_service.reset_worker_binding(
            db, worker_id, actor, payload.mode, replace_client_instance_id=payload.replace_client_instance_id,
            preserve_binding=payload.preserve_binding, binding_revision=payload.binding_revision,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.put("/workers/{worker_id}/vision-credential")
def set_vision_credential(
    worker_id: str,
    payload: WorkerVisionCredential,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    try:
        worker = worker_service._lock_worker(db, worker_id)
        data = worker_vision_credential_service.save_credential(db, worker, payload.vision_api_key, actor)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.delete("/workers/{worker_id}/vision-credential")
def clear_vision_credential(
    worker_id: str,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    try:
        worker = worker_service._lock_worker(db, worker_id)
        data = worker_vision_credential_service.save_credential(db, worker, None, actor, clear=True)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get("/workers/{worker_id}/vision-credential")
def get_vision_credential(
    worker_id: str,
    x_worker_token: str | None = Header(default=None),
    x_client_instance_id: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    worker_service._lock_worker(db, worker_id)
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    if worker.client_binding_state != "bound" or not worker.client_instance_id or not x_client_instance_id:
        raise AppError("WORKER_CLIENT_BINDING_INVALID", "客户端未绑定或绑定已失效，请重新绑定", 401)
    return ok(worker_vision_credential_service.read_credential(worker))
