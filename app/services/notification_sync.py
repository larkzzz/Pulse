"""Транзакционная очередь и передача актуальных снимков отдельному сервису."""
from datetime import timedelta
from logging import getLogger
from time import monotonic
from uuid import uuid4

import httpx
from pydantic import TypeAdapter
from sqlalchemy import delete, literal, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, aliased

from app.config import Settings, settings
from app.models import Doctor, Intake, Medication, NotificationChatOutbox, NotificationSync, PushSubscription, User
from app.notification_contract import (
    CHAT_TTL, ChatNotice, DeviceSnapshot, MedicationSlot, NoticeID, Occurrence, RecipientSnapshot,
    local_now, normalize_clock, utc_now, valid_email,
)
from app.services.notification_email import verified as email_verified

_DELAY = timedelta(seconds=20)
_ROLES = ("patient", "doctor")
_FIRST_PROBE = 3
_MAX_PROBE = 30


def _service_unavailable(exc: Exception) -> bool:
    return isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)) or (
        isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403)
    )


class RelayLoop:
    """При недоступном сервисе оставляем очередь на месте и реже проверяем связь."""

    def __init__(self, sessions, config: Settings, clock=monotonic):
        self.sessions = sessions
        self.config = config
        self.clock = clock
        self.wait = 0
        self.next_probe = 0.0

    def __call__(self, stopped) -> None:
        if stopped() or self.clock() < self.next_probe:
            return
        logger = getLogger(__name__)
        try:
            relay(self.sessions, self.config, stopped)
        except httpx.HTTPError as exc:
            if not _service_unavailable(exc):
                raise
            if not self.wait:
                reason = (f"HTTP {exc.response.status_code}; проверьте токен" if isinstance(exc, httpx.HTTPStatusError)
                          else "нет соединения")
                logger.warning("Сервис уведомлений недоступен (%s). Очередь сохранена.", reason)
            self.wait = min(self.wait * 2 or _FIRST_PROBE, _MAX_PROBE)
            self.next_probe = self.clock() + self.wait
        else:
            if self.wait:
                logger.info("Связь с сервисом уведомлений восстановлена.")
            self.wait = 0
            self.next_probe = 0.0


def _insert(db: Session):
    return pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert


def changed(db: Session, user_id: int) -> None:
    """Вызвать до commit той же транзакции, которая изменила расписание или настройки."""
    db.flush()
    now = utc_now()
    db.execute(_insert(db)(NotificationSync).values(user_id=user_id, version=1, next_at=now)
               .on_conflict_do_update(index_elements=[NotificationSync.user_id],
                                      set_={"version": NotificationSync.version + 1, "next_at": now}))


def bootstrap(db: Session, *, resync: bool = False) -> None:
    """Подхватываем аккаунты, которые существовали до установки сервиса."""
    now = utc_now()
    rows = select(User.id, literal(1), literal(now)).where(User.role.in_(_ROLES))
    statement = _insert(db)(NotificationSync).from_select(["user_id", "version", "next_at"], rows)
    db.execute(statement.on_conflict_do_nothing(index_elements=[NotificationSync.user_id]))
    if resync:
        db.execute(update(NotificationSync).values(version=NotificationSync.version + 1, next_at=now))


def enqueue_chat(db: Session, patient_id: int, doctor_id: int, viewer_id: int) -> None:
    if not settings.notifications_enabled:
        return
    doctor_user_id = db.scalar(select(Doctor.user_id).where(Doctor.id == doctor_id))
    if not doctor_user_id:
        return
    now = utc_now()
    db.add(NotificationChatOutbox(
        id=uuid4().hex, patient_id=patient_id, doctor_user_id=doctor_user_id,
        to_role="patient" if viewer_id == doctor_user_id else "doctor", occurred_at=now, next_at=now,
    ))


def _snapshot(db: Session, user_id: int, version: int) -> RecipientSnapshot:
    user = db.get(User, user_id)
    if not user or user.status != "active" or user.role not in _ROLES:
        return RecipientSnapshot(version=version)
    email = user.email if user.notification_email and valid_email(user.email) and email_verified(db, user) else None
    push = [
        DeviceSnapshot(id=sub.id, **sub.subscription)
        for sub in db.scalars(select(PushSubscription).where(PushSubscription.user_id == user_id))
    ] if user.notification_push else []
    snapshot = RecipientSnapshot(version=version, role=user.role, email=email, email_verified=bool(email), push=push)
    if user.role == "doctor":
        return snapshot
    snapshot.doctor_user_id = user.doctor.user_id if user.doctor else None
    if not (email or push):
        return snapshot

    first_day = local_now().date() - timedelta(days=1)
    medications = db.scalars(select(Medication).where(
        Medication.user_id == user_id, (Medication.until.is_(None) | (Medication.until >= first_day)),
    ))
    for med in medications:
        # Старые версии принимали также время без нуля перед часом.
        times = sorted({normalize_clock(value) for value in med.times})
        snapshot.medications.append(MedicationSlot(
            id=med.id, times=times, start_on=med.start_on, until=med.until, meal=med.meal if email else "",
            drug=med.drug[:200] if email else "", dose=med.dose[:200] if email else "",
        ))
    taken = db.scalars(select(Intake).join(Medication).where(
        Medication.user_id == user_id, Intake.intake_date >= first_day,
    ))
    snapshot.taken = [Occurrence(medication_id=row.medication_id, day=row.intake_date, clock=normalize_clock(row.time))
                      for row in taken]
    return snapshot


def _sync_one(sessions, client: httpx.Client, user_id: int, *, force: bool = False) -> bool:
    with sessions() as db:
        state = db.get(NotificationSync, user_id)
        if state is None:
            return False
        if state.next_at is None and not force:
            return True
        version = state.version
        snapshot = _snapshot(db, user_id, version)
        if db.scalar(select(NotificationSync.version).where(NotificationSync.user_id == user_id)) != version:
            return False
    result = client.put(f"/internal/recipients/{user_id}", json=snapshot.model_dump(mode="json"))
    if result.status_code in (401, 403):
        result.raise_for_status()
    success = result.status_code == 204
    if not success:
        getLogger(__name__).warning("Сервис уведомлений не принял расписание: HTTP %s", result.status_code)
    with sessions.begin() as db:
        db.execute(update(NotificationSync).where(NotificationSync.user_id == user_id, NotificationSync.version == version)
                   .values(next_at=None if success else utc_now() + _DELAY))
    return success


def _chat_notice(db: Session, row: NotificationChatOutbox) -> ChatNotice | None:
    account = aliased(User)
    active = db.scalar(select(User.id).join(Doctor, Doctor.id == User.doctor_id)
                       .join(account, account.id == Doctor.user_id).where(
        User.id == row.patient_id, User.role == "patient", User.status == "active",
        account.id == row.doctor_user_id, account.role == "doctor", account.status == "active",
    ))
    if not active:
        return None
    versions = dict(db.execute(select(NotificationSync.user_id, NotificationSync.version).where(
        NotificationSync.user_id.in_((row.patient_id, row.doctor_user_id)),
    )).all())
    return ChatNotice(
        id=row.id, patient_id=row.patient_id, doctor_user_id=row.doctor_user_id,
        to_role=row.to_role, occurred_at=row.occurred_at,
        patient_version=versions.get(row.patient_id), doctor_version=versions.get(row.doctor_user_id),
    )


def _sync_chat(sessions, client: httpx.Client, event_id: str) -> None:
    with sessions() as db:
        row = db.get(NotificationChatOutbox, event_id)
        if row is None:
            return
        notice = _chat_notice(db, row)
    success = notice is None
    if notice and _sync_one(sessions, client, notice.patient_id) and _sync_one(sessions, client, notice.doctor_user_id):
        payload = notice.model_dump(mode="json")
        result = client.put("/internal/chat", json=payload)
        if result.status_code == 409:
            # Зеркало могло быть восстановлено из пустой или неполной копии.
            if (_sync_one(sessions, client, notice.patient_id, force=True)
                    and _sync_one(sessions, client, notice.doctor_user_id, force=True)):
                result = client.put("/internal/chat", json=payload)
        if result.status_code in (401, 403):
            result.raise_for_status()
        success = result.status_code == 204
        if not success:
            getLogger(__name__).warning("Сервис уведомлений не принял событие чата: HTTP %s", result.status_code)
    with sessions.begin() as db:
        if success:
            db.execute(delete(NotificationChatOutbox).where(NotificationChatOutbox.id == event_id))
        else:
            db.execute(update(NotificationChatOutbox).where(NotificationChatOutbox.id == event_id)
                       .values(next_at=utc_now() + _DELAY))


def _remove_dead(sessions, client: httpx.Client) -> None:
    response = client.get("/internal/dead-push")
    response.raise_for_status()
    ids = TypeAdapter(list[NoticeID]).validate_json(response.content)
    if ids:
        with sessions.begin() as db:
            users = set(db.scalars(delete(PushSubscription).where(PushSubscription.id.in_(ids))
                                   .returning(PushSubscription.user_id)))
            for user_id in sorted(users):
                changed(db, user_id)
        client.post("/internal/dead-push/ack", json=ids).raise_for_status()


def relay_pending(sessions, client: httpx.Client, stopped=lambda: False) -> None:
    now = utc_now()
    with sessions.begin() as db:
        db.execute(delete(NotificationChatOutbox).where(NotificationChatOutbox.occurred_at <= now - CHAT_TTL))
        users = list(db.scalars(select(NotificationSync.user_id).where(NotificationSync.next_at <= now)
                                .order_by(NotificationSync.next_at, NotificationSync.user_id).limit(25)))
        chats = list(db.scalars(select(NotificationChatOutbox.id).where(NotificationChatOutbox.next_at <= now)
                                .order_by(NotificationChatOutbox.next_at).limit(25)))
    try:
        _remove_dead(sessions, client)
    except (httpx.HTTPError, ValueError) as exc:
        if _service_unavailable(exc):
            raise
        getLogger(__name__).warning("Не удалось сверить подписки: %s", type(exc).__name__)
    for ids, sync in ((users, _sync_one), (chats, _sync_chat)):
        for key in ids:
            if stopped():
                return
            try:
                sync(sessions, client, key)
            except (ValueError, TypeError, httpx.HTTPError) as exc:
                if _service_unavailable(exc):
                    raise
                getLogger(__name__).warning("Запись очереди отложена: %s", type(exc).__name__)
                table, id_col = ((NotificationSync, NotificationSync.user_id) if sync is _sync_one
                                 else (NotificationChatOutbox, NotificationChatOutbox.id))
                with sessions.begin() as db:
                    db.execute(update(table).where(id_col == key, table.next_at <= now)
                               .values(next_at=utc_now() + _DELAY))


def relay(sessions, config: Settings, stopped=lambda: False) -> None:
    with httpx.Client(base_url=config.notification_service_url, trust_env=False, timeout=3,
                      headers={"Authorization": f"Bearer {config.notification_service_token}"}) as client:
        relay_pending(sessions, client, stopped)


if __name__ == "__main__":
    # Обновление зеркала после восстановления отдельной БД рассылки.
    from app.database import Base, SessionLocal, engine

    Base.metadata.create_all(engine)
    with SessionLocal.begin() as db:
        bootstrap(db, resync=True)
