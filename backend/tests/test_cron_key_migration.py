"""Пароль в команде крона после обновления (миграция 0164): в базе его нет нигде - ни в лентах и событиях очереди, ни у
сервера, ни в журнале, - а открытый алерт остается тем же: повторной тревоги нет, отбой один."""
import json
from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa

from app import alert_delivery, alerts, collector, notification_store as store
from app.config import Settings
from app.db import Base
from app.models import AuditLog, NotificationEvent, NotificationStream, Server, TgAlert
from app.secret_masks import clean_helper_report
from tests.test_error_texts_mask import _run

pytestmark = pytest.mark.pg
S = "s3cr3t-example"
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
# сама маска, ее вид для ключа и команда длиннее строки в алерте
CMDS = [f"/srv/dump app:{S}@tcp(db:3306)/shop", f"curl -fs https://x.example.test/cron?a=1 -u bob:{S}",
        f"/srv/run --password '{S}' " + "--table orders " * 20]


def _rep(at, cmds, stuck=True):
    ts = int(at.timestamp())
    run = [{"pid": 100 + i, "age": a, "cpu": 0, "procs": 2} for i, a in enumerate((4000, 3000) if stuck else ())]
    return {"clock_unix": ts, "uptime_seconds": 90_000, "mem_total": 8 * 2**30, "mem_used": 2**30,
            "extras": {"cron": {"v": 1, "ts": ts, "journal": True, "disc24": 0, "daemons": [], "jobs": [
                {"where": "host", "kind": "cron", "user": "root", "sched": "* * * * *", "src": "/etc/cron.d/app", "cmd": c,
                 "last": ts - 30, "runs": 1440, "max": 0, "done": 0, "n": len(run), "run": run} for c in cmds]}}}


async def _dump(factory) -> dict[str, str]:
    async with factory() as s:
        return {t.name: json.dumps([list(r) for r in (await s.execute(sa.select(t).order_by(*t.primary_key))).all()],
                                   default=str, ensure_ascii=False) for t in Base.metadata.sorted_tables}


async def _step(factory, engine):
    async with engine.begin() as conn:
        await conn.run_sync(_run)


async def test_open_alert_survives_the_update_without_the_secret(client, monkeypatch):
    monkeypatch.setattr(collector, "_PANEL_STARTED", T0 - timedelta(hours=1))
    app = client._transport.app  # noqa: SLF001
    factory, engine, sent = app.state.session_factory, app.state.engine, []

    async def send(_cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", send)
    cfg = Settings(alert_webhook="http://hook")

    async def tick(at, cmds=CMDS, stuck=True, ingest=True):
        rep = _rep(at, cmds, stuck)
        if ingest:
            clean_helper_report(rep)
        async with factory() as s:
            for srv in await s.scalars(sa.select(Server)):
                srv.last_seen, srv.last_report = at, json.loads(json.dumps(rep))
            await s.commit()
        await collector.evaluate_servers(factory, cfg, at)
        return [m for m in sent if m.kind == "cron_stuck"]

    keys = [f"на хосте|{c}" for c in CMDS]
    async with factory() as s:
        # node-c: снуз всего сервера держится, пока не станет хуже
        ext = (T0 + timedelta(hours=20)).isoformat()
        for n, kw in (("a", {}), ("b", {}), ("c", {"snooze_until": T0 + timedelta(hours=20), "alert_state": {
                "cron_stuck": 1, "cron_stuck_sig": keys, "cron_stuck_told": keys,
                "mute_live": {"": {"on": 1, "seen": T0.isoformat(), "u": ext}},
                "mute_over": {"": {"at": T0.isoformat(), "ext": ext, "kinds": {"cron_stuck": 1}, "sigs": {"cron_stuck": keys}}}}})):
            s.add(Server(name=f"node-{n}", token_hash=n, enabled=True, backup_not_required=True, last_seen=T0, cpu_alert_percent=0,
                         mem_alert_percent=0, alert_sustain_seconds=0, offline_after_seconds=600, last_report={}, **kw))
        await s.commit()
    # прежняя панель этих паролей не знала: отчет лег в базу как пришел
    was = await tick(T0, ingest=False)
    assert {m.target for m in was} == {"node-a", "node-b"} and len(was) == 2
    async with factory() as s:
        # общий алерт о нескольких серверах, один из них удален, и строка журнала о снятой заглушке
        ids = {x.name: x.id for x in await s.scalars(sa.select(Server))}
        s.add(TgAlert(ref=f"srv:{ids['node-a']},{ids['node-b']}", kind="cron_stuck", text="", undo={"keys": ["cron:" + k for k in keys], "mute": {
            "prev": {"999": {"cron:" + keys[0]: "x"}}, "added": {"999": ["cron:" + keys[0]]}}}))
        for k in keys:
            s.add(AuditLog(username="авто", action="mute_lifted", target="node-a", detail=f"cron:{k}: заглушка снята: проблема ушла"))
        s.add(AuditLog(username="авто", action="mute_lifted", target="node-a", detail=f"весь сервер: заглушка снята: стало хуже (новое: cron_stuck {keys[0]})"))
        # два старых ключа одной задачи удаленного сервера и чужая лента, в которой скрывать нечего
        dup = [f"{keys[0]}|level:1", f'{keys[0].replace("app:", chr(34) + "app:")}|level:1']
        now = T0 - timedelta(days=1)
        old = store.key("server:999:cron_stuck")
        s.add_all([NotificationStream(key=old, phase="fire", members=dup, observed_at=now),
                   NotificationStream(key="plain", phase="fire", members=['на хосте|/srv/x "a  b" token=***|level:1', "b", "a"], observed_at=now)])
        await s.flush()
        s.add(NotificationEvent(stream_key=old, seq=1, episode=1, phase="fire", level=1, members=dup, occurred_at=now, updated_at=now, payload={
            "message": {"text": "x", "section": "servers", "kind": "cron_stuck", "ref": "srv:999", "mutes": ["cron:" + keys[0]],
                        "notice": {"stream": "server:999:cron_stuck", "members": dup}}}))
        await s.delete(await s.get(Server, ids["node-b"]))
        await s.commit()
    before = await _dump(factory)
    assert {t for t, v in before.items() if S in v} >= {"servers", "notification_events", "notification_streams", "tg_alerts", "audit_log", "alert_events"}

    await _step(factory, engine)
    after = await _dump(factory)
    assert not [t for t, v in after.items() if S in v]
    await _step(factory, engine)
    assert await _dump(factory) == after
    async with factory() as s:
        srv = await s.get(Server, ids["node-a"])
        streams = {x.key: x.members for x in await s.scalars(sa.select(NotificationStream))}
        sig = srv.alert_state["cron_stuck_sig"]
        assert len(sig) == len(CMDS) and sorted(f"{k}|level:1" for k in sig) in streams.values()
        assert len(streams[old]) == 1 and streams["plain"] == ['на хосте|/srv/x "a  b" token=***|level:1', "b", "a"]
        for ev in await s.scalars(sa.select(NotificationEvent).where(NotificationEvent.phase == "fire", NotificationEvent.stream_key != old)):
            m = ev.payload["message"]
            assert ev.members == sorted(m["notice"]["members"]) and len(m["mutes"]) == len(CMDS)
        assert sorted((await s.scalar(sa.select(TgAlert))).undo["keys"]) == sorted("cron:" + k for k in sig)

    # тот же алерт: тишина, пока беда идет, и один отбой
    for i in range(1, 4):
        assert len(await tick(T0 + timedelta(minutes=i))) == 2, sent[2:]
    async with factory() as s:
        assert (await s.get(Server, ids["node-c"])).snooze_until is not None
    for i in range(4, 40):
        got = await tick(T0 + timedelta(minutes=i), stuck=False)
    assert sorted((m.target, m.recovery) for m in got[2:]) == [("node-a", True), ("node-c", True)]
    assert not [t for t, v in (await _dump(factory)).items() if S in v]


async def test_names_that_look_like_secrets_are_not_touched(client):
    """Имя воркера или очереди - не команда: ключ остается прежним везде, и та же беда после обновления - не новая."""
    app = client._transport.app  # noqa: SLF001
    factory, engine = app.state.session_factory, app.state.engine
    async with factory() as s:
        s.add(Server(name="node-a", token_hash="a", last_report={}))
        await s.commit()
    worker = "Supervisor, в контейнере app|send-token:send-token_0"
    cases = [(1, "workers", "worker:", [worker + "0", worker + "1"]), (1, "queue_stuck", "qstuck:", ["redis|/auth:token:refresh"]),
             (999, "workers", "worker:", [worker + "0"])]  # и у удаленного сервера

    def specs():
        out = []
        for sid, kind, prefix, names in cases:
            m = alerts.Msg("беда", "servers", "", kind, "node-a", False, f"srv:{sid}", "беда", "беда", mutes=[prefix + n for n in names])
            m.notice = {"stream": f"server:{sid}:{kind}", "phase": "fire", "observed_at": T0.isoformat(), "source_id": sid,
                        "members": [n + "|level:2" for n in names], "level": 2}
            packed = alert_delivery.pack(m)
            out.append({**m.notice, "observed_at": T0, "payload": {"message": packed, "envelope": packed}, "recipients": [
                {"key": "r", "transport": "t", "target": {"type": "webhook", "policy_message": packed}}]})
        return out

    first = await store.admit(factory, specs(), T0)
    async with factory() as s:
        s.add(TgAlert(ref="srv:1,999", kind="workers", text="беда", undo={"keys": specs()[0]["payload"]["message"]["mutes"]}))
        s.add(AuditLog(username="авто", action="mute_lifted", target="node-a", detail="qstuck:redis|/jobs: заглушка снята: проблема ушла"))
        await s.commit()
    before = await _dump(factory)
    await _step(factory, engine)
    assert await _dump(factory) == before
    assert await store.admit(factory, specs(), T0) == first
