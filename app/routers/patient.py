"""Главная пациента: ближайший приём и лекарства на сегодня."""
from datetime import time

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from app.access import require_roles
from app.database import get_db
from app.models import User
from app.notification_contract import local_now
from app.services.intakes import mark_taken, own_intake, patient_day
from app.web import templates

router = APIRouter()


def _home_context(db: Session, user: User) -> dict:
    return {"patient": user, **patient_day(db, user.id, local_now().date())}


@router.get("/", response_class=HTMLResponse)
def patient_home(
    request: Request,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
):
    return templates.TemplateResponse(
        request, "patient/home.html", {**_home_context(db, user), "active_tab": "home"}
    )


@router.post("/intakes/{schedule_id}/{key}/take", response_class=HTMLResponse)
def take_intake(
    request: Request,
    schedule_id: int,
    key: str,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
):
    if len(key) != 4 or not key.isascii() or not key.isdecimal():
        raise HTTPException(status_code=404)
    intake_time = f"{key[:2]}:{key[2:]}"
    try:
        time.fromisoformat(intake_time)
    except ValueError as exc:
        raise HTTPException(status_code=404) from exc
    today = local_now().date()
    entry = own_intake(db, user.id, schedule_id, today, intake_time)
    if not entry:
        raise HTTPException(status_code=404)

    mark_taken(db, user.id, entry.id, today, intake_time)
    db.commit()
    return templates.TemplateResponse(
        request, "partials/today.html", {**_home_context(db, user), "just_taken": entry}
    )
