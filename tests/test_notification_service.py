from base64 import urlsafe_b64encode
from dataclasses import replace
from datetime import date, datetime, timedelta
import json
from threading import Event

import http_ece
import pytest
import requests
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from app.config import settings
from app.notification_contract import ChatNotice, DeviceSnapshot, MedicationSlot, Occurrence, RecipientSnapshot, VerificationMail
from notification_service import channels, worker
from notification_service.main import create_app
from notification_service.store import Base, ChannelDelivery, DeadDevice, ReceivedChat, Recipient, make_engine

NOW = datetime(2026, 11, 22, 5, 0)  # 08:00 МСК
DAY = date(2026, 11, 22)
TOKEN = "internal-test-only"


def _b64(data):
    return urlsafe_b64encode(data).decode().rstrip("=")


PRIVATE_KEY = _b64((7).to_bytes(32, "big"))
PUBLIC_KEY = _b64(ec.derive_private_key(7, ec.SECP256R1()).public_key().public_bytes(
    Encoding.X962, PublicFormat.UncompressedPoint,
))


def device(number: int, *, endpoint: str | None = None):
    return DeviceSnapshot(id=f"{number:032x}", endpoint=endpoint or f"https://fcm.googleapis.com/fcm/send/test-{number}",
                          keys={"p256dh": PUBLIC_KEY, "auth": _b64(b"k" * 16)})


def medication(med_id: int, *, time="08:00", until=None):
    return MedicationSlot(id=med_id, drug=f"Препарат {med_id}", dose="1 таблетка", meal="после еды",
                          times=[time], until=until)


@pytest.fixture
def notification_db(tmp_path):
    url = f"sqlite:///{(tmp_path / 'notify.db').as_posix()}"
    engine = make_engine(url)
    Base.metadata.create_all(engine)
    try:
        yield engine, sessionmaker(engine), replace(
            settings, app_env="dev", notification_database_url=url, notification_service_token=TOKEN,
            vapid_public_key=PUBLIC_KEY, vapid_private_key=PRIVATE_KEY, vapid_subject="mailto:ops@example.org",
            smtp_user="pulse@example.org", smtp_password="fake", notification_test_email="test@example.org",
        )
    finally:
        engine.dispose()


class FakeChannels:
    push_enabled = email_enabled = True

    def __init__(self, send=None):
        self.calls = []
        self.outcome = send or (lambda _: "sent")

    def send(self, dispatch):
        self.calls.append(dispatch)
        return self.outcome(dispatch)


def test_independent_delivery_by_time_and_device_and_no_duplicate_after_restart(notification_db):
    engine, sessions, _ = notification_db
    recipients = FakeChannels()
    with sessions.begin() as db:
        worker.save_recipient(db, 1, RecipientSnapshot(
            version=1, role="patient", email="patient@example.org", email_verified=True, push=[device(1), device(2)],
            medications=[medication(1), medication(2, until=DAY - timedelta(days=1)), medication(3, time="08:01"),
                         medication(4), medication(5, time="07:45")],
            taken=[Occurrence(medication_id=4, day=DAY, clock="08:00")],
        ))

    worker.run_cycle(sessions, recipients, clock=lambda: NOW)
    worker.run_cycle(sessions, recipients, clock=lambda: NOW + timedelta(seconds=5))
    engine.dispose()  # Новый экземпляр приложения читает журнал из той же базы.
    worker.run_cycle(sessionmaker(engine), recipients, clock=lambda: NOW + timedelta(seconds=10))

    assert len(recipients.calls) == 3
    assert {send.device.id for send in recipients.calls if send.device} == {device(1).id, device(2).id}
    assert all(send.path == "/reminders/1/2026-11-22/0800" for send in recipients.calls)
    assert all("таблетка" not in send.body for send in recipients.calls if send.device)
    copy, = [send for send in recipients.calls if send.email]
    assert "Препарат 1, 1 таблетка" in copy.body


def test_midnight_uses_moscow_date_and_respects_last_day(notification_db):
    _, sessions, _ = notification_db
    just_after_midnight = datetime(2026, 11, 22, 21, 2)
    channels = FakeChannels()
    with sessions.begin() as db:
        worker.save_recipient(db, 1, RecipientSnapshot(
            version=1, role="patient", push=[device(1)],
            medications=[medication(1, time="23:58", until=DAY), medication(2, time="00:01", until=DAY)],
        ))
    worker.run_cycle(sessions, channels, clock=lambda: just_after_midnight)
    assert [task.path for task in channels.calls] == ["/reminders/1/2026-11-22/2358"]


@pytest.mark.parametrize("change", ["taken", "deleted", "disabled", "blocked"])
def test_delivery_rechecks_newer_snapshot_before_sending(notification_db, change):
    _, sessions, _ = notification_db
    channels = FakeChannels()
    initial = RecipientSnapshot(version=1, role="patient", email="patient@example.org",
                                email_verified=True, medications=[medication(1)])
    with sessions.begin() as db:
        worker.save_recipient(db, 1, initial)
        worker.plan_reminders(db, channels, NOW)
    update = {
        "taken": {"taken": [Occurrence(medication_id=1, day=DAY, clock="08:00")]},
        "deleted": {"medications": []},
        "disabled": {"email": None},
        "blocked": {"role": None},
    }[change]
    with sessions.begin() as db:
        worker.save_recipient(db, 1, initial.model_copy(update={"version": 2, **update}))
        worker.save_recipient(db, 1, initial)  # Запоздавший запрос не восстанавливает старую версию.
    worker.run_cycle(sessions, channels, clock=lambda: NOW)
    assert not channels.calls
    with sessions() as db:
        assert db.scalar(select(ChannelDelivery.state)) == "skipped"
        assert db.get(Recipient, 1).version == 2


def test_retry_and_dead_subscription_do_not_affect_other_channels(notification_db):
    _, sessions, _ = notification_db
    push_started = Event()

    def outcome(send):
        if send.email:
            assert push_started.wait(3), "Почта и push должны идти отдельно"
            return "sent"
        push_started.set()
        if send.device == device(1):
            return "dead"
        previous_calls = [call for call in notifier.calls if call.device == send.device]
        return "retry" if len(previous_calls) == 1 else "sent"

    notifier = FakeChannels(outcome)
    snapshot = RecipientSnapshot(version=1, role="patient", email="patient@example.org", email_verified=True,
                                 push=[device(1), device(2)], medications=[medication(1)])
    with sessions.begin() as db:
        worker.save_recipient(db, 1, snapshot)
    worker.run_cycle(sessions, notifier, clock=lambda: NOW)
    worker.run_cycle(sessions, notifier, clock=lambda: NOW + timedelta(seconds=10))
    assert len(notifier.calls) == 3
    with sessions.begin() as db:
        assert db.get(DeadDevice, device(1).id)
        assert [sub["id"] for sub in db.get(Recipient, 1).body["push"]] == [device(2).id]
        worker.save_recipient(db, 1, snapshot.model_copy(update={"version": 2}))
    worker.run_cycle(sessions, notifier, clock=lambda: NOW + timedelta(seconds=31))
    assert len(notifier.calls) == 4
    assert notifier.calls[-1].device == device(2)
    assert sum(bool(send.email) for send in notifier.calls) == 1


def test_claim_is_durable_and_unknown_result_is_not_sent_again(notification_db):
    _, sessions, _ = notification_db
    channels = FakeChannels()
    with sessions.begin() as db:
        worker.save_recipient(db, 1, RecipientSnapshot(
            version=1, role="patient", email="patient@example.org", email_verified=True, medications=[medication(1)],
        ))
        worker.plan_reminders(db, channels, NOW)
        key = db.scalar(select(ChannelDelivery.id))
        assert worker.claim(db, key, NOW)
    with sessions.begin() as db:
        assert worker.claim(db, key, NOW) is None
    worker.run_cycle(sessions, channels, clock=lambda: NOW + timedelta(minutes=3))
    assert not channels.calls
    with sessions() as db:
        assert db.get(ChannelDelivery, key).state == "uncertain"


def test_service_api_is_private_and_chat_is_idempotent(notification_db, monkeypatch):
    engine, sessions, config = notification_db
    monkeypatch.setattr("notification_service.main.utc_now", lambda: NOW)
    notice = ChatNotice(id="b" * 32, patient_id=1, doctor_user_id=2, to_role="doctor", occurred_at=NOW)
    with TestClient(create_app(config, engine=engine, start_worker=False)) as client:
        internal = {"Authorization": f"Bearer {TOKEN}"}
        data = RecipientSnapshot(version=1, role="patient", doctor_user_id=2)
        assert client.put("/internal/recipients/1", json=data.model_dump(mode="json")).status_code == 401
        assert client.put("/internal/recipients/1", json=data.model_dump(mode="json"), headers=internal).status_code == 204
        assert client.put("/internal/recipients/2", json={
            "version": 1, "role": "doctor", "email": "doctor@example.org", "email_verified": True,
        }, headers=internal).status_code == 204
        for malformed in ("private", "x@example..org", "x@example.org\n"):
            invalid = client.put("/internal/recipients/1", json={"version": 2, "email": malformed}, headers=internal)
            assert invalid.status_code == 422 and not invalid.content
        for _ in range(2):
            assert client.put("/internal/chat", json=notice.model_dump(mode="json"), headers=internal).status_code == 204
        assert client.get("/internal/dead-push").status_code == 401
        with sessions.begin() as db:
            db.add(DeadDevice(id=device(1).id))
        assert client.get("/internal/dead-push", headers=internal).json() == [device(1).id]
        assert client.post("/internal/dead-push/ack", json=[device(1).id], headers=internal).status_code == 204
        assert client.get("/internal/dead-push", headers=internal).json() == []

    phones = FakeChannels()
    worker.run_cycle(sessions, phones, clock=lambda: NOW)
    task, = phones.calls
    assert task.title == "Новое сообщение от пациента" and task.path == "/notifications/chat/1"
    assert task.email == "doctor@example.org"


def test_chat_update_skips_previous_doctor_and_expired_events(notification_db):
    _, sessions, _ = notification_db
    notifier = FakeChannels()
    with sessions.begin() as db:
        worker.save_recipient(db, 1, RecipientSnapshot(version=1, role="patient", doctor_user_id=2))
        worker.save_recipient(db, 2, RecipientSnapshot(
            version=1, role="doctor", email="doctor@example.org", email_verified=True,
        ))
        worker.save_chat(db, notifier, ChatNotice(
            id="a" * 32, patient_id=1, doctor_user_id=2, to_role="doctor", occurred_at=NOW,
        ), NOW)
        worker.save_chat(db, notifier, ChatNotice(
            id="b" * 32, patient_id=1, doctor_user_id=2, to_role="doctor", occurred_at=NOW - timedelta(hours=1),
        ), NOW)
        worker.save_recipient(db, 1, RecipientSnapshot(version=2, role="patient", doctor_user_id=3))
    worker.run_cycle(sessions, notifier, clock=lambda: NOW)
    assert not notifier.calls


def test_development_email_routes_only_to_test_mailbox(notification_db, monkeypatch):
    _, _, config = notification_db
    calls = []

    class SMTP:
        def __init__(self, host, port, *, context, timeout):
            assert context.check_hostname

        def login(self, user, password):
            assert user == config.smtp_user and password == config.smtp_password

        def send_message(self, message, *, from_addr, to_addrs):
            calls.append((message, to_addrs))

        def close(self):
            pass

    monkeypatch.setattr(channels.smtplib, "SMTP_SSL", SMTP)
    task = channels.Dispatch("test", "Напоминание", "Текст", "/reminders/1/2026-11-22/0800", 60,
                             email="actual@example.org")
    assert channels.Channels(config).send(task) == "sent"
    (message, targets), = calls
    assert message["To"] == config.notification_test_email and targets == [config.notification_test_email]
    assert config.base_url + task.path in message.get_content()
    assert not channels.Channels(replace(config, notification_test_email="")).email_enabled


def test_web_push_without_redirects_and_with_generic_payload(notification_db, monkeypatch):
    _, _, config = notification_db

    class Reply:
        status_code = 410

    def request(_, method, url, **options):
        assert not options["allow_redirects"]
        assert url == device(1).endpoint
        return Reply()

    def send(**params):
        assert params["subscription_info"] == device(1).model_dump(exclude={"id"})
        assert "личные данные" not in params["data"]
        response = params["requests_session"].post(device(1).endpoint)
        raise channels.WebPushException("reason", response=response)

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(channels, "webpush", send)
    task = channels.Dispatch("id", "Напоминание", "Открыть Пульс", "/", 60, device=device(1))
    assert channels.Channels(config).send(task) == "dead"


def test_web_push_builds_a_vapid_signed_payload_a_browser_can_decrypt(notification_db, monkeypatch):
    _, _, config = notification_db
    receiver = ec.derive_private_key(13, ec.SECP256R1())
    receiver_public = receiver.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    auth = b"test-push-secret"
    target = DeviceSnapshot(id=device(1).id, endpoint=device(1).endpoint,
                            keys={"p256dh": _b64(receiver_public), "auth": _b64(auth)})
    sent = []

    def accept(_, method, url, **opts):
        sent.append((method, url, opts))
        response = requests.Response()
        response.status_code = 201
        return response

    monkeypatch.setattr(requests.Session, "request", accept)
    task = channels.Dispatch("local-demo", "Пульс", "Откройте приложение", "/notifications/chat", 60, device=target)
    assert channels.Channels(config).send(task) == "sent"
    (method, endpoint, request), = sent
    assert method == "POST" and endpoint == target.endpoint and not request["allow_redirects"]
    assert request["headers"]["Authorization"].startswith("vapid t=")
    assert f",k={PUBLIC_KEY}" in request["headers"]["Authorization"]
    assert request["headers"]["TTL"] == "60"
    assert json.loads(http_ece.decrypt(request["data"], private_key=receiver, auth_secret=auth)) == {
        "title": task.title, "body": task.body, "url": task.path, "tag": task.key,
    }


@pytest.mark.parametrize("error, result", [
    (requests.ConnectionError(MaxRetryError(None, "/", reason=NewConnectionError(None, "DNS or connect"))), "retry"),
    (requests.ConnectionError(ProtocolError("Connection aborted after sending")), "uncertain"),
    (requests.ReadTimeout("Response not received"), "uncertain"),
])
def test_push_retries_only_certain_pre_connection_errors(notification_db, monkeypatch, error, result):
    _, _, config = notification_db

    def send(**_):
        raise error

    monkeypatch.setattr(channels, "webpush", send)
    task = channels.Dispatch("id", "Напоминание", "Открыть Пульс", "/", 60, device=device(1))
    assert channels.Channels(config).send(task) == result


def test_http_408_is_retried(notification_db, monkeypatch):
    _, _, config = notification_db

    def send(**_):
        response = requests.Response()
        response.status_code = 408
        raise channels.WebPushException("timeout", response=response)

    monkeypatch.setattr(channels, "webpush", send)
    assert channels.Channels(config).send(channels.Dispatch("id", "Пульс", "Открыть", "/", 60, device=device(1))) == "retry"


def test_invalid_vapid_file_does_not_get_created_or_report_ready(notification_db, tmp_path):
    engine, _, config = notification_db
    missing = tmp_path / "private_key.pem"
    wrong = replace(config, vapid_private_key=str(missing))
    assert not channels.Channels(wrong).push_enabled
    assert not missing.exists()
    mismatched = replace(config, vapid_private_key=_b64((11).to_bytes(32, "big")))
    assert not channels.Channels(mismatched).push_enabled
    with TestClient(create_app(wrong, engine=engine, start_worker=False)) as client:
        assert client.get("/internal/capabilities").status_code == 401
        response = client.get("/internal/capabilities", headers={"Authorization": f"Bearer {TOKEN}"})
        assert response.json() == {"push_key": None}
    assert not missing.exists()


def test_failure_of_one_delivery_does_not_abort_other_pushes(notification_db):
    _, sessions, _ = notification_db
    notifier = FakeChannels()

    def send(_):
        if len(notifier.calls) == 1:
            raise RuntimeError("unexpected")
        return "sent"

    notifier.outcome = send
    with sessions.begin() as db:
        worker.save_recipient(db, 1, RecipientSnapshot(
            version=1, role="patient", push=[device(1), device(2)], medications=[medication(1)],
        ))
    worker.run_cycle(sessions, notifier, clock=lambda: NOW)
    with sessions() as db:
        assert sorted(db.scalars(select(ChannelDelivery.state))) == ["sent", "uncertain"]


def test_unconfirmed_email_is_not_sent_even_from_legacy_service_snapshot(notification_db):
    _, sessions, _ = notification_db
    notifier = FakeChannels()
    with sessions.begin() as db:
        model = RecipientSnapshot(version=1, role="patient", email="unconfirmed@example.org", medications=[medication(1)])
        previous_format = model.model_dump(mode="json", exclude={"email_verified"})
        db.add(Recipient(id=1, role="patient", version=1, body=previous_format))
    worker.run_cycle(sessions, notifier, clock=lambda: NOW)
    assert notifier.calls == []


def test_missing_recipient_does_not_consume_chat_event_and_verification_has_no_health_data(notification_db, monkeypatch):
    engine, sessions, config = notification_db
    monkeypatch.setattr("notification_service.main.utc_now", lambda: NOW)
    mails = []
    monkeypatch.setattr(channels.Channels, "_email", lambda _, dispatch: mails.append(dispatch) or "sent")
    payload = ChatNotice(id="d" * 32, patient_id=1, doctor_user_id=2, to_role="doctor", occurred_at=NOW,
                         doctor_version=2)
    code = VerificationMail(id="e" * 32, address="doctor@example.org", code="01234567")
    with TestClient(create_app(config, engine=engine, start_worker=False)) as client:
        client.headers["Authorization"] = f"Bearer {TOKEN}"
        assert client.put("/internal/chat", json=payload.model_dump(mode="json")).status_code == 409
        with sessions() as db:
            assert db.get(ReceivedChat, payload.id) is None
        assert client.put("/internal/recipients/1", json={"version": 1, "role": "patient", "doctor_user_id": 2}).status_code == 204
        assert client.put("/internal/recipients/2", json={
            "version": 1, "role": "doctor", "email": code.address, "email_verified": True,
        }).status_code == 204
        assert client.put("/internal/chat", json=payload.model_dump(mode="json")).status_code == 409
        assert client.put("/internal/recipients/2", json={
            "version": 2, "role": "doctor", "email": code.address, "email_verified": True,
        }).status_code == 204
        assert client.put("/internal/chat", json=payload.model_dump(mode="json")).status_code == 204
        assert client.post("/internal/verify-email", json=code.model_dump()).status_code == 204
    mail, = mails
    assert mail.email == code.address
    assert f"Код: {code.code}" in mail.body and not mail.path and "лекарств" not in mail.body
    notifier = FakeChannels()
    worker.run_cycle(sessions, notifier, clock=lambda: NOW)
    assert len(notifier.calls) == 1
