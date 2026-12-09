"""Ansible заводит сервер сам (POST /api/ansible/servers).

Владелец создает ВМ плейбуком и хочет сразу ставить на нее агент в выбранную панель. Тем же
токеном ansible, что читает список нод, но только если админ при выпуске явно включил право
"заводить серверы" (enroll). Старый токен без права остается только на чтение.
"""

import asyncio
import os

import pytest
from sqlalchemy import select, update

from app.config import get_settings
from app.models import AuditLog, Server
from tests.test_install_retry import TOKEN, _run, needs_sh
from tests.test_install_retry import settings as install_settings  # noqa: F401 - фикстура


async def _issue(client, auth_headers, **body) -> str:
    r = await client.post("/api/settings/ansible", json=body or None, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["enroll"] is bool(body.get("enroll"))
    return r.json()["token"]


# начало install_cmd_env: токен из переменной оболочки, без нее - сразу отказ
ENV_GUARD = ': "${KERVAX_TOKEN:?KERVAX_TOKEN is not set}" && export KERVAX_TOKEN && '


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _audit(client, action: str) -> list[AuditLog]:
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        return list(await session.scalars(select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)))


async def test_enroll_right_is_off_unless_asked(client, auth_headers):
    # старый клиент шлет POST без тела - токен только на чтение
    r = await client.post("/api/settings/ansible", headers=auth_headers)
    assert r.status_code == 200 and r.json()["enroll"] is False
    acc = (await client.get("/api/settings/ansible", headers=auth_headers)).json()
    assert acc["enabled"] is True and acc["enroll"] is False

    await _issue(client, auth_headers, enroll=False)
    assert (await client.get("/api/settings/ansible", headers=auth_headers)).json()["enroll"] is False

    await _issue(client, auth_headers, enroll=True)
    acc = (await client.get("/api/settings/ansible", headers=auth_headers)).json()
    assert acc["enabled"] is True and acc["enroll"] is True
    issued = await _audit(client, "ansible_token_issue")
    assert [a.detail for a in issued] == ["", "", "enroll"]

    # отзыв гасит и право
    assert (await client.delete("/api/settings/ansible", headers=auth_headers)).status_code == 204
    acc = (await client.get("/api/settings/ansible", headers=auth_headers)).json()
    assert acc["enabled"] is False and acc["enroll"] is False


async def test_enroll_creates_server_like_the_add_window(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await client.post("/api/ansible/servers", headers=_bearer(token),
                          json={"name": " vm-01.example.test ", "group_name": "lab", "agent_ip": "192.0.2.10"})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["server"]["name"] == "vm-01.example.test" and body["server"]["id"]
    assert body["server"]["group_name"] == "lab"
    agent = body["token"]
    assert len(agent) >= 40
    # та же команда, что в окне "Сервер создан"
    assert f"KERVAX_TOKEN={agent} sh -c '" in body["install_cmd"]
    # вторая - без токена: он берется из окружения, в argv и логе задачи его нет
    env_cmd = body["install_cmd_env"]
    assert agent not in env_cmd and token not in env_cmd
    assert env_cmd == ENV_GUARD + body["install_cmd"].replace(f"KERVAX_TOKEN={agent} ", "")
    assert "KERVAX_TOKEN=" not in env_cmd

    factory = client._transport.app.state.session_factory
    async with factory() as session:
        srv = await session.get(Server, body["server"]["id"])
        # подключение открыто, как у сервера из окна
        assert srv.onboard_done_at is None and srv.alert_state == {"onboard": 1}
        # без учетки за токеном агент не получает проверки сайтов с секретами
        assert srv.token_site_groups == []
    with open(os.path.join(get_settings().data_dir, "agent_allow_ips"), encoding="utf-8") as f:
        assert f.read().splitlines() == ["192.0.2.10"]

    created, = await _audit(client, "server_create")
    assert (created.username, created.target) == ("ansible-token", "vm-01.example.test")
    # откуда пришел запрос и какой адрес открыт в фаерволе панели; токенов в журнале нет
    assert created.detail.startswith("ip=") and created.detail.endswith(" agent_ip=192.0.2.10")
    assert token not in created.detail and agent not in created.detail
    # использование токена видно в настройках
    acc = (await client.get("/api/settings/ansible", headers=auth_headers)).json()
    assert acc["used_at"] and acc["enroll"] is True

    # агент с выданным токеном принимается панелью
    r = await client.post("/api/agent/report", headers=_bearer(agent),
                          json={"hostname": "vm-01", "os": "Ubuntu", "agent_version": "2.10",
                                "cpu_percent": 5, "mem_used": 1, "mem_total": 2})
    assert r.status_code == 200, r.text


async def test_enroll_takes_agent_addresses_like_server_create(client, auth_headers):
    # нода за фаерволом панели: адрес из тела сразу идет в agent_allow_ips, фаервол открывается
    # еще до первой попытки установки; дополнительные источники агента сохраняются как в окне
    token = await _issue(client, auth_headers, enroll=True)
    r = await client.post("/api/ansible/servers", headers=_bearer(token), json={
        "name": "vm-10.example.test", "agent_ip": "198.51.100.7",
        "agent_source_ips": ["198.51.100.8", "2001:db8::8", "198.51.100.8"]})
    assert r.status_code == 201, r.text
    with open(os.path.join(get_settings().data_dir, "agent_allow_ips"), encoding="utf-8") as f:
        assert f.read().splitlines() == ["198.51.100.7"]
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        srv = await session.get(Server, r.json()["server"]["id"])
        assert srv.agent_ip == "198.51.100.7"
        assert srv.agent_source_ips == ["198.51.100.8", "2001:db8::8"]
    # та же проверка, что у ServerCreate: подсеть и имя не принимаются
    for bad in ({"agent_ip": "198.51.100.0/24"}, {"agent_source_ips": ["198.51.100.0/24"]},
                {"agent_source_ips": ["node.example.test"]}):
        r = await client.post("/api/ansible/servers", headers=_bearer(token), json={"name": "vm-11.example.test", **bad})
        assert r.status_code == 422, bad


async def test_group_null_and_defaults(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    r = await client.post("/api/ansible/servers", headers=_bearer(token),
                          json={"name": "vm-02.example.test", "group_name": None})
    assert r.status_code == 201, r.text
    srv = r.json()["server"]
    assert srv["group_name"] == "" and srv["enabled"] is True
    r = await client.get(f"/api/servers/{srv['id']}", headers=auth_headers)
    assert r.json()["offline_after_seconds"] == 120


async def test_read_only_token_cannot_enroll(client, auth_headers):
    token = await _issue(client, auth_headers)
    r = await client.post("/api/ansible/servers", headers=_bearer(token), json={"name": "vm-03.example.test"})
    assert r.status_code == 403
    assert "только читает" in r.json()["detail"]
    assert (await client.get("/api/servers", headers=auth_headers)).json() == []
    assert await _audit(client, "server_create") == []
    # чтение работает как раньше
    r = await client.get("/api/ansible/servers", headers=_bearer(token))
    assert r.status_code == 200 and r.json()["servers"] == []


async def test_wrong_missing_or_revoked_token_is_401(client, auth_headers):
    body = {"name": "vm-04.example.test"}
    # доступ не включен
    assert (await client.post("/api/ansible/servers", json=body)).status_code == 401
    token = await _issue(client, auth_headers, enroll=True)
    assert (await client.post("/api/ansible/servers", json=body, headers=_bearer("nope"))).status_code == 401
    # JWT учетки сюда не пускает
    assert (await client.post("/api/ansible/servers", json=body, headers=auth_headers)).status_code == 401
    # чужой токен получает 401 и с кривым телом, а не подсказку по полям
    assert (await client.post("/api/ansible/servers", json={}, headers=_bearer("nope"))).status_code == 401

    # перевыпуск без права: старый токен больше не действует, новый только читает
    newer = await _issue(client, auth_headers)
    assert (await client.post("/api/ansible/servers", json=body, headers=_bearer(token))).status_code == 401
    assert (await client.post("/api/ansible/servers", json=body, headers=_bearer(newer))).status_code == 403

    again = await _issue(client, auth_headers, enroll=True)
    assert (await client.post("/api/ansible/servers", json=body, headers=_bearer(again))).status_code == 201
    assert (await client.delete("/api/settings/ansible", headers=auth_headers)).status_code == 204
    r = await client.post("/api/ansible/servers", json={"name": "vm-05.example.test"}, headers=_bearer(again))
    assert r.status_code == 401
    assert (await client.get("/api/ansible/servers", headers=_bearer(again))).status_code == 401
    assert [s["name"] for s in (await client.get("/api/servers", headers=auth_headers)).json()] == ["vm-04.example.test"]


async def test_taken_name_is_409(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "vm-06.example.test"}, headers=auth_headers)
    assert r.status_code == 201
    token = await _issue(client, auth_headers, enroll=True)
    r = await client.post("/api/ansible/servers", headers=_bearer(token), json={"name": " VM-06.example.test"})
    assert r.status_code == 409
    assert "уже есть в панели" in r.json()["detail"]
    assert len((await client.get("/api/servers", headers=auth_headers)).json()) == 1
    # отказ не отмечает использование токена
    assert (await client.get("/api/settings/ansible", headers=auth_headers)).json()["used_at"] is None


async def test_bad_body_is_422(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    for body in ({}, {"name": ""}, {"name": "   "}, {"name": "vm-07.example.test", "agent_ip": "0.0.0.0/0"}):
        r = await client.post("/api/ansible/servers", headers=_bearer(token), json=body)
        assert r.status_code == 422, body
    assert (await client.get("/api/servers", headers=auth_headers)).json() == []


async def test_env_command_keeps_the_panel_root(client, auth_headers, monkeypatch):
    # панель с сертификатом внутреннего CA: корень едет в команде, токен - нет
    pem = "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n"
    monkeypatch.setattr("app.api.servers.panel_ca_pem", lambda: pem)
    token = await _issue(client, auth_headers, enroll=True)
    r = await client.post("/api/ansible/servers", headers=_bearer(token), json={"name": "vm-09.example.test"})
    assert r.status_code == 201, r.text
    body = r.json()
    env_cmd = body["install_cmd_env"]
    assert '--ca-file "$c"' in env_cmd and body["token"] not in env_cmd
    assert env_cmd == ENV_GUARD + body["install_cmd"].replace(f"KERVAX_TOKEN={body['token']} ", "")


@needs_sh
def test_env_command_takes_the_token_from_the_environment(install_settings, tmp_path, monkeypatch):
    from app.api.servers import _install_cmd_env
    cmd = _install_cmd_env()
    assert TOKEN not in cmd
    # роль ansible читает токен из stdin модуля или файла 0600 в переменную оболочки (read -r):
    # она не экспортирована, команда экспортирует ее сама, и установщик получает токен
    secret = tmp_path / "token"
    secret.write_text(TOKEN + "\n")
    r = _run(f'read -r KERVAX_TOKEN < "{secret.as_posix()}"; ' + cmd + " main", tmp_path, fail_n=1)
    assert r.returncode == 0, r.stderr
    assert f"installer: https://panel.example.com main token={TOKEN}" in r.stdout
    assert TOKEN not in (tmp_path / "n.args").read_text()
    # то же с уже экспортированной переменной
    again = tmp_path / "again"
    again.mkdir()
    r = _run(cmd, again, fail_n=0, extra_env={"KERVAX_TOKEN": TOKEN})
    assert r.returncode == 0 and f"token={TOKEN}" in r.stdout, r.stderr
    # переменную забыли: команда сразу падает и не ходит в панель
    monkeypatch.delenv("KERVAX_TOKEN", raising=False)
    forgot = tmp_path / "forgot"
    forgot.mkdir()
    r = _run(cmd, forgot, fail_n=0)
    assert r.returncode != 0 and "KERVAX_TOKEN is not set" in r.stderr
    assert not (forgot / "n").exists() and "installer:" not in r.stdout


async def test_blank_name_is_422_in_the_add_window_too(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "   "}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.post("/api/servers", json={"name": "  vm-12.example.test "}, headers=auth_headers)
    assert r.status_code == 201 and r.json()["server"]["name"] == "vm-12.example.test"


async def test_agent_ip_is_a_real_machine_address(client, auth_headers):
    """IP сервера уходит в фаервол панели: в окне, в PATCH и у ansible одна проверка."""
    token = await _issue(client, auth_headers, enroll=True)
    bad = ["fe80::1%eth0", "127.0.0.1", "::1", "169.254.10.1", "fe80::1", "255.255.255.255",
           "0.0.0.0", "::", "224.0.0.1", "::ffff:127.0.0.1", "192.0.2.0/24"]
    for n, ip in enumerate(bad):
        body = {"name": f"vm-bad-{n}.example.test", "agent_ip": ip}
        assert (await client.post("/api/servers", json=body, headers=auth_headers)).status_code == 422, ip
        assert (await client.post("/api/ansible/servers", json=body, headers=_bearer(token))).status_code == 422, ip
    # IPv4 в IPv6 - обычный IPv4; частный адрес законен (агент в одной сети с панелью)
    r = await client.post("/api/servers", json={"name": "vm-13.example.test", "agent_ip": "::ffff:198.51.100.9"},
                          headers=auth_headers)
    assert r.status_code == 201 and r.json()["server"]["agent_ip"] == "198.51.100.9"
    r = await client.post("/api/ansible/servers", json={"name": "vm-14.example.test", "agent_ip": "10.20.0.5"},
                          headers=_bearer(token))
    assert r.status_code == 201 and r.json()["server"]["agent_ip"] == "10.20.0.5"
    sid = r.json()["server"]["id"]
    assert (await client.patch(f"/api/servers/{sid}", json={"agent_ip": "127.0.0.2"},
                               headers=auth_headers)).status_code == 422
    with open(os.path.join(get_settings().data_dir, "agent_allow_ips"), encoding="utf-8") as f:
        assert f.read().splitlines() == ["10.20.0.5", "198.51.100.9"]


async def test_revoke_before_the_token_is_marked_creates_nothing(client, auth_headers, monkeypatch):
    from app.api import ansible

    entered = asyncio.Event()
    resume = asyncio.Event()
    token = await _issue(client, auth_headers, enroll=True)
    original = ansible.settings_store.mark_ansible_used

    async def paused(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(ansible.settings_store, "mark_ansible_used", paused)
    pending = asyncio.create_task(client.post("/api/ansible/servers", headers=_bearer(token),
                                              json={"name": "vm-08.example.test"}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert (await client.delete("/api/settings/ansible", headers=auth_headers)).status_code == 204
    finally:
        resume.set()
        result = await asyncio.wait_for(pending, timeout=5)
    assert result.status_code == 401
    assert (await client.get("/api/servers", headers=auth_headers)).json() == []
    assert await _audit(client, "server_create") == []


@pytest.mark.skipif(bool(os.getenv("KERVAX_TEST_PG")),
                    reason="SQLite: on PostgreSQL FOR UPDATE holds the row, see test_ansible_enroll_pg.py")
@pytest.mark.parametrize("rotate", [False, True])
async def test_token_change_between_read_and_mark_wins(client, auth_headers, monkeypatch, rotate):
    """SQLite не знает FOR UPDATE: отзыв или перевыпуск успел между чтением записи токена и ее
    отметкой. Отметка не должна вернуть отозванный токен или затереть новый."""
    from sqlalchemy.ext.asyncio import AsyncSession
    from sqlalchemy.sql.dml import Update

    from app.models import AppSetting

    armed, entered, resume = [False], asyncio.Event(), asyncio.Event()
    original = AsyncSession.execute

    async def execute(self, statement, *args, **kwargs):
        # пауза перед UPDATE отметки: SELECT записи токена уже прошел
        if armed[0] and isinstance(statement, Update) and statement.table.name == AppSetting.__tablename__:
            armed[0] = False
            entered.set()
            await resume.wait()
        return await original(self, statement, *args, **kwargs)

    token = await _issue(client, auth_headers, enroll=True)
    monkeypatch.setattr(AsyncSession, "execute", execute)
    armed[0] = True
    pending = asyncio.create_task(client.post("/api/ansible/servers", headers=_bearer(token),
                                              json={"name": "vm-17.example.test"}))
    newer = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        if rotate:
            newer = await _issue(client, auth_headers, enroll=True)
        else:
            assert (await client.delete("/api/settings/ansible", headers=auth_headers)).status_code == 204
    finally:
        armed[0] = False
        resume.set()
        result = await asyncio.wait_for(pending, timeout=5)
    assert result.status_code == 401
    assert (await client.get("/api/servers", headers=auth_headers)).json() == []
    acc = (await client.get("/api/settings/ansible", headers=auth_headers)).json()
    assert acc["enabled"] is rotate and acc["used_at"] is None
    assert (await client.get("/api/ansible/servers", headers=_bearer(token))).status_code == 401
    if rotate:
        r = await client.post("/api/ansible/servers", headers=_bearer(newer), json={"name": "vm-17.example.test"})
        assert r.status_code == 201, r.text


async def _set_agent_ip(client, sid: int, ip: str) -> None:
    """Адрес, записанный до строгой проверки: в базу напрямую."""
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        await session.execute(update(Server).where(Server.id == sid).values(agent_ip=ip))
        await session.commit()


@pytest.mark.parametrize("legacy", ["127.0.0.1", "169.254.10.1", "fe80::1%eth0"])
async def test_old_agent_ip_does_not_block_saving_the_server(client, auth_headers, legacy):
    r = await client.post("/api/servers", json={"name": "vm-old.example.test"}, headers=auth_headers)
    sid = r.json()["server"]["id"]
    await _set_agent_ip(client, sid, legacy)
    # форма шлет прежний адрес при каждом сохранении: порог сохраняется
    r = await client.patch(f"/api/servers/{sid}", json={"agent_ip": legacy, "cpu_alert_percent": 80},
                           headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["agent_ip"] == legacy and r.json()["cpu_alert_percent"] == 80
    # окно установки с подставленным прежним адресом тоже работает
    r = await client.post(f"/api/servers/{sid}/install-via", json={"mode": "direct", "ip": legacy},
                          headers=auth_headers)
    assert r.status_code == 200, r.text
    # а сменить адрес на такой же неподходящий нельзя
    r = await client.patch(f"/api/servers/{sid}", json={"agent_ip": "127.0.0.2"}, headers=auth_headers)
    assert r.status_code == 422 and "loopback" in r.json()["detail"]
    r = await client.post(f"/api/servers/{sid}/install-via", json={"mode": "direct", "ip": "169.254.0.9"},
                          headers=auth_headers)
    assert r.status_code == 400
    # на нормальный адрес - можно, IPv4 в IPv6 сохраняется как IPv4
    r = await client.patch(f"/api/servers/{sid}", json={"agent_ip": "::ffff:198.51.100.20"}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["agent_ip"] == "198.51.100.20"


async def test_blank_name_in_patch_is_422(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "vm-18.example.test"}, headers=auth_headers)
    sid = r.json()["server"]["id"]
    assert (await client.patch(f"/api/servers/{sid}", json={"name": "   "}, headers=auth_headers)).status_code == 422
    r = await client.patch(f"/api/servers/{sid}", json={"name": " vm-19.example.test "}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["name"] == "vm-19.example.test"


async def test_parallel_enroll_on_sqlite(client, auth_headers):
    """ansible идет в 5 forks: параллельные задачи с одним токеном не получают ложный 401.
    На SQLite FOR UPDATE нет, вторая задача видит запись, уже отмеченную первой, и перечитывает."""
    token = await _issue(client, auth_headers, enroll=True)
    same = [client.post("/api/ansible/servers", headers=_bearer(token), json={"name": "vm-race.example.test"})
            for _ in range(5)]
    distinct = [client.post("/api/ansible/servers", headers=_bearer(token), json={"name": f"vm-d{n}.example.test"})
                for n in range(5)]
    reads = [client.get("/api/ansible/servers", headers=_bearer(token)) for _ in range(3)]
    codes = [r.status_code for r in await asyncio.gather(*same, *distinct, *reads)]
    assert sorted(codes[:5]) == [201, 409, 409, 409, 409], codes
    assert codes[5:10] == [201] * 5 and codes[10:] == [200] * 3, codes
    names = sorted(s["name"] for s in (await client.get("/api/servers", headers=auth_headers)).json())
    assert names == sorted(["vm-race.example.test"] + [f"vm-d{n}.example.test" for n in range(5)])
    assert (await client.get("/api/settings/ansible", headers=auth_headers)).json()["used_at"]


# --- токен с правом enroll только в выбранные группы (enroll_groups) ---


async def _stored_access(client) -> dict:
    from app import settings_store
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        acc, _ = await settings_store.get_ansible_access(session)
    return acc


async def _store_access(client, data: dict) -> None:
    from app import settings_store
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        await settings_store.set_ansible_access(session, data)
        await session.commit()


async def test_enroll_groups_limit_where_the_token_adds_servers(client, auth_headers):
    # группа "other" уже есть в панели: ее завел админ из окна
    r = await client.post("/api/servers", json={"name": "vm-20.example.test", "group_name": "other"},
                          headers=auth_headers)
    assert r.status_code == 201
    r = await client.post("/api/settings/ansible", headers=auth_headers,
                          json={"enroll": True, "enroll_groups": ["lab", "prod", "lab"]})
    assert r.status_code == 200, r.text
    assert r.json()["enroll"] is True and r.json()["enroll_groups"] == ["lab", "prod"]
    token = r.json()["token"]
    acc = (await client.get("/api/settings/ansible", headers=auth_headers)).json()
    assert acc["enroll"] is True and acc["enroll_groups"] == ["lab", "prod"]
    # журнал показывает ограничение
    issued, = await _audit(client, "ansible_token_issue")
    assert issued.detail == 'enroll groups=2 ["lab", "prod"]'

    for n, group in enumerate(["lab", "prod"]):
        r = await client.post("/api/ansible/servers", headers=_bearer(token),
                              json={"name": f"vm-2{n + 1}.example.test", "group_name": group})
        assert r.status_code == 201, r.text
        assert r.json()["server"]["group_name"] == group
    used = (await client.get("/api/settings/ansible", headers=auth_headers)).json()["used_at"]

    # чужая группа, новая группа, без группы, имя не точь-в-точь - 403, сервер не заводится
    for group in ("other", "stage", None, "", "Lab", "lab ", " prod"):
        r = await client.post("/api/ansible/servers", headers=_bearer(token),
                              json={"name": "vm-29.example.test", "group_name": group})
        assert r.status_code == 403, (group, r.text)
        detail = r.json()["detail"]
        assert "только в группы: lab, prod" in detail, detail
        assert ("без группы" in detail) if not group else (f"«{group}»" in detail), detail
        r = await client.post("/api/ansible/servers", headers=_bearer(token),
                              json={"name": "vm-29.example.test", "group_name": group})
        assert r.status_code == 403  # и повтор тоже
    # отказ - событие безопасности: в журнале по строке на адрес и группу (None и "" - без группы)
    refused = await _audit(client, "ansible_enroll_refused")
    assert [(a.username, a.target) for a in refused] == [("ansible-token", "vm-29.example.test")] * 6
    assert [a.detail.split(" group=")[1] for a in refused] == ['"other"', '"stage"', '""', '"Lab"', '"lab "', '" prod"']
    assert all(a.detail.startswith("ip=") for a in refused)
    names = sorted(s["name"] for s in (await client.get("/api/servers", headers=auth_headers)).json())
    assert names == ["vm-20.example.test", "vm-21.example.test", "vm-22.example.test"]
    assert len(await _audit(client, "server_create")) == 3
    # отказ не отмечает использование токена
    assert (await client.get("/api/settings/ansible", headers=auth_headers)).json()["used_at"] == used
    # список нод ограничение не трогает
    r = await client.get("/api/ansible/servers", headers=_bearer(token))
    assert r.status_code == 200


async def test_enroll_groups_keep_old_tokens_and_check_the_input(client, auth_headers):
    # токен без групп - как до ограничения: запись без поля, сервер в любую группу
    token = await _issue(client, auth_headers, enroll=True)
    assert "enroll_groups" not in await _stored_access(client)
    assert (await client.get("/api/settings/ansible", headers=auth_headers)).json()["enroll_groups"] == []
    for n, group in enumerate(["lab", "", "new-group"]):
        r = await client.post("/api/ansible/servers", headers=_bearer(token),
                              json={"name": f"vm-3{n}.example.test", "group_name": group})
        assert r.status_code == 201, r.text
    # запись токена, выпущенного до 1.8.201 (без поля), работает так же
    acc = await _stored_access(client)
    await _store_access(client, {k: acc[k] for k in ("hash", "created_at", "enroll")})
    r = await client.post("/api/ansible/servers", headers=_bearer(token),
                          json={"name": "vm-33.example.test", "group_name": "any"})
    assert r.status_code == 201, r.text

    # группы без права enroll не хранятся: такой токен только читает список
    r = await client.post("/api/settings/ansible", headers=auth_headers, json={"enroll": False, "enroll_groups": ["lab"]})
    assert r.status_code == 200 and r.json()["enroll"] is False and r.json()["enroll_groups"] == []
    assert "enroll_groups" not in await _stored_access(client)
    assert (await client.get("/api/settings/ansible", headers=auth_headers)).json()["enroll_groups"] == []
    assert (await _audit(client, "ansible_token_issue"))[-1].detail == ""

    # пустое, слишком длинное имя, больше 100 групп - 422, токен не меняется
    before = await _stored_access(client)
    for bad in ([""], ["x" * 65], [f"g{n}" for n in range(101)], "lab"):
        r = await client.post("/api/settings/ansible", headers=auth_headers, json={"enroll": True, "enroll_groups": bad})
        assert r.status_code == 422, bad
    assert await _stored_access(client) == before

    # испорченная запись группы не расширяет: отказ, а не "в любую", и окно говорит о порче
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    acc = await _stored_access(client)
    assert (await client.get("/api/settings/ansible", headers=auth_headers)).json()["enroll_broken"] is False
    for n, broken in enumerate(("lab", ["lab", 2], [1], {"lab": 1}, None)):
        await _store_access(client, {**acc, "enroll_groups": broken})
        r = await client.post("/api/ansible/servers", headers=_bearer(token),
                              json={"name": f"vm-4{n}.example.test", "group_name": "lab"})
        assert r.status_code == 403 and "испорчена" in r.json()["detail"], broken
        shown = (await client.get("/api/settings/ansible", headers=auth_headers)).json()
        assert shown["enroll"] is True and shown["enroll_broken"] is True and shown["enroll_groups"] == [], broken
    assert not [s for s in (await client.get("/api/servers", headers=auth_headers)).json() if s["name"].startswith("vm-4")]
    assert (await _audit(client, "ansible_enroll_refused"))[-1].detail.endswith(' group="lab" broken_token_record')


async def test_enroll_groups_with_cyrillic_and_spaces_match_exactly(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["Прод площадка"])
    r = await client.post("/api/ansible/servers", headers=_bearer(token),
                          json={"name": "vm-35.example.test", "group_name": "Прод площадка"})
    assert r.status_code == 201, r.text
    issued = (await _audit(client, "ansible_token_issue"))[-1]
    assert issued.detail == 'enroll groups=1 ["Прод площадка"]'
    r = await client.post("/api/ansible/servers", headers=_bearer(token),
                          json={"name": "vm-36.example.test", "group_name": "прод площадка"})
    assert r.status_code == 403


async def test_issue_audit_stays_short_with_many_groups(client, auth_headers):
    """100 групп по 64 символа: в журнал - число и первые имена, валидный JSON короче 2000 символов
    (detail журнала обрезается на 2000, и полный список ломал бы запись посередине)."""
    import json

    groups = [f"{n:02d}" + "г" * 62 for n in range(100)]
    r = await client.post("/api/settings/ansible", headers=auth_headers, json={"enroll": True, "enroll_groups": groups})
    assert r.status_code == 200 and r.json()["enroll_groups"] == groups
    detail = (await _audit(client, "ansible_token_issue"))[-1].detail
    assert len(detail) < 2000 and detail.startswith("enroll groups=100 [") and detail.endswith("] ...")
    assert json.loads(detail[len("enroll groups=100 "):-len(" ...")]) == groups[:10]


def test_refusal_audit_is_rate_limited(monkeypatch):
    from app.api import ansible

    monkeypatch.setattr(ansible, "_REFUSED_MAX", 3)
    assert ansible._refusal_is_new("192.0.2.1", "prod", 100.0)
    assert not ansible._refusal_is_new("192.0.2.1", "prod", 159.0)  # тот же адрес и группа в пределах минуты
    assert ansible._refusal_is_new("192.0.2.1", "stage", 159.0)
    assert ansible._refusal_is_new("192.0.2.2", "prod", 159.0)
    assert ansible._refusal_is_new("192.0.2.1", "prod", 160.0)  # минута прошла
    # таблица не растет без предела: при переполнении уходят старые записи, а если старых нет - все
    assert ansible._refusal_is_new("192.0.2.3", "prod", 161.0) and len(ansible._refused_at) <= 3
    for n in range(10):
        ansible._refusal_is_new(f"198.51.100.{n}", "prod", 162.0)
    assert len(ansible._refused_at) <= 3
