"""413 чужому (большое тело без входа) - левый запрос, а не ошибка панели; 413 вошедшему и агенту с
верным токеном - наоборот. Файл *_pg.py: в CI идет и на PostgreSQL (pytest -m pg)."""
import gzip
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import body_limit, gzip_request, request_watch
from app.models import RequestStat
from tests.test_api_access import _server
from tests.test_branding import PNG_1PX, _put
from tests.test_panel_errors import _clean, _rows  # noqa: F401 - фикстура журнала

BIG = b'{"username": "' + b"a" * (body_limit.ANON_MAX + 10) + b'"}'
JSON = {"Content-Type": "application/json"}


def _from(ip: str) -> dict:
    return {**JSON, "X-Forwarded-For": f"{ip}, 172.18.0.5"}


@pytest.fixture
def one_minute(monkeypatch):
    now = datetime.now(timezone.utc).timestamp()
    monkeypatch.setattr(request_watch, "time", SimpleNamespace(time=lambda: now))
    request_watch.reset()
    yield
    request_watch.reset()


async def _stats(client) -> dict[str, RequestStat]:
    f = client._transport.app.state.session_factory  # noqa: SLF001
    await request_watch.flush(f)
    async with f() as s:
        return {r.key: r for r in await s.scalars(select(RequestStat))}


async def test_anonymous_flood_is_counted_and_not_journaled(client, one_minute):
    paths = ("/api/servers", "/api/auth/login", "/api/ansible/servers", "/api/agent/relay-wanted")
    for path in paths:
        for _ in range(15):
            r = await client.post(path, content=BIG, headers=_from("203.0.113.80"))
            assert r.status_code == 413, path
    row = (await _stats(client))["203.0.113.80"]
    assert (row.bad, row.codes) == (60, {"413": 60})
    assert set(row.paths) == {f"413 {p}" for p in paths}
    assert request_watch._over(next(iter(request_watch.aggregate([row]).values())), 0)
    assert "большие запросы без входа" in request_watch.hint(request_watch.aggregate([row])["203.0.113.80"], 0)
    assert await _rows(client) == []


async def test_own_agent_and_signed_in_user_are_not_strangers(client, auth_headers, one_minute, monkeypatch):
    _, ah = await _server(client, auth_headers, "node-a")
    monkeypatch.setattr(gzip_request, "_MAX_VALUES", 5)
    for _ in range(60):
        r = await client.post("/api/agent/report", content=gzip.compress(b'{"x":[0,0,0,0,0,0,0,0]}'),
                              headers={**ah, **_from("203.0.113.81"), "Content-Encoding": "gzip"})
        assert r.status_code == 413
    r = await _put(client, {**auth_headers, "X-Forwarded-For": "203.0.113.82, 172.18.0.5"}, PNG_1PX + b"\0" * (512 * 1024))
    assert r.status_code == 413
    # запросы агента считаются (всплеск), но не отказами; вошедший не считается вовсе
    stats = await _stats(client)
    assert stats["203.0.113.81"].bad == 0 and stats["203.0.113.81"].total == 60
    assert "203.0.113.82" not in stats
    # журнал ошибок панели: 413 вошедшего пишется как раньше
    rows = await _rows(client)
    assert [(x.kind, x.status, x.username) for x in rows] == [("api", 413, "admin")]
