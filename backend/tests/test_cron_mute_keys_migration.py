"""Миграция 0158: ключи заглушек кронов "cron:<где>|<команда>" и ключи задач в alert_state проходят ту
же маску секретов, что команда крона в отчете (cron-setup 0.9, app/secret_masks.py). Совпавшие после
маски ключи сливаются, чужие ключи и пустые поля не трогаются."""
import importlib.util
import json
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

S = "s3cr3t-example"
S2 = "other-example"
OLD = f"на хосте|PGPASSWORD={S} pg_dump app"
OLD2 = f"на хосте|PGPASSWORD={S2} pg_dump app"
NEW = "на хосте|PGPASSWORD=*** pg_dump app"
PLAIN = "на хосте|/usr/local/bin/backup.sh --keep 7"
CURL = "контейнер app|curl -fsS -u " f"admin:{S} https://hc.example.test/ping"


def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0158_cron_mute_keys_mask.py"
    spec = importlib.util.spec_from_file_location("m0158", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


SRV = sa.table("servers", sa.column("id", sa.Integer), sa.column("alert_mutes", sa.JSON),
               sa.column("alert_snoozes", sa.JSON), sa.column("alert_state", sa.JSON))
_TABLES = ("CREATE TABLE servers (id integer PRIMARY KEY, alert_mutes json, alert_snoozes json, alert_state json)",)


def _check(conn) -> None:
    conn.execute(sa.insert(SRV), [
        {"id": 1, "alert_mutes": ["cpu", "cron:" + OLD, "cron:" + OLD2, "cron:" + PLAIN, "worker:app|q"],
         "alert_snoozes": {"cron:" + OLD: "2026-12-25T00:00:00+00:00", "cron:" + NEW: "2026-12-30T00:00:00+00:00",
                           "cron:" + CURL: "2026-12-24T00:00:00+00:00", "oom": "2026-12-26T00:00:00+00:00"},
         "alert_state": {"disk": 1, "cron_stuck": 2, "cron_stuck_sig": [OLD, OLD2, PLAIN],
                         "cron_stuck_told": [OLD], "cron_stuck_was": {"ts": "x", "lvl": 2, "sig": [OLD, CURL]},
                         "mute_live": {"cron:" + OLD: {"on": 1, "t": "x", "w": f"висит: PGPASSWORD={S} pg_dump app\nи еще"},
                                       "cpu": {"on": 0, "t": "x"}},
                         "mute_over": {"cron:" + OLD: {"at": "a", "ext": "b", "lvl": 2, "sig": [OLD]},
                                       "cron_stuck": {"at": "a", "ext": "b", "sig": [OLD2]}, "oom": {"at": "a"}}}},
        # поздний снуз раньше в словаре: остается он
        {"id": 2, "alert_mutes": None, "alert_snoozes": {"cron:" + NEW: "2026-12-30T00:00:00+00:00",
                                                         "cron:" + OLD: "2026-12-25T00:00:00+00:00"},
         "alert_state": None},
        {"id": 3, "alert_mutes": ["cron:" + PLAIN], "alert_snoozes": {}, "alert_state": {"disk": 2}},
    ])
    _run(conn, "upgrade")
    rows = {r.id: r for r in conn.execute(sa.select(SRV)).all()}
    r = rows[1]
    assert r.alert_mutes == ["cpu", "cron:" + NEW, "cron:" + PLAIN, "worker:app|q"]
    assert r.alert_snoozes == {"cron:" + NEW: "2026-12-30T00:00:00+00:00",
                               "cron:контейнер app|curl -fsS -u " "admin:*** https://hc.example.test/ping":
                                   "2026-12-24T00:00:00+00:00",
                               "oom": "2026-12-26T00:00:00+00:00"}
    st = r.alert_state
    assert st["cron_stuck_sig"] == [NEW, PLAIN] and st["cron_stuck_told"] == [NEW]
    assert st["cron_stuck_was"]["sig"][0] == NEW and st["cron_stuck_was"]["lvl"] == 2
    assert st["mute_live"] == {"cron:" + NEW: {"on": 1, "t": "x", "w": "висит: PGPASSWORD=*** pg_dump app\nи еще"},
                               "cpu": {"on": 0, "t": "x"}}
    assert st["mute_over"]["cron:" + NEW]["sig"] == [NEW] and st["mute_over"]["cron_stuck"]["sig"] == [NEW]
    assert st["mute_over"]["oom"] == {"at": "a"} and st["disk"] == 1 and st["cron_stuck"] == 2
    assert rows[2].alert_snoozes == {"cron:" + NEW: "2026-12-30T00:00:00+00:00"} and rows[2].alert_mutes is None
    assert rows[3].alert_mutes == ["cron:" + PLAIN] and rows[3].alert_state == {"disk": 2}
    dump = json.dumps([[x.alert_mutes, x.alert_snoozes, x.alert_state] for x in rows.values()], ensure_ascii=False)
    assert S not in dump and S2 not in dump
    # второй прогон ничего не меняет, downgrade - тоже
    _run(conn, "upgrade")
    _run(conn, "downgrade")
    again = {x.id: x for x in conn.execute(sa.select(SRV)).all()}
    assert [tuple(again[i]) for i in rows] == [tuple(rows[i]) for i in rows]


def test_migration_on_sqlite():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        for t in _TABLES:
            conn.execute(sa.text(t))
        _check(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            # своя схема: таблицы тестов панели в этой базе не трогаются
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0158 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0158")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0158")
            for t in _TABLES:
                await conn.exec_driver_sql(t)
            await conn.run_sync(_check)
            await conn.exec_driver_sql("DROP SCHEMA mig0158 CASCADE")
    finally:
        await eng.dispose()
