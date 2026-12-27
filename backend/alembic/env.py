import asyncio
import logging
import re
import time
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_engine_from_config

from app import models  # noqa: F401 — регистрирует таблицы в metadata
from app.config import get_settings
from app.db import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

log = logging.getLogger("alembic.runtime.migration")
# Замок не отдали (lock_timeout) или двое ждали друг друга: обновление - одна транзакция, она откатилась, можно сначала
_BUSY = {"55P03", "40P01"}
_BUSY_FOR = 480  # секунд; меньше start_period в compose.scale.yml
_PAUSE = 5


def run_migrations_offline() -> None:
    context.configure(
        url=get_settings().db_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


def _what(exc: DBAPIError) -> str:
    """Что не отдали: ошибка базы и начало запроса до условий и значений. Самих значений в журнале нет."""
    said = str(getattr(exc.orig, "args", None) and exc.orig.args[0] or exc.orig).splitlines()[0]
    said = said.rsplit(">: ", 1)[-1]  # впереди класс ошибки драйвера
    table = re.search(r"\b(?:FROM|UPDATE|INTO|TABLE)\s+(?:ONLY\s+|IF (?:NOT )?EXISTS\s+)?([\w.\"]+)", exc.statement or "", re.I)
    return f"{said[:120]}, таблица {table[1]}" if table else said[:120]


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section) or {}
    url = get_settings().db_url
    configuration["sqlalchemy.url"] = url
    # Миграция с ALTER TABLE ждет блокировку, пока старый планировщик держит транзакцию, и
    # без потолка ждала бы вечно, а с ней и выкладка. 10 секунд, откат и новая попытка здесь же: если
    # backend упадет, docker compose up бросит ждать его и не запустит планировщик
    extra = {"server_settings": {"lock_timeout": "10s"}} if url.startswith("postgresql") else {}
    connectable = async_engine_from_config(
        configuration, prefix="sqlalchemy.", poolclass=pool.NullPool, connect_args=extra
    )
    until = time.monotonic() + _BUSY_FOR
    while True:
        try:
            async with connectable.connect() as connection:
                await connection.run_sync(do_run_migrations)
            break
        except DBAPIError as exc:
            if getattr(exc.orig, "sqlstate", None) not in _BUSY or time.monotonic() > until:
                raise
            log.warning("обновление базы: занято другим процессом панели (%s), повтор через %s с", _what(exc), _PAUSE)
            await asyncio.sleep(_PAUSE)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
