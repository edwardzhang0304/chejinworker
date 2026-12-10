from typing import Literal
from pydantic import BaseModel, ConfigDict, Field


class SearchStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["phone", "wechat"]
    result: str = Field(min_length=1, max_length=64)
    cleanup: str | None = Field(default=None, max_length=64)


class ContactObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    basis: Literal["matching_chat_title_and_added_notice", "add_contact_returned_to_main_without_form", "cancelled_before_submit"]
    query_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
