"""Подписка принадлежит одной учётной записи и одному браузеру."""
import re
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.models import PushSubscription, User
from app.notification_contract import MAX_DEVICES, PushDevice
from app.services.notification_sync import changed

COOKIE = "pulse_push_browser"


class DeviceConflict(Exception):
    pass


def browser_id(value: str | None) -> str | None:
    return value if value and re.fullmatch(r"[A-Za-z0-9_-]{43}", value) else None


def owned(db: Session, user_id: int, browser: str | None) -> PushSubscription | None:
    if browser:
        return db.scalar(select(PushSubscription).where(
            PushSubscription.user_id == user_id, PushSubscription.browser_id == browser,
        ))
    return None


def detach(db: Session, browser: str | None, *, except_user_id: int | None = None) -> None:
    if not browser:
        return
    statement = delete(PushSubscription).where(PushSubscription.browser_id == browser)
    if except_user_id is not None:
        statement = statement.where(PushSubscription.user_id != except_user_id)
    user_id = db.scalar(statement.returning(PushSubscription.user_id))
    if user_id:
        changed(db, user_id)


def remove(db: Session, user_id: int, browser: str | None) -> None:
    if browser and db.scalar(delete(PushSubscription).where(
        PushSubscription.user_id == user_id, PushSubscription.browser_id == browser,
    ).returning(PushSubscription.id)):
        changed(db, user_id)


def subscribe(db: Session, user_id: int, browser: str, device: PushDevice, *, refresh_only: bool = False) -> None:
    # Сериализуем добавление устройств к одному аккаунту в PostgreSQL.
    db.execute(select(User.id).where(User.id == user_id).with_for_update())
    endpoint_hash = sha256(device.endpoint.encode()).hexdigest()
    existing = db.scalar(select(PushSubscription).where(PushSubscription.endpoint_hash == endpoint_hash))
    current = owned(db, user_id, browser)
    if refresh_only and not current:
        raise DeviceConflict
    if existing and (existing.user_id != user_id or existing.browser_id != browser):
        raise DeviceConflict
    # ID подписки задаёт сервер и хранит отдельно от данных браузера.
    payload = device.model_dump(include={"endpoint", "keys"})
    if current:
        if current.subscription == payload:
            return
        db.delete(current)
        db.flush()
    elif db.scalar(select(func.count()).select_from(PushSubscription).where(
        PushSubscription.user_id == user_id,
    )) >= MAX_DEVICES:
        raise DeviceConflict
    db.add(PushSubscription(id=uuid4().hex, user_id=user_id, browser_id=browser,
                            endpoint_hash=endpoint_hash, subscription=payload))
    changed(db, user_id)
