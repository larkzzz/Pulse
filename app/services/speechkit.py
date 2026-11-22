"""Озвучка короткого текста по запросу пациента; кэш не пишется на диск."""
from collections import OrderedDict
from threading import BoundedSemaphore, Lock

import httpx
from sqlalchemy import case, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import SpeechQuota
from app.notification_contract import utc_now

_URL = "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize"
_MAX_BYTES = 256 * 1024
_CACHE_SIZE = 64
_PER_HOUR = 20
_cache = OrderedDict()
_active = set()
_lock = Lock()
_network = BoundedSemaphore(4)


class SpeechUnavailable(Exception):
    pass


class SpeechBusy(SpeechUnavailable):
    pass


def available(config: Settings) -> bool:
    return bool(config.yandex_folder_id and config.speechkit_api_key)


def take_quota(db: Session, user_id: int) -> bool:
    hour = utc_now().replace(minute=0, second=0, microsecond=0)
    insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(SpeechQuota).values(user_id=user_id, hour=hour, attempts=1)
    return db.scalar(statement.on_conflict_do_update(
        index_elements=[SpeechQuota.user_id],
        set_={"hour": hour, "attempts": case((SpeechQuota.hour == hour, SpeechQuota.attempts + 1), else_=1)},
        where=or_(SpeechQuota.hour < hour, (SpeechQuota.hour == hour) & (SpeechQuota.attempts < _PER_HOUR)),
    ).returning(SpeechQuota.user_id)) is not None


def audio(config: Settings, text: str, reserve) -> bytes:
    if not available(config):
        raise SpeechUnavailable
    key = (config.yandex_folder_id, config.speechkit_api_key, "alena", text)
    with _lock:
        if key in _cache:
            _cache.move_to_end(key)
            return _cache[key]
        if key in _active or not _network.acquire(blocking=False):
            raise SpeechBusy
        _active.add(key)
    try:
        if not reserve():
            raise SpeechBusy
        data = _synthesize(*key)
        with _lock:
            _cache[key] = data
            if len(_cache) > _CACHE_SIZE:
                _cache.popitem(last=False)
        return data
    finally:
        with _lock:
            _active.remove(key)
            _network.release()


def _synthesize(folder: str, key: str, voice: str, text: str) -> bytes:
    try:
        with httpx.stream(
            "POST", _URL, headers={"Authorization": f"Api-Key {key}"},
            data={"folderId": folder, "text": text, "lang": "ru-RU", "voice": voice, "format": "mp3"},
            timeout=httpx.Timeout(8, connect=3),
        ) as response:
            response.raise_for_status()
            parts = bytearray()
            for chunk in response.iter_bytes():
                parts.extend(chunk)
                if len(parts) > _MAX_BYTES:
                    raise SpeechUnavailable
            if not parts:
                raise SpeechUnavailable
            return bytes(parts)
    except httpx.HTTPError:
        raise SpeechUnavailable from None
