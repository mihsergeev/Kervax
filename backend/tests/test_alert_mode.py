"""Режимы алертов сервера (app/alert_mode.py): "только аварии" пропускает короткий белый список, отбой
уходит только о том, о чем был алерт, смена режима не дает ни залпа, ни потерянных отбоев."""
import copy
import importlib.util
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from app import (
    alert_delivery, alert_mode, alert_recheck, alerts, autoban, backup, collector, dev_mode, mem_starve, mute_watch,
    oom, request_watch, settings_store, tg_bot, tg_buttons,
)
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import AlertEvent, AutobanBan, Check, MaintenanceWindow, Server, TgAlert
from tests.pg_schema import fresh

T0 = datetime(2026, 12, 18, 9, tzinfo=timezone.utc)
GB = 1024**3


# --- что считается аварией ---

def test_white_list_covers_known_kinds_only():
    """В белом списке только существующие виды, и только они могут прийти: новый вид молчит сам."""
    kinds = set(settings_store.SERVER_ALERT_KINDS) | set(mute_watch.PROBLEM_KINDS)
    assert alert_mode.CRITICAL_KINDS <= kinds
    worst = {"res": "thrash", "host": True}
    assert {k for k in kinds | {"brand_new_kind"} if alert_mode.loud(k, 3, worst)} == alert_mode.CRITICAL_KINDS
    assert alert_mode.CRITICAL_KINDS.isdisjoint(dev_mode.APP)


@pytest.mark.parametrize("kind, level, ctx, comes", [
    ("offline", 2, {}, True),
    ("disk", 3, {}, True), ("disk", 2, {"fast": True}, False), ("disk", 1, {}, False),
    ("inode", 3, {}, True), ("inode", 2, {}, False),
    ("disk_health", 3, {}, True), ("disk_health", 2, {}, False),
    ("pressure", 2, {"res": "thrash"}, True), ("pressure", 2, {"res": "dstate"}, False), ("pressure", 1, {"res": "io"}, False),
    ("oom", 2, {"host": True}, True), ("oom", 2, {"host": False}, False), ("oom", 2, {}, False),
    ("mem", 2, {}, False), ("cpu", 2, {}, False), ("docker_sock", 2, {}, False), ("docker_risk", 3, {}, False),
    ("docker_down", 2, {}, False), ("backup_failed", 3, {}, False), ("web_cert", 3, {}, False), ("units", 3, {}, False),
    ("kube_node", 3, {}, False), ("reboot", 1, {}, False), ("access_change", 2, {}, False), ("temp", 2, {}, False),
])
def test_what_is_an_outage(kind, level, ctx, comes):
    assert alert_mode.loud(kind, level, ctx) is comes
    assert alert_mode.quiet("critical", kind, level, ctx) is not comes
    assert not alert_mode.quiet("prod", kind, level, ctx)


def test_second_dead_disk_is_news_but_growing_errors_are_not():
    items = [(3, "raid:md0", ""), (3, "dead:B", "диск sdb не отвечает"), (1, "crc:C", "диск sdc: CRC")]
    assert alert_mode.loud("disk_health", 3, {"items": items, "_news": True, "fresh": {"dead:B"}})
    assert not alert_mode.loud("disk_health", 3, {"items": items, "_news": True, "fresh": {"crc:C"}})


# --- сборщик по тикам ---

class Node:
    """Один сервер: его отчет собирается из полей, сборщик идет по тикам."""

    def __init__(self, factory, sent):
        self.factory, self.sent, self.at = factory, sent, T0
        self.cfg = Settings(alert_webhook="http://hook")
        self.disk, self.online, self.ps, self.kills, self.unit, self.oom = 40, True, {}, [], False, True
        self.raid, self.disks, self.loops, self.queue = 2, [], 0, 0
        self.docker = "running"
        self.psi: dict = {}
        self.mounts: dict[str, int] = {}  # еще разделы: точка монтирования -> %
        self.inodes = 0
        self.spins = 0  # счетчик перезапусков юнита app-loop.service

    def report(self) -> dict:
        ts = int(self.at.timestamp())
        units = [{"unit": "app-worker.service", "type": "simple", "result": "exit-code", "status": 1, "since": ts - 600,
                  "log": ["app-worker.service: Main process exited, code=exited, status=1/FAILURE"]}] if self.unit else []
        extras = {
            "units": {"v": 1, "ts": ts - 30, "units": units, "fix": True,
                      "restarting": [{"unit": "app-loop.service", "n": self.spins}] if self.spins else []},
            "disk-health": {"v": 1, "ts": ts - 30, "disks": self.disks,
                            "raid": [{"dev": "md0", "level": "raid1", "total": 2, "active": self.raid, "state": "active"}]},
        }
        if self.oom:
            extras["oom"] = {"v": 1, "ts": ts - 5, "kills": copy.deepcopy(self.kills), "units": []}
        return {
            "clock_unix": ts, "agent_version": "2.90.0", "disks": [
                {"mount": m, "used": u, "total": 100, "inodes": 1000, "inodes_used": self.inodes * 10}
                for m, u in {"/": self.disk, **self.mounts}.items()],
            "mem_total": 8 * GB, "mem_used": 4 * GB, "swap_total": 0, "extras": extras, **self.psi,
            "docker": {"access": True, "containers": [{"name": "app", "state": self.docker, "restarts": 0,
                                                       "policy": "unless-stopped", "compose": {}}]},
            "services": [{"kind": "rabbitmq", "source": "rabbitmq", "queues": [{"name": "jobs", "vhost": "/", "ready": self.queue}]}],
        }

    def kill(self, kind: str, name: str = "java", **extra) -> None:
        ts = self.at.timestamp() - 120
        self.kills.append({"ts": ts, "kind": kind, "pid": int(ts) % 100000, "name": name, "uid": 1001, "user": "web",
                           "anon": 900000, "memcg": "/docker/" + "ab" * 32 if kind == "memcg" else "/system.slice/app.service",
                           "top": [], "mem": {"limit": 262144} if kind == "memcg" else {"ram": 8388068, "swap_total": 0},
                           **extra})

    async def tick(self, minutes: int = 3, **fields) -> list[str]:
        """Один проход. Возвращает, что ушло."""
        self.at += timedelta(minutes=minutes)
        start = len(self.sent)
        async with self.factory() as s:
            srv = await s.get(Server, 1)
            if self.online:
                srv.last_seen, srv.last_report = self.at, self.report()
            for k, v in fields.items():
                setattr(srv, k, v)
            await s.commit()
        await collector.evaluate_servers(self.factory, self.cfg, self.at)
        async with self.factory() as s:
            dcfg = await settings_store.get_alert_config(s, self.cfg)
        await alert_delivery.drain(self.factory, dcfg, self.at)
        return self.sent[start:]

    async def run(self, minutes: int, **fields) -> list[str]:
        out = await self.tick(**fields)
        for _ in range(minutes // 3):
            out += await self.tick()
        return out

    async def state(self) -> dict:
        async with self.factory() as s:
            return dict((await s.get(Server, 1)).alert_state or {})


@pytest.fixture
async def node(tmp_path, monkeypatch):
    pg = os.getenv("KERVAX_TEST_PG", "")
    engine, factory = create_engine_and_factory(pg or f"sqlite+aiosqlite:///{(tmp_path / 'k.db').as_posix()}")
    async with engine.begin() as conn:
        if pg:
            await fresh(conn)
        else:
            await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        s.add(Server(
            name="web-a", token_hash="x", enabled=True, backup_not_required=True, last_seen=T0,
            cpu_alert_percent=0, mem_alert_percent=0, disk_warn_percent=80, disk_alert_percent=88, disk_crit_percent=95,
            alert_sustain_seconds=0, offline_after_seconds=120, queue_alert_depth=100,
            created_at=T0 - timedelta(days=10), first_report_at=T0 - timedelta(days=10)))
        await s.commit()
    sent: list[str] = []

    async def send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    async def nobody(*_a, **_kw):
        return None

    monkeypatch.setattr("app.alerts.send_alert", send)
    monkeypatch.setattr("app.liveness.check", nobody)
    monkeypatch.setattr(collector, "_PANEL_STARTED", T0 - timedelta(days=1))  # часы теста свои
    yield Node(factory, sent)
    await engine.dispose()


async def test_noise_from_the_request_is_silent_and_outages_come(node):
    """Поток, из-за которого режим просили (OOM контейнера в своем лимите), молчит; кончилась память
    хоста - приходит сразу, промолчанный OOM контейнера ее не задерживает."""
    await node.run(6, alert_mode="critical")
    node.kill("memcg")
    node.unit, node.docker = True, "exited"
    assert await node.run(60) == []
    st = await node.state()
    assert st["units"] and st["docker"]["app"]["alerted_down"]  # записано, как будто ушло
    node.kill("memcg")
    assert await node.run(3) == []
    node.kill("global")
    got = await node.run(6)
    assert len(got) == 1 and "web-a" in got[0], got
    node.online = False
    got = await node.run(21)
    assert len(got) == 1 and "Не на связи" in got[0], got
    node.online = True
    got = await node.run(6)
    assert len(got) == 1 and "✅" in got[0], got


async def test_counter_without_helper_is_silent(node):
    """Без журнала ядра не видно, чья память кончилась: счетчик молчит."""
    node.oom = False
    await node.run(3, alert_mode="critical")
    assert await node.run(9, oom_total=5, oom_victim="java") == []
    assert await node.run(9, alert_mode="prod") == []
    assert len(await node.run(9, oom_total=6)) == 1


async def test_disk_warns_silently_and_alerts_at_critical(node):
    await node.run(3, alert_mode="critical")
    node.disk = 90
    assert await node.run(60) == []
    node.disk = 97
    got = await node.run(6)
    assert len(got) == 1 and "97%" in got[0], got
    assert not [k for k in await node.state() if k.startswith(alert_mode.MARK)]
    node.disk = 40
    got = await node.run(120)
    assert len(got) == 1 and "✅" in got[0], got


async def test_silent_problem_recovers_silently(node):
    await node.run(3, alert_mode="critical")
    node.disk, node.unit, node.docker = 90, True, "exited"
    assert await node.run(60) == []
    node.disk, node.unit, node.docker = 40, False, "running"
    assert await node.run(150) == []
    st = await node.state()
    assert not st.get("disk") and not st.get("units") and not [k for k in st if k.startswith(alert_mode.MARK)]


@pytest.mark.parametrize("quiet_mode", ["critical", "dev"])
async def test_back_to_prod_without_a_burst(node, quiet_mode):
    """Старое после возврата на прод не приходит, и отбоя о нем нет; следующая такая же беда - новая."""
    await node.run(3, alert_mode=quiet_mode)
    node.unit, node.docker, node.queue = True, "exited", 500
    assert await node.run(60) == []
    assert await node.run(60, alert_mode="prod") == []
    node.unit, node.docker, node.queue = False, "running", 0
    assert await node.run(90) == []
    node.unit, node.docker, node.queue = True, "exited", 500
    got = "\n".join(await node.run(30))
    assert "app-worker" in got and "app" in got and "jobs" in got, got
    node.unit, node.docker, node.queue = False, "running", 0
    got = await node.run(90)
    assert sum(x.count("✅") for x in got) >= 3, got


@pytest.mark.parametrize("quiet_mode", ["critical", "dev"])
async def test_recovery_of_announced_survives_the_switch(node, quiet_mode):
    """О беде сказали на проде - отбой придет и в тихом режиме."""
    node.unit, node.docker, node.queue, node.disk = True, "exited", 500, 90
    said = "\n".join(await node.run(60))
    assert "app-worker" in said and "jobs" in said and "90%" in said, said
    assert await node.run(30, alert_mode=quiet_mode) == []
    node.unit, node.docker, node.queue, node.disk = False, "running", 0, 40
    got = "\n".join(await node.run(150))
    assert got.count("✅") >= 4, got


async def test_outage_after_silent_warning_in_prod_too(node):
    """Промолчали о 90%, вернули на прод, стало 97% - обычный алерт и обычный отбой."""
    await node.run(3, alert_mode="critical")
    node.disk = 90
    await node.run(60)
    assert await node.run(6, alert_mode="prod") == []
    node.disk = 97
    assert len(await node.run(6)) == 1
    node.disk = 40
    assert len(await node.run(120)) == 1


async def test_raid_failure_comes_and_disk_errors_do_not(node):
    await node.run(3, alert_mode="critical")
    grow = {"dev": "sdc", "serial": "C1", "ok": True, "health": "PASSED", "grow": {"crc": 5}}
    node.disks = [{**grow, "grow": {"realloc": 3, "pending": 3}}]
    assert await node.run(30) == []
    node.raid = 1
    got = await node.run(6)
    assert len(got) == 1 and "md0" in got[0], got
    node.disks = [*node.disks, {**grow, "dev": "sdd", "serial": "D1"}]  # растут ошибки еще у одного
    assert await node.run(30) == []
    node.disks = [*node.disks, {"dev": "sde", "serial": "E1", "ok": False, "err": "dead"}]
    got = await node.run(6)
    assert len(got) == 1 and "sde" in got[0], got
    node.raid, node.disks = 2, []
    got = await node.run(60)
    assert len(got) == 1 and "✅" in got[0], got


_STUCK = {"dstate": {"stuck": [{"comm": "nfsd", "pid": 7, "sec": 900}]}, "psi": {"io_full_60": 0.1}}
_THRASH = {"mem_used": int(7.95 * GB), "majflt": 9000.0,
           "psi": {"mem_some_10": 90.0, "mem_some_60": 90.0, "mem_full_10": 80.0, "mem_full_60": 80.0}}


@pytest.mark.parametrize("announced", [False, True])
async def test_host_out_of_memory_after_stuck_processes(node, announced):
    """Зависшие процессы того же уровня, что и кончившаяся память: молчание о них (или прежний алерт
    на проде) не прячет аварию."""
    if not announced:
        await node.run(3, alert_mode="critical")
    node.psi = {**_STUCK}
    assert bool(await node.run(30)) is announced
    assert (await node.state()).get("pressure"), "зависшие процессы должны быть видны панели"
    assert await node.run(3, alert_mode="critical") == []
    node.psi = {**_STUCK, **_THRASH}
    got = await node.run(12)
    assert len(got) == 1 and "памят" in got[0].lower(), got


async def test_delivery_failure_keeps_silence_and_retries_outage(node, monkeypatch):
    """Прием в очередь упал: авария повторится, промолчанное останется промолчанным."""
    await node.run(3, alert_mode="critical")
    node.unit, node.disk = True, 97
    real = alerts.dispatch

    async def broken(*_a, **_kw):
        return False

    monkeypatch.setattr("app.alerts.dispatch", broken)
    assert await node.run(3) == []
    monkeypatch.setattr("app.alerts.dispatch", real)
    got = await node.run(6)
    assert len(got) == 1 and "97%" in got[0], got
    node.unit, node.disk = False, 40
    got = await node.run(150)
    assert len(got) == 1 and "app-worker" not in got[0], got


async def test_queued_noise_is_cancelled_by_the_switch(node):
    """Сервер перевели в режим, пока сообщение ждало очереди: шум не уходит, авария и отбой уходят."""
    async with node.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_mode = "critical"

        def msg(kind, critical=False):
            m = alerts.Msg("x", "servers", "", kind=kind, ref="srv:1")
            m.notice = {"source_id": 1, **({"critical": True} if critical else {})}
            return m

        async def goes(m, phase="fire"):
            row = {"phase": phase, "level": 2, "payload": {}}
            return await alert_delivery._source_policy(s, row, m, T0)

        assert await goes(msg("docker_sock")) is False
        assert await goes(msg("disk")) is False
        assert await goes(msg("disk", critical=True)) is True
        assert await goes(msg("offline")) is True
        assert await goes(msg("docker_sock"), "recovery") is True
        srv.alert_mode = "prod"
        assert await goes(msg("docker_sock")) is True


async def test_repeats_only_for_outages(node):
    async with node.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_mode, srv.alert_state = "critical", {"disk": 2, "offline": 2, "docker_sock": 2}
        await s.commit()
    hot = alerts.Msg("x", "servers", "", kind="disk", ref="srv:1")
    hot.notice = {"critical": True}
    ids = await tg_buttons.prepare(node.factory, [
        hot, alerts.Msg("x", "servers", "", kind="disk", ref="srv:1"),
        alerts.Msg("x", "servers", "", kind="docker_sock", ref="srv:1"),
        alerts.Msg("x", "servers", "", kind="offline", ref="srv:1")])
    async with node.factory() as s:
        got = [await tg_bot._still_wanted(s, await s.get(TgAlert, ids[i]), T0) for i in range(4)]
    assert got == [True, False, False, True]


# --- сводки, /status, обслуживание ---

async def test_bot_status_and_mutes(node):
    async with node.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_mode, srv.alert_state = "critical", {"disk": 3, "units": 2}
        await s.commit()
        text = await tg_bot.status_text(s, None, T0)
        assert "🔕 " + tg_bot._label("units") in text and "🔕 " + tg_bot._label("disk") not in text
        assert "только аварии" in await tg_bot.mutes_text(s, None, T0, "UTC")


async def test_maintenance_check_names_only_outages(node, monkeypatch):
    async with node.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_mode, srv.last_seen, srv.alert_state = "critical", T0, {"units": 2, "cpu_since": T0.isoformat()}
        s.add(MaintenanceWindow(title="Плановое", server_ids=[1], check_ids=[], verify=True,
                                starts_at=T0 - timedelta(hours=2), ends_at=T0 - timedelta(minutes=30)))
        await s.commit()
    await collector.maintenance_tick(node.factory, node.cfg, T0)
    assert len(node.sent) == 1 and "web-a" not in node.sent[0], node.sent


async def test_autoban_digest_and_request_flood(node):
    async with node.factory() as s:
        (await s.get(Server, 1)).alert_mode = "critical"
        s.add(AutobanBan(server_id=1, ip="192.0.2.10", since=T0 - timedelta(hours=2), until=T0 + timedelta(hours=9), watch=False, digested=False))
        await s.commit()
        assert request_watch._silenced([await s.get(Server, 1)], T0)
        assert not request_watch._silenced([Server(name="b", alert_mode="dev")], T0)
    at = T0.replace(hour=20)
    assert not await autoban.send_digest(node.factory, node.cfg, at)
    assert node.sent == []


async def test_site_monitor_on_a_quiet_server_still_alerts(node):
    """Режим сервера не касается мониторов сайтов, даже привязанных к нему."""
    m = alerts.Msg("x", "sites", "", kind="down", ref="chk:1")
    async with node.factory() as s:
        (await s.get(Server, 1)).alert_mode = "critical"
        s.add(Check(name="site", type="http", target="site.example.test", parent_server_id=1))
        await s.commit()
        assert await alert_delivery._source_policy(s, {"phase": "fire", "level": 2, "payload": {}}, m, T0) is True


# --- панель ---

def test_panel_marks_everything_but_outages():
    probs = [{"kind": "docker_risk", "level": 3}, {"kind": "oom", "level": 2, "host": False}, {"kind": "oom", "level": 2, "host": True},
             {"kind": "disk_health", "level": 2}, {"kind": "disk_health", "level": 3}, {"kind": "pressure", "level": 2, "res": "thrash"},
             {"kind": "report_data", "level": 2}]
    alert_mode.mark(Server(alert_mode="critical"), probs)
    assert [bool(p.get("dev")) for p in probs] == [True, True, False, True, False, False, False]
    alert_mode.mark(Server(alert_mode="prod"), fresh := [{"kind": "docker_risk", "level": 3}])
    assert "dev" not in fresh[0]


async def test_mode_api_audit_and_old_clients(client, auth_headers):
    sid = (await client.post("/api/servers", json={"name": "web-9"}, headers=auth_headers)).json()["server"]["id"]

    async def put(**body):
        r = await client.patch(f"/api/servers/{sid}", json=body, headers=auth_headers)
        assert r.status_code == 200, r.text
        return r.json()["alert_mode"], r.json()["is_dev"]

    assert await put(name="web-9") == ("prod", False)
    assert await put(alert_mode="critical") == ("critical", False)
    # старый клиент присылает форму целиком: is_dev=false, который он видел, режим не меняет
    assert await put(is_dev=False) == ("critical", False)
    assert await put(is_dev=True) == ("dev", True)
    assert await put(is_dev=False) == ("prod", False)
    assert await put(alert_mode="critical", is_dev=True) == ("critical", False)
    assert await put(alert_mode=None, is_dev=None) == ("critical", False)
    assert await put(alert_mode="prod") == ("prod", False)
    r = await client.patch(f"/api/servers/{sid}", json={"alert_mode": "loud"}, headers=auth_headers)
    assert r.status_code == 422
    acts = [a["action"] for a in (await client.get("/api/audit", headers=auth_headers)).json()
            if a["target"] == "web-9" and a["action"].startswith(("server_dev", "server_critical"))]
    assert acts[::-1] == ["server_critical_on", "server_dev_on", "server_dev_off", "server_critical_on", "server_critical_off"]


def test_old_backup_file_keeps_dev_servers():
    assert backup._deserialize({"name": "a", "is_dev": True}, Server)["alert_mode"] == "dev"
    assert "alert_mode" not in backup._deserialize({"name": "a", "is_dev": False}, Server)
    assert backup._deserialize({"name": "a", "alert_mode": "critical"}, Server)["alert_mode"] == "critical"


def test_oom_host_flag():
    now = T0
    ts = now.timestamp()
    kill = {"ts": ts - 200, "kind": "memcg", "pid": 1, "name": "java", "uid": 0, "user": "root", "anon": 1,
            "memcg": "/docker/" + "ab" * 32, "top": [], "mem": {"limit": 262144}}
    rep = {"clock_unix": ts, "extras": {"oom": {"v": 1, "ts": ts - 5, "kills": [kill], "units": []}}}
    s = Server(name="a", last_report=rep, oom_total=1, alert_mutes=[])
    st = {"oom_end": ts - 3600, "oom_seen": 0}
    fire, done, _ = oom.alert_step(s, st, rep, now, timezone.utc)
    assert fire is not None and done["oom_host"] is False and oom.problem_on_host(s, now) is False
    fire, _done, upd = oom.alert_step(s, st, rep, now, timezone.utc, host_only=True)
    assert fire is None and upd["oom_end"] == ts - 200  # учтен молча: после возврата на прод не придет
    # отложенное до конца часа с прода тоже не всплывает
    fire, _done, upd = oom.alert_step(s, {**st, "oom_end": ts, "oom_held": ["c5"]}, rep, now, timezone.utc, host_only=True)
    assert fire is None and upd["oom_held"] == []


# --- миграция ---

def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0160_alert_mode.py"
    spec = importlib.util.spec_from_file_location("m0160", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_migration_kinds_match_dev_mode():
    assert set(_migration()._APP) | {"docker_down", "docker_loop", "unit_loop", "queue", "kube_job"} == dev_mode.APP


def _check_migration(conn) -> None:
    def step(name: str) -> None:
        with Operations.context(MigrationContext.configure(conn)):
            getattr(_migration(), name)()

    state = {"units": 2, "disk": 2, "docker": {"app": {"alerted_down": True}, "ok": {"alerted_down": False}},
             "unit_loops": {"w.service": {"alerted": True}}, "queues": {"q|//jobs": True, "q|//ok": False}}
    add = sa.text("INSERT INTO servers (id, name, is_dev, alert_state) VALUES (:i, :n, :d, :s)")
    for i, n, d, s in ((1, "prod-a", False, state), (2, "dev-a", True, state), (3, "dev-b", True, None)):
        conn.execute(add, {"i": i, "n": n, "d": d, "s": None if s is None else json.dumps(s)})
    step("upgrade")
    rows = {i: (m, json.loads(s) if isinstance(s, str) else s) for i, m, s in conn.execute(
        sa.text("SELECT id, alert_mode, alert_state FROM servers"))}
    assert {i: m for i, (m, _s) in rows.items()} == {1: "prod", 2: "dev", 3: "dev"}
    assert rows[1][1] == state
    assert {k for k in rows[2][1] if k.startswith("mq:")} == {
        "mq:units", "mq:docker_down:app", "mq:unit_loop:w.service", "mq:queue:q|//jobs"}
    assert all(alert_mode.is_open(state, k[3:]) for k in rows[2][1] if k.startswith("mq:"))
    assert "is_dev" not in {c["name"] for c in sa.inspect(conn).get_columns("servers")}
    conn.execute(sa.text("INSERT INTO servers (id, name) VALUES (4, 'new-a')"))
    conn.execute(sa.text("UPDATE servers SET alert_mode = 'critical' WHERE id = 1"))
    step("downgrade")
    back = {i: bool(d) for i, d in conn.execute(sa.text("SELECT id, is_dev FROM servers"))}
    assert back == {1: True, 2: True, 3: True, 4: False}  # "только аварии" -> ближайший тихий режим
    left = [json.loads(s) if isinstance(s, str) else s for s in conn.execute(
        sa.text("SELECT alert_state FROM servers WHERE id IN (1, 2) ORDER BY id")).scalars()]
    assert left == [state, state]  # отметок "mq:" прежняя версия не знает
    step("upgrade")
    assert conn.execute(sa.text("SELECT alert_mode FROM servers WHERE id = 4")).scalar() == "prod"


def test_migration_sqlite():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(sa.text("CREATE TABLE servers (id INTEGER PRIMARY KEY, name VARCHAR(128), "
                             "is_dev BOOLEAN NOT NULL DEFAULT 0, alert_state JSON)"))
        _check_migration(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0160 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0160")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0160")
            await conn.exec_driver_sql("CREATE TABLE servers (id integer PRIMARY KEY, name varchar(128), "
                                       "is_dev boolean NOT NULL DEFAULT false, alert_state json)")
            await conn.run_sync(_check_migration)
            await conn.exec_driver_sql("DROP SCHEMA mig0160 CASCADE")
    finally:
        await eng.dispose()


async def test_history_has_no_silent_events(node):
    """В истории алертов только то, о чем говорили."""
    await node.run(3, alert_mode="critical")
    node.unit, node.docker = True, "exited"
    await node.run(30)
    await node.run(6, alert_mutes=["units"])
    node.unit = False
    await node.run(60)
    async with node.factory() as s:
        assert list(await s.scalars(select(AlertEvent))) == []


# --- находки ревью ---

@pytest.mark.parametrize("kind", ["disk", "disk_health", "pressure", "oom"])
async def test_outage_on_many_servers_is_repeated(node, kind):
    """Авария сразу на трех серверах уходит одним сообщением: повторы и эскалация идут и о нем."""
    async with node.factory() as s:
        (await s.get(Server, 1)).alert_mode = "critical"
        s.add_all([Server(name=f"web-{x}", token_hash=x, enabled=True, alert_mode="critical") for x in "bc"])
        await s.commit()

    def storm(critical: bool):
        parts = []
        for i, x in enumerate("abc", 1):
            m = collector._server_alert_text(kind, f"web-{x}", "что-то случилось", "http://p/", ref=f"srv:{i}")
            m.notice = {"source_id": i, "critical": critical}
            parts.append(m)
        out = alerts.merge_storm(parts)
        assert len(out) == 1 and len(out[0].parts) == 3
        return out[0]

    ids = await tg_buttons.prepare(node.factory, [storm(True), storm(False)])
    async with node.factory() as s:
        got = [await tg_bot._still_wanted(s, await s.get(TgAlert, ids[i]), T0) for i in range(2)]
    assert got == [True, False]


@pytest.mark.calm
async def test_disk_episode_closes_at_the_critical_threshold(node):
    """97% -> алерт, почистили до 85% -> отбой, через двое суток 98% -> снова алерт."""
    await node.run(3, alert_mode="critical")
    node.disk = 97
    assert len(await node.run(6)) == 1
    node.disk = 93  # гистерезис: ниже порога, но не ниже 92%
    assert await node.run(90) == []
    node.disk = 85
    got = await node.run(90)
    assert len(got) == 1 and "✅" in got[0] and "ниже критичного порога, 85%" in got[0], got
    st = await node.state()
    assert st["disk"] == 1 and st[alert_mode.MARK + "disk"]  # в панели остается, серым
    assert await node.tick(24 * 60) + await node.tick(24 * 60) + await node.run(9) == []
    node.disk = 98
    got = await node.run(6)
    assert len(got) == 1 and "98%" in got[0], got
    node.disk = 85
    assert len(await node.run(90)) == 1
    assert await node.run(240, alert_mode="prod") == []  # о 85% промолчали: на проде не залп


@pytest.mark.calm
@pytest.mark.parametrize("field", ["disk", "inodes"])
async def test_disk_full_again_after_partial_recovery(node, field):
    """Последним человек видел "ниже критичного порога": повтор молчит полчаса, а не 3 часа."""
    await node.run(3, alert_mode="critical")
    setattr(node, field, 97)
    assert len(await node.run(6)) == 1
    for _ in range(2):
        setattr(node, field, 85)
        got = await node.run(90)
        assert len(got) == 1 and "ниже критичного порога" in got[0], got
        setattr(node, field, 98)
        assert await node.run(24) == []
        got = await node.run(12)
        assert len(got) == 1 and "✅" not in got[0], got
        assert await node.run(240) == []
    setattr(node, field, 85)
    assert len(await node.run(90)) == 1
    setattr(node, field, 98)
    assert await node.run(15) == []
    setattr(node, field, 40)
    assert await node.run(90) == []  # о повторе не говорили, отбой тоже молчит
    setattr(node, field, 98)
    got = await node.run(36)
    assert len(got) == 1 and "✅" not in got[0], got


@pytest.mark.calm
@pytest.mark.parametrize("mode", ["critical", "prod"])
async def test_disk_full_again_after_full_recovery_waits_as_before(node, mode):
    await node.run(3, alert_mode=mode)
    node.disk = 97
    assert len(await node.run(6)) == 1
    node.disk = 40
    got = await node.run(90)
    assert len(got) == 1 and "✅" in got[0], got
    node.disk = 98
    assert await node.run(165) == []
    assert len(await node.run(30)) == 1


@pytest.mark.calm
@pytest.mark.parametrize("minutes", [6, 21, 45])
@pytest.mark.parametrize("low", [94, 91, 90])
async def test_disk_swinging_at_the_threshold_is_one_alert(node, low, minutes):
    await node.run(3, alert_mode="critical")
    got = []
    for _ in range(max(3, 240 // minutes)):
        node.disk = 96
        got += await node.run(minutes - 3)
        node.disk = low
        got += await node.run(minutes - 3)
    assert len(got) == 1 and "96%" in got[0], got
    node.disk = 40
    got = await node.run(90)
    assert len(got) == 1 and "✅" in got[0], got


@pytest.mark.parametrize("field", ["disk", "inode"])
async def test_second_full_mount_is_news(node, field, monkeypatch):
    """/data давно на 96%, потом заполнился /: о нем говорили бы впервые."""
    await node.run(3, alert_mode="critical")
    node.mounts = {"/data": 40}
    if field == "inode":
        fill = {"/": 40, "/data": 40}
        real = node.report

        def report():
            rep = real()
            for d in rep["disks"]:
                d["inodes_used"] = fill[d["mount"]] * 10
            return rep
        monkeypatch.setattr(node, "report", report)

        def put(mount, pct):
            fill[mount] = pct
    else:
        def put(mount, pct):
            if mount == "/":
                node.disk = pct
            else:
                node.mounts[mount] = pct
    put("/data", 96)
    assert len(await node.run(30)) == 1
    put("/", 99)
    got = await node.run(30)
    assert len(got) == 1 and ("99%" if field == "disk" else "inode на /<") in got[0], got
    for low in (40, 90, 94):
        put("/", low)
        assert await node.run(24) == []  # /data все еще полон
        put("/", 97)
        assert await node.run(30) == []  # тот же эпизод, об обоих сказали
    put("/", 93)
    assert await node.run(90) == []
    put("/", 97)
    assert await node.run(30) == []  # до линии отбоя (92%) не дошло
    put("/", 40)
    assert await node.run(60) == []
    put("/", 97)
    got = await node.run(30)
    assert len(got) == 1 and ("97%" if field == "disk" else "inode на /<") in got[0], got  # освободили и заполнили снова
    put("/", 40)
    put("/data", 40)
    got = await node.run(60)
    assert len(got) == 1 and "✅" in got[0], got


async def test_less_full_new_mount_is_news_too(node):
    await node.run(3, alert_mode="critical")
    node.mounts = {"/data": 99}
    assert len(await node.run(6)) == 1
    node.disk = 96
    got = await node.run(30)
    assert len(got) == 1 and "96%" in got[0], got


async def test_prod_disk_episode_is_unchanged(node):
    """На проде эпизод держится до нижнего порога и второй раздел не новость - как было."""
    node.disk = 97
    assert len(await node.run(6)) == 1
    node.disk = 85
    assert await node.run(90) == []
    node.mounts = {"/data": 98}
    assert await node.run(30) == []


@pytest.mark.calm
async def test_repeated_out_of_memory_waits_three_hours(node):
    """Память кончилась снова вскоре после отбоя: повтор молчит 3 часа, а не почти 6."""
    await node.run(3, alert_mode="critical")
    node.psi = {**_THRASH}
    assert len(await node.run(15)) == 1
    node.psi = {"psi": {"io_full_60": 0.1}}
    got = await node.run(100)
    assert len(got) == 1 and "✅" in got[0], got
    node.psi = {**_THRASH}
    assert await node.run(165) == []
    got = await node.run(30)
    assert len(got) == 1 and "памят" in got[0].lower(), got
    assert await node.run(60) == []


@pytest.mark.calm
async def test_out_of_memory_is_not_a_repeat_of_stuck_processes(node):
    """На проде сказали о зависших процессах и об отбое: кончившаяся память - не повтор."""
    node.psi = {**_STUCK}
    assert len(await node.run(30)) == 1
    node.psi = {"psi": {"io_full_60": 0.1}}
    assert len(await node.run(100)) == 1
    node.psi = {**_THRASH}
    got = await node.run(15, alert_mode="critical")
    assert len(got) == 1 and "памят" in got[0].lower(), got


async def test_host_oom_is_not_held_by_container_oom(node):
    """OOM контейнера на проде, перевели в "только аварии", кончилась память хоста: ждать час нечего."""
    await node.run(3)
    node.kill("memcg")
    assert len(await node.run(6)) == 1
    await node.run(3, alert_mode="critical")
    node.kill("global")
    assert len(await node.run(6)) == 1
    node.kill("global")
    assert await node.run(15) == []  # а повтор о хосте, как и раньше, собирается за час


async def test_disk_alert_with_critical_level_switched_off(node):
    """disk_crit_percent=0: в "только аварии" вместо него 95%, иначе о диске не узнать совсем."""
    await node.run(3, alert_mode="critical", disk_crit_percent=0)
    node.disk = 94
    assert await node.run(60) == []
    node.disk = 96
    got = await node.run(6)
    assert len(got) == 1 and "96%" in got[0], got
    node.inodes = 97
    got = await node.run(6)
    assert len(got) == 1 and "inode" in got[0], got
    off = {"disk_warn_percent": 0, "disk_alert_percent": 0, "disk_crit_percent": 0}
    assert collector._fill_raw(Server(alert_mode="critical", **off), 95) == 3
    assert collector._fill_raw(Server(alert_mode="prod", **off), 99) == 0
    assert collector._fill_low(Server(alert_mode="dev", **off)) is None


async def test_limit_of_all_pods_is_the_host(node):
    """Лимит /kubepods.slice почти на всю память ноды: кончилась память сервера, а не пода."""
    await node.run(3, alert_mode="critical")
    node.kill("memcg", oom_memcg="/kubepods.slice", mem={"limit": 4 * 1024**2})
    assert await node.run(6) == []
    node.kill("memcg", oom_memcg="/kubepods.slice", mem={"limit": int(7.5 * 1024**2)})
    assert len(await node.run(6)) == 1
    async with node.factory() as s:
        assert oom.problem_on_host(await s.get(Server, 1), node.at)


@pytest.mark.parametrize("pct, named", [(99, True), (85, False)])
async def test_maintenance_check_names_waiting_critical_disk(node, pct, named):
    async with node.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_mode, srv.last_seen, srv.alert_state = "critical", T0, {"disk_since": T0.isoformat()}
        srv.last_report = {"disks": [{"mount": "/", "used": pct, "total": 100}]}
        s.add(MaintenanceWindow(title="Плановое", server_ids=[1], check_ids=[], verify=True,
                                starts_at=T0 - timedelta(hours=2), ends_at=T0 - timedelta(minutes=30)))
        await s.commit()
    await collector.maintenance_tick(node.factory, node.cfg, T0)
    assert len(node.sent) == 1 and ("web-a" in node.sent[0]) is named, node.sent


@pytest.fixture
def channel(node, monkeypatch):
    """Канал, который можно выключить: пока выключен, сообщения ждут в очереди."""
    state = {"up": True}

    async def send(cfg, text, parse_mode=None):
        if not state["up"]:
            return alerts.SendErrors(["канал недоступен"])
        node.sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", send)
    return state


@pytest.mark.parametrize("quiet_mode", ["critical", "dev"])
async def test_cancelled_in_queue_is_marked_unsaid(node, channel, quiet_mode):
    """Сообщение ждало канала, сервер перевели в тихий режим: оно отменено, и отбоя без алерта нет."""
    await node.run(3)
    channel["up"], node.unit = False, True
    assert await node.run(3) == []
    assert (await node.state())["units"]
    channel["up"] = True
    assert await node.run(60, alert_mode=quiet_mode) == []
    assert (await node.state())[alert_mode.MARK + "units"]
    node.unit = False
    assert await node.run(60, alert_mode="prod") == []


def _break(node, what: str, bad: bool) -> None:
    if what == "docker":
        node.docker = "exited" if bad else "running"
    elif what == "queue":
        node.queue = 5000 if bad else 0
    else:
        node.unit = bad


@pytest.mark.parametrize("quiet_mode", ["critical", "dev"])
@pytest.mark.parametrize("what", ["docker", "queue", "units"])
async def test_cancelled_alert_leaves_no_trace(node, channel, what, quiet_mode):
    """Алерт отменен сменой режима: отбоя нет ни в тихом режиме, ни после возврата, а следующая такая же
    беда на проде приходит, как обычно."""
    await node.run(3)
    channel["up"] = False
    _break(node, what, True)
    assert await node.run(12) == []
    channel["up"] = True
    assert await node.run(60, alert_mode=quiet_mode) == []
    _break(node, what, False)
    assert await node.run(90) == []
    assert not [k for k in await node.state() if k.startswith(alert_mode.MARK) and (await node.state())[k]]
    assert await node.run(30, alert_mode="prod") == []
    _break(node, what, True)
    got = await node.run(30)
    assert len(got) == 1 and "✅" not in got[0], got
    _break(node, what, False)
    got = await node.run(90)
    assert len(got) == 1 and "✅" in got[0], got


async def test_cancelled_unit_loop_has_no_recovery(node, channel):
    await node.run(3)
    channel["up"] = False
    for _ in range(8):
        node.spins += 3
        assert await node.tick() == []
    assert (await node.state())["unit_loops"]["app-loop.service"]["alerted"]
    channel["up"] = True
    assert await node.run(3, alert_mode="dev") == []
    assert (await node.state())[alert_mode.MARK + "unit_loop:app-loop.service"]
    assert await node.run(120) == []
    assert await node.run(60, alert_mode="prod") == []


@pytest.mark.parametrize("quiet_mode, back", [("critical", False), ("dev", False), ("dev", True)])
async def test_queued_alert_and_recovery_both_cancelled(node, channel, quiet_mode, back):
    """Алерт отменен, а его отбой еще ждал канала: не приходит и он, даже если режим уже вернули."""
    await node.run(3)
    channel["up"], node.docker = False, "exited"
    await node.run(9)
    if back:
        channel["up"] = True
        assert await node.run(30, alert_mode=quiet_mode) == []
        channel["up"] = False
    node.docker = "running"
    await node.run(6, alert_mode="prod" if back else quiet_mode)
    channel["up"] = True
    assert await node.run(60) == []


async def test_cancelled_update_keeps_recovery_of_what_was_said(node, channel):
    """О 82% сказали, 90% отменены в очереди: отбой нужен, о беде человек знает."""
    node.disk = 82
    assert len(await node.run(40)) == 1
    channel["up"], node.disk = False, 90
    assert await node.run(6) == []
    channel["up"] = True
    assert await node.run(60, alert_mode="critical") == []
    node.disk = 40
    got = await node.run(90)
    assert len(got) == 1 and "✅" in got[0], got


async def test_queued_recovery_of_unsaid_is_dropped(node, channel):
    """Беда и отбой оба ждали канала, сервер перевели в "только аварии": не приходит ни то, ни другое."""
    await node.run(3)
    channel["up"], node.unit = False, True
    await node.run(30)
    node.unit = False
    await node.run(60)
    channel["up"] = True
    assert await node.run(60, alert_mode="critical") == []


async def test_queued_outage_and_its_recovery_come(node, channel):
    """А об аварии, которую держал канал, человек узнает и в этом режиме."""
    await node.run(3)
    channel["up"], node.online = False, False
    await node.run(9)
    node.online = True
    await node.run(6)
    channel["up"] = True
    got = await node.run(60, alert_mode="critical")
    assert len(got) == 1 and "✅" in got[0] and "не на связи" in got[0], got


async def test_repeats_of_alerts_sent_before_the_update(node):
    """У отправленных до обновления нет признака аварии: решает текст."""
    texts = [("disk", "🚨💽 web-a", None), ("disk", "🔴💽 web-a", None), ("pressure", "🔴🫁 web-a\nКончилась память", None),
             ("pressure", "🔴🫁 web-a\nПроцессы зависли", None), ("disk_health", "🚨💽 web-a", {"critical": False})]
    async with node.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_mode, srv.alert_state = "critical", {"disk": 3, "pressure": 2, "disk_health": 3}
        rows = [TgAlert(ref="srv:1", kind=k, target="web-a", text=t, undo=u) for k, t, u in texts]
        s.add_all(rows)
        await s.commit()
        assert [await tg_bot._still_wanted(s, r, T0) for r in rows] == [True, False, True, False, False]


def test_outage_words_are_the_real_ones():
    assert alert_mode.said_outage("pressure", mem_starve.what({}))
    assert alert_mode.said_outage("oom", oom.WHAT_HOST)
    assert not any(alert_mode.said_outage("oom", x) for x in (oom.WHAT, *oom.WHAT_LIMIT))
    assert alert_mode.said_outage("disk", str(collector._server_alert_text("disk", "a", "x", level=3)))


async def test_news_about_growing_errors_is_not_repeated(node):
    """Уровень вида критичный из-за RAID, а новость - о растущих ошибках: в режиме она не повторяется."""
    m = collector._server_alert_text("disk_health", "web-a", "растут ошибки", ref="srv:1", level=3)
    m.notice = {"critical": False}
    ids = await tg_buttons.prepare(node.factory, [m])
    async with node.factory() as s:
        srv = await s.get(Server, 1)
        srv.alert_mode, srv.alert_state = "critical", {"disk_health": 3}
        assert await tg_bot._still_wanted(s, await s.get(TgAlert, ids[0]), T0) is False


def test_mode_change_does_not_break_recheck():
    a, b = (Server(name="a", token_hash="x", alert_mode=m) for m in ("prod", "critical"))
    assert alert_recheck.identity(a) == alert_recheck.identity(b)
    b.disk_crit_percent = 90
    assert alert_recheck.identity(a) != alert_recheck.identity(b)
