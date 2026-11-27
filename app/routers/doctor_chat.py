"""Чат с врачом: HTML-страницы и частичные обновления по HTTP."""
import hmac
import re
from uuid import uuid4

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from app.access import AccessDenied, AuthenticationRequired, require_roles
from app.config import settings
from app.database import get_db
from app.models import User
from app.services import doctor_chat as chat, sessions
from app.web import templates

router = APIRouter()
PRIVATE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
_participant = require_roles("doctor", "patient")
_REVOKED = "Доступ к чату изменился. Скопируйте черновик и обновите страницу."


def _not_found() -> HTTPException:
    return HTTPException(404, "Переписка не найдена", headers=PRIVATE)


def chat_context(db: Session, patient_id: int, viewer: User, before: int | None = None) -> dict:
    messages, older = chat.history(db, patient_id, before)
    return {
        "messages": messages, "older": older, "cursor": messages[0].id if messages else 0,
        "patient_id": patient_id, "viewer_id": viewer.id, "viewer_role": viewer.role,
    }


def _csrf(request: Request) -> str:
    login_id = request.session["login_id"]
    return hmac.digest(settings.secret_key.encode(), f"doctor-chat:{login_id}".encode(), "sha256").hex()


def composer_context(request: Request, patient_id: int, doctor_id: int, viewer_role: str) -> dict:
    return {
        "message_action": f"/doctor-chat/{patient_id}/messages", "channel_doctor_id": doctor_id,
        "chat_page": _chat_page(patient_id, viewer_role),
        "csrf_token": _csrf(request), "max_message_length": chat.MAX_MESSAGE_LENGTH,
        "submission_id": uuid4().hex,
    }


def _chat_page(patient_id: int, role: str) -> str:
    return "/doctor-chat" if role == "patient" else f"/doctor/patients/{patient_id}"


def _draft_only(request: Request, message: str, error: str, *, login_required: bool = False) -> HTMLResponse:
    return templates.TemplateResponse(request, "partials/doctor_chat_send.html", {
        "draft": message[:chat.MAX_MESSAGE_LENGTH], "error": error,
        "read_only": True, "login_required": login_required, "revoked": _REVOKED,
    }, headers=PRIVATE)


@router.get("/doctor-chat", response_class=HTMLResponse)
def patient_chat(
    request: Request, patient: User = Depends(require_roles("patient")),
    db: Session = Depends(get_db),
):
    doctor = chat.active_doctor(db, patient)
    return templates.TemplateResponse(request, "patient/doctor_chat.html", {
        "patient": patient, "active_tab": "doctor", "doctor": doctor,
        **chat_context(db, patient.id, patient),
        **(composer_context(request, patient.id, doctor.id, patient.role) if doctor else {}),
    }, headers=PRIVATE)


@router.get("/doctor-chat/history/{patient_id}", response_class=HTMLResponse)
def chat_history(
    request: Request, patient_id: int, before: int | None = None,
    viewer: User = Depends(_participant),
    db: Session = Depends(get_db),
):
    if not _valid_id(patient_id) or (before is not None and not _valid_id(before)):
        raise _not_found()
    allowed = viewer.id == patient_id if viewer.role == "patient" else chat.can_chat(db, viewer, patient_id)
    if not allowed:
        raise _not_found()
    return templates.TemplateResponse(request, "doctor/chat_history.html", {
        "back": _chat_page(patient_id, viewer.role), "active_tab": "doctor",
        **chat_context(db, patient_id, viewer, before),
    }, headers=PRIVATE)


def _delta_context(patient_id: int, delta: chat.ChatUpdate) -> dict:
    return {
        "patient_id": patient_id, "viewer_id": delta.viewer_id, "messages": delta.messages,
        "older": delta.older, "replace_thread": delta.replace,
        "cursor": delta.messages[0].id if delta.messages else 0,
    }


@router.get("/doctor-chat/{patient_id}/updates", response_class=HTMLResponse)
def chat_updates(
    request: Request, patient_id: int, after: int = 0, doctor_id: int | None = None,
    db: Session = Depends(get_db),
):
    if not _valid_id(patient_id) or not _valid_id(after, allow_zero=True) or (
        doctor_id is not None and not _valid_id(doctor_id)
    ):
        raise _not_found()
    delta = chat.updates(db, request.session, patient_id, doctor_id, after)
    if delta is None:
        viewer = sessions.session_user(db, request.session)
        error = "Сеанс завершился. Скопируйте черновик и войдите снова." if viewer is None else _REVOKED
        if request.headers.get("HX-Request") == "true":
            return templates.TemplateResponse(request, "partials/doctor_chat_revoked.html", {
                "revoked": error, "login_required": viewer is None,
            }, headers={**PRIVATE, "HX-Trigger": '{"chat-revoked":{"target":"#doctor-chat-room"}}'})
        return PlainTextResponse(error, status_code=401 if viewer is None else 404, headers=PRIVATE)
    if not delta.messages:
        return Response(status_code=204, headers=PRIVATE)
    return templates.TemplateResponse(request, "partials/doctor_chat_update.html", {
        **_delta_context(patient_id, delta), "refreshed": True,
    }, headers=PRIVATE)


@router.post("/doctor-chat/{patient_id}/messages", response_class=HTMLResponse)
def send_message(
    request: Request, patient_id: int, doctor_id: int = Form(0), submission_id: str = Form(""),
    message: str = Form(""), csrf_token: str = Form(""), after: int = Form(0),
    db: Session = Depends(get_db),
):
    htmx = request.headers.get("HX-Request") == "true"
    viewer = sessions.session_user(db, request.session)
    if viewer is None:
        if htmx:
            # Не уводим со страницы входом: в форме может быть неотправленный текст.
            return _draft_only(
                request, message, "Сеанс завершился. Сообщение не отправлено. Скопируйте черновик и войдите снова.",
                login_required=True,
            )
        raise AuthenticationRequired
    if viewer.role not in ("doctor", "patient"):
        raise AccessDenied
    if not csrf_token.isascii() or not hmac.compare_digest(_csrf(request), csrf_token):
        raise HTTPException(403, "Форма устарела. Откройте страницу заново.", headers=PRIVATE)
    if not _valid_id(patient_id) or not _valid_id(doctor_id) or not _valid_id(after, allow_zero=True):
        raise _not_found()

    context = composer_context(request, patient_id, doctor_id, viewer.role)
    try:
        chat.save_message(db, request.session, patient_id, doctor_id, submission_id, message)
    except chat.ChatUnavailable as exc:
        if not htmx:
            raise _not_found() from exc
        return _draft_only(request, message, str(exc))
    except chat.MessageError as exc:
        context.update(error=str(exc), draft=message[:chat.MAX_MESSAGE_LENGTH])
        if not isinstance(exc, chat.SubmissionConflict) and re.fullmatch(r"[0-9a-f]{32}", submission_id):
            context["submission_id"] = submission_id
    else:
        if not htmx:
            return RedirectResponse(context["chat_page"], status_code=303, headers=PRIVATE)
        context["sent"] = True
        delta = chat.updates(db, request.session, patient_id, doctor_id, after)
        if delta is None:
            context.update(read_only=True, revoked=_REVOKED)
        elif delta.messages:
            context.update(_delta_context(patient_id, delta))
    return templates.TemplateResponse(request, "partials/doctor_chat_send.html", context, headers=PRIVATE)


def _valid_id(value: int, *, allow_zero: bool = False) -> bool:
    return (0 if allow_zero else 1) <= value <= 2_147_483_647
