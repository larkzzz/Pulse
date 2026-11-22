"""Настройки каналов, подписка на устройстве и переход из уведомления."""
import hmac
import re
import secrets
from datetime import UTC, date, time, timedelta

from fastapi import APIRouter, Depends, Form, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.access import AccessDenied, require_roles
from app.config import BASE_DIR, settings
from app.database import get_db
from app.models import Doctor, NotificationEmail, User
from app.notification_contract import REMINDER_TTL, Occurrence, PushDevice, due_utc, local_now, utc_now, valid_public_key
from app.services import (
    assistant, doctor_chat, notification_email, notification_gateway, notification_sync, push_devices, sessions, speechkit,
)
from app.services.intakes import mark_taken, own_intake, taken_time, today_label
from app.web import templates

router = APIRouter()
_participant = require_roles("patient", "doctor")
_patient = require_roles("patient")
_doctor = require_roles("doctor")
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _csrf(request: Request) -> str:
    return hmac.digest(
        settings.secret_key.encode(), f"notifications:{request.session['login_id']}".encode(), "sha256",
    ).hex()


def _check_csrf(request: Request, token: str) -> None:
    if not token.isascii() or not hmac.compare_digest(_csrf(request), token):
        raise HTTPException(403, "Страница устарела. Откройте её заново.")


def _public_key() -> str:
    key = settings.vapid_public_key
    return key if settings.notifications_enabled and valid_public_key(key) else ""


def _browser(request: Request) -> str | None:
    return push_devices.browser_id(request.cookies.get(push_devices.COOKIE))


def preferences_context(request: Request, db: Session, user: User, **extra) -> dict:
    confirmed = notification_email.verified(db, user)
    email = db.get(NotificationEmail, user.id)
    return {
        "notifications": {"push": user.notification_push, "email": user.notification_email and confirmed,
                          "voice": user.notification_voice},
        "notification_action": "/cabinet/notifications" if user.role == "patient" else "/doctor/notifications",
        "notification_csrf": _csrf(request),
        "notification_role": user.role,
        "email_confirmed": confirmed,
        "email_confirmation_available": settings.notifications_enabled,
        "email_pending": bool(email and email.address == user.email and email.expires_at and email.expires_at > utc_now()),
        "notification_address": user.email,
        "email_notice": request.session.pop("email_verification_notice", ""),
        "push_public_key": _public_key(),
        **extra,
    }


def _save_preferences(request: Request, user: User, db: Session, csrf: str, push: bool, email: bool, voice: bool):
    _check_csrf(request, csrf)
    user = notification_email.lock_user(db, user.id)
    user.notification_push, user.notification_email = push, email and notification_email.verified(db, user)
    if user.role == "patient":
        user.notification_voice = voice
    notification_sync.changed(db, user.id)
    db.commit()
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            request, "partials/cabinet_notifications.html",
            preferences_context(request, db, user, notifications_saved=True), headers=PRIVATE,
        )
    location = "/cabinet#notifications" if user.role == "patient" else "/doctor/notifications"
    return RedirectResponse(location, status_code=303, headers=PRIVATE)


def _verification_result(request: Request, db: Session, user: User, notice: str):
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(
            request, "partials/cabinet_notifications.html",
            preferences_context(request, db, user, email_notice=notice), headers=PRIVATE,
        )
    request.session["email_verification_notice"] = notice
    target = "/cabinet#notifications" if user.role == "patient" else "/doctor/notifications"
    return RedirectResponse(target, status_code=303, headers=PRIVATE)


@router.post("/notifications/email/request", response_class=HTMLResponse)
def send_email_code(
    request: Request, notification_csrf: str = Form(""), user: User = Depends(_participant), db: Session = Depends(get_db),
):
    _check_csrf(request, notification_csrf)
    if not settings.notifications_enabled:
        return _verification_result(request, db, user, "Сервис писем пока недоступен.")
    try:
        confirmation = notification_email.issue(db, user, settings.secret_key)
    except notification_email.VerificationError as exc:
        db.rollback()
        return _verification_result(request, db, user, str(exc))
    db.commit()
    if notification_gateway.send_verification(settings, confirmation):
        text = "Код отправлен. Если письма нет, проверьте папку «Спам»."
    else:
        text = "Не удалось отправить код. Подождите минуту и попробуйте снова."
    return _verification_result(request, db, user, text)


@router.post("/notifications/email/confirm", response_class=HTMLResponse)
def confirm_email(
    request: Request, code: str = Form(""), notification_csrf: str = Form(""),
    user: User = Depends(_participant), db: Session = Depends(get_db),
):
    _check_csrf(request, notification_csrf)
    try:
        confirmed = notification_email.confirm(db, user, settings.secret_key, code.strip())
    except notification_email.VerificationError as exc:
        db.rollback()
        return _verification_result(request, db, user, str(exc))
    if confirmed:
        notification_sync.changed(db, user.id)
    db.commit()
    message = "Почта подтверждена. Теперь можно включить письма." if confirmed else "Код не подошёл. Проверьте цифры."
    return _verification_result(request, db, user, message)


@router.post("/cabinet/notifications", response_class=HTMLResponse)
def save_patient_preferences(
    request: Request, notification_csrf: str = Form(""), push: str = Form(""), email: str = Form(""),
    voice: str = Form(""), user: User = Depends(_patient), db: Session = Depends(get_db),
):
    return _save_preferences(request, user, db, notification_csrf, bool(push), bool(email), bool(voice))


@router.get("/doctor/notifications", response_class=HTMLResponse)
def doctor_preferences(request: Request, user: User = Depends(_doctor), db: Session = Depends(get_db)):
    doctor = db.scalar(select(Doctor).where(Doctor.user_id == user.id))
    if not doctor:
        raise AccessDenied
    return templates.TemplateResponse(request, "doctor/notifications.html", {
        "doctor": doctor, "active_section": "notifications", **preferences_context(request, db, user),
    }, headers=PRIVATE)


@router.post("/doctor/notifications", response_class=HTMLResponse)
def save_doctor_preferences(
    request: Request, notification_csrf: str = Form(""), push: str = Form(""), email: str = Form(""),
    user: User = Depends(_doctor), db: Session = Depends(get_db),
):
    return _save_preferences(request, user, db, notification_csrf, bool(push), bool(email), False)


@router.post("/notifications/device", status_code=204)
@router.put("/notifications/device", status_code=204)
async def add_device(
    request: Request, user: User = Depends(_participant), db: Session = Depends(get_db),
    x_notification_token: str = Header(""),
):
    _check_csrf(request, x_notification_token)
    if not _public_key():
        return Response(status_code=503, headers=PRIVATE)
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) + len(body) > 4096:
            return Response(status_code=413, headers=PRIVATE)
        body.extend(chunk)
    try:
        device = PushDevice.model_validate_json(body)
    except ValidationError:
        return Response(status_code=422, headers=PRIVATE)
    refresh_only = request.method == "PUT"
    browser = _browser(request)
    if refresh_only and not browser:
        return Response(status_code=409, headers=PRIVATE)
    browser = browser or secrets.token_urlsafe(32)
    user_id = user.id

    def register() -> bool:
        db.rollback()  # Не держим подключение к базе во время проверки сервиса.
        if not notification_gateway.push_ready(settings):
            return False
        if not notification_email.lock_user(db, user_id) or not sessions.session_user(db, request.session):
            raise push_devices.DeviceConflict
        push_devices.subscribe(db, user_id, browser, device, refresh_only=refresh_only)
        db.commit()
        return True

    try:
        if not await run_in_threadpool(register):
            return Response(status_code=503, headers=PRIVATE)
    except (push_devices.DeviceConflict, IntegrityError):
        return Response(status_code=409, headers=PRIVATE)
    response = Response(status_code=204, headers=PRIVATE)
    response.set_cookie(push_devices.COOKIE, browser, max_age=365 * 24 * 3600,
                        httponly=True, secure=settings.app_env == "prod", samesite="lax")
    return response


@router.get("/notifications/device/status")
def device_status(request: Request, user: User = Depends(_participant), db: Session = Depends(get_db)):
    subscription = push_devices.owned(db, user.id, _browser(request))
    payload = {"endpoint_hash": subscription.endpoint_hash if subscription else None,
               "enabled": user.notification_push, "token": _csrf(request), "key": _public_key()}
    db.rollback()
    payload["ready"] = bool(payload["key"] and notification_gateway.push_ready(settings))
    return JSONResponse(payload, headers=PRIVATE)


@router.delete("/notifications/device", status_code=204)
def remove_device(
    request: Request, user: User = Depends(_participant), db: Session = Depends(get_db),
    x_notification_token: str = Header(""),
):
    _check_csrf(request, x_notification_token)
    notification_email.lock_user(db, user.id)
    push_devices.remove(db, user.id, _browser(request))
    db.commit()
    response = Response(status_code=204, headers=PRIVATE)
    response.delete_cookie(push_devices.COOKIE, httponly=True, secure=settings.app_env == "prod", samesite="lax")
    return response


@router.get("/sw.js", include_in_schema=False)
def service_worker():
    return FileResponse(BASE_DIR / "static" / "js" / "sw.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


def _redirect_to_login(request: Request, role: str, path: str) -> Response:
    expires = int((utc_now() + timedelta(minutes=10)).replace(tzinfo=UTC).timestamp())
    request.session["notification_next"] = [role, path, expires]
    return RedirectResponse("/login?from_notice=true", status_code=303, headers=PRIVATE)


@router.get("/notifications/chat", response_class=HTMLResponse)
@router.get("/notifications/chat/{patient_id}", response_class=HTMLResponse)
def open_chat_notice(request: Request, patient_id: int | None = None, db: Session = Depends(get_db)):
    if patient_id is not None and not 0 < patient_id <= 2_147_483_647:
        raise HTTPException(404, "Переписка не найдена")
    role = "patient" if patient_id is None else "doctor"
    user = sessions.session_user(db, request.session)
    if user is None:
        path = "/notifications/chat" if patient_id is None else f"/notifications/chat/{patient_id}"
        return _redirect_to_login(request, role, path)
    if user.role != role:
        raise AccessDenied
    if patient_id is None:
        return RedirectResponse("/doctor-chat", status_code=303, headers=PRIVATE)
    target = f"/doctor/patients/{patient_id}#doctor-chat-title" if doctor_chat.can_chat(db, user, patient_id) else "/doctor"
    return RedirectResponse(target, status_code=303, headers=PRIVATE)


def _occurrence(medication_id: int, day: date, key: str) -> Occurrence:
    if len(key) != 4 or not key.isascii() or not key.isdecimal():
        raise HTTPException(404, "Напоминание не найдено")
    try:
        return Occurrence(medication_id=medication_id, day=day, clock=time(int(key[:2]), int(key[2:])).isoformat(timespec="minutes"))
    except ValueError as exc:
        raise HTTPException(404, "Напоминание не найдено") from exc


def _reminder_medication(db: Session, user: User, occurrence: Occurrence):
    today = local_now().date()
    if occurrence.day == today or (
        occurrence.day == today - timedelta(days=1) and utc_now() < due_utc(occurrence.day, occurrence.clock) + REMINDER_TTL
    ):
        return own_intake(db, user.id, occurrence.medication_id, occurrence.day, occurrence.clock)
    return None


@router.get("/reminders/{medication_id}/{day}/{key}", response_class=HTMLResponse)
def open_reminder(request: Request, medication_id: int, day: date, key: str, db: Session = Depends(get_db)):
    event = _occurrence(medication_id, day, key)
    user = sessions.session_user(db, request.session)
    if user is None:
        return _redirect_to_login(request, "patient", event.path)
    if user.role != "patient":
        raise AccessDenied
    med = _reminder_medication(db, user, event)
    taken = med is not None and taken_time(db, med.id, day, event.clock) is not None
    return templates.TemplateResponse(request, "patient/reminder.html", {
        "active_tab": "home", "patient": user, "med": med, "event": event, "taken": taken,
        "current_day": day == local_now().date(), "event_day": today_label(day),
        "voice": bool(user.notification_voice), "voice_available": speechkit.available(settings),
        "notification_csrf": _csrf(request),
    }, status_code=200 if med else 404, headers=PRIVATE)


@router.post("/reminders/{medication_id}/{day}/{key}", response_class=HTMLResponse)
def take_reminder(
    request: Request, medication_id: int, day: date, key: str, notification_csrf: str = Form(""),
    user: User = Depends(_patient), db: Session = Depends(get_db),
):
    _check_csrf(request, notification_csrf)
    event = _occurrence(medication_id, day, key)
    if day == local_now().date() and _reminder_medication(db, user, event):
        mark_taken(db, user.id, medication_id, day, event.clock)
        db.commit()
    return RedirectResponse(event.path, status_code=303, headers=PRIVATE)


@router.get("/reminders/{medication_id}/{day}/{key}/audio", response_class=Response)
def play_reminder(
    medication_id: int, day: date, key: str, byte_range: str = Header("", alias="Range"),
    user: User = Depends(_patient), db: Session = Depends(get_db),
):
    event = _occurrence(medication_id, day, key)
    med = _reminder_medication(db, user, event) if user.notification_voice else None
    if not med:
        return Response(status_code=404, headers=PRIVATE)
    details = f"{med.drug[:200]}. {med.dose[:200]}, {med.meal}."
    if assistant.contains_personal_data(details):
        details = "Посмотрите название лекарства и дозу на экране."
    text = f"Напоминание по расписанию на {event.clock}. {details}"
    user_id = user.id
    db.rollback()  # Не держим соединение, пока синтезируется речь.

    def reserve():
        with db.begin():
            return speechkit.take_quota(db, user_id)

    try:
        data = speechkit.audio(settings, text, reserve)
    except speechkit.SpeechBusy:
        return Response(status_code=429, headers={**PRIVATE, "Retry-After": "60"})
    except speechkit.SpeechUnavailable:
        return Response(status_code=503, headers=PRIVATE)
    headers = {**PRIVATE, "Accept-Ranges": "bytes"}
    # Safari часто начинает воспроизведение с пробного запроса bytes=0-1.
    if match := re.fullmatch(r"bytes=([0-9]{0,12})-([0-9]{0,12})", byte_range):
        first, last = match.groups()
        start = int(first) if first else max(0, len(data) - int(last or "0"))
        end = min(int(last), len(data) - 1) if first and last else len(data) - 1
        if start > end:
            return Response(status_code=416, headers={**headers, "Content-Range": f"bytes */{len(data)}"})
        headers["Content-Range"] = f"bytes {start}-{end}/{len(data)}"
        return Response(data[start:end + 1], status_code=206, media_type="audio/mpeg", headers=headers)
    return Response(data, media_type="audio/mpeg", headers=headers)
