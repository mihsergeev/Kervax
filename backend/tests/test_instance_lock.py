"""Один планировщик на базу (app/instance_lock.py): второй экземпляр ждет, а не шлет то же самое вторым."""
import asyncio
import logging
import os

from app import collector, instance_lock
from app.config import Settings
from app.db import Base, create_engine_and_factory


async def _idle(*_args, **_kwargs):
    return 0


async def _wait_for(cond, timeout=10.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


async def test_second_scheduler_waits_until_the_first_one_stops(tmp_path, monkeypatch, caplog):
    url = f"sqlite+aiosqlite:///{(tmp_path / 'one.db').as_posix()}"
    first_engine, first = create_engine_and_factory(url)
    second_engine, second = create_engine_and_factory(url)
    async with first_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(instance_lock, "RETRY_S", 0.05)
    ticks = []

    async def stage(factory):
        ticks.append("first" if factory is first else "second")

    monkeypatch.setattr(collector, "rebind_local_probes", stage)
    for name in ("run_due_checks", "evaluate_servers", "_maybe_auto_backup", "_deliver_pending"):
        monkeypatch.setattr(collector, name, _idle)
    stop_first, stop_second = asyncio.Event(), asyncio.Event()
    caplog.set_level(logging.INFO, logger="kervax.scheduler")
    one = asyncio.create_task(collector.collector_loop(first, Settings(scheduler_tick=30), stop_first))
    two = None
    try:
        await _wait_for(lambda: ticks)
        two = asyncio.create_task(collector.collector_loop(second, Settings(scheduler_tick=30), stop_second))
        await _wait_for(lambda: "ждет блокировку экземпляра" in caplog.text)
        await asyncio.sleep(0.3)
        assert ticks == ["first"]  # второй ничего не запускал, пока работает первый
        stop_first.set()
        await asyncio.wait_for(one, 10)
        await _wait_for(lambda: "second" in ticks)  # первый вышел - второй взял блокировку и работает
        assert ticks == ["first", "second"]
        assert "получена после" in caplog.text
    finally:
        stop_first.set()
        stop_second.set()
        await asyncio.gather(*(task for task in (one, two) if task is not None), return_exceptions=True)
        await first_engine.dispose()
        await second_engine.dispose()


async def test_lock_of_a_dead_process_does_not_stick(tmp_path):
    # процесс убит без release: дескриптор закрыла ОС - блокировка свободна для следующего
    url = f"sqlite+aiosqlite:///{(tmp_path / 'crash.db').as_posix()}"
    engines = [create_engine_and_factory(url) for _ in range(3)]
    try:
        old, waiting, new = (instance_lock.InstanceLock(factory) for _engine, factory in engines)
        assert await old.acquire()
        stop = asyncio.Event()
        stop.set()
        assert not await waiting.acquire(stop)  # занята: остановка, пока ждали
        os.close(old._fd)  # noqa: SLF001 - смерть процесса
        old._fd = None  # noqa: SLF001
        assert await new.acquire()
        await new.release()
        await waiting.release()
    finally:
        for engine, _factory in engines:
            await engine.dispose()


async def test_memory_database_needs_no_lock():
    engine, factory = create_engine_and_factory("sqlite+aiosqlite:///:memory:")
    try:
        assert not instance_lock.InstanceLock(factory).needed
    finally:
        await engine.dispose()


async def test_stop_while_waiting_releases_the_lock_resources(tmp_path, monkeypatch):
    # остановка, пока ждали блокировку: release все равно вызывается (соединение NullPool, дескриптор файла)
    url = f"sqlite+aiosqlite:///{(tmp_path / 'stop.db').as_posix()}"
    (holder_engine, holder_factory), (engine, factory) = create_engine_and_factory(url), create_engine_and_factory(url)
    monkeypatch.setattr(instance_lock, "RETRY_S", 0.05)
    released = []
    real_release = instance_lock.InstanceLock.release

    async def release(self):
        released.append(self._fd is not None)  # noqa: SLF001
        await real_release(self)

    monkeypatch.setattr(instance_lock.InstanceLock, "release", release)
    holder = instance_lock.InstanceLock(holder_factory)
    try:
        assert await holder.acquire()
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)
        await asyncio.wait_for(collector.collector_loop(factory, Settings(scheduler_tick=30), stop), 10)
        assert released == [True]  # дескриптор ждавшего закрыт в release
    finally:
        await holder.release()
        await holder_engine.dispose()
        await engine.dispose()
