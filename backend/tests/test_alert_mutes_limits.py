"""Заглушки (alert_mutes) с потолком: длина ключа и число ключей. Раньше два запроса по 10 МБ от
редактора одной группы раздували GET /api/servers у любого зрителя до 20 МБ, а 20 000 ключей с
replace_same_group держали event loop секунды (startswith по кортежу префиксов)."""
from app.models import Server
from app.schemas import MUTE_KEY_MAX, MUTES_MAX
from tests.test_api_access import _server


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def _mutes(client, sid):
    async with _factory(client)() as s:
        return list((await s.get(Server, sid)).alert_mutes or [])


async def test_mute_request_limits(client, auth_headers):
    sid, _ = await _server(client, auth_headers, "node-a")
    url = f"/api/servers/{sid}/alert-mutes"
    r = await client.post(url, json={"add": [f"k{i}" for i in range(MUTES_MAX + 1)]}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.post(url, json={"remove": [f"k{i}" for i in range(MUTES_MAX + 1)]}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.post(url, json={"add": ["x" * (MUTE_KEY_MAX + 1)]}, headers=auth_headers)
    assert r.status_code == 422
    # длинный ключ пункта (cron:<где>|<команда>) в пределах - как раньше
    long_key = "cron:root|" + "x" * (MUTE_KEY_MAX - 10)
    r = await client.post(url, json={"add": [long_key, "disk@1"]}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert await _mutes(client, sid) == [long_key, "disk@1"]
    for method, path, body in (
        ("PATCH", f"/api/servers/{sid}", {"alert_mutes": [f"k{i}" for i in range(MUTES_MAX + 1)]}),
        ("PATCH", f"/api/servers/{sid}", {"alert_mutes": ["x" * (MUTE_KEY_MAX + 1)]}),
        ("POST", "/api/checks", {"name": "c", "type": "http", "target": "https://example.com/",
                                 "alert_mutes": [f"k{i}" for i in range(MUTES_MAX + 1)]}),
    ):
        r = await client.request(method, path, json=body, headers=auth_headers)
        assert r.status_code == 422, (path, r.text)
    r = await client.post("/api/checks", json={"name": "c", "type": "http", "target": "https://example.com/"},
                          headers=auth_headers)
    r = await client.patch(f"/api/checks/{r.json()['id']}", json={"alert_mutes": ["x" * (MUTE_KEY_MAX + 1)]},
                           headers=auth_headers)
    assert r.status_code == 422


async def test_mutes_do_not_grow_past_the_cap(client, auth_headers):
    sid, _ = await _server(client, auth_headers, "node-a")
    full = [f"k{i}" for i in range(MUTES_MAX)]
    async with _factory(client)() as s:
        (await s.get(Server, sid)).alert_mutes = full
        await s.commit()
    url = f"/api/servers/{sid}/alert-mutes"
    r = await client.post(url, json={"add": ["one-more"]}, headers=auth_headers)
    assert r.status_code == 422
    assert await _mutes(client, sid) == full
    # заменить и снять можно всегда
    r = await client.post(url, json={"add": ["one-more"], "remove": ["k0"]}, headers=auth_headers)
    assert r.status_code == 200, r.text
    r = await client.post(url, json={"remove": ["k1", "k2"]}, headers=auth_headers)
    assert r.status_code == 200 and len(await _mutes(client, sid)) == MUTES_MAX - 2


async def test_replace_same_group_keeps_other_keys(client, auth_headers):
    sid, _ = await _server(client, auth_headers, "node-a")
    url = f"/api/servers/{sid}/alert-mutes"
    await client.post(url, json={"add": ["home:dbdump@aaa", "home:dbdumps@x", "osupd:eol@1", "disk"]},
                      headers=auth_headers)
    r = await client.post(url, json={"add": ["home:dbdump@bbb", "osupd:eol@2"], "replace_same_group": True},
                          headers=auth_headers)
    assert r.status_code == 200
    # тот же пункт с новым отпечатком заменил старый, соседний пункт с похожим именем остался
    assert await _mutes(client, sid) == ["home:dbdumps@x", "disk", "home:dbdump@bbb", "osupd:eol@2"]
