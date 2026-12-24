"""Кривое поле одного блока не теряет отчет агента целиком: раньше прием падал 500, нода
выглядела недоступной, а остальные данные отчета пропадали."""
import time

import pytest
from sqlalchemy import select

from app import report_data
from app.models import Server


async def _enroll(client, auth_headers, name):
    r = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
    assert r.status_code == 201
    return r.json()["server"]["id"], {"Authorization": f"Bearer {r.json()['token']}"}


def _cases(now: int) -> list[dict]:
    return [
        {"docker": {"present": True, "access": True, "containers": 5}},
        {"extras": {"web-rate": {"ts": now, "rpm": 10, "e5": 3, "logs": [
            {"e5": "x"}, {"e5": 1e300, "rpm": "x", "name": "a", "sites": 5, "hosts": 5, "p5": 5, "l5": 5},
            {"e5": 2, "hosts": [{"h": "a.example.test", "e5": "x"}, {"h": "b.example.test", "e5": 1e300}]}]}}},
        {"extras": {"web-rate": {"ts": "x", "rpm": 10}}},
        {"pkg_ev": [{"t": "x", "a": "install", "p": "nginx"}, {"t": [1], "a": "install", "p": "curl"},
                    {"t": now, "a": "install", "p": "jq"}]},
        {"site_probes": [{"id": 1e300}, {"id": -1e300}, {"id": "x"}, {"id": 2**70}]},
        {"clock_unix": 10**30},
        {"clock_unix": -5},
    ]


@pytest.mark.parametrize("case", range(7))
async def test_bad_block_does_not_lose_report(client, auth_headers, case):
    sid, h = await _enroll(client, auth_headers, f"node-{case}")
    now = int(time.time())
    body = {"hostname": "h", "agent_version": "2.90", "uptime_seconds": 1000, "clock_unix": now, "cpu_percent": 7,
            **_cases(now)[case]}
    r = await client.post("/api/agent/report", json=body, headers=h)
    assert r.status_code == 200, r.text
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        srv = await s.scalar(select(Server).where(Server.id == sid))
        assert srv.last_seen is not None and srv.last_report["cpu_percent"] == 7
    r = await client.get("/api/servers", headers=auth_headers)
    assert r.status_code == 200


async def test_web_error_counts_are_clamped(client, auth_headers):
    from app.models import WebErrorSample

    sid, h = await _enroll(client, auth_headers, "web-a")
    now = int(time.time())
    block = {"ts": now, "rpm": 10, "e5": 3, "logs": [
        {"name": "/var/log/nginx/access.log", "e5": 1e300, "rpm": 7,
         "hosts": [{"h": "a.example.test", "e5": 2}, {"h": "b.example.test", "e5": "x"}]}]}
    body = {"hostname": "h", "agent_version": "2.90", "clock_unix": now, "extras": {"web-rate": block}}
    assert (await client.post("/api/agent/report", json=body, headers=h)).status_code == 200
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        row = await s.scalar(select(WebErrorSample).where(WebErrorSample.server_id == sid))
    assert row.e5 == report_data.I32 and row.rpm == 7 and row.hosts == [{"h": "a.example.test", "n": 2}]


def test_count():
    assert report_data.count("7") == 7 and report_data.count(7.9) == 7
    for v in (None, "x", [1], {}, True, float("nan"), float("inf"), -3, 10**400):
        assert report_data.count(v) == 0, v
    assert report_data.count(1e300) == report_data.I32 and report_data.count(1e300, 999) == 999


@pytest.fixture
def fresh_autoban(monkeypatch):
    from app import autoban

    monkeypatch.setattr(autoban, "_last_ts", {})


async def test_failed_block_is_dropped_and_shown(client, auth_headers, fresh_autoban, monkeypatch):
    """Разбор блока helper'а упал на середине: его еще не записанные строки снимаются, отчет
    принят, в карточке пункт "часть отчета агента не принята" - и он не пропадает, пока агент
    повторяет тот же блок."""
    from app import autoban
    from app.models import AutobanBan

    real = autoban.count

    def broken(v, *a):
        if v == 13:
            raise ValueError("bad hits")
        return real(v, *a)

    monkeypatch.setattr(autoban, "count", broken)
    sid, h = await _enroll(client, auth_headers, "ab-a")
    now = int(time.time())
    bans = [{"ip": "198.51.100.7", "since": now - 60, "until": now + 600, "n": 3, "paths": ["/.env"]},
            {"ip": "198.51.100.8", "since": now - 30, "until": now + 600, "hits": 13}]
    body = {"hostname": "h", "agent_version": "2.90", "clock_unix": now, "cpu_percent": 3,
            "extras": {"autoban": {"v": 1, "ts": now, "bans": bans}}}
    factory = client._transport.app.state.session_factory
    # helper обновляет блок раз в минуту, агент шлет его с каждым отчетом
    for _ in range(2):
        r = await client.post("/api/agent/report", json=body, headers=h)
        assert r.status_code == 200, r.text
        async with factory() as s:
            assert (await s.scalar(select(AutobanBan).where(AutobanBan.server_id == sid))) is None
            srv = await s.scalar(select(Server).where(Server.id == sid))
            assert srv.last_report[report_data.INGEST_KEY] == ["autoban.store"]
            assert srv.last_report["cpu_percent"] == 3
        r = await client.get(f"/api/servers/{sid}", headers=auth_headers)
        probs = [p for p in r.json()["problems"] if p["kind"] == report_data.KIND]
        assert len(probs) == 1 and "autoban.store" in probs[0]["text"]
        assert probs[0]["mute"] == "report_data:ingest:autoban.store"
    # блок починился - пункт уходит со следующим отчетом
    body["extras"]["autoban"] = {"v": 1, "ts": now + 1, "bans": bans[:1]}
    assert (await client.post("/api/agent/report", json=body, headers=h)).status_code == 200
    r = await client.get(f"/api/servers/{sid}", headers=auth_headers)
    assert not [p for p in r.json()["problems"] if p["kind"] == report_data.KIND]
    async with factory() as s:
        assert (await s.scalar(select(AutobanBan).where(AutobanBan.server_id == sid))).ip == "198.51.100.7"


async def test_unread_time_is_kept_between_reports(client, auth_headers):
    """Срок для сообщения о приостановленных алертах копит прием: и по кривому отчету, и через целый."""
    sid, h = await _enroll(client, auth_headers, "un-a")
    factory = client._transport.app.state.session_factory
    whole = {"hostname": "h", "agent_version": "2.90", "clock_unix": int(time.time())}
    box = {"name": "web", "image": "app:1", "state": {"x": 1}, "policy": "always", "compose": {}}
    bad = {**whole, "docker": {"present": True, "access": True, "containers_complete": True, "containers": [box]}}
    since = []
    for body in (bad, whole, bad):
        assert (await client.post("/api/agent/report", json=body, headers=h)).status_code == 200
        async with factory() as s:
            got = (await s.get(Server, sid)).last_report["fields_unread"]
        since.append(got["since"])
        assert got["who"] == [["docker.containers.state", "web"]] and (got["ok"] == 0 or body is whole)
    assert len(set(since)) == 1


async def test_failed_container_names_keep_previous(client, auth_headers, monkeypatch):
    """Имена контейнеров не разобрались - остаются прежние, а не пропадают."""
    from app import oom

    sid, h = await _enroll(client, auth_headers, "ct-a")
    body = {"hostname": "h", "agent_version": "2.90", "clock_unix": int(time.time())}
    assert (await client.post("/api/agent/report", json=body, headers=h)).status_code == 200
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        srv = await s.get(Server, sid)
        srv.last_report = {**srv.last_report, oom.CT_SEEN_KEY: {"prev": 1}}
        await s.commit()

    def broken(*_a, **_k):
        raise ValueError("bad containers")

    monkeypatch.setattr(oom, "remember_containers", broken)
    assert (await client.post("/api/agent/report", json=body, headers=h)).status_code == 200
    async with factory() as s:
        rep = (await s.get(Server, sid)).last_report
    assert rep[oom.CT_SEEN_KEY] == {"prev": 1} and rep[report_data.INGEST_KEY]


async def test_site_probe_results_are_capped(client, auth_headers, monkeypatch):
    """Каждый ответ на проверку - запрос в базу: отчет из тысяч номеров не держит базу."""
    from app import manual_probe
    from app.api import servers as servers_api

    seen = []
    real = manual_probe.ingest

    async def spy(session, server, results, now, pending=None):
        seen.append(len(results))
        return await real(session, server, results, now, pending)

    monkeypatch.setattr(manual_probe, "ingest", spy)
    _sid, h = await _enroll(client, auth_headers, "probe-a")
    probes = [{"id": -(i % 3000) - 1, "code": 200} for i in range(6000)]
    body = {"hostname": "h", "agent_version": "2.90", "clock_unix": int(time.time()), "site_probes": probes}
    assert (await client.post("/api/agent/report", json=body, headers=h)).status_code == 200
    assert seen == [servers_api._PROBE_RESULTS_MAX]


async def test_autoban_ban_number_defaults_to_one(client, auth_headers, fresh_autoban):
    """Номер бана адреса за 30 дней: нет его или он кривой - первый, как раньше."""
    from app.models import AutobanBan

    sid, h = await _enroll(client, auth_headers, "ab-n1")
    now = int(time.time())
    bans = [{"ip": f"198.51.100.{i + 10}", "since": now - 60, "until": now + 600, **extra}
            for i, extra in enumerate([{}, {"n": None}, {"n": "x"}, {"n": [2]}, {"n": 3}, {"n": 10**400}])]
    body = {"hostname": "h", "agent_version": "2.90", "clock_unix": now,
            "extras": {"autoban": {"v": 1, "ts": now, "bans": bans}}}
    assert (await client.post("/api/agent/report", json=body, headers=h)).status_code == 200
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        rows = {r.ip: r.n for r in await s.scalars(select(AutobanBan).where(AutobanBan.server_id == sid))}
    assert [rows[b["ip"]] for b in bans] == [1, 1, 1, 1, 3, 1]
