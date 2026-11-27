"""Сжатие настраивается в main; здесь политика хранения HTTP-ответов."""
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders, QueryParams
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import BASE_DIR

STATIC_DIR = BASE_DIR / "static"


@lru_cache(maxsize=32)
def _asset_hash(path: Path, _mtime_ns: int, _size: int) -> str:
    return sha256(path.read_bytes()).hexdigest()[:12]


def static_version(path: str) -> str:
    asset = STATIC_DIR / path
    info = asset.stat()
    return _asset_hash(asset, info.st_mtime_ns, info.st_size)


class VersionedStaticFiles(StaticFiles):
    def file_response(self, full_path, stat_result, scope, status_code=200):
        response = super().file_response(full_path, stat_result, scope, status_code)
        asset = Path(full_path)
        versions = QueryParams(scope["query_string"]).getlist("v")
        versioned = (
            asset.name.casefold() != "sw.js" and len(versions) == 1
            and versions[0] == _asset_hash(asset, stat_result.st_mtime_ns, stat_result.st_size)
        )
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if versioned else "no-cache"
        # GZip добавляет Vary к телу 200; при 304 тело пустое, но правило то же.
        if response.status_code == 304:
            response.headers.add_vary_header("Accept-Encoding")
        # Один слабый ETag годится для gzip и для исходного представления.
        response.headers["ETag"] = "W/" + response.headers["ETag"]
        return response


class PrivateResponses:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def set_cache_policy(message: Message) -> None:
            if message["type"] == "http.response.start":
                # У статики и Service Worker уже есть своя явная политика.
                headers = MutableHeaders(scope=message)
                if "set-cookie" in headers:
                    headers["Cache-Control"] = "no-store"
                else:
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, set_cache_policy)
