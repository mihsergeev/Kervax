"""Блокировка экземпляра планировщика на PostgreSQL: session advisory lock на отдельном соединении."""
import asyncio
import os

import pytest
from sqlalchemy import text

from app import instance_lock
from app.db import create_engine_and_factory

pytestmark = pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL fixture only")


async def test_pg_second_scheduler_waits_and_takes_over_after_a_crash(monkeypatch):
    monkeypatch.setattr(instance_lock, "RETRY_S", 0.05)
    url = os.environ["KERVAX_TEST_PG"]
    engines = [create_engine_and_factory(url) for _ in range(3)]
    (_e1, first_factory), (_e2, second_factory), (_e3, observer) = engines
    first, second = instance_lock.InstanceLock(first_factory), instance_lock.InstanceLock(second_factory)
    stop_second, stop_first = asyncio.Event(), asyncio.Event()
    waiting = None
    try:
        assert await first.acquire()
        pid = await first._conn.scalar(text("SELECT pg_backend_pid()"))  # noqa: SLF001
        async with observer() as session:
            # держит блокировку без открытой транзакции: idle, а не idle in transaction
            state = await session.scalar(text("SELECT state FROM pg_stat_activity WHERE pid = :pid"), {"pid": pid})
            assert state == "idle"
        waiting = asyncio.create_task(second.acquire(stop_second))
        await asyncio.sleep(0.5)
        assert not waiting.done()  # второй ждет
        assert await first.keep(stop_first)  # первый держит, тик идет
        async with observer() as session:
            # процесс первого убит: сессия закрыта сервером, блокировка ушла с ней
            await session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            await session.commit()
        assert await asyncio.wait_for(waiting, 10)
        # первый заметил потерю перед тиком и ждет снова, блокировку не отнимает
        asyncio.get_running_loop().call_later(0.5, stop_first.set)
        assert not await asyncio.wait_for(first.keep(stop_first), 10)
        await second.release()
        async with observer() as session:
            assert await session.scalar(text(
                "SELECT pg_try_advisory_xact_lock(hashtextextended('kervax/scheduler', 0))"))
            await session.rollback()
    finally:
        stop_second.set()
        if waiting is not None:
            await asyncio.gather(waiting, return_exceptions=True)
        await first.release()
        await second.release()
        for engine, _factory in engines:
            await engine.dispose()
