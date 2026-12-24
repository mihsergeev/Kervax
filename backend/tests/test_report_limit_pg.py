"""Предел отчета: большая нода проходит с запасом, а отказ виден в карточке сервера, а не выглядит
простой недоступностью. Файл *_pg.py: в CI идет и на PostgreSQL (pytest -m pg)."""
import asyncio
import gzip
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import gzip_request, report_refused
from app.models import Server
from tests.test_api_access import _report, _server

JSON = {"Content-Type": "application/json"}


@pytest.fixture(autouse=True)
def _fresh():
    report_refused._noted.clear()


def _pod(i: int) -> dict:
    return {"ns": f"team-{i % 60}", "name": f"service-{i % 700}-7d9f8b6c5d-{i:05x}", "phase": "Running", "ready": True,
            "restarts": i % 7, "node": f"worker-{i % 80:03d}.example.test", "owner": "ReplicaSet", "u": f"{i:08x}",
            "use": {"cpu": 0.12, "mem": 256 << 20}, "ctrl": f"deployment/service-{i % 700}", "nolim": True, "noprobe": True,
            "last": {"c": "app", "r": "Error", "x": 1, "log": "connection refused, retrying, giving up", "ts": 1}}


async def _post(client, ah, body: bytes, packed: bool = True):
    head = {**JSON, **ah, **({"Content-Encoding": "gzip"} if packed else {})}
    return await client.post("/api/agent/report", content=gzip.compress(body, 1) if packed else body, headers=head)


async def _refused(client, auth_headers, sid: int) -> list[str]:
    one = (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()["problems"]
    many = next(x for x in (await client.get("/api/servers", headers=auth_headers)).json() if x["id"] == sid)["problems"]
    a, b = ([p["text"] for p in ps if p["mute"] == "report_data:refused"] for ps in (one, many))
    assert a == b
    return a


async def test_biggest_cluster_fits_with_room(client, auth_headers):
    sid, ah = await _server(client, auth_headers, "control-plane")
    pods = [_pod(i) for i in range(5000)]
    body = json.dumps(_report(kube={"present": True, "access": True, "pods_complete": True, "pods": pods})).encode()
    assert len(body) * 2 < gzip_request._MAX_DECOMPRESSED and body.count(b",") * 3 < gzip_request._MAX_VALUES
    for packed in (True, False):
        assert (await _post(client, ah, body, packed)).status_code == 200
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        assert len((await s.get(Server, sid)).last_report["kube"]["pods"]) == 5000
    assert await _refused(client, auth_headers, sid) == []


@pytest.mark.parametrize("packed", [True, False])
async def test_refused_report_is_explained_on_the_card(client, auth_headers, packed):
    sid, ah = await _server(client, auth_headers, "node-big")
    other, _ = await _server(client, auth_headers, "node-ok")
    ok = json.dumps(_report()).encode()
    assert (await _post(client, ah, ok, packed)).status_code == 200
    many = json.dumps(_report(extras={"x": [0] * (gzip_request._MAX_VALUES + 10)})).encode()
    r = await _post(client, ah, many, packed)
    assert r.status_code == 413 and "значений" in r.json()["detail"]
    text = await _refused(client, auth_headers, sid)
    assert len(text) == 1 and "не принимает отчет агента" in text[0] and "400000" in text[0]
    assert await _refused(client, auth_headers, other) == []
    # следующий обычный отчет снимает пункт
    assert (await _post(client, ah, ok, packed)).status_code == 200
    assert await _refused(client, auth_headers, sid) == []


async def test_oversized_report_is_explained_too(client, auth_headers):
    sid, ah = await _server(client, auth_headers, "node-big")
    huge = json.dumps(_report(extras={"x": "a" * gzip_request._MAX_DECOMPRESSED})).encode()
    r = await _post(client, ah, huge)
    assert r.status_code == 413 and "8 МБ" in r.json()["detail"]
    assert "8 МБ" in (await _refused(client, auth_headers, sid))[0]


async def test_other_agent_endpoints_keep_their_limits(client, auth_headers):
    """Логи контейнера в ответе на команду - мегабайты текста с запятыми: предел значений не про них."""
    _, ah = await _server(client, auth_headers, "node-logs")
    body = json.dumps({"id": 1, "ok": True, "output": ",".join("a" for _ in range(gzip_request._MAX_VALUES + 10))}).encode()
    for packed in (True, False):
        head = {**JSON, **ah, **({"Content-Encoding": "gzip"} if packed else {})}
        r = await client.post("/api/agent/docker-result", content=gzip.compress(body, 1) if packed else body, headers=head)
        assert r.status_code != 413


async def test_simultaneous_refusals_are_all_kept(client, auth_headers, monkeypatch):
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    await asyncio.gather(*(report_refused.note(factory, i, f"why {i}") for i in range(1, 9)),
                         *(report_refused.note(factory, i, "again") for i in range(1, 9)))
    async with factory() as s:
        assert {k: v["why"] for k, v in (await report_refused.load(s)).items()} == {str(i): f"why {i}" for i in range(1, 9)}

    # база не приняла запись - следующий отказ пробует снова, а не молчит минуту
    async def down(*a):
        raise RuntimeError("no database")

    with monkeypatch.context() as m:
        m.setattr(report_refused.settings_store, "set_raw", down)
        await report_refused.note(factory, 9, "lost")
    await report_refused.note(factory, 9, "kept")
    async with factory() as s:
        assert (await report_refused.load(s))["9"]["why"] == "kept"


async def test_refusals_are_not_written_every_request(client, auth_headers):
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    await report_refused.note(factory, 7, "a")
    await report_refused.note(factory, 7, "b")
    await report_refused.note(factory, 8, "c")
    async with factory() as s:
        notes = await report_refused.load(s)
    assert {k: v["why"] for k, v in notes.items()} == {"7": "a", "8": "c"}
    now = datetime.now(timezone.utc)
    assert report_refused.issue(Server(id=7, last_seen=now + timedelta(seconds=5)), notes) is None
    assert report_refused.issue(Server(id=7, last_seen=now - timedelta(minutes=5)), notes)["level"] == 2
    assert report_refused.issue(Server(id=9), notes) is None


async def test_offline_alert_says_the_panel_refuses_the_report(tmp_path, monkeypatch):
    from app import collector
    from app.alerts import full_text
    from tests.test_alert_repeat import _env

    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        now = datetime.now(timezone.utc)
        async with factory() as s:
            srv = (await s.scalars(select(Server))).one()
            srv.last_seen, sid = now - timedelta(minutes=40), srv.id
            await s.commit()
        await report_refused.note(factory, sid, "больше 400000 значений")
        await collector.evaluate_servers(factory, cfg, now)
        await collector.evaluate_servers(factory, cfg, now + timedelta(minutes=5))
        assert len(sent) == 1
        for text in (str(sent[0]), full_text(sent[0])):
            assert "не принимает отчет агента" in text and "400000" in text and "не шлёт" not in text
    finally:
        await engine.dispose()


async def test_deleted_server_leaves_no_refusal(client, auth_headers):
    sid, _ah = await _server(client, auth_headers, "node-big")
    other, _ = await _server(client, auth_headers, "node-ok")
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    for i in (sid, other):
        await report_refused.note(factory, i, "a")
    assert (await client.delete(f"/api/servers/{sid}", headers=auth_headers)).status_code == 204
    async with factory() as s:
        assert set(await report_refused.load(s)) == {str(other)}
