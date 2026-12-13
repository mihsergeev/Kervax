"""Миграция 0155: таблица API-токенов (только хеш, отзыв оставляет строку, удаление учетки снимает ее
токены на PostgreSQL через ON DELETE CASCADE) и пометка via_api в журнале действий."""
import importlib.util
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations


def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0155_api_tokens.py"
    spec = importlib.util.spec_from_file_location("m0155", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


_TOKEN = ("INSERT INTO api_tokens (user_id, name, prefix, token_hash, scope, expires_at) "
          "VALUES (:u, 'ai-bot', 'kvx_AbCdEf', :h, 'read', NULL)")


def _check(conn, cascade: bool) -> None:
    conn.execute(sa.text("INSERT INTO users (id, username) VALUES (1, 'ai-bot'), (2, 'ci-runner')"))
    conn.execute(sa.text("INSERT INTO audit_log (id, username, action) VALUES (1, 'admin', 'login_ok')"))
    _run(conn, "upgrade")
    conn.execute(sa.text(_TOKEN), {"u": 1, "h": "a" * 64})
    conn.execute(sa.text(_TOKEN), {"u": 2, "h": "b" * 64})
    row = conn.execute(sa.text("SELECT created_by, last_used_ip, revoked_at, created_at FROM api_tokens "
                               "WHERE user_id = 1")).one()
    assert row[0] == "" and row[1] == "" and row[2] is None and row[3] is not None
    # хеш уникален, по учетке есть индекс
    insp = sa.inspect(conn)
    assert [["token_hash"]] == [u["column_names"] for u in insp.get_unique_constraints("api_tokens")]
    assert ["user_id"] in [i["column_names"] for i in insp.get_indexes("api_tokens")]
    assert conn.execute(sa.text("SELECT via_api FROM audit_log WHERE id = 1")).scalar_one() == ""
    if cascade:
        conn.execute(sa.text("DELETE FROM users WHERE id = 2"))
        assert conn.execute(sa.text("SELECT user_id FROM api_tokens")).scalars().all() == [1]
    _run(conn, "downgrade")
    insp = sa.inspect(conn)
    assert "api_tokens" not in insp.get_table_names()
    assert "via_api" not in {c["name"] for c in insp.get_columns("audit_log")}


_TABLES = (
    "CREATE TABLE users (id integer PRIMARY KEY, username varchar(64))",
    "CREATE TABLE audit_log (id integer PRIMARY KEY, username varchar(64), action varchar(48))",
)


def test_migration_on_sqlite():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        for t in _TABLES:
            conn.execute(sa.text(t))
        _check(conn, cascade=False)  # SQLite без PRAGMA foreign_keys: токены снимает api/users.py


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            # своя схема: таблицы тестов панели в этой базе не трогаются
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0155 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0155")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0155")
            for t in _TABLES:
                await conn.exec_driver_sql(t)
            await conn.run_sync(_check, True)
            await conn.exec_driver_sql("DROP SCHEMA mig0155 CASCADE")
    finally:
        await eng.dispose()
