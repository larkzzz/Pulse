"""Необязательный прогон обоих наборов таблиц на реальном PostgreSQL."""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.database import Base as AppBase
from app.models import Doctor, Medication, NotificationChatOutbox, PushSubscription, User
from app.notification_contract import local_now, utc_now
from app.services import notification_email, notification_sync, push_devices, speechkit
from notification_service.main import create_app
from notification_service.store import DeadDevice, Recipient
from notification_service.worker import run_cycle
from tests.test_doctor import POSTGRES_URL, _postgres_schema
from tests.test_notification_service import FakeChannels, TOKEN, device, notification_db


@pytest.mark.skipif(not POSTGRES_URL, reason="Укажите PULSE_TEST_POSTGRES_URL")
def test_notification_sync_and_delivery_on_postgresql(notification_db):
    _, _, config = notification_db
    with _postgres_schema() as backend_url, _postgres_schema() as service_url:
        engine = create_engine(backend_url)
        mirror = create_engine(service_url)
        try:
            AppBase.metadata.create_all(engine)
            backend, delivery = sessionmaker(engine), sessionmaker(mirror)
            with backend.begin() as db:
                doctor = User(email="doctor@example.org", password_hash="test", role="doctor")
                patient = User(email="patient@example.org", password_hash="test", doctor=Doctor(
                    account=doctor, name="Врач", role="Врач",
                ))
                db.add(patient)
                db.flush()
                patient_id, doctor_id = patient.id, doctor.id
                code = notification_email.issue(db, patient, settings.secret_key)
                assert notification_email.confirm(db, patient, settings.secret_key, code.code)
                patient.notification_email = True
                db.add(Medication(patient=patient, drug="Пример", dose="1", times=["09:05"], start_on=local_now().date()))
                push_devices.subscribe(db, patient_id, "b" * 43, device(1))
                notification_sync.bootstrap(db)
                now = utc_now()
                db.add(NotificationChatOutbox(
                    id="a" * 32, patient_id=patient_id, doctor_user_id=doctor_id, to_role="patient",
                    occurred_at=now, next_at=now,
                ))
                assert speechkit.take_quota(db, patient_id) and speechkit.take_quota(db, patient_id)
                push_id = db.scalar(select(PushSubscription.id))
            with TestClient(create_app(config, engine=mirror, start_worker=False)) as service:
                service.headers["Authorization"] = f"Bearer {TOKEN}"
                notification_sync.relay_pending(backend, service)
                with delivery.begin() as db:
                    snapshot = db.get(Recipient, patient_id)
                    assert snapshot is not None and snapshot.body["email_verified"]
                    assert [item["id"] for item in snapshot.body["push"]] == [push_id]
                    db.add(DeadDevice(id=push_id))
                notification_sync.relay_pending(backend, service)
                notification_sync.relay_pending(backend, service)
            with backend() as db:
                assert db.get(PushSubscription, push_id) is None
            channels = FakeChannels()
            run_cycle(delivery, channels)
            assert any(item.email == "patient@example.org" and item.path == "/notifications/chat" for item in channels.calls)
        finally:
            engine.dispose()
            mirror.dispose()
