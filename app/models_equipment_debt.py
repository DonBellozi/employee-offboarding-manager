"""Durable, forward-only equipment follow-up, independent of account access."""
from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


def utcnow():
    return datetime.now(timezone.utc)


class EquipmentDebtSettings(Base):
    __tablename__ = "equipment_debt_settings"

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    interval_minutes: Mapped[int] = mapped_column(Integer, default=60)
    activated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    baseline_run_id: Mapped[int] = mapped_column(Integer, default=0)
    pending_run_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    updated_by: Mapped[str] = mapped_column(String(256), default="system")


class EquipmentDebtCase(Base):
    __tablename__ = "equipment_debt_cases"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_key: Mapped[str] = mapped_column(String(256), unique=True)
    worker_key: Mapped[str] = mapped_column(String(64), index=True)
    fio: Mapped[str] = mapped_column(String(512))
    organizations_json: Mapped[str] = mapped_column(Text, default="[]")
    logins_json: Mapped[str] = mapped_column(Text, default="[]")
    account_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    owners_json: Mapped[str] = mapped_column(Text, default="[]")
    equipment_json: Mapped[str] = mapped_column(Text, default="[]")
    # pending/error with no successful result must never look like zero debt.
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True)
    equipment_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    first_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_event_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_token: Mapped[str] = mapped_column(String(32), default="")
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EquipmentDebtEvent(Base):
    __tablename__ = "equipment_debt_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_key: Mapped[str] = mapped_column(String(128), unique=True)
    case_id: Mapped[int] = mapped_column(ForeignKey("equipment_debt_cases.id"), index=True)
    reason: Mapped[str] = mapped_column(String(32))
    source_id: Mapped[str] = mapped_column(String(128), default="")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    dismissal_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
