import os
import re
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
import qrcode
from fastapi.testclient import TestClient
from qrcode.image.svg import SvgPathFillImage
from sqlalchemy import create_engine, delete, event, func, select, update
from sqlalchemy.engine import make_url

from app import main
from app.database import SessionLocal, migrate_schema
from app.main import app
from app.models import Doctor, DoctorMessage, InviteCode, LoginSession, User
from app.routers import doctor
from app.services.demo import DEMO_DOCTOR, DEMO_PASSWORD, DEMO_PATIENT, seed_demo_data
from app.services.doctor_chat import MAX_MESSAGE_LENGTH, PAGE_SIZE
from app.services.security import hash_password
from tests.conftest import logout

OTHER_DOCTOR = "garipova@pestrechi-crb.ru"
ADMIN = "admin@pestrechi-crb.ru"
HTMX = {"HX-Request": "true"}
FIRST_MESSAGE = "Где посмотреть расписание приёма лекарств?"
POSTGRES_URL = os.environ.get("PULSE_TEST_POSTGRES_URL")


def _login(client, email, target):
    result = client.post("/login", data={"email": email, "password": DEMO_PASSWORD})
    assert result.headers["HX-Redirect"] == target
    return client


@contextmanager
def _postgres_schema():
    url = make_url(POSTGRES_URL)
    assert url.drivername == "postgresql+psycopg"
    schema = f"pulse_test_{uuid4().hex}"
    bootstrap = create_engine(url)
    try:
        with bootstrap.begin() as conn:
            conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        try:
            options = url.query.get("options", "")
            yield url.update_query_dict({
                "options": f"{options} -csearch_path={schema}".strip(),
                "application_name": schema,
            })
        finally:
            with bootstrap.begin() as conn:
                conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
    finally:
        bootstrap.dispose()


@contextmanager
def _test_client(url, monkeypatch):
    engine = create_engine(url)
    monkeypatch.setitem(SessionLocal.kw, "bind", engine)
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(main, "migrate_schema", lambda: migrate_schema(engine))
    try:
        with TestClient(app) as test_client:
            with SessionLocal() as db:
                seed_demo_data(db)
            yield test_client
    finally:
        engine.dispose()


@pytest.fixture(params=["sqlite", "postgresql"] if POSTGRES_URL else ["sqlite"])
def client(request, tmp_path, monkeypatch):
    if request.param == "postgresql":
        with _postgres_schema() as url, _test_client(url, monkeypatch) as test_client:
            yield test_client
    else:
        with _test_client(f"sqlite:///{(tmp_path / 'doctor.db').as_posix()}", monkeypatch) as test_client:
            yield test_client


@pytest.fixture
def patient_id(client):
    with SessionLocal() as db:
        return db.scalar(select(User.id).where(User.email == DEMO_PATIENT))


def _csrf(page):
    return re.search(r'name="csrf_token" value="([^"]+)"', page.text)[1]


def _submission(page):
    return re.search(r'name="submission_id" value="([a-f0-9]{32})"', page)[1]


def _cursor(page):
    return int(re.search(r'name="after" value="(\d+)"', page.text)[1])


def _message_form(page, message):
    return {
        "message": message, "submission_id": _submission(page.text), "csrf_token": _csrf(page),
        "doctor_id": re.search(r'name="doctor_id" value="(\d+)"', page.text)[1],
        "after": _cursor(page),
    }


def _send(client, patient_id, form):
    return client.post(f"/doctor-chat/{patient_id}/messages", data=form, headers=HTMX)


def _updates(client, patient_id, after=0, doctor_id=None, *, htmx=True):
    params = {"after": after}
    if doctor_id is not None:
        params["doctor_id"] = doctor_id
    return client.get(f"/doctor-chat/{patient_id}/updates", params=params, headers=HTMX if htmx else {})


def test_cabinet_shows_assigned_patient_and_schedule_only(client, patient_id):
    assert client.get("/doctor", follow_redirects=False).headers["location"] == "/login"
    physician = _login(client, DEMO_DOCTOR, "/doctor")
    page = physician.get("/doctor")
    assert page.status_code == 200 and page.headers["cache-control"] == "no-store"
    for text in ("Кабинет врача", "Мои пациенты", "Смирнова Галина", "Эналаприл", "08:00",
                 "Принято в 08:05", "Нет отметки", "Чат с пациентом", FIRST_MESSAGE):
        assert text in page.text
    assert "Петров Олег" not in page.text and "полис" not in page.text
    assert physician.get(f"/doctor/patients/{patient_id}").status_code == 200
    assert physician.get("/doctor/patients/99999").status_code == 404
    colleague = _login(TestClient(app), OTHER_DOCTOR, "/doctor")
    assert "За вами пока нет закреплённых пациентов" in colleague.get("/doctor").text
    assert colleague.get(f"/doctor/patients/{patient_id}").status_code == 404
    assert colleague.get(f"/doctor-chat/history/{patient_id}").status_code == 404
    patient = _login(TestClient(app), DEMO_PATIENT, "/")
    assert patient.get("/doctor").status_code == 403
    chat = patient.get("/doctor-chat")
    assert "Сафин Ильдар" in chat.text and 'href="tel:112"' in chat.text
    assert "Проверить новые сообщения" in chat.text and chat.headers["cache-control"] == "no-store"


def test_chat_delivers_both_ways_and_deduplicates_a_retry_after_missing_ack(client, patient_id):
    patient = _login(client, DEMO_PATIENT, "/")
    physician = _login(TestClient(app), DEMO_DOCTOR, "/doctor")
    question = _message_form(patient.get("/doctor-chat"), ' <b>Вопрос пациента</b> ')
    answer = _message_form(physician.get("/doctor"), "Ответ врача")
    empty = _updates(patient, patient_id, question["after"])
    assert empty.status_code == 204 and empty.content == b"" and empty.headers["cache-control"] == "no-store"
    _send(patient, patient_id, question)  # Клиент не получил подтверждение.
    delta = _updates(physician, patient_id, answer["after"], answer["doctor_id"])
    assert delta.status_code == 200 and delta.headers["cache-control"] == "no-store"
    assert "&lt;b&gt;Вопрос пациента&lt;/b&gt;" in delta.text and FIRST_MESSAGE not in delta.text
    assert "<b>Вопрос пациента</b>" not in delta.text
    reply = _send(physician, patient_id, answer)
    assert reply.headers["cache-control"] == "no-store"
    assert "Сообщение отправлено" in reply.text and "Ответ врача" in reply.text
    assert "Вопрос пациента" in reply.text and FIRST_MESSAGE not in reply.text
    ack = _send(patient, patient_id, question)
    assert "Сообщение отправлено" in ack.text
    assert _submission(ack.text) != question["submission_id"]
    assert "Ответ врача" in ack.text and ack.text.count("Вопрос пациента") == 1
    received = _updates(patient, patient_id, _cursor(delta))
    assert "Ответ врача" in received.text and "Вопрос пациента" not in received.text
    assert _updates(patient, patient_id, _cursor(ack)).status_code == 204
    with SessionLocal() as db:
        rows = list(db.scalars(select(DoctorMessage).where(DoctorMessage.submission_id.in_(
            [question["submission_id"], answer["submission_id"]],
        )).order_by(DoctorMessage.id)))
        assert [(row.sender_role, row.text) for row in rows] == [
            ("patient", "<b>Вопрос пациента</b>"), ("doctor", "Ответ врача"),
        ]


@pytest.mark.skipif(not POSTGRES_URL, reason="Укажите PULSE_TEST_POSTGRES_URL")
def test_postgresql_chat_cursor_does_not_skip_concurrent_sends(monkeypatch):
    with _postgres_schema() as url, _test_client(url, monkeypatch) as patient:
        _login(patient, DEMO_PATIENT, "/")
        physician = _login(TestClient(app), DEMO_DOCTOR, "/doctor")
        with SessionLocal() as db:
            patient_id = db.scalar(select(User.id).where(User.email == DEMO_PATIENT))
        first = _message_form(patient.get("/doctor-chat"), "Первое параллельное сообщение")
        second = _message_form(physician.get("/doctor"), "Второе параллельное сообщение")
        cursor = first["after"]
        first_inserted, second_lock_started, release_first = Event(), Event(), Event()
        pids = {}
        engine = main.engine

        @event.listens_for(engine, "after_cursor_execute")
        def hold_first(conn, _cursor, statement, _params, context, _executemany):
            if statement.startswith("INSERT INTO doctor_messages") and any(
                first["submission_id"] in params.values() for params in context.compiled_parameters
            ):
                pids["first"] = conn.connection.driver_connection.info.backend_pid
                first_inserted.set()
                assert release_first.wait(10), "Тест не разрешил завершить первую отправку"

        @event.listens_for(engine, "before_cursor_execute")
        def observe_second(conn, _cursor, statement, _params, _context, _executemany):
            if first_inserted.is_set() and "FOR UPDATE OF" in statement:
                pids["second"] = conn.connection.driver_connection.info.backend_pid
                second_lock_started.set()

        with ThreadPoolExecutor(max_workers=2) as threads:
            try:
                first_post = threads.submit(_send, patient, patient_id, first)
                assert first_inserted.wait(5)
                second_post = threads.submit(_send, physician, patient_id, second)
                assert second_lock_started.wait(3), "Вторая отправка не заблокировала строку перед вставкой"
                with engine.connect() as observer:
                    deadline = monotonic() + 3
                    while pids["first"] not in observer.scalar(select(func.pg_blocking_pids(pids["second"]))):
                        assert monotonic() < deadline, "Вторая транзакция не ждёт фиксации первой"
                        sleep(0.02)
                    assert cursor == observer.scalar(select(func.max(DoctorMessage.id)).where(
                        DoctorMessage.patient_id == patient_id,
                    ))
            finally:
                release_first.set()

            first_ack = first_post.result(timeout=5)
            second_ack = second_post.result(timeout=5)

        for ack in (first_ack, second_ack):
            assert "Сообщение отправлено" in ack.text
        delta = _updates(patient, patient_id, cursor, first["doctor_id"])
        assert delta.text.count(first["message"]) == delta.text.count(second["message"]) == 1
        assert delta.text.index(second["message"]) < delta.text.index(first["message"])
        assert _updates(patient, patient_id, _cursor(delta), first["doctor_id"]).status_code == 204


@pytest.mark.parametrize(("payload", "expected"), [
    ({"message": "  \n "}, "Напишите сообщение"),
    ({"message": "а" * (MAX_MESSAGE_LENGTH + 1)}, "Сократите сообщение"),
    ({"message": "Ответ", "submission_id": "not-a-valid-id"}, "Форма устарела"),
    ({"message": "слово\0слово"}, "Уберите необычные символы"),
])
def test_chat_reports_invalid_messages_without_saving(client, patient_id, payload, expected):
    patient = _login(client, DEMO_PATIENT, "/")
    with SessionLocal() as db:
        before = db.scalar(select(func.count()).select_from(DoctorMessage))
    form = {**_message_form(patient.get("/doctor-chat"), ""), **payload}
    response = _send(patient, patient_id, form)
    assert expected in response.text and "Сообщение отправлено" not in response.text
    with SessionLocal() as db:
        assert db.scalar(select(func.count()).select_from(DoctorMessage)) == before


def test_chat_second_text_with_same_submission_id_preserves_draft(client, patient_id):
    patient = _login(client, DEMO_PATIENT, "/")
    page = patient.get("/doctor-chat")
    assert 'hx-disabled-elt="find textarea, find button, #doctor-chat-refresh"' in page.text
    assert 'hx-sync="#doctor-chat-room:drop"' in page.text
    form = _message_form(page, "Первое сообщение")
    assert "Сообщение отправлено" in _send(patient, patient_id, form).text
    second = {**form, "message": "Второе сообщение"}
    conflicting = _send(patient, patient_id, second)
    assert "Этот текст не отправлен" in conflicting.text
    assert ">\nВторое сообщение</textarea>" in conflicting.text
    assert _submission(conflicting.text) != form["submission_id"]
    assert "Второе сообщение" not in patient.get("/doctor-chat").text
    retry = {**second, "submission_id": _submission(conflicting.text)}
    assert "Сообщение отправлено" in _send(patient, patient_id, retry).text
    history = patient.get("/doctor-chat").text
    assert history.count("Первое сообщение") == history.count("Второе сообщение") == 1


@pytest.mark.parametrize("new_count", [2, PAGE_SIZE, PAGE_SIZE + 2])
def test_chat_delta_keeps_last_twenty_and_correct_history_boundary(client, patient_id, new_count):
    patient = _login(client, DEMO_PATIENT, "/")
    before = _cursor(patient.get("/doctor-chat"))
    with SessionLocal.begin() as db:
        db.add_all(DoctorMessage(
            patient_id=patient_id, sender_id=patient_id, sender_role="patient",
            submission_id=uuid4().hex, text=f"История чата [{i}]",
            sent_at=datetime.now(UTC).replace(tzinfo=None),
        ) for i in range(new_count))
    delta = _updates(patient, patient_id, before)
    assert FIRST_MESSAGE not in delta.text
    assert delta.text.count('class="doctor-chat-message__text"') == min(new_count, PAGE_SIZE)
    assert "История чата [0]" in delta.text if new_count <= PAGE_SIZE else "История чата [0]" not in delta.text
    assert ('id="doctor-chat-thread" hx-swap-oob="innerHTML"' in delta.text) == (new_count > PAGE_SIZE)
    if new_count >= PAGE_SIZE:
        older = re.search(r'href="(/doctor-chat/history/\d+\?before=\d+)"', delta.text)[1]
        earlier = patient.get(older)
        assert FIRST_MESSAGE in earlier.text and earlier.headers["cache-control"] == "no-store"
        assert f"История чата [{new_count - PAGE_SIZE}]" not in earlier.text
    else:
        assert "/doctor-chat/history/" not in delta.text
    assert _updates(patient, patient_id, _cursor(delta)).status_code == 204


def test_chat_native_form_and_persistence_after_restart(tmp_path, monkeypatch):
    url = f"sqlite:///{(tmp_path / 'restart.db').as_posix()}"
    with _test_client(url, monkeypatch) as client:
        patient = _login(client, DEMO_PATIENT, "/")
        with SessionLocal() as db:
            patient_id = db.scalar(select(User.id).where(User.email == DEMO_PATIENT))
        form = _message_form(patient.get("/doctor-chat"), "Сообщение пережило перезапуск")
        form.pop("after")  # Нативная форма отправляется без hx-include.
        response = patient.post(f"/doctor-chat/{patient_id}/messages", data=form, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/doctor-chat"
    with _test_client(url, monkeypatch) as client:
        patient = _login(client, DEMO_PATIENT, "/")
        assert patient.get("/doctor-chat").text.count("Сообщение пережило перезапуск") == 1


def test_chat_send_rejects_bad_csrf_and_other_patient(client, patient_id):
    patient = _login(client, DEMO_PATIENT, "/")
    form = _message_form(patient.get("/doctor-chat"), "Не отправлять")
    assert _send(patient, patient_id, {**form, "csrf_token": "wrong"}).status_code == 403
    denied = _send(patient, patient_id + 1, form)
    assert "Доступ к чату изменился" in denied.text and "Сообщение отправлено" not in denied.text


def test_chat_updates_denies_unauthenticated_and_outside_sessions(client, patient_id):
    with SessionLocal.begin() as db:
        outsider = User(
            email="other-patient@example.test", password_hash=hash_password(DEMO_PASSWORD), role="patient",
            last_name="Тестовый", doctor_id=db.get(User, patient_id).doctor_id,
        )
        db.add(outsider)
    for visitor, expected in (
        (client, 401),
        (_login(TestClient(app), OTHER_DOCTOR, "/doctor"), 404),
        (_login(TestClient(app), ADMIN, "/admin"), 404),
        (_login(TestClient(app), "other-patient@example.test", "/"), 404),
    ):
        denied = _updates(visitor, patient_id, htmx=False)
        assert denied.status_code == expected and denied.headers["cache-control"] == "no-store"
        assert FIRST_MESSAGE not in denied.text
    outsider = _login(TestClient(app), "other-patient@example.test", "/")
    assert outsider.get(f"/doctor-chat/history/{patient_id}").status_code == 404


@pytest.mark.parametrize("reason", ["logout", "blocked", "reassigned"])
def test_open_chat_loses_access_after_logout_block_or_reassignment(client, patient_id, reason):
    physician = _login(client, DEMO_DOCTOR, "/doctor")
    colleague = _login(TestClient(app), OTHER_DOCTOR, "/doctor")
    admin = _login(TestClient(app), ADMIN, "/admin")
    cookie = physician.cookies["pulse_session"]
    form = _message_form(physician.get("/doctor"), "Не должно сохраниться")
    with SessionLocal() as db:
        old_doctor_id = db.get(User, patient_id).doctor_id
        new_doctor_id = db.scalar(select(Doctor.id).join(Doctor.account).where(User.email == OTHER_DOCTOR))
    if reason == "logout":
        logout(physician)
    elif reason == "blocked":
        admin.post(f"/admin/doctors/{old_doctor_id}/status", data={"status": "blocked"})
    else:
        admin.post(f"/admin/patients/{patient_id}/doctor", data={"doctor_id": str(new_doctor_id)})
    physician.cookies.set("pulse_session", cookie)
    revoked = _updates(physician, patient_id, doctor_id=old_doctor_id)
    assert revoked.status_code == 200 and "chat-revoked" in revoked.headers["hx-trigger"]
    assert FIRST_MESSAGE not in revoked.text and revoked.headers["cache-control"] == "no-store"
    assert "Скопируйте черновик" in revoked.text
    denied = _send(physician, patient_id, form)
    assert "Сообщение отправлено" not in denied.text
    with SessionLocal() as db:
        assert not db.scalar(select(DoctorMessage.id).where(DoctorMessage.text == "Не должно сохраниться"))
    if reason == "logout":
        assert physician.get("/doctor", follow_redirects=False).headers["location"] == "/login"
    if reason == "reassigned":
        assert physician.get(f"/doctor/patients/{patient_id}").status_code == 404
        assert FIRST_MESSAGE in colleague.get(f"/doctor/patients/{patient_id}").text
        assert FIRST_MESSAGE in _updates(colleague, patient_id, doctor_id=new_doctor_id).text


@pytest.mark.parametrize(("email", "home", "chat_page"), [
    (DEMO_PATIENT, "/", "/doctor-chat"),
    (DEMO_DOCTOR, "/doctor", "/doctor"),
])
def test_expired_session_closes_chat_but_preserves_draft(client, patient_id, email, home, chat_page):
    participant = _login(client, email, home)
    form = _message_form(participant.get(chat_page), "\n<Черновик после окончания сеанса>")
    with SessionLocal.begin() as db:
        user_id = db.scalar(select(User.id).where(User.email == email))
        db.execute(update(LoginSession).where(LoginSession.user_id == user_id).values(
            expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1),
        ))
    revoked = _updates(participant, patient_id, doctor_id=form["doctor_id"])
    assert "Сеанс завершился" in revoked.text and FIRST_MESSAGE not in revoked.text
    assert _updates(participant, patient_id, htmx=False).status_code == 401

    for url in {home, chat_page, f"/doctor-chat/history/{patient_id}"}:
        redirect = participant.get(url, follow_redirects=False)
        assert redirect.status_code == 303 and redirect.headers["location"] == "/login"
    denied = _send(participant, patient_id, form)
    assert denied.status_code == 200 and "HX-Redirect" not in denied.headers
    assert "Сообщение не отправлено" in denied.text and "readonly" in denied.text
    assert 'href="/login" target="_blank"' in denied.text
    assert ">\n\n&lt;Черновик после окончания сеанса&gt;</textarea>" in denied.text
    assert "<form" not in denied.text and FIRST_MESSAGE not in denied.text
    native = participant.post(f"/doctor-chat/{patient_id}/messages", data=form, follow_redirects=False)
    assert native.status_code == 303 and native.headers["location"] == "/login"
    with SessionLocal() as db:
        assert db.scalar(select(DoctorMessage.id).where(DoctorMessage.submission_id == form["submission_id"])) is None


def test_patient_history_is_paginated_and_readable_without_available_doctor(client, patient_id):
    with SessionLocal.begin() as db:
        patient = db.get(User, patient_id)
        patient.doctor_id = None
        db.add_all(DoctorMessage(
            patient_id=patient_id, sender_id=patient_id, sender_role="patient",
            submission_id=uuid4().hex, text=f"Проверка истории №{i}",
            sent_at=datetime.now(UTC).replace(tzinfo=None),
        ) for i in range(PAGE_SIZE + 2))
    patient = _login(client, DEMO_PATIENT, "/")
    page = patient.get("/doctor-chat")
    assert "Сейчас написать врачу нельзя" in page.text and "Проверить новые сообщения" not in page.text
    assert FIRST_MESSAGE not in page.text
    older_link = re.search(r'href="(/doctor-chat/history/\d+\?before=\d+)"', page.text)[1]
    previous_page = patient.get(older_link)
    assert FIRST_MESSAGE in previous_page.text and "История переписки" in previous_page.text


def test_patient_draft_cannot_be_sent_to_a_new_doctor_from_an_old_chat(client, patient_id):
    patient = _login(client, DEMO_PATIENT, "/")
    admin = _login(TestClient(app), ADMIN, "/admin")
    before = patient.get("/doctor-chat")
    form = _message_form(before, "Черновик для прошлого врача")
    with SessionLocal() as db:
        new_doctor_id = db.scalar(select(Doctor.id).join(Doctor.account).where(User.email == OTHER_DOCTOR))
    admin.post(f"/admin/patients/{patient_id}/doctor", data={"doctor_id": str(new_doctor_id)})
    revoked = _updates(patient, patient_id, doctor_id=form["doctor_id"])
    assert "Доступ к чату изменился" in revoked.text and FIRST_MESSAGE not in revoked.text
    denied = _send(patient, patient_id, form)
    assert denied.status_code == 200 and "HX-Redirect" not in denied.headers
    assert ">\nЧерновик для прошлого врача</textarea>" in denied.text and "readonly" in denied.text
    assert "<form" not in denied.text and "Сообщение отправлено" not in denied.text
    current = patient.get("/doctor-chat")
    assert "Гарипова Алсу" in current.text and FIRST_MESSAGE in current.text
    assert "Черновик для прошлого врача" not in current.text


def test_patient_deletion_clears_chat_history_and_sessions(client):
    with SessionLocal.begin() as db:
        doctor_id = db.scalar(select(Doctor.id).join(Doctor.account).where(User.email == DEMO_DOCTOR))
        patient = User(
            email="cleanup-patient@example.test", password_hash=hash_password(DEMO_PASSWORD), role="patient",
            last_name="Тестовый", doctor_id=doctor_id,
        )
        db.add(patient)
        db.flush()
        patient_id = patient.id
    patient = _login(client, "cleanup-patient@example.test", "/")
    form = _message_form(patient.get("/doctor-chat"), "Переписка удаляемого пациента")
    assert "Сообщение отправлено" in _send(patient, patient_id, form).text
    with SessionLocal.begin() as db:
        db.execute(delete(User).where(User.id == patient_id))
    with SessionLocal() as db:
        assert db.scalar(select(LoginSession.id).where(LoginSession.user_id == patient_id)) is None
        assert db.scalar(select(DoctorMessage.id).where(DoctorMessage.patient_id == patient_id)) is None


def test_doctor_creates_printable_one_time_invite_and_registration_binds_patient(client, monkeypatch):
    monkeypatch.setattr(doctor, "settings", type("Settings", (), {"base_url": "https://pulse.example.test/"})())
    physician = _login(client, DEMO_DOCTOR, "/doctor")
    form = physician.get("/doctor/invites")
    assert "PLS-4827" in form.text and "PLS-3159" not in form.text
    assert physician.post("/doctor/invites", data={"patient_hint": "Тестовый"}).status_code == 403
    csrf = _csrf(form)
    assert "Напишите фамилию" in physician.post("/doctor/invites", data={"csrf_token": csrf}).text
    created = physician.post("/doctor/invites", data={
        "patient_hint": "Кузнецов Андрей Викторович", "csrf_token": csrf, "doctor_id": "2",
    })
    assert created.status_code == 200 and created.headers["cache-control"] == "no-store"
    code = re.search(r'class="doctor-print-code__value">(PLS-\d{4})<', created.text)[1]
    url = f"https://pulse.example.test/register?code={code}"
    assert f'href="{url}"' in created.text and "Сафин Ильдар" in created.text
    assert "Кузнецов Андрей" not in created.text and "Ctrl" in created.text
    embedded = re.search(r'src="data:image/svg\+xml;base64,([^"]+)"', created.text)[1]
    assert b64decode(embedded) == qrcode.make(url, image_factory=SvgPathFillImage).to_string()
    register_url = urlsplit(url)
    visitor = TestClient(app)
    prefilled = visitor.get(f"{register_url.path}?{register_url.query}")
    assert f'value="{code}"' in prefilled.text and "Сафин Ильдар" in prefilled.text
    assert prefilled.headers["referrer-policy"] == "no-referrer"
    form = {
        "code": code, "last_name": "Кузнецов", "first_name": "Андрей", "birth_date": "1955-01-02",
        "phone": "+7 917 111-22-33", "email": "visitor@example.test", "consent": "1",
        "password": "test-pass123", "password2": "test-pass123",
    }
    assert visitor.post("/register", data=form).headers["HX-Redirect"] == "/cabinet?welcome=1"
    assert "уже зарегистрировались" in visitor.post("/register", data={**form, "email": "other@example.test"}).text
    with SessionLocal() as db:
        invite = db.scalar(select(InviteCode).where(InviteCode.code == code))
        assert invite.doctor.account.email == DEMO_DOCTOR and invite.used_by.doctor_id == invite.doctor_id
        assert invite.expires_at - invite.issued_at == timedelta(days=30)
        assert invite.status == "used"
    assert "Распечатать можно только действующий код" in physician.get(created.url.path).text


def test_doctor_can_revoke_own_active_invite_but_not_colleagues(client):
    physician = _login(client, DEMO_DOCTOR, "/doctor")
    colleague = _login(TestClient(app), OTHER_DOCTOR, "/doctor")
    csrf = _csrf(physician.get("/doctor/invites"))
    colleague_csrf = _csrf(colleague.get("/doctor/invites"))
    assert colleague.get("/doctor/invites/1/print").status_code == 404
    assert colleague.post("/doctor/invites/1/revoke", data={"csrf_token": colleague_csrf}).status_code == 404
    assert physician.post("/doctor/invites/1/revoke", data={"csrf_token": "wrong"}).status_code == 403
    result = physician.post("/doctor/invites/1/revoke", data={"csrf_token": csrf})
    assert "Код PLS-4827 отменён" in result.text and "Отменён" in result.text
    assert "Распечатать можно только действующий код" in physician.get("/doctor/invites/1/print").text
    assert "Можно отменить только действующий код" in physician.post(
        "/doctor/invites/1/revoke", data={"csrf_token": csrf},
    ).text
    assert "Срок действия кода закончился" in TestClient(app).get("/register?code=PLS-4827").text
