"""Миграция 0158: ключи заглушек кронов "cron:<где>|<команда>", ключи задач в alert_state, снимок
известной проблемы и что вернуть по кнопке Telegram проходят ту же маску секретов, что команда крона
в отчете (cron-setup 0.9, app/secret_masks.py), и приводятся к одному виду (same_mask, как ключ в
app/cron_watch.py). Совпавшие после маски ключи сливаются (у снуза и его mute_live/mute_over -
поздний), чужие ключи и пустые поля не трогаются. Заглушка, переписанная миграцией со следа старого
helper'а, глушит ту же задачу от нового."""
import importlib.util
import json
import os
from datetime import datetime, timezone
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
CURL_NEW = "контейнер app|curl -fsS -u " "admin:*** https://hc.example.test/ping"
# без секрета, но в кавычках: ключ тоже в одном виде (без кавычек)
QUOTED = "на хосте|bash -c './yii cron/min5' >> /var/log/x.log"
QUOTED_NEW = "на хосте|bash -c ./yii cron/min5 >> /var/log/x.log"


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
               sa.column("alert_snoozes", sa.JSON), sa.column("alert_state", sa.JSON), sa.column("known_issues", sa.JSON))
TG = sa.table("tg_alerts", sa.column("id", sa.Integer), sa.column("undo", sa.JSON))
_TABLES = ("CREATE TABLE servers (id integer PRIMARY KEY, alert_mutes json, alert_snoozes json, alert_state json, "
           "known_issues json)",
           "CREATE TABLE tg_alerts (id integer PRIMARY KEY, undo json)")


def _check(conn) -> None:
    conn.execute(sa.insert(SRV), [
        {"id": 1, "alert_mutes": ["cpu", "cron:" + OLD, "cron:" + OLD2, "cron:" + PLAIN, "worker:app|q", "cron:" + QUOTED],
         "alert_snoozes": {"cron:" + OLD: "2026-12-25T00:00:00+00:00", "cron:" + NEW: "2026-12-30T00:00:00+00:00",
                           "cron:" + CURL: "2026-12-24T00:00:00+00:00", "oom": "2026-12-26T00:00:00+00:00"},
         "alert_state": {"disk": 1, "cron_stuck": 2, "cron_stuck_sig": [OLD, OLD2, PLAIN, QUOTED],
                         "cron_stuck_told": [OLD], "cron_stuck_was": {"ts": "x", "lvl": 2, "sig": [OLD, CURL]},
                         # записи раннего снуза (OLD) раньше в словаре: остаются записи позднего (NEW)
                         "mute_live": {"cron:" + OLD: {"on": 1, "t": "x", "w": f"висит: PGPASSWORD={S} pg_dump app"},
                                       "cron:" + NEW: {"on": 0, "t": "y"},
                                       "cron:" + CURL: {"on": 1, "t": "z", "w": "висит: curl -u " f"admin:{S} x\nи еще"},
                                       "cpu": {"on": 0, "t": "x"}},
                         "mute_over": {"cron:" + OLD: {"at": "a", "ext": "b", "lvl": 2, "sig": [OLD]},
                                       "cron:" + NEW: {"at": "c", "ext": "d", "lvl": 1, "sig": [OLD2]},
                                       "cron_stuck": {"at": "a", "ext": "b", "sig": [OLD2]}, "oom": {"at": "a"}}},
         "known_issues": {"cron_stuck": {"level": 2, "sig": [OLD, OLD2, QUOTED], "text": "диск под замену", "by": "u",
                                         "at": "x"},
                          "disk": {"level": 1, "sig": ["sda"], "text": "t"}}},
        # поздний снуз раньше в словаре: остается он
        {"id": 2, "alert_mutes": None, "alert_snoozes": {"cron:" + NEW: "2026-12-30T00:00:00+00:00",
                                                         "cron:" + OLD: "2026-12-25T00:00:00+00:00"},
         "alert_state": None, "known_issues": None},
        {"id": 3, "alert_mutes": ["cron:" + PLAIN], "alert_snoozes": {}, "alert_state": {"disk": 2},
         "known_issues": {"disk": {"level": 1}}},
    ])
    conn.execute(sa.insert(TG), [
        {"id": 1, "undo": {"keys": ["cron:" + OLD, "cron:" + OLD2], "mute": {
            "t": "snooze_keys", "keys": ["cron:" + OLD, "cron:" + OLD2],
            "prev": {"1": {"cron:" + OLD: None, "cron:" + OLD2: "2026-12-20T00:00:00+00:00"}}}}},
        {"id": 2, "undo": {"keys": ["cron:" + CURL], "infra": ["docker.service"],
                           "mute": {"t": "mute_keys", "added": {"1": ["cron:" + CURL]}}, "held": "-100"}},
        {"id": 3, "undo": None},
        {"id": 4, "undo": {"keys": ["listen:443"], "listen_episodes": ["tcp:443"]}},
    ])
    _run(conn, "upgrade")
    rows = {r.id: r for r in conn.execute(sa.select(SRV)).all()}
    r = rows[1]
    assert r.alert_mutes == ["cpu", "cron:" + NEW, "cron:" + PLAIN, "worker:app|q", "cron:" + QUOTED_NEW]
    assert r.alert_snoozes == {"cron:" + NEW: "2026-12-30T00:00:00+00:00", "cron:" + CURL_NEW: "2026-12-24T00:00:00+00:00",
                               "oom": "2026-12-26T00:00:00+00:00"}
    st = r.alert_state
    assert st["cron_stuck_sig"] == [NEW, PLAIN, QUOTED_NEW] and st["cron_stuck_told"] == [NEW]
    assert st["cron_stuck_was"]["sig"] == [NEW, CURL_NEW] and st["cron_stuck_was"]["lvl"] == 2
    assert st["mute_live"] == {"cron:" + NEW: {"on": 0, "t": "y"},
                               "cron:" + CURL_NEW: {"on": 1, "t": "z", "w": "висит: curl -u admin:*** x\nи еще"},
                               "cpu": {"on": 0, "t": "x"}}
    assert st["mute_over"]["cron:" + NEW] == {"at": "c", "ext": "d", "lvl": 1, "sig": [NEW]}
    assert st["mute_over"]["cron_stuck"]["sig"] == [NEW]
    assert st["mute_over"]["oom"] == {"at": "a"} and st["disk"] == 1 and st["cron_stuck"] == 2
    assert r.known_issues == {"cron_stuck": {"level": 2, "sig": [NEW, QUOTED_NEW], "text": "диск под замену", "by": "u",
                                             "at": "x"},
                              "disk": {"level": 1, "sig": ["sda"], "text": "t"}}
    assert rows[2].alert_snoozes == {"cron:" + NEW: "2026-12-30T00:00:00+00:00"} and rows[2].alert_mutes is None
    assert rows[3].alert_mutes == ["cron:" + PLAIN] and rows[3].alert_state == {"disk": 2}
    assert rows[3].known_issues == {"disk": {"level": 1}}
    tg = {x.id: x.undo for x in conn.execute(sa.select(TG)).all()}
    assert tg[1] == {"keys": ["cron:" + NEW], "mute": {"t": "snooze_keys", "keys": ["cron:" + NEW],
                                                       "prev": {"1": {"cron:" + NEW: None}}}}
    assert tg[2] == {"keys": ["cron:" + CURL_NEW], "infra": ["docker.service"],
                     "mute": {"t": "mute_keys", "added": {"1": ["cron:" + CURL_NEW]}}, "held": "-100"}
    assert tg[3] is None and tg[4] == {"keys": ["listen:443"], "listen_episodes": ["tcp:443"]}
    dump = json.dumps([[tuple(x) for x in rows.values()], tg], ensure_ascii=False, default=str)
    assert S not in dump and S2 not in dump
    # второй прогон ничего не меняет, downgrade - тоже
    _run(conn, "upgrade")
    _run(conn, "downgrade")
    again = {x.id: x for x in conn.execute(sa.select(SRV)).all()}
    assert [tuple(again[i]) for i in rows] == [tuple(rows[i]) for i in rows]
    assert {x.id: x.undo for x in conn.execute(sa.select(TG)).all()} == tg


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
            # lock_timeout миграции - SET LOCAL: только на ее транзакцию
            assert (await conn.exec_driver_sql("SHOW lock_timeout")).scalar() == "10s"
            await conn.exec_driver_sql("DROP SCHEMA mig0158 CASCADE")
    finally:
        await eng.dispose()


def test_migrated_mute_holds_the_job_of_the_new_helper():
    """Задача с токеном в заголовке: cron-setup 0.8 прислал команду со следом старой маски, панель
    скрыла остальное, миграция переписала заглушку. После обновления helper'а (0.9 маскирует сам,
    "Authorization: Bearer ***" вместо "Authorization: *** ***") та же заглушка глушит ту же задачу:
    ключ задачи - точная команда, а сохраненный в виде same_mask держит ее, пока она одна такая."""
    import sys
    from app import cron_watch as cw
    from app.secret_masks import mask_secrets
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_cron_watch import NOW, _job, _rep, _srv
    from test_helper_secret_mask import _old_cmask

    raw = 'curl -fsS -H "Authorization: ' 'Bearer Opq7xT2v' 'R9kLm4Wn" https://hc.example.test/x'
    old = mask_secrets(_old_cmask(raw))  # отчет 0.8 после маски на приеме
    new = mask_secrets(raw)  # то же, что mask() в awk 0.9 (векторы test_helper_secret_mask)
    assert old != new and "Opq7xT2v" not in old + new
    mute = _migration()._key("cron:на хосте|" + old)
    ages = [3600, 3540, 3480, 3420, 3360]
    for cmd in (old, new):
        s = _srv(_rep([_job(cmd, ages)]), mutes=[mute])
        assert cw.problems(s, NOW) == []
        assert cw.view(s, NOW)["jobs"][0]["mute"] == {"perm": True, "key": mute[len("cron:"):]}
        s.alert_mutes = []
        p = cw.problems(s, NOW)
        assert [x["key"] for x in p] == ["на хосте|" + cmd] and "Opq7xT2v" not in p[0]["text"]
        assert cw.mute_alias(_srv(s.last_report, mutes=[mute])) == {mute: "cron:" + p[0]["key"]}
        # снуз и "уже сообщали" со старым видом ключа (до миграции, без секрета) - тоже тот же
        s.alert_snoozes = {"cron:на хосте|" + old: datetime(2027, 1, 1, tzinfo=timezone.utc).isoformat()}
        assert cw.problems(s, NOW) == []
