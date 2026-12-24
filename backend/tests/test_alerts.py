import json

import pytest

from app import alerts


class _FakeResp:
    def raise_for_status(self):
        pass


class _FakeClient:
    captured: dict = {}

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        _FakeClient.captured = {"url": url, "json": json}
        return _FakeResp()


async def test_send_alert_uses_custom_api(monkeypatch):
    monkeypatch.setattr("app.alerts.httpx.AsyncClient", _FakeClient)
    cfg = {
        "telegram_token": "TOK",
        "telegram_chat": "CHAT",
        "telegram_api": "https://api-tg.example.com/",  # хвостовой слэш срезается
        "webhook": "",
    }
    errors = await alerts.send_alert(cfg, "привет")
    assert errors == []
    assert _FakeClient.captured["url"] == "https://api-tg.example.com/botTOK/sendMessage"
    assert _FakeClient.captured["json"]["chat_id"] == "CHAT"


async def test_send_alert_defaults_to_telegram_org(monkeypatch):
    monkeypatch.setattr("app.alerts.httpx.AsyncClient", _FakeClient)
    cfg = {"telegram_token": "T", "telegram_chat": "C", "telegram_api": "", "webhook": ""}
    await alerts.send_alert(cfg, "x")
    assert _FakeClient.captured["url"] == "https://api.telegram.org/botT/sendMessage"


async def test_alert_coverage_finds_silent_objects(client, auth_headers):
    """Объект вне области всех правил не даст ни одного алерта — и это надо сказать.

    Достаточно один раз ограничить правила группой, чтобы всё заведённое вне её
    молчало. Молчание мониторинга не видно вообще: метрики идут, графики
    рисуются, а когда нода ляжет — не придёт ничего.
    """
    from app.models import Server

    factory = client._transport.app.state.session_factory  # noqa: SLF001
    async with factory() as s:
        s.add(Server(name="в-группе", token_hash="a", enabled=True, group_name="SHOP"))
        s.add(Server(name="без-группы", token_hash="b", enabled=True, group_name=""))
        await s.commit()
    r = await client.post("/api/checks", headers=auth_headers,
                          json={"name": "сайт-без-группы", "type": "http",
                                "target": "https://x.example.ru"})
    assert r.status_code == 201

    # пока правила действуют на всё — немых нет
    cov = await client.get("/api/alerts/coverage", headers=auth_headers)
    assert cov.json()["items"] == []

    # ограничиваем всё группой SHOP
    rules = (await client.get("/api/alerts/server-rules", headers=auth_headers)).json()["rules"]
    for v in rules.values():
        v["scope_type"], v["scope"] = "groups", ["SHOP"]
    await client.put("/api/alerts/server-rules", headers=auth_headers, json={"rules": rules})
    srules = (await client.get("/api/alerts/site-rules", headers=auth_headers)).json()["rules"]
    for v in srules.values():
        v["scope_type"], v["scope"] = "groups", ["SHOP"]
    await client.put("/api/alerts/site-rules", headers=auth_headers, json={"rules": srules})

    items = (await client.get("/api/alerts/coverage", headers=auth_headers)).json()["items"]
    names = {i["name"] for i in items}
    assert "без-группы" in names, "сервер вне области не отмечен"
    assert "сайт-без-группы" in names, "монитор вне области не отмечен"
    assert "в-группе" not in names, "объект В области помечен немым — ложная тревога"
    assert all(i["reason_code"] for i in items), "причина должна быть названа"
    # у объекта без группы дописывать в область по группам нечего — кнопки не будет
    assert not any(i["fixable"] for i in items), "нечинимое помечено чинимым"


async def test_alert_coverage_apply_widens_scope(client, auth_headers):
    """Кнопка «включить алерты» должна дописывать объект в область правил.

    Иначе немой объект чинится в другом месте и вручную: сообразить, что дело в
    области действия, открыть настройки и добавить группу в КАЖДЫЙ тип алертов.
    """
    from app.models import Server

    factory = client._transport.app.state.session_factory  # noqa: SLF001
    async with factory() as s:
        s.add(Server(name="в-группе", token_hash="c", enabled=True, group_name="SHOP"))
        s.add(Server(name="чужая-группа", token_hash="d", enabled=True, group_name="CORP"))
        await s.commit()

    rules = (await client.get("/api/alerts/server-rules", headers=auth_headers)).json()["rules"]
    for v in rules.values():
        v["scope_type"], v["scope"] = "groups", ["SHOP"]
    off = sorted(rules)[0]           # одно правило выключаем — его трогать нельзя
    rules[off]["enabled"] = False
    await client.put("/api/alerts/server-rules", headers=auth_headers, json={"rules": rules})

    items = (await client.get("/api/alerts/coverage", headers=auth_headers)).json()["items"]
    mute = [i for i in items if i["name"] == "чужая-группа"]
    assert mute and mute[0]["fixable"], "объект с группой чинится одной кнопкой"

    r = await client.post("/api/alerts/coverage/apply", headers=auth_headers,
                          json={"items": [{"kind": "server", "id": mute[0]["id"]}]})
    assert r.status_code == 200, r.text
    assert r.json()["rules"] > 0, "ни одно правило не расширено"
    assert not any(i["name"] == "чужая-группа" for i in r.json()["items"]), "объект всё ещё немой"

    after = (await client.get("/api/alerts/server-rules", headers=auth_headers)).json()["rules"]
    assert "CORP" in after[[k for k in after if k != off][0]]["scope"]
    assert after[off]["scope"] == ["SHOP"], "выключенное правило тронули"
    assert after[off]["enabled"] is False, "выключенное правило включили"


def test_merge_storm_same_failure_only():
    """Склеиваются одинаковые сбои с трех и больше серверов; разные числа, группы и двое - нет."""
    from app import collector

    def srv(kind, name, detail, group="", rec=False, sid=1):
        return collector._server_alert_text(kind, name, detail, "https://kx/" + name, recovery=rec,
                                            group=group, ref="" if rec else f"srv:{sid}")

    two = [srv("units", f"web-{c}", "упал x.service, 2 мин назад") for c in "ab"]
    assert alerts.merge_storm(two) == two
    disk = [srv("disk", f"web-{c}", f"занят на 9{n}%") for c, n in zip("abc", (1, 2, 3))]
    assert alerts.merge_storm(disk) == disk
    grp = [srv("units", f"web-{c}", "упал x.service", group=g) for c, g in zip("abc", ("a", "a", "b"))]
    assert len(alerts.merge_storm(grp)) == 3
    recs = [srv("units", f"web-{c}", "упавших юнитов больше нет", rec=True) for c in "abcd"]
    other = srv("cpu", "db-a", "CPU 95%")
    out = alerts.merge_storm([other] + recs)
    assert len(out) == 2 and out[0] == other
    m = out[1]
    assert m.recovery and m.target == "web-a, web-b, web-c, web-d" and len(m.parts) == 4
    # отбой пачкой: одна строка и серверы ссылками
    assert str(m).startswith('✅ <b>4 сервера</b>: упавших юнитов больше нет\n<a href="https://kx/web-a">web-a</a>, ')
    assert "↳" not in m and "—" not in m
    many = [srv("units", f"web-{i}", "упал x.service", sid=i) for i in range(35)]
    m = alerts.merge_storm(many)[0]
    # в чат - что случилось и первые серверы, остальные числом; в полном тексте - список длиннее
    assert str(m).startswith("⚠️⚙️ <b>35 серверов</b>\n<b>Упал x.service</b>\n")
    assert m.endswith("и еще 32") and m.ref.startswith("srv:0,1,2")
    assert alerts.full_text(m).count('<a href="https://kx/web-') == 30


_CTRL_ERR = "Токен, Chat ID и адреса каналов не должны содержать переводы строк и управляющие символы"
_TG_ERR = "Токен бота и Chat ID пишутся без пробелов, с минуса начинается только числовой Chat ID"
_HOOK_ERR = "URL вебхука должен быть полным адресом http:// или https:// без пробелов"
_API_ERR = "Адрес API должен быть полным адресом http:// или https:// без пробелов"


@pytest.mark.parametrize("field,value,detail", [
    ("webhook", "-K/data/heartbeat", _HOOK_ERR),
    ("webhook", "hook.example.test/kervax", _HOOK_ERR),
    ("webhook", "https://", _HOOK_ERR),
    ("webhook", "https://hook.example.test/a b", _HOOK_ERR),
    ("telegram_chat", "-1001234567890\nurl=file:///etc/passwd\noutput=/etc/cron.d/x", _CTRL_ERR),
    ("telegram_token", "123456:TEST-token\x7f", _CTRL_ERR),
    ("telegram_api", "file:///etc/passwd", _API_ERR),
    ("telegram_api", "https://tg.example.test\r\n-K/data/heartbeat", _CTRL_ERR),
    # что сторож молча не пошлет (ops/panel-watchdog.sh), панель не сохраняет
    ("telegram_token", "-K/data/heartbeat", _TG_ERR),
    ("telegram_token", "123456 TEST-token", _TG_ERR),
    ("telegram_chat", "-100 123", _TG_ERR),
    ("telegram_chat", "-K/data/heartbeat", _TG_ERR),
    ("telegram_chat", "-", _TG_ERR),
])
async def test_put_alerts_rejects_unsafe_channel_values(client, auth_headers, field, value, detail):
    """Креды каналов уходят в пульс, а его читает root-скрипт сторожа: перевод строки дописал бы
    туда свои строки, а "-K файл" curl принял бы за ключ. Такое не сохраняется вовсе."""
    good = {"telegram_token": "123456:TEST-token", "telegram_chat": "-1001234567890",
            "telegram_api": "https://tg.example.test", "webhook": "https://hook.example.test/kervax"}
    r = await client.put("/api/alerts", json=good, headers=auth_headers)
    assert r.status_code == 200, r.text
    r = await client.put("/api/alerts", json={**good, field: value}, headers=auth_headers)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == detail
    saved = (await client.get("/api/alerts", headers=auth_headers)).json()
    assert {k: saved[k] for k in good} == good


@pytest.mark.parametrize("chat,api", [("-1001234567890", "http://192.0.2.10:8081/"),
                                      ("@alerts_example", "http://[2001:db8::1]:8081/")])
async def test_put_alerts_accepts_channel_values(client, auth_headers, chat, api):
    """Отрицательный id чата, @канал, свой адрес API с портом (и IPv6) и пустые значения - обычные
    настройки."""
    body = {"telegram_token": "123456:TEST-token", "telegram_chat": chat,
            "telegram_api": api, "webhook": " https://hook.example.test/kervax?k=1 "}
    r = await client.put("/api/alerts", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["telegram_chat"] == chat
    assert got["telegram_api"] == api.rstrip("/")
    assert got["webhook"] == "https://hook.example.test/kervax?k=1"
    empty = dict.fromkeys(body, "")
    r = await client.put("/api/alerts", json=empty, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["webhook"] == "" and r.json()["telegram_chat"] == ""


async def test_put_alerts_changes_only_sent_fields(client, auth_headers):
    """Окно, открытое до чужой правки, шлет одно свое поле: остальное остается, как его сохранили."""
    full = {"telegram_token": "123456:TEST-token", "telegram_chat": "-100200300",
            "webhook": "https://hook.example.test/a", "flood_threshold": 20, "muted": True,
            "tg_buttons": True, "tz": "Asia/Almaty"}
    assert (await client.put("/api/alerts", json=full, headers=auth_headers)).status_code == 200
    r = await client.put("/api/alerts", json={"telegram_chat": "-100200999"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    got = r.json()
    assert {k: got[k] for k in full} == {**full, "telegram_chat": "-100200999"}
    # маска и непереданное значат одно и то же, пустое по-прежнему очищает
    r = await client.put("/api/alerts", headers=auth_headers,
                         json={"telegram_token": "***", "webhook": "", "muted": False})
    got = r.json()
    assert (got["telegram_token"], got["webhook"], got["muted"]) == (full["telegram_token"], "", False)
    assert got["flood_threshold"] == 20 and got["tz"] == "Asia/Almaty"
    # проверка по-прежнему относится к тому, что прислали
    r = await client.put("/api/alerts", json={"webhook": "ftp://hook.example.test"}, headers=auth_headers)
    assert r.status_code == 400
    # тело без единого поля ничего не меняет
    before = (await client.get("/api/alerts", headers=auth_headers)).json()
    assert (await client.put("/api/alerts", json={}, headers=auth_headers)).json() == before


async def test_partial_alerts_do_not_freeze_env_values(client):
    """Канал задан в env: правка порога не должна записать его в БД, где он перестал бы следовать env."""
    from app import settings_store

    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        await settings_store.update_alert_config(s, {"flood_threshold": 3})
        raw = await settings_store.get_raw(s, settings_store.ALERTS_KEY)
    assert json.loads(raw) == {"flood_threshold": 3}


@pytest.mark.parametrize("path", ["server-rules", "site-rules"])
async def test_put_rules_keeps_kinds_not_sent(client, auth_headers, path):
    url = f"/api/alerts/{path}"
    rules = (await client.get(url, headers=auth_headers)).json()["rules"]
    mine, theirs = sorted(rules)[:2]
    other = {**rules[theirs], "enabled": False, "text": "чужой текст", "scope_type": "groups", "scope": ["SHOP"]}
    assert (await client.put(url, json={"rules": {**rules, theirs: other}}, headers=auth_headers)).status_code == 200
    r = await client.put(url, json={"rules": {mine: {**rules[mine], "enabled": False}}}, headers=auth_headers)
    got = r.json()["rules"]
    assert got[theirs] == other
    assert got[mine]["enabled"] is False
    # полный набор по-прежнему задает все виды
    r = await client.put(url, json={"rules": rules}, headers=auth_headers)
    assert r.json()["rules"] == rules
