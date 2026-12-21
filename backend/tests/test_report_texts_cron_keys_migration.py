"""Миграция 0159: сохраненный отчет сервера проходит маску приема (тексты helper'ов, адрес
репозитория бэкапа), а ключи кронов в виде same_mask (их так переписала 0158) становятся ключом
задачи из отчета, если она одна такая. Разные задачи в том же виде и пропавшие задачи - ключ в
виде cron_key_form: секреты, которые маска 1.8.217 в ключе оставила, уходят и оттуда. Повтор и
downgrade ничего не меняют."""
import functools
import importlib.util
import json
import os
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

S = "s3cr3t-example"
QUOTED = "bash -c './yii cron/min5' >> /var/log/x.log"
QUOTED_SAME = "bash -c ./yii cron/min5 >> /var/log/x.log"  # вид 0158
TWIN_A, TWIN_B, TWIN_SAME = 'echo "a  b"', "echo 'a b'", "echo a b"
K = "на хосте|" + QUOTED
K_SAME = "на хосте|" + QUOTED_SAME
GONE = "на хосте|/usr/local/bin/gone.sh"
TWIN = "на хосте|" + TWIN_SAME
# ключи эпохи 0158 (маска 1.8.217 не знала echo | sudo -S, vault login, printf | sudo -S, auth:) ->
# команда той же задачи в отчете helper'а 0.10
O = "Opq7xT2v" "R9kLm4Wn"
H = "на хосте|"
OLD = {f"echo {S} | sudo -S apt-get -y upgrade": "echo *** | sudo -S apt-get -y upgrade",
       f"vault login {S}": "vault login ***",
       f"printf %s\\n {S} | sudo -S id": "printf *** | sudo -S id",
       f"/srv/app.sh auth: {O}": "/srv/app.sh auth: ***"}
# Digest, у которого старая маска съела слово Digest: с задачей не сходится, но response= прячется
DIG_HASH = "a1b2c3d4" "e5f6"
HUNTER = "Hunter" "2xA"
OLD.update({
    # пароль с пробелом: 1.8.217 сняла кавычки (same_mask)
    "echo Quoted5ecret pw | sudo -S id": "echo *** | sudo -S id",
    # here-string с пробелом: 1.8.217 сняла кавычки, вторая половина пароля - отдельное слово
    f"sudo -u app -S id <<< {HUNTER} b": "sudo -u app -S id <<< ***",
    # Digest, у которого старая маска съела слово Digest: через ":" (0.9) и через "=" (0.8)
    f"curl -H Authorization: *** ***u, response={DIG_HASH} https://x.example.test/":
        'curl -H \'Authorization: Digest username="u", response="***"\' https://x.example.test/',
    f"app --auth-header authorization=*** username=u,response={DIG_HASH} --url https://y.example.test/":
        "app --auth-header authorization=Digest username=u,response=*** --url https://y.example.test/"})
# задачи с таким Digest больше нет: ключ остается, но без хеша
DIG_OLD = f"curl -H Authorization: *** ***u, response={DIG_HASH} https://gone.example.test/"
DIG_KEY = "curl -H Authorization=*** response=*** https://gone.example.test/"
GONE_OLD, GONE_KEY = f"echo {S} | sudo -S /usr/local/bin/gone.sh", "echo *** | sudo -S /usr/local/bin/gone.sh"
HGONE_OLD, HGONE_KEY = (f"sudo -S /usr/local/bin/gone.sh <<< {HUNTER} b | tee /tmp/x",
                        "sudo -S /usr/local/bin/gone.sh <<< *** | tee /tmp/x")


@functools.cache
def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0159_report_texts_cron_keys.py"
    spec = importlib.util.spec_from_file_location("m0159", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


SRV = sa.table("servers", sa.column("id", sa.Integer), sa.column("last_report", sa.JSON), sa.column("alert_mutes", sa.JSON),
               sa.column("alert_snoozes", sa.JSON), sa.column("alert_state", sa.JSON), sa.column("known_issues", sa.JSON))
TG = sa.table("tg_alerts", sa.column("id", sa.Integer), sa.column("ref", sa.String), sa.column("undo", sa.JSON))
_TABLES = ("CREATE TABLE servers (id integer PRIMARY KEY, last_report json, alert_mutes json, alert_snoozes json, "
           "alert_state json, known_issues json)",
           "CREATE TABLE tg_alerts (id integer PRIMARY KEY, ref varchar(255), undo json)")


def _job(cmd):
    return {"where": "host", "kind": "cron", "user": "root", "sched": "* * * * *", "src": "/etc/crontab", "cmd": cmd,
            "last": 0, "runs": -1, "max": 0, "done": 0, "n": 0, "run": []}


def _report():
    return {"uptime_seconds": 100, "backup": {"repo_dest": "rest:https://backup:" f"{S}@backup.example.test/repo"},
            "extras": {"cron": {"v": 1, "ts": 1, "jobs": [_job(QUOTED), _job(TWIN_A), _job(TWIN_B),
                                                          _job(f"PGPASSWORD={S} pg_dump app")]},
                       "logerr": {"v": 1, "ts": 1, "sources": [{"where": "host", "last": f"FATAL password={S} rejected"}]}}}


def _check(conn) -> None:
    conn.execute(sa.insert(SRV), [
        {"id": 1, "last_report": _report(),
         "alert_mutes": ["cpu", "cron:" + K_SAME, "cron:" + TWIN, "cron:" + GONE, "worker:app|q"],
         # два снуза одной задачи (вид 0158 и точный): остается поздний, под точным ключом
         "alert_snoozes": {"cron:" + K: "2026-12-25T00:00:00+00:00", "cron:" + K_SAME: "2026-12-30T00:00:00+00:00",
                           "oom": "2026-12-26T00:00:00+00:00"},
         "alert_state": {"cron_stuck": 2, "cron_stuck_sig": [K_SAME, TWIN, GONE], "cron_stuck_told": [K_SAME],
                         "cron_stuck_was": {"ts": "x", "lvl": 2, "sig": [K_SAME]},
                         "mute_live": {"cron:" + K: {"on": 0, "t": "a"}, "cron:" + K_SAME: {"on": 1, "t": "b", "w": "висит"},
                                       "cron:" + TWIN: {"on": 1, "t": "c"}, "cpu": {"on": 0, "t": "x"}},
                         "mute_over": {"cron:" + K_SAME: {"at": "a", "sig": [K_SAME]}, "cron_stuck": {"at": "b", "sig": [K_SAME]}}},
         "known_issues": {"cron_stuck": {"level": 2, "sig": [K_SAME, TWIN], "text": "t"}, "disk": {"sig": ["sda"]}}},
        # отчета нет: ключи как есть
        {"id": 2, "last_report": None, "alert_mutes": ["cron:" + K_SAME], "alert_snoozes": None, "alert_state": None,
         "known_issues": None},
        # ключи эпохи 0158 с секретами, которые маска узнала позже
        {"id": 3, "last_report": {"extras": {"cron": {"v": 1, "ts": 1, "jobs": [_job(c) for c in OLD.values()]}}},
         "alert_mutes": ["cron:" + H + k for k in [*OLD, DIG_OLD, GONE_OLD, HGONE_OLD]],
         "alert_snoozes": {"cron:" + H + k: "2026-12-30T00:00:00+00:00" for k in OLD},
         "alert_state": {"cron_stuck_sig": [H + k for k in [*OLD, GONE_OLD, HGONE_OLD]],
                         "mute_live": {"cron:" + H + k: {"on": 1, "t": "x"} for k in [*OLD, DIG_OLD]}},
         "known_issues": {"cron_stuck": {"level": 2, "sig": [H + k for k in OLD], "text": "t"}}},
    ])
    conn.execute(sa.insert(TG), [
        {"id": 1, "ref": "srv:1", "undo": {"keys": ["cron:" + K_SAME, "cron:" + TWIN], "mute": {
            "t": "snooze_keys", "keys": ["cron:" + K_SAME], "prev": {"1": {"cron:" + K_SAME: None}}}}},
        {"id": 2, "ref": "srv:2", "undo": {"keys": ["cron:" + K_SAME], "mute": {"t": "mute_keys", "added": {"2": ["cron:" + K_SAME]}}}},
        {"id": 3, "ref": "chk:1", "undo": None},
        {"id": 4, "ref": "srv:3", "undo": {"keys": ["cron:" + H + k for k in [*OLD, GONE_OLD, HGONE_OLD]], "mute": {
            "t": "mute_keys", "keys": ["cron:" + H + k for k in OLD], "added": {"3": ["cron:" + H + k for k in OLD]}}}},
    ])
    _run(conn, "upgrade")
    rows = {r.id: r for r in conn.execute(sa.select(SRV)).all()}
    r = rows[1]
    rep = r.last_report
    assert [j["cmd"] for j in rep["extras"]["cron"]["jobs"]] == [QUOTED, TWIN_A, TWIN_B, "PGPASSWORD=*** pg_dump app"]
    assert rep["extras"]["logerr"]["sources"][0]["last"] == "FATAL password=*** rejected"
    assert rep["backup"]["repo_dest"] == "rest:https://backup.example.test/repo" and rep["uptime_seconds"] == 100
    assert r.alert_mutes == ["cpu", "cron:" + K, "cron:" + TWIN, "cron:" + GONE, "worker:app|q"]
    assert r.alert_snoozes == {"cron:" + K: "2026-12-30T00:00:00+00:00", "oom": "2026-12-26T00:00:00+00:00"}
    st = r.alert_state
    assert st["cron_stuck_sig"] == [K, TWIN, GONE] and st["cron_stuck_told"] == [K] and st["cron_stuck_was"]["sig"] == [K]
    assert st["mute_live"] == {"cron:" + K: {"on": 1, "t": "b", "w": "висит"}, "cron:" + TWIN: {"on": 1, "t": "c"},
                               "cpu": {"on": 0, "t": "x"}}
    assert st["mute_over"] == {"cron:" + K: {"at": "a", "sig": [K]}, "cron_stuck": {"at": "b", "sig": [K]}}
    assert r.known_issues == {"cron_stuck": {"level": 2, "sig": [K, TWIN], "text": "t"}, "disk": {"sig": ["sda"]}}
    assert rows[2].alert_mutes == ["cron:" + K_SAME] and rows[2].last_report is None
    new = [H + c for c in OLD.values()]
    r3 = rows[3]
    assert r3.alert_mutes == ["cron:" + k for k in [*new, H + DIG_KEY, H + GONE_KEY, H + HGONE_KEY]]
    assert r3.alert_snoozes == {"cron:" + k: "2026-12-30T00:00:00+00:00" for k in new}
    assert r3.alert_state == {"cron_stuck_sig": [*new, H + GONE_KEY, H + HGONE_KEY],
                              "mute_live": {"cron:" + k: {"on": 1, "t": "x"} for k in [*new, H + DIG_KEY]}}
    assert r3.known_issues == {"cron_stuck": {"level": 2, "sig": new, "text": "t"}}
    tg = {x.id: x.undo for x in conn.execute(sa.select(TG)).all()}
    assert tg[4] == {"keys": ["cron:" + k for k in [*new, H + GONE_KEY, H + HGONE_KEY]], "mute": {
        "t": "mute_keys", "keys": ["cron:" + k for k in new], "added": {"3": ["cron:" + k for k in new]}}}
    assert tg[1] == {"keys": ["cron:" + K, "cron:" + TWIN], "mute": {"t": "snooze_keys", "keys": ["cron:" + K],
                                                                    "prev": {"1": {"cron:" + K: None}}}}
    assert tg[2] == {"keys": ["cron:" + K_SAME], "mute": {"t": "mute_keys", "added": {"2": ["cron:" + K_SAME]}}}
    assert tg[3] is None
    dump = json.dumps([[tuple(x) for x in rows.values()], tg], ensure_ascii=False, default=str)
    assert S not in dump and O not in dump and DIG_HASH not in dump and "Quoted5ecret" not in dump
    assert HUNTER not in dump and "2xA b" not in dump
    # повтор ничего не меняет, downgrade - тоже
    _run(conn, "upgrade")
    _run(conn, "downgrade")
    again = {x.id: x for x in conn.execute(sa.select(SRV)).all()}
    assert [tuple(again[i]) for i in rows] == [tuple(rows[i]) for i in rows]
    assert {x.id: x.undo for x in conn.execute(sa.select(TG)).all()} == tg


def test_migration_on_sqlite(monkeypatch):
    # пачки по одной строке: перебор пачек не теряет серверов и кнопок
    m = _migration()
    monkeypatch.setattr(m, "BATCH", 1)
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        for t in _TABLES:
            conn.execute(sa.text(t))
        _check(conn)


def test_migrated_keys_hold_their_jobs():
    """После миграции ключи - точные: заглушка держит свою задачу, а не соседнюю в том же виде."""
    import sys
    from types import SimpleNamespace
    from app import cron_watch as cw
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_cron_watch import NOW, TS

    rep = _report()
    rep["extras"]["cron"]["ts"] = TS
    rep["clock_unix"] = TS
    from app.secret_masks import clean_helper_report
    clean_helper_report(rep)
    m = _migration()
    conv = m._resolver(m._live(rep))
    assert conv(K_SAME) == K and conv(TWIN) == TWIN and conv(GONE) == GONE and conv(K) == K
    s = SimpleNamespace(alert_mutes=["cron:" + conv(K_SAME)], alert_snoozes={}, alert_state={}, last_report=rep)
    assert cw._muted(s, NOW) & {j["key"] for j in cw.jobs(rep)} == {K}


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            # своя схема: таблицы тестов панели в этой базе не трогаются
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0159 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0159")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0159")
            for t in _TABLES:
                await conn.exec_driver_sql(t)
            await conn.run_sync(_check)
            # lock_timeout миграции - SET LOCAL: только на ее транзакцию
            assert (await conn.exec_driver_sql("SHOW lock_timeout")).scalar() == "10s"
            await conn.exec_driver_sql("DROP SCHEMA mig0159 CASCADE")
    finally:
        await eng.dispose()
