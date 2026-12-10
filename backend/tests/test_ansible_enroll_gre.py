"""Ansible заводит сервер через GRE и продолжает оборванную установку (POST /api/ansible/servers
с gre и resume, GET /api/ansible/servers/{id}/gre).

Было: на нодах за DPI, который замораживает соединение с панелью после ~16 КБ, роль kervax_agent
ставила агента напрямую и висела, а путь "Через GRE" был только в окне установки. Оборванная
установка оставляла сервер без агента, повторный запуск роли получал 409, и запись удаляли руками.
Стало: gre включает серверу GRE при заведении (как кнопка в окне), роль ждет хост панели ручкой
.../gre; resume выдает новый токен серверу, агент которого ни разу не отчитывался.
"""

import time
from pathlib import Path

import pytest
from sqlalchemy import update

from app import gre
from app.api import ansible
from app.config import get_settings
from app.models import Check, Server
from app.security import hash_agent_token
from tests.test_ansible_enroll import _audit, _bearer, _issue, _store_access, _stored_access

REPORT = {"hostname": "vm", "os": "Ubuntu", "agent_version": "2.10", "cpu_percent": 5, "mem_used": 1, "mem_total": 2}


def _data() -> Path:
    return Path(get_settings().data_dir)


def _tunnels() -> list[str]:
    return (_data() / "gre_tunnels").read_text(encoding="utf-8").splitlines()


def _allow() -> list[str]:
    return (_data() / "agent_allow_ips").read_text(encoding="utf-8").splitlines()


def _applied(*lines: str) -> None:
    (_data() / "gre_tunnels.applied").write_text(
        f"# kervax-gre fw=ufw ts={int(time.time())}\n" + "".join(x + "\n" for x in lines), encoding="utf-8")


async def _server(client, sid: int) -> Server:
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        return await session.get(Server, sid)


async def _servers(client, auth_headers) -> list[str]:
    return sorted(s["name"] for s in (await client.get("/api/servers", headers=auth_headers)).json())


async def _used_at(client, auth_headers):
    return (await client.get("/api/settings/ansible", headers=auth_headers)).json()["used_at"]


async def _enroll(client, token: str, **body):
    return await client.post("/api/ansible/servers", headers=_bearer(token), json=body)


# --- gre при заведении ---


async def test_enroll_with_gre_switches_the_tunnel_on(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="dpi-01.example.test", agent_ip="198.51.100.10", gre=True)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["resumed"] is False
    sid = body["server"]["id"]
    # хостовый скрипт не отвечает: команды через туннель еще нет, роль ждет
    assert body["gre"] == {"state": "host_missing", "cmd": "", "connect": "", "error": "", "age": None,
                           "net": "10.254.0.0/30"}
    assert body["server"]["gre_enabled"] is True
    srv = await _server(client, sid)
    assert (srv.gre_enabled, srv.gre_net, srv.gre_peer, srv.gre_agent_at) == (True, "10.254.0.0/30", "198.51.100.10", None)
    assert f"kvxg{sid} 198.51.100.10 10.254.0.1/30 10.254.0.2" in _tunnels()
    assert _allow() == ["198.51.100.10"]
    on, = await _audit(client, "gre_on")
    assert (on.username, on.target, on.detail) == ("ansible-token", "dpi-01.example.test", "10.254.0.0/30")
    assert len(await _audit(client, "server_create")) == 1

    # хост поднял свою сторону: ручка опроса отдает начало команды и адрес панели в туннеле
    _applied(f"kvxg{sid} 198.51.100.10 203.0.113.5 ok")
    r = await client.get(f"/api/ansible/servers/{sid}/gre", headers=_bearer(token))
    assert r.status_code == 200, r.text
    g = r.json()
    assert (g["state"], g["connect"], g["net"]) == ("ready", "10.254.0.1", "10.254.0.0/30")
    assert g["cmd"].endswith("' - 203.0.113.5 10.254.0.2/30 198.51.100.10")

    # второй сервер получает следующую /30
    r = await _enroll(client, token, name="dpi-02.example.test", agent_ip="198.51.100.11", gre=True)
    assert r.status_code == 201 and r.json()["gre"]["net"] == "10.254.0.4/30"


async def test_enroll_without_gre_answers_null(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="vm-01.example.test", agent_ip="198.51.100.10")
    assert r.status_code == 201 and r.json()["gre"] is None and r.json()["resumed"] is False
    assert r.json()["server"]["gre_enabled"] is False
    assert not (_data() / "gre_tunnels").exists()
    assert await _audit(client, "gre_on") == []


@pytest.mark.parametrize("ip", ["", "10.20.0.5", "192.168.1.10", "100.64.0.9", "2001:db8::10"])
async def test_gre_without_a_public_ipv4_creates_nothing(client, auth_headers, ip):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="dpi-03.example.test", agent_ip=ip, gre=True)
    assert r.status_code == 400, r.text
    assert "публичный IPv4" in r.json()["detail"] and "agent_ip" in r.json()["detail"]
    assert await _servers(client, auth_headers) == []
    assert await _audit(client, "server_create") == []
    # отказ не отмечает использование токена
    assert await _used_at(client, auth_headers) is None


async def test_taken_tunnel_network_is_allocated_again(client, auth_headers, monkeypatch):
    """Ту же /30 между выбором и коммитом взял другой сервер: запрос повторяется с отметки токена и
    получает следующую сеть, а не 500 или второй сервер."""
    token = await _issue(client, auth_headers, enroll=True)
    first = (await _enroll(client, token, name="dpi-04.example.test", agent_ip="198.51.100.4", gre=True)).json()
    taken = first["gre"]["net"]
    original = gre.allocate
    calls = []

    async def racing(session, server):
        calls.append(server.name)
        if len(calls) == 1:  # как будто выбрали сеть до коммита соседа
            server.gre_net = taken
            return taken
        return await original(session, server)

    monkeypatch.setattr(gre, "allocate", racing)
    r = await _enroll(client, token, name="dpi-05.example.test", agent_ip="198.51.100.5", gre=True)
    assert r.status_code == 201, r.text
    assert len(calls) == 2 and r.json()["gre"]["net"] == "10.254.0.4/30"
    assert await _servers(client, auth_headers) == ["dpi-04.example.test", "dpi-05.example.test"]
    assert [a.target for a in await _audit(client, "server_create")] == ["dpi-04.example.test", "dpi-05.example.test"]

    # сеть занимают раз за разом: 409, сервер не заведен, токен не отмечен этим запросом
    async def always(session, server):
        server.gre_net = taken
        return taken

    monkeypatch.setattr(gre, "allocate", always)
    used = await _used_at(client, auth_headers)
    r = await _enroll(client, token, name="dpi-06.example.test", agent_ip="198.51.100.6", gre=True)
    assert r.status_code == 409 and "Сеть туннеля GRE" in r.json()["detail"]
    assert await _servers(client, auth_headers) == ["dpi-04.example.test", "dpi-05.example.test"]
    assert await _used_at(client, auth_headers) == used


async def test_empty_tunnel_pool_is_400_and_creates_nothing(client, auth_headers, monkeypatch):
    async def empty(session, server):
        raise ValueError("в пуле адресов GRE не осталось свободных /30")

    monkeypatch.setattr(gre, "allocate", empty)
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="dpi-07.example.test", agent_ip="198.51.100.7", gre=True)
    assert r.status_code == 400 and "не осталось" in r.json()["detail"]
    assert await _servers(client, auth_headers) == []


async def test_allocate_takes_the_first_free_network_in_one_pass(client, auth_headers):
    """Занятые /30 - множество; старые записи /31-/32 занимают свою /30, сеть шире /30 - все, что
    в нее входит."""
    ids = []
    for n, net in enumerate(("10.254.0.0/30", "10.254.0.5/32", "10.254.0.8/29", "2001:db8::/126", "junk")):
        r = await client.post("/api/servers", json={"name": f"net-{n}.example.test"}, headers=auth_headers)
        ids.append((r.json()["server"]["id"], net))
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        for sid, net in ids:
            await session.execute(update(Server).where(Server.id == sid).values(gre_net=net))
        await session.commit()
    async with factory() as session:
        srv = await session.get(Server, ids[-1][0])  # "junk" - не сеть, выделяется заново
        assert await gre.allocate(session, srv) == "10.254.0.16/30"
        # уже выделенная остается
        assert await gre.allocate(session, srv) == "10.254.0.16/30"


async def test_gre_limit_for_the_ansible_token(client, auth_headers, monkeypatch):
    monkeypatch.setattr(get_settings(), "ansible_gre_max", 2)
    # GRE, включенный в окне, тоже считается
    sid = (await client.post("/api/servers", json={"name": "ui-1.example.test"}, headers=auth_headers)).json()["server"]["id"]
    r = await client.post(f"/api/servers/{sid}/install-via", json={"mode": "gre", "ip": "198.51.100.60"},
                          headers=auth_headers)
    assert r.status_code == 200, r.text
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="dpi-61.example.test", agent_ip="198.51.100.61", gre=True)
    assert r.status_code == 201, r.text
    used = await _used_at(client, auth_headers)
    r = await _enroll(client, token, name="dpi-62.example.test", agent_ip="198.51.100.62", gre=True)
    assert r.status_code == 409, r.text
    assert "KERVAX_ANSIBLE_GRE_MAX" in r.json()["detail"] and "окне сервера" in r.json()["detail"]
    assert "dpi-62.example.test" not in await _servers(client, auth_headers)
    assert await _used_at(client, auth_headers) == used
    # без gre заводится; resume с gre ему - тот же отказ, токен прежний
    r = await _enroll(client, token, name="dpi-62.example.test", agent_ip="198.51.100.62")
    assert r.status_code == 201
    sid62, before = r.json()["server"]["id"], (await _server(client, r.json()["server"]["id"])).token_hash
    r = await _enroll(client, token, name="dpi-62.example.test", agent_ip="198.51.100.62", gre=True, resume=True)
    assert r.status_code == 409 and "KERVAX_ANSIBLE_GRE_MAX" in r.json()["detail"]
    srv = await _server(client, sid62)
    assert (srv.token_hash, srv.gre_enabled, srv.gre_net) == (before, False, None)
    # перевод уже включенного GRE на новый адрес лимиту не мешает
    r = await _enroll(client, token, name="dpi-61.example.test", agent_ip="198.51.100.71", gre=True, resume=True)
    assert r.status_code == 200, r.text


async def test_tunnel_address_of_another_server_is_409(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="dpi-63.example.test", agent_ip="198.51.100.63", gre=True)
    assert r.status_code == 201
    r = await _enroll(client, token, name="dpi-64.example.test", agent_ip="198.51.100.63", gre=True)
    assert r.status_code == 409 and "198.51.100.63" in r.json()["detail"] and "другого сервера" in r.json()["detail"]
    assert await _servers(client, auth_headers) == ["dpi-63.example.test"]
    # тот же адрес у самого сервера - не помеха
    r = await _enroll(client, token, name="dpi-63.example.test", agent_ip="198.51.100.63", gre=True, resume=True)
    assert r.status_code == 200, r.text
    # и при resume чужой адрес - 409 до изменений
    r = await _enroll(client, token, name="dpi-64.example.test", agent_ip="198.51.100.64")
    sid, before = r.json()["server"]["id"], (await _server(client, r.json()["server"]["id"])).token_hash
    r = await _enroll(client, token, name="dpi-64.example.test", agent_ip="198.51.100.63", gre=True, resume=True)
    assert r.status_code == 409
    srv = await _server(client, sid)
    assert (srv.token_hash, srv.agent_ip, srv.gre_enabled) == (before, "198.51.100.64", False)


# --- resume ---


@pytest.fixture(autouse=True)
def _fresh_refusals():
    ansible._refused_at.clear()
    ansible._resume_refused_at.clear()
    yield
    ansible._refused_at.clear()
    ansible._resume_refused_at.clear()


async def _taken(client, token: str, name: str, **body) -> dict:
    """Ответ на занятое имя без resume: с ним байт в байт сравниваются отказы resume."""
    r = await _enroll(client, token, name=name, **body)
    assert r.status_code == 409 and "уже есть в панели" in r.json()["detail"], r.text
    return r.json()


async def test_resume_gives_the_unreported_server_a_new_token(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    r = await _enroll(client, token, name="vm-20.example.test", group_name="lab", agent_ip="192.0.2.20")
    assert r.status_code == 201
    sid, old = r.json()["server"]["id"], r.json()["token"]
    assert (await _server(client, sid)).ansible_enrolled is True

    # роль запускают снова после обрыва: имя то же, регистр и пробелы как у _name_free
    r = await _enroll(client, token, name=" VM-20.example.test ", group_name="lab", agent_ip="198.51.100.20",
                      agent_source_ips=["198.51.100.21"], resume=True)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["resumed"] is True and body["gre"] is None
    assert body["server"]["id"] == sid and body["server"]["name"] == "vm-20.example.test"
    new = body["token"]
    assert new != old and f"KERVAX_TOKEN={new} sh -c '" in body["install_cmd"]
    assert new not in body["install_cmd_env"]
    srv = await _server(client, sid)
    assert srv.token_hash == hash_agent_token(new) and srv.token_site_groups == []
    assert (srv.agent_ip, srv.agent_source_ips) == ("198.51.100.20", ["198.51.100.21"])
    assert _allow() == ["198.51.100.20"]
    assert await _servers(client, auth_headers) == ["vm-20.example.test"]
    rot, = await _audit(client, "server_rotate")
    assert (rot.username, rot.target) == ("ansible-token", "vm-20.example.test")
    # старый и новый адреса, без секретов
    assert rot.detail.startswith("ip=")
    assert rot.detail.endswith(" agent_ip=192.0.2.20->198.51.100.20 sources=-->198.51.100.21 gre=keep resume")
    assert new not in rot.detail and old not in rot.detail and token not in rot.detail
    assert len(await _audit(client, "server_create")) == 1

    # прежний токен агента больше не принимается, новый - да
    assert (await client.post("/api/agent/report", headers=_bearer(old), json=REPORT)).status_code == 401
    assert (await client.post("/api/agent/report", headers=_bearer(new), json=REPORT)).status_code == 200

    # агент отчитался: тот же ответ, что на занятое имя, токен прежний, причина - в журнале
    plain = await _taken(client, token, "vm-20.example.test", group_name="lab")
    r = await _enroll(client, token, name="vm-20.example.test", group_name="lab", agent_ip="198.51.100.20", resume=True)
    assert r.status_code == 409 and r.json() == plain
    assert (await _server(client, sid)).token_hash == hash_agent_token(new)
    assert len(await _audit(client, "server_rotate")) == 1
    refused, = await _audit(client, "ansible_resume_refused")
    assert (refused.username, refused.target) == ("ansible-token", "vm-20.example.test")
    assert refused.detail.startswith("ip=") and ' reason=reported group="lab"' in refused.detail


async def test_resume_of_a_free_name_creates_the_server(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="vm-21.example.test", resume=True)
    assert r.status_code == 201 and r.json()["resumed"] is False


async def test_without_resume_a_taken_name_stays_409(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    sid = (await _enroll(client, token, name="vm-22.example.test")).json()["server"]["id"]
    before = (await _server(client, sid)).token_hash
    await _taken(client, token, "vm-22.example.test")
    assert (await _server(client, sid)).token_hash == before
    assert await _audit(client, "ansible_resume_refused") == []


async def test_resume_does_not_take_a_server_of_another_group(client, auth_headers):
    # сервер завел токен ansible без ограничений в "other"; новый токен - только в "lab"
    any_group = await _issue(client, auth_headers, enroll=True)
    sid = (await _enroll(client, any_group, name="vm-23.example.test", group_name="other")).json()["server"]["id"]
    before = (await _server(client, sid)).token_hash
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    plain = await _taken(client, token, "vm-23.example.test", group_name="lab")
    r = await _enroll(client, token, name="vm-23.example.test", group_name="lab", resume=True)
    # ровно тот же ответ, что без resume: группа чужого сервера не раскрывается
    assert r.status_code == 409 and r.json() == plain
    # в чужую группу токен не заводит вовсе - 403 до проверки имени
    r = await _enroll(client, token, name="vm-23.example.test", group_name="other", resume=True)
    assert r.status_code == 403
    # токен без ограничений, но группа в запросе другая - тоже обычный 409
    any_group = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, any_group, name="vm-23.example.test", group_name="", resume=True)
    assert r.status_code == 409 and r.json() == plain
    assert (await _server(client, sid)).token_hash == before
    assert await _servers(client, auth_headers) == ["vm-23.example.test"]
    assert await _audit(client, "server_rotate") == []
    # причина в журнале; отказы с того же адреса по тому же имени в пределах минуты - одной строкой
    refused, = await _audit(client, "ansible_resume_refused")
    assert " reason=group " in refused.detail and "other" not in refused.detail
    # с той же группой - продолжается
    r = await _enroll(client, any_group, name="vm-23.example.test", group_name="other", resume=True)
    assert r.status_code == 200 and r.json()["resumed"] is True


async def test_resume_does_not_take_a_server_added_in_the_window(client, auth_headers):
    """Неподключенный сервер, который завел админ или редактор, токен ansible не перехватит: иначе
    он выдал бы ему свой токен и адрес, а настоящая установка получила бы 401."""
    r = await client.post("/api/servers", json={"name": "vm-26.example.test", "agent_ip": "192.0.2.26"},
                          headers=auth_headers)
    sid, ui_token = r.json()["server"]["id"], r.json()["token"]
    srv = await _server(client, sid)
    assert srv.ansible_enrolled is False
    token = await _issue(client, auth_headers, enroll=True)
    plain = await _taken(client, token, "vm-26.example.test")
    for _ in range(2):
        r = await _enroll(client, token, name="vm-26.example.test", agent_ip="203.0.113.26", resume=True)
        assert r.status_code == 409 and r.json() == plain
    after = await _server(client, sid)
    assert (after.token_hash, after.agent_ip) == (srv.token_hash, "192.0.2.26")
    assert _allow() == ["192.0.2.26"]
    refused, = await _audit(client, "ansible_resume_refused")
    assert " reason=not_ansible " in refused.detail
    assert await _audit(client, "server_rotate") == []
    # установка из окна идет своим токеном
    assert (await client.post("/api/agent/report", headers=_bearer(ui_token), json=REPORT)).status_code == 200


async def test_resume_keeps_site_checks_with_secrets(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    sid = (await _enroll(client, token, name="vm-24.example.test")).json()["server"]["id"]
    before = (await _server(client, sid)).token_hash
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        session.add(Check(name="site", type="http", target="https://site.example.test/?key=synthetic",
                          probe_local=True, parent_mode="server", parent_server_id=sid))
        await session.commit()
    plain = await _taken(client, token, "vm-24.example.test")
    r = await _enroll(client, token, name="vm-24.example.test", resume=True)
    assert r.status_code == 409 and r.json() == plain
    assert (await _server(client, sid)).token_hash == before
    refused, = await _audit(client, "ansible_resume_refused")
    assert " reason=site_secrets " in refused.detail


async def test_resume_keeps_addresses_the_request_leaves_empty(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="vm-27.example.test", agent_ip="192.0.2.27",
                      agent_source_ips=["198.51.100.28"])
    sid = r.json()["server"]["id"]
    r = await _enroll(client, token, name="vm-27.example.test", resume=True)
    assert r.status_code == 200, r.text
    srv = await _server(client, sid)
    assert (srv.agent_ip, srv.agent_source_ips) == ("192.0.2.27", ["198.51.100.28"])
    assert _allow() == ["192.0.2.27"]
    rot, = await _audit(client, "server_rotate")
    assert rot.detail.endswith(" agent_ip=192.0.2.27 sources=198.51.100.28 gre=keep resume")


async def test_resume_brings_gre_to_the_request(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="dpi-30.example.test", agent_ip="198.51.100.30", gre=True)
    sid = r.json()["server"]["id"]
    assert f"kvxg{sid} 198.51.100.30 10.254.0.1/30 10.254.0.2" in _tunnels()

    # новый адрес ноды: туннель переведен на него, сеть та же, GRE не выключался
    r = await _enroll(client, token, name="dpi-30.example.test", agent_ip="198.51.100.31", gre=True, resume=True)
    assert r.status_code == 200, r.text
    assert r.json()["gre"]["net"] == "10.254.0.0/30" and r.json()["gre"]["state"] == "host_missing"
    assert f"kvxg{sid} 198.51.100.31 10.254.0.1/30 10.254.0.2" in _tunnels()
    assert len(await _audit(client, "gre_on")) == 1
    rot, = await _audit(client, "server_rotate")
    assert rot.detail.endswith(" agent_ip=198.51.100.30->198.51.100.31 sources=- gre=on "
                               "peer=198.51.100.30->198.51.100.31 resume")

    # gre без публичного адреса и при resume - 400 до изменений
    old = (await _server(client, sid)).token_hash
    r = await _enroll(client, token, name="dpi-30.example.test", agent_ip="10.0.0.31", gre=True, resume=True)
    assert r.status_code == 400 and (await _server(client, sid)).token_hash == old

    # без gre GRE не трогается: выключают его только в окне сервера
    r = await _enroll(client, token, name="dpi-30.example.test", agent_ip="198.51.100.31", resume=True)
    assert r.status_code == 200 and r.json()["gre"] is None
    assert r.json()["server"]["gre_enabled"] is True
    assert f"kvxg{sid} 198.51.100.31 10.254.0.1/30 10.254.0.2" in _tunnels()
    assert await _audit(client, "gre_off") == []
    srv = await _server(client, sid)
    assert (srv.gre_enabled, srv.gre_net, srv.gre_peer) == (True, "10.254.0.0/30", "198.51.100.31")
    assert (await _audit(client, "server_rotate"))[-1].detail.endswith(" gre=keep peer=198.51.100.31 resume")


async def test_resume_with_gre_takes_another_network_when_this_one_was_taken(client, auth_headers, monkeypatch):
    token = await _issue(client, auth_headers, enroll=True)
    taken = (await _enroll(client, token, name="dpi-32.example.test", agent_ip="198.51.100.32",
                           gre=True)).json()["gre"]["net"]
    sid = (await _enroll(client, token, name="dpi-33.example.test", agent_ip="198.51.100.33")).json()["server"]["id"]
    original = gre.allocate
    calls = []

    async def racing(session, server):
        calls.append(server.name)
        if len(calls) == 1:
            server.gre_net = taken
            return taken
        return await original(session, server)

    monkeypatch.setattr(gre, "allocate", racing)
    r = await _enroll(client, token, name="dpi-33.example.test", agent_ip="198.51.100.33", gre=True, resume=True)
    assert r.status_code == 200, r.text
    assert calls == ["dpi-33.example.test"] * 2 and r.json()["gre"]["net"] == "10.254.0.4/30"
    srv = await _server(client, sid)
    assert (srv.gre_enabled, srv.gre_net, srv.token_hash) == (True, "10.254.0.4/30", hash_agent_token(r.json()["token"]))
    assert len(await _audit(client, "server_rotate")) == 1 and len(await _audit(client, "gre_on")) == 2


async def test_resume_needs_the_enroll_right_and_a_live_token(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    await _enroll(client, token, name="vm-25.example.test")
    read_only = await _issue(client, auth_headers)
    r = await _enroll(client, read_only, name="vm-25.example.test", resume=True)
    assert r.status_code == 403
    assert (await _enroll(client, token, name="vm-25.example.test", resume=True)).status_code == 401


# --- GET /api/ansible/servers/{id}/gre ---


async def test_gre_poll_access(client, auth_headers):
    # сервер из окна и сервер ansible в чужой группе - "не найден", как несуществующий
    ui = (await client.post("/api/servers", json={"name": "vm-40.example.test", "group_name": "lab"},
                            headers=auth_headers)).json()["server"]["id"]
    any_group = await _issue(client, auth_headers, enroll=True)
    other = (await _enroll(client, any_group, name="vm-43.example.test", group_name="other")).json()["server"]["id"]
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    lab = (await _enroll(client, token, name="vm-41.example.test", group_name="lab")).json()["server"]["id"]
    used = await _used_at(client, auth_headers)

    assert (await client.get(f"/api/ansible/servers/{lab}/gre")).status_code == 401
    assert (await client.get(f"/api/ansible/servers/{lab}/gre", headers=_bearer("nope"))).status_code == 401
    assert (await client.get(f"/api/ansible/servers/{lab}/gre", headers=auth_headers)).status_code == 401
    missing = await client.get(f"/api/ansible/servers/{lab + other + ui + 100}/gre", headers=_bearer(token))
    assert missing.status_code == 404
    for sid in (other, ui):
        r = await client.get(f"/api/ansible/servers/{sid}/gre", headers=_bearer(token))
        assert r.status_code == 404 and r.json() == missing.json(), sid
    assert await _used_at(client, auth_headers) == used  # отказы не отмечают токен

    # свой сервер без GRE: state off, использование токена отмечено
    r = await client.get(f"/api/ansible/servers/{lab}/gre", headers=_bearer(token))
    assert r.status_code == 200 and r.json()["state"] == "off" and r.json()["net"] == ""
    assert await _used_at(client, auth_headers) != used

    # токен только на чтение списка нод - 403
    read_only = await _issue(client, auth_headers)
    r = await client.get(f"/api/ansible/servers/{lab}/gre", headers=_bearer(read_only))
    assert r.status_code == 403 and "только читает" in r.json()["detail"]
    # испорченная запись групп - отказ, а не "любая группа"
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    await _store_access(client, {**await _stored_access(client), "enroll_groups": "lab"})
    r = await client.get(f"/api/ansible/servers/{lab}/gre", headers=_bearer(token))
    assert r.status_code == 403 and "испорчена" in r.json()["detail"]


async def test_gre_poll_without_group_limits(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    sid = (await _enroll(client, token, name="vm-42.example.test", group_name="other")).json()["server"]["id"]
    r = await client.get(f"/api/ansible/servers/{sid}/gre", headers=_bearer(token))
    assert r.status_code == 200 and r.json()["state"] == "off"
