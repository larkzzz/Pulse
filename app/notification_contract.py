"""Общий контракт между «Пульсом» и отдельным сервисом рассылки."""
import re
from base64 import urlsafe_b64decode
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import BaseModel, Field, field_validator

MOSCOW = ZoneInfo("Europe/Moscow")
REMINDER_TTL = timedelta(minutes=15)
CHAT_TTL = timedelta(hours=1)
MAX_DEVICES = 10
Role = Literal["patient", "doctor"]
AccountID = Annotated[int, Field(gt=0, le=2_147_483_647)]
NoticeID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]
ClockTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
_PUSH_HOSTS = {"fcm.googleapis.com", "updates.push.services.mozilla.com"}
_PUSH_DOMAINS = (".push.apple.com", ".notify.windows.com")
_MAIL_ATOM = re.compile(r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+")
_MAIL_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def local_now() -> datetime:
    return datetime.now(MOSCOW)


def due_utc(day: date, clock: str) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), MOSCOW).astimezone(UTC).replace(tzinfo=None)


def normalize_clock(value: str) -> str:
    return datetime.strptime(value, "%H:%M").strftime("%H:%M")


def valid_email(value: str) -> bool:
    local, _, domain = value.partition("@")
    labels = domain.split(".")
    return (
        len(value) <= 254 and 0 < len(local) <= 64 and len(labels) >= 2
        and all(_MAIL_ATOM.fullmatch(atom) for atom in local.split("."))
        and all(_MAIL_LABEL.fullmatch(label) for label in labels)
    )


def _key(value: str, size: int) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Недопустимый ключ")
    decoded = urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(decoded) != size:
        raise ValueError("Недопустимый размер ключа")
    return decoded


def valid_public_key(value: str) -> bool:
    try:
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _key(value, 65))
        return True
    except ValueError:
        return False


def valid_push_endpoint(value: str) -> bool:
    if not 0 < len(value) <= 2048 or not re.fullmatch(r"[\x21-\x7e]+", value) or "\\" in value:
        return False
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        return (
            url.scheme == "https" and url.netloc in (host, f"{host}:443")
            and url.path.startswith("/") and not url.fragment
            and (host in _PUSH_HOSTS or host.endswith(_PUSH_DOMAINS))
        )
    except ValueError:
        return False


class PushKeys(BaseModel):
    p256dh: str = Field(min_length=87, max_length=87)
    auth: str = Field(min_length=22, max_length=22)

    @field_validator("p256dh")
    @classmethod
    def public_key(cls, value: str) -> str:
        if not valid_public_key(value):
            raise ValueError("Недопустимый ключ подписки")
        return value

    @field_validator("auth")
    @classmethod
    def auth_key(cls, value: str) -> str:
        _key(value, 16)
        return value


class PushDevice(BaseModel):
    endpoint: str = Field(max_length=2048)
    keys: PushKeys

    @field_validator("endpoint")
    @classmethod
    def endpoint_allowed(cls, value: str) -> str:
        if not valid_push_endpoint(value):
            raise ValueError("Служба уведомлений этого браузера не поддерживается")
        return value


class DeviceSnapshot(PushDevice):
    id: NoticeID


class MedicationSlot(BaseModel):
    id: AccountID
    drug: str = Field(max_length=200)
    dose: str = Field(max_length=200)
    meal: str = Field(max_length=30)
    times: list[ClockTime] = Field(max_length=3)
    start_on: date | None = None
    until: date | None = None


class Occurrence(BaseModel):
    medication_id: AccountID
    day: date
    clock: ClockTime

    @property
    def path(self) -> str:
        return f"/reminders/{self.medication_id}/{self.day}/{self.clock.replace(':', '')}"


class RecipientSnapshot(BaseModel):
    version: int = Field(gt=0)
    role: Role | None = None
    doctor_user_id: AccountID | None = None
    email: str | None = Field(default=None, max_length=254)
    email_verified: bool = False
    push: list[DeviceSnapshot] = Field(default_factory=list, max_length=MAX_DEVICES)
    medications: list[MedicationSlot] = Field(default_factory=list)
    taken: list[Occurrence] = Field(default_factory=list)

    @field_validator("email")
    @classmethod
    def address(cls, value: str | None) -> str | None:
        if value is not None and not valid_email(value):
            raise ValueError("Некорректный почтовый адрес")
        return value


class ChatNotice(BaseModel):
    id: NoticeID
    patient_id: AccountID
    doctor_user_id: AccountID
    to_role: Role
    occurred_at: datetime
    patient_version: int | None = Field(default=None, gt=0)
    doctor_version: int | None = Field(default=None, gt=0)

    @field_validator("occurred_at")
    @classmethod
    def naive_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is not None:
            raise ValueError("Время должно быть UTC без смещения")
        return value

    @property
    def recipient_id(self) -> int:
        return self.patient_id if self.to_role == "patient" else self.doctor_user_id

    @property
    def path(self) -> str:
        return "/notifications/chat" if self.to_role == "patient" else f"/notifications/chat/{self.patient_id}"


class VerificationMail(BaseModel):
    id: NoticeID
    address: str = Field(max_length=254)
    code: str = Field(pattern=r"^[0-9]{8}$")

    @field_validator("address")
    @classmethod
    def mailbox(cls, value: str) -> str:
        if not valid_email(value):
            raise ValueError("Некорректный почтовый адрес")
        return value
