"""Один планировщик на базу. Второй экземпляр (второй контейнер scheduler, веб с KERVAX_RUN_SCHEDULER=1
рядом с отдельным планировщиком, старый контейнер, еще не вышедший при выкладке) ждет, а не дублирует
рассылки, бота и автобэкап: advisory lock был только у серверных и сайтовых алертов.

PostgreSQL: session advisory lock на отдельном соединении вне пула в autocommit - оно простаивает без
открытой транзакции и снимка (не idle in transaction). Процесс упал или контейнер убит - сессия
закрывается, блокировка уходит вместе с ней; хост пропал без закрытия TCP - сервер замечает это по
keepalive сессии (_PG_SESSION) за пару минут, а не за два часа по умолчанию ядра.
SQLite: flock на файле рядом с базой, его снимает ОС при смерти процесса.
"""
from __future__ import annotations

import asyncio
import logging
import os

from sqlalchemy import func, select, text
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
# без ответа - сессия закрыта, блокировка свободна). idle_session_timeout базы закрыл бы ее зря
_PG_SESSION = ("SET tcp_keepalives_idle = 60", "SET tcp_keepalives_interval = 10", "SET tcp_keepalives_count = 3",
               "SET idle_session_timeout = 0")


class InstanceLock:
    def __init__(self, session_factory: async_sessionmaker) -> None:
        bind = session_factory.kw.get("bind")
        self._url = bind.url if isinstance(bind, AsyncEngine) else None
        self._kind = self._url.get_backend_name() if self._url is not None else ""
        self._engine: AsyncEngine | None = None
        self._conn: AsyncConnection | None = None
        self._fd: int | None = None

    @property
    def needed(self) -> bool:
        if self._kind == "sqlite":
            return bool(self._url.database) and self._url.database != ":memory:"
        return self._kind == "postgresql"

    async def _try(self) -> bool:
        if self._kind == "postgresql":
            if self._conn is None:
                if self._engine is None:
                    self._engine = create_async_engine(self._url, poolclass=NullPool,
                                                       connect_args={"command_timeout": 30})
                conn = await self._engine.connect()
                try:
                    conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
                    for stmt in _PG_SESSION:
                        await conn.execute(text(stmt))
                except BaseException:
                    await conn.close()
                    raise
                self._conn = conn
            return bool(await self._conn.scalar(select(func.pg_try_advisory_lock(func.hashtextextended(LOCK_NAME, 0)))))
        if self._fd is None:
            self._fd = os.open(f"{self._url.database}.scheduler.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if fcntl is not None:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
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
            try:
                if await self._try():
                    if started is not None:
                        log.info("блокировка экземпляра планировщика получена после %.0f с ожидания, работаю",
                                 loop.time() - started)
                    return True
                why = "ее держит другой экземпляр планировщика с этой же базой"
            except Exception as exc:  # noqa: BLE001 - база недоступна: ждем, как и занятую блокировку
                await self._drop()
                why = f"не удалось ее проверить ({type(exc).__name__}: {exc})"[:300]
            now = loop.time()
            if started is None:
                started = now
            if told is None or now - told >= REMIND_S:
                log.warning("планировщик ждет блокировку экземпляра (%s): мониторы, алерты и рассылки работают в "
                            "одном экземпляре; повтор каждые %.0f с, ждем %.0f с", why, RETRY_S, now - started)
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

    async def keep(self, stop: asyncio.Event | None = None) -> bool:
        """Перед тиком: блокировка все еще наша. Соединение с ней оборвалось (рестарт базы) - блокировка
        ушла вместе с сессией, ее мог взять другой экземпляр: ждем снова (acquire). False - остановка."""
        if not self.needed or self._kind != "postgresql":
            return True
        try:
            if self._conn is not None:
                await self._conn.scalar(text("SELECT 1"))
                return True
        except Exception as exc:  # noqa: BLE001
            log.error("соединение с блокировкой экземпляра планировщика оборвалось (%s): жду блокировку снова",
                      type(exc).__name__)
        await self._drop()
        return await self.acquire(stop)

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
