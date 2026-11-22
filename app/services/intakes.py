"""Приёмы лекарств на сегодня."""
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import Intake, Medication
from app.notification_contract import local_now, normalize_clock
from app.services.notification_sync import changed as notifications_changed


def own_intake(db: Session, patient_id: int, medication_id: int, day: date, clock: str) -> Medication | None:
    medication = db.scalar(select(Medication).where(
        Medication.id == medication_id, Medication.user_id == patient_id,
        or_(Medication.start_on.is_(None), Medication.start_on <= day),
        or_(Medication.until.is_(None), Medication.until >= day),
    ))
    return medication if medication and clock in {normalize_clock(slot) for slot in medication.times} else None


def taken_time(db: Session, medication_id: int, day: date, clock: str) -> str | None:
    rows = db.execute(select(Intake.time, Intake.taken_at).where(
        Intake.medication_id == medication_id, Intake.intake_date == day,
    ).order_by(Intake.taken_at))
    return next((marked_at.strftime("%H:%M") for value, marked_at in rows
                 if normalize_clock(value) == clock), None)


def mark_taken(db: Session, patient_id: int, medication_id: int, day: date, clock: str) -> None:
    if taken_time(db, medication_id, day, clock) is not None:
        return
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(Intake).values(
        medication_id=medication_id, intake_date=day, time=clock, taken_at=local_now().replace(tzinfo=None),
    ).on_conflict_do_nothing(index_elements=[Intake.medication_id, Intake.intake_date, Intake.time])
    if db.scalar(statement.returning(Intake.id)) is not None:
        notifications_changed(db, patient_id)


def patient_day(db: Session, patient_id: int, day: date) -> dict:
    medications = db.scalars(select(Medication).where(
        Medication.user_id == patient_id,
        or_(Medication.start_on.is_(None), Medication.start_on <= day),
        or_(Medication.until.is_(None), Medication.until >= day),
    ).order_by(Medication.id)).all()
    schedule = [
        {"id": med.id, "drug": med.drug, "dose": med.dose, "meal": med.meal, "times": med.times}
        for med in medications
    ]
    taken = db.scalars(select(Intake).join(Medication).where(
        Medication.user_id == patient_id, Intake.intake_date == day
    )).all()
    taken_at = {(row.medication_id, normalize_clock(row.time)): row.taken_at.strftime("%H:%M") for row in taken}
    intakes = today_intakes(schedule, taken_at)
    return {"today": today_label(day), "intakes": intakes, **day_summary(intakes)}


def today_intakes(schedule: list[dict], taken_today: dict) -> list[dict]:
    """Список приёмов на сегодня по расписанию, по времени."""
    items = []
    for entry in schedule:
        for intake_time in sorted({normalize_clock(clock) for clock in entry["times"]}):
            taken_at = taken_today.get((entry["id"], intake_time))
            items.append({
                "schedule_id": entry["id"],
                "time": intake_time,
                "key": intake_time.replace(":", ""),
                "drug": entry["drug"],
                "dose": entry["dose"],
                "meal": entry["meal"],
                "status": "taken" if taken_at else "later",
                "taken_at": taken_at,
            })
    items.sort(key=lambda item: item["time"])
    for item in items:
        if item["status"] != "taken":
            item["status"] = "next"
            break
    return items


def day_summary(intakes: list[dict]) -> dict:
    """Ближайший приём и прогресс за день."""
    taken = sum(1 for item in intakes if item["status"] == "taken")
    return {
        "next_intake": next((item for item in intakes if item["status"] == "next"), None),
        "taken_count": taken,
        "total_count": len(intakes),
        "progress_pct": round(taken / len(intakes) * 100) if intakes else 0,
    }


def today_label(value: date | None = None) -> str:
    value = value or local_now().date()
    months = (
        "января", "февраля", "марта", "апреля", "мая", "июня",
        "июля", "августа", "сентября", "октября", "ноября", "декабря",
    )
    weekdays = ("понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье")
    return f"{value.day} {months[value.month - 1]}, {weekdays[value.weekday()]}"
