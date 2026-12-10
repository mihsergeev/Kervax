"""Ansible заводит серверы параллельно: гонки на PostgreSQL (KERVAX_TEST_PG, прогон -m pg).

Отметка использования токена ansible запирает его строку до коммита нового сервера: отзыв ждет
коммита, а параллельные задачи ansible проверяют имя по очереди. На SQLite записи и так идут по
одной, поэтому тесты только для PostgreSQL."""
import asyncio
import os

import pytest

from tests.test_ansible_enroll import _audit, _bearer, _issue

pytestmark = pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="dedicated PostgreSQL concurrency test")


async def test_parallel_enroll_with_one_name_creates_one_server(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    body = {"name": "vm-race.example.test"}
    responses = await asyncio.gather(*[client.post("/api/ansible/servers", json=body, headers=_bearer(token))
                                       for _ in range(4)])
    assert sorted(r.status_code for r in responses) == [201, 409, 409, 409]
    servers = (await client.get("/api/servers", headers=auth_headers)).json()
    assert [s["name"] for s in servers] == ["vm-race.example.test"]
    assert len(await _audit(client, "server_create")) == 1


async def test_parallel_enroll_with_distinct_names(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    responses = await asyncio.gather(*[
        client.post("/api/ansible/servers", json={"name": f"vm-{n}.example.test"}, headers=_bearer(token))
        for n in range(4)])
    assert [r.status_code for r in responses] == [201] * 4
    assert len((await client.get("/api/servers", headers=auth_headers)).json()) == 4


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


async def test_revoke_waits_for_an_enroll_that_already_holds_the_token(client, auth_headers, monkeypatch):
    from app.api import ansible

    entered = asyncio.Event()
    resume = asyncio.Event()
    token = await _issue(client, auth_headers, enroll=True)
    original = ansible._name_free

    async def paused(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    # токен уже отмечен (строка заперта), запрос проверяет имя
    monkeypatch.setattr(ansible, "_name_free", paused)
    pending = asyncio.create_task(client.post("/api/ansible/servers", headers=_bearer(token),
                                              json={"name": "vm-15.example.test"}))
    revoke = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        revoke = asyncio.create_task(client.delete("/api/settings/ansible", headers=auth_headers))
        await asyncio.sleep(0.5)
        assert not revoke.done()  # отзыв ждет коммита заведенного сервера
    finally:
        resume.set()
        result = await asyncio.wait_for(pending, timeout=10)
        if revoke is not None:
            revoked = await asyncio.wait_for(revoke, timeout=10)
    assert result.status_code == 201, result.text
    assert revoked.status_code == 204
    assert (await client.post("/api/ansible/servers", json={"name": "vm-16.example.test"},
                              headers=_bearer(token))).status_code == 401
    assert [s["name"] for s in (await client.get("/api/servers", headers=auth_headers)).json()] == ["vm-15.example.test"]


async def test_refusal_by_group_does_not_wait_for_the_locked_token(client, auth_headers, monkeypatch):
    """Отказ по группе приходит до отметки токена и строку токена не запирает: пока другая задача
    держит ее запертой (токен отмечен, имя проверяется), запрос в чужую группу сразу получает 403.
    Проверка группы после отметки ждала бы коммита той задачи."""
    from app.api import ansible

    entered = asyncio.Event()
    resume = asyncio.Event()
    token = await _issue(client, auth_headers, enroll=True, enroll_groups=["lab"])
    original = ansible._name_free

    async def paused(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(ansible, "_name_free", paused)
    holder = asyncio.create_task(client.post("/api/ansible/servers", headers=_bearer(token),
                                             json={"name": "vm-g20.example.test", "group_name": "lab"}))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        refused = await asyncio.wait_for(
            client.post("/api/ansible/servers", headers=_bearer(token),
                        json={"name": "vm-g21.example.test", "group_name": "prod"}), timeout=3)
        assert refused.status_code == 403, refused.text
        assert not holder.done()
    finally:
        resume.set()
        held = await asyncio.wait_for(holder, timeout=10)
    assert held.status_code == 201, held.text
    assert [s["name"] for s in (await client.get("/api/servers", headers=auth_headers)).json()] == ["vm-g20.example.test"]


async def test_parallel_enroll_into_allowed_and_other_groups(client, auth_headers, monkeypatch):
    """Параллельные задачи в разрешенную и чужую группы: разрешенные заводят свои серверы, отказ
    по группе до отметки токена (отметок ровно столько, сколько разрешенных), журнал отказов не
    засыпается одинаковыми строками, отзыв потом проходит."""
    from app.api import ansible

    r = await client.post("/api/settings/ansible", headers=auth_headers, json={"enroll": True, "enroll_groups": ["lab"]})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    original = ansible.settings_store.mark_ansible_used
    marks = []

    async def counted(*args, **kwargs):
        marks.append(1)
        return await original(*args, **kwargs)

    monkeypatch.setattr(ansible.settings_store, "mark_ansible_used", counted)
    bodies = [{"name": f"vm-g{n}.example.test", "group_name": "lab" if n % 2 == 0 else "prod"} for n in range(6)]
    responses = await asyncio.gather(*[client.post("/api/ansible/servers", json=b, headers=_bearer(token))
                                       for b in bodies])
    assert [r.status_code for r in responses] == [201, 403] * 3
    servers = (await client.get("/api/servers", headers=auth_headers)).json()
    assert sorted(s["name"] for s in servers) == ["vm-g0.example.test", "vm-g2.example.test", "vm-g4.example.test"]
    assert {s["group_name"] for s in servers} == {"lab"}
    assert len(marks) == 3
    refused, = await _audit(client, "ansible_enroll_refused")  # три отказа с одного адреса в "prod"
    assert refused.username == "ansible-token" and 'group="prod"' in refused.detail
    revoked = await asyncio.wait_for(client.delete("/api/settings/ansible", headers=auth_headers), timeout=10)
    assert revoked.status_code == 204
    assert (await client.post("/api/ansible/servers", json=bodies[0] | {"name": "vm-g9.example.test"},
                              headers=_bearer(token))).status_code == 401


async def test_parallel_enroll_with_gre_takes_distinct_networks(client, auth_headers):
    token = await _issue(client, auth_headers, enroll=True)
    responses = await asyncio.gather(*[
        client.post("/api/ansible/servers", headers=_bearer(token),
                    json={"name": f"dpi-{n}.example.test", "agent_ip": f"198.51.100.{n + 1}", "gre": True})
        for n in range(4)])
    assert [r.status_code for r in responses] == [201] * 4, [r.text for r in responses]
    assert sorted(r.json()["gre"]["net"] for r in responses) == [f"10.254.0.{4 * n}/30" for n in range(4)]
    assert len(await _audit(client, "gre_on")) == 4


async def test_parallel_resume_issues_tokens_one_by_one(client, auth_headers):
    from app.models import Server
    from app.security import hash_agent_token

    token = await _issue(client, auth_headers, enroll=True)
    r = await client.post("/api/ansible/servers", headers=_bearer(token),
                          json={"name": "vm-res.example.test", "agent_ip": "198.51.100.50", "gre": True})
    sid = r.json()["server"]["id"]
    body = {"name": "vm-res.example.test", "agent_ip": "198.51.100.51", "gre": True, "resume": True}
    responses = await asyncio.gather(*[client.post("/api/ansible/servers", json=body, headers=_bearer(token))
                                       for _ in range(4)])
    assert [r.status_code for r in responses] == [200] * 4, [r.text for r in responses]
    tokens = {r.json()["token"] for r in responses}
    assert len(tokens) == 4
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        srv = await session.get(Server, sid)
        # действует ровно один из выданных токенов - последнего коммита
        assert sum(srv.token_hash == hash_agent_token(t) for t in tokens) == 1
        assert (srv.agent_ip, srv.gre_peer, srv.gre_net) == ("198.51.100.51", "198.51.100.51", "10.254.0.0/30")
    assert len(await _audit(client, "server_rotate")) == 4
    assert [s["name"] for s in (await client.get("/api/servers", headers=auth_headers)).json()] == ["vm-res.example.test"]


async def test_resume_holds_the_server_row_until_commit(client, auth_headers, monkeypatch):
    """resume запер строку сервера: перевыпуск токена админом в окне ждет коммита и выдает свой
    токен после, а не между проверкой "агент не отчитывался" и записью."""
    from app.api import ansible
    from app.models import Server
    from app.security import hash_agent_token

    entered = asyncio.Event()
    resume = asyncio.Event()
    token = await _issue(client, auth_headers, enroll=True)
    r = await client.post("/api/ansible/servers", headers=_bearer(token), json={"name": "vm-lock.example.test"})
    sid = r.json()["server"]["id"]
    original = ansible._resume

    async def paused(*args, **kwargs):
        entered.set()
        await resume.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(ansible, "_resume", paused)
    pending = asyncio.create_task(client.post("/api/ansible/servers", headers=_bearer(token),
                                              json={"name": "vm-lock.example.test", "resume": True}))
    rotate = None
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        rotate = asyncio.create_task(client.post(f"/api/servers/{sid}/rotate", headers=auth_headers))
        await asyncio.sleep(0.5)
        assert not rotate.done()  # строка сервера заперта resume
    finally:
        resume.set()
        resumed = await asyncio.wait_for(pending, timeout=10)
        rotated = await asyncio.wait_for(rotate, timeout=10) if rotate is not None else None
    assert resumed.status_code == 200, resumed.text
    assert rotated.status_code == 200, rotated.text
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        srv = await session.get(Server, sid)
        assert srv.token_hash == hash_agent_token(rotated.json()["token"])
