"""Блокировка экземпляра планировщика на PostgreSQL: session advisory lock на отдельном соединении."""
import asyncio
import logging
import os

import pytest
from sqlalchemy import text

from app import collector, heartbeat, instance_lock, tg_bot
from app.config import Settings
from app.db import Base, create_engine_and_factory

pytestmark = pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL fixture only")


async def _wait_for(cond, timeout=20.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


async def _terminate_holder(observer) -> None:
    """Рестарт базы для держателя: его сессию закрыл сервер."""
    async with observer() as session:
        pids = (await session.execute(text(
            # pg_locks показывает и соседние базы: у каждого процесса pytest -n своя
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND granted "
            "AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"))).scalars().all()
        assert len(pids) == 1, pids
        await session.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pids[0]})
        await session.commit()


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
        assert await first.held()  # первый держит, тик идет
        await _terminate_holder(observer)  # процесс первого убит: блокировка ушла с сессией
        assert await asyncio.wait_for(waiting, 10)
        assert not await first.held()  # первый заметил потерю перед стадией
        asyncio.get_running_loop().call_later(0.5, stop_first.set)
        assert not await asyncio.wait_for(first.acquire(stop_first), 10)  # и ждет, не отнимая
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


async def test_pg_lost_lock_stops_the_bot_pulse_and_the_rest_of_the_tick(monkeypatch, caplog):
    # Блокировку первого забрал второй (рестарт базы для первого): первый доделывает только идущую
    # стадию, без остальных стадий тика, его бот (getUpdates тем же токеном - 409 у Telegram) и пульс
    # (старый tick= - ложное "тик завис") останавливаются, а сам он ждет блокировку снова
    url = os.environ["KERVAX_TEST_PG"]
    (e1, f1), (e2, f2), (e3, obs) = [create_engine_and_factory(url) for _ in range(3)]
    async with e3.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    monkeypatch.setattr(instance_lock, "RETRY_S", 0.05)
    names = {id(f1): "first", id(f2): "second"}
    ticks, backups = [], []
    bot, pulse = {"first": 0, "second": 0}, {"first": 0, "second": 0}
    slow = {"on": False, "done": False}
    in_slow = asyncio.Event()

    async def stage(factory):
        name = names[id(factory)]
        ticks.append(name)
        if name == "first" and slow["on"]:
            slow["on"] = False
            in_slow.set()
            await asyncio.sleep(1.5)  # идущая стадия, пока блокировку забирают
            slow["done"] = True

    async def backup(factory, _settings):
        backups.append(names[id(factory)])

    async def idle(*_args, **_kwargs):
        return 0

    async def fast(*_args, **_kwargs):
        return 0.05

    def looper(counter):
        async def run(factory, _settings):
            while True:
                counter[names[id(factory)]] += 1
                await asyncio.sleep(0.02)
        return run

    monkeypatch.setattr(collector, "rebind_local_probes", stage)
    for name in ("run_due_checks", "run_location_probes", "evaluate_servers", "_deliver_pending"):
        monkeypatch.setattr(collector, name, idle)
    monkeypatch.setattr(collector, "_maybe_auto_backup", backup)
    monkeypatch.setattr(collector, "_next_tick_in", fast)
    monkeypatch.setattr(tg_bot, "poll_loop", looper(bot))
    monkeypatch.setattr(heartbeat, "heartbeat_loop", looper(pulse))
    caplog.set_level(logging.INFO, logger="kervax.scheduler")
    s1, s2 = asyncio.Event(), asyncio.Event()
    one = asyncio.create_task(collector.collector_loop(f1, Settings(scheduler_tick=30), s1))
    two = None
    try:
        await _wait_for(lambda: "first" in backups)
        two = asyncio.create_task(collector.collector_loop(f2, Settings(scheduler_tick=30), s2))
        await asyncio.sleep(0.5)
        assert "second" not in ticks and bot["second"] == pulse["second"] == 0
        slow["on"] = True
        await asyncio.wait_for(in_slow.wait(), 20)
        first_backups = backups.count("first")
        await _terminate_holder(obs)
        await _wait_for(lambda: "second" in backups)
        await _wait_for(lambda: slow["done"])
        await asyncio.sleep(0.5)  # первый доделал стадию и ждет блокировку
        n_first, b1, p1, b2, p2 = ticks.count("first"), bot["first"], pulse["first"], bot["second"], pulse["second"]
        await asyncio.sleep(1.0)
        assert "оборвалось" in caplog.text
        assert backups.count("first") == first_backups  # остаток тика после потери не шел
        assert ticks.count("first") == n_first  # новых тиков нет
        assert (bot["first"], pulse["first"]) == (b1, p1)  # бот и пульс первого остановлены
        assert bot["second"] > b2 and pulse["second"] > p2
        s2.set()
        await asyncio.wait_for(two, 20)
        await _wait_for(lambda: ticks.count("first") > n_first)  # второй вышел - первый снова работает
        assert bot["first"] > b1
    finally:
        s1.set()
        s2.set()
        await asyncio.gather(*(task for task in (one, two) if task is not None), return_exceptions=True)
        for engine in (e1, e2, e3):
            await engine.dispose()


async def test_pg_session_settings_follow_the_server_version(monkeypatch, caplog):
    # idle_session_timeout есть только с PostgreSQL 14: на 13 блокировка берется без него, а не ждется вечно.
    # Ошибка настройки сессии - ошибка в лог, блокировка все равно берется
    from sqlalchemy.ext.asyncio import AsyncConnection

    _engine, factory = create_engine_and_factory(os.environ["KERVAX_TEST_PG"])
    real_scalar = AsyncConnection.scalar

    async def pretend_13(self, statement, *args, **kwargs):
        if str(statement).strip() == "SHOW server_version_num":
            return "130020"
        return await real_scalar(self, statement, *args, **kwargs)

    sent = []
    real_execute = AsyncConnection.execute

    async def record(self, statement, *args, **kwargs):
        sent.append(str(statement))
        if "tcp_keepalives_count" in str(statement):
            await real_execute(self, text("SET no_such_setting_here = 1"))
        return await real_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncConnection, "scalar", pretend_13)
    monkeypatch.setattr(AsyncConnection, "execute", record)
    caplog.set_level(logging.INFO, logger="kervax.scheduler")
    lock = instance_lock.InstanceLock(factory)
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(5, stop.set)
    try:
        assert await lock.acquire(stop)
        assert not any("idle_session_timeout" in stmt for stmt in sent)
        assert "tcp_keepalives_count" in caplog.text and "ERROR" in caplog.text
    finally:
        await lock.release()
        await _engine.dispose()


async def test_pg13_scheduler_takes_the_lock(caplog):
    # настоящий PostgreSQL 13 (KERVAX_TEST_PG13): без idle_session_timeout, без ошибок настройки
    url = os.getenv("KERVAX_TEST_PG13")
    if not url:
        pytest.skip("no PostgreSQL 13")
    engine, factory = create_engine_and_factory(url)
    caplog.set_level(logging.INFO, logger="kervax.scheduler")
    lock = instance_lock.InstanceLock(factory)
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(5, stop.set)
    try:
        assert await lock.acquire(stop)
        assert "ERROR" not in caplog.text
    finally:
        await lock.release()
        await engine.dispose()
