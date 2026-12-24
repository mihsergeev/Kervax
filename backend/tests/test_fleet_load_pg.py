"""Большой парк: сколько запросов уходит в базу и не стоит ли панель, пока считается список серверов.
Файл *_pg.py: в CI идет и на PostgreSQL (pytest -m pg)."""
import asyncio
import contextlib
import json
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import event, func, select

from app import checks as checks_exec
from app import collector, custom_backups, inside_probe, manual_probe, parents
from app.api import servers as servers_api
from app.config import Settings
from app.models import AgentPathProbe, AgentProbe, Check, CheckIncident, ProbeRequest, Server, User
from app.shared_work import SharedWork
from tests.test_api_access import _report, _server


def _app(client):
    return client._transport.app  # noqa: SLF001


@contextlib.contextmanager
def _queries(client):
    seen: list[str] = []
    engine = _app(client).state.engine.sync_engine

    def count(conn, cur, sql, *a):
        seen.append(sql)

    event.listen(engine, "before_cursor_execute", count)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", count)


async def _down(check):
    return checks_exec.CheckOutcome("down", message="нет ответа")


async def _site_farm(client, auth_headers, sites: int) -> int:
    names = [f"s{i}.example.test" for i in range(sites)]
    sid, ah = await _server(client, auth_headers, "node-web")
    r = await client.post("/api/agent/report", headers=ah, json=_report(
        agent_version="2.90", web_services=[{"kind": "nginx", "sites": names}]))
    assert r.status_code == 200, r.text
    async with _app(client).state.session_factory() as s:
        s.add_all([Check(name=n, type="http", target=f"https://{n}", check_ssl=False, check_domain=False) for n in names])
        await s.commit()
    return sid


async def test_mass_outage_reads_the_fleet_once(client, auth_headers, monkeypatch):
    """Упало 40 сайтов сразу: список серверов нужен один раз на проход, а не на каждый сайт."""
    sid = await _site_farm(client, auth_headers, 40)
    monkeypatch.setattr("app.checks.run_check", _down)
    calls = []
    orig = parents.load_servers

    async def spy(session):
        calls.append(1)
        return await orig(session)

    monkeypatch.setattr(parents, "load_servers", spy)
    factory = _app(client).state.session_factory
    assert await collector.run_due_checks(factory, Settings()) == 40
    asked = [x for x in calls]
    async with factory() as s:
        assert await s.scalar(select(func.count()).select_from(CheckIncident)) == 40
        assert await s.scalar(select(func.count()).select_from(ProbeRequest)) == 40
        assert (await s.get(Server, sid)).probe_pending_at is not None
        assert all(c.last_inside["server_id"] == sid for c in await s.scalars(select(Check)))
    assert len(asked) <= 2  # задания изнутри и, если есть что слать, сообщения


async def test_monitors_and_reports_lock_rows_in_one_order(client, auth_headers, monkeypatch):
    """Прием отчета держит сервер и пишет его мониторы, проход проверок раньше держал монитор и ждал
    сервер: взаимоблокировка роняла либо отчет, либо весь проход."""
    sid = await _site_farm(client, auth_headers, 1)
    factory = _app(client).state.session_factory
    monkeypatch.setattr("app.checks.run_check", _down)
    async with factory() as s:
        if s.get_bind().dialect.name != "postgresql":
            return
        cid = await s.scalar(select(Check.id))
        await s.get(Server, sid, with_for_update=True)  # отчет этой ноды в разборе
        tick = asyncio.create_task(collector.run_due_checks(factory, Settings()))
        for _ in range(100):
            await asyncio.sleep(0.05)
            async with factory() as other:
                if (await other.get(Check, cid)).last_status == "down":
                    break
        else:
            raise AssertionError("проход проверок ждет замок сервера")
        (await s.get(Check, cid, with_for_update=True, populate_existing=True)).last_inside = {"ts": "x"}
        await s.commit()
    assert await asyncio.wait_for(tick, 20) == 1
    async with factory() as s:
        assert (await s.get(Check, cid)).last_inside["server_id"] == sid


async def test_only_first_failure_asks_from_inside(client, auth_headers, monkeypatch):
    await _site_farm(client, auth_headers, 1)
    monkeypatch.setattr("app.checks.run_check", _down)
    factory = _app(client).state.session_factory
    for _ in range(2):
        await collector.run_due_checks(factory, Settings())
        async with factory() as s:
            (await s.scalar(select(Check))).last_checked_at = None
            await s.commit()
    async with factory() as s:
        assert await s.scalar(select(func.count()).select_from(ProbeRequest)) == 1
    assert await inside_probe.request_all(factory, [], datetime.now(timezone.utc)) == 0


async def test_answers_are_read_in_bulk(client, auth_headers):
    """Сотня ответов на проверки в одном отчете - столько же запросов в базу, сколько один."""
    sid, ah = await _server(client, auth_headers, "node-probes")
    factory = _app(client).state.session_factory
    now = datetime.now(timezone.utc)
    async with factory() as s:
        checks = [Check(name=f"c{i}", type="http", target=f"https://c{i}.example.test", probe_local=True,
                        probe_server_id=sid, extra_paths=["/a"]) for i in range(50)]
        s.add_all(checks)
        await s.flush()
        ids = [c.id for c in checks]
        paths = [t for c in checks for t in manual_probe.path_task_ids(c).values()]
        reqs = [ProbeRequest(check_id=i, server_id=sid, kind="inside", created_at=now) for i in ids]
        s.add_all(reqs)
        await s.commit()
        manual = [-q.id for q in reqs]

    async def send(tasks) -> int:
        with _queries(client) as seen:
            r = await client.post("/api/agent/site-probe-result", headers=ah, json={
                "site_probes": [{"id": t, "code": 200, "latency_ms": 3} for t in tasks[:50]]})
        assert r.status_code == 200, r.text
        return len([q for q in seen if q.lstrip().upper().startswith("SELECT")])

    few = await send([ids[0], paths[0], manual[0]])
    many = 0
    for part in (ids, paths, manual):
        many = max(many, await send(part))
    assert many <= few
    async with factory() as s:
        assert await s.scalar(select(func.count()).select_from(AgentProbe)) == 50
        assert await s.scalar(select(func.count()).select_from(AgentPathProbe)) == 50
        assert await s.scalar(select(func.count()).select_from(ProbeRequest).where(ProbeRequest.ts.is_not(None))) == 50


async def test_foreign_answers_do_not_touch_other_monitors(client, auth_headers):
    sid, ah = await _server(client, auth_headers, "node-a")
    other, _ = await _server(client, auth_headers, "node-b")
    factory = _app(client).state.session_factory
    async with factory() as s:
        c = Check(name="c", type="http", target="https://c.example.test", probe_local=True, probe_server_id=other)
        s.add(c)
        await s.flush()
        q = ProbeRequest(check_id=c.id, server_id=other, created_at=datetime.now(timezone.utc))
        s.add(q)
        await s.commit()
        cid, qid = c.id, q.id
    r = await client.post("/api/agent/site-probe-result", headers=ah, json={
        "site_probes": [{"id": -qid, "code": 200}, {"id": cid, "code": 200}]})
    assert r.status_code == 200
    async with factory() as s:
        assert (await s.get(ProbeRequest, qid)).ts is None and await s.get(AgentProbe, cid) is None


async def test_server_list_is_built_in_a_thread_and_respects_access(client, auth_headers, monkeypatch):
    _, ah = await _server(client, auth_headers, "node-a", "alpha")
    await _server(client, auth_headers, "node-b", "beta")
    assert (await client.post("/api/agent/report", headers=ah, json=_report(
        kube={"access": True, "pods": [{"ns": "n", "name": "p", "last": {"log": "secret line"}}]}))).status_code == 200
    threads = []
    orig = servers_api._out

    def spy(*a, **k):
        threads.append(threading.current_thread() is threading.main_thread())
        return orig(*a, **k)

    monkeypatch.setattr(servers_api, "_out", spy)
    r = await client.get("/api/servers", headers=auth_headers)
    assert r.headers["content-type"] == "application/json"
    assert [x["name"] for x in r.json()] == ["node-a", "node-b"] and "secret line" in r.text
    assert threads == [False, False]
    # учетка с группой и без права на логи: свой ответ, даже когда просят одновременно
    pw = "Viewer-pass-2026"
    assert (await client.post("/api/users", headers=auth_headers, json={
        "username": "watcher", "password": pw, "role": "viewer", "server_groups": ["alpha"]})).status_code in (200, 201)
    async with _app(client).state.session_factory() as s:
        u = await s.scalar(select(User).where(User.username == "watcher"))
        assert not u.can_read_logs
    tok = (await client.post("/api/auth/login", json={"username": "watcher", "password": pw})).json()["access_token"]
    mine = {"Authorization": f"Bearer {tok}"}
    full, part = await asyncio.gather(client.get("/api/servers", headers=auth_headers), client.get("/api/servers", headers=mine))
    assert len(full.json()) == 2 and [x["name"] for x in part.json()] == ["node-a"] and "secret line" not in part.text


async def test_shared_work_never_returns_older_data():
    work, value, started = SharedWork(), {"v": 0}, []

    async def make():
        v = value["v"]
        started.append(v)
        await asyncio.sleep(0.05)
        return json.dumps(v).encode()

    first = asyncio.create_task(work.get("k", make))
    await asyncio.sleep(0.01)
    value["v"] = 1  # изменение сохранено, пока считается первый ответ
    rest = [asyncio.create_task(work.get("k", make)) for _ in range(5)]
    await asyncio.sleep(0)
    rest[0].cancel()  # вкладку закрыли - остальные дождутся
    assert await first == b"0"
    assert await asyncio.gather(*rest[1:]) == [b"1"] * 4
    assert started == [0, 1]

    async def boom():
        raise RuntimeError("x")

    for _ in range(2):
        try:
            await work.get("k", boom)
        except RuntimeError:
            pass
        else:
            raise AssertionError
    assert await work.get("k", make) == b"1"


async def test_shared_work_does_not_queue_a_small_list_behind_a_big_one():
    work, done, running, most = SharedWork(), [], 0, 0

    async def make(name, sec):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(sec)
        running -= 1
        done.append(name)
        return name.encode()

    big = asyncio.create_task(work.get("all", lambda: make("big", 0.3)))
    await asyncio.sleep(0.01)
    assert await work.get("team", lambda: make("small", 0.01)) == b"small"
    assert not big.done()
    # разом - не больше двух, каждому набору прав - только свой ответ
    names = [f"g{i}" for i in range(6)]
    got = await asyncio.gather(*(work.get(n, lambda n=n: make(n, 0.02)) for n in names))
    assert got == [n.encode() for n in names] and most == 2
    assert await big == b"big" and not work._turns and not work._next  # noqa: SLF001


async def test_list_counts_software_once_per_server(client, auth_headers, monkeypatch):
    from app import software

    for name in ("node-a", "node-b"):
        _, ah = await _server(client, auth_headers, name)
        docker = {"present": True, "access": True, "containers": [
            {"name": "db", "image": "postgres:9.6", "state": "running", "status": "Up 3 days"}]}
        assert (await client.post("/api/agent/report", headers=ah, json=_report(docker=docker))).status_code == 200
    calls, real = [], software.inventory
    monkeypatch.setattr(software, "inventory", lambda *a, **k: calls.append(1) or real(*a, **k))
    rows = (await client.get("/api/servers", headers=auth_headers)).json()
    assert len(calls) == 2
    assert all(r["sw_advice"] and any("sw" in k for k in r["home_mutes"].values()) for r in rows)


def test_own_backups_are_evaluated_once_per_card(monkeypatch):
    calls = []
    orig = custom_backups.evaluate
    monkeypatch.setattr(custom_backups, "evaluate", lambda *a: calls.append(1) or orig(*a))
    now = datetime.now(timezone.utc)
    jobs = [{"id": f"j{i}", "name": f"b{i}", "kind": "cron", "schedule": "0 3 * * *"} for i in range(3)]
    srv = Server(name="n", last_report={"extras": {custom_backups.EXTRA_KEY: {"v": 1, "ts": now.timestamp(), "jobs": jobs}}})
    assert len(custom_backups.views(srv, now)) == 3
    custom_backups.views(srv, now)
    assert len(calls) == 3
    srv.custom_backup_ignored = ["j1"]
    assert [v.status == "ignored" for v in custom_backups.views(srv, now)].count(True) == 1
    custom_backups.views(srv, now + timedelta(minutes=1))
    assert len(calls) == 9
