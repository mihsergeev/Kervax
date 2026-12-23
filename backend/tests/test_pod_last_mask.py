"""Прошлый запуск пода (kube.pods[].last): сообщение, строка лога и ответ пробы - без секретов на приеме
отчета, в повторной проверке и в уже сохраненном (миграция 0161)."""
import functools
import importlib.util
import json
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models import Server
from app.secret_masks import clean_helper_report

S = "s3cr3t-example"
RAW = {"c": "app", "r": "Error", "x": 1, "t": 100, "msg": f"cannot connect to postgres://app:{S}@db/app",
       "log": f"FATAL password={S} rejected", "probe": "liveness", "pmsg": f"Get http://u:{S}@192.0.2.1/healthz: 500"}
CLEAN = {"c": "app", "r": "Error", "x": 1, "t": 100, "msg": "cannot connect to postgres://app:***@db/app",
         "log": "FATAL password=*** rejected", "probe": "liveness", "pmsg": "Get http://u:***@192.0.2.1/healthz: 500"}


def _rep(last=RAW):
    return {"uptime_seconds": 100, "kube": {"access": True, "pods_complete": True, "pods": [
        {"ns": "prod", "name": "api-0", "owner": "StatefulSet", "restarts": 3, "last": dict(last)}, {"ns": "prod", "name": "ok"},
        {"ns": "prod", "name": "odd", "last": "x"}, None]}}


def test_masked_on_ingest():
    rep = _rep()
    clean_helper_report(rep)
    assert rep == _rep(CLEAN)
    clean_helper_report(rep)  # агент 2.83 маскирует сам: повтор ничего не меняет
    assert rep == _rep(CLEAN)
    for odd in ({"kube": None}, {"kube": {"pods": "x"}}, {"kube": []}, {}):
        clean_helper_report(dict(odd))


async def test_agent_report_and_recheck_store_no_secrets(client, auth_headers):
    from types import SimpleNamespace

    from sqlalchemy import select

    from app.alert_recheck import apply_snapshot, digest, scoped_snapshot

    r = await client.post("/api/servers", json={"name": "k1"}, headers=auth_headers)
    assert r.status_code in (200, 201), r.text
    token = r.json()["token"]
    r = await client.post("/api/agent/report", json=_rep(), headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        srv = (await session.scalars(select(Server))).one()
        assert srv.last_report["kube"]["pods"][0]["last"] == CLEAN and S not in json.dumps(srv.last_report)
        job = SimpleNamespace(spec={"source": "kube", "baseline": digest(scoped_snapshot(srv.last_report, "kube"))})
        apply_snapshot(srv, job, {"kube": _rep()["kube"]})
        assert srv.last_report["kube"]["pods"][0]["last"] == CLEAN


@functools.cache
def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0161_pod_last_mask.py"
    spec = importlib.util.spec_from_file_location("m0161", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


SRV = sa.table("servers", sa.column("id", sa.Integer), sa.column("last_report", sa.JSON), sa.column("alert_state", sa.JSON))
TABLE = "CREATE TABLE servers (id integer PRIMARY KEY, last_report json, alert_state json)"


def _run(conn, step):
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


def _check(conn) -> None:
    def state(last):
        return {"cpu": 1, "restarts": {
            "pod:prod/api-0": {"rc": 3, "ev": [["2026-12-23T00:00:00+00:00", 1, last], ["2026-12-23T01:00:00+00:00", 1, None],
                                               ["2026-12-23T02:00:00+00:00", 2]], "last": last, "seen": "x"},
            "docker:web": {"rc": 1, "ev": []}, "_psi": [["2026-12-23T00:00:00+00:00", {"c": 1.0}]]}}

    conn.execute(sa.insert(SRV), [
        {"id": 1, "last_report": _rep(), "alert_state": state(RAW)},
        {"id": 2, "last_report": None, "alert_state": None},
        {"id": 3, "last_report": {"kube": None}, "alert_state": {"restarts": None}}])
    _run(conn, "upgrade")
    rows = {r.id: r for r in conn.execute(sa.select(SRV)).all()}
    assert rows[1].last_report == _rep(CLEAN) and rows[1].alert_state == state(CLEAN)
    assert rows[2].last_report is None and rows[2].alert_state is None
    assert rows[3].last_report == {"kube": None} and rows[3].alert_state == {"restarts": None}
    assert S not in json.dumps([tuple(r) for r in rows.values()])
    _run(conn, "upgrade")
    _run(conn, "downgrade")
    assert [tuple(r) for r in conn.execute(sa.select(SRV).order_by(SRV.c.id)).all()] == [tuple(rows[i]) for i in (1, 2, 3)]


def test_migration_on_sqlite(monkeypatch):
    monkeypatch.setattr(_migration(), "BATCH", 1)
    with sa.create_engine("sqlite://").begin() as conn:
        conn.execute(sa.text(TABLE))
        _check(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0161 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0161")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0161")
            await conn.exec_driver_sql(TABLE)
            await conn.run_sync(_check)
            assert (await conn.exec_driver_sql("SHOW lock_timeout")).scalar() == "10s"
            await conn.exec_driver_sql("DROP SCHEMA mig0161 CASCADE")
    finally:
        await eng.dispose()
