import logging
import time
import uuid

from app.schemas.c3 import ReplySequenceInterruptRequest
from app.schemas.hook_business import HookReinstallHistoryReport
from app.schemas.message_text_correction import MessageTextCorrectionRequest

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Request
from sqlalchemy.orm import Session

from app.api.response import ok
from app.core.auth import require_admin_auth
from app.core.config import get_settings
from app.core.database import get_db
from app.core.request_id import get_request_id
from app.core.request_context import ActorContext, get_actor_context
from app.errors import AppError
from app.schemas.wechat import (
    WechatBindingRestoreRequest,
    WechatFriendActivationConfirmRequest,
    WechatMessageIngestRequest,
    WechatSessionScanResultRequest,
)
from app.services import recall_schedule, c3_service, wechat_service, worker_service


router = APIRouter(tags=["wechat-c2"])
logger = logging.getLogger(__name__)


async def _original_native_observations(request: Request):
    from app.contracts.shared_rules import shared_adapter
    rules = shared_adapter('hook_contract_rules')
    if request.headers.get('content-type', '').split(';')[0].strip().lower() != 'application/json':
        raise AppError('HOOK_CONTENT_TYPE_INVALID', '消息上报格式不正确', 415)
    raw = await request.body()
    if len(raw) > rules.MAX_BYTES:
        raise AppError('HOOK_NATIVE_BODY_TOO_LARGE', '消息上报超过大小限制', 413)
    try:
        return rules.validate_envelope(rules.loads(raw))
    except ValueError as exc:
        code = str(exc)
        raise AppError(code if code.startswith('HOOK_CONTRACT_') else 'HOOK_CONTRACT_INVALID', '消息上报格式不正确', 400) from None


@router.post('/workers/{worker_id}/wechat/messages/native-observations')
def native_observations(worker_id: str, payload: dict = Depends(_original_native_observations),
        db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None, alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None, alias='X-Client-Instance-Id')):
    from app.services.hook_native_service import store_observations
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    try:
        response = store_observations(db, worker, payload, x_client_instance_id)
        db.commit()
        return ok(response)
    except Exception:
        db.rollback()
        raise


def _ingest_telemetry_terminal(
    data: object,
) -> tuple[str, str | None]:
    """Project the customer-processing terminal, not merely the HTTP result."""

    settlement = data.get('recovery_settlement') if isinstance(data, dict) else None
    if isinstance(settlement, dict) and settlement.get('disposition') == 'business_cancelled':
        return 'cancelled', settlement.get('reason_code')

    message_batch = data.get("message_batch") if isinstance(data, dict) else None
    batch_status = (
        str(message_batch.get("batch_status") or "")
        if isinstance(message_batch, dict)
        else ""
    )
    if batch_status in {"handoff_created", "recoverable_hold"}:
        reason_codes = (
            list(message_batch.get("reason_codes") or [])
            if isinstance(message_batch, dict)
            else []
        )
        return (
            "failed",
            str(
                message_batch.get("error_code")
                or next(
                    (
                        str(code).strip()
                        for code in reason_codes
                        if str(code).strip()
                    ),
                    "",
                )
                or (
                    "C2_INGEST_RECOVERY_HOLD"
                    if batch_status == "recoverable_hold"
                    else "C2_INGEST_HANDOFF_CREATED"
                )
            )[:64],
        )
    return "succeeded", None


def _record_failed_ingest_stage_best_effort(
    *,
    process_run_id: str | None,
    conversation_id: str,
    worker_id: str,
    stage_stable_key: str,
    attempt: int,
    trace_id: str,
    ingest_started: float,
    error_code: str,
) -> None:
    if not process_run_id:
        return
    try:
        from app.core.database import SessionLocal
        from app.services.observability_service import (
            record_server_stage_best_effort,
        )

        with SessionLocal() as telemetry_db:
            record_server_stage_best_effort(
                telemetry_db,
                process_run_id=process_run_id,
                conversation_id=conversation_id,
                worker_id=worker_id,
                stage_name="c2.message_ingest",
                component="backend",
                attempt=attempt,
                duration_ms=int(
                    round((time.perf_counter() - ingest_started) * 1000)
                ),
                status="failed",
                error_code=str(error_code or "MESSAGE_INGEST_FAILED")[:64],
                trace_id=trace_id,
                stable_key=stage_stable_key,
            )
            telemetry_db.commit()
    except Exception:
        # Failure reporting is explicitly forbidden from affecting ingest.
        logger.warning(
            "failed ingest observability write ignored",
            exc_info=True,
        )


@router.post("/workers/{worker_id}/wechat/sessions/scan-result")
def scan_result(
    worker_id: str,
    payload: WechatSessionScanResultRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
):
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    worker_service.validate_inflight_continuation(worker, None, new_work=True)
    try:
        data = wechat_service.ingest_scan_result(db, worker, payload)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get("/workers/{worker_id}/wechat/sessions/read-targets")
def read_targets(
    worker_id: str,
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
):
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    worker_service.validate_inflight_continuation(worker, None, new_work=True)
    try:
        data = wechat_service.read_targets(db, worker, limit)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get(
    "/workers/{worker_id}/wechat/conversations/{conversation_id}/read-authorization"
)
def read_authorization(
    worker_id: str,
    conversation_id: str,
    continuation_batch_id: str | None = Query(default=None, max_length=36),
    recovery_transaction_id: str | None = Query(default=None, max_length=128),
    action_kind: str | None = Query(default=None, max_length=16),
    source_message_key_digest: str | None = Query(default=None, max_length=64),
    original_authorization_revision: str | None = Query(
        default=None,
        max_length=128,
    ),
    original_read_run_id: str | None = Query(default=None, max_length=128),
    db: Session = Depends(get_db),
    continuation_token: str | None = Header(
        default=None,
        alias="X-C2-Continuation-Token",
        max_length=64,
    ),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(
        default=None,
        alias="X-Client-Instance-Id",
    ),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    worker = worker_service.authenticate_worker_client(
        db,
        worker_id,
        x_worker_token,
        x_client_instance_id,
    )
    from app.services.read_recovery_service import validate_media_recovery_continuation
    validate_media_recovery_continuation(db, worker, conversation_id=conversation_id,
        original_revision=original_authorization_revision, presented_flow_id=x_inflight_flow_id,
        recovery_transaction_id=recovery_transaction_id, action_kind=action_kind,
        source_message_key_digest=source_message_key_digest, original_flow_id=original_read_run_id)
    try:
        data = wechat_service.read_authorization_for_worker(
            db,
            worker=worker,
            conversation_id=conversation_id,
            continuation_batch_id=continuation_batch_id,
            continuation_token=continuation_token,
            recovery_transaction_id=recovery_transaction_id,
            action_kind=action_kind,
            source_message_key_digest=source_message_key_digest,
            original_authorization_revision=original_authorization_revision,
            original_read_run_id=original_read_run_id,
            presented_flow_id=x_inflight_flow_id,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/wechat/conversations/{conversation_id}/activation-confirm")
def confirm_friend_activation(
    worker_id: str,
    conversation_id: str,
    payload: WechatFriendActivationConfirmRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    worker_service.validate_inflight_continuation(worker, x_inflight_flow_id)
    try:
        data = wechat_service.confirm_friend_activation(db, worker, conversation_id, payload)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


async def _original_ingest_json(request: Request) -> dict:
    # Preserve omitted fields: model defaults are not part of the Outbox digest.
    return await request.json()


@router.post("/workers/{worker_id}/wechat/message-text-corrections")
def correct_historical_text(
    worker_id: str,
    payload: MessageTextCorrectionRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    from app.services.message_text_correction_service import append_correction
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    try:
        data = append_correction(db, worker=worker, payload=payload,
            client_instance_id=x_client_instance_id, current_flow_id=x_inflight_flow_id)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/wechat/message-text-corrections/resolution")
def resolve_rejected_correction(
    worker_id: str, payload: MessageTextCorrectionRequest,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
):
    # Same proof/settlement rules, but this lookup can never apply a correction.
    from app.services.message_text_correction_service import append_correction
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    try:
        append_correction(db, worker=worker, payload=payload, client_instance_id=x_client_instance_id,
            current_flow_id=x_inflight_flow_id, resolution_only=True)
        raise RuntimeError("Correction resolution must not accept a correction")
    finally:
        db.rollback()


@router.post("/workers/{worker_id}/wechat/messages/ingest")
def ingest_messages(
    worker_id: str,
    payload: WechatMessageIngestRequest,
    background_tasks: BackgroundTasks,
    original_json: dict = Depends(_original_ingest_json),
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
    x_c2_settlement_token: str | None = Header(
        default=None,
        alias="X-C2-Settlement-Token",
    ),
    x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id"),
    x_process_run_id: str | None = Header(
        default=None,
        alias="X-Process-Run-Id",
    ),
):
    ingest_started = time.perf_counter()
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    if payload.authorization_scope == "fact_settlement":
        from app.services.read_recovery_service import validate_media_recovery_continuation
        validate_media_recovery_continuation(db, worker, conversation_id=payload.conversation_id,
            original_revision=payload.authorization_revision, presented_flow_id=x_inflight_flow_id,
            recovery_transaction_id=payload.evidence.recovery_transaction_id,
            action_kind=payload.evidence.action_kind,
            source_message_key_digest=payload.evidence.source_message_key_digest,
            original_flow_id=payload.read_run_id)
    else:
        from app.services.read_recovery_service import validate_message_continuation
        validate_message_continuation(db, worker, payload, x_inflight_flow_id, raw_payload=original_json)
    telemetry_process_run_id: str | None = None
    telemetry_trace_id = get_request_id()
    telemetry_ingest_stage_key = (
        f"{payload.read_run_id}:{telemetry_trace_id}"
    )
    telemetry_ingest_attempt = 1
    if x_process_run_id:
        try:
            telemetry_process_run_id = str(uuid.UUID(x_process_run_id))
        except (TypeError, ValueError):
            # Observability metadata never participates in business validation.
            telemetry_process_run_id = None
    try:
        if telemetry_process_run_id:
            from app.services.observability_service import (
                next_stage_attempt,
                record_server_stage_best_effort,
            )

            telemetry_ingest_attempt = next_stage_attempt(
                db,
                process_run_id=telemetry_process_run_id,
                stage_name="c2.message_ingest",
            )

            # Establish the server-owned process link before ingest may create
            # a C3 batch or a HandoffEvent. The terminal update below reuses
            # the same stage id and never creates a second attempt.
            record_server_stage_best_effort(
                db,
                process_run_id=telemetry_process_run_id,
                conversation_id=payload.conversation_id,
                worker_id=worker.id,
                stage_name="c2.message_ingest",
                component="backend",
                attempt=telemetry_ingest_attempt,
                duration_ms=None,
                status="running",
                trace_id=telemetry_trace_id,
                stable_key=telemetry_ingest_stage_key,
            )
        data = (
            wechat_service.settle_messages_without_ui(
                db,
                worker,
                payload,
                settlement_token=x_c2_settlement_token,
                presented_flow_id=x_inflight_flow_id,
            )
            if payload.authorization_scope == "fact_settlement"
            else wechat_service.ingest_messages(db, worker, payload, raw_payload=original_json)
        )
        # The HTTP request may safely persist a handoff gate while the
        # customer process itself fails. Do not report that as success.
        telemetry_ingest_status, telemetry_ingest_error_code = (
            _ingest_telemetry_terminal(data)
        )
        if telemetry_process_run_id:
            record_server_stage_best_effort(
                db,
                process_run_id=telemetry_process_run_id,
                conversation_id=payload.conversation_id,
                worker_id=worker.id,
                stage_name="c2.message_ingest",
                component="backend",
                attempt=telemetry_ingest_attempt,
                duration_ms=int(
                    round((time.perf_counter() - ingest_started) * 1000)
                ),
                status=telemetry_ingest_status,
                error_code=telemetry_ingest_error_code,
                trace_id=telemetry_trace_id,
                stable_key=telemetry_ingest_stage_key,
            )
        db.commit()
        message_batch = data.get("message_batch") if isinstance(data, dict) else None
        if (
            payload.authorization_scope == "active_read"
            and isinstance(message_batch, dict)
            and message_batch.get("batch_id")
            and str(message_batch.get("batch_status") or "") in {"collecting", "generating"}
        ):
            claim = c3_service.claim_message_batch_generation(
                db,
                batch_id=str(message_batch["batch_id"]),
            )
            db.commit()
            if claim.get("run"):
                attempt = int(claim["attempt"])
                if get_settings().c3_ai_adapter_mode == "mock":
                    _generate_message_batch(str(message_batch["batch_id"]), attempt)
                else:
                    background_tasks.add_task(
                        _generate_message_batch,
                        str(message_batch["batch_id"]),
                        attempt,
                    )
        return ok(data)
    except AppError as exc:
        db.rollback()
        _record_failed_ingest_stage_best_effort(
            process_run_id=telemetry_process_run_id,
            conversation_id=payload.conversation_id,
            worker_id=worker.id,
            stage_stable_key=telemetry_ingest_stage_key,
            attempt=telemetry_ingest_attempt,
            trace_id=telemetry_trace_id,
            ingest_started=ingest_started,
            error_code=exc.code,
        )
        raise
    except Exception as exc:
        db.rollback()
        _record_failed_ingest_stage_best_effort(
            process_run_id=telemetry_process_run_id,
            conversation_id=payload.conversation_id,
            worker_id=worker.id,
            stage_stable_key=telemetry_ingest_stage_key,
            attempt=telemetry_ingest_attempt,
            trace_id=telemetry_trace_id,
            ingest_started=ingest_started,
            error_code=type(exc).__name__,
        )
        raise


def _generate_message_batch(batch_id: str, expected_generation_attempt: int) -> None:
    from app.core.database import SessionLocal

    db = SessionLocal()
    try:
        c3_service.generate_for_batch(
            db,
            batch_id=batch_id,
            expected_generation_attempt=expected_generation_attempt,
        )
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("C3 message batch generation failed", extra={"batch_id": batch_id})
        raise
    finally:
        db.close()


@router.get("/workers/{worker_id}/wechat/message-batches/{batch_id}")
def get_message_batch(
    worker_id: str,
    batch_id: str,
    background_tasks: BackgroundTasks,
    observe_only: bool = False,
    db: Session = Depends(get_db),
    x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
    x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
):
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    try:
        data = c3_service.get_message_batch_for_worker(db, worker=worker, batch_id=batch_id)
        if data.get("processing") and not observe_only:
            claim = c3_service.claim_message_batch_generation(
                db,
                batch_id=batch_id,
                stale_only=str(data.get("batch_status") or "") != "collecting",
                native_client_admitted=True,
            )
            db.commit()
            if claim.get("run"):
                attempt = int(claim["attempt"])
                if get_settings().c3_ai_adapter_mode == "mock":
                    _generate_message_batch(batch_id, attempt)
                else:
                    background_tasks.add_task(_generate_message_batch, batch_id, attempt)
            if claim.get("terminal"):
                data = c3_service.get_message_batch_for_worker(db, worker=worker, batch_id=batch_id)
        if observe_only:
            data={**data,'observation_only':True,
                'authorization':{'allowed':False,'error_code':'WORKER_OBSERVATION_ONLY'},
                'continuation':{'allowed':False,'error_code':'WORKER_OBSERVATION_ONLY'}}
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get("/conversations/{conversation_id}/wechat-binding")
def conversation_binding(
    conversation_id: str,
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok(wechat_service.get_binding_by_conversation(db, conversation_id))


@router.post("/conversations/{conversation_id}/wechat-binding/restore")
def restore_conversation_binding(
    conversation_id: str,
    payload: WechatBindingRestoreRequest,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    try:
        data = wechat_service.restore_binding(
            db,
            conversation_id=conversation_id,
            reason=payload.reason,
            actor=actor,
        )
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.get("/conversations/{conversation_id}/messages")
def conversation_messages(
    conversation_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok(wechat_service.list_messages(db, conversation_id, page, page_size))


@router.get("/leads/{lead_id}/wechat-bindings")
def lead_wechat_bindings(
    lead_id: str,
    db: Session = Depends(get_db),
    _admin_auth: None = Depends(require_admin_auth),
):
    return ok(wechat_service.get_bindings_by_lead(db, lead_id))


# C3-SEQ-01: cancellation only; this request is not a customer-message fact.


@router.post("/workers/{worker_id}/wechat/message-batches/{batch_id}/interrupt-reply-sequence")
def interrupt_reply_sequence(worker_id: str, batch_id: str, payload: ReplySequenceInterruptRequest,
                             db: Session = Depends(get_db),
                             x_worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
                             x_client_instance_id: str | None = Header(default=None, alias="X-Client-Instance-Id"),
                             x_inflight_flow_id: str | None = Header(default=None, alias="X-Inflight-Flow-Id")):
    from app.services.reply_sequence_service import interrupt_sequence
    try:
        worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
        data = interrupt_sequence(db, worker=worker, batch_id=batch_id, flow_id=x_inflight_flow_id,
                                  evidence=payload.model_dump())
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


from app.schemas.hook_business import HookFriendBinding, HookAccountAction

@router.post('/workers/{worker_id}/wechat/native-bindings')
def native_binding(worker_id: str, payload: HookFriendBinding, request: Request, db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None, alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None, alias='X-Client-Instance-Id')):
    from app.services.hook_business_service import bind_friend
    try:
        worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
        from app.core.request_context import worker_actor_context
        actor = worker_actor_context(request, worker_id=worker.id, worker_name=worker.worker_name)
        data = bind_friend(db, worker, x_client_instance_id, payload, actor=actor)
        db.commit(); return ok(data)
    except Exception:
        db.rollback(); raise


@router.post('/workers/{worker_id}/wechat/native-events/{event_uuid}/dispatch')
def dispatch_native_event(worker_id: str, event_uuid: str, payload: HookAccountAction | None = None, db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None, alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None, alias='X-Client-Instance-Id')):
    from app.services.hook_message_service import dispatch_facts
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        data=dispatch_facts(db,worker,x_client_instance_id,event_uuid,current_account=payload)
        db.commit();return ok(data)
    except Exception:
        db.rollback();raise


from app.schemas.hook_business import HookHistoryCoverage

@router.post('/workers/{worker_id}/wechat/native-history/coverage')
def native_history_coverage(worker_id: str, payload: HookHistoryCoverage, db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None, alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None, alias='X-Client-Instance-Id')):
    from app.services.hook_history_service import accept_coverage
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        data=accept_coverage(db,worker,x_client_instance_id,payload)
        db.commit();return ok(data)
    except Exception:
        db.rollback();raise


from app.schemas.hook_business import HookNativeSendClaim, HookNativeSendBegin, HookNativeSendSettlement

def _native_send_call(kind,worker_id,action_id,payload,db,worker_token,instance,flow,token):
    from app.services import hook_send_service
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,worker_token,instance)
        operation={'claim':hook_send_service.claim_native,'begin':hook_send_service.begin_native,
                   'settle':hook_send_service.reconcile_native}[kind]
        data=operation(db,worker,instance,action_id,payload,flow,token)
        db.commit();return ok(data)
    except AppError as exc:
        if kind == "claim" and exc.code == recall_schedule.WINDOW_CLOSED:
            db.commit()
        else:
            db.rollback()
        raise
    except Exception:
        db.rollback();raise

@router.post('/workers/{worker_id}/wechat/native-replies/{action_id}/claim')
def native_reply_claim(worker_id: str,action_id: str,payload: HookNativeSendClaim,db: Session=Depends(get_db),
        worker_token: str|None=Header(None,alias='X-Worker-Token'),instance: str|None=Header(None,alias='X-Client-Instance-Id'),
        flow: str|None=Header(None,alias='X-Inflight-Flow-Id'),token: int|None=Header(None,alias='X-Task-Lease-Fencing-Token')):
    return _native_send_call('claim',worker_id,action_id,payload,db,worker_token,instance,flow,token)

@router.post('/workers/{worker_id}/wechat/native-replies/{action_id}/begin')
def native_reply_begin(worker_id: str,action_id: str,payload: HookNativeSendBegin,db: Session=Depends(get_db),
        worker_token: str|None=Header(None,alias='X-Worker-Token'),instance: str|None=Header(None,alias='X-Client-Instance-Id'),
        flow: str|None=Header(None,alias='X-Inflight-Flow-Id'),token: int|None=Header(None,alias='X-Task-Lease-Fencing-Token')):
    return _native_send_call('begin',worker_id,action_id,payload,db,worker_token,instance,flow,token)

@router.post('/workers/{worker_id}/wechat/native-replies/{action_id}/settle')
def native_reply_settle(worker_id: str,action_id: str,payload: HookNativeSendSettlement,db: Session=Depends(get_db),
        worker_token: str|None=Header(None,alias='X-Worker-Token'),instance: str|None=Header(None,alias='X-Client-Instance-Id'),
        flow: str|None=Header(None,alias='X-Inflight-Flow-Id'),token: int|None=Header(None,alias='X-Task-Lease-Fencing-Token')):
    return _native_send_call('settle',worker_id,action_id,payload,db,worker_token,instance,flow,token)


from app.schemas.hook_business import HookVoiceResult, HookVoiceParent

@router.post('/workers/{worker_id}/wechat/native-voice/audio-wait')
def native_voice_audio_wait(worker_id: str,payload: HookVoiceParent,db: Session=Depends(get_db),
        x_worker_token: str | None=Header(default=None,alias='X-Worker-Token'),
        x_client_instance_id: str | None=Header(default=None,alias='X-Client-Instance-Id')):
    from app.services.hook_media_service import wait_for_voice_audio
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        data=wait_for_voice_audio(db,worker,x_client_instance_id,payload)
        db.commit();return ok(data)
    except Exception:
        db.rollback();raise

@router.post('/workers/{worker_id}/wechat/native-voice/result')
def native_voice_result(worker_id: str,payload: HookVoiceResult,db: Session=Depends(get_db),
        x_worker_token: str | None=Header(default=None,alias='X-Worker-Token'),
        x_client_instance_id: str | None=Header(default=None,alias='X-Client-Instance-Id')):
    from app.services.hook_media_service import finish_voice
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        data=finish_voice(db,worker,x_client_instance_id,payload)
        db.commit();return ok(data)
    except Exception:
        db.rollback();raise


from app.schemas.hook_business import HookAccountAction, HookWorkRequest

@router.post('/workers/{worker_id}/wechat/reinstall-history')
def finish_reinstall_history(worker_id: str, payload: HookReinstallHistoryReport, db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None, alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None, alias='X-Client-Instance-Id')):
    from app.services.hook_reinstall_history import finish_history_check
    worker = worker_service.authenticate_worker_client(db, worker_id, x_worker_token, x_client_instance_id)
    finish_history_check(db, worker, x_client_instance_id, payload)
    db.commit()
    return ok({'checked': True})


@router.post('/workers/{worker_id}/wechat/native-work')
def native_work_inventory(worker_id: str,payload: HookWorkRequest,db: Session=Depends(get_db),
        x_worker_token: str | None=Header(default=None,alias='X-Worker-Token'),
        x_client_instance_id: str | None=Header(default=None,alias='X-Client-Instance-Id')):
    from app.services.hook_work_service import inventory
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        data=inventory(db,worker,x_client_instance_id,payload)
        db.commit();return ok(data)
    except Exception:
        db.rollback();raise


@router.post('/workers/{worker_id}/wechat/native-replies/{action_id}/observe')
def observe_original_native_send(worker_id: str,action_id: str,payload: HookNativeSendSettlement,db: Session=Depends(get_db),
        x_worker_token: str | None=Header(default=None,alias='X-Worker-Token'),
        x_client_instance_id: str | None=Header(default=None,alias='X-Client-Instance-Id'),
        x_inflight_flow_id: str | None=Header(default=None,alias='X-Inflight-Flow-Id'),
        x_task_lease_fencing_token: int | None=Header(default=None,alias='X-Task-Lease-Fencing-Token')):
    from app.services.hook_send_service import observe_original_send
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        data=observe_original_send(db,worker,x_client_instance_id,action_id,payload,x_inflight_flow_id,x_task_lease_fencing_token)
        db.commit();return ok(data)
    except Exception:
        db.rollback();raise


from app.schemas.hook_business import HookNativeNoTrigger

@router.post('/workers/{worker_id}/wechat/native-replies/{action_id}/not-triggered')
def settle_native_not_triggered(worker_id: str,action_id: str,payload: HookNativeNoTrigger,db: Session=Depends(get_db),
        x_worker_token: str | None=Header(default=None,alias='X-Worker-Token'),
        x_client_instance_id: str | None=Header(default=None,alias='X-Client-Instance-Id'),
        x_inflight_flow_id: str | None=Header(default=None,alias='X-Inflight-Flow-Id'),
        x_task_lease_fencing_token: int | None=Header(default=None,alias='X-Task-Lease-Fencing-Token')):
    from app.services.hook_send_service import settle_no_trigger
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        result=settle_no_trigger(db,worker,x_client_instance_id,action_id,payload,x_inflight_flow_id,x_task_lease_fencing_token)
        db.commit();return ok(result)
    except Exception:db.rollback();raise


from app.schemas.hook_business import HookRecoveryRequest

@router.post('/workers/{worker_id}/wechat/native-recovery')
def recover_native_ack(worker_id: str, payload: HookRecoveryRequest, db: Session=Depends(get_db),
        worker_token: str|None=Header(None,alias='X-Worker-Token'),
        instance: str|None=Header(None,alias='X-Client-Instance-Id')):
    from app.services.hook_recovery_service import reconcile
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,worker_token,instance)
        result=reconcile(db,worker,instance,payload)
        db.commit();return ok(result)
    except Exception:db.rollback();raise


from app.schemas.hook_business import HookRelationshipObservation, HookReinviteRequest

@router.post('/workers/{worker_id}/wechat/native-relationships/observe')
def observe_native_relationship(worker_id: str, payload: HookRelationshipObservation,
        db: Session = Depends(get_db),
        x_worker_token: str | None = Header(default=None,alias='X-Worker-Token'),
        x_client_instance_id: str | None = Header(default=None,alias='X-Client-Instance-Id')):
    from app.services.hook_relationship_service import observe
    try:
        worker=worker_service.authenticate_worker_client(db,worker_id,x_worker_token,x_client_instance_id)
        data=observe(db,worker,x_client_instance_id,payload);db.commit();return ok(data)
    except Exception:
        db.rollback();raise


@router.post('/leads/{lead_id}/wechat/reinvite',dependencies=[Depends(require_admin_auth)])
def reinvite_native_customer(lead_id: str, payload: HookReinviteRequest,
        db: Session = Depends(get_db), actor: ActorContext = Depends(get_actor_context)):
    from app.services.hook_relationship_service import reinvite
    try:
        data=reinvite(db,lead_id,payload,actor);db.commit();return ok(data)
    except Exception:
        db.rollback();raise


@router.get('/leads/{lead_id}/wechat/transfer', dependencies=[Depends(require_admin_auth)])
def preview_native_transfer(lead_id: str, db: Session = Depends(get_db)):
    from app.services.hook_binding_transfer import preview
    return ok(preview(db, lead_id))


from app.schemas.hook_business import HookBindingTransferRequest

@router.post('/leads/{lead_id}/wechat/transfer', dependencies=[Depends(require_admin_auth)])
def authorize_native_transfer(lead_id: str, payload: HookBindingTransferRequest,
        db: Session = Depends(get_db), actor: ActorContext = Depends(get_actor_context)):
    from app.services.hook_binding_transfer import authorize
    try:
        data=authorize(db,lead_id,payload,actor);db.commit();return ok(data)
    except Exception:
        db.rollback();raise


from app.schemas.hook_business import HistoryReviewResolution

@router.get('/leads/{lead_id}/wechat/history-reviews', dependencies=[Depends(require_admin_auth)])
def list_history_reviews(lead_id: str, db: Session = Depends(get_db)):
    from app.services.hook_history_review import list_reviews
    return ok(list_reviews(db, lead_id))


@router.post('/leads/{lead_id}/wechat/history-reviews/{review_id}/resolve', dependencies=[Depends(require_admin_auth)])
def resolve_history_review(lead_id: str, review_id: str, payload: HistoryReviewResolution,
        db: Session = Depends(get_db), actor: ActorContext = Depends(get_actor_context)):
    from app.services.hook_history_review import resolve
    try:
        result = resolve(db, lead_id, review_id, payload, actor)
        db.commit()
        return ok(result)
    except Exception:
        db.rollback()
        raise
