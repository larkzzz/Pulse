import re
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from threading import Event

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select

from app.config import settings
from app.database import SessionLocal
from app.main import app
from app.models import Intake, Medication, NotificationChatOutbox, NotificationEmail, NotificationSync, PushSubscription, User
from app.notification_contract import MOSCOW, Occurrence, local_now, utc_now
from app.routers import notifications
from app.services import notification_gateway, notification_sync, speechkit
from app.services.demo import DEMO_DOCTOR, DEMO_PASSWORD, DEMO_PATIENT
from app.services.intakes import patient_day
from notification_service.main import create_app
from notification_service.store import DeadDevice, Recipient
from notification_service.worker import run_cycle
from tests.conftest import logout
from tests.test_notification_service import FakeChannels, PUBLIC_KEY, TOKEN, device, notification_db


def _field(page, field):
    return re.search(rf'name="{field}" value="([^"]+)"', page.text)[1]


def _login(client, email, **extra):
    return client.post("/login", data={"email": email, "password": DEMO_PASSWORD, **extra})


def _verified_email(*emails):
    with SessionLocal.begin() as db:
        for email in emails:
            user = db.scalar(select(User).where(User.email == email))
            db.add(NotificationEmail(user_id=user.id, address=email, verified=True))
            user.notification_email = True


def _profile_id(email):
    with SessionLocal() as db:
        return db.scalar(select(User.id).where(User.email == email))


def _reminder(clock="21:00", day=None):
    return Occurrence(medication_id=1, day=day or local_now().date(), clock=clock).path


def test_reminder_prompts_for_sign_in_and_never_displays_other_patients_data(client):
    path = _reminder()
    response = client.get(path, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/login?from_notice=true"
    assert _field(client.get(response.headers["location"]), "from_notice") == "true"
    assert _login(client, DEMO_PATIENT, from_notice="true").headers["HX-Redirect"] == path
    page = client.get(path)
    assert page.status_code == 200 and "Эналаприл" in page.text and "21:00" in page.text
    assert page.headers["cache-control"] == "no-store"

    with SessionLocal.begin() as db:
        patient = db.scalar(select(User).where(User.email == "petrov@mail.ru"))
        patient.status = "active"
    with TestClient(app) as visitor:
        _login(visitor, "petrov@mail.ru")
        response = visitor.get(path)
        assert response.status_code == 404 and "Эналаприл" not in response.text
        assert visitor.get(f"{path}/audio").status_code == 404


def test_only_todays_own_reminder_can_be_marked_and_repeated_post_is_safe(patient_client):
    path = _reminder()
    assert patient_client.post(path).status_code == 403
    csrf = _field(patient_client.get(path), "notification_csrf")
    yesterday = _reminder(day=local_now().date() - timedelta(days=1))
    assert patient_client.get(yesterday).status_code == 404
    patient_client.post(yesterday, data={"notification_csrf": csrf})
    for _ in range(2):
        assert "Уже отмечено" in patient_client.post(path, data={"notification_csrf": csrf}).text
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(Intake).where(Intake.time == "21:00")) == 1
        assert db.get(NotificationSync, _profile_id(DEMO_PATIENT)).next_at is not None


def test_settings_for_patient_and_doctor_save_independently(patient_client):
    _verified_email(DEMO_DOCTOR)
    config = patient_client.get("/cabinet")
    assert patient_client.post("/cabinet/notifications", data={"email": "1"}).status_code == 403
    form = {"notification_csrf": _field(config, "notification_csrf"), "voice": "1"}
    saved = patient_client.post("/cabinet/notifications", data=form, headers={"HX-Request": "true"})
    assert "Настройки сохранены" in saved.text
    assert patient_client.get("/doctor/notifications").status_code == 403

    _login(patient_client, DEMO_DOCTOR)
    page = patient_client.get("/doctor/notifications")
    assert page.status_code == 200 and "Голосом" not in page.text
    patient_client.post("/doctor/notifications", data={
        "notification_csrf": _field(page, "notification_csrf"), "email": "1",
    })
    with SessionLocal() as db:
        patient = db.scalar(select(User).where(User.email == DEMO_PATIENT))
        assert not patient.notification_push and not patient.notification_email and patient.notification_voice
        doctor = db.scalar(select(User).where(User.email == DEMO_DOCTOR))
        assert not doctor.notification_push and doctor.notification_email


def test_devices_are_validated_and_can_be_removed_without_affecting_other_browsers(patient_client, monkeypatch):
    config = replace(settings, app_env="dev", notification_service_token=TOKEN, vapid_public_key=PUBLIC_KEY)
    monkeypatch.setattr(notifications, "settings", config)
    monkeypatch.setattr(notification_gateway, "push_ready", lambda _: True)
    first = device(1).model_dump(exclude={"id"})
    second = device(2).model_dump(exclude={"id"})
    my_key = _field(patient_client.get("/cabinet"), "notification_csrf")
    headers = {"X-Notification-Token": my_key}
    url = "/notifications/device"
    assert patient_client.post(url, json=first).status_code == 403
    assert patient_client.post(url, json={**first, "endpoint": "https://example.invalid/not-push"}, headers=headers).status_code == 422
    assert patient_client.post(url, content=b" " * 5000, headers=headers).status_code == 413
    assert patient_client.post(url, json=first, headers=headers).status_code == 204
    assert patient_client.post(url, json=first, headers=headers).status_code == 204
    assert patient_client.get(f"{url}/status").json()["endpoint_hash"] == sha256(first["endpoint"].encode()).hexdigest()
    with TestClient(app) as other:
        _login(other, DEMO_PATIENT)
        second_headers = {"X-Notification-Token": _field(other.get("/cabinet"), "notification_csrf")}
        assert other.post(url, json=first, headers=second_headers).status_code == 409
        assert other.post(url, json=second, headers=second_headers).status_code == 204
        assert patient_client.delete(url, headers=headers).status_code == 204
        with SessionLocal() as db:
            assert [sub.subscription for sub in db.scalars(select(PushSubscription))] == [second]
        logout(other)
        with SessionLocal() as db:
            assert db.scalar(select(PushSubscription)) is None


def test_speechkit_is_private_cached_and_supports_audio_range(patient_client, monkeypatch):
    config = replace(settings, yandex_folder_id="fake-folder", speechkit_api_key="fake-key")
    monkeypatch.setattr(notifications, "settings", config)
    calls = []

    @contextmanager
    def stream(method, url, **kwargs):
        calls.append((method, url, kwargs["data"], kwargs["headers"]))
        yield httpx.Response(200, content=b"ID3 test", request=httpx.Request(method, url))

    monkeypatch.setattr(speechkit, "_cache", OrderedDict())
    monkeypatch.setattr(speechkit.httpx, "stream", stream)
    path = _reminder()
    assert 'preload="none"' in patient_client.get(path).text and not calls
    audio = patient_client.get(f"{path}/audio", headers={"Range": "bytes=0-1"})
    assert audio.status_code == 206 and audio.content == b"ID"
    assert audio.headers["Content-Range"] == "bytes 0-1/8"
    assert audio.headers["Cache-Control"] == "no-store"
    assert patient_client.get(f"{path}/audio").content == b"ID3 test"
    send, = calls
    assert send[3]["Authorization"] == "Api-Key fake-key"
    assert "Эналаприл" in send[2]["text"] and "Смирнова" not in send[2]["text"]
    token = _field(patient_client.get("/cabinet"), "notification_csrf")
    patient_client.post("/cabinet/notifications", data={"notification_csrf": token})
    assert patient_client.get(f"{path}/audio").status_code == 404


def test_speechkit_failure_keeps_on_screen_reminder(patient_client, monkeypatch):
    config = replace(settings, yandex_folder_id="fake", speechkit_api_key="unavailable")
    monkeypatch.setattr(notifications, "settings", config)

    @contextmanager
    def stream(method, url, **kwargs):
        raise httpx.ConnectTimeout("test")
        yield

    monkeypatch.setattr(speechkit.httpx, "stream", stream)
    path = _reminder()
    assert patient_client.get(f"{path}/audio").status_code == 503
    assert "Эналаприл" in patient_client.get(path).text


def test_outbox_transfers_updates_chat_both_ways_and_purges_dead_device(patient_client, notification_db, monkeypatch):
    engine, service_sessions, config = notification_db
    monkeypatch.setattr(notification_sync, "settings", config)
    _verified_email(DEMO_PATIENT, DEMO_DOCTOR)
    patient_id, doctor_id = _profile_id(DEMO_PATIENT), _profile_id(DEMO_DOCTOR)
    assert patient_id != doctor_id
    with SessionLocal.begin() as db:
        notification_sync.bootstrap(db)

    def message(session, path, text):
        page = session.get(path)
        form = {name: _field(page, name) for name in ("doctor_id", "submission_id", "csrf_token")}
        form["message"] = text
        for _ in range(2):
            assert session.post(f"/doctor-chat/{patient_id}/messages", data=form,
                                headers={"HX-Request": "true"}).status_code == 200

    message(patient_client, "/doctor-chat", "Текст пациента остаётся в чате")
    with TestClient(app) as doctor_browser:
        _login(doctor_browser, DEMO_DOCTOR)
        message(doctor_browser, f"/doctor/patients/{patient_id}", "Текст врача остаётся в чате")
        target = doctor_browser.get(f"/notifications/chat/{patient_id}", follow_redirects=False)
        assert target.headers["Location"] == f"/doctor/patients/{patient_id}#doctor-chat-title"
    assert patient_client.get("/notifications/chat", follow_redirects=False).headers["Location"] == "/doctor-chat"
    with SessionLocal() as db:
        outbox = db.scalars(select(NotificationChatOutbox)).all()
        assert sorted(event.to_role for event in outbox) == ["doctor", "patient"]
        assert db.scalar(select(NotificationSync.next_at).where(NotificationSync.user_id == patient_id)) is not None

    monkeypatch.setattr(notifications, "settings", config)
    monkeypatch.setattr(notification_gateway, "push_ready", lambda _: True)
    assert patient_client.post("/notifications/device", json=device(1).model_dump(exclude={"id"}), headers={
        "X-Notification-Token": _field(patient_client.get("/cabinet"), "notification_csrf"),
    }).status_code == 204
    with SessionLocal() as db:
        subscription_id = db.scalar(select(PushSubscription.id))

    with TestClient(create_app(config, engine=engine, start_worker=False)) as service:
        service.headers["Authorization"] = f"Bearer {TOKEN}"
        notification_sync.relay_pending(SessionLocal, service)
        with service_sessions.begin() as db:
            snapshot = db.get(Recipient, patient_id).body
            assert snapshot["doctor_user_id"] == doctor_id
            assert [p["id"] for p in snapshot["push"]] == [subscription_id]
            assert "phone" not in snapshot and "first_name" not in snapshot and "messages" not in snapshot
            db.add(DeadDevice(id=subscription_id))
        notification_sync.relay_pending(SessionLocal, service)
        with SessionLocal() as db:
            assert db.scalar(select(PushSubscription)) is None
            assert db.scalar(select(NotificationChatOutbox)) is None
            assert db.get(NotificationSync, patient_id).next_at is not None
        notification_sync.relay_pending(SessionLocal, service)
        assert service.get("/internal/dead-push").json() == []
        with service_sessions() as db:
            assert db.get(Recipient, patient_id).body["push"] == []

    # Нет запросов к приложению: рассылка использует только свою БД.
    channels = FakeChannels()
    run_cycle(service_sessions, channels)
    copies = {task.title: task for task in channels.calls if task.email and task.path.startswith("/notifications/chat")}
    assert copies["Новое сообщение от врача"].email == DEMO_PATIENT
    assert copies["Новое сообщение от пациента"].email == DEMO_DOCTOR
    assert all("остаётся" not in task.body for task in copies.values())


def test_changes_are_not_lost_when_service_is_unavailable(patient_client):
    patient_id = _profile_id(DEMO_PATIENT)
    assert patient_client.post("/cabinet/medications", data={
        "drug": "Пробная запись", "dose": "Пробная доза", "time1": "9:05", "time2": "09:05",
    }).status_code == 200
    with SessionLocal() as db:
        row = db.scalar(select(Medication).where(Medication.drug == "Пробная запись"))
        assert row.times == ["09:05"]
        med_id = row.id
        version = db.get(NotificationSync, patient_id).version

    class Offline:
        def get(self, _):
            raise httpx.ConnectError("offline")

    with pytest.raises(httpx.ConnectError):
        notification_sync.relay_pending(SessionLocal, Offline())
    with SessionLocal() as db:
        sync = db.get(NotificationSync, patient_id)
        assert sync.next_at is not None and sync.version == version
    patient_client.delete(f"/cabinet/medications/{med_id}")
    with SessionLocal() as db:
        assert db.get(NotificationSync, patient_id).version == version + 1


def test_unavailable_service_backs_off_and_logs_once(monkeypatch, caplog):
    now = 0
    attempts = []

    def probe(*_):
        attempts.append(now)
        if now < 9:
            raise httpx.ConnectError("offline")

    monkeypatch.setattr(notification_sync, "relay", probe)
    loop = notification_sync.RelayLoop(None, settings, clock=lambda: now)
    with caplog.at_level("INFO", logger=notification_sync.__name__):
        for now in (0, 1, 3, 4, 8, 9, 10):
            loop(lambda: False)
    assert attempts == [0, 3, 9, 10]
    assert caplog.text.count("Очередь сохранена") == 1
    assert caplog.text.count("Связь с сервисом уведомлений восстановлена") == 1


def test_legacy_intake_is_recognized_by_page_and_relay(patient_client, notification_db):
    engine, service_sessions, config = notification_db
    patient_id = _profile_id(DEMO_PATIENT)
    _verified_email(DEMO_PATIENT)
    with SessionLocal.begin() as db:
        db.get(Medication, 1).times = ["9:5"]
        db.add(Intake(medication_id=1, intake_date=local_now().date(), time="9:5", taken_at=datetime(2026, 1, 1, 9, 6)))
        notification_sync.bootstrap(db)

    path = _reminder("09:05")
    page = patient_client.get(path)
    assert "Уже отмечено: лекарство принято" in page.text
    with SessionLocal() as db:
        item = next(row for row in patient_day(db, patient_id, local_now().date())["intakes"] if row["time"] == "09:05")
        assert item["status"] == "taken" and item["taken_at"] == "09:06"
    token = _field(patient_client.get("/cabinet"), "notification_csrf")
    assert patient_client.post(path, data={"notification_csrf": token}).status_code == 200
    with SessionLocal() as db:
        rows = list(db.scalars(select(Intake.time).where(Intake.medication_id == 1)))
        assert "09:05" not in rows

    with TestClient(create_app(config, engine=engine, start_worker=False)) as service:
        service.headers["Authorization"] = f"Bearer {TOKEN}"
        notification_sync.relay_pending(SessionLocal, service)
    with service_sessions() as db:
        body = db.get(Recipient, patient_id).body
        assert next(med for med in body["medications"] if med["id"] == 1)["times"] == ["09:05"]
        assert "09:05" in {row["clock"] for row in body["taken"]}


def test_ordinary_login_does_not_follow_an_old_notification(client):
    client.get(_reminder(), follow_redirects=False)
    assert 'name="from_notice"' not in client.get("/login").text
    assert _login(client, DEMO_PATIENT, from_notice="true").headers["HX-Redirect"] == "/"


def test_previous_day_is_only_available_just_after_midnight(patient_client, monkeypatch):
    today = local_now().date()
    current = datetime.combine(today, datetime.min.time(), MOSCOW) + timedelta(minutes=3)
    midnight_utc = datetime.combine(today - timedelta(days=1), datetime.min.time()) + timedelta(hours=21, minutes=3)
    monkeypatch.setattr(notifications, "local_now", lambda: current)
    monkeypatch.setattr(notifications, "utc_now", lambda: midnight_utc)
    with SessionLocal.begin() as db:
        db.get(Medication, 1).times = ["23:58"]
    path = _reminder("23:58", today - timedelta(days=1))
    assert "Это напоминание за прошлый день" in patient_client.get(path).text
    assert patient_client.get(_reminder("23:58", today - timedelta(days=2))).status_code == 404
    with SessionLocal.begin() as db:
        db.get(Medication, 1).start_on = today
    assert patient_client.get(path).status_code == 404


def test_email_requires_confirmation_and_new_address_disables_delivery(patient_client, monkeypatch):
    config = replace(settings, app_env="dev", notification_service_token=TOKEN)
    monkeypatch.setattr(notifications, "settings", config)
    received = []
    monkeypatch.setattr(notification_gateway, "send_verification", lambda _, mail: received.append(mail) is None)
    csrf = _field(patient_client.get("/cabinet"), "notification_csrf")
    form = {"notification_csrf": csrf, "email": "1"}
    patient_id = _profile_id(DEMO_PATIENT)
    assert patient_client.post("/cabinet/notifications", data=form).status_code == 200
    with SessionLocal() as db:
        assert not db.get(User, patient_id).notification_email
        assert notification_sync._snapshot(db, patient_id, 1).email is None
    assert patient_client.post("/notifications/email/request").status_code == 403
    patient_client.post("/notifications/email/request", data=form)
    patient_client.post("/notifications/email/request", data=form)
    mail, = received
    assert mail.address == DEMO_PATIENT
    patient_client.post("/notifications/email/confirm", data={**form, "code": "123"})
    patient_client.post("/notifications/email/confirm", data={**form, "code": mail.code})
    with SessionLocal() as db:
        assert db.get(NotificationEmail, patient_id).verified
        assert not db.get(User, patient_id).notification_email

    patient_client.post("/cabinet/notifications", data=form)
    with SessionLocal() as db:
        assert notification_sync._snapshot(db, patient_id, 1).email == DEMO_PATIENT
    patient_client.post("/cabinet/profile", data={
        "last_name": "Смирнова", "first_name": "Галина", "phone": "+79991234567", "email": "new@example.org",
    })
    patient_client.post("/notifications/email/confirm", data={**form, "code": mail.code})
    with SessionLocal() as db:
        assert not db.get(NotificationEmail, patient_id).verified
        assert notification_sync._snapshot(db, patient_id, 2).email is None


def test_rotation_requires_a_current_browser_and_configured_service(patient_client, monkeypatch):
    monkeypatch.setattr(notifications, "settings", replace(
        settings, app_env="dev", notification_service_token=TOKEN, vapid_public_key=PUBLIC_KEY,
    ))
    ready = False
    monkeypatch.setattr(notification_gateway, "push_ready", lambda _: ready)
    csrf = _field(patient_client.get("/cabinet"), "notification_csrf")
    headers = {"X-Notification-Token": csrf}
    url = "/notifications/device"
    first, next_device = [device(i).model_dump(exclude={"id"}) for i in (1, 2)]
    assert not patient_client.get(f"{url}/status").json()["ready"]
    assert patient_client.post(url, json=first, headers=headers).status_code == 503
    ready = True
    assert patient_client.put(url, json=first, headers=headers).status_code == 409
    assert patient_client.post(url, json=first, headers=headers).status_code == 204
    assert patient_client.put(url, json=next_device, headers=headers).status_code == 204
    assert patient_client.get("/logout").status_code == 200
    assert patient_client.post("/logout", data={"logout_csrf": "wrong"}, follow_redirects=False).status_code == 303
    status = patient_client.get(f"{url}/status").json()
    assert status["endpoint_hash"] == sha256(next_device["endpoint"].encode()).hexdigest()
    logout(patient_client)
    assert patient_client.get(f"{url}/status", follow_redirects=False).status_code == 303
    with SessionLocal() as db:
        assert db.scalar(select(PushSubscription)) is None


def test_speech_misses_have_an_account_quota(patient_client, monkeypatch):
    config = replace(settings, yandex_folder_id="test-quota", speechkit_api_key="fake")
    monkeypatch.setattr(notifications, "settings", config)
    monkeypatch.setattr(speechkit, "_PER_HOUR", 1)
    monkeypatch.setattr(speechkit, "_cache", OrderedDict())
    monkeypatch.setattr(speechkit, "_synthesize", lambda *_: b"ID3 test")
    first = f"{_reminder()}/audio"
    second = f"{_reminder('08:00')}/audio"
    assert patient_client.get(first).status_code == 200
    assert patient_client.get(second).status_code == 429
    assert patient_client.get(first).status_code == 200  # Получение из кэша не расходует квоту.


def test_speech_does_not_start_a_second_synthesis_for_same_text(monkeypatch):
    config = replace(settings, yandex_folder_id="cache-test", speechkit_api_key="fake")
    started, complete = Event(), Event()
    reserved = []

    def synthesize(*_):
        started.set()
        assert complete.wait(5)
        return b"ID3 test"

    def reserve():
        reserved.append(1)
        return True

    monkeypatch.setattr(speechkit, "_cache", OrderedDict())
    monkeypatch.setattr(speechkit, "_synthesize", synthesize)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(speechkit.audio, config, "Напоминание", reserve)
        try:
            assert started.wait(5)
            with pytest.raises(speechkit.SpeechBusy):
                speechkit.audio(config, "Напоминание", reserve)
        finally:
            complete.set()
        assert pending.result() == b"ID3 test"
    assert reserved == [1]


def test_chat_is_relayed_after_notification_database_loses_snapshots(patient_client, notification_db):
    engine, service_sessions, config = notification_db
    _verified_email(DEMO_PATIENT)
    patient_id, doctor_id = _profile_id(DEMO_PATIENT), _profile_id(DEMO_DOCTOR)
    with SessionLocal.begin() as db:
        notification_sync.bootstrap(db)
    with TestClient(create_app(config, engine=engine, start_worker=False)) as service:
        service.headers["Authorization"] = f"Bearer {TOKEN}"
        notification_sync.relay_pending(SessionLocal, service)
        with service_sessions.begin() as db:
            db.execute(delete(Recipient))
        now = utc_now()
        with SessionLocal.begin() as db:
            assert db.get(NotificationSync, patient_id).next_at is None
            db.add(NotificationChatOutbox(
                id="f" * 32, patient_id=patient_id, doctor_user_id=doctor_id, to_role="patient", occurred_at=now, next_at=now,
            ))
        notification_sync.relay_pending(SessionLocal, service)
        with SessionLocal() as db:
            assert db.scalar(select(NotificationChatOutbox)) is None
    notifier = FakeChannels()
    run_cycle(service_sessions, notifier)
    assert any(task.title == "Новое сообщение от врача" and task.email == DEMO_PATIENT for task in notifier.calls)
