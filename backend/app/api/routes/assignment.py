from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.response import ok
from app.core.auth import require_admin_auth
from app.core.database import get_db
from app.services.assignment_service import round_robin_state


router = APIRouter(tags=["assignment"], dependencies=[Depends(require_admin_auth)])


@router.get("/assignment/round-robin-state")
def get_round_robin_state(db: Session = Depends(get_db)):
    return ok(round_robin_state(db))


from uuid import UUID
from pydantic import BaseModel, Field, field_validator
from app.core.request_context import ActorContext, get_actor_context
from app.services import lead_reassignment
from app.errors import AppError


class Selection(BaseModel):
    lead_ids: list[str] = Field(min_length=1, max_length=200)

    @field_validator("lead_ids")
    @classmethod
    def unique_ids(cls, ids):
        return list(dict.fromkeys(ids))


class AssignmentConfirm(Selection):
    expected_tasks: dict[str, str | None] = Field(max_length=200)
    sales_id: str = Field(min_length=1, max_length=36)
    batch_id: UUID


@router.post("/assignment/preview")
def preview(payload: Selection, db: Session = Depends(get_db)):
    return ok(lead_reassignment.preview(db, payload.lead_ids))


@router.post("/assignment/confirm")
def confirm(
    payload: AssignmentConfirm,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    return ok(
        lead_reassignment.confirm(
            db,
            payload.lead_ids,
            payload.sales_id,
            str(payload.batch_id),
            actor,
            payload.expected_tasks,
        )
    )


@router.get("/assignment/batches/{batch_id}")
def result(
    batch_id: UUID,
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    row = lead_reassignment.prior(db, str(batch_id), actor)
    if not row:
        raise AppError("BATCH_NOT_FOUND", "本次操作尚无结果", 404)
    return ok(row.result)


@router.get("/assignment/batches")
def batches(
    page: int = Query(1, ge=1),
    db: Session = Depends(get_db),
    actor: ActorContext = Depends(get_actor_context),
):
    return ok(lead_reassignment.list_batches(db, actor, page, 25))
