"""Странный ввод - 4xx, а не 500: NUL в строках, id больше int4, время вне календаря. SQLite все это
принимает молча, а PostgreSQL отказывал ("invalid byte sequence 0x00", "value out of int32 range"), и
панель отвечала 500. Файл *_pg.py: в CI идет и на PostgreSQL (pytest -m pg)."""
import json

import pytest
from sqlalchemy.exc import DBAPIError

from app.models import BackupCommand, DockerCommand, Server
from tests.test_api_access import _report, _server

BIG = 2**31


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def test_agent_report_with_nul_is_kept_without_nul(client, auth_headers):
    """os/local_ip идут в колонки, имена контейнеров - в last_report и дальше в тексты алертов"""
    sid, ah = await _server(client, auth_headers, "node-nul")
    r = await client.post("/api/agent/report", headers=ah, json=_report(
        os="Ubuntu\x00 24.04", local_ip="10.0.0.1\x00", docker={
            "present": True, "access": True, "containers": [{"name": "c\x00", "state": "running", "image": "i"}]}))
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        srv = await s.get(Server, sid)
        assert srv.os == "Ubuntu\ufffd 24.04" and srv.local_ip == "10.0.0.1\ufffd"
        assert "\\u0000" not in json.dumps(srv.last_report)
        assert srv.last_report["docker"]["containers"][0]["name"] == "c\ufffd"


async def test_command_output_with_nul_is_saved(client, auth_headers):
    """docker logs бинарного вывода: раньше 500, а команда навсегда "идет"."""
    sid, ah = await _server(client, auth_headers, "node-logs")
    async with _factory(client)() as s:
        c = DockerCommand(server_id=sid, container="app", action="logs", status="running")
        b = BackupCommand(server_id=sid, action="run_now", status="running")
        s.add_all([c, b])
        await s.commit()
        cid, bid = c.id, b.id
    r = await client.post("/api/agent/docker-result", json={"id": cid, "ok": True, "output": "a\x00b\n"}, headers=ah)
    assert r.status_code == 200, r.text
    r = await client.post("/api/agent/backup-result", json={"id": bid, "ok": False, "output": "x\x00y"}, headers=ah)
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        c, b = await s.get(DockerCommand, cid), await s.get(BackupCommand, bid)
        assert (c.status, c.result) == ("done", "a\ufffdb\n")
        assert b.status == "error" and "\x00" not in b.result and "\ufffd" in b.result


async def test_nul_in_human_input_is_not_500(client, auth_headers):
    sid, _ = await _server(client, auth_headers, "node-m")
    calls = [
        ("POST", "/api/servers", {"name": "a\x00b"}),
        ("POST", "/api/checks", {"name": "c\x00", "type": "http", "target": "https://example.com/"}),
        ("POST", "/api/maintenance", {"title": "t\x00", "server_ids": [sid], "starts_at": "2030-01-01T00:00:00Z",
                                      "ends_at": "2030-01-01T01:00:00Z"}),
    ]
    for method, url, body in calls:
        r = await client.request(method, url, json=body, headers=auth_headers)
        assert r.status_code < 500, (url, r.text)
        assert "SQL" not in r.text and "asyncpg" not in r.text
    r = await client.post("/api/auth/login", json={"username": "ad\x00min", "password": "x"})
    assert r.status_code in (401, 422), r.text
    r = await client.get("/api/alert-history", params={"q": "a\x00"}, headers=auth_headers)
    assert r.status_code < 500, r.text


async def test_ids_beyond_int4_are_not_500(client, auth_headers):
    sid, _ = await _server(client, auth_headers, "node-a")
    for method, url, body in (
        ("GET", f"/api/servers/{BIG}", None),
        ("GET", f"/api/checks/{BIG}", None),
        ("DELETE", f"/api/maintenance/{BIG}", None),
        ("POST", f"/api/servers/{sid}/links", {"target_server_id": BIG, "host": "example.com", "port": 443}),
        ("POST", f"/api/servers/{sid}/backup/setup", {"backup_server_id": BIG}),
    ):
        r = await client.request(method, url, json=body, headers=auth_headers)
        assert 400 <= r.status_code < 500, (url, r.status_code, r.text)


def _req(path: str, method: str = "POST"):
    from starlette.requests import Request
    return Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b""})


async def test_db_value_errors_answer_422_without_sql():
    from app.main import _bad_db_value

    class Nul(Exception):
        sqlstate = "22021"

    r = await _bad_db_value(_req("/api/servers"), DBAPIError("INSERT INTO servers", {"name": "a"}, Nul("invalid byte")))
    assert r.status_code == 422 and b"INSERT" not in r.body

    class TooLong(Exception):
        sqlstate = "22001"

    # агент и ansible: их ввод панель чистит сама, отказ базы - ее ошибка, 500 и журнал ошибок
    # панели (422 от машины журнал не пишет - отчет терялся бы молча)
    for path in ("/api/agent/report", "/api/ansible/servers"):
        with pytest.raises(DBAPIError):
            await _bad_db_value(_req(path), DBAPIError("UPDATE servers", {}, TooLong("value too long")))

    class Unique(Exception):
        sqlstate = "23505"

    # прочие ошибки базы - как были: исключение (500 и запись в журнал ошибок панели)
    with pytest.raises(DBAPIError):
        await _bad_db_value(_req("/api/servers"), DBAPIError("INSERT", {}, Unique("duplicate key")))


@pytest.mark.parametrize("ts", ["1e300", "-1e300", "inf", "nan", "1e18", "-1"])
async def test_history_range_outside_calendar_is_422(client, auth_headers, ts):
    """from_ts/to_ts 1e300 или inf роняли datetime.fromtimestamp (OverflowError/OSError) в 500"""
    sid, _ = await _server(client, auth_headers, "node-a")
    r = await client.post("/api/checks", json={"name": "c1", "type": "http", "target": "https://example.com/"},
                          headers=auth_headers)
    cid = r.json()["id"]
    for url in (f"/api/servers/{sid}/metrics", f"/api/checks/{cid}/history"):
        r = await client.get(url, params={"from_ts": ts, "to_ts": "1700003600"}, headers=auth_headers)
        assert r.status_code == 422, (url, r.text)
        r = await client.get(url, params={"from_ts": "1700000000", "to_ts": ts}, headers=auth_headers)
        assert r.status_code == 422, (url, r.text)
    r = await client.get(f"/api/checks/{cid}/history", params={"from_ts": 1700000000, "to_ts": 1700003600},
                         headers=auth_headers)
    assert r.status_code == 200
