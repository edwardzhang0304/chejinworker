"""Automatic allocation has no authority over business data or Worker binding."""
import hashlib
import re
import secrets
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from app.contracts.shared_rules import shared_adapter
from app.errors import AppError
from app.models.hook_installation import HookInstallation, HookRdvReset


def allocate(db, application_id, installation_proof):
    rules = shared_adapter("hook_rdv_rules")
    if not rules.valid_application_id(application_id):
        raise AppError("HOOK_RDV_APPLICATION_INVALID", "安装申请编号无效", 422)
    # Generated automatically on the PC before the first request; no human code.
    if not isinstance(installation_proof, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", installation_proof):
        raise AppError("HOOK_RDV_PROOF_INVALID", "本机安装申请凭证无效，请保留原安装目录", 403)
    proof_hash = hashlib.sha256(installation_proof.encode("ascii")).hexdigest()

    def existing():
        row = db.scalar(select(HookInstallation).where(HookInstallation.application_id == application_id))
        if row is None:
            return None
        if not secrets.compare_digest(row.proof_hash, proof_hash):
            raise AppError("HOOK_RDV_PROOF_MISMATCH", "安装申请与原凭证不一致，请保留原配置", 403)
        return {"application_id": row.application_id, "rdv": row.rdv}

    if result := existing():
        return result
    for _ in range(rules.MAX_CANDIDATES):
        rdv = f"{rules.MIN_RDV + secrets.randbelow(rules.MAX_RDV-rules.MIN_RDV+1):08x}"
        try:
            with db.begin_nested():
                db.add(HookInstallation(application_id=application_id, proof_hash=proof_hash, rdv=rdv))
                db.flush()
            return {"application_id": application_id, "rdv": rdv}
        except IntegrityError:
            if result := existing():
                return result  # A concurrent retry already committed this allocation.
    raise AppError("HOOK_RDV_ALLOCATION_BUSY", "分配暂未完成，请保留原申请后重试", 503)



def original_identity(db, worker):
    """Use the authoritative pre-reset identity, including for older pending resets."""
    from app.models.audit import OperationLog

    if worker.hook_self_wxid and worker.hook_account_epoch and worker.hook_sales_id:
        return {"self_wxid": worker.hook_self_wxid, "sales_id": worker.hook_sales_id,
                "account_epoch": worker.hook_account_epoch}
    reset = db.get(HookRdvReset, worker.id)
    if not reset or not reset.old_self_wxid:
        return None
    saved = (worker.hook_runtime_context or {}).get("reset_original") or {}
    if saved.get("self_wxid") == reset.old_self_wxid and saved.get("account_epoch") and saved.get("sales_id"):
        return saved
    log = db.scalar(select(OperationLog).where(
        OperationLog.target_type == "worker", OperationLog.target_id == worker.id,
        OperationLog.event_type == "worker_binding_reset",
    ).order_by(OperationLog.created_at.desc()).limit(1))
    before = (log.before_data or {}) if log else {}
    original = before.get("hook_context") or {}
    if (before.get("client_instance_id") != reset.client_instance_id
            or original.get("self_wxid") != reset.old_self_wxid
            or not original.get("sales_id") or not original.get("account_epoch")):
        return None
    return {key: original[key] for key in ("self_wxid", "sales_id", "account_epoch")}


def record_reset(db, worker, old_self_wxid=None):
    """Remember the previous token only as proof of the reset installation."""
    import uuid
    from app.models.base import utcnow
    if not worker.client_instance_id or not (worker.hook_self_wxid or worker.hook_runtime_context):
        return
    row = db.get(HookRdvReset, worker.id)
    if row is None:
        row = HookRdvReset(worker_id=worker.id)
        db.add(row)
    row.token_hash = worker.worker_token_hash
    row.client_instance_id = worker.client_instance_id
    row.old_self_wxid = old_self_wxid or worker.hook_self_wxid
    row.application_id = str(uuid.uuid4())
    row.created_at = utcnow()


def prepare_reset(db, worker_id, token, client_instance_id):
    from app.models.worker import Worker
    from app.services.worker_token_service import hash_worker_token
    from app.services.worker_service import worker_settlement_wait_reason
    worker = db.scalar(select(Worker).where(Worker.id == worker_id).with_for_update())
    row = db.get(HookRdvReset, worker_id)
    if (worker is None or worker.deleted_at or row is None or not token
            or not secrets.compare_digest(row.token_hash, hash_worker_token(token))
            or row.client_instance_id != client_instance_id):
        raise AppError("HOOK_RDV_RESET_REQUIRED", "请先在后台重置原 Worker 绑定", 403)
    if (worker.hook_runtime_context or {}).get("reset_mode") != "switch_account":
        raise AppError("HOOK_SWITCH_NOT_SELECTED", "请先在后台明确选择换绑微信", 409)
    if worker.client_binding_state != "reset_required" or worker.run_status != "paused":
        raise AppError("HOOK_RDV_RESET_REQUIRED", "当前不处于重置绑定后的准备阶段", 409)
    if worker_settlement_wait_reason(db, worker):
        raise AppError("HOOK_RDV_SETTLEMENT_REQUIRED", "原任务尚未安全收尾，原记录保留", 409)
    # The stable application ID makes lost responses/repeated Prepare idempotent.
    proof = hashlib.sha256((row.token_hash + row.application_id).encode()).hexdigest()[:43]
    return allocate(db, row.application_id, proof)


def _unused_switch_profile(db, reset, original_wxid, application_id, rdv):
    if not reset or reset.old_self_wxid != original_wxid or reset.application_id != application_id:
        return False
    return db.scalar(select(HookInstallation.id).where(
        HookInstallation.application_id == application_id, HookInstallation.rdv == rdv,
        HookInstallation.worker_id.is_(None), HookInstallation.self_wxid.is_(None),
    ).with_for_update()) is not None


def original_profile(db, worker_id, token, instance):
    """Return the verified original profile, including a legacy one without RDV."""
    from app.services.worker_service import _lock_worker, authenticate_worker_client, worker_settlement_wait_reason
    from app.models.sales import Sales
    worker = _lock_worker(db, worker_id)
    authenticate_worker_client(db, worker_id, token, instance)
    state = worker.hook_runtime_context or {}
    if (not worker.client_instance_id or worker.client_binding_state != "bound"
            or state.get("reset_mode") != "same_account" or worker.run_status not in {"faulted", "paused"}
            or state.get("reason_code") != "HOOK_REINSTALL_ORIGINAL_PROFILE_REQUIRED"
            or not worker.hook_self_wxid or state.get("observed_self_wxid") != worker.hook_self_wxid
            or not db.scalar(select(Sales.id).where(Sales.id == worker.hook_sales_id,
                Sales.worker_id == worker.id, Sales.enabled.is_(True), Sales.deleted_at.is_(None)))):
        raise AppError("HOOK_REINSTALL_NOT_CONFIRMED", "请先绑定客户端并登录原工作微信核验身份", 409)
    if worker_settlement_wait_reason(db, worker):
        raise AppError("HOOK_RDV_SETTLEMENT_REQUIRED", "原任务尚未安全收尾", 409)
    original = db.scalar(select(HookInstallation).where(HookInstallation.self_wxid == worker.hook_self_wxid))
    if original is None:
        if _unused_switch_profile(db, db.get(HookRdvReset, worker.id), worker.hook_self_wxid,
                                  state.get("rdv_application_id"), state.get("rdv")):
            return {"profile_mode": "legacy_without_rdv"}
        raise AppError("HOOK_RDV_ALLOCATION_MISSING", "未找到原微信的安装配置", 409)
    if original.worker_id != worker.id:
        raise AppError("HOOK_RDV_CONFIGURATION_MISMATCH", "原微信的配置归属不一致", 409)
    return {"rdv": original.rdv, "application_id": original.application_id}


def verify_account(db, worker, context):
    """Claim an already prepared seed after the original identity gates.

    No allocation or restart after login. Legacy upgrades keep their configuration.
    Old-account switching is outside this workflow and cannot reassign a seed.
    """
    reset = db.get(HookRdvReset, worker.id)
    state = worker.hook_runtime_context or {}
    required = bool(state.get("rdv_required"))
    if required and state.get("reset_mode") != "switch_account":
        # A pre-upgrade operator may have already run Prepare-New-WeChat.
        # Only its persisted, reset-specific allocation proves that choice.
        if not reset or context.rdv_application_id != reset.application_id:
            return {"code": "HOOK_RESET_CHOICE_REQUIRED"}
    if state.get("reset_mode") == "same_account":
        from app.services.worker_service import worker_settlement_wait_reason
        if worker_settlement_wait_reason(db, worker):
            return {"code": "HOOK_RDV_SETTLEMENT_REQUIRED"}
        original = db.scalar(select(HookInstallation).where(
            HookInstallation.self_wxid == worker.hook_self_wxid))
        if original and original.worker_id != worker.id:
            return {"code": "HOOK_RDV_CONFIGURATION_MISMATCH"}
        if original and (original.application_id != context.rdv_application_id or original.rdv != context.rdv):
            # Restore the owned profile even when the current shortcut still uses
            # the abandoned switch allocation. That allocation stays unclaimed.
            return {"code": "HOOK_REINSTALL_ORIGINAL_PROFILE_REQUIRED"}
        if reset and context.rdv_application_id == reset.application_id:
            if not original and _unused_switch_profile(db, reset, worker.hook_self_wxid,
                                                       context.rdv_application_id, context.rdv):
                return {"code": "HOOK_REINSTALL_ORIGINAL_PROFILE_REQUIRED"}
            return {"code": "HOOK_RDV_CONFIGURATION_MISMATCH"}
    if context.rdv is None and context.rdv_application_id is None:
        return {"code": "HOOK_RDV_PREPARATION_REQUIRED"} if required else None
    current = db.scalar(select(HookInstallation).where(
        HookInstallation.application_id == context.rdv_application_id).with_for_update())
    if current is None:
        return {"code": "HOOK_RDV_ALLOCATION_MISSING"}
    if current.rdv != context.rdv:
        return {"code": "HOOK_RDV_CONFIGURATION_MISMATCH"}
    if required and (reset is None or current.application_id != reset.application_id):
        return {"code": "HOOK_RDV_PREPARATION_REQUIRED"}
    if required and reset and current.application_id == reset.application_id and reset.old_self_wxid == context.self_wxid:
        return {"code": "HOOK_RDV_NEW_ACCOUNT_REQUIRED"}
    if current.self_wxid is not None:
        if current.self_wxid != context.self_wxid or current.worker_id != worker.id:
            return {"code": "HOOK_RDV_CONFIGURATION_MISMATCH"}
        if state.get("reset_mode") == "same_account":
            current.client_instance_id = worker.client_instance_id
        return None
    # Never silently reuse/rewrite an existing account's RDV.
    target = db.scalar(select(HookInstallation.id).where(HookInstallation.self_wxid == context.self_wxid))
    if target is not None:
        return {"code": "HOOK_RDV_ACCOUNT_ALREADY_PREPARED"}
    try:
        with db.begin_nested():
            changed = db.execute(update(HookInstallation).where(
                HookInstallation.id == current.id, HookInstallation.self_wxid.is_(None),
                HookInstallation.worker_id.is_(None)).values(self_wxid=context.self_wxid,
                    worker_id=worker.id, client_instance_id=worker.client_instance_id),
                execution_options={"synchronize_session": False}).rowcount
            if changed:
                db.refresh(current)
                return None
    except IntegrityError:
        pass
    return {"code": "HOOK_RDV_CONFIGURATION_MISMATCH"}
