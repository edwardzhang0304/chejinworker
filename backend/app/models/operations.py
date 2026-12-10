from datetime import datetime
from app.models.base import utcnow
from sqlalchemy import JSON, Integer, String, DateTime
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base


class ReplyBank(Base):
    __tablename__ = "reply_banks"
    tenant_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    published: Mapped[list] = mapped_column(JSON, nullable=False)
    document: Mapped[dict] = mapped_column(JSON, nullable=False)


class ReassignmentBatch(Base):
    __tablename__ = "lead_reassignment_batches"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    operator_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    request: Mapped[dict] = mapped_column(JSON, nullable=False)
    result: Mapped[dict] = mapped_column(JSON, nullable=False)
