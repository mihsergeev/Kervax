"""Стадии планировщика проходят весь парк за раз: кривой отчет одной ноды останавливал стадию для
всех, каждый тик. Теперь такая нода пропускается, ее имя - в пульсе, ошибка - в журнале раз в 10 минут."""
import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import (autoban, changes, collector, disk_forecast, disk_wear, gitlab, heartbeat, open_ports,
                 report_data, software, timeline, webfiles)
from app.models import BackupCommand, Check, Server, ServerEvent, ServerPackages

NOW = datetime.now(timezone.utc).replace(microsecond=0)
TS = int(NOW.timestamp())


@pytest.fixture
async def factory(client):
    heartbeat.reset()
    report_data._logged.clear()
    for mod in (changes, timeline):
        mod._last_track = None
    for mod in (disk_wear, software):
        mod._last_run = None
    timeline._last_prune = None
    f = client._transport.app.state.session_factory  # noqa: SLF001
    async with f() as s:
        for name in ("node-bad", "node-ok"):  # кривая - первой
            s.add(Server(name=name, token_hash=name, enabled=True, last_seen=NOW, agent_version="2.99",
                         disk_autofix=True))
        await s.commit()
    yield f
    heartbeat.reset()


async def _set(f, good: dict, bad: dict, **cols):
    async with f() as s:
        for srv in await s.scalars(select(Server)):
            block = bad if srv.name == "node-bad" else good
            srv.last_report = {"agent_version": "2.99", "clock_unix": TS, **block}
            for k, v in cols.items():
                setattr(srv, k, v)
        await s.commit()


async def _get(f) -> dict[str, Server]:
    async with f() as s:
        return {x.name: x for x in await s.scalars(select(Server))}


def _pulse(stage: str) -> str:
    heartbeat.stage_done(stage, True)
    return heartbeat.stage_fail_line()


def _extras(name: str, **kw) -> dict:
    return {"extras": {name: {"v": 1, "ts": TS, **kw}}}


def _raise_for_bad(monkeypatch, mod, name: str):
    """Функция падает на данных кривой ноды: отчет с "bad", сервер node-bad, строка с "bad" внутри"""
    orig = getattr(mod, name)

    def boom(*a, **k):
        for x in a:
            if getattr(x, "name", None) == "node-bad" or (isinstance(x, dict) and "bad" in x) or x == ["bad"]:
                raise KeyError("неожиданное поле")
        return orig(*a, **k)

    monkeypatch.setattr(mod, name, boom)


async def test_changes_skips_the_odd_node_and_does_not_store_it(factory, caplog):
    await _set(factory, _extras("changes", keys=[{"u": "root", "fp": "SHA256:a"}], users=[]),
               _extras("changes", keys=5, users=[]))
    with caplog.at_level(logging.ERROR, logger="kervax.report_data"):
        for i in range(3):
            changes._last_track = None
            await changes.track(factory, NOW + timedelta(minutes=i))
    by = await _get(factory)
    assert by["node-ok"].changes["snap"]["keys"] and by["node-bad"].changes is None
    assert len(caplog.records) == 1 and "node-bad" in caplog.text
    assert _pulse(changes.STAGE) == "1 изменения на сервере (node-bad)"
    # рано: прошлый итог стадии остается, а не гаснет
    await changes.track(factory, NOW + timedelta(minutes=2, seconds=5))
    assert _pulse(changes.STAGE) == "1 изменения на сервере (node-bad)"
    await _set(factory, {}, {})
    changes._last_track = None
    await changes.track(factory, NOW + timedelta(minutes=9))
    assert _pulse(changes.STAGE) == ""


async def test_site_files_disk_wear_and_software(factory):
    root = {"key": "/var/www/a", "path": "/var/www/a", "domains": ["a.example.test"], "files": 3}
    good = {"extras": {**_extras("webfiles", roots=[root], runs=[])["extras"],
                       **_extras("disk-health", disks=[{"serial": "S1", "wear": 5, "poh": 20000}])["extras"]}}
    bad = {"extras": {**_extras("webfiles", roots=[{**root, "domains": 5}], runs=[])["extras"],
                      **_extras("disk-health", disks=5)["extras"]}}
    await _set(factory, good, bad)
    await webfiles.track(factory, NOW)
    assert "node-bad" in _pulse(webfiles.STAGE)
    heartbeat.reset()
    await disk_wear.refresh(factory, NOW, collector.disk_health_block)
    assert "node-bad" in _pulse(disk_wear.STAGE)
    by = await _get(factory)
    assert by["node-ok"].webfiles["roots"] and by["node-ok"].disk_wear["S1"]
    assert not by["node-bad"].webfiles and not by["node-bad"].disk_wear


async def test_software_and_timeline(factory, monkeypatch):
    async with factory() as s:
        for srv in await s.scalars(select(Server)):
            s.add(ServerPackages(server_id=srv.id, items=["bad"] if srv.name == "node-bad" else
                                 [["nginx", "1.27.4-1~jammy"]]))
        await s.commit()
    _raise_for_bad(monkeypatch, software, "host_versions")
    await software.refresh(factory, NOW)
    assert "node-bad" in _pulse(software.STAGE)
    assert (await _get(factory))["node-ok"].sw_host is not None
    heartbeat.reset()
    _raise_for_bad(monkeypatch, timeline, "snapshot")
    for i, os_name in enumerate(("Debian 12", "Debian 13")):
        await _set(factory, {}, {}, os=os_name, last_seen=NOW + timedelta(minutes=2 * i))
        await timeline.track(factory, NOW + timedelta(minutes=2 * i))
    assert "node-bad" in _pulse(timeline.STAGE)
    ok = (await _get(factory))["node-ok"].id
    async with factory() as s:
        assert {e.server_id for e in await s.scalars(select(ServerEvent))} == {ok}


async def test_disk_cleanup_analysis_and_forecast(factory, monkeypatch):
    act = sorted(collector._AUTOFIX_ACTIONS)[0]
    fs = [{"mount": "/", "pct": 97, "size": 100 << 30, "used": 97 << 30}]
    item = {"id": act, "level": "safe", "mount": "/", "free": 50 << 30}
    good = _extras("disk-usage", fs=fs, fix={"allow": [act]}, items=[item])
    await _set(factory, good, {"extras": {"disk-usage": {"v": 1, "ts": "x", "fs": fs, "fix": {"allow": [act]}}}})
    assert await collector.autofix_disks(factory, NOW) == 1
    assert "node-bad" in _pulse("авто-очистка дисков")
    ok = (await _get(factory))["node-ok"].id
    async with factory() as s:
        assert [c.server_id for c in await s.scalars(select(BackupCommand))] == [ok]
    heartbeat.reset()
    monkeypatch.setattr(collector, "disk_analyze_ok", lambda rep: True)
    await collector.request_disk_analysis(factory, NOW)
    assert "node-bad" in _pulse("разбор дисков по прогнозу")
    heartbeat.reset()
    monkeypatch.setattr(disk_forecast, "build", lambda h, rep, now: 1 // 0 if rep["extras"]["disk-usage"]["ts"] == "x" else [])
    await disk_forecast.update_disk_forecasts(factory, NOW)
    assert "node-bad" in _pulse("прогноз дисков")
    assert (await _get(factory))["node-ok"].disk_forecast["ts"] == TS


async def test_server_alerts_shared_part(factory, monkeypatch):
    """Общая часть тика серверных алертов (до оценки каждого сервера) тоже не падает на одной ноде."""
    disks = [{"mount": "/", "total": 100 << 30, "used": 99 << 30}]
    odd = {"disks": disks, "extras": {"backup-server": {"v": 1, "ts": "x"}, "disk-usage": {"v": 1, "ts": "x", "fs": [1]}},
           "backup_server": {"present": True, "repos": []}}
    await _set(factory, {"disks": disks}, odd, alert_state={"cpu_since": NOW.isoformat()})
    _raise_for_bad(monkeypatch, collector, "_disk_fill_sample")
    async with factory() as s:
        servers = list(await s.scalars(select(Server).order_by(Server.id)))
        await collector.fill_history(s, servers, NOW)
        await collector.metric_history(s, servers, NOW)
    assert "node-bad" in _pulse("серверные алерты")


async def test_other_fleet_loops(factory, monkeypatch):
    await _set(factory, _extras("gitlab", items=[]), {"bad": 1, "kube": {"access": True, "failed_jobs": 5}},
               alert_state={"kube_jobs_seen": []}, external_ip="198.51.100.7")
    async with factory() as s:
        servers = list(await s.scalars(select(Server).order_by(Server.id)))
    _raise_for_bad(monkeypatch, gitlab, "instances")
    assert gitlab._needed(servers) == set()
    assert "node-bad" in _pulse(gitlab.STAGE)
    heartbeat.reset()

    await collector.request_job_logs(factory, NOW)
    assert "node-bad" in _pulse("логи упавших Job")
    heartbeat.reset()

    monkeypatch.setattr(collector, "gaps", lambda rep, *a: 1 // 0 if "bad" in rep else [("docker", "нет helper'а")])
    await collector._track_uncovered(factory, NOW)
    assert "node-bad" in _pulse("учёт непокрытого")
    assert (await _get(factory))["node-ok"].alert_state["uncov"]
    heartbeat.reset()

    await _set(factory, {"listen": [{"p": "tcp", "port": 22}]}, {"bad": 1, "listen": [{"p": "tcp", "port": 22}]},
               last_seen=datetime.now(timezone.utc))

    async def scan(srv, *a):
        return 1 // 0 if srv.name == "node-bad" else {"ports": [], "ts": NOW.isoformat()}

    async def no_proxy(s):
        return "", ""

    monkeypatch.setattr(open_ports, "scan_server", scan)
    monkeypatch.setattr(open_ports, "pick_proxy", no_proxy)
    assert await open_ports._scan_due(factory, datetime.now(timezone.utc)) == 1
    assert "node-bad" in _pulse(open_ports.STAGE)
    heartbeat.reset()

    _raise_for_bad(monkeypatch, autoban, "block")
    await autoban.sync_allow(factory, NOW)
    assert "node-bad" in _pulse("белый список автобана")


async def test_local_checks_are_rebound_without_the_odd_node(factory, monkeypatch):
    await _set(factory, {"web_services": [{"kind": "nginx", "sites": ["a.example.test"]}]}, {"bad": 1})
    async with factory() as s:
        s.add(Check(name="a", type="http", target="https://a.example.test/", probe_local=True, enabled=True))
        await s.commit()
    _raise_for_bad(monkeypatch, collector.probe_scope, "report_sites")
    await collector.rebind_local_probes(factory)
    assert "node-bad" in _pulse("привязка локальных проверок")
    async with factory() as s:
        assert (await s.scalar(select(Check))).probe_server_id == (await _get(factory))["node-ok"].id


async def test_database_error_is_not_swallowed(factory):
    """После ошибки базы транзакция сломана: стадия падает целиком, а не пишет обрывки."""
    from sqlalchemy.exc import OperationalError
    with pytest.raises(OperationalError), report_data.apart(None, "x"):
        raise OperationalError("select 1", {}, Exception("gone"))


def test_pulse_names_first_five():
    heartbeat.reset()
    for i in range(8):
        heartbeat.stage_skipped("x", f"n{i}")
        heartbeat.stage_skipped("x", f"n{i}")
    heartbeat.stage_done("x", True)
    assert heartbeat.stage_fail_line() == "1 x (n0, n1, n2, n3, n4 и еще 3)"
    heartbeat.stage_skipped("x", "n9")  # следующий тик считает заново
    heartbeat.stage_done("x", True)
    assert heartbeat.stage_fail_line() == "2 x (n9)"
    heartbeat.reset()
