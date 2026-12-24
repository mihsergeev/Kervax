"""Поле, которое прием выбросил у одной записи, не глушит соседние: новая беда у целой записи приходит за то
же время и тем же текстом, что на сервере без выброшенных полей (app/unobserved.py)."""

import copy
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import collector
from app.models import AlertEvent, Server
from app.report_data import INGEST_KEY
from tests.test_alert_repeat import _env
from tests.test_unobserved import _KUBE, DAY, JUNK, _taken

STEP, BEFORE = 5, 6  # минут между отчетами; отчетов до новой беды - поле у соседа уже кривое


def _nodes(ts, n):
    ok = {"name": "w1", "roles": "worker", "version": "v1.34.1", "ip": "10.0.0.1", "ready": True, "pressure": []}
    return {"kube": {**_KUBE, "nodes": [ok, {**ok, "name": "w2", "ip": "10.0.0.2", "ready": not n}]}}


def _expiry(ts, n):
    ok = {"kind": "secret-cert", "where": "shop/tls", "note": "tls.crt", "fp": "aa", "ingress": True, "expires": ts + 300 * DAY}
    return {"kube": _KUBE, "kube_expiry": [ok, {**ok, "where": "api/tls", "fp": "bb",
                                               "expires": ts + (2 if n else 300) * DAY}]}


def _db(ts, n):
    ok = {"engine": "pg", "container": "shop-db", "version": "18", "conn_used": 5, "conn_max": 100, "dbs": [], "users": []}
    return {"db_stats": [ok, {**ok, "container": "api-db", "conn_used": 95 if n else 5}]}


def _net(ts, n):
    ok = {"if": "eth0", "rx": 10, "tx": 10, "errs": 0, "drops": 0}
    return {"net_ifaces": [ok, {**ok, "if": "eth1", "errs": 500 if n else 0}]}


def _disk_devs(ts, n):
    ok = {"dev": "sda", "util": 5, "await": 1, "temp": 30}
    return {"disk_devs": [ok, {**ok, "dev": "sdb", "await": 400 if n else 1, "temp": 75 if n else 30}]}


def _disks(ts, n):
    ok = {"mount": "/srv", "dev": "/dev/sda1", "fs": "ext4", "used": 40 * 2**30, "total": 100 * 2**30,
          "avail": 60 * 2**30, "inodes": 1000, "inodes_used": 10}
    used = 88 if n else 40
    return {"disks": [ok, {**ok, "mount": "/data", "dev": "/dev/sdb1", "used": used * 2**30, "avail": (100 - used) * 2**30}]}


def _spin(ts, n):
    ok = {"comm": "php", "kind": "container", "owner": "shop", "n": 2, "cpu": 10.0, "spin": 0, "spin_age": 0}
    return {"cpu_groups": [ok] + ([{**ok, "comm": "chrome", "n": 47, "cpu": 4500.0, "spin": 45, "spin_age": 9 * DAY}] if n else [])}


# вид беды -> (отчет, список, записи которого по очереди портим в первой записи)
AGGREGATE = {
    "nodes": (_nodes, ("kube", "nodes")),
    "expiry": (_expiry, ("kube_expiry",)),
    "db-conn": (_db, ("db_stats",)),
    "net": (_net, ("net_ifaces",)),
    "disk-devs": (_disk_devs, ("disk_devs",)),
    "disks": (_disks, ("disks",)),
    "cpu-spin": (_spin, ("cpu_groups",)),
}
CASES = dict(AGGREGATE)
SETTINGS = {"db_conn_alert_percent": 80, "disk_temp_alert_c": 60, "queue_alert_depth": 100, "qdrant_monitor_enabled": True,
            "disk_warn_percent": 80, "disk_alert_percent": 85}


def _at(rep, path):
    for p in path:
        rep = rep[p]
    return rep


async def _fleet(tmp_path, monkeypatch, make, spoils, ticks, back=0):
    """Сервер на каждую порчу и целый рядом: {имя: [(отчет, вид, отбой, текст)]}."""
    engine, factory, cfg, _sent = await _env(tmp_path, monkeypatch)
    monkeypatch.setattr(collector, "panel_just_started", lambda now: False)
    log = {}
    try:
        async with factory() as s:
            one = (await s.scalars(select(Server))).one()
            for k, v in SETTINGS.items():
                setattr(one, k, v)
            base = {c.key: getattr(one, c.key) for c in Server.__table__.columns if c.key not in ("id", "name", "token_hash")}
            s.add_all(Server(name=p, token_hash=p, **copy.deepcopy(base)) for p in spoils)
            await s.commit()
        t, seen = datetime.now(timezone.utc) + timedelta(days=1), 0
        for i in range(BEFORE + ticks + back):
            t += timedelta(minutes=STEP)
            ts = int(t.timestamp())
            async with factory() as s:
                for srv in await s.scalars(select(Server)):
                    n = i - BEFORE + 1 if BEFORE <= i < BEFORE + ticks else 0
                    rep = {"uptime_seconds": 100000, "agent_version": "2.90", "clock_unix": ts, **copy.deepcopy(make(ts, n))}
                    if srv.name in spoils:
                        spoils[srv.name](rep)
                        rep = _taken(rep)
                        assert rep.get(INGEST_KEY), srv.name
                    srv.last_seen, srv.last_report = t, rep
                await s.commit()
            await collector.evaluate_servers(factory, cfg, t)
            async with factory() as s:
                for e in await s.scalars(select(AlertEvent).where(AlertEvent.id > seen).order_by(AlertEvent.id)):
                    seen = e.id
                    log.setdefault(e.target, []).append((i, e.kind, e.recovery, e.text.replace(e.target, "*")))
    finally:
        await engine.dispose()
    return log


def _junk(path, field):
    def do(rep):
        rec = _at(rep, path)[0]
        rec[field] = 5 if isinstance(rec[field], (dict, list)) else JUNK
    return do


@pytest.mark.parametrize("case", CASES)
async def test_new_trouble_of_an_intact_record_comes_in_time(tmp_path, monkeypatch, case):
    make, path = CASES[case]
    spoils = {}
    for f in _at(make(1766570400, 0), path)[0]:
        probe = make(1766570400, 0)
        _junk(path, f)(probe)
        if _taken(probe).get(INGEST_KEY):
            spoils[f"bad-{f}"] = _junk(path, f)
    assert spoils
    log = await _fleet(tmp_path, monkeypatch, make, spoils, 24)
    assert log["web-a"] and not any(e[2] for e in log["web-a"])
    assert {n: log.get(n) for n in spoils if log.get(n) != log["web-a"]} == {}
