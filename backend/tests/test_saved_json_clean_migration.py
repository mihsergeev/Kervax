"""Миграция 0162: то, что лежит в JSON-колонках и роняет SQL по всем серверам сразу, вычищено, а
обычные значения (и эмодзи, и текст "\\u0000", написанный буквами) не тронуты."""
import importlib.util
import json
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

# как лежит в базе -> каким станет (None - не меняется ни на байт)
SAVED = {
    1: ('{"kube": {"a": 1},  "t": "обычный \\ud83d\\ude00 \\\\u0000 1e400"}', None),
    2: ('{"kube": {"log": "a\\u0000b"}}', {"kube": {"log": "a\ufffdb"}}),
    3: ('{"kube": {"log": "a\\ud83d"}, "k\\udc00": 1}', {"kube": {"log": "a\ufffd"}, "k\ufffd": 1}),
    4: ('{"kube": {"n": 1' + "0" * 400 + ', "e": 1e400, "ok": 12345678901234567890}}',
        {"kube": {"n": None, "e": None, "ok": 12345678901234567890}}),
    5: ("null", None),
}
SHAPE = '{"kube": {"access": true}, "docker": {"version": "27", "containers": "x"}}'
SHAPE_LOST = ["docker.containers"]  # карточка и сборщик знают, чего в отчете нет


def _run(conn) -> None:
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0162_saved_json_clean.py"
    spec = importlib.util.spec_from_file_location("m0162", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    with Operations.context(MigrationContext.configure(conn)):
        m.upgrade()


def _check(conn) -> None:
    typ = "json" if conn.dialect.name == "postgresql" else "TEXT"
    conn.execute(sa.text(f"CREATE TABLE servers (id INTEGER PRIMARY KEY, last_report {typ}, alert_state {typ})"))
    conn.execute(sa.text(f"CREATE TABLE notification_events (id INTEGER PRIMARY KEY, payload {typ})"))
    for i, (text, _) in SAVED.items():
        conn.execute(sa.text(f"INSERT INTO servers VALUES (:i, CAST(:v AS {typ}), CAST(:v AS {typ}))"), {"i": i, "v": text})
        conn.execute(sa.text(f"INSERT INTO notification_events VALUES (:i, CAST(:v AS {typ}))"), {"i": i, "v": text})
    conn.execute(sa.text("INSERT INTO servers VALUES (9, NULL, NULL)"))
    conn.execute(sa.text(f"INSERT INTO servers VALUES (8, CAST(:v AS {typ}), NULL)"), {"v": SHAPE})
    if typ == "json":  # одно значение роняет запрос по всей таблице
        with pytest.raises(sa.exc.DBAPIError), conn.begin_nested():
            conn.execute(sa.text("SELECT last_report -> 'kube' ->> 'log' FROM servers")).all()
    for _ in range(2):  # повтор ничего не меняет
        _run(conn)
        for table, col in (("servers", "last_report"), ("servers", "alert_state"), ("notification_events", "payload")):
            got = dict(conn.execute(sa.text(f"SELECT id, CAST({col} AS TEXT) FROM {table}")).tuples().all())  # noqa: S608
            for i, (text, want) in SAVED.items():
                if (table, i) == ("notification_events", 4) and typ == "json":
                    continue  # числа в сообщениях не ищем
                if (col, i) == ("last_report", 4):
                    want = {**want, "ingest_failed": ["kube.e", "kube.n"]}
                assert (got[i] == text) if want is None else (json.loads(got[i]) == want), (table, col, i, got[i])
            assert got.get(9) is None
            if col == "last_report":
                assert json.loads(got[8]) == {"kube": {"access": True}, "docker": {"version": "27"},
                                               "ingest_failed": SHAPE_LOST}
    if typ == "json":
        assert len(conn.execute(sa.text("SELECT last_report -> 'kube' ->> 'log' FROM servers")).all()) == 7


def test_migration_on_sqlite():
    with sa.create_engine("sqlite://").begin() as conn:
        _check(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0162 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0162")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0162")
            await conn.run_sync(_check)
            await conn.exec_driver_sql("DROP SCHEMA mig0162 CASCADE")
    finally:
        await eng.dispose()
