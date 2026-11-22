"""Точка входа: создаёт приложение и подключает разделы.

Запуск: uvicorn app.main:app --reload
"""
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app import models
from app.access import AccessDenied, AuthenticationRequired
from app.config import BASE_DIR, settings
from app.database import Base, SessionLocal, engine, migrate_schema
from app.routers import admin, assistant, auth, cabinet, doctor, doctor_chat, help, notifications, patient
from app.services import chat_events, notification_sync
from app.services.background import periodic
from app.services.demo import seed_demo_data
from app.services.sessions import MAX_AGE


@asynccontextmanager
async def lifespan(_: FastAPI):
    Base.metadata.create_all(bind=engine)
    migrate_schema()
    if settings.is_dev:
        with SessionLocal() as db:
            seed_demo_data(db)
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(chat_events.listen(engine))
        if settings.notifications_enabled:
            with SessionLocal.begin() as db:
                notification_sync.bootstrap(db)
            await stack.enter_async_context(periodic(
                notification_sync.RelayLoop(SessionLocal, settings), 3, "Синхронизация уведомлений",
            ))
        yield


app = FastAPI(title="Пульс", lifespan=lifespan)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="pulse_session",
    max_age=MAX_AGE,
    https_only=settings.app_env == "prod",
    same_site="lax",
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.exception_handler(AuthenticationRequired)
def authentication_required(request: Request, _: AuthenticationRequired):
    if request.headers.get("HX-Request") == "true":
        return Response(status_code=204, headers={"HX-Redirect": "/login"})
    return RedirectResponse("/login", status_code=303)


@app.exception_handler(AccessDenied)
def access_denied(_: Request, __: AccessDenied):
    return PlainTextResponse("У вашей учётной записи нет доступа к этому разделу", status_code=403)


app.include_router(auth.router)
app.include_router(patient.router)
app.include_router(cabinet.router)
app.include_router(admin.router)
app.include_router(help.router)
app.include_router(assistant.router)
app.include_router(doctor.router)
app.include_router(doctor_chat.router)
app.include_router(notifications.router)
