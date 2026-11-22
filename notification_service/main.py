"""Запуск: uvicorn notification_service.main:app --host 127.0.0.1 --port 8001."""
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Body, Depends, FastAPI, Header, HTTPException, Response
from fastapi.exceptions import RequestValidationError
from sqlalchemy import select, update
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.config import Settings, settings
from app.notification_contract import AccountID, ChatNotice, NoticeID, RecipientSnapshot, VerificationMail, utc_now
from app.services.background import periodic
from notification_service.channels import Channels
from notification_service.store import Base, DeadDevice, make_engine
from notification_service.worker import run_cycle, save_chat, save_recipient


def create_app(config: Settings, *, engine=None, start_worker: bool = True) -> FastAPI:
    engine = engine if engine is not None else make_engine(config.notification_database_url)
    sessions = sessionmaker(bind=engine)
    channels = Channels(config)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not config.notification_service_token:
            raise RuntimeError("Укажите NOTIFICATION_SERVICE_TOKEN")
        if _same_database(make_url(config.database_url), engine.url):
            raise RuntimeError("У сервиса уведомлений должна быть отдельная база")
        Base.metadata.create_all(engine)
        if start_worker:
            async with periodic(lambda stop: run_cycle(sessions, channels, stop), 5, "Сервис уведомлений"):
                yield
        else:
            yield

    app = FastAPI(title="Пульс: сервис уведомлений", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def internal(authorization: str = Header("")):
        expected = f"Bearer {config.notification_service_token}"
        if not config.notification_service_token or not hmac.compare_digest(authorization.encode(), expected.encode()):
            raise HTTPException(401, "Доступ запрещён")

    @app.exception_handler(RequestValidationError)
    def invalid_payload(*_):
        # В стандартном ответе Pydantic могут отразиться секреты push-подписки.
        return Response(status_code=422)

    @app.put("/internal/recipients/{recipient_id}", status_code=204, dependencies=[Depends(internal)])
    def set_recipient(recipient_id: AccountID, snapshot: RecipientSnapshot):
        with sessions.begin() as db:
            save_recipient(db, recipient_id, snapshot)

    @app.put("/internal/chat", status_code=204, dependencies=[Depends(internal)])
    def put_chat(notice: ChatNotice):
        with sessions.begin() as db:
            if not save_chat(db, channels, notice, utc_now()):
                raise HTTPException(409, "Снимок получателя ещё не получен")

    @app.get("/internal/capabilities", dependencies=[Depends(internal)])
    def capabilities():
        return {"push_key": config.vapid_public_key if channels.push_enabled else None}

    @app.post("/internal/verify-email", status_code=204, dependencies=[Depends(internal)])
    def verify_email(message: VerificationMail):
        if channels.send_verification(message) != "sent":
            raise HTTPException(503, "Почта сейчас недоступна")

    @app.get("/internal/dead-push", dependencies=[Depends(internal)])
    def dead_devices() -> list[str]:
        with sessions() as db:
            return list(db.scalars(select(DeadDevice.id).where(
                DeadDevice.acknowledged_at.is_(None),
            ).order_by(DeadDevice.id).limit(100)))

    @app.post("/internal/dead-push/ack", status_code=204, dependencies=[Depends(internal)])
    def acknowledge(ids: Annotated[list[NoticeID], Body(max_length=100)]):
        with sessions.begin() as db:
            db.execute(update(DeadDevice).where(DeadDevice.id.in_(ids)).values(acknowledged_at=utc_now()))

    return app


def _same_database(left, right):
    if left.get_backend_name() != right.get_backend_name():
        return False
    if left.get_backend_name() == "sqlite":
        if not left.database or not right.database or ":memory:" in (left.database, right.database):
            return False
        return Path(left.database).resolve() == Path(right.database).resolve()
    return (left.host, left.port or 5432, left.database) == (right.host, right.port or 5432, right.database)


app = create_app(settings)
