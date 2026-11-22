"""Периодическая синхронная работа вне цикла HTTP-запросов."""
import asyncio
from contextlib import asynccontextmanager
from logging import getLogger


@asynccontextmanager
async def periodic(action, interval: float, name: str):
    stopped = asyncio.Event()

    async def run():
        while not stopped.is_set():
            try:
                await asyncio.to_thread(action, stopped.is_set)
            except Exception as exc:
                # В исключениях провайдера или базы могут быть адреса, ключи и тексты.
                getLogger(__name__).warning("%s: %s", name, type(exc).__name__)
            try:
                await asyncio.wait_for(stopped.wait(), timeout=interval)
            except TimeoutError:
                pass

    worker = asyncio.create_task(run())
    try:
        yield
    finally:
        stopped.set()
        await worker
