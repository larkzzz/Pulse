"""Короткие запросы к внутреннему API для настроек пользователя."""
import httpx

from app.config import Settings
from app.notification_contract import VerificationMail


def _client(config: Settings) -> httpx.Client:
    return httpx.Client(
        base_url=config.notification_service_url, trust_env=False, timeout=httpx.Timeout(3),
        headers={"Authorization": f"Bearer {config.notification_service_token}"},
    )


def push_ready(config: Settings) -> bool:
    if not config.notifications_enabled or not config.vapid_public_key:
        return False
    try:
        with _client(config) as client:
            response = client.get("/internal/capabilities")
            return response.status_code == 200 and response.json().get("push_key") == config.vapid_public_key
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def send_verification(config: Settings, message: VerificationMail) -> bool:
    if not config.notifications_enabled:
        return False
    try:
        with _client(config) as client:
            return client.post("/internal/verify-email", json=message.model_dump(), timeout=18).status_code == 204
    except httpx.HTTPError:
        return False
