"""Один планировщик на базу. Второй экземпляр (второй контейнер scheduler, веб с KERVAX_RUN_SCHEDULER=1
рядом с отдельным планировщиком, старый контейнер, еще не вышедший при выкладке) ждет, а не дублирует
рассылки, бота и автобэкап: advisory lock был только у серверных и сайтовых алертов.

PostgreSQL: session advisory lock на отдельном соединении вне пула в autocommit - оно простаивает без
открытой транзакции и снимка (не idle in transaction). Процесс упал или контейнер убит - сессия
закрывается, блокировка уходит вместе с ней; хост пропал без закрытия TCP - сервер замечает это по
keepalive сессии (_PG_SESSION) за пару минут, а не за два часа по умолчанию ядра.
SQLite: flock на файле рядом с базой, его снимает ОС при смерти процесса. Файловая система без
блокировок или каталог без права записи - работаем без нее, как до нее: SQLite - один контейнер, и
остановить единственный планировщик хуже, чем не защититься от второго. Без нее блокировка пробуется
снова при каждой проверке (acquire, held перед стадией): сбой мог быть временным (EMFILE, ENOLCK).
"""
from __future__ import annotations

import asyncio
import errno
import logging
import os

from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

try:
    import fcntl
except ImportError:  # Windows (разработка): блокировка байта файла
    fcntl = None  # type: ignore[assignment]
    import msvcrt

log = logging.getLogger("kervax.scheduler")

LOCK_NAME = "kervax/scheduler"
# как часто ждущий экземпляр пробует снова и как часто напоминает в логе, что ждет
RETRY_S = 10.0
REMIND_S = 600.0
# Сессия с блокировкой: сервер сам проверяет, жив ли клиент (простаивает 60 с - проба раз в 10 с, три
# без ответа - сессия закрыта, блокировка свободна). idle_session_timeout базы закрыл бы ее зря, а
# появился он только в PostgreSQL 14: (настройка, с какой версии сервера)
_PG_SESSION = (("SET tcp_keepalives_idle = 60", 0), ("SET tcp_keepalives_interval = 10", 0),
               ("SET tcp_keepalives_count = 3", 0), ("SET idle_session_timeout = 0", 140000))
# flock занят другим (EWOULDBLOCK = EAGAIN), на Windows - блокировка байта (EACCES, EDEADLK)
_BUSY = {errno.EAGAIN, errno.EWOULDBLOCK} | ({errno.EACCES, errno.EDEADLK} if fcntl is None else set())


class InstanceLock:
    def __init__(self, session_factory: async_sessionmaker) -> None:
        bind = session_factory.kw.get("bind")
        self._url = bind.url if isinstance(bind, AsyncEngine) else None
        self._kind = self._url.get_backend_name() if self._url is not None else ""
        self._engine: AsyncEngine | None = None
        self._conn: AsyncConnection | None = None
        self._fd: int | None = None
        self._without = False  # SQLite: блокировку взять нечем, работаем без нее и пробуем снова

    @property
    def needed(self) -> bool:
        if self._kind == "sqlite":
            return bool(self._url.database) and self._url.database != ":memory:"
        return self._kind == "postgresql"

    async def _setup(self, conn: AsyncConnection) -> None:
        """Настройки сессии - не условие блокировки: не применилась - в лог, блокировка все равно берется."""
        version = int(await conn.scalar(text("SHOW server_version_num")) or 0)
        for stmt, since in _PG_SESSION:
            if version < since:
                continue
            try:
                await conn.execute(text(stmt))
            except DBAPIError as exc:
                log.error("блокировка экземпляра планировщика: настройка сессии «%s» не применилась (%s)",
                          stmt, type(exc.orig).__name__ if exc.orig is not None else type(exc).__name__)

    async def _try(self) -> bool:
        if self._kind == "postgresql":
            if self._conn is None:
                if self._engine is None:
                    self._engine = create_async_engine(self._url, poolclass=NullPool,
                                                       connect_args={"command_timeout": 30})
                conn = await self._engine.connect()
                try:
                    conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                    await self._setup(conn)
                except BaseException:
                    await conn.close()
                    raise
                self._conn = conn
            return bool(await self._conn.scalar(select(func.pg_try_advisory_lock(func.hashtextextended(LOCK_NAME, 0)))))
        path = f"{self._url.database}.scheduler.lock"
        try:
            if self._fd is None:
                self._fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if fcntl is not None:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    os.lseek(self._fd, 0, os.SEEK_SET)
                    msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno in _BUSY:
                    return False
                raise
        except OSError as exc:
            # не "занято", а нечем: только второй экземпляр без защиты, а не стоящий единственный. В лог - при
            # переходе, а не на каждой попытке (они идут перед каждой стадией)
            if not self._without:
                log.error("блокировка экземпляра планировщика недоступна (%s: %s, файл %s): работаю без нее, второй "
                          "экземпляр с этой базой не будет остановлен; пробую снова", type(exc).__name__,
                          exc.strerror or exc, path)
            await self._drop()
            self._without = True
            return True
        if self._without:
            log.error("блокировка экземпляра планировщика снова взята (файл %s): второй экземпляр снова будет ждать",
                      path)
            self._without = False
        return True

    async def _drop(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                await conn.close()
            except Exception:  # noqa: BLE001 - соединение уже мертвое
                log.debug("соединение блокировки планировщика не закрылось", exc_info=True)
        if self._fd is not None:
            fd, self._fd = self._fd, None
            os.close(fd)  # и flock, и блокировка байта уходят с последним дескриптором

    async def acquire(self, stop: asyncio.Event | None = None) -> bool:
        """Ждать блокировку. True - получена (или не нужна), False - пришла остановка, пока ждали."""
        if not self.needed:
            return True
        loop = asyncio.get_running_loop()
        started = told = None
        while True:
            failed = None
            try:
                if await self._try():
                    if started is not None:
                        log.info("блокировка экземпляра планировщика получена после %.0f с ожидания, работаю",
                                 loop.time() - started)
                    return True
            except Exception as exc:  # noqa: BLE001 - база недоступна или отвечает ошибкой: пробуем снова
                await self._drop()
                failed = f"{type(exc).__name__}: {exc}"[:300]
            now = loop.time()
            if started is None:
                started = now
            if told is None or now - told >= REMIND_S:
                if failed is not None:
                    log.error("планировщик не может взять блокировку экземпляра (%s): мониторы и алерты стоят; "
                              "повтор каждые %.0f с, %.0f с без работы", failed, RETRY_S, now - started)
                else:
                    log.warning("планировщик ждет блокировку экземпляра (ее держит другой экземпляр планировщика с "
                                "этой же базой): мониторы, алерты и рассылки работают в одном экземпляре; повтор "
                                "каждые %.0f с, ждем %.0f с", RETRY_S, now - started)
                told = now
            if stop is None:
                await asyncio.sleep(RETRY_S)
                continue
            try:
                await asyncio.wait_for(stop.wait(), RETRY_S)
            except asyncio.TimeoutError:
                continue
            log.info("планировщик остановлен по сигналу, не дождавшись блокировки экземпляра")
            return False

    async def held(self) -> bool:
        """Блокировка все еще наша. Соединение с ней оборвалось (рестарт базы, сессию закрыли) - она ушла
        вместе с сессией, ее мог взять другой экземпляр: False, соединение закрыто, ждать снова - acquire."""
        if not self.needed:
            return True
        if self._kind != "postgresql":
            # SQLite: flock держится, пока открыт дескриптор. Работали без блокировки - пробуем взять ее снова;
            # занята - ее взял другой экземпляр, пока мы шли без нее: останавливаемся, как при потере
            return not self._without or await self._try()
        try:
            if self._conn is not None:
                await self._conn.scalar(text("SELECT 1"))
                return True
        except Exception as exc:  # noqa: BLE001
            log.error("соединение с блокировкой экземпляра планировщика оборвалось (%s): останавливаю работу и "
                      "жду блокировку снова", type(exc).__name__)
        await self._drop()
        return False

    async def release(self) -> None:
        try:
            if self._conn is not None:
                await self._conn.scalar(select(func.pg_advisory_unlock(func.hashtextextended(LOCK_NAME, 0))))
        except Exception:  # noqa: BLE001 - закрытие сессии снимет ее и так
            log.debug("блокировка экземпляра планировщика не снята явно", exc_info=True)
        await self._drop()
        if self._engine is not None:
            engine, self._engine = self._engine, None
            await engine.dispose()
