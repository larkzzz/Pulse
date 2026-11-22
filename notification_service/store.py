"""Своя база сервиса. В таблицах нет профилей и текста переписки."""
from datetime import datetime

from sqlalchemy import JSON, DateTime, Index, String, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column


class Base(DeclarativeBase):
    pass


class Recipient(Base):
    __tablename__ = "recipients"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    version: Mapped[int]
    role: Mapped[str | None] = mapped_column(String(10), index=True)
    body: Mapped[dict] = mapped_column(JSON)


class ChannelDelivery(Base):
    __tablename__ = "deliveries"
    __table_args__ = (Index("ix_deliveries_due", "state", "next_at"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    recipient_id: Mapped[int]
    device_id: Mapped[str | None] = mapped_column(String(32))
    kind: Mapped[str] = mapped_column(String(10))
    reference: Mapped[dict] = mapped_column(JSON)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    next_at: Mapped[datetime]
    state: Mapped[str] = mapped_column(String(12))
    attempts: Mapped[int]


class ReceivedChat(Base):
    __tablename__ = "received_chats"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class DeadDevice(Base):
    __tablename__ = "dead_devices"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)


def make_engine(url: str):
    return create_engine(url, hide_parameters=True)


def insert_for(db: Session, table):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert(table)
