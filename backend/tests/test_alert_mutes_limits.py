"""Заглушки (alert_mutes) с потолком на ДОБАВЛЯЕМОЕ (app/mute_limits.py). Раньше два запроса по 10 МБ
от редактора одной группы раздували GET /api/servers у любого зрителя до 20 МБ, а 20 000 ключей с
replace_same_group держали event loop секунды. Но уже лежащие ключи любой длины (крон с длинной
командой) и любого числа сохраняются формой сервера и снимаются как есть."""
from app.models import Server
from app.mute_limits import MUTE_KEY_MAX, MUTES_CHARS, MUTES_LIST_MAX, MUTES_MAX
from tests.test_api_access import _server


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


async def _mutes(client, sid):
    async with _factory(client)() as s:
        return list((await s.get(Server, sid)).alert_mutes or [])


async def _put(client, sid, mutes):
    async with _factory(client)() as s:
        (await s.get(Server, sid)).alert_mutes = mutes
        await s.commit()


async def test_added_mutes_are_limited(client, auth_headers):
    sid, _ = await _server(client, auth_headers, "node-a")
    url = f"/api/servers/{sid}/alert-mutes"
    r = await client.post(url, json={"add": [f"k{i}" for i in range(MUTES_MAX + 1)]}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.post(url, json={"add": ["x" * (MUTE_KEY_MAX + 1)]}, headers=auth_headers)
    assert r.status_code == 422
    # много длинных ключей разом - тоже нет: объем списка не раздуть
    n = MUTES_CHARS // MUTE_KEY_MAX + 1
    r = await client.post(url, json={"add": [f"cron:{i}|" + "x" * (MUTE_KEY_MAX - 12) for i in range(n)]},
                          headers=auth_headers)
    assert r.status_code == 422
    assert await _mutes(client, sid) == []
    # длинный крон в пределах - глушится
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


async def test_existing_long_and_many_mutes_survive_the_server_form(client, auth_headers):
    """Форма сервера шлет список целиком: сервер с уже заглушенным длинным кроном (и с тысячей
    ключей) сохраняется, и заглушку можно снять."""
    sid, _ = await _server(client, auth_headers, "node-a")
    huge = "cron:root|" + "y" * (2 * MUTE_KEY_MAX)
    await _put(client, sid, [huge, "disk@1"])
    r = await client.patch(f"/api/servers/{sid}", json={"alert_mutes": [huge, "disk@1", "load"]}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert await _mutes(client, sid) == [huge, "disk@1", "load"]
    r = await client.post(f"/api/servers/{sid}/alert-mutes", json={"remove": [huge]}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert await _mutes(client, sid) == ["disk@1", "load"]

    full = [f"k{i}" for i in range(MUTES_MAX + 5)]
    await _put(client, sid, full)
    r = await client.patch(f"/api/servers/{sid}", json={"alert_mutes": full, "name": "node-b"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    url = f"/api/servers/{sid}/alert-mutes"
    r = await client.post(url, json={"add": ["one-more"]}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.patch(f"/api/servers/{sid}", json={"alert_mutes": [*full, "one-more"]}, headers=auth_headers)
    assert r.status_code == 422
    assert await _mutes(client, sid) == full
    # заменить и снять можно всегда
    r = await client.post(url, json={"add": ["one-more"], "remove": ["k0"]}, headers=auth_headers)
    assert r.status_code == 200, r.text
    r = await client.post(url, json={"remove": ["k1", "k2"]}, headers=auth_headers)
    assert r.status_code == 200 and len(await _mutes(client, sid)) == MUTES_MAX + 3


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


async def test_repeats_and_volume_do_not_bloat_the_list(client, auth_headers):
    """Повторы уже лежащего ключа не новые, но и в базу не попадают; новый монитор с тысячей
    ключей по 4 КБ - это мегабайты в каждом GET /api/checks, потолок объема и для него."""
    sid, _ = await _server(client, auth_headers, "node-a")
    await _put(client, sid, ["disk@1"])
    r = await client.patch(f"/api/servers/{sid}", json={"alert_mutes": ["disk@1"] * 5000}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert await _mutes(client, sid) == ["disk@1"]
    keys = [f"{i}|" + "x" * (MUTE_KEY_MAX - 8) for i in range(MUTES_CHARS // MUTE_KEY_MAX + 1)]
    r = await client.post("/api/checks", json={"name": "c", "type": "http", "target": "https://example.com/",
                                               "alert_mutes": keys}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.post("/api/checks", json={"name": "c", "type": "http", "target": "https://example.com/",
                                               "alert_mutes": ["a", "a", "b"]}, headers=auth_headers)
    assert r.status_code in (200, 201) and r.json()["alert_mutes"] == ["a", "b"]
    r = await client.patch(f"/api/checks/{r.json()['id']}", json={"alert_mutes": ["a"] * 3000}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["alert_mutes"] == ["a"]


async def test_full_lists_and_remove_have_an_item_cap(client, auth_headers):
    """Полный список и remove без потолка разбирались бы целиком: в тело 4 МБ влезает миллион
    коротких ключей. Сверх MUTES_LIST_MAX - 422 еще в схеме, а длинный лежащий ключ снимается."""
    sid, _ = await _server(client, auth_headers, "node-a")
    many = ["a"] * (MUTES_LIST_MAX + 1)
    r = await client.post(f"/api/servers/{sid}/alert-mutes", json={"remove": many}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.patch(f"/api/servers/{sid}", json={"alert_mutes": many}, headers=auth_headers)
    assert r.status_code == 422
    r = await client.post("/api/checks", json={"name": "c", "type": "http", "target": "https://example.com/"},
                          headers=auth_headers)
    r = await client.patch(f"/api/checks/{r.json()['id']}", json={"alert_mutes": many}, headers=auth_headers)
    assert r.status_code == 422
    huge = "cron:root|" + "z" * (4 * MUTE_KEY_MAX)
    await _put(client, sid, [huge, "disk"])
    r = await client.post(f"/api/servers/{sid}/alert-mutes", json={"remove": [huge, *["b"] * 100]},
                          headers=auth_headers)
    assert r.status_code == 200, r.text
    assert await _mutes(client, sid) == ["disk"]
