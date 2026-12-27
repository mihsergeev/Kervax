"""Миграция 0163 (идет в конце 0164): пароль из адреса MySQL в виде user:pass@tcp(...) и secretKey: уходят из сохраненного -
из последнего отчета, причин перезапусков и ключей заглушек кронов."""
import functools
import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app import cron_watch
from app.secret_masks import mask_secrets

S = "s3cr3t-example"
RAW = f"dial app:{S}@tcp(db:3306)/shop: i/o timeout, secretKey: {S}"
CLEAN = "dial app:***@tcp(db:3306)/shop: i/o timeout, secretKey: ***"
CMD, CMD_CLEAN = f"/srv/dump app:{S}@tcp(db:3306)/shop", "/srv/dump app:***@tcp(db:3306)/shop"
KEY = "cron:root|" + CMD
DDL = ("CREATE TABLE servers (id integer PRIMARY KEY, last_report json, alert_mutes json, alert_snoozes json, "
       "alert_state json, known_issues json)",
       "CREATE TABLE tg_alerts (id integer PRIMARY KEY, ref varchar(64), undo json)")
COLS = ("last_report", "alert_mutes", "alert_snoozes", "alert_state", "known_issues")
SRV = sa.table("servers", sa.column("id", sa.Integer), *(sa.column(c, sa.JSON) for c in COLS))
TG = sa.table("tg_alerts", sa.column("id", sa.Integer), sa.column("ref", sa.String), sa.column("undo", sa.JSON))


@functools.cache
def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0163_mask_mysql_dsn.py"
    spec = importlib.util.spec_from_file_location("m0163", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step="upgrade"):
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), "rewrite" if step == "upgrade" else step)()


def _rows(conn):
    return [tuple(r) for r in conn.execute(sa.select(SRV).order_by(SRV.c.id)).all()] + [
        tuple(r) for r in conn.execute(sa.select(TG)).all()]


def _check(conn) -> None:
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    conn.execute(sa.insert(SRV), [
        {"id": 1, "alert_mutes": ["cpu", KEY], "alert_snoozes": {KEY: until}, "known_issues": None,
         "last_report": {"kube": {"pods": [{"name": "a", "last": {"c": "app", "log": RAW}}]},
                         "extras": {"cron": {"v": 1, "jobs": [{"where": "root", "cmd": CMD}]}}},
         "alert_state": {"restarts": {"pod:a": {"rc": 1, "ev": [["2026-12-23T00:00:00+00:00", 1, {"log": RAW}]], "last": {"log": RAW}}}}},
        {"id": 2, "alert_mutes": ["cpu"], "alert_snoozes": None, "alert_state": None, "known_issues": None,
         "last_report": {"kube": {"pods": [{"name": "b", "last": {"log": "invalid cookie: name is empty"}}]}}}])
    conn.execute(sa.insert(TG), [{"id": 1, "ref": "srv:1", "undo": {"keys": [KEY]}}])
    before = _rows(conn)
    _run(conn)
    rows = _rows(conn)
    assert S not in json.dumps(rows)
    _id, rep, mutes, snoozes, state, _known = rows[0]
    assert rep["kube"]["pods"][0]["last"] == {"c": "app", "log": CLEAN}
    assert rep["extras"]["cron"]["jobs"][0]["cmd"] == CMD_CLEAN
    assert state["restarts"]["pod:a"]["last"]["log"] == state["restarts"]["pod:a"]["ev"][0][2]["log"] == CLEAN
    # заглушка держит ту же задачу
    key = mutes[1].removeprefix("cron:")
    assert mutes[0] == "cpu" and list(snoozes) == [mutes[1]] and rows[2][2] == {"keys": [mutes[1]]}
    assert cron_watch.resolve([key], ["root|" + CMD_CLEAN]) == {key: "root|" + CMD_CLEAN}
    assert rows[1] == before[1]
    _run(conn)
    _run(conn, "downgrade")
    assert _rows(conn) == rows


def test_migration_on_sqlite():
    with sa.create_engine("sqlite://").begin() as conn:
        for q in DDL:
            conn.execute(sa.text(q))
        _check(conn)


def test_mute_written_before_the_update_still_holds():
    """Маску уже знает панель, а ключ заглушки записан со старой: задача та же."""
    assert cron_watch.resolve(["root|" + CMD], ["root|" + CMD_CLEAN]) == {"root|" + CMD: "root|" + CMD_CLEAN}


# ключи кронов как их записала панель 1.8.224 (команда кончалась на ; и & внутри кавычек) и миграция 0158 (без кавычек)
CURL = [
    (f'curl -b "a=1; sid={S}" https://x.example.test/cron', [
        f'curl -b ***; sid={S}" https://x.example.test/cron', f"curl -b *** sid={S} https://x.example.test/cron"]),
    (f"curl -fs --cookie='a=1; b=2; sid={S}' https://x.example.test/cron", [
        f"curl -fs --cookie=***; b=2; sid={S}' https://x.example.test/cron",
        f"curl -fs --cookie=*** b=2; sid={S} https://x.example.test/cron"]),
    (f'curl "https://x.example.test/?a=1&b=2" -u bob:{S}', [
        f'curl "https://x.example.test/?a=1&b=2" -u bob:{S}', f"curl https://x.example.test/?a=1&b=2 -u bob:{S}"]),
]


@pytest.mark.parametrize("gone", [False, True])
@pytest.mark.parametrize("raw,olds", CURL)
def test_old_curl_key_loses_the_secret_and_keeps_the_mute(raw, olds, gone):
    """gone - в последнем отчете задачи нет: ключ не с чем сличить, но секрет уходит и из него, а когда
    задача вернется, заглушка ее держит."""
    live = "root|" + mask_secrets(raw)
    assert S not in live
    for old in olds:
        key = "cron:root|" + old
        jobs = [] if gone else [{"where": "root", "cmd": old if '"' in old or "'" in old else mask_secrets(raw)}]
        with sa.create_engine("sqlite://").begin() as conn:
            for q in DDL:
                conn.execute(sa.text(q))
            conn.execute(sa.insert(SRV), [{
                "id": 1, "alert_mutes": [key], "alert_snoozes": {key: "2099-01-01T00:00:00+00:00"}, "known_issues": None,
                "last_report": {"extras": {"cron": {"v": 1, "jobs": jobs}}},
                "alert_state": {"cron_stuck_sig": [key.removeprefix("cron:")]}}])
            _run(conn)
            rows = _rows(conn)
            assert S not in json.dumps(rows), rows
            stored = rows[0][2][0].removeprefix("cron:")
            assert cron_watch.resolve([stored], [live]) == {stored: live}, old
            assert list(rows[0][3]) == ["cron:" + stored] and rows[0][4]["cron_stuck_sig"] == [stored]
            _run(conn)
            assert _rows(conn) == rows
        assert cron_watch.resolve([key.removeprefix("cron:")], [live])  # и до миграции


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0163 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0163")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0163")
            for q in DDL:
                await conn.exec_driver_sql(q)
            await conn.run_sync(_check)
            await conn.exec_driver_sql("DROP SCHEMA mig0163 CASCADE")
    finally:
        await eng.dispose()
