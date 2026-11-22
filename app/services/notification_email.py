"""Одноразовый код подтверждает владение текущим почтовым адресом."""
import hmac
import secrets
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import NotificationEmail, User
from app.notification_contract import VerificationMail, utc_now, valid_email

CODE_TTL = timedelta(minutes=15)
_MIN_INTERVAL = timedelta(minutes=1)
_MAX_REQUESTS = 6
_MAX_ATTEMPTS = 5


class VerificationError(ValueError):
    pass


def lock_user(db: Session, user_id: int) -> User:
    if db.get_bind().dialect.name == "sqlite":
        db.execute(update(User).where(User.id == user_id).values(id=User.id))
    return db.scalar(select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True))


def verified(db: Session, user: User) -> bool:
    row = db.get(NotificationEmail, user.id)
    return bool(row and row.verified and row.address == user.email)


def invalidate(db: Session, user_id: int) -> None:
    row = db.get(NotificationEmail, user_id)
    if row:
        row.address, row.verified, row.nonce, row.expires_at = "", False, None, None


def _code(secret: str, user_id: int, address: str, nonce: str) -> str:
    digest = hmac.digest(secret.encode(), f"verify-email:{user_id}:{address}:{nonce}".encode(), "sha256")
    return f"{int.from_bytes(digest, 'big') % 100_000_000:08d}"


def issue(db: Session, user: User, secret: str) -> VerificationMail:
    user = lock_user(db, user.id)
    if not valid_email(user.email):
        raise VerificationError("Сначала укажите правильный адрес почты.")
    if verified(db, user):
        raise VerificationError("Этот адрес уже подтверждён.")
    now = utc_now()
    row = db.get(NotificationEmail, user.id)
    if not row:
        row = NotificationEmail(user_id=user.id, address=user.email, day_requests=0)
        db.add(row)
    if row.last_request and row.last_request + _MIN_INTERVAL > now:
        raise VerificationError("Подождите минуту, прежде чем запрашивать новый код.")
    count = row.day_requests if row.last_request and row.last_request.date() == now.date() else 0
    if count >= _MAX_REQUESTS:
        raise VerificationError("Сегодня уже запрошено несколько кодов. Попробуйте завтра.")
    row.address, row.verified, row.attempts = user.email, False, 0
    row.last_request, row.day_requests = now, count + 1
    row.nonce, row.expires_at = secrets.token_hex(16), now + CODE_TTL
    return VerificationMail(id=row.nonce, address=row.address, code=_code(secret, user.id, row.address, row.nonce))


def confirm(db: Session, user: User, secret: str, code: str) -> bool:
    user = lock_user(db, user.id)
    row = db.get(NotificationEmail, user.id)
    if not row or row.address != user.email or not row.nonce or not row.expires_at or row.expires_at <= utc_now():
        raise VerificationError("Код недействителен. Запросите новый.")
    if row.attempts >= _MAX_ATTEMPTS:
        raise VerificationError("Проверить этот код больше нельзя. Запросите новый.")
    row.attempts += 1
    if len(code) != 8 or not code.isascii() or not hmac.compare_digest(_code(secret, user.id, row.address, row.nonce), code):
        return False
    row.verified, row.nonce, row.expires_at = True, None, None
    user.notification_email = False  # После подтверждения пациент сам включает письма.
    return True
