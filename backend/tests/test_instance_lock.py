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


def _no_locks(monkeypatch, err):
    """Файловая система без блокировок: flock (на Windows - блокировка байта) отвечает err."""
    def fail(*_args):
        raise OSError(err, os.strerror(err))
    if instance_lock.fcntl is not None:
        monkeypatch.setattr(instance_lock.fcntl, "flock", fail)
    else:
        monkeypatch.setattr(instance_lock.msvcrt, "locking", fail)


async def test_filesystem_without_locks_does_not_stop_the_only_scheduler(tmp_path, monkeypatch, caplog):
    # ENOLCK/EOPNOTSUPP (CIFS, FUSE) - не "держит другой экземпляр": ошибка в лог и работа без блокировки, как
    # до нее, а не вечное ожидание с ложным текстом
    import errno

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'x.db').as_posix()}")
    _no_locks(monkeypatch, errno.ENOLCK)
    caplog.set_level(logging.INFO, logger="kervax.scheduler")
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(2, stop.set)
    lock = instance_lock.InstanceLock(factory)
    try:
        assert await lock.acquire(stop)
        assert "недоступна" in caplog.text and "держит другой" not in caplog.text
        assert await lock.held()  # без блокировки, но работаем
    finally:
        await lock.release()
        await engine.dispose()


async def test_lock_file_that_cannot_be_created_does_not_stop_the_scheduler(tmp_path, monkeypatch, caplog):
    # файл блокировки чужой или каталог только на чтение: тоже работа без блокировки с ошибкой в логе
    import errno

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'y.db').as_posix()}")
    real_open = instance_lock.os.open

    def denied(path, *args, **kwargs):
        if str(path).endswith(".scheduler.lock"):
            raise PermissionError(errno.EACCES, "Permission denied", path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(instance_lock.os, "open", denied)
    caplog.set_level(logging.INFO, logger="kervax.scheduler")
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(2, stop.set)
    lock = instance_lock.InstanceLock(factory)
    try:
        assert await lock.acquire(stop)
        assert "PermissionError" in caplog.text
    finally:
        await lock.release()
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


async def test_lock_is_taken_again_once_the_filesystem_allows_it(tmp_path, monkeypatch, caplog):
    # сбой блокировки бывает временным (EMFILE, ENOLCK): без нее планировщик пробует ее снова перед стадиями и
    # возвращает защиту от второго экземпляра. ERROR в лог - при переходе, а не на каждой попытке
    import errno

    url = f"sqlite+aiosqlite:///{(tmp_path / 'again.db').as_posix()}"
    (e1, f1), (e2, f2) = create_engine_and_factory(url), create_engine_and_factory(url)
    broken = {"on": True}
    real = instance_lock.fcntl.flock if instance_lock.fcntl is not None else instance_lock.msvcrt.locking

    def flaky(*args):
        if broken["on"]:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real(*args)

    if instance_lock.fcntl is not None:
        monkeypatch.setattr(instance_lock.fcntl, "flock", flaky)
    else:
        monkeypatch.setattr(instance_lock.msvcrt, "locking", flaky)
    monkeypatch.setattr(instance_lock, "RETRY_S", 0.05)
    caplog.set_level(logging.INFO, logger="kervax.scheduler")
    first, second = instance_lock.InstanceLock(f1), instance_lock.InstanceLock(f2)
    try:
        assert await first.acquire()  # без блокировки
        for _ in range(5):
            assert await first.held()  # попытки перед стадиями
        assert [r.levelname for r in caplog.records] == ["ERROR"]  # один раз, при переходе
        broken["on"] = False
        assert await first.held()  # блокировка снова взята
        assert "снова взята" in caplog.text and len(caplog.records) == 2
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.3, stop.set)
        assert not await second.acquire(stop)  # второй снова ждет
    finally:
        await first.release()
        await second.release()
        await e1.dispose()
        await e2.dispose()


async def test_instance_that_ran_without_the_lock_stops_when_another_one_took_it(tmp_path, monkeypatch):
    # первый шел без блокировки, за это время ее взял второй: первый при следующей проверке останавливается
    import errno

    url = f"sqlite+aiosqlite:///{(tmp_path / 'took.db').as_posix()}"
    (e1, f1), (e2, f2) = create_engine_and_factory(url), create_engine_and_factory(url)
    first, second = instance_lock.InstanceLock(f1), instance_lock.InstanceLock(f2)
    try:
        with monkeypatch.context() as patch:
            _no_locks(patch, errno.ENOLCK)
            assert await first.acquire()
        assert await second.acquire()
        assert not await first.held()
    finally:
        await first.release()
        await second.release()
        await e1.dispose()
        await e2.dispose()
