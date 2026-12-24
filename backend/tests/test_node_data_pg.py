"""Данные ноды и чужих сайтов, которые PostgreSQL не примет или из-за которых потом падает чтение по
всему парку: половины суррогатных пар, NUL, огромные числа, вложенность. Файл *_pg.py: в CI идет и
на PostgreSQL (pytest -m pg) - SQLite все это принимает молча."""
import json

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from app import gre, relay, report_data
from app.checks import CheckOutcome
from app.models import AppSetting, BackupCommand, Check, DockerCommand, KubeCommand, Server
from app.schemas import FromNode
from tests.test_api_access import _report, _server

HALF, NUL, SUB = "\ud83d", "\x00", report_data.NUL_SUB
JSON = {"Content-Type": "application/json"}


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


def _deep(n: int, leaf="x"):
    for _ in range(n):
        leaf = {"a": leaf}
    return leaf


async def _post(client, path: str, body, headers: dict):
    """json.dumps пишет суррогат как \\ud83d - так его и шлет helper; httpx сам такое не кодирует"""
    return await client.post(path, content=json.dumps(body), headers={**JSON, **headers})


def _routes(routes, prefix=""):
    for r in routes:
        if isinstance(r, APIRoute):
            yield prefix + r.path, r
        else:
            inner = getattr(r, "original_router", None) or r
            yield from _routes(getattr(inner, "routes", []), prefix)


def test_every_agent_body_is_cleaned():
    """Новый путь приема от ноды не остается без очистки: тело - наследник FromNode. relay и gre берут
    dict и чистят его в helper_status; *-wanted и опросы очереди тело в базу не пишут."""
    from app.api import alert_rechecks, bsrv_mirror, servers
    from app.api import gre as gre_api
    from app.api import relay as relay_api

    raw, seen = set(), set()
    for mod in (servers, alert_rechecks, gre_api, relay_api, bsrv_mirror):
        for path, r in _routes(mod.agent_router.routes):
            if "POST" not in r.methods or r.body_field is None:
                continue
            t = r.body_field.field_info.annotation
            name = path.rsplit("/", 1)[-1]
            if isinstance(t, type) and issubclass(t, FromNode):
                seen.add(name)
            else:
                raw.add(name)
    assert {"report", "packages", "site-probe-result", "docker-result", "kube-result", "backup-result",
            "alert-recheck-result", "going-down"} <= seen
    assert raw <= {"relay", "gre", "relay-wanted", "gre-wanted", "mirror-wanted"}
    bad = {"version": f"1{HALF}", "firewall": "ufw", "error": f"e{NUL}{HALF}", "local_ip": "192.0.2.7",
           "conns": 10**400, "denied": 10**400, "clients": 1}
    for status in (relay.helper_status(bad), gre.helper_status(bad)):
        assert status["error"] == f"e{SUB}{SUB}" and status["version"] == f"1{SUB}"


def test_nul_free():
    f = report_data.nul_free
    whole = {"имя": "кот 🐈", "n": [1, -2.5, None, True, 2**70], "d": _deep(report_data.MAX_DEPTH - 2)}
    assert f(whole) == whole
    assert f({f"k{HALF}": [f"a{NUL}", "\ud83d\ude00", "\ude00\ud83d"]}) == {f"k{SUB}": [f"a{SUB}", "😀", SUB * 2]}
    assert f([10**400, -10**400, 5]) == [None, None, 5]
    assert "x" not in json.dumps(f(_deep(3000)))


def test_json_column_serializer():
    j = report_data.to_json
    assert j({"a": "кот 🐈", "b": [1, None]}) == json.dumps({"a": "кот 🐈", "b": [1, None]})
    assert json.loads(j({"a": f"{NUL}{HALF}"})) == {"a": SUB * 2}
    assert json.loads(j([1.5, float("nan")])) == [1.5, None]


async def test_one_odd_report_does_not_close_the_fleet(client, auth_headers):
    """Половина пары, глубокая вложенность и число длиннее float в отчете одной ноды: отчет принят,
    остальное в нем цело, список серверов и запросы к полям отчетов по парку работают."""
    sid, ah = await _server(client, auth_headers, "node-odd")
    ok, ok_h = await _server(client, auth_headers, "node-ok")
    assert (await _post(client, "/api/agent/report", _report(), ok_h)).status_code == 200
    odd = {"half": {"extras": {"cron": {"v": 1, "jobs": [{"cmd": f"echo {HALF}", f"k{HALF}": 1}]}, "ok": {"n": 7}}},
           "deep": {"extras": {"cron": _deep(400), "ok": {"n": 7}}},
           "huge": {"extras": {"cron": {"v": 1, "ts": 10**400}, "ok": {"n": 7}}, "uptime_seconds": 10**400}}
    for name, kw in odd.items():
        r = await _post(client, "/api/agent/report", _report(**kw), ah)
        assert r.status_code == 200, (name, r.text)
        async with _factory(client)() as s:
            rows = dict((await s.execute(select(
                Server.id, Server.last_report["extras"]["ok"]["n"].as_integer()))).all())
        assert rows == {sid: 7, ok: None}, name
        r = await client.get("/api/servers", headers=auth_headers)
        assert r.status_code == 200 and {x["name"] for x in r.json()} == {"node-odd", "node-ok"}, name


async def test_command_results_with_half_pair_are_saved(client, auth_headers):
    """Иначе ответ 500, а команда навсегда "выполняется"."""
    sid, ah = await _server(client, auth_headers, "node-cmd")
    async with _factory(client)() as s:
        cmds = {"docker": DockerCommand(server_id=sid, container="app", action="logs", status="running"),
                "kube": KubeCommand(server_id=sid, ns="n", kind="pod", name="p", action="logs", status="running"),
                "backup": BackupCommand(server_id=sid, action="run_now", status="running")}
        s.add_all(cmds.values())
        await s.commit()
        ids = {k: c.id for k, c in cmds.items()}
    for kind, cid in ids.items():
        r = await _post(client, f"/api/agent/{kind}-result", {"id": cid, "ok": True, "output": f"a{HALF}b{NUL}"}, ah)
        assert r.status_code == 200, (kind, r.text)
    async with _factory(client)() as s:
        for kind, c in cmds.items():
            assert (await s.get(type(c), ids[kind])).result.startswith(f"a{SUB}b{SUB}"), kind


@pytest.mark.parametrize("bad", [NUL, HALF])
async def test_answer_of_a_foreign_site_is_storable(client, auth_headers, bad):
    """Заголовок, TXT или адрес перехода с NUL пишет владелец чужого домена: итог проверки сохраняется."""
    out = CheckOutcome("down", message=f"a{bad}b", answers=[f"v={bad}"])
    out.message = f"{out.message} - {bad}"
    out.ip_results = [{"ip": "192.0.2.1", "message": bad}]
    async with _factory(client)() as s:
        c = Check(name="site", type="http", target="https://site.example.test/", last_status=out.status,
                  last_message=out.message, last_ip_results=out.ip_results)
        s.add(c)
        s.add(AppSetting(key="t", value=json.dumps(out.answers)))
        await s.commit()
        got = await s.scalar(select(Check).where(Check.id == c.id).execution_options(populate_existing=True))
        assert got.last_message == f"a{SUB}b - {SUB}" and got.last_ip_results[0]["message"] == SUB
        assert out.answers == [f"v={SUB}"]
