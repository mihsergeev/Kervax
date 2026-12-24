"""Поле, которое прием выбросил, - не "все в норме": открытый по нему алерт ждет, а не закрывается, и
закрывается обычным путем, когда поле снова пришло целым (app/unobserved.py)."""

import copy
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import collector, fixed, report_shape, schemas, unobserved
from app.report_data import INGEST_KEY, LOST_KEY
from app.settings_store import SERVER_ALERT_KINDS
from tests.test_alert_repeat import _env, _tick

DAY = 86400
JUNK = {"не": "то"}  # ни строка, ни число, ни список


def _bsrv(ts, bad):
    repo = {"name": "web-a", "valid": True, "size_bytes": 10**9, "snapshots": 5, "oldest_snapshot": ts - 9 * DAY,
            "last_activity": ts - (10 * DAY if bad else 3600)}
    return {"backup_server": {"present": True, "running": True, "repos": [repo]},
            "extras": {"backup-server": {"v": 1, "ts": ts, "repos": {
                "web-a": {"check_ok": 0 if bad else 1, "check_ts": ts - 3600, "check_err": "pack is damaged"}}}}}


def _custom(ts, bad):
    return {"extras": {"custom-backups": {"v": 1, "ts": ts, "jobs": [{
        "id": "systemd:pg-dump.timer", "kind": "systemd", "name": "pg-dump", "enabled": True, "files": False,
        "engines": ["PostgreSQL"], "containers": [], "dbs": [], "schedule": "*-*-* 00:45:00", "unit": "pg-dump.service",
        "running": False, "ok": 0 if bad else 1, "ok_ts": 0 if bad else ts - 3600, "run_ts": ts - 3600, "prev_ts": 0,
        "result": "exit-code" if bad else "success"}]}}}


def _expiry(ts, bad):
    return {"kube": _KUBE, "kube_expiry": [{"kind": "secret-cert", "where": "shop/tls", "note": "tls.crt", "fp": "aa",
                                            "ingress": True, "expires": ts + (2 if bad else 300) * DAY}]}


_KUBE = {"present": True, "access": True, "pods": [], "nodes": [], "pods_complete": True, "cronjobs": [],
         "cronjobs_complete": True, "failed_jobs": [], "jobs_complete": True}


def _cron(ts, bad):
    job = {"ns": "shop", "name": "report", "schedule": "*/5 * * * *", "suspend": False, "image": "app:1", "active": 0,
           "last_schedule": ts - 120, "last_success": ts - (2 * DAY if bad else 100), "policy": "Allow"}
    return {"kube": {**_KUBE, "cronjobs": [job]}}


def _missed(ts, bad):
    """Ежедневный крон не запускается пятый день: без расписания этого не увидеть."""
    rep = _cron(ts, False)
    at = ts - (5 * DAY if bad else 120)
    rep["kube"]["cronjobs"][0] |= {"schedule": "0 3 * * *", "last_schedule": at, "last_success": at + 60}
    return rep


def _units(ts, bad):
    return {"extras": {"units": {"v": 1, "ts": ts, "restarting": [], "units": [
        {"unit": "billing.service", "active": "failed", "sub": "failed", "result": "exit-code", "status": 1,
         "since": ts - 7200, "log": ["boom"]}] if bad else []}}}


def _down(ts, bad):
    c = {"id": "c1", "name": "shop-db", "image": "postgres:18", "policy": "always", "exit": 0, "err": "",
         "state": "running", "status": "Up 2 days", "restarts": 0, "compose": {}}
    if bad:
        c |= {"state": "created", "status": "Created", "err": "port is already allocated", "exit": 128}
    return {"docker": {"present": True, "access": True, "containers_complete": True, "containers": [c]}}


def _put(path, value):
    def do(rep):
        *head, last = path
        for p in head:
            rep = rep[p]
        rep[last] = value
    return do


REPO, HELPER = ("backup_server", "repos"), ("extras", "backup-server")
CASES = {
    "repos-text": (_bsrv, _put(REPO, "x")),
    "repos-null-item": (_bsrv, _put(REPO, [None])),
    "repo-activity": (_bsrv, _put((*REPO, 0, "last_activity"), JUNK)),
    "repo-name": (_bsrv, _put((*REPO, 0, "name"), JUNK)),
    "bsrv-helper": (_bsrv, _put(HELPER, "x")),
    "bsrv-helper-ts": (_bsrv, _put((*HELPER, "ts"), JUNK)),
    "bsrv-helper-repos": (_bsrv, _put((*HELPER, "repos"), "x")),
    "bsrv-helper-check": (_bsrv, _put((*HELPER, "repos", "web-a", "check_ts"), JUNK)),
    "custom": (_custom, _put(("extras", "custom-backups"), "x")),
    "custom-ts": (_custom, _put(("extras", "custom-backups", "ts"), JUNK)),
    "expiry": (_expiry, _put(("kube_expiry", 0, "expires"), JUNK)),
    "cronjobs": (_cron, _put(("kube", "cronjobs"), "x")),
    "cron-schedule": (_missed, _put(("kube", "cronjobs", 0, "schedule"), JUNK)),
    "units": (_units, _put(("extras", "units", "units"), "x")),
    "docker-state": (_down, _put(("docker", "containers", 0, "state"), JUNK)),
    "docker-policy": (_down, _put(("docker", "containers", 0, "policy"), JUNK)),
    "docker-err": (_down, _put(("docker", "containers", 0, "err"), JUNK)),
}


def _taken(rep):
    """Отчет таким, каким его сохраняет прием."""
    rep, nulled = report_shape.storable(rep, schemas._REPORT_NUMBERS, schemas._REPORT_FLOAT_LISTS)
    if odd := [*nulled, *report_shape.clean(rep)]:
        rep[INGEST_KEY] = unobserved.keep(odd)
    return rep


async def _run(factory, cfg, t, make, minutes, spoil=None):
    for _ in range(0, minutes, 5):
        t += timedelta(minutes=5)
        rep = make(int(t.timestamp()))
        if spoil:
            spoil(rep)
        rep = _taken(rep)
        assert bool(spoil) == (INGEST_KEY in rep)
        await _tick(factory, cfg, t, rep)
    return t


@pytest.mark.parametrize("case", CASES)
async def test_dropped_field_keeps_the_alert_open(tmp_path, monkeypatch, case):
    make, spoil = CASES[case]
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        t = datetime.now(timezone.utc) + timedelta(days=1)
        t = await _run(factory, cfg, t, lambda ts: make(ts, True), 45)
        opened = len(sent)
        assert opened and not any(m.recovery for m in sent)
        t = await _run(factory, cfg, t, lambda ts: make(ts, True), 60, spoil)
        assert len(sent) == opened  # ни отбоя, ни повтора
        # поле снова целое, беда на месте: алерт просто продолжается
        t = await _run(factory, cfg, t, lambda ts: make(ts, True), 30)
        assert len(sent) == opened
        # и закрывается, как обычно, когда беда прошла
        await _run(factory, cfg, t, lambda ts: make(ts, False), 60)
        assert len(sent) > opened and all(m.recovery for m in sent[opened:])
        assert len(sent[opened:]) == opened
    finally:
        await engine.dispose()


FULL = json.loads((Path(__file__).parent / "fixtures" / "report_full.json").read_text(encoding="utf-8"))


def _shift(v, by):
    if isinstance(v, dict):
        return {k: _shift(x, by) for k, x in v.items()}
    if isinstance(v, list):
        return [_shift(x, by) for x in v]
    return v + by if type(v) in (int, float) and 1.6e9 < v < 2.1e9 else v


def _breaks():
    """Каждое поле, которое чистит прием, испорчено по одному во всех элементах: {путь: правка отчета}."""
    out = {}
    for path, kinds in report_shape._FIELDS.items():
        parts = path.replace("[]", ".[]").replace("{}", ".{}").split(".")
        fields = {f for k, names in kinds.items() for f in names.split()}
        out |= {f"{path}.{f}": (parts, f) for f in sorted(fields)}
    out |= {f"extras.{h}": (["extras"], h) for h in sorted(report_shape._HELPERS)}
    return out | {f"extras.{h}.ts": (["extras", h], "ts") for h in sorted(report_shape._HELPERS)}


def _numbers():
    """Каждое скалярное поле отчета, по одному во всех элементах: {путь: правка отчета}."""
    out = {}

    def walk(v, parts):
        for x in v if isinstance(v, list) else ():
            walk(x, [*parts, "[]"])
        for k, x in v.items() if isinstance(v, dict) else ():
            if isinstance(x, (dict, list)):
                walk(x, [*parts, k])
            elif x is not None and k not in ("clock_unix", "uptime_seconds"):
                out[".".join([*parts, k])] = (parts, k)

    walk(FULL, [])
    return {p: b for p, b in out.items() if b[0] or not isinstance(FULL[b[1]], (str, bool))}  # иначе отчет не примут


def _spoil(rep, parts, field, junk=None) -> bool:
    level = [rep]
    for p in parts:
        level = [y for x in level for y in (
            list(x.values()) if p == "{}" and isinstance(x, dict) else x if p == "[]" and isinstance(x, list)
            else [x[p]] if isinstance(x, dict) and p in x else [])]
    hit = [x for x in level if isinstance(x, dict) and field in x]
    for x in hit:
        x[field] = junk or (5 if isinstance(x[field], (dict, list)) else JUNK)
    return bool(hit)


@pytest.mark.parametrize("junk", (None, 10**400), ids=("kind", "range"))
async def test_no_dropped_field_closes_or_invents_an_alert(tmp_path, monkeypatch, junk):
    """Полный отчет с открытыми алертами, у каждого сервера выброшено свое поле (не того вида или число вне
    диапазона): состояние у всех прежнее."""
    from sqlalchemy import select

    from app.models import Server

    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    breaks = {p: b for p, b in (_numbers() if junk else _breaks()).items() if _spoil(copy.deepcopy(FULL), *b)}
    assert len(breaks) > 100
    if not os.getenv("KERVAX_FUZZ"):  # все поля - полторы минуты, в обычном прогоне каждое шестое
        breaks = dict(list(breaks.items())[::12 if junk else 6])
    t = datetime.now(timezone.utc) + timedelta(days=1)

    async def tick(spoil):
        async with factory() as s:
            for srv in await s.scalars(select(Server)):
                rep = _shift(FULL, int(t.timestamp()) - FULL["clock_unix"]) | {"clock_unix": int(t.timestamp())}
                if spoil and srv.name in breaks:
                    _spoil(rep, *breaks[srv.name], junk)
                srv.last_seen, srv.last_report = t, _taken(rep)
            await s.commit()
        await collector.evaluate_servers(factory, cfg, t)

    async def opened():
        async with factory() as s:
            return {srv.name: {k for k, v in (srv.alert_state or {}).items()
                               if k in SERVER_ALERT_KINDS and isinstance(v, int) and v > 0} |
                    {f"docker:{n}" for n, d in ((srv.alert_state or {}).get("docker") or {}).items() if d.get("alerted")}
                    for srv in await s.scalars(select(Server))}

    try:
        for _ in range(12):
            await tick(False)
            t += timedelta(minutes=5)
        async with factory() as s:
            ok = (await s.scalars(select(Server))).one()
            copied = {c.key: getattr(ok, c.key) for c in Server.__table__.columns if c.key not in ("id", "name", "token_hash")}
            s.add_all(Server(name=p, token_hash=p, **copy.deepcopy(copied)) for p in breaks)
            await s.commit()
        before = await opened()
        assert len(before["web-a"]) >= 12, before["web-a"]
        for _ in range(5):  # выдержка отбоя - 15 минут
            await tick(True)
            t += timedelta(minutes=5)
        after = await opened()
        lost = {n: before[n] - after[n] for n in before if n != "web-a" and before[n] - after[n]}
        new = {n: after[n] - before[n] - after["web-a"] for n in before if after[n] - before[n] - after["web-a"]}
        assert not lost and not new, (lost, new)
        assert not [str(m) for m in sent if getattr(m, "recovery", False)]
    finally:
        await engine.dispose()


async def test_trouble_seen_in_the_rest_of_the_data_still_opens(tmp_path, monkeypatch):
    """Кривая запись рядом не прячет новую беду: видно ее и по остатку списка."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)

    def make(ts):
        rep = _units(ts, True)
        rep["extras"]["units"]["units"].append("x")
        return rep

    try:
        await _run(factory, cfg, datetime.now(timezone.utc) + timedelta(days=1), make, 45, lambda rep: None)
        assert len(sent) == 1 and "billing" in str(sent[0]) and not sent[0].recovery
    finally:
        await engine.dispose()


def test_every_rule_names_a_real_alert_and_field():
    fields = {f"{p.replace('[]', '').replace('{}', '')}.{f}" for p, kinds in report_shape._FIELDS.items()
              for names in kinds.values() for f in names.split()}
    fields |= {f.rsplit(".", n)[0] for f in fields for n in (1, 2)} | {f"extras.{h}" for h in report_shape._HELPERS}
    fields |= set(schemas.AgentReportIn.model_fields)
    # числа и флаги, которым вид не проверяем: от них остается только "вне диапазона"
    fields |= {"docker.access", "docker.containers.max_retry", "docker.containers.priv", "kube.access", "kube.nodes.ready",
               "kube.pods.ready", "kube.pods.last", "kube.pods.use", "kube.cronjobs.suspend", "kube.cronjobs.last",
               "backup.present", "backup.configured", "backup.restic_found", "backup.metric_present", "backup.success",
               "backup_server.present", "db_stats.conn_max", "kube_expiry.ingress", "flux.ready", "disks.ro",
               "top_mem.user", "top_mem.shared", "cpu_groups.spin"}
    assert not set(unobserved._KINDS) - fields
    assert not {k for v in unobserved._KINDS.values() for k in v.split()} - set(SERVER_ALERT_KINDS)
    assert not [p for p in ("docker.version", "docker.containers.img_ver", "autoban.store", "backup.mode")
                if unobserved.kinds({INGEST_KEY: [p]})]
    assert unobserved.kinds({"uncollected": ["backup", [], "llm"]}) == {*unobserved.BACKUP, "llm"}
    assert "disk" in unobserved.kinds({"uncollected": ["disks"]}) and not unobserved.kinds({"uncollected": 5})


def test_fixed_check_does_not_call_unseen_fixed():
    now = datetime.now(timezone.utc)
    rep = _taken(_units(int(now.timestamp()), False) | {"clock_unix": now.timestamp()})
    from app.models import Server

    srv = Server(id=1, name="a", enabled=True, last_seen=now, last_report=rep, alert_state={}, offline_after_seconds=120)
    assert fixed.left(srv, "units", now) == ""
    srv.last_report = _taken({**rep, "extras": {"units": "x"}})
    assert "не получилось проверить" in fixed.left(srv, "units", now)


def test_new_fields_of_agent_283_pass_untouched():
    rep = {"uncollected": ["backup", "llm"], "backup": {"present": True, "timer_enabled": None, "timer_active": None,
                                                        "missing": ["/srv/data"], "dumps": [
                                                            {"engine": "pg", "error_why": "busy", "warn": "routines space", "legacy": "edited"}]},
           "extras": {"backup-verify": {"v": 1, "dumps": [{"engine": "pg", "ok": None, "code": "not_in_backup", "why": "x"}]}},
           "kube": {"present": True, "access": True, "nodeports_complete": False, "volumes_complete": False, "routes_complete": True}}
    was = copy.deepcopy(rep)
    assert report_shape.clean(rep) == [] and rep == was


def test_new_words_of_a_wrong_kind_are_dropped():
    rep = {"backup": {"missing": "x", "dumps": [{"engine": "pg", "warn": [1], "legacy": {}}]},
           "extras": {"backup-verify": {"dumps": [{"engine": "pg", "code": []}, 5]}}}
    assert report_shape.clean(rep) and rep["backup"] == {"dumps": [{"engine": "pg", LOST_KEY: ["warn", "legacy"]}]}
    assert rep["extras"]["backup-verify"]["dumps"] == [{"engine": "pg", LOST_KEY: ["code"]}]


def _queue(ts, bad):
    return {"services": [{"kind": "rabbitmq", "source": "mq", "queues": [
        {"name": "jobs", "vhost": "/", "ready": 5000 if bad else 0, "unacked": 0, "consumers": 1}]}]}


def _container(ts, bad):
    c = {"name": "app", "image": "app:1", "state": "exited" if bad else "running", "policy": "always", "restarts": 0,
         "exit": 1, "err": "port is already allocated" if bad else "", "compose": {}}
    return {"docker": {"present": True, "access": True, "containers_complete": True, "containers": [c]}}


def _full_disk(ts, bad):
    gb = 10**9
    return {"disks": [{"mount": "/", "total": 100 * gb, "used": (97 if bad else 40) * gb, "avail": (3 if bad else 60) * gb}]}


def _loop(ts, bad):
    return {"extras": {"units": {"v": 1, "ts": ts, "units": [], "restarting": [
        {"unit": "app-worker.service", "n": ts // 300, "result": "exit-code"}] if bad else []}}}


def _silent(*names):
    return lambda rep: rep.update(uncollected=list(names))


LOST = {
    "агент не узнал очереди, в отчете прежнее": (_queue, _silent("services")),
    "поле контейнера выброшено": (_container, lambda rep: rep["docker"]["containers"][0].update(state=JUNK)),
    "нет доступа к Docker": (_container, lambda rep: rep["docker"].update(access=False, containers=[])),
    "блок юнитов выброшен": (_units, lambda rep: rep["extras"].update(units="x")),
    # приостановлена одна запись, а не вид: срок тот же
    "глубина очереди выброшена": (_queue, lambda rep: rep["services"][0]["queues"][0].update(ready=JUNK)),
    "счетчик юнита выброшен": (_loop, lambda rep: rep["extras"]["units"]["restarting"][0].update(n=JUNK)),
}


@pytest.mark.parametrize("case", LOST)
async def test_alert_of_a_long_silent_source_ends_once(tmp_path, monkeypatch, case):
    """Источник молчит: трое суток ни отбоя, ни повтора, потом алерт закрыт без сообщения. Беда, которая
    вернулась вместе с данными, - новая, и отбой у нее один."""
    from sqlalchemy import select, update

    from app.models import AlertEvent, Server

    make, spoil = LOST[case]
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        async with factory() as s:
            await s.execute(update(Server).values(queue_alert_depth=1000, alert_mutes=["queue_stuck", "agent_blind"]))
            await s.commit()
        t = await _run(factory, cfg, datetime.now(timezone.utc) + timedelta(days=1), lambda ts: make(ts, True), 45)
        opened = len(sent)
        assert opened and not any(m.recovery for m in sent)

        async def closed():
            async with factory() as s:
                return [e.text for e in await s.scalars(select(AlertEvent)) if "источник молчит" in e.text]

        async def quiet(hours):
            nonlocal t
            for _ in range(hours):
                t += timedelta(hours=1)
                rep = make(int(t.timestamp()), True)
                spoil(rep)
                await _tick(factory, cfg, t, _taken(rep))

        await quiet(70)
        assert len(sent) == opened and not await closed()
        await quiet(6)
        assert len(sent) == opened and len(await closed()) == opened, [str(m) for m in sent]
        await quiet(30)
        assert len(sent) == opened and len(await closed()) == opened
        t = await _run(factory, cfg, t, lambda ts: make(ts, True), 45)
        assert len(sent) == 2 * opened and not any(m.recovery for m in sent)
        await _run(factory, cfg, t, lambda ts: make(ts, False), 60)
        assert len(sent) == 3 * opened and all(m.recovery for m in sent[2 * opened:])
    finally:
        await engine.dispose()


def _array(ts, bad):
    return {"extras": {"disk-health": {"v": 1, "ts": ts, "missing": [], "disks": [], "raid": [
        {"dev": "md0", "state": "active", "level": "raid1", "total": 2, "active": 1 if bad else 2, "failed": "",
         "members": "sda1 sdb1"}]}}}


def _late(ts, bad):
    """Ежедневный бэкап опоздал на 10 часов: ритм репозитория знает только helper. Прогоны начинаются через сутки."""
    rep = _bsrv(ts, False)
    last = int(datetime.now(timezone.utc).timestamp()) - 16 * 3600 if bad else ts - 3600
    rep["backup_server"]["repos"][0]["last_activity"] = last
    rep["extras"]["backup-server"]["repos"]["web-a"]["recent"] = [last - i * DAY for i in range(6)]
    return rep


def _no_block(rep):
    rep["extras"] = {"other": {"ts": 1}}


def _frozen(rep):
    for b in rep["extras"].values():
        b["ts"] -= 5 * DAY + 4 * 3600


WAIT = {
    "диски": (_full_disk, _silent("disks")),
    "поле репозитория выброшено": (_bsrv, _put((*REPO, 0, "last_activity"), JUNK)),
    "репозитории выброшены": (_bsrv, _put(REPO, "x")),
    "нет блока бэкап-сервера": (_bsrv, _no_block),
    "блок бэкап-сервера застыл": (_bsrv, _frozen),
    "блок бэкап-сервера застыл, бэкап опоздал": (_late, _frozen),
    "нет блока своих бэкапов": (_custom, _no_block),
    "блок своих бэкапов застыл": (_custom, _frozen),
    "нет блока RAID": (_array, _no_block),
    "блок RAID застыл": (_array, _frozen),
}


@pytest.mark.parametrize("case", WAIT)
async def test_alert_that_must_wait_for_real_data(tmp_path, monkeypatch, case):
    """Место на исходе, массив, упавший бэкап и битый репозиторий по сроку не закрываются: молчит источник хоть пять
    суток, отбой - по настоящим данным. О самом молчании одно сообщение."""
    from sqlalchemy import update

    from app.models import Server

    make, spoil = WAIT[case]
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        if make is _late:  # клиента нет в панели: о своих опоздание скажет их агент
            async with factory() as s:
                await s.execute(update(Server).values(name="backup-1"))
                await s.commit()
        t = await _run(factory, cfg, datetime.now(timezone.utc) + timedelta(days=1), lambda ts: make(ts, True), 60)
        opened = len(sent)
        for _ in range(120):
            t += timedelta(hours=1)
            rep = make(int(t.timestamp()), True)
            spoil(rep)
            await _tick(factory, cfg, t, _taken(rep))
        told = [m for m in sent[opened:] if m.kind == "agent_blind"]
        assert opened and len(sent) == opened + len(told), [str(m) for m in sent]
        assert len(told) == (1 if "блок" in case else 0), [str(m) for m in told]
        del sent[opened:]
        t = await _run(factory, cfg, t, lambda ts: make(ts, True), 45)
        # о трехдневном опоздании говорит уже сам агент: ждать helper'а было нечему
        assert [m.kind for m in sent[opened:]] == ["agent_blind"] * (0 if make is _late else len(told)), [str(m) for m in sent]
        del sent[opened:]
        await _run(factory, cfg, t, lambda ts: make(ts, False), 60)
        # клиент без агента молчал больше трех суток и пишет снова: для панели он новый, это не о поломке
        ends, new = [m for m in sent[opened:] if m.recovery], [m.kind for m in sent[opened:] if not m.recovery]
        assert len(ends) == opened and new == ["backup_unmonitored"] * (make is _late), [str(m) for m in sent]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("spoil", [_no_block, _frozen])
async def test_units_wait_for_the_silent_helper(tmp_path, monkeypatch, spoil):
    """Helper юнитов замолчал при открытой тревоге: через сутки одно сообщение, через трое закрыта без отбоя."""
    from sqlalchemy import select

    from app.models import AlertEvent
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        t = await _run(factory, cfg, datetime.now(timezone.utc) + timedelta(days=1), lambda ts: _units(ts, True), 45)
        assert [m.kind for m in sent] == ["units"]
        for _ in range(120):
            t += timedelta(hours=1)
            rep = _units(int(t.timestamp()), True)
            spoil(rep)
            await _tick(factory, cfg, t, rep)
        assert [(m.kind, m.recovery) for m in sent] == [("units", False), ("agent_blind", False)], [str(m) for m in sent]
        assert "юниты systemd" in str(sent[1])
        async with factory() as s:
            assert sum("источник молчит" in e.text for e in await s.scalars(select(AlertEvent))) == 1
        t = await _run(factory, cfg, t, lambda ts: _units(ts, True), 45)
        await _run(factory, cfg, t, lambda ts: _units(ts, False), 60)
        assert [(m.kind, m.recovery) for m in sent[2:]] == [("units", False), ("units", True)], [str(m) for m in sent]
    finally:
        await engine.dispose()


async def test_repository_seen_whole_by_the_agent_recovers_without_the_helper(tmp_path, monkeypatch):
    """Helper бэкап-сервера молчит, но новый бэкап пришел: это видит и агент, отбой ждать нечего."""
    from sqlalchemy import update

    from app.models import Server
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        async with factory() as s:
            await s.execute(update(Server).values(name="backup-1"))
            await s.commit()
        t = await _run(factory, cfg, datetime.now(timezone.utc) + timedelta(days=1), lambda ts: _late(ts, True), 30)
        assert [m.kind for m in sent] == ["backup_repo"]

        def fresh(ts):
            rep = _late(ts, False)
            rep["backup_server"]["repos"][0]["last_activity"] = ts - 60
            _frozen(rep)
            return rep
        await _run(factory, cfg, t, fresh, 30)
        assert [(m.kind, m.recovery) for m in sent[1:]] == [("backup_repo", True)], [str(m) for m in sent]
    finally:
        await engine.dispose()


async def test_short_silence_does_not_shorten_the_next(tmp_path, monkeypatch):
    """Источник ответил между двумя молчаниями: трое суток считаются заново."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    from sqlalchemy import update

    from app.models import Server
    try:
        async with factory() as s:
            await s.execute(update(Server).values(alert_mutes=["agent_blind"]))
            await s.commit()
        t = await _run(factory, cfg, datetime.now(timezone.utc) + timedelta(days=1), lambda ts: _units(ts, True), 45)
        opened = len(sent)
        for hours in (50, 50):
            for _ in range(hours):
                t += timedelta(hours=1)
                await _tick(factory, cfg, t, _taken({"extras": {"units": "x"}}))
            t = await _run(factory, cfg, t, lambda ts: _units(ts, True), 3)
        await _run(factory, cfg, t, lambda ts: _units(ts, False), 60)
        assert opened and [bool(m.recovery) for m in sent[opened:]] == [True] * opened
    finally:
        await engine.dispose()
