from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.orm import Session

from app.api.response import ok
from app.core.auth import require_admin_auth
from app.core.database import get_db
from app.core.request_context import ActorContext, get_actor_context
from app.contracts.shared_rules import shared_adapter
from app.errors import AppError
from app.services import welcome_settings
from app.services.ai_adapter import generate_welcome_candidate


router = APIRouter(prefix="/welcome-settings", tags=["welcome-settings"], dependencies=[Depends(require_admin_auth)])


class WelcomeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    mode: Literal["ai", "custom"]
    body: str
    expected_version: int = Field(ge=0)

    @model_validator(mode="after")
    def check_body(self):
        if self.mode == "custom":
            limit = shared_adapter("hook_contract_rules").MAX_CONTENT_CHARS
            if not self.body.strip() or "\x00" in self.body:
                raise AppError("WELCOME_BODY_INVALID", "请输入有效的欢迎语正文。", 400)
            if len(self.body) > limit:
                raise AppError("WELCOME_BODY_TOO_LONG", f"欢迎语最多可输入 {limit} 个字符。", 400)
        return self


@router.get("")
def read(db: Session = Depends(get_db)):
    return ok(welcome_settings.current(db))


@router.put("")
def apply(payload: WelcomeUpdate, db: Session = Depends(get_db), actor: ActorContext = Depends(get_actor_context)):
    return ok(welcome_settings.apply(db, actor, **payload.model_dump()))


@router.post("/candidate")
def candidate():
    return ok({"body": generate_welcome_candidate()})
