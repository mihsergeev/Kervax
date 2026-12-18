"""Сервисные алерты сервера молчат (app/alert_category.py): поды, контейнеры, базы, 5xx и логи не шлются,
devops (недоступность, CPU, память, диски, бэкапы, доступ) - как обычно. Заглушка ведет себя как снуз
видов: после нее то, что все еще сломано, приходит алертом."""
import importlib.util
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from app import alert_category, alert_delivery, alerts, collector, dev_mode, mute_watch, settings_store
from app.config import Settings
from app.db import Base, create_engine_and_factory
from app.models import Server, User

NOW = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)


# --- классификация ---

def test_service_kinds_are_known_alert_kinds():
    """Таблица без устаревших видов, и все, что молчит на сервере разработки (приложения), - сервисное."""
    kinds = set(settings_store.SERVER_ALERT_KINDS) | set(mute_watch.PROBLEM_KINDS)
    assert alert_category.SERVICE - kinds == set()
    assert dev_mode.APP <= alert_category.SERVICE
    # расхождение с разработкой - только Flux: доставка приложений в кластер
    assert alert_category.SERVICE - dev_mode.APP == {"flux_down", "flux_stale"}


def test_examples_from_the_task():
    # "Под перезапускается: не прошел liveness", "0.7% запросов с ошибкой 5xx", "Транзакция висит 31 мин"
    for k in ("kube_restarts", "kube_pod", "web_5xx", "db_health", "log_errors", "docker_loop", "docker_down",
              "queue_stuck", "fpm", "cron_stuck", "units", "unit_loop", "mem_leak", "listen_gone", "units@1"):
        assert alert_category.service(k), k
    # машина, ресурсы, диски, бэкапы, безопасность, кластер как инфраструктура
    for k in ("offline", "cpu", "mem", "oom", "disk", "inode", "disk_forecast", "disk_health", "pressure",
              "backup_failed", "backup_dump", "backup_cron", "access_change", "port_new", "ssh_risk",
              "kube_node", "kube_expiry", "web_cert", "clock", "gpu", "reboot", "gitlab", "disk@1"):
        assert not alert_category.service(k), k


def test_unknown_kind_is_devops():
    assert not alert_category.service("brand_new_kind")
    assert not alert_category.service("")
    assert not alert_category.service(None)


# --- состояние заглушки ---

def _s(**kw):
    return Server(name="srv-a", token_hash="srv-a", **kw)


def test_mute_state_timed_indefinite_expired():
    assert alert_category.mute(_s(), NOW) == (False, None)
    on = _s(services_mute={"until": (NOW + timedelta(hours=1)).isoformat(), "by": "admin", "at": NOW.isoformat()})
    assert alert_category.mute(on, NOW) == (True, NOW + timedelta(hours=1))
    assert alert_category.muted_kinds(on, NOW) == set(alert_category.SERVICE)
    v = alert_category.view(on, NOW)
    assert v["by"] == "admin" and v["until"] == (NOW + timedelta(hours=1)).isoformat()
    assert set(v["kinds"]) == alert_category.SERVICE
    forever = _s(services_mute={"until": None, "by": "admin", "at": NOW.isoformat()})
    assert alert_category.mute(forever, NOW + timedelta(days=400)) == (True, None)
    assert alert_category.view(forever, NOW)["until"] is None
    old = _s(services_mute={"until": (NOW - timedelta(minutes=1)).isoformat(), "by": "admin"})
    assert alert_category.mute(old, NOW) == (False, None)
    assert alert_category.view(old, NOW) is None and alert_category.muted_kinds(old, NOW) == set()
    broken = _s(services_mute={"until": "не дата"})
    assert alert_category.mute(broken, NOW) == (False, None)


# --- доставка из очереди ---

async def _db(tmp_path):
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'k.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, factory


async def test_queued_delivery_policy(tmp_path):
    """Поставленное в очередь до заглушки: сервисное на срок ждет конца заглушки, бессрочно - снимается,
    devops и отбои идут."""
    engine, factory = await _db(tmp_path)
    until = NOW + timedelta(hours=2)
    async with factory() as s:
        s.add(_s(enabled=True, services_mute={"until": until.isoformat(), "by": "admin"}))
        await s.commit()

    def msg(kind, recovery=False):
        m = alerts.Msg(f"srv-a: {kind}", "servers", "", kind=kind, target="srv-a", recovery=recovery)
        m.notice = {"source_id": 1}
        return m

    def row(recovery=False):
        return {"phase": "recovery" if recovery else "fire", "level": 2, "uncertain_count": 0, "tg_alert_id": None}

    async with factory() as s:
        assert await alert_delivery._source_policy(s, row(), msg("kube_restarts"), NOW) == until
        assert await alert_delivery._source_policy(s, row(), msg("web_5xx"), NOW) == until
        assert await alert_delivery._source_policy(s, row(), msg("disk"), NOW) is True
        assert await alert_delivery._source_policy(s, row(), msg("offline"), NOW) is True
        assert await alert_delivery._source_policy(s, row(True), msg("db_health", True), NOW) is True
        # срок вышел - сервисное идет
        assert await alert_delivery._source_policy(s, row(), msg("kube_restarts"), until) is True
        srv = await s.get(Server, 1)
        srv.services_mute = {"until": None, "by": "admin"}
        await s.commit()
    async with factory() as s:
        assert await alert_delivery._source_policy(s, row(), msg("db_health"), NOW) is False
        assert await alert_delivery._source_policy(s, row(), msg("mem"), NOW) is True
    await engine.dispose()


# --- сборщик: что уходит ---

def _rep(t: datetime, unit_failed: bool, disk: int) -> dict:
    ts = int(t.timestamp())
    u = [{"unit": "app-worker.service", "type": "simple", "result": "exit-code", "status": 1,
          "since": ts - 600, "log": ["app-worker.service: Main process exited, code=exited, status=1/FAILURE"]}]
    return {"disks": [{"mount": "/", "used": disk, "total": 100}], "clock_unix": ts,
            "extras": {"units": {"v": 1, "ts": ts - 30, "units": u if unit_failed else [], "fix": True}}}


def _srv(name: str, now: datetime, **kw) -> Server:
    base = dict(
        name=name, token_hash=name, enabled=True, backup_not_required=True, last_seen=now,
        cpu_alert_percent=0, mem_alert_percent=0, disk_warn_percent=85, disk_alert_percent=90,
        disk_crit_percent=95, alert_sustain_seconds=0, offline_after_seconds=120,
        created_at=now - timedelta(days=10), first_report_at=now - timedelta(days=10),
    )
    base.update(kw)
    return Server(**base)


async def test_collector_sends_devops_and_holds_services_until_unmute(tmp_path, monkeypatch):
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        # упал юнит приложения (сервисное) и диск 97% (devops)
        s.add(_srv("srv-a", now, last_report=_rep(now, True, 97),
                   services_mute={"until": (now + timedelta(days=1)).isoformat(), "by": "admin"}))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    assert any("97%" in m for m in sent), sent
    assert all("app-worker" not in m for m in sent), sent
    async with factory() as s:
        st = (await s.get(Server, 1)).alert_state or {}
        assert st.get("disk") and not st.get("units")  # сервисное не записано: после заглушки придет
    # заглушку вернули: то, что все еще сломано, приходит алертом
    sent.clear()
    later = now + timedelta(minutes=5)
    async with factory() as s:
        row = await s.get(Server, 1)
        row.services_mute = None
        row.last_seen, row.last_report = later, _rep(later, True, 97)
        await s.commit()
    await collector.evaluate_servers(factory, settings, later)
    assert any("app-worker" in m for m in sent), sent
    assert all("97%" not in m for m in sent), sent  # диск уже объявлен
    await engine.dispose()


async def test_collector_no_fire_no_recovery_while_muted(tmp_path, monkeypatch):
    """Сломалось и починилось под заглушкой: ни тревоги, ни отбоя."""
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(_srv("srv-a", now, last_report=_rep(now, True, 10), services_mute={"until": None, "by": "admin"}))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    for step in (30, 60):
        later = now + timedelta(minutes=step)
        async with factory() as s:
            row = await s.get(Server, 1)
            row.last_seen, row.last_report = later, _rep(later, False, 10)
            await s.commit()
        await collector.evaluate_servers(factory, settings, later)
    assert not [m for m in sent if "app-worker" in m], sent
    await engine.dispose()


def _rep_units(t: datetime, units: list[str]) -> dict:
    ts = int(t.timestamp())
    u = [{"unit": n, "type": "simple", "result": "exit-code", "status": 1, "since": ts - 600,
          "log": [f"{n}: Main process exited, code=exited, status=1/FAILURE"]} for n in units]
    return {"disks": [{"mount": "/", "used": 10, "total": 100}], "clock_unix": ts,
            "extras": {"units": {"v": 1, "ts": ts - 30, "units": u, "fix": True}}}


async def test_infra_units_alert_under_mute(tmp_path, monkeypatch):
    """Упавший демон Docker (юнит инфраструктуры) алертит и под заглушкой, юнит приложения - нет."""
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(_srv("srv-a", now, last_report=_rep_units(now, ["docker.service", "app-worker.service"]),
                   services_mute={"until": None, "by": "admin"}))
        s.add(_srv("srv-b", now, last_report=_rep_units(now, ["app-worker.service"]),
                   services_mute={"until": None, "by": "admin"}))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    assert any("srv-a" in m and "docker.service" in m for m in sent), sent
    assert not [m for m in sent if "srv-b" in m], sent
    await engine.dispose()


async def test_new_service_unit_while_infra_announced_is_delivered(tmp_path, monkeypatch):
    """Объявлен docker.service, следом упал юнит приложения: коллектор шлет новость (вид units не
    молчит), и доставка ее не режет - ключ у сообщения только новый, docker.service в участниках."""
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(_srv("srv-a", now, last_report=_rep_units(now, ["docker.service"]),
                   services_mute={"until": None, "by": "admin"}))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    assert any("docker.service" in m for m in sent), sent
    sent.clear()
    later = now + timedelta(minutes=5)
    async with factory() as s:
        row = await s.get(Server, 1)
        row.last_seen, row.last_report = later, _rep_units(later, ["docker.service", "app2.service"])
        await s.commit()
    await collector.evaluate_servers(factory, settings, later)
    assert any("app2.service" in m for m in sent), sent
    async with factory() as s:
        assert "app2.service" in ((await s.get(Server, 1)).alert_state or {}).get("units_sig")
    await engine.dispose()


async def test_known_units_with_infra_unit_reminds_under_mute(tmp_path, monkeypatch):
    """Известная проблема units с docker.service: напоминание раз в неделю идет и под заглушкой, с
    юнитом приложения - нет (как сам алерт)."""
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    week = (now - timedelta(days=8)).isoformat()
    mute = {"until": None, "by": "admin"}
    async with factory() as s:
        for name, unit in (("srv-a", "docker.service"), ("srv-b", "app-worker.service")):
            s.add(_srv(name, now, last_report=_rep_units(now, [unit]), services_mute=mute,
                       known_issues={"units": {"text": "чиним", "by": "admin", "at": week, "until": None,
                                               "level": 2, "sig": [unit]}},
                       alert_state={"units_since": week}))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), now)
    assert [m for m in sent if "srv-a" in m and m.startswith("📌 ")], sent
    assert not [m for m in sent if "srv-b" in m], sent
    await engine.dispose()


def test_infra_keys_from_keys_members_and_instance():
    assert alert_category.infra_keys("units", ["unit:app2.service"],
                                     {"members": ["docker.service|level:2", "app2.service|level:2"]}) == ["unit:docker.service"]
    assert alert_category.infra_keys("unit_loop", [], {"instance": "snap.docker.dockerd.service"}) == [
        "unit:snap.docker.dockerd.service"]
    assert alert_category.infra_keys("units", ["unit:sshd.service"]) == ["unit:sshd.service"]
    assert alert_category.infra_keys("units", ["unit:app.service"], {"members": ["app.service|level:2"]}) == []
    # не юниты - не ищем: контейнер с таким именем не делает алерт devops
    assert alert_category.infra_keys("docker_down", ["docker_down:docker.service"],
                                     {"members": ["docker.service|level:2"]}) == []
    for name in ("docker.socket", "snap.microk8s.daemon-kubelite.service", "snap.microk8s.daemon-kubelet.service"):
        assert alert_category.infra_unit(name), name


def test_muted_kinds_keep_units_with_infra_unit():
    now = NOW
    s = _s(services_mute={"until": None, "by": "admin"}, alert_state={"units_sig": ["docker.service"]})
    assert "units" not in alert_category.muted_kinds(s, now) and "unit_loop" in alert_category.muted_kinds(s, now)
    s = _s(services_mute={"until": None, "by": "admin"}, alert_state={"units_sig": ["app.service"]})
    assert "units" in alert_category.muted_kinds(s, now)
    assert "units" not in alert_category.muted_kinds(s, now, ["kubelet.service"])
    assert alert_category.muted_kinds(_s(alert_state={"units_sig": ["docker.service"]}), now) == set()


async def test_queued_infra_unit_is_not_held(tmp_path):
    engine, factory = await _db(tmp_path)
    async with factory() as s:
        s.add(_s(enabled=True, services_mute={"until": None, "by": "admin"}))
        await s.commit()
    row = {"phase": "fire", "level": 2, "uncertain_count": 0, "tg_alert_id": None}
    async with factory() as s:
        for unit, want in (("docker.service", True), ("app-worker.service", False)):
            m = alerts.Msg(f"srv-a: {unit}", "servers", "", kind="units", target="srv-a", mutes=[f"unit:{unit}"])
            m.notice = {"source_id": 1}
            assert await alert_delivery._source_policy(s, row, m, NOW) is want, unit
        m = alerts.Msg("srv-a: loop", "servers", "", kind="unit_loop", target="srv-a")
        m.notice = {"source_id": 1, "instance": "kubelet.service"}
        assert await alert_delivery._source_policy(s, row, m, NOW) is True
    await engine.dispose()


# --- отбой объявленного до заглушки (поштучные виды: контейнеры, очереди) ---

@pytest.fixture
def family(monkeypatch):
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    original = settings_store.get_server_alert_rules

    async def rules(session):
        return {k: {**r, "enabled": True} for k, r in (await original(session)).items()}

    monkeypatch.setattr(settings_store, "get_server_alert_rules", rules)
    return sent


async def _tick(factory, at, rep, **fields):
    async with factory() as s:
        row = await s.get(Server, 1)
        row.last_seen, row.last_report = at, {"uptime_seconds": 100000, "clock_unix": int(at.timestamp()),
                                              "agent_version": "2.29", **rep}
        for k, v in fields.items():
            setattr(row, k, v)
        await s.commit()
    await collector.evaluate_servers(factory, Settings(alert_webhook="http://hook"), at)


def _containers(bad: set[str]) -> dict:
    return {"docker": {"access": True, "containers": [
        {"name": n, "state": "exited" if n in bad else "running", "policy": "always", "restarts": 1,
         "err": "fixture startup failure" if n in bad else ""} for n in ("alpha", "beta")]}}


def _queues(bad: set[str]) -> dict:
    return {"services": [{"kind": "rabbitmq", "source": "broker", "queues": [
        {"name": n, "vhost": "/", "ready": 200 if n in bad else 0, "unacked": 0} for n in ("alpha", "beta")]}]}


async def test_docker_down_announced_before_mute_recovers_under_mute(tmp_path, family):
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(_srv("srv-a", now, last_report={}))
        await s.commit()
    await _tick(factory, now, _containers({"alpha"}))
    assert any("alpha" in m for m in family), family
    family.clear()
    # заглушка бессрочно: alpha поднялся - отбой идет; beta упал - тревоги нет
    later = now + timedelta(minutes=16)
    await _tick(factory, later, _containers({"beta"}), services_mute={"until": None, "by": "admin"})
    assert any("alpha" in m and "снова работает" in m for m in family), family
    assert not [m for m in family if "beta" in m], family
    await engine.dispose()


async def test_queue_announced_before_mute_recovers_under_mute(tmp_path, family):
    engine, factory = await _db(tmp_path)
    now = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(_srv("srv-a", now, last_report={}, queue_alert_depth=100, alert_state={
            "queues_since": {"broker|//alpha": (now - timedelta(minutes=11)).isoformat()}}))
        await s.commit()
    await _tick(factory, now, _queues({"alpha"}))
    assert any("alpha" in m for m in family), family
    family.clear()
    later = now + timedelta(minutes=16)
    async with factory() as s:
        row = await s.get(Server, 1)
        row.alert_state = {**(row.alert_state or {}), "queues_since": {
            **((row.alert_state or {}).get("queues_since") or {}),
            "broker|//beta": (later - timedelta(minutes=11)).isoformat()}}
        await s.commit()
    await _tick(factory, later, _queues({"beta"}), services_mute={"until": None, "by": "admin"})
    assert any("alpha" in m and "в норме" in m for m in family), family
    assert not [m for m in family if "beta" in m], family
    await engine.dispose()


# --- API ---

def _factory(client):
    return client._transport.app.state.session_factory


async def test_api_on_off_forever_and_audit(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "srv-a"}, headers=auth_headers)
    assert r.status_code == 201, r.text
    sid = r.json()["server"]["id"]
    assert r.json()["server"]["services_muted"] is None
    r = await client.post(f"/api/servers/{sid}/services-mute", json={"hours": 24}, headers=auth_headers)
    assert r.status_code == 200, r.text
    m = r.json()["services_muted"]
    assert m["by"] == "admin" and m["until"] and "kube_restarts" in m["kinds"] and "disk" not in m["kinds"]
    until = datetime.fromisoformat(m["until"])
    assert timedelta(hours=23) < until - datetime.now(timezone.utc) <= timedelta(hours=24)
    r = await client.post(f"/api/servers/{sid}/services-mute", json={"forever": True}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["services_muted"]["until"] is None
    r = await client.get(f"/api/servers/{sid}", headers=auth_headers)
    assert r.json()["services_muted"]["until"] is None
    r = await client.post(f"/api/servers/{sid}/services-mute", json={"hours": 0}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["services_muted"] is None
    async with _factory(client)() as s:
        assert (await s.get(Server, sid)).services_mute is None
    # срок больше 30 дней и лишние поля - 422
    assert (await client.post(f"/api/servers/{sid}/services-mute", json={"hours": 24 * 31},
                              headers=auth_headers)).status_code == 422
    assert (await client.post(f"/api/servers/{sid}/services-mute", json={"hours": 1, "kinds": ["disk"]},
                              headers=auth_headers)).status_code == 422
    r = await client.get("/api/audit", headers=auth_headers)
    acts = [(a["action"], a["detail"]) for a in r.json() if a["target"] == "srv-a"]
    assert (alert_category.AUDIT_ON, "24ч") in acts
    assert (alert_category.AUDIT_ON, "бессрочно") in acts
    assert (alert_category.AUDIT_OFF, "") in acts


async def test_api_viewer_forbidden_and_unknown_server(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "srv-a"}, headers=auth_headers)
    sid = r.json()["server"]["id"]
    assert (await client.post("/api/servers/99999/services-mute", json={"hours": 1},
                              headers=auth_headers)).status_code == 404
    async with _factory(client)() as s:
        user = await s.scalar(select(User).where(User.username == "admin"))
        user.role = "viewer"
        await s.commit()
    r = await client.post(f"/api/servers/{sid}/services-mute", json={"hours": 1}, headers=auth_headers)
    assert r.status_code == 403, r.text
    async with _factory(client)() as s:
        assert (await s.get(Server, sid)).services_mute is None


# --- миграция ---

def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0156_services_mute.py"
    spec = importlib.util.spec_from_file_location("m0156", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


def _check(conn) -> None:
    conn.execute(sa.text("INSERT INTO servers (id, name) VALUES (1, 'srv-a')"))
    _run(conn, "upgrade")
    assert conn.execute(sa.text("SELECT services_mute FROM servers WHERE id = 1")).scalar() is None
    _run(conn, "downgrade")
    assert "services_mute" not in {c["name"] for c in sa.inspect(conn).get_columns("servers")}


def test_migration_on_sqlite():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        conn.execute(sa.text("CREATE TABLE servers (id INTEGER PRIMARY KEY, name VARCHAR(128))"))
        _check(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0156 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0156")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0156")
            await conn.exec_driver_sql("CREATE TABLE servers (id integer PRIMARY KEY, name varchar(128))")
            await conn.run_sync(_check)
            await conn.exec_driver_sql("DROP SCHEMA mig0156 CASCADE")
    finally:
        await eng.dispose()
