"""Кабинет пациента: свои лекарства, данные и настройки напоминаний."""
from datetime import date

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.access import require_roles
from app.database import get_db
from app.models import Medication, User
from app.notification_contract import local_now, normalize_clock, valid_email
from app.routers.notifications import PRIVATE, preferences_context
from app.services import notification_email
from app.services.admin import list_drugs
from app.services.intakes import today_label
from app.services.notification_sync import changed as notifications_changed
from app.web import templates

router = APIRouter()
MEAL_OPTIONS = ["до еды", "во время еды", "после еды", "не важно"]


def _cabinet_context(db: Session, user: User, **extra) -> dict:
    schedule = db.scalars(select(Medication).where(Medication.user_id == user.id)).all()
    return {
        "patient": user,
        "profile_form": {
            name: getattr(user, name)
            for name in ("last_name", "first_name", "patronymic", "phone", "email")
        },
        "today": today_label(),
        "schedule": sorted(schedule, key=lambda entry: entry.times[0] if entry.times else ""),
        "drugs": [drug.name for drug in list_drugs(db)],
        "meal_options": MEAL_OPTIONS,
        **extra,
    }


@router.get("/cabinet", response_class=HTMLResponse)
def patient_cabinet(
    request: Request,
    welcome: int = 0,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
):
    return templates.TemplateResponse(
        request, "patient/cabinet.html",
        {**_cabinet_context(db, user), **preferences_context(request, db, user),
         "active_tab": "cabinet", "welcome": bool(welcome)}, headers=PRIVATE,
    )


@router.post("/cabinet/medications", response_class=HTMLResponse)
def add_medication(
    request: Request,
    drug: str = Form(""),
    dose: str = Form(""),
    meal: str = Form("не важно"),
    time1: str = Form(""),
    time2: str = Form(""),
    time3: str = Form(""),
    until: str = Form(""),
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
):
    form = {"drug": drug.strip(), "dose": dose.strip(), "meal": meal,
            "time1": time1, "time2": time2, "time3": time3, "until": until}
    times = sorted({value for value in (time1, time2, time3) if value})
    errors = {}
    if not form["drug"]:
        errors["drug"] = "Напишите название лекарства"
    elif len(form["drug"]) > 200:
        errors["drug"] = "Сократите название до 200 знаков"
    if not form["dose"]:
        errors["dose"] = "Напишите дозу, например «10 мг, 1 таблетка»"
    elif len(form["dose"]) > 200:
        errors["dose"] = "Сократите дозу до 200 знаков"
    if not times:
        errors["time1"] = "Укажите хотя бы одно время приёма"
    try:
        times = sorted({normalize_clock(value) for value in times})
    except ValueError:
        errors["time1"] = "Проверьте время приёма"
    until_date = None
    if until:
        try:
            until_date = date.fromisoformat(until)
        except ValueError:
            errors["until"] = "Проверьте дату окончания приёма"

    added = None
    if not errors:
        added = Medication(
            patient=user, drug=form["drug"], dose=form["dose"],
            meal=meal if meal in MEAL_OPTIONS else "не важно",
            times=times, start_on=local_now().date(), until=until_date,
        )
        db.add(added)
        notifications_changed(db, user.id)
        db.commit()
        form = {}

    return templates.TemplateResponse(
        request, "partials/cabinet_meds.html",
        _cabinet_context(db, user, form=form, errors=errors, added=added),
    )


@router.delete("/cabinet/medications/{schedule_id}", response_class=HTMLResponse)
def delete_medication(
    request: Request,
    schedule_id: int,
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
):
    entry = db.scalar(select(Medication).where(
        Medication.id == schedule_id, Medication.user_id == user.id
    ))
    if not entry:
        raise HTTPException(status_code=404)
    db.delete(entry)
    notifications_changed(db, user.id)
    db.commit()
    return templates.TemplateResponse(
        request, "partials/cabinet_meds.html", _cabinet_context(db, user, form={}, errors={})
    )


@router.post("/cabinet/profile", response_class=HTMLResponse)
def save_profile(
    request: Request,
    last_name: str = Form(""),
    first_name: str = Form(""),
    patronymic: str = Form(""),
    phone: str = Form(""),
    email: str = Form(""),
    user: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
):
    form = {"last_name": last_name.strip(), "first_name": first_name.strip(),
            "patronymic": patronymic.strip(), "phone": phone.strip(),
            "email": email.strip().lower()}
    errors = {}
    if not form["last_name"]:
        errors["last_name"] = "Напишите фамилию"
    if not form["first_name"]:
        errors["first_name"] = "Напишите имя"
    if sum(char.isdigit() for char in form["phone"]) < 10:
        errors["phone"] = "Напишите номер телефона полностью"
    if not valid_email(form["email"]):
        errors["email"] = "Нужна почта, на неё придут напоминания"
    elif db.scalar(select(User.id).where(User.email == form["email"], User.id != user.id)):
        errors["email"] = "Такая почта уже зарегистрирована"
    if not errors:
        user = notification_email.lock_user(db, user.id)
        if form["email"] != user.email:
            user.notification_email = False
            notification_email.invalidate(db, user.id)
        for name, value in form.items():
            setattr(user, name, value)
        notifications_changed(db, user.id)
        db.commit()
    return templates.TemplateResponse(
        request, "partials/cabinet_profile.html",
        _cabinet_context(db, user, form=form, errors=errors, saved=not errors),
    )
