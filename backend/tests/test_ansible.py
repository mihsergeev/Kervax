"""Доступ ansible к списку нод.

Helper'ы на нодах выкатывает плейбук kervax_helpers.yml. Хосты для него раньше
копировались из "Требует действий" каждой из трех панелей, а запуск без -l пошел бы
по всему инвентарю. Теперь плагин инвентаря спрашивает панели сам - по отдельному
токену только на чтение.
"""

import asyncio

import pytest

from tests.test_users import _mk_viewer


async def _report(client, token: str, **extra) -> None:
    body = {"hostname": "corp-shopado", "os": "Ubuntu", "agent_version": "2.10",
            "cpu_percent": 5, "mem_used": 1, "mem_total": 2, **extra}
    r = await client.post("/api/agent/report", json=body,
                          headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text


async def test_token_is_shown_once_and_lists_nodes_to_update(client, auth_headers, monkeypatch):
    # раздается timesync-setup 0.3, на ноде стоит 0.2 - плейбук её обновит
    for where in ("app.api.ansible.current_setup_versions",
                  "app.api.servers._current_setup_versions"):
        monkeypatch.setattr(where, lambda: {"timesync-setup": "0.3"})
    r = await client.post("/api/servers", json={"name": "corp-shop-ado"}, headers=auth_headers)
    old = r.json()["token"]
    await _report(client, old, setup_versions={"timesync-setup": "0.2"})
    r = await client.post("/api/servers", json={"name": "fresh"}, headers=auth_headers)
    fresh = r.json()["token"]
    await _report(client, fresh, hostname="fresh", setup_versions={"timesync-setup": "0.3"})
    # агент ни разу не прислал отчет - в инвентарь не идет
    await client.post("/api/servers", json={"name": "never-reported"}, headers=auth_headers)

    r = await client.get("/api/settings/ansible", headers=auth_headers)
    assert r.json()["enabled"] is False
    r = await client.post("/api/settings/ansible", headers=auth_headers)
    assert r.status_code == 200
    token = r.json()["token"]
    assert len(token) >= 40

    r = await client.get("/api/ansible/servers", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    rows = {x["name"]: x for x in r.json()["servers"]}
    assert set(rows) == {"corp-shop-ado", "fresh"}
    # имя в панели и hostname расходятся - отдаем оба, инвентарь найдет по любому
    assert rows["corp-shop-ado"]["hostname"] == "corp-shopado"
    assert rows["corp-shop-ado"]["rollout"] is True
    assert rows["corp-shop-ado"]["outdated"] == ["timesync-setup"]
    assert rows["fresh"]["rollout"] is False

    # в настройках видно, что связка работает
    r = await client.get("/api/settings/ansible", headers=auth_headers)
    assert r.json()["enabled"] is True and r.json()["used_at"]
    # сам токен из настроек больше не достать - в базе только хеш
    assert token not in r.text

    # тот же признак идет на главную: список там и в ansible не разойдется
    r = await client.get("/api/servers", headers=auth_headers)
    flags = {x["name"]: x["helper_rollout"] for x in r.json()}
    assert flags["corp-shop-ado"] is True and flags["fresh"] is False


async def test_skip_kervax_updates_cancels_pending_work_and_can_be_reversed(client, auth_headers, monkeypatch):
    for location in ("app.api.ansible.current_setup_versions", "app.api.servers._current_setup_versions"):
        monkeypatch.setattr(location, lambda: {"timesync-setup": "0.3"})
    monkeypatch.setattr("app.api.servers._available_agent_version", lambda: "2.71")

    async def enroll(name):
        response = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
        assert response.is_success
        node = response.json()
        await _report(client, node["token"], hostname=name, setup_versions={"timesync-setup": "0.2"},
                      caps={"watchdog": False})
        return node["server"]["id"], node["token"]

    old, old_token = await enroll("test-legacy")
    current, _ = await enroll("test-current")

    async def settings(skip):
        response = await client.patch(f"/api/servers/{old}", json={"skip_kervax_updates": skip}, headers=auth_headers)
        assert response.is_success, response.text
        return response.json()

    async def update_agents():
        response = await client.post("/api/servers/agent-update", json={"version": "2.71", "track": True},
                                     headers=auth_headers)
        assert response.is_success, response.text
        return {row["id"]: row for row in response.json()}

    async def track_helpers():
        response = await client.post("/api/servers/fleet-rollout/helpers",
                                     json={"hosts": ["test-legacy", "test-current"]}, headers=auth_headers)
        assert response.is_success, response.text
        return response.json()["helpers"]["hosts"]

    issued = await client.post("/api/settings/ansible", headers=auth_headers)
    inventory_auth = {"Authorization": f"Bearer {issued.json()['token']}"}

    async def inventory():
        response = await client.get("/api/ansible/servers", headers=inventory_auth)
        assert response.is_success, response.text
        return {row["name"]: row for row in response.json()["servers"]}

    assert set(await track_helpers()) == {"test-legacy", "test-current"}
    assert (await update_agents())[old]["target_agent_version"] == "2.71"
    assert (await inventory())["test-legacy"]["rollout"]
    excluded = await settings(True)
    assert excluded["enabled"] and excluded["online"]
    assert excluded["skip_kervax_updates"] and not excluded["helper_rollout"]
    assert excluded["helper_advice"] == [] and excluded["target_agent_version"] == ""

    progress = (await client.get("/api/servers/fleet-rollout", headers=auth_headers)).json()
    assert progress["agent"]["ids"] == [current]
    assert progress["helpers"]["hosts"] == ["test-current"]
    assert await track_helpers() == ["test-current"]
    assert set(await update_agents()) == {current}
    rows = await inventory()
    assert rows["test-legacy"]["online"] and rows["test-legacy"]["enabled"]
    assert not rows["test-legacy"]["rollout"] and rows["test-legacy"]["outdated"] == []
    assert rows["test-current"]["rollout"]

    response = await client.post("/api/agent/report", json={
        "hostname": "test-legacy", "agent_version": "2.10", "mem_used": 1, "mem_total": 2,
        "setup_versions": {"timesync-setup": "0.2"}, "caps": {"watchdog": False},
    }, headers={"Authorization": f"Bearer {old_token}"})
    assert response.is_success and response.json()["update"] is None
    viewer = await _mk_viewer(client, auth_headers)
    response = await client.patch(f"/api/servers/{old}", json={"skip_kervax_updates": False}, headers=viewer)
    assert response.status_code == 403

    restored = await settings(False)
    assert not restored["skip_kervax_updates"] and restored["helper_rollout"]
    assert restored["target_agent_version"] == ""
    assert (await inventory())["test-legacy"]["rollout"]
    assert (await update_agents())[old]["target_agent_version"] == "2.71"


async def test_wrong_or_revoked_token_is_refused(client, auth_headers):
    r = await client.get("/api/ansible/servers")
    assert r.status_code == 401  # доступ не включен
    r = await client.post("/api/settings/ansible", headers=auth_headers)
    token = r.json()["token"]
    r = await client.get("/api/ansible/servers", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401
    # новый токен заменяет старый
    r = await client.post("/api/settings/ansible", headers=auth_headers)
    newer = r.json()["token"]
    r = await client.get("/api/ansible/servers", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    r = await client.get("/api/ansible/servers", headers={"Authorization": f"Bearer {newer}"})
    assert r.status_code == 200
    r = await client.delete("/api/settings/ansible", headers=auth_headers)
    assert r.status_code == 204
    r = await client.get("/api/ansible/servers", headers={"Authorization": f"Bearer {newer}"})
    assert r.status_code == 401


async def test_only_admin_manages_the_token(client, auth_headers):
    viewer = await _mk_viewer(client, auth_headers)
    assert (await client.get("/api/settings/ansible", headers=viewer)).status_code == 403
    assert (await client.post("/api/settings/ansible", headers=viewer)).status_code == 403
    # и JWT обычной учетки ansible-ручку не открывает: там только свой токен
    assert (await client.get("/api/ansible/servers", headers=auth_headers)).status_code == 401


@pytest.mark.parametrize("rotate", [False, True])
async def test_inventory_request_cannot_restore_old_token(client, auth_headers, monkeypatch, rotate):
    from app.api import ansible

    entered = asyncio.Event()
    resume = asyncio.Event()
    original = ansible.nodes

    async def paused_nodes(*args):
        entered.set()
        await resume.wait()
        return await original(*args)

    monkeypatch.setattr(ansible, "nodes", paused_nodes)
    issued = await client.post("/api/settings/ansible", headers=auth_headers)
    old_headers = {"Authorization": f"Bearer {issued.json()['token']}"}
    pending = asyncio.create_task(client.get("/api/ansible/servers", headers=old_headers))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        if rotate:
            changed = await client.post("/api/settings/ansible", headers=auth_headers)
            assert changed.status_code == 200
        else:
            changed = await client.delete("/api/settings/ansible", headers=auth_headers)
            assert changed.status_code == 204
    finally:
        resume.set()
        result = await asyncio.wait_for(pending, timeout=5)
    assert (await client.get("/api/ansible/servers", headers=old_headers)).status_code == 401
    assert result.status_code == 401

    status = await client.get("/api/settings/ansible", headers=auth_headers)
    assert status.json()["enabled"] is rotate
    assert not status.json()["used_at"]
    if rotate:
        new_headers = {"Authorization": f"Bearer {changed.json()['token']}"}
        assert (await client.get("/api/ansible/servers", headers=new_headers)).status_code == 200


def test_webserver_helper_is_needed_where_it_already_counts_requests():
    """host-a: агент веб-сервер не распознал (web_services пуст), а helper 0.7 слал
    блок запросов - устаревший helper там не флагался ни разу."""
    from app.setup_scripts import setup_needed

    assert setup_needed("webserver-setup", {"web_services": [{"kind": "nginx"}]})
    assert setup_needed("webserver-setup", {"extras": {"web-rate": {"ts": 1, "rpm": 0, "logs": []}}})
    # без веб-сервера и без блока - не нужен: доменов там все равно нет
    assert not setup_needed("webserver-setup", {"extras": {"custom-backups": {}}})


def test_docker_proxy_helper_only_where_access_was_given():
    """dockerproxy-setup укрепляет уже выданный доступ к Docker; там, где прокси нет, доступ
    не давали - и helper туда не зовется."""
    from app.setup_scripts import setup_needed

    with_proxy = {"docker": {"present": True, "access": True, "containers": [
        {"name": "web-1"}, {"name": "kervax-docker-proxy", "image": "wollomatic/socket-proxy:1"}]}}
    assert setup_needed("dockerproxy-setup", with_proxy)
    assert not setup_needed("dockerproxy-setup", {"docker": {"present": True, "access": False}})
    assert not setup_needed("dockerproxy-setup", {"docker": {"present": True, "access": True,
                                                             "containers": [{"name": "web-1"}]}})


def test_fresh_node_is_not_asked_for_helpers():
    """Установщик ставит helper'ы уже после старта агента: первые минуты их отсутствие не повод
    звать "поставьте" (плашки мигали и пропадали сами)."""
    from datetime import datetime, timedelta, timezone

    from app.api.servers import _fresh_node, _helper_advice
    from app.models import Server

    now = datetime.now(timezone.utc)
    rep = {"agent_version": "2.24", "setup_versions": {}}
    s = Server(name="new", token_hash="x", enabled=True, last_report=rep,
               first_report_at=now - timedelta(minutes=3))
    cur = {"timesync-setup": "0.2"}
    assert _fresh_node(s, now) and _helper_advice(s, cur) == []
    # устаревший helper установщик не приносит (берет свежие у панели) - его видно сразу
    s.last_report = {**rep, "setup_versions": {"timesync-setup": "0.1"}}
    assert [a.name for a in _helper_advice(s, cur)] == ["timesync-setup"]
    s.last_report = rep
    s.first_report_at = now - timedelta(minutes=30)  # установщик давно закончил
    assert not _fresh_node(s, now) and [a.name for a in _helper_advice(s, cur)] == ["timesync-setup"]
    s.first_report_at = None  # нода, заведенная до этого поля
    assert not _fresh_node(s, now)


def test_relay_helper_is_asked_for_on_a_fresh_node():
    """Галочку ретранслятора включили через пару минут после установки агента: установщик уже
    прошел и relay-setup не принесет. Нода сразу в kervax_outdated, а не через 20 минут -
    иначе плейбук с -l kervax_outdated отвечал "no hosts", а карточка звала его гонять."""
    from datetime import datetime, timedelta, timezone

    from app.api.ansible import node_of
    from app.api.servers import _fresh_node, _helper_advice
    from app.models import Server

    now = datetime.now(timezone.utc)
    rep = {"agent_version": "2.46", "setup_versions": {"timesync-setup": "0.2"}}
    s = Server(id=7, name="kz-relay", token_hash="x", enabled=True, last_report=rep, last_seen=now,
               first_report_at=now - timedelta(minutes=15), relay_enabled=True,
               offline_after_seconds=180)
    cur = {"timesync-setup": "0.2", "relay-setup": "0.1", "units-setup": "0.5"}
    assert _fresh_node(s, now)
    # units-setup установщик еще может принести - молчим; relay-setup - нет
    assert [a.name for a in _helper_advice(s, cur)] == ["relay-setup"]
    n = node_of(s, cur, now)
    assert n is not None and n.rollout and [a.name for a in n.outdated] == ["relay-setup"]
    s.relay_enabled = False
    assert _helper_advice(s, cur) == []


def test_gre_helper_waits_for_the_installer_after_install_through_gre():
    """Ставили "Через GRE" из окна установки: GRE включен до установщика, gre-setup он ставит
    сам, а агент с первого отчета ходит туннелем. Пока идет окно установки helper'ов, карточка
    не зовет "выполните curl | sudo bash" с версией "?" - его поставит установщик. Не встал
    за окно - зовет. GRE включили галочкой на уже живой ноде - зовет сразу, как relay-setup."""
    from datetime import datetime, timedelta, timezone

    from app.api.servers import _helper_advice
    from app.models import Server

    now = datetime.now(timezone.utc)
    rep = {"agent_version": "2.56", "setup_versions": {"timesync-setup": "0.2"}, "connect": "10.254.0.1"}
    s = Server(id=8, name="dpi-new", token_hash="x", enabled=True, last_report=rep, last_seen=now,
               first_report_at=now - timedelta(minutes=2), gre_enabled=True)
    cur = {"timesync-setup": "0.2", "gre-setup": "0.2"}
    assert _helper_advice(s, cur) == []
    # отчет с туннельного адреса без connect= в нем - тоже установка через туннель
    s.last_report, s.gre_agent_at = {**rep, "connect": ""}, now
    assert _helper_advice(s, cur) == []
    # окно установки прошло, а helper так и не встал
    s.first_report_at = now - timedelta(minutes=30)
    assert [a.name for a in _helper_advice(s, cur)] == ["gre-setup"]
    # галочку включили на живой ноде, агент ходит напрямую: установщик gre-setup не принесет
    s.first_report_at, s.gre_agent_at = now - timedelta(minutes=2), None
    assert [a.name for a in _helper_advice(s, cur)] == ["gre-setup"]


async def test_first_report_marks_the_node_fresh(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "fresh-one"}, headers=auth_headers)
    token = r.json()["token"]
    srv = [x for x in (await client.get("/api/servers", headers=auth_headers)).json() if x["name"] == "fresh-one"][0]
    assert srv["fresh"] is False  # отчетов еще нет
    await _report(client, token, hostname="fresh-one", setup_versions={})
    srv = [x for x in (await client.get("/api/servers", headers=auth_headers)).json() if x["name"] == "fresh-one"][0]
    assert srv["fresh"] is True and srv["helper_advice"] == []


async def test_window_sees_the_inventory_with_details(client, auth_headers, monkeypatch):
    """Окно Ansible показывает то же, что получит плагин инвентаря, с подробностями: до какой
    версии обновится helper. Без токена: админ видит инвентарь еще до того, как включит доступ."""
    for where in ("app.api.ansible.current_setup_versions",
                  "app.api.servers._current_setup_versions"):
        monkeypatch.setattr(where, lambda: {"timesync-setup": "0.3"})
    r = await client.post("/api/servers", json={"name": "web-a"}, headers=auth_headers)
    await _report(client, r.json()["token"], hostname="web-a", setup_versions={"timesync-setup": "0.2"})
    await client.post("/api/servers", json={"name": "never-reported"}, headers=auth_headers)

    r = await client.get("/api/settings/ansible/nodes", headers=auth_headers)
    assert r.status_code == 200, r.text
    nodes = r.json()["nodes"]
    assert [n["name"] for n in nodes] == ["web-a"]
    n = nodes[0]
    assert n["rollout"] is True and n["online"] is True and n["issues"] == []
    assert [(a["name"], a["installed"], a["current"]) for a in n["outdated"]] == [("timesync-setup", "0.2", "0.3")]
    viewer = await _mk_viewer(client, auth_headers)
    assert (await client.get("/api/settings/ansible/nodes", headers=viewer)).status_code == 403
    # плагин получает тот же расчет
    token = (await client.post("/api/settings/ansible", headers=auth_headers)).json()["token"]
    r = await client.get("/api/ansible/servers", headers={"Authorization": f"Bearer {token}"})
    assert [(x["name"], x["rollout"], x["outdated"]) for x in r.json()["servers"]] == [("web-a", True, ["timesync-setup"])]


async def test_manual_helper_not_installed_does_not_call_node_to_rollout(client, auth_headers, monkeypatch):
    """Helper "только явной установкой" (KERVAX_SETUP_MANUAL) плейбук массово не ставит, только
    обновляет стоящий. Нода, где он лишь советуется, в kervax_outdated не идет: прогон по ней
    проходил вхолостую, а нода из группы не уходила. В карточке совет остается."""
    cur = {"timesync-setup": "0.3", "demo-manual-setup": "0.2"}
    for where in ("app.api.ansible.current_setup_versions", "app.api.servers._current_setup_versions"):
        monkeypatch.setattr(where, lambda: cur)
    monkeypatch.setattr("app.api.servers.setup_manual", lambda name: name == "demo-manual-setup")
    nodes = {
        "only-manual": {"timesync-setup": "0.3"},
        "manual-old": {"timesync-setup": "0.3", "demo-manual-setup": "0.1"},
        "manual-and-old": {"timesync-setup": "0.2"},
    }
    for name, sv in nodes.items():
        r = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
        await _report(client, r.json()["token"], hostname=name, setup_versions=sv)
    # установщик давно закончил: отсутствие helper'а - уже совет (servers.FRESH_NODE)
    from datetime import datetime, timedelta, timezone

    from sqlalchemy import update

    from app.models import Server
    async with client._transport.app.state.session_factory() as session:
        await session.execute(update(Server).values(first_report_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await session.commit()
    r = await client.post("/api/settings/ansible", headers=auth_headers)
    token = r.json()["token"]
    r = await client.get("/api/ansible/servers", headers={"Authorization": f"Bearer {token}"})
    rows = {x["name"]: (x["rollout"], x["outdated"]) for x in r.json()["servers"]}
    assert rows == {
        "only-manual": (False, []),
        "manual-old": (True, ["demo-manual-setup"]),
        "manual-and-old": (True, ["timesync-setup"]),
    }
    r = await client.get("/api/servers", headers=auth_headers)
    srv = {x["name"]: x for x in r.json()}
    assert srv["only-manual"]["helper_rollout"] is False
    assert [a["name"] for a in srv["only-manual"]["helper_advice"]] == ["demo-manual-setup"]
    assert srv["manual-old"]["helper_rollout"] is True


def test_setup_manual_reads_marker(tmp_path, monkeypatch):
    from app import setup_scripts
    from app.config import get_settings

    (tmp_path / "demo-manual-setup.sh").write_text("#!/bin/bash\nKERVAX_SETUP_VERSION=0.1\nKERVAX_SETUP_MANUAL=1\n",
                                                   encoding="utf-8")
    (tmp_path / "demo-setup.sh").write_text("#!/bin/bash\nKERVAX_SETUP_VERSION=0.1\n", encoding="utf-8")
    monkeypatch.setattr(get_settings(), "agent_dist_dir", str(tmp_path))
    assert setup_scripts.setup_manual("demo-manual-setup") is True
    assert setup_scripts.setup_manual("demo-setup") is False
    assert setup_scripts.setup_manual("missing-setup") is False
    # все настоящие KERVAX_SETUP_MANUAL из репо распознаются
    from pathlib import Path
    agent = Path(__file__).resolve().parents[2] / "agent"
    monkeypatch.setattr(get_settings(), "agent_dist_dir", str(agent))
    marked = sorted(p.stem for p in agent.glob("*.sh") if "\nKERVAX_SETUP_MANUAL=1" in p.read_text(encoding="utf-8"))
    assert "docker-origin-setup" in marked
    assert all(setup_scripts.setup_manual(n) for n in marked)
