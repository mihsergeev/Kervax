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


async def test_parallel_enroll_outside_the_token_groups_locks_nothing(client, auth_headers):
    """Отказ по группе приходит до отметки токена: строку токена он не запирает, параллельные
    задачи в разрешенные группы заводят свои серверы, а отзыв не ждет отказанных."""
    r = await client.post("/api/settings/ansible", headers=auth_headers, json={"enroll": True, "enroll_groups": ["lab"]})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    bodies = [{"name": f"vm-g{n}.example.test", "group_name": "lab" if n % 2 == 0 else "prod"} for n in range(6)]
    responses = await asyncio.gather(*[client.post("/api/ansible/servers", json=b, headers=_bearer(token))
                                       for b in bodies])
    assert [r.status_code for r in responses] == [201, 403] * 3
    servers = (await client.get("/api/servers", headers=auth_headers)).json()
    assert sorted(s["name"] for s in servers) == ["vm-g0.example.test", "vm-g2.example.test", "vm-g4.example.test"]
    assert {s["group_name"] for s in servers} == {"lab"}
    revoked = await asyncio.wait_for(client.delete("/api/settings/ansible", headers=auth_headers), timeout=10)
    assert revoked.status_code == 204
    assert (await client.post("/api/ansible/servers", json=bodies[0] | {"name": "vm-g9.example.test"},
                              headers=_bearer(token))).status_code == 401
