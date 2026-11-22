"""Планирование и доставка с сохранением состояния между перезапусками."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from logging import getLogger

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.notification_contract import (
    CHAT_TTL, MOSCOW, REMINDER_TTL, ChatNotice, Occurrence, RecipientSnapshot, due_utc, utc_now,
)
from notification_service.channels import Channels, Dispatch, Outcome
from notification_service.store import ChannelDelivery, DeadDevice, ReceivedChat, Recipient, insert_for

_CLAIM_TTL = timedelta(minutes=2)
_HISTORY = timedelta(days=2)


def save_recipient(db: Session, recipient_id: int, snapshot: RecipientSnapshot) -> None:
    if snapshot.role is None:
        snapshot = RecipientSnapshot(version=snapshot.version)
    body = snapshot.model_dump(mode="json")
    if not snapshot.email_verified:
        body["email"] = None
        for medication in body["medications"]:
            medication.update(drug="", dose="", meal="")
    if snapshot.push:
        db.execute(select(Recipient.id).where(Recipient.id == recipient_id).with_for_update())
        dead = set(db.scalars(select(DeadDevice.id).where(DeadDevice.id.in_([item.id for item in snapshot.push]))))
        body["push"] = [item for item in body["push"] if item["id"] not in dead]
    statement = insert_for(db, Recipient).values(
        id=recipient_id, version=snapshot.version, role=snapshot.role, body=body,
    )
    db.execute(statement.on_conflict_do_update(
        index_elements=[Recipient.id],
        set_={"version": statement.excluded.version, "role": statement.excluded.role, "body": statement.excluded.body},
        where=Recipient.version < statement.excluded.version,
    ))


def _snapshot(db: Session, recipient_id: int, role: str | None = None) -> RecipientSnapshot | None:
    row = db.get(Recipient, recipient_id)
    if row is not None and row.role and (role is None or role == row.role):
        return RecipientSnapshot.model_validate(row.body)
    return None


def _chat_recipient(db: Session, notice: ChatNotice) -> RecipientSnapshot | None:
    patient = _snapshot(db, notice.patient_id, "patient")
    doctor = _snapshot(db, notice.doctor_user_id, "doctor")
    if patient and doctor and patient.doctor_user_id == notice.doctor_user_id:
        return patient if notice.to_role == "patient" else doctor
    return None


def _queue(
    db: Session, channels: Channels, snapshot: RecipientSnapshot, recipient_id: int,
    event: Occurrence | ChatNotice, expires_at: datetime, now: datetime, existing: set[str] | None = None,
    dead: set[str] | None = None,
) -> None:
    targets = [device.id for device in snapshot.push if not dead or device.id not in dead] if channels.push_enabled else []
    if snapshot.email_verified and snapshot.email and channels.email_enabled:
        targets.append(None)
    kind = "reminder" if isinstance(event, Occurrence) else "chat"
    event_id = event.path if kind == "reminder" else event.id
    for target in targets:
        key = sha256(f"{kind}:{recipient_id}:{event_id}:{target or 'email'}".encode()).hexdigest()
        if existing is not None and key in existing:
            continue
        statement = insert_for(db, ChannelDelivery).values(
            id=key, recipient_id=recipient_id, device_id=target, kind=kind, reference=event.model_dump(mode="json"),
            expires_at=expires_at, next_at=now, state="pending", attempts=0,
        )
        db.execute(statement.on_conflict_do_nothing(index_elements=[ChannelDelivery.id]))


def save_chat(db: Session, channels: Channels, notice: ChatNotice, now: datetime) -> bool:
    expires = notice.occurred_at + CHAT_TTL
    if expires <= now or notice.occurred_at > now + timedelta(minutes=1):
        return True
    if db.get(ReceivedChat, notice.id):
        return True
    patient, doctor = db.get(Recipient, notice.patient_id), db.get(Recipient, notice.doctor_user_id)
    if not patient or not doctor or patient.version < (notice.patient_version or 1) or doctor.version < (notice.doctor_version or 1):
        # Не занимаем ключ дедупликации до появления актуальных снимков.
        return False
    inserted = db.scalar(insert_for(db, ReceivedChat).values(id=notice.id, expires_at=expires)
                         .on_conflict_do_nothing(index_elements=[ReceivedChat.id]).returning(ReceivedChat.id))
    if inserted and (snapshot := _chat_recipient(db, notice)):
        _queue(db, channels, snapshot, notice.recipient_id, notice, expires, now)
    return True


def plan_reminders(db: Session, channels: Channels, now: datetime) -> None:
    if not (channels.push_enabled or channels.email_enabled):
        return
    today = now.replace(tzinfo=UTC).astimezone(MOSCOW).date()
    first_day = (now - REMINDER_TTL).replace(tzinfo=UTC).astimezone(MOSCOW).date()
    days = (today,) if first_day == today else (first_day, today)
    # Не перезаписываем уже заведённые доставки при каждом проходе.
    existing = set(db.scalars(select(ChannelDelivery.id).where(
        ChannelDelivery.kind == "reminder", ChannelDelivery.expires_at > now,
    )))
    dead = set(db.scalars(select(DeadDevice.id)))
    for recipient in db.scalars(select(Recipient).where(Recipient.role == "patient")):
        snapshot = RecipientSnapshot.model_validate(recipient.body)
        if not ((channels.email_enabled and snapshot.email_verified and snapshot.email)
                or (channels.push_enabled and snapshot.push)):
            continue
        taken = {(item.medication_id, item.day, item.clock) for item in snapshot.taken}
        for day in days:
            for medication in snapshot.medications:
                if medication.start_on and medication.start_on > day:
                    continue
                if medication.until and medication.until < day:
                    continue
                for clock in medication.times:
                    if (medication.id, day, clock) in taken:
                        continue
                    due = due_utc(day, clock)
                    if now - REMINDER_TTL < due <= now:
                        event = Occurrence(medication_id=medication.id, day=day, clock=clock)
                        _queue(db, channels, snapshot, recipient.id, event, due + REMINDER_TTL, now, existing, dead)


def _prepare(db: Session, delivery: ChannelDelivery, now: datetime) -> Dispatch | None:
    if delivery.kind == "reminder":
        snapshot = _snapshot(db, delivery.recipient_id, "patient")
        event = Occurrence.model_validate(delivery.reference)
        if not snapshot or event in snapshot.taken:
            return None
        med = next((med for med in snapshot.medications if (
            med.id == event.medication_id and event.clock in med.times
            and (med.start_on is None or med.start_on <= event.day) and (med.until is None or med.until >= event.day)
        )), None)
        if not med:
            return None
        title = "Напоминание о лекарстве"
        body = ("Откройте «Пульс», чтобы посмотреть расписание." if delivery.device_id else
                f"По расписанию в {event.clock} (московское время): {med.drug}, {med.dose}, {med.meal}.")
    else:
        event = ChatNotice.model_validate(delivery.reference)
        snapshot = _chat_recipient(db, event)
        if not snapshot:
            return None
        title = "Новое сообщение от врача" if event.to_role == "patient" else "Новое сообщение от пациента"
        body = "Откройте «Пульс», чтобы прочитать сообщение."

    if delivery.device_id:
        device = next((device for device in snapshot.push if device.id == delivery.device_id), None)
        if not device or db.get(DeadDevice, device.id):
            return None
        email = None
    else:
        email, device = snapshot.email if snapshot.email_verified else None, None
        if not email:
            return None
    return Dispatch(delivery.id, title, body, event.path, max(1, int((delivery.expires_at - now).total_seconds())),
                    email=email, device=device)


def claim(db: Session, key: str, now: datetime) -> Dispatch | None:
    claimed = db.scalar(
        update(ChannelDelivery).where(
            ChannelDelivery.id == key, ChannelDelivery.state == "pending",
            ChannelDelivery.next_at <= now, ChannelDelivery.expires_at > now,
        ).values(state="sending", attempts=ChannelDelivery.attempts + 1, next_at=now + _CLAIM_TTL)
        .returning(ChannelDelivery.id)
    )
    if not claimed:
        return None
    delivery = db.get(ChannelDelivery, key, populate_existing=True)
    dispatch = _prepare(db, delivery, now)
    if dispatch is None:
        delivery.state = "skipped"
    return dispatch


def finish(db: Session, key: str, outcome: Outcome, now: datetime) -> None:
    delivery = db.get(ChannelDelivery, key)
    if not delivery or delivery.state != "sending":
        return
    retry_at = now + timedelta(seconds=30 * 2 ** (delivery.attempts - 1))
    if outcome == "retry" and delivery.attempts < 5 and retry_at < delivery.expires_at:
        delivery.state, delivery.next_at = "pending", retry_at
    else:
        delivery.state = "failed" if outcome == "retry" else outcome
    if outcome == "dead" and delivery.device_id:
        recipient = db.scalar(select(Recipient).where(Recipient.id == delivery.recipient_id).with_for_update())
        db.execute(insert_for(db, DeadDevice).values(id=delivery.device_id)
                   .on_conflict_do_nothing(index_elements=[DeadDevice.id]))
        if recipient:
            recipient.body = {
                **recipient.body, "push": [item for item in recipient.body.get("push", [])
                                           if item["id"] != delivery.device_id],
            }
    if delivery.state in ("failed", "uncertain"):
        getLogger(__name__).warning("Рассылка: %s (%s)", delivery.state, "push" if delivery.device_id else "email")


def cleanup(db: Session, now: datetime) -> None:
    # Нельзя знать, принял ли провайдер сообщение до остановки процесса.
    db.execute(update(ChannelDelivery).where(
        ChannelDelivery.state == "sending", ChannelDelivery.next_at <= now,
    ).values(state="uncertain"))
    db.execute(delete(ChannelDelivery).where(ChannelDelivery.expires_at < now - _HISTORY))
    db.execute(delete(ReceivedChat).where(ReceivedChat.expires_at <= now))
    db.execute(delete(DeadDevice).where(DeadDevice.acknowledged_at < now - timedelta(days=30)))


def _deliver(sessions, channels: Channels, keys: list[str], stopped, clock) -> None:
    for key in keys:
        if stopped():
            break
        with sessions.begin() as db:
            dispatch = claim(db, key, clock())
        if dispatch:
            # Сеть вне транзакции; статус «sending» уже в БД.
            try:
                outcome = channels.send(dispatch)
            except Exception as exc:
                getLogger(__name__).warning("Ошибка одной доставки: %s", type(exc).__name__)
                outcome = "uncertain"
            with sessions.begin() as db:
                finish(db, key, outcome, clock())


def run_cycle(sessions, channels: Channels, stopped=lambda: False, clock=utc_now) -> None:
    now = clock()
    with sessions.begin() as db:
        cleanup(db, now)
        plan_reminders(db, channels, now)
        ready = select(ChannelDelivery.id).where(
            ChannelDelivery.state == "pending", ChannelDelivery.next_at <= now, ChannelDelivery.expires_at > now,
        ).order_by(ChannelDelivery.next_at, ChannelDelivery.id).limit(25)
        push = list(db.scalars(ready.where(ChannelDelivery.device_id.is_not(None))))
        email = list(db.scalars(ready.where(ChannelDelivery.device_id.is_(None))))
    # Сбой или таймаут SMTP не задерживает уже запланированные push.
    if push and email:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(_deliver, sessions, channels, push, stopped, clock)
            second = pool.submit(_deliver, sessions, channels, email, stopped, clock)
            first.result()
            second.result()
    elif push or email:
        _deliver(sessions, channels, push or email, stopped, clock)
