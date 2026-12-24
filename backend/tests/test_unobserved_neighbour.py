"""Поле, которое прием выбросил у одной записи, не глушит соседние: новая беда у целой записи приходит за то
же время и тем же текстом, что на сервере без выброшенных полей (app/unobserved.py)."""

import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import collector, drive_mute, uncollected, unobserved
from app.models import AlertEvent, Server
from app.report_data import INGEST_KEY, INGEST_MAX, LOST_KEY
from tests.test_alert_repeat import _env
from tests.test_api_access import _report, _server
from tests.test_unobserved import _KUBE, DAY, JUNK, _taken

STEP, BEFORE = 5, 6  # минут между отчетами; отчетов до новой беды - поле у соседа уже кривое


def _pods(ts, n):
    ok = {"ns": "shop", "name": "web-5d8f7c9b6d-abcde", "phase": "Running", "ready": True, "node": "w1", "reason": "",
          "owner": "ReplicaSet", "image": "", "ctrl": "deployment/web", "msg": "", "u": "u1", "restarts": 0, "mem": 0, "cpu": 0}
    bad = {**ok, "name": "api-7c5ddbdf54-fghij", "ctrl": "deployment/api", "u": "u2"}
    if n:
        bad |= {"phase": "Pending", "ready": False, "reason": "ImagePullBackOff"}
    return {"kube": {**_KUBE, "pods": [ok, bad]}}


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


def _dns(ts, n):
    ok = {"addr": "192.0.2.53", "err": "", "ms": 9}
    return {"dns": {"mode": "resolved", "miss_err": "", "miss_ms": 9000 if n else 40, "miss_ts": ts - 30, "ts": ts - 5,
                    "servers": [ok, {**ok, "addr": "198.51.100.53", "ms": 9000 if n else 9}]}}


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


def _docker(ts, n):
    ok = {"id": "c1", "name": "shop-web", "image": "nginx:1.29", "policy": "always", "exit": 0, "err": "", "state": "running",
          "status": "Up 2 days", "health": "", "restarts": 0, "mem": 0, "cpu": 0, "img_ver": "", "unit": "", "img_created": 0,
          "compose": {}, "ports": [], "binds": [], "caps": [], "ro": [], "vols": []}
    down, loop, slow = ({**ok, "id": x, "name": x} for x in ("shop-db", "shop-cron", "shop-mail"))
    if n:
        down |= {"state": "created", "status": "Created", "err": "port is already allocated", "exit": 128}
    # у одного счетчик растет каждый отчет, у другого раз в 20 минут
    return {"docker": {"present": True, "access": True, "containers_complete": True, "version": "29.1", "containers": [
        ok, down, {**loop, "restarts": 100 + n}, {**slow, "restarts": 100 + (n + 3) // 4}]}}


def _pod_restarts(ts, n):
    pod = {"ns": "shop", "name": "db-0", "phase": "Running", "ready": True, "node": "w1", "reason": "", "owner": "StatefulSet",
           "image": "", "ctrl": "statefulset/db", "msg": "", "u": "u1", "restarts": 100 + (n + 3) // 4, "mem": 0, "cpu": 0,
           "last": {"c": "db", "r": "Error", "x": 1, "t": 1766000000 + (n + 3) // 4}}
    return {"kube": {**_KUBE, "pods": [pod]}, **_docker(ts, 0)}


def _queues(ts, n):
    ok = {"name": "mail", "vhost": "/", "ready": 5, "unacked": 0, "consumers": 1}
    return {"services": [{"kind": "rabbitmq", "source": "container mq", "total": 2,
                          "queues": [ok, {**ok, "name": "pay", "ready": 5000 if n else 5}]}]}


def _brokers(ts, n):
    q = {"name": "mail", "vhost": "/", "ready": 5, "unacked": 0, "consumers": 1}
    ok = {"kind": "rabbitmq", "source": "container mq", "total": 1, "queues": [q]}
    return {"services": [ok, {**ok, "source": "container mq2", "queues": [{**q, "ready": 5000 if n else 5}]}]}


def _qdrant(ts, n):
    col = {"name": "docs", "status": "green", "optimizer_status": "ok", "points_count": 5}
    ok = {"kind": "qdrant", "source": "container vec", "total": 1, "qdrant": {
        "state": "ok", "reason": "", "version": "1.16", "collections_total": 1, "collections": [col]}}
    return {"services": [ok, {**ok, "source": "container vec2",
                              "qdrant": {"state": "unavailable", "reason": "api"} if n else ok["qdrant"]}]}


def _loops(ts, n):
    ok = {"unit": "worker.service", "n": 1, "active": "activating", "sub": "auto-restart", "result": "exit-code",
          "status": 3, "started": 0, "log": ["boom"]}
    return {"extras": {"units": {"v": 1, "ts": ts, "units": [], "restarting": [ok, {**ok, "unit": "api.service", "n": 7 + n}]}}}


def _jobs(ts, n):
    ok = {"ns": "shop", "name": "migrate", "reason": "BackoffLimitExceeded", "ts": 1766500000}
    return {"kube": {**_KUBE, "failed_jobs": [ok] + ([{**ok, "name": "import", "ts": 1766600000}] if n else [])}}


def _crons(ts, n):
    ok = {"ns": "shop", "name": "report", "schedule": "*/5 * * * *", "suspend": False, "image": "app:1", "active": 0,
          "active_job": "", "last_schedule": ts - 120, "last_success": ts - 100, "policy": "Allow"}
    return {"kube": {**_KUBE, "cronjobs": [ok, {**ok, "name": "sync", "last_success": ts - (2 * DAY if n else 100)}]}}


def _flux(ts, n):
    ok = {"kind": "Kustomization", "where": "flux-system/shop", "ready": True, "reason": "Succeeded", "message": "ok"}
    return {"kube": _KUBE, "extras": {"kube-flux": {"v": 1, "ts": ts}}, "flux": [ok, {**ok, "where": "flux-system/api", "ready": not n,
                                         "reason": "BuildFailed" if n else "Succeeded"}]}


def _repos(ts, n):
    ok = {"name": "web-a", "valid": True, "size_bytes": 10**9, "snapshots": 5, "oldest_snapshot": ts - 9 * DAY,
          "last_activity": ts - 3600, "locked": False, "lock_ts": 0}
    bad = {**ok, "name": "web-b", "last_activity": ts - (10 * DAY if n else 3600), "locked": bool(n),
           "lock_ts": ts - 3 * DAY if n else 0}
    chk = {"check_ok": 1, "check_ts": ts - 3600}
    return {"backup_server": {"present": True, "running": True, "repos": [ok, bad]},
            "extras": {"backup-server": {"v": 1, "ts": ts, "repos": {
                "web-a": chk, "web-b": {**chk, "check_ok": 0 if n else 1}}}}}


def _failed_units(ts, n):
    ok = {"unit": "old.service", "active": "failed", "sub": "failed", "result": "exit-code", "status": 1, "since": ts - 100,
          "log": []}
    return {"extras": {"units": {"v": 1, "ts": ts, "restarting": [], "units": [
        ok, {**ok, "unit": "billing.service", "since": ts - (7200 if n else 100)}]}}}


def _workers(ts, n):
    ok = {"name": "mail", "state": "RUNNING", "since": ts - 3600, "up": 3600, "pid": 8, "exit": 0, "r15": 0, "r60": 0}
    return {"extras": {"workers": {"v": 1, "ts": ts, "skipped": [], "daemons": [{
        "kind": "supervisor", "where": "container shop-workers", "progs": [
            ok, {**ok, "name": "pay", **({"r15": 5, "r60": 5, "up": 60} if n else {})}]}]}}}


def _custom(ts, n):
    ok = {"id": "systemd:pg-dump.timer", "kind": "systemd", "name": "pg-dump", "enabled": True, "files": False,
          "engines": ["PostgreSQL"], "containers": [], "dbs": [], "schedule": "*-*-* 00:45:00", "unit": "pg-dump.service",
          "running": False, "ok": 1, "ok_ts": ts - 3600, "run_ts": ts - 3600, "prev_ts": 0, "result": "success"}
    bad = {**ok, "id": "systemd:my-dump.timer", "name": "my-dump", "unit": "my-dump.service"}
    if n:
        bad |= {"ok": 0, "ok_ts": 0, "result": "exit-code"}
    return {"extras": {"custom-backups": {"v": 1, "ts": ts, "jobs": [ok, bad]}}}


def _logs(ts, n):
    ok = {"container": "", "where": "container shop", "h1": 5, "d1": 100, "hb": [1] * 6, "last": "ERROR boom",
          "last_ts": ts - 60, "lines1": 9000, "span": DAY}
    return {"extras": {"logerr": {"v": 1, "ts": ts, "logs": 2, "read": 1000, "skipped": 0, "sources": [
        ok, {**ok, "where": "container api", **({"h1": 40000, "d1": 40100, "hb": [7000] * 6} if n else {})}]}}}


def _certs(ts, n):
    ok = {"where": "container web", "file": "/etc/nginx/a.crt", "names": "a.example.test", "end": ts + 80 * DAY}
    return {"extras": {"web-certs": {"v": 1, "ts": ts, "renew": "none", "certs": [
        ok, {**ok, "file": "/etc/nginx/b.crt", "names": "b.example.test", "end": ts + (2 if n else 80) * DAY}]}}}


def _gpus(ts, n):
    ok = {"i": 0, "bus": "00000000:01:00.0", "name": "NVIDIA A10", "temp": 50, "util": 5, "mem": 1, "mem_total": 9, "frz": 0}
    pci = [{"bus": b, "drv": "nvidia"} for b in ("0000:01:00.0", "0000:02:00.0")]
    return {"extras": {"gpu": {"v": 1, "ts": ts, "smi": True, "ok": True, "xid": [], "pci": pci, "gpus": [
        ok, {**ok, "i": 1, "bus": "00000000:02:00.0", "remap_fail": bool(n)}]}}}


def _drives(ts, n):
    ok = {"dev": "sda", "model": "Demo HDD", "serial": "DEMO-1", "type": "sat", "err": "", "ok": True, "health": "PASSED", "crit": ""}
    return {"extras": {"disk-health": {"v": 1, "ts": ts, "missing": [], "raid": [], "disks": [
        ok, {**ok, "dev": "sdb", "serial": "DEMO-2", "health": "FAILED" if n else "PASSED"}]}}}


def _raid(ts, n):
    ok = {"dev": "md0", "state": "active", "level": "raid1", "total": 2, "active": 2, "failed": "", "members": "sda1 sdb1"}
    return {"extras": {"disk-health": {"v": 1, "ts": ts, "missing": [], "disks": [], "raid": [
        ok, {**ok, "dev": "md1", "active": 1 if n else 2}]}}}


def _dumps(ts, n):
    ok = {"engine": "pg", "container": "shop-db", "dir": "/backup/pg", "files": 3, "size_bytes": 5000, "last_ts": ts - 7200,
          "keep": 3, "enabled_ts": ts - 30 * DAY}
    return {"backup": {"present": True, "configured": True, "restic_found": True, "metric_present": True, "success": 1,
                       "last_backup_ts": ts - 3600, "started_ts": ts - 7300, "duration_sec": 3700,
                       "dumps": [ok, {**ok, "engine": "mysql", "last_ts": ts - (5 * DAY if n else 7200)}]}}


# вид беды -> (отчет, список, записи которого по очереди портим в первой записи)
CASES = {
    "pods": (_pods, ("kube", "pods"), "kube_pod"),
    "nodes": (_nodes, ("kube", "nodes"), "kube_node"),
    "expiry": (_expiry, ("kube_expiry",), "kube_expiry"),
    "db-conn": (_db, ("db_stats",), "db_conn"),
    "dns": (_dns, ("dns", "servers"), "dns"),
    "net": (_net, ("net_ifaces",), "net_health"),
    "disk-devs": (_disk_devs, ("disk_devs",), "disktemp disk_slow"),
    "disks": (_disks, ("disks",), "disk"),
    "cpu-spin": (_spin, ("cpu_groups",), "cpu_spin"),
    "docker": (_docker, ("docker", "containers"), "docker_down docker_loop docker_restarts"),
    "queues": (_queues, ("services", 0, "queues"), "queue queue_stuck"),
    "unit-loops": (_loops, ("extras", "units", "restarting"), "unit_loop"),
    "brokers": (_brokers, ("services",), "queue queue_stuck"),
    "qdrant": (_qdrant, ("services",), "qdrant"),
    "jobs": (_jobs, ("kube", "failed_jobs"), "kube_job"),
    "crons": (_crons, ("kube", "cronjobs"), "kube_cron"),
    "flux": (_flux, ("flux",), "flux_down"),
    "repos": (_repos, ("backup_server", "repos"), "backup_repo backup_lock backup_check"),
    "dumps": (_dumps, ("backup", "dumps"), "backup_dump"),
    "units": (_failed_units, ("extras", "units", "units"), "units"),
    "workers": (_workers, ("extras", "workers", "daemons", 0, "progs"), "workers"),
    "custom": (_custom, ("extras", "custom-backups", "jobs"), "backup_custom"),
    "certs": (_certs, ("extras", "web-certs", "certs"), "web_cert"),
    "gpus": (_gpus, ("extras", "gpu", "gpus"), "gpu"),
    "drives": (_drives, ("extras", "disk-health", "disks"), "disk_health"),
    "raid": (_raid, ("extras", "disk-health", "raid"), "disk_health"),
    "logs": (_logs, ("extras", "logerr", "sources"), "log_errors"),
    # счетчики контейнеров и подов не связаны
    "docker-beside-pods": (_pod_restarts, ("docker", "containers"), "kube_restarts"),
}
# свой алерт у каждой записи: закрывается и он, хотя соседняя кривая. Поля, без которых не узнать, чья она
EACH = {"docker": {"name"}, "queues": {"name", "vhost"}, "unit-loops": {"unit"}}
SETTINGS = {"db_conn_alert_percent": 80, "disk_temp_alert_c": 60, "queue_alert_depth": 100, "qdrant_monitor_enabled": True,
            "disk_warn_percent": 80, "disk_alert_percent": 85}


def _at(rep, path):
    for p in path:
        rep = rep[p]
    return rep


async def _fleet(tmp_path, monkeypatch, make, spoils, ticks, back=0, since=0, until=999):
    """Сервер на каждую порчу (с отчета since до until) и целый рядом: {имя: [(отчет, вид, отбой, текст)]}."""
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
                    if srv.name in spoils and since <= i < until:
                        spoils[srv.name](rep)
                        rep = _taken(rep)
                        assert rep.get(INGEST_KEY) or srv.name in ("odd", "even"), srv.name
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


def _junk(path, field, at=0):
    def do(rep):
        rec = _at(rep, path)[at]
        rec[field] = 5 if isinstance(rec[field], (dict, list)) else JUNK
    return do


def _huge(path, field, at=0):
    return lambda rep: _at(rep, path)[at].update({field: 10**400})


def _spoils(case, n=0, at=0, skip=()) -> dict:
    """Каждое поле записи по очереди: значение не того вида (где прием его проверяет) и число вне диапазона."""
    make, path, _kinds = CASES[case]
    fields = [f for f in _at(make(1766570400, n), path)[at] if f not in skip]
    out = {f"huge-{f}": _huge(path, f, at) for f in fields}
    for f in fields:
        probe = make(1766570400, n)
        _junk(path, f, at)(probe)
        if _taken(probe).get(INGEST_KEY):
            out[f"bad-{f}"] = _junk(path, f, at)
    return out


@pytest.mark.parametrize("case", CASES)
async def test_new_trouble_of_an_intact_record_comes_in_time(tmp_path, monkeypatch, case):
    make, _path, kinds = CASES[case]
    spoils = _spoils(case)
    log = await _fleet(tmp_path, monkeypatch, make, spoils, 27)
    assert {e[1] for e in log["web-a"]} == set(kinds.split()) and not any(e[2] for e in log["web-a"])
    assert {n: log.get(n) for n in spoils if log.get(n) != log["web-a"]} == {}


@pytest.mark.parametrize("case", CASES)
async def test_record_in_trouble_neither_closes_nor_repeats(tmp_path, monkeypatch, case):
    """Поле выброшено у той самой записи, о которой алерт: ни отбоя, ни второго алерта (о ней же без имени
    или когда поле вернулось)."""
    spoils = _spoils(case, 1, -1)
    log = await _fleet(tmp_path, monkeypatch, CASES[case][0], spoils, 45, since=BEFORE + 27, until=BEFORE + 37)
    assert {n: log.get(n) for n in spoils if log.get(n) != log["web-a"]} == {}


async def test_backup_alert_depends_only_on_its_own_fields(tmp_path, monkeypatch):
    """Кривое время старта (по нему судят дампы) не глушит "бэкап упал" и "бэкап не свежий"."""
    def make(ts, n):
        rep = _dumps(ts, 0)
        rep["backup"] |= {"metric_present": False, "ts_source": "systemd", "service_result": "exit-code" if n else "success",
                          "last_backup_ts": ts - (3 * DAY if n else 3600)}
        return rep

    def spoil(field):
        return lambda rep: rep["backup"].update({field: JUNK})

    spoils = {f"bad-{f}": spoil(f) for f in ("started_ts", "duration_sec", "mode", "schedule")}
    log = await _fleet(tmp_path, monkeypatch, make, spoils, 6)
    assert {e[1] for e in log["web-a"]} == {"backup_failed", "backup_stale"}
    assert {n: log.get(n) for n in spoils if log.get(n) != log["web-a"]} == {}


@pytest.mark.parametrize("case, block", (("units", "oom"), ("expiry", "kube-dates")))
async def test_spoiled_side_block_does_not_silence_the_kind(tmp_path, monkeypatch, case, block):
    """extras.oom и extras.kube-dates лишь уточняют: упавший юнит и истекающий сертификат видны и без них."""
    def bad(value):
        return lambda rep: rep.setdefault("extras", {}).update({block: value})

    spoils = {"bad-ts": bad({"v": 1, "ts": JUNK}), "bad-block": bad("x")}
    log = await _fleet(tmp_path, monkeypatch, CASES[case][0], spoils, 12)
    assert {e[1] for e in log["web-a"]} == {CASES[case][2]}
    assert {n: log.get(n) for n in spoils if log.get(n) != log["web-a"]} == {}


def test_mute_of_a_disk_survives_an_unread_serial():
    block = _taken(_drives(1766570400, 1))["extras"]["disk-health"]
    assert drive_mute.replaced(block, "GONE")
    block["disks"][0][LOST_KEY] = ["serial"]
    assert not drive_mute.replaced(block, "GONE")


@pytest.mark.parametrize("case", EACH)
async def test_alert_of_an_intact_record_closes_as_usual(tmp_path, monkeypatch, case):
    spoils = _spoils(case, skip=EACH[case])
    log = await _fleet(tmp_path, monkeypatch, CASES[case][0], spoils, 8, back=12)
    ours = {"docker_down", "docker_loop", "queue", "unit_loop"}

    def each(name):
        return [e for e in log.get(name, []) if e[1] in ours]

    assert any(e[2] for e in each("web-a"))
    assert {n: each(n) for n in spoils if each(n) != each("web-a")} == {}


# у вида один алерт на сервер (или своя выдержка внутри вида)
WHOLE = [c for c in CASES if c not in EACH and c not in ("brokers", "jobs")]


def _first(spoils):
    return next((v for k, v in spoils.items() if k.startswith("bad-")), next(iter(spoils.values())))


def _each_other(bad, when=0):
    """Порча через отчет."""
    seen = []

    def do(rep):
        seen.append(1)
        if len(seen) % 2 == when:
            bad(rep)
    return do


@pytest.mark.calm
@pytest.mark.parametrize("case", WHOLE)
async def test_neighbour_spoiled_every_other_report_only_delays_the_recovery(tmp_path, monkeypatch, case):
    """Время кривых отчетов в выдержку отбоя не идет, но и накопленного по целым не сбрасывает."""
    make, bad = CASES[case][0], _first(_spoils(case))
    log = await _fleet(tmp_path, monkeypatch, make, {"odd": _each_other(bad), "even": _each_other(bad, 1)}, 27, back=60)
    ends = {n: {e[1]: e[0] for e in log[n] if e[2]} for n in log}
    assert ends["web-a"] and set(ends["odd"]) == set(ends["even"]) == set(ends["web-a"])
    assert all(ends[n][k] >= at for n in ("odd", "even") for k, at in ends["web-a"].items())


@pytest.mark.calm
@pytest.mark.parametrize("case", WHOLE)
async def test_trouble_seen_in_whole_reports_never_closes(tmp_path, monkeypatch, case):
    """Кривая через отчет - сама больная запись: в целых отчетах беда видна, отбоя нет."""
    make, bad = CASES[case][0], _first(_spoils(case, 1, -1))
    log = await _fleet(tmp_path, monkeypatch, make, {"odd": _each_other(bad), "even": _each_other(bad, 1)}, 80, since=BEFORE + 27)
    assert {n: log[n] for n in ("odd", "even") if log[n] != log["web-a"]} == {}


@pytest.mark.calm
@pytest.mark.parametrize("case", ["units", "units-list", "certs", "crons", "docker"])
async def test_neighbour_spoiled_then_source_silent_then_back(tmp_path, monkeypatch, case):
    """Соседняя запись кривая через отчет, потом источник молчит совсем, потом вернулся с той же бедой. Пауза
    выдержки отбоя (<вид>_blind), трое суток молчания и срок agent_blind друг друга не двигают."""
    make, path, _kinds = CASES[case.removesuffix("-list")]
    kinds = set(_kinds.split())
    engine, factory, cfg, _sent = await _env(tmp_path, monkeypatch)
    monkeypatch.setattr(collector, "panel_just_started", lambda now: False)
    t, prev, seen = datetime.now(timezone.utc).replace(minute=0) + timedelta(days=1), {}, 0

    def holds(bad):  # поле, от которого зависит алерт: о нем и скажет agent_blind
        bad(probe := copy.deepcopy(make(int(t.timestamp()), 1)))
        return unobserved.dropped(_taken(probe)) >= kinds

    odd = _each_other(next(v for v in _spoils(case.removesuffix("-list")).values() if holds(v)))

    def gone(rep):
        if case == "units-list":
            rep["extras"]["units"]["units"] = "x"
        elif path[0] == "extras":
            rep["extras"][path[1]] = "x"
        else:
            _at(rep, path[:-1])[path[-1]] = "x"

    async def run(ticks, n, step=STEP, spoil=None, stop=None):
        """События: (сколько минут прошло, вид, отбой, текст)"""
        nonlocal t, prev, seen
        out, start = [], t
        for i in range(ticks):
            t += timedelta(minutes=step)
            ts = int(t.timestamp())
            rep = {"uptime_seconds": 100000, "agent_version": "2.90", "clock_unix": ts,
                   **copy.deepcopy(make(ts, i + 1 + 200 * n if n else 0))}
            if spoil:
                spoil(rep)
            rep = _taken(rep)
            uncollected.carry(prev, rep, ts)
            prev = rep = uncollected.note(rep, ts)
            async with factory() as s:
                srv = (await s.scalars(select(Server))).one()
                srv.last_seen, srv.last_report = t, rep
                await s.commit()
            await collector.evaluate_servers(factory, cfg, t)
            async with factory() as s:
                for e in await s.scalars(select(AlertEvent).where(AlertEvent.id > seen).order_by(AlertEvent.id)):
                    seen = e.id
                    out.append((int((t - start).total_seconds() // 60), e.kind, e.recovery, e.text))
            if stop and stop <= {e[1] for e in out}:
                break
        return out

    async def marks():
        async with factory() as s:
            st = (await s.scalars(select(Server))).one().alert_state or {}
        return {k: v for k, v in st.items() if v and (k in kinds or k.endswith("_blind") or k == unobserved.SINCE)}

    try:
        assert await run(BEFORE, 0) == []
        first = await run(40, 1)
        opened = {e[1]: e[0] for e in first if not e[2]}
        assert set(opened) == kinds, first
        # сосед кривой через отчет: о паузе одно сообщение, по самой беде ничего
        got = await run(60, 2, spoil=odd)
        assert [(e[1], e[2]) for e in got] == [("agent_blind", False)], got
        # источник молчит совсем: 70 часов тишины, дальше закрыт молча, и только он
        assert await run(70, 3, 60, gone) == []
        late = await run(8, 3, 60, gone)
        assert {e[1] for e in late} == kinds and len(late) == len(kinds) and all("источник молчит" in e[3] for e in late), late
        assert await run(30, 3, 60, gone) == []
        left = await marks()
        assert set(left) == {"agent_blind"}, left
        # вернулся с бедой: новая тревога за обычное время
        back = await run(40, 4)
        assert {e[1] for e in back if not e[2]} == kinds and [e[1] for e in back if e[2]] == ["agent_blind"], back
        assert all(e[0] <= opened[e[1]] + STEP for e in back if not e[2]), (opened, back)
        done = await run(60, 0) + await run(24, 0, 60) + await run(12, 0)  # перезапуски считаются за сутки
        assert sorted(e[1] for e in done) == sorted(kinds) and all(e[2] for e in done), done
        assert await marks() == {}
    finally:
        await engine.dispose()


async def test_rotation_alert_of_silent_repositories_ends_after_three_days(tmp_path, monkeypatch):
    from tests.test_alert_repeat import _tick
    from tests.test_unobserved import _bsrv

    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        t = datetime.now(timezone.utc) + timedelta(days=1)

        async def hours(n, **kw):
            nonlocal t
            for _ in range(n):
                t += timedelta(hours=1)
                rep = _bsrv(int(t.timestamp()), False)
                rep["backup_server"]["repos"] = "x"
                await _tick(factory, cfg, t, _taken(rep), **kw)
            async with factory() as s:
                st = (await s.scalars(select(Server))).one().alert_state or {}
                return [e.text for e in await s.scalars(select(AlertEvent).where(AlertEvent.kind == "backup_rotation"))], st

        await hours(1, state={"rotation_stale": 1})
        texts, st = await hours(70)
        assert not texts and st["rotation_stale"]
        texts, st = await hours(5)
        assert len(texts) == 1 and "источник молчит" in texts[0] and not st["rotation_stale"] and not st.get("rotation_unseen")
        assert not [m for m in sent if getattr(m, "kind", "") == "backup_rotation"]
    finally:
        await engine.dispose()


async def _post(client, ah, rep):
    r = await client.post("/api/agent/report", headers={**ah, "Content-Type": "application/json"}, content=json.dumps(rep))
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("case, field, value", (("pods", "phase", JUNK), ("expiry", "where", JUNK), ("expiry", "expires", 10**400)),
                         ids=("pods-kind", "expiry-kind", "expiry-range"))
async def test_reports_taken_by_the_panel_open_the_alert_of_an_intact_record(client, auth_headers, monkeypatch, case, field, value):
    """То же через настоящий прием отчета и сборщик."""
    from app.config import Settings

    make, path, kind = CASES[case]
    async def send(cfg, text, parse_mode=None):
        return []

    monkeypatch.setattr("app.alerts.send_alert", send)
    monkeypatch.setattr(collector, "panel_just_started", lambda now: False)
    sid, ah = await _server(client, auth_headers, "node-a")
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    t, levels = datetime.now(timezone.utc) + timedelta(days=1), []  # не новый сервер
    for i in range(8):
        t += timedelta(minutes=STEP)
        rep = _report(clock_unix=int(t.timestamp()), uptime_seconds=100000, **make(int(t.timestamp()), i))
        _at(rep, path)[0][field] = value
        await _post(client, ah, rep)
        async with factory() as s:
            srv = await s.get(Server, sid)
            assert srv.last_report[INGEST_KEY] == [f"{'.'.join(path)}.{field}"]
            srv.last_seen = t
            await s.commit()
        await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), t)
        async with factory() as s:
            levels.append((await s.get(Server, sid)).alert_state.get(kind, 0))
    assert [lvl > 0 for lvl in levels] == [False] * 4 + [True] * 4, levels


async def test_out_of_range_and_too_deep_values_are_named(client, auth_headers):
    sid, ah = await _server(client, auth_headers, "node-a")
    deep = []
    for _ in range(80):
        deep = [deep]
    ok = _docker(1766570400, 0)
    rep = _report(cpu_temp=1e300, load=[1.0, 2.0, 3.0], psi={"mem_full_60": 1},
                  kube_expiry=[{"kind": "a", "where": "b", "expires": 1766570400}, {"kind": "c", "where": "d", "expires": 10**400}],
                  extras={"backup-server": {"v": 1, "ts": 1766570400, "repos": {"web-a": {"check_ts": 10**400}}}}, **ok)
    rep["docker"]["containers"][1]["restarts"] = -10**400
    rep["docker"]["containers"][2]["state"] = deep
    body = json.dumps(rep).replace('"mem_full_60": 1', '"mem_full_60": NaN')
    r = await client.post("/api/agent/report", headers={**ah, "Content-Type": "application/json"}, content=body)
    assert r.status_code == 200, r.text
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        got = (await s.get(Server, sid)).last_report
    assert got[INGEST_KEY] == ["cpu_temp", "docker.containers.restarts", "docker.containers.state",
                               "extras.backup-server.repos.check_ts", "kube_expiry.expires", "psi.mem_full_60"]
    assert [unobserved.lost(c) for c in got["docker"]["containers"]] == [set(), {"restarts"}, {"state"}, set()]
    assert unobserved.lost(got["kube_expiry"][1]) == {"expires"} and "nulled" not in got
    assert unobserved.lost(got["extras"]["backup-server"]["repos"]["web-a"]) == {"check_ts"}


async def test_marks_sent_by_the_node_are_removed(client, auth_headers):
    """Отметку о выброшенном ставит только прием: присланная самой нодой прятала бы беду молча."""
    sid, ah = await _server(client, auth_headers, "node-a")
    ts = int(datetime.now(timezone.utc).timestamp())
    rep = _report(**_docker(ts, 1), **_pods(ts, 1), **_failed_units(ts, 1))
    recs = [*rep["docker"]["containers"], *rep["kube"]["pods"], *rep["extras"]["units"]["units"], rep["docker"], rep["extras"]]
    for x in recs:
        x[LOST_KEY] = ["*", "state", "since", "phase"]
    rep["extras"]["own"] = [{"a": {"b": [{LOST_KEY: ["x"], "c": 1}]}}]
    rep["docker"]["containers"][0]["state"] = JUNK
    await _post(client, ah, rep)
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        got = (await s.get(Server, sid)).last_report
    assert got[INGEST_KEY] == ["docker.containers.state"]
    assert got["docker"]["containers"][0].pop(LOST_KEY) == ["state"]
    assert LOST_KEY not in json.dumps(got) and got["extras"]["own"] == [{"a": {"b": [{"c": 1}]}}]


async def test_unknown_blocks_do_not_push_out_what_alerts_need(client, auth_headers):
    sid, ah = await _server(client, auth_headers, "node-a")
    rep = _report(extras={f"a{i:03d}": {"ts": JUNK} for i in range(400)}, services=[{"kind": JUNK, "source": "container mq"}])
    await _post(client, ah, rep)
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        got = (await s.get(Server, sid)).last_report
    assert got[INGEST_KEY][0] == "services.kind" and len(got[INGEST_KEY]) == 1 + unobserved.UNKNOWN_MAX
    assert "queue" in unobserved.kinds(got)


def test_every_known_path_fits_the_list():
    junk = [f"extras.units.x{i}" for i in range(400)] + [f"docker.x{i}" for i in range(400)] + [f"extras.a{i}.ts" for i in range(400)]
    left = unobserved.keep([*junk, *unobserved._BY_PATH])
    assert set(unobserved._BY_PATH) <= set(left) and len(left) <= INGEST_MAX
