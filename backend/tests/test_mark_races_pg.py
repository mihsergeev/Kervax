"""Отметки сервера не теряются, когда их ставят одновременно или когда ту же колонку в эту секунду пишет фон.
Колонка с отметками пишется целиком, поэтому читать ее надо под замком. SQLite и так пишет по одному: только PG."""
import asyncio
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from app import changes, collector, webfiles
from app.config import Settings
from app.models import Check, Server
from tests.test_api_access import _report, _server

pytestmark = pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL concurrency test")

TS = "2026-10-10T10:00:00+00:00"
ENT = {"text": "x", "by": "admin", "at": TS, "until": None}
_EXP = {"kind": "secret-cert", "where": "shop/tls", "note": "tls.crt", "fp": "aa", "ingress": True, "expires": 4_000_000_000}
_WEB = {"roots": {"a": {"php": {"x.php": {"f": 1}}, "where": "", "path": "/srv/a", "at": TS},
                  "b": {"php": {"y.php": {"f": 1}}, "where": "", "path": "/srv/b", "at": TS}}}

# запрос; колонка, что в ней было; что кладет сосед; что должно остаться
CASES = [
    ("PUT", "known/disk", {"text": "ждем диск"}, "known_issues", {"cpu": ENT}, {"cpu", "disk"}),
    ("DELETE", "known/mem", None, "known_issues", {"cpu": ENT, "mem": ENT}, {"cpu"}),
    ("POST", "backup/audit-mute", {"key": "db:new", "muted": True}, "backup_audit_mutes", ["db:old"], {"db:old", "db:new"}),
    ("POST", "backup/repo-mute", {"repo": "new", "muted": True}, "backup_repo_mutes", ["old"], {"old", "new"}),
    ("POST", "backup/custom-ignore", {"id": "new", "ignored": True}, "custom_backup_ignored", ["old"], {"old", "new"}),
    ("POST", "kube/node-ignore", {"node": "new", "ignored": True}, "kube_node_ignored", ["old"], {"old", "new"}),
    ("POST", "kube/expiry-ignore", {"kind": "secret-cert", "where": "shop/tls", "ignored": True}, "kube_expiry_ignored",
     {"token|old": {"at": TS}}, {"token|old", "secret-cert|shop/tls"}),
    ("POST", "changes/ack", None, "changes", {"log": [], "seen": 1}, {"log", "seen", "ack_ts", "ack_by"}),
    ("POST", "webfiles-accept", {"root": "b"}, "webfiles", {**_WEB, "mark": 1}, {"roots", "mark"}),
    ("PATCH", "", {"qdrant_monitor_enabled": False}, "alert_state", {"cpu": 1, "qdrant": 1, "disk_from": TS}, {"cpu", "disk_from"}),
]


async def _hold(factory, sid: int, column: str, value, job):
    """Сосед уже записал колонку, но не закоммитил; job идет в это же время."""
    async with factory() as s:
        srv = await s.get(Server, sid, with_for_update=True)
        setattr(srv, column, value)
        await s.flush()
        task = asyncio.create_task(job)
        await asyncio.wait([task], timeout=0.7)
        await s.commit()
    return await asyncio.wait_for(task, 20)


async def _column(factory, sid: int, column: str):
    async with factory() as s:
        return getattr(await s.get(Server, sid), column)


@pytest.mark.parametrize("case", CASES, ids=[f"{c[0]} {c[1] or 'server'}" for c in CASES])
async def test_mark_set_during_another_write_keeps_both(client, auth_headers, case):
    method, path, body, column, neighbour, left = case
    sid, ah = await _server(client, auth_headers, "node-a")
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    assert (await client.post("/api/agent/report", json=_report(kube_expiry=[_EXP]), headers=ah)).status_code == 200
    async with factory() as s:
        srv = await s.get(Server, sid)
        srv.alert_state = {"disk_from": TS, "mem_from": TS, "qdrant": 1}
        srv.qdrant_monitor_enabled, srv.webfiles = True, _WEB
        await s.commit()
    url = f"/api/servers/{sid}" + (f"/{path}" if path else "")
    r = await _hold(factory, sid, column, neighbour, client.request(method, url, json=body, headers=auth_headers))
    assert r.status_code == 200, r.text
    now = await _column(factory, sid, column)
    assert set(now) == left, now


async def test_ten_marks_at_once_are_all_kept(client, auth_headers):
    sid, _ = await _server(client, auth_headers, "node-a")
    got = await asyncio.gather(*(client.post(f"/api/servers/{sid}/backup/audit-mute", headers=auth_headers,
                                             json={"key": f"k{i}", "muted": True}) for i in range(10)))
    assert {r.status_code for r in got} == {200}
    assert len(await _column(client._transport.app.state.session_factory, sid, "backup_audit_mutes")) == 10  # noqa: SLF001


def _signs(doms: list[str], sids=()) -> dict:
    return {"base": {"domains": {}}, "last": {"title": "t", "domains": {}}, "pend": {}, "signs": {
        "dom": {"list": {d: {"src": "s"} for d in doms}},
        **({"php": {"files": [{"sid": i, "root": "a", "file": "x.php"} for i in sids]}} if sids else {})}}


async def _site(factory, state: dict) -> int:
    async with factory() as s:
        c = Check(name="site", type="http", target="https://a.example.com", tamper_state=state)
        s.add(c)
        await s.commit()
        return c.id


def _accept(client, headers, cid: int, dom: str):
    return client.post(f"/api/checks/{cid}/tamper-accept", headers=headers, json={"key": "dom", "arg": dom})


@pytest.mark.parametrize("n", [2, 5])
async def test_signs_accepted_at_once_are_all_kept(client, auth_headers, n):
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    doms = [f"d{i}.example.com" for i in range(n)]
    cid = await _site(factory, _signs(doms))
    got = await asyncio.gather(*(_accept(client, auth_headers, cid, d) for d in doms))
    assert {r.status_code for r in got} == {200}
    async with factory() as s:
        st = (await s.get(Check, cid)).tamper_state
    assert set(st["base"]["domains"]) == set(doms) and "dom" not in st["signs"]


async def test_sign_accepted_during_a_probe_keeps_what_the_probe_found(client, auth_headers):
    """Проверка пишет находки, в эту секунду нажали кнопку. Файлы на новом сервере - отказ: его замок уже не взять."""
    sid, _ = await _server(client, auth_headers, "node-a")
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    for found, status in (({**_signs(["d0.example.com"]), "fresh": 1}, 200), (_signs(["d0.example.com"], [sid]), 409)):
        cid = await _site(factory, _signs(["d0.example.com"]))
        async with factory() as s:
            (await s.get(Check, cid, with_for_update=True)).tamper_state = found
            await s.flush()
            task = asyncio.create_task(_accept(client, auth_headers, cid, "d0.example.com"))
            await asyncio.wait([task], timeout=0.7)
            await s.commit()
        r = await asyncio.wait_for(task, 20)
        assert r.status_code == status, r.text
        async with factory() as s:
            st = (await s.get(Check, cid)).tamper_state
        assert st == found if status == 409 else st["fresh"] == 1 and "d0.example.com" in st["base"]["domains"]


async def test_background_keeps_a_mark_set_meanwhile(client, auth_headers, monkeypatch):
    sid, ah = await _server(client, auth_headers, "node-a")
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    now = datetime.now(timezone.utc)
    ts = int(time.time())
    extras = {"changes": {"v": 1, "ts": ts, "users": [], "keys": []},
              "webfiles": {"v": 1, "ts": ts, "roots": [{"key": "a", "path": "/srv/a"}], "runs": []}}
    await client.post("/api/agent/report", json=_report(extras=extras), headers=ah)

    monkeypatch.setattr(changes, "_last_track", None)
    await _hold(factory, sid, "changes", {"ack_ts": TS, "ack_by": "admin"}, changes.track(factory, now))
    got = await _column(factory, sid, "changes")
    assert got["ack_ts"] == TS and got["snap"]["ts"] == ts
    if webfiles.block(_report(extras=extras), now) is not None:
        await _hold(factory, sid, "webfiles", {"roots": {}, "mark": 1}, webfiles.track(factory, now))
        got = await _column(factory, sid, "webfiles")
        assert got["mark"] == 1 and "a" in got["roots"]


async def test_alert_tick_keeps_a_mark_set_meanwhile(client, auth_headers, monkeypatch):
    """Нода молчит, тик правит у отметки "проблема ушла"; человек в эту секунду отмечает другую."""
    sid, ah = await _server(client, auth_headers, "node-a")
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    await client.post("/api/agent/report", json=_report(), headers=ah)
    now, cfg = datetime.now(timezone.utc) + timedelta(hours=1), Settings(alert_webhook="http://hook")

    async def fake_send(cfg, text, parse_mode=None):
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    was = {"disk": {**ENT, "gone_at": TS}}
    async with factory() as s:
        srv = await s.get(Server, sid)
        srv.created_at = srv.first_report_at = now - timedelta(days=30)
        srv.onboard_done_at = srv.created_at
        srv.known_issues = was
        await s.commit()
    for i in range(5):  # состояние устоялось: дальше тик пишет только отметку
        await collector.evaluate_servers(factory, cfg, now + timedelta(minutes=i))
    async with factory() as s:
        (await s.get(Server, sid)).known_issues = was
        await s.commit()
    await _hold(factory, sid, "known_issues", {**was, "cpu": ENT},
                collector.evaluate_servers(factory, cfg, now + timedelta(minutes=6)))
    got = await _column(factory, sid, "known_issues")
    assert set(got) == {"cpu", "disk"} and "gone_at" not in got["disk"]
