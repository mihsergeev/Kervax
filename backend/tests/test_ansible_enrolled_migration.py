"""Миграция 0154: признак "сервер завел токен ansible". У серверов, что уже есть, он ложный: кто их
завел, неизвестно, и продолжать их установку (resume) токен ansible не должен."""
import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0154_ansible_enrolled.py"
    spec = importlib.util.spec_from_file_location("m0154", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


def _check(conn) -> None:
    conn.execute(sa.text("INSERT INTO servers (id, name) VALUES (1, 'old.example.test')"))
    _run(conn, "upgrade")
    conn.execute(sa.text("INSERT INTO servers (id, name) VALUES (2, 'new.example.test')"))
    rows = conn.execute(sa.text("SELECT id, ansible_enrolled FROM servers ORDER BY id")).all()
    assert [(i, bool(v)) for i, v in rows] == [(1, False), (2, False)]
    _run(conn, "downgrade")
    assert "ansible_enrolled" not in {c["name"] for c in sa.inspect(conn).get_columns("servers")}


def test_migration_marks_existing_servers_as_not_from_ansible():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(sa.text("CREATE TABLE servers (id INTEGER PRIMARY KEY, name VARCHAR(128))"))
        _check(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            # своя схема: таблицы тестов панели в этой базе не трогаются
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0154 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0154")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0154")
            await conn.exec_driver_sql("CREATE TABLE servers (id integer PRIMARY KEY, name varchar(128))")
            await conn.run_sync(_check)
            await conn.exec_driver_sql("DROP SCHEMA mig0154 CASCADE")
    finally:
        await eng.dispose()
