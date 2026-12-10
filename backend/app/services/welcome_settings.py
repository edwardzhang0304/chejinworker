from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.request_context import ActorContext
from app.errors import AppError
from app.models.welcome import WelcomeRevision
from app.services.audit_service import write_log


def current(db: Session) -> dict:
    # Each deployment authenticates its own operators and Workers against its own DB.
    tenant = get_settings().omniauto_knowledge_tenant
    row = db.scalar(select(WelcomeRevision).where(WelcomeRevision.tenant_id == tenant)
                    .order_by(WelcomeRevision.version.desc()).limit(1))
    if row is None:
        return {"version": 0, "mode": "ai", "body": ""}
    return {"version": row.version, "mode": row.mode, "body": row.body}


def apply(db: Session, actor: ActorContext, *, mode: str, body: str, expected_version: int) -> dict:
    before = current(db)
    if before["version"] != expected_version:
        raise _version_conflict()
    after = {"mode": mode, "body": body if mode == "custom" else "", "version": expected_version + 1}
    if (before["mode"], before["body"]) == (after["mode"], after["body"]):
        return before
    tenant = get_settings().omniauto_knowledge_tenant
    db.add(WelcomeRevision(tenant_id=tenant, **after))
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise _version_conflict() from exc
    write_log(db, actor, event_type="welcome_applied", module="welcome", target_type="welcome_settings",
              target_id=tenant, before_data=before, after_data=after)
    db.commit()
    return after


def _version_conflict() -> AppError:
    return AppError("WELCOME_VERSION_CHANGED", "另一位运营已应用新设置，请核对当前设置后重试。", 409)
