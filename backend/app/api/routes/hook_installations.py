from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session
from app.api.response import ok
from app.core.database import get_db
from app.services import hook_installation_service as service

router = APIRouter(tags=["hook-installations"])

class AllocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    application_id: str = Field(min_length=36, max_length=36)

@router.post("/hook-installations/allocate")
def allocate(payload: AllocationRequest,
             installation_proof: str | None = Header(default=None, alias="X-Installation-Proof"),
             db: Session = Depends(get_db)):
    try:
        data = service.allocate(db, payload.application_id, installation_proof)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


class ResetPreparationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    client_instance_id: str = Field(min_length=1, max_length=128)

@router.post("/workers/{worker_id}/hook-preparation")
def prepare_reset(worker_id: str, payload: ResetPreparationRequest,
                  worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
                  db: Session = Depends(get_db)):
    # A revoked token grants only this original reset's preparation, not binding,
    # business requests or data access. No manually generated preparation code.
    try:
        data = service.prepare_reset(db, worker_id, worker_token, payload.client_instance_id)
        db.commit()
        return ok(data)
    except Exception:
        db.rollback()
        raise


@router.post("/workers/{worker_id}/hook-original-profile")
def original_profile(worker_id: str, payload: ResetPreparationRequest,
                     worker_token: str | None = Header(default=None, alias="X-Worker-Token"),
                     db: Session = Depends(get_db)):
    return ok(service.original_profile(db, worker_id, worker_token, payload.client_instance_id))
