"""Automatic first-install allocation, claimed later by authenticated heartbeat."""
from datetime import datetime
from sqlalchemy import DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base
from app.models.base import new_id, utcnow


class HookInstallation(Base):
    __tablename__ = "hook_installations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    application_id: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    proof_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    rdv: Mapped[str] = mapped_column(String(8), unique=True, nullable=False)
    worker_id: Mapped[str | None] = mapped_column(ForeignKey("workers.id"), nullable=True)
    self_wxid: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    client_instance_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)


class HookRdvReset(Base):
    """One limited preparation capability per last reset, never business auth."""
    __tablename__ = "hook_rdv_resets"
    worker_id: Mapped[str] = mapped_column(ForeignKey("workers.id"), primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    client_instance_id: Mapped[str] = mapped_column(String(128), nullable=False)
    old_self_wxid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    application_id: Mapped[str] = mapped_column(String(36), unique=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, nullable=False)
