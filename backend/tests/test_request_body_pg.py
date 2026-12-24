"""Тело запроса до проверки входа: чужое не читаем, сколько читаем - ограничено и без Content-Length,
ответ 422 короткий. Файл *_pg.py: в CI идет и на PostgreSQL (pytest -m pg)."""
import gzip
import json

import pytest
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from app.api.alert_rechecks import ResultIn
from app.models import Server
from app.schemas import AgentPackagesIn, AgentReportIn, AgentSiteProbesIn
from app.security import API_TOKEN_PREFIX
from tests.test_api_access import PW, _report, _server
from tests.test_api_tokens import ADMIN_PW

JSON = {"Content-Type": "application/json"}
KB = 1024
# кто берет токен из тела и кому тело не нужно вовсе; остальным POST /api/agent/* нужен заголовок
TOKEN_IN_BODY = ("relay-wanted", "gre-wanted", "mirror-wanted")


def _app(client):
    return client._transport.app  # noqa: SLF001


class Body:
    """Тело кусками без Content-Length (chunked); taken - сколько байт у клиента забрали."""

    def __init__(self, data: bytes, chunk: int = 16 * KB):
        self.data, self.chunk, self.taken = data, chunk, 0

    async def __aiter__(self):
        for i in range(0, len(self.data), self.chunk):
            part = self.data[i:i + self.chunk]
            self.taken += len(part)
            yield part


def _agent_posts(client) -> list[str]:
    paths = [p for p, ops in _app(client).openapi()["paths"].items() if p.startswith("/api/agent/") and "post" in ops]
    assert "/api/agent/report" in paths and "/api/agent/relay" in paths and "/api/agent/alert-recheck-result" in paths
    return [p for p in paths if "/push/" not in p and not p.endswith(TOKEN_IN_BODY)]


async def test_body_of_unknown_agent_is_not_read(client, auth_headers):
    """Каждый POST агента, и новый тоже: без токена, с чужим и с токеном выключенного сервера ответ
    401 приходит до первого байта тела, сжатого и нет."""
    sid, off = await _server(client, auth_headers, "node-off")
    async with _app(client).state.session_factory() as s:
        (await s.get(Server, sid)).enabled = False
        await s.commit()
    raw = json.dumps({"cpu_cores_pct": [{}] * 20_000}).encode()
    for path in _agent_posts(client):
        for who in ({}, {"Authorization": "Bearer fake-token-example"}, off):
            for data, enc in ((raw, {}), (gzip.compress(raw), {"Content-Encoding": "gzip"})):
                body = Body(data)
                r = await client.post(path, content=body, headers={**JSON, **who, **enc})
                assert (r.status_code, r.json(), body.taken) == (401, {"detail": "Неверный токен агента"}, 0), path


@pytest.mark.parametrize("chunked", [False, True])
@pytest.mark.parametrize("packed", [False, True])
async def test_large_report_of_a_known_agent_is_kept(client, auth_headers, packed, chunked):
    """Отчет большой ноды (512 ядер, тысячи интерфейсов, монтирований и сокетов) принимается целиком."""
    sid, ah = await _server(client, auth_headers, "node-big")
    rep = _report(
        cpu_cores_pct=[1.5] * 512,
        net_ifaces=[{"if": f"veth{i:06d}", "rx": 1.0, "tx": 2.0} for i in range(3000)],
        disks=[{"mount": f"/data/{i}", "used": 1, "total": 2} for i in range(500)],
        extras={"custom-backups": {"note": "x" * 700_000}},
        kube={"present": True, "access": True, "pods": [{"ns": "a", "name": f"pod-{i}"} for i in range(5000)]})
    raw = json.dumps(rep).encode()
    assert len(raw) > 1_000_000
    data, enc = (gzip.compress(raw), {"Content-Encoding": "gzip"}) if packed else (raw, {})
    r = await client.post("/api/agent/report", content=Body(data) if chunked else data, headers={**JSON, **ah, **enc})
    assert r.status_code == 200, r.text
    async with _app(client).state.session_factory() as s:
        last = (await s.get(Server, sid)).last_report
    assert len(last["cpu_cores_pct"]) == 512 and len(last["net_ifaces"]) == 3000


async def test_known_agent_body_has_a_limit(client, auth_headers):
    _, ah = await _server(client, auth_headers, "node-a")
    body = Body(b" " * (40 * KB * KB), 256 * KB)
    r = await client.post("/api/agent/report", content=body, headers={**JSON, **ah})
    assert r.status_code == 413 and body.taken <= 9 * KB * KB
    # результат docker/kube агент шлет несжатым и крупным: до обработчика доходит (команды такой нет - 404)
    big = json.dumps({"id": 1, "ok": True, "output": "x" * (12 * KB * KB)}).encode()
    for path in ("docker-result", "kube-result"):
        r = await client.post(f"/api/agent/{path}", content=Body(big, 256 * KB), headers={**JSON, **ah})
        assert r.status_code == 404, r.text


async def test_token_in_body_conditions(client, auth_headers):
    """relay-wanted, gre-wanted, mirror-wanted: токен в теле, как шлет curl --data-binary @-, без заголовка."""
    _, ah = await _server(client, auth_headers, "node-a")
    token = ah["Authorization"].removeprefix("Bearer ")
    form = {"Content-Type": "application/x-www-form-urlencoded"}
    for name in TOKEN_IN_BODY:
        path = f"/api/agent/{name}"
        r = await client.post(path, content=f"{token}\n".encode(), headers=form)
        assert (r.status_code, r.text) == (200, "no"), name
        for data in (b"", b"fake-token-example\n"):
            assert (await client.post(path, content=data, headers=form)).status_code == 401
        body = Body(b"x" * (4 * KB * KB), KB)
        r = await client.post(path, content=body, headers=form)
        assert r.status_code == 413 and body.taken <= 8 * KB, name


async def test_push_signal_with_a_body_needs_no_agent_token(client):
    body = Body(b"x" * 100_000)
    r = await client.post("/api/agent/push/fake-push-token-0001", content=body)
    assert (r.status_code, r.json()["detail"], body.taken) == (404, "unknown push token", 0)


N = 5000
BAD_BODIES = {
    "cpu_cores_pct": (AgentReportIn, {"cpu_cores_pct": [{}] * N}),
    "disks": (AgentReportIn, {"disks": [1] * N}),
    "db_engines": (AgentReportIn, {"db_engines": [1] * N}),
    "flux": (AgentReportIn, {"flux": [1] * N}),
    "ips": (AgentReportIn, {"ips": [1] * N}),
    "caps": (AgentReportIn, {"caps": {str(i): {} for i in range(N)}}),
    "packages": (AgentPackagesIn, {"h": "a", "part": 0, "parts": 1, "items": [[1] * N] * 3}),
    "site_probes": (AgentSiteProbesIn, {"site_probes": [1] * N}),
    "recheck": (ResultIn, {"id": "0" * 32, "ok": True} | {f"k{i}": 1 for i in range(N)}),
}


@pytest.mark.parametrize("name", BAD_BODIES)
def test_malformed_body_does_not_build_an_error_per_element(name):
    """Отчет с верным токеном (взломанная нода): ошибок не по числу элементов, их построение и
    занимало панель."""
    model, data = BAD_BODIES[name]
    with pytest.raises(ValidationError) as e:
        model.model_validate(data)
    assert e.value.error_count() <= 20


def test_every_list_of_the_report_stops_at_the_first_bad_item():
    for name, f in AgentReportIn.model_fields.items():
        if name == "nulled":  # не из тела: заполняет разбор
            continue
        if "list[" in str(f.annotation) or "List[" in str(f.annotation):
            with pytest.raises(ValidationError) as e:
                AgentReportIn.model_validate({name: [None] * N})
            assert e.value.error_count() <= 20, name


async def test_malformed_report_of_a_known_agent_gets_a_short_answer(client, auth_headers):
    _, ah = await _server(client, auth_headers, "node-a")
    r = await client.post("/api/agent/report", json={"cpu_cores_pct": [{}] * 100_000}, headers=ah)
    assert r.status_code == 422 and len(r.content) < 1000


async def test_422_is_short_and_does_not_repeat_the_input(client, auth_headers):
    typed = "typed-by-user-" + "z" * 2000
    r = await client.post("/api/auth/login", json={"username": {"x": typed}, "password": [typed]})
    assert r.status_code == 422 and "typed-by-user" not in r.text
    detail = r.json()["detail"]
    assert [e["loc"] for e in detail] == [["body", "username"], ["body", "password"]]
    assert all(set(e) == {"type", "loc", "msg"} for e in detail)
    # ctx нужен фронту для текста ошибки ("не меньше 60")
    r = await client.post("/api/users", json={"username": "u1", "password": "short", "role": "viewer"}, headers=auth_headers)
    assert r.json()["detail"][0]["ctx"] == {"min_length": 12}


async def test_422_keeps_the_first_errors_and_cuts_long_strings():
    from app.body_limit import invalid_request

    err = {"type": "value_error", "loc": ("body", "k" * 9000, 3), "msg": "m" * 9000, "input": "typed-by-user",
           "ctx": {"error": ValueError("x"), "expected": "e" * 9000}}
    r = await invalid_request(None, RequestValidationError([err] * 5000))
    detail = json.loads(r.body)["detail"]
    assert len(detail) == 20 and len(r.body) < 40 * KB and b"typed-by-user" not in r.body
    assert detail[0]["loc"][0] == "body" and detail[0]["loc"][2] == 3 and detail[0]["ctx"]["error"] == {}


async def test_large_body_needs_a_sign_in(client, auth_headers):
    """Тело больше 64 КБ читается только у запроса со входом: FastAPI разбирает JSON до проверки входа."""
    big = json.dumps({"name": "node-junk", "junk": "x" * 300_000}).encode()
    for path in ("/api/auth/login", "/api/servers", "/api/ansible/servers"):
        body = Body(big)
        r = await client.post(path, content=body, headers=JSON)
        assert (r.status_code, r.json()["detail"]) == (413, "Слишком большое тело"), path
        assert body.taken <= 96 * KB, path
    # вход истек или токен чужой - 401, как у любого запроса: фронт просит войти заново
    for token in ("not-a-session", API_TOKEN_PREFIX + "x" * 20):
        body = Body(big)
        r = await client.post("/api/servers", content=body, headers={**JSON, "Authorization": f"Bearer {token}"})
        assert r.status_code == 401 and body.taken <= 96 * KB
    r = await client.post("/api/servers", content=Body(big), headers={**JSON, **auth_headers})
    assert r.status_code == 201, r.text


async def test_large_body_with_api_token_and_impersonation(client, auth_headers):
    big = json.dumps({"name": "node-junk", "junk": "x" * 300_000}).encode()
    r = await client.post("/api/users", headers=auth_headers,
                          json={"username": "ed", "password": PW, "role": "editor"})
    uid = r.json()["id"]
    r = await client.post("/api/api-tokens", headers=auth_headers, json={
        "username": "ed", "name": "ci", "scope": "write", "password": ADMIN_PW})
    assert r.status_code == 201, r.text
    api = {"Authorization": f"Bearer {r.json()['token']}"}
    r = await client.post("/api/servers", content=Body(big), headers={**JSON, **api})
    assert r.status_code == 201, r.text
    r = await client.post(f"/api/users/{uid}/impersonate", headers=auth_headers)
    imp = {"Authorization": f"Bearer {r.json()['access_token']}"}
    # вход под чужой учеткой - только просмотр: отказ по правам, а не по размеру
    r = await client.post("/api/servers", content=Body(big), headers={**JSON, **imp})
    assert r.status_code == 403, r.text


async def test_login_field_limits(client):
    async def login(password: str) -> int:
        return (await client.post("/api/auth/login", json={"username": "admin", "password": password})).status_code

    assert await login("p" * 128) == 401  # пароль наибольшей длины, какую принимает форма учетки
    assert await login("p" * 1025) == 422
