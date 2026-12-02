"""Durable manual-list previews. External writes use the existing blocking queue."""
from datetime import datetime, timezone
from sqlalchemy import DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.db import Base

def utcnow():
    return datetime.now(timezone.utc)

class BlockingList(Base):
    __tablename__ = 'blocking_lists'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    operator: Mapped[str] = mapped_column(String(256), index=True)
    status: Mapped[str] = mapped_column(String(32), default='analyzing', index=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

class BlockingListItem(Base):
    __tablename__ = 'blocking_list_items'
    __table_args__ = (UniqueConstraint('list_id','line_number'),)
    id: Mapped[int] = mapped_column(primary_key=True)
    list_id: Mapped[str] = mapped_column(String(32), index=True)
    line_number: Mapped[int] = mapped_column(Integer)
    input_text: Mapped[str] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(32), default='pending', index=True)
    record_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    candidates_json: Mapped[str] = mapped_column(Text, default='[]')
    snapshot_json: Mapped[str] = mapped_column(Text, default='{}')
    error: Mapped[str] = mapped_column(Text, default='')
    operation_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    duplicate_line: Mapped[int | None] = mapped_column(Integer, nullable=True)
