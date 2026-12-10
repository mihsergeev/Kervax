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
from app import gre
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


# --- resume ---


async def test_resume_gives_the_unreported_server_a_new_token(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    r = await _enroll(client, token, name="vm-20.example.test", group_name="lab", agent_ip="192.0.2.20")
    assert r.status_code == 201
    sid, old = r.json()["server"]["id"], r.json()["token"]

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
    assert rot.detail.startswith("ip=") and rot.detail.endswith(" agent_ip=198.51.100.20 resume")
    assert new not in rot.detail and old not in rot.detail and token not in rot.detail
    assert len(await _audit(client, "server_create")) == 1

    # прежний токен агента больше не принимается, новый - да
    assert (await client.post("/api/agent/report", headers=_bearer(old), json=REPORT)).status_code == 401
    assert (await client.post("/api/agent/report", headers=_bearer(new), json=REPORT)).status_code == 200

    # агент отчитался: продолжать нечего, токен прежний
    r = await _enroll(client, token, name="vm-20.example.test", group_name="lab", agent_ip="198.51.100.20", resume=True)
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert "уже выходил на связь" in detail and "администратор" in detail, detail
    assert (await _server(client, sid)).token_hash == hash_agent_token(new)
    assert len(await _audit(client, "server_rotate")) == 1


async def test_resume_of_a_free_name_creates_the_server(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, token, name="vm-21.example.test", resume=True)
    assert r.status_code == 201 and r.json()["resumed"] is False


async def test_without_resume_a_taken_name_stays_409(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    sid = (await _enroll(client, token, name="vm-22.example.test")).json()["server"]["id"]
    before = (await _server(client, sid)).token_hash
    r = await _enroll(client, token, name="vm-22.example.test")
    assert r.status_code == 409 and "уже есть в панели" in r.json()["detail"]
    assert (await _server(client, sid)).token_hash == before


async def test_resume_does_not_take_a_server_of_another_group(client, auth_headers):
    # admin завел сервер в "other"; токен ansible - только в "lab"
    r = await client.post("/api/servers", json={"name": "vm-23.example.test", "group_name": "other"},
                          headers=auth_headers)
    sid = r.json()["server"]["id"]
    before = (await _server(client, sid)).token_hash
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    plain = await _enroll(client, token, name="vm-23.example.test", group_name="lab")
    r = await _enroll(client, token, name="vm-23.example.test", group_name="lab", resume=True)
    # ровно тот же ответ, что без resume: группа чужого сервера не раскрывается
    assert r.status_code == plain.status_code == 409 and r.json() == plain.json()
    # в чужую группу токен не заводит вовсе - 403 до проверки имени
    r = await _enroll(client, token, name="vm-23.example.test", group_name="other", resume=True)
    assert r.status_code == 403
    # токен без ограничений, но группа в запросе другая - тоже обычный 409
    any_group = await _issue(client, auth_headers, enroll=True)
    r = await _enroll(client, any_group, name="vm-23.example.test", group_name="", resume=True)
    assert r.status_code == 409 and r.json() == plain.json()
    assert (await _server(client, sid)).token_hash == before
    assert await _servers(client, auth_headers) == ["vm-23.example.test"]
    assert await _audit(client, "server_rotate") == []
    # с той же группой - продолжается
    r = await _enroll(client, any_group, name="vm-23.example.test", group_name="other", resume=True)
    assert r.status_code == 200 and r.json()["resumed"] is True


async def test_resume_keeps_site_checks_with_secrets(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    sid = (await _enroll(client, token, name="vm-24.example.test")).json()["server"]["id"]
    before = (await _server(client, sid)).token_hash
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        session.add(Check(name="site", type="http", target="https://site.example.test/?key=synthetic",
                          probe_local=True, parent_mode="server", parent_server_id=sid))
        await session.commit()
    r = await _enroll(client, token, name="vm-24.example.test", resume=True)
    assert r.status_code == 409 and "администратор" in r.json()["detail"]
    assert (await _server(client, sid)).token_hash == before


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

    # gre без публичного адреса и при resume - 400 до изменений
    old = (await _server(client, sid)).token_hash
    r = await _enroll(client, token, name="dpi-30.example.test", agent_ip="10.0.0.31", gre=True, resume=True)
    assert r.status_code == 400 and (await _server(client, sid)).token_hash == old

    # без gre: GRE выключен, строка хосту панели снята, сеть остается за сервером
    r = await _enroll(client, token, name="dpi-30.example.test", agent_ip="198.51.100.31", resume=True)
    assert r.status_code == 200 and r.json()["gre"] is None
    assert r.json()["server"]["gre_enabled"] is False
    assert not any(x.startswith(f"kvxg{sid} ") for x in _tunnels())
    off, = await _audit(client, "gre_off")
    assert (off.username, off.target) == ("ansible-token", "dpi-30.example.test")
    srv = await _server(client, sid)
    assert (srv.gre_enabled, srv.gre_net) == (False, "10.254.0.0/30")

    # и снова с gre - включается на ту же сеть
    r = await _enroll(client, token, name="dpi-30.example.test", agent_ip="198.51.100.31", gre=True, resume=True)
    assert r.status_code == 200 and r.json()["gre"]["net"] == "10.254.0.0/30"
    assert len(await _audit(client, "gre_on")) == 2


async def test_resume_needs_the_enroll_right_and_a_live_token(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    await _enroll(client, token, name="vm-25.example.test")
    read_only = await _issue(client, auth_headers)
    r = await _enroll(client, read_only, name="vm-25.example.test", resume=True)
    assert r.status_code == 403
    assert (await _enroll(client, token, name="vm-25.example.test", resume=True)).status_code == 401


# --- GET /api/ansible/servers/{id}/gre ---


async def test_gre_poll_access(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "vm-40.example.test", "group_name": "other"},
                          headers=auth_headers)
    other = r.json()["server"]["id"]
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    lab = (await _enroll(client, token, name="vm-41.example.test", group_name="lab")).json()["server"]["id"]
    used = await _used_at(client, auth_headers)

    assert (await client.get(f"/api/ansible/servers/{lab}/gre")).status_code == 401
    assert (await client.get(f"/api/ansible/servers/{lab}/gre", headers=_bearer("nope"))).status_code == 401
    assert (await client.get(f"/api/ansible/servers/{lab}/gre", headers=auth_headers)).status_code == 401
    assert (await client.get(f"/api/ansible/servers/{lab + other + 100}/gre", headers=_bearer(token))).status_code == 404
    # сервер чужой группы: 403, и его группа не называется
    r = await client.get(f"/api/ansible/servers/{other}/gre", headers=_bearer(token))
    assert r.status_code == 403
    assert "только в группы: lab" in r.json()["detail"] and "other" not in r.json()["detail"]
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
    r = await client.post("/api/servers", json={"name": "vm-42.example.test", "group_name": "other"},
                          headers=auth_headers)
    sid = r.json()["server"]["id"]
    token = await _issue(client, auth_headers, enroll=True)
    r = await client.get(f"/api/ansible/servers/{sid}/gre", headers=_bearer(token))
    assert r.status_code == 200 and r.json()["state"] == "off"
