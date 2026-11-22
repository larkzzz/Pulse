"""Отправка по независимым каналам. Ошибки наружу не содержат данных получателей."""
import hmac
import json
import socket
import smtplib
import ssl
from base64 import urlsafe_b64encode
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate
from logging import getLogger
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from py_vapid import Vapid02, VapidException
from pywebpush import WebPushException, webpush
from urllib3.exceptions import NewConnectionError

from app.config import Settings
from app.notification_contract import DeviceSnapshot, VerificationMail, valid_email, valid_public_key, valid_push_endpoint

Outcome = Literal["sent", "retry", "dead", "failed", "uncertain"]


def _site(settings: Settings) -> str:
    try:
        url = urlsplit(settings.base_url)
        allowed = ("https",) if settings.app_env == "prod" else ("http", "https")
        if url.scheme in allowed and url.hostname and not (
            url.username or url.password or url.query or url.fragment or url.path.rstrip("/")
        ):
            return settings.base_url.rstrip("/")
    except ValueError:
        pass
    return ""


@dataclass(frozen=True)
class Dispatch:
    key: str
    title: str
    body: str
    path: str
    ttl: int
    email: str | None = None
    device: DeviceSnapshot | None = None


class _NoRedirects(requests.Session):
    def request(self, *args, **kwargs):
        kwargs["allow_redirects"] = False
        return super().request(*args, **kwargs)


def _load_vapid(settings: Settings) -> Vapid02 | None:
    if not (settings.vapid_public_key or settings.vapid_private_key or settings.vapid_subject):
        return None
    try:
        if not valid_public_key(settings.vapid_public_key) or not settings.vapid_private_key:
            raise ValueError
        secret = settings.vapid_private_key
        if Path(secret).is_file():
            raw = Path(secret).read_bytes()
            vapid = Vapid02.from_pem(raw) if raw.startswith(b"-----BEGIN") else Vapid02.from_der(raw)
        else:
            vapid = Vapid02.from_string(secret)
        public = vapid.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        encoded = urlsafe_b64encode(public).decode().rstrip("=")
        if not hmac.compare_digest(settings.vapid_public_key, encoded):
            raise ValueError
        subject = settings.vapid_subject
        if not subject.startswith("mailto:") or not valid_email(subject.removeprefix("mailto:")):
            raise ValueError
        return vapid
    except (OSError, ValueError, TypeError, VapidException):
        getLogger(__name__).warning("Web Push отключён: проверьте пару VAPID и контакт mailto.")
        return None


def _not_connected(exc: BaseException) -> bool:
    """Повторяем только соединения, которые urllib3 точно не смог открыть."""
    stack, visited = [exc], set()
    while stack:
        current = stack.pop()
        if id(current) in visited:
            continue
        visited.add(id(current))
        if isinstance(current, (NewConnectionError, ConnectionRefusedError, socket.gaierror)):
            return True
        stack.extend(part for part in (current.__cause__, current.__context__, getattr(current, "reason", None),
                                       *current.args) if isinstance(part, BaseException))
    return False


class Channels:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.site = _site(settings)
        self.vapid = _load_vapid(settings)
        self.push_enabled = self.vapid is not None
        self.email_enabled = bool(
            self.site and settings.smtp_host and valid_email(settings.smtp_user)
            and settings.smtp_password
            and (settings.app_env == "prod" or valid_email(settings.notification_test_email))
        )

    def send(self, dispatch: Dispatch) -> Outcome:
        if dispatch.device and self.push_enabled:
            return self._push(dispatch)
        if dispatch.email and self.email_enabled:
            return self._email(dispatch)
        return "failed"

    def send_verification(self, request: VerificationMail) -> Outcome:
        if not self.email_enabled:
            return "failed"
        return self._email(Dispatch(
            key=request.id, title="Код подтверждения почты в «Пульсе»",
            body=f"Код: {request.code}\nДействует 15 минут. Если вы не запрашивали код, проигнорируйте письмо.",
            path="", ttl=900, email=request.address,
        ))

    def _push(self, task: Dispatch) -> Outcome:
        device = task.device
        if not valid_push_endpoint(device.endpoint):
            return "failed"
        data = json.dumps({
            "title": task.title, "body": task.body, "url": task.path, "tag": task.key,
        }, ensure_ascii=False)
        try:
            with _NoRedirects() as session:
                session.trust_env = False
                response = webpush(
                    subscription_info=device.model_dump(exclude={"id"}),
                    data=data,
                    vapid_private_key=self.vapid,
                    vapid_claims={"sub": self.settings.vapid_subject},
                    ttl=task.ttl,
                    headers={"Urgency": "normal"},
                    requests_session=session,
                    timeout=7,
                )
            return "sent" if 200 <= response.status_code < 300 else "failed"
        except WebPushException as exc:
            status = exc.response.status_code if exc.response is not None else 0
            if status in (404, 410):
                return "dead"
            if status in (408, 429) or 500 <= status < 600:
                return "retry"
            return "failed"
        except requests.ConnectTimeout:
            return "retry"
        except requests.ConnectionError as exc:
            return "retry" if _not_connected(exc) else "uncertain"
        except requests.RequestException:
            return "uncertain"
        except (ValueError, TypeError, VapidException):
            return "failed"

    def _email(self, task: Dispatch) -> Outcome:
        cfg = self.settings
        recipient = task.email if cfg.app_env == "prod" else cfg.notification_test_email
        if not valid_email(recipient):
            return "failed"
        message = EmailMessage()
        message["Subject"] = task.title
        message["From"] = cfg.smtp_user
        message["To"] = recipient
        message["Date"] = formatdate(usegmt=True)
        message["Message-ID"] = f"<{task.key}@{cfg.smtp_user.rsplit('@', 1)[1]}>"
        url = f"\n\nОткрыть «Пульс»:\n{self.site}{task.path}" if task.path else ""
        message.set_content(task.body + url + "\n")
        submitting = False
        smtp = None
        try:
            smtp = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=7, context=ssl.create_default_context())
            smtp.login(cfg.smtp_user, cfg.smtp_password)
            submitting = True
            smtp.send_message(message, from_addr=cfg.smtp_user, to_addrs=[recipient])
            return "sent"
        except smtplib.SMTPRecipientsRefused as exc:
            return "retry" if any(400 <= code < 500 for code, _ in exc.recipients.values()) else "failed"
        except smtplib.SMTPResponseException as exc:
            return "retry" if 400 <= exc.smtp_code < 500 else "failed"
        except (OSError, smtplib.SMTPServerDisconnected):
            return "uncertain" if submitting else "retry"
        except smtplib.SMTPException:
            return "failed"
        finally:
            if smtp is not None:
                smtp.close()
