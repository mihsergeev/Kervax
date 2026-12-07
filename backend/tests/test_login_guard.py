"""Защита входа: блокировка адреса на срок, повторная на сутки, белый список, один алерт на
волну подбора и раздел "Защита входа" в окне Пользователи."""

import asyncio
import time

import httpx
import pytest

from app import ratelimit

GOOD = {"username": "admin", "password": "testpass-2026"}
BAD = {"username": "admin", "password": "bad"}


def _from(ip: str) -> dict:
    # адрес клиента дописывает свой прокси (caddy), соединение - от nginx фронтенда
    return {"X-Forwarded-For": f"{ip}, 172.18.0.5"}


async def _alerts(monkeypatch) -> list[str]:
    sent: list[str] = []

    async def fake(session, settings, text):
        sent.append(text)

    monkeypatch.setattr("app.alerts.security_alert", fake)
    return sent


async def test_ban_holds_after_the_window_and_repeat_is_a_day(client: httpx.AsyncClient):
    """Раньше вход открывался, как только старые неудачи выходили из окна (минут через пять).
    Теперь блокировка держится свой срок, а повторная за сутки - сутки."""
    app = client._transport.app  # type: ignore[attr-defined]
    t0 = time.time()
    g = ratelimit.Guard(max_failures=5, ban_minutes=60)
    async with app.state.session_factory() as s:
        bans = [await ratelimit.record_failure(s, "203.0.113.5", g, "admin", now=t0 + i) for i in range(5)]
        assert bans[:4] == [None] * 4 and bans[4] is not None
        assert not bans[4].repeat and bans[4].logins == "admin"
        assert await ratelimit.active_ban(s, "203.0.113.5", now=t0 + 30 * 60)
        assert not await ratelimit.active_ban(s, "198.51.100.4", now=t0 + 30 * 60)
        assert not await ratelimit.active_ban(s, "203.0.113.5", now=t0 + 61 * 60)
        # через 10 минут после конца блокировки снова подбор - теперь на сутки
        t1 = t0 + 70 * 60
        again = [await ratelimit.record_failure(s, "203.0.113.5", g, "root", now=t1 + i) for i in range(5)]
        assert again[4] is not None and again[4].repeat
        assert await ratelimit.active_ban(s, "203.0.113.5", now=t1 + 23 * 3600)
        assert await ratelimit.unban(s, "203.0.113.5")
        assert not await ratelimit.active_ban(s, "203.0.113.5", now=t1 + 60)


async def test_blocked_login_says_when_and_is_not_logged_per_attempt(client: httpx.AsyncClient, auth_headers):
    ip = _from("203.0.113.50")
    for _ in range(ratelimit.MAX_FAILURES):
        assert (await client.post("/api/auth/login", json=BAD, headers=ip)).status_code == 401
    for _ in range(3):
        r = await client.post("/api/auth/login", json=GOOD, headers=ip)
        assert r.status_code == 429
        assert r.json()["detail"] == "locked:60"
    log = (await client.get("/api/audit?limit=100", headers=auth_headers)).json()
    assert [e["action"] for e in log].count("login_lockout") == 1
    assert "login_blocked" not in {e["action"] for e in log}
    g = (await client.get("/api/login-guard", headers=auth_headers)).json()
    assert [(b["key"], b["failures"], b["blocked"], b["logins"]) for b in g["bans"]] == [("203.0.113.50", 5, 3, "admin")]
    assert g["recent"][0]["key"] == "203.0.113.50" and g["recent"][0]["banned_until"]


async def test_parallel_login_does_not_bypass_failure_limit(client, monkeypatch):
    from app.api import auth

    ip = _from("203.0.113.51")
    for _ in range(ratelimit.MAX_FAILURES - 1):
        assert (await client.post("/api/auth/login", json=BAD, headers=ip)).status_code == 401

    started = asyncio.Event()
    release = asyncio.Event()
    original = auth._record_failure

    async def pause_failure(*args):
        started.set()
        await release.wait()
        return await original(*args)

    monkeypatch.setattr(auth, "_record_failure", pause_failure)
    first = asyncio.create_task(client.post("/api/auth/login", json=BAD, headers=ip))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        parallel = await asyncio.wait_for(client.post("/api/auth/login", json=GOOD, headers=ip), timeout=5)
        assert parallel.status_code == 429
    finally:
        release.set()
        assert (await first).status_code == 401
    banned = await client.post("/api/auth/login", json=GOOD, headers=ip)
    assert banned.status_code == 429 and banned.json()["detail"] == "locked:60"


async def test_allowlisted_address_is_never_blocked(client: httpx.AsyncClient, auth_headers, monkeypatch):
    from app import config

    # белый список действует за точно известным прокси (адрес caddy задан явно или снимком)
    monkeypatch.setenv("KERVAX_TRUSTED_PROXIES", "172.18.0.5")
    config.get_settings.cache_clear()
    r = await client.put("/api/login-guard", headers=auth_headers, json={
        "max_failures": 5, "ban_minutes": 60, "allow": [{"net": "203.0.113.0/28", "note": "офис"}]})
    assert r.status_code == 200 and r.json()["allow"] == [{"net": "203.0.113.0/28", "note": "офис"}]
    office = _from("203.0.113.9")
    for _ in range(12):
        assert (await client.post("/api/auth/login", json=BAD, headers=office)).status_code == 401
    assert (await client.post("/api/auth/login", json=GOOD, headers=office)).status_code == 200
    # соседний адрес вне подсети блокируется как обычно
    other = _from("203.0.113.20")
    for _ in range(5):
        await client.post("/api/auth/login", json=BAD, headers=other)
    assert (await client.post("/api/auth/login", json=GOOD, headers=other)).status_code == 429
    g = (await client.get("/api/login-guard", headers=auth_headers)).json()
    rec = {r["key"]: r for r in g["recent"]}
    assert rec["203.0.113.9"]["fails"] == 12 and rec["203.0.113.9"]["allowed"] == "офис"
    assert rec["203.0.113.9"]["banned_until"] is None
    assert [b["key"] for b in g["bans"]] == ["203.0.113.20"]


async def test_one_alert_per_wave_and_none_for_repeat(client: httpx.AsyncClient, monkeypatch):
    sent = await _alerts(monkeypatch)
    for ip in ("203.0.113.61", "203.0.113.62", "203.0.113.63"):
        for _ in range(5):
            await client.post("/api/auth/login", json=BAD, headers=_from(ip))
    # три адреса за минуту - одно сообщение про первый, остальные видны в окне
    assert len(sent) == 1
    # коротко: что происходит, какой адрес и на сколько заблокирован, какие логины пробовали
    assert sent[0].startswith("🚨🔐 Kervax\nПодбирают пароль к панели\n")
    assert "203.0.113.61 заблокирован на час" in sent[0] and "Логины: admin" in sent[0]
    assert "—" not in sent[0] and "неудачных входов" not in sent[0]


async def test_guard_validation_and_unban(client: httpx.AsyncClient, auth_headers):
    bad_net = {"max_failures": 5, "ban_minutes": 60, "allow": [{"net": "example.com"}]}
    assert (await client.put("/api/login-guard", headers=auth_headers, json=bad_net)).status_code == 422
    bad_rule = {"max_failures": 4, "ban_minutes": 60, "allow": []}
    assert (await client.put("/api/login-guard", headers=auth_headers, json=bad_rule)).status_code == 422
    # одиночный адрес без /32, повтор схлопывается
    r = await client.put("/api/login-guard", headers=auth_headers, json={
        "max_failures": 3, "ban_minutes": 15,
        "allow": [{"net": "198.51.100.7/32"}, {"net": "198.51.100.7"}, {"net": "2001:db8::/48"}]})
    d = r.json()
    assert [a["net"] for a in d["allow"]] == ["198.51.100.7", "2001:db8::/48"]
    assert d["max_failures"] == 3 and d["ban_minutes"] == 15
    ip = _from("203.0.113.70")
    for _ in range(3):
        await client.post("/api/auth/login", json=BAD, headers=ip)
    r = await client.post("/api/auth/login", json=GOOD, headers=ip)
    assert r.status_code == 429 and r.json()["detail"] == "locked:15"
    d = (await client.post("/api/login-guard/unban", headers=auth_headers, json={"key": "203.0.113.70"})).json()
    assert d["bans"] == []
    assert (await client.post("/api/auth/login", json=GOOD, headers=ip)).status_code == 200
    log = (await client.get("/api/audit?limit=100", headers=auth_headers)).json()
    acts = {e["action"] for e in log}
    assert {"login_guard", "login_unban"} <= acts


async def test_guard_is_admin_only(client: httpx.AsyncClient, auth_headers):
    await client.post("/api/users", headers=auth_headers, json={"username": "viewer1", "password": "viewer-pass-2026", "role": "viewer"})
    tok = (await client.post("/api/auth/login", json={"username": "viewer1", "password": "viewer-pass-2026"})).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    assert (await client.get("/api/login-guard", headers=h)).status_code == 403
    assert (await client.put("/api/login-guard", headers=h, json={"max_failures": 5, "ban_minutes": 60, "allow": []})).status_code == 403



FRONT, GW = "172.20.0.3", "172.20.0.1"  # nginx фронтенда и шлюз внутренней docker-сети


@pytest.mark.parametrize("mode,chain,key,known", [
    # офис без прокси: клиент из LAN пришел в nginx сам, левее - его выдумка
    ("none", "192.0.2.50, 192.168.1.50", "192.168.1.50", True),
    # прокси хоста (compose.yml): nginx видит шлюз, клиент подставил адрес левее своего
    ("gateway", "192.0.2.50, 198.51.100.7, 172.20.0.1", "198.51.100.7", True),
    # соседний контейнер в сети caddy подставил адрес из белого списка: адрес не точный
    ("private", "192.0.2.50, 172.19.0.9", "192.0.2.50", True),
    # офис при умолчании gateway: частный адрес, сам приславший заголовок, - не клиент
    ("gateway", "192.0.2.50, 192.168.1.50", "192.168.1.50", False),
])
async def test_forged_forwarded_address_is_not_allowlisted(client, auth_headers, monkeypatch, mode, chain, key, known):
    """Подставленный в X-Forwarded-For адрес из белого списка не дает trusted и не обходит
    счетчик; неопределенный адрес (ключ - адрес чужого прокси) не пускается по белому списку,
    даже если вписан туда сам, и блокируется как любой адрес."""
    import ipaddress

    from sqlalchemy import select

    from app import client_ip, config
    from app.models import LoginBan

    monkeypatch.setenv("KERVAX_TRUSTED_PROXIES", mode)
    monkeypatch.setenv("KERVAX_BIND", "127.0.0.1:8080")
    monkeypatch.setattr(client_ip, "_gateways", lambda: frozenset({ipaddress.ip_address(GW)}))
    config.get_settings.cache_clear()
    allow = [{"net": "192.0.2.50", "note": "VPN"}] + ([] if known else [{"net": key, "note": "офис"}])
    r = await client.put("/api/login-guard", headers=auth_headers, json={"max_failures": 5, "ban_minutes": 60, "allow": allow})
    assert r.status_code == 200
    app = client._transport.app  # type: ignore[attr-defined]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(FRONT, 40000)),
                                 base_url="http://test") as front:
        hdr = {"X-Forwarded-For": chain}
        g = (await front.get("/api/login-guard", headers={**auth_headers, **hdr})).json()
        assert (g["my_ip"], g["my_ip_known"], g["my_allowed"]) == (key, known, None)
        assert g["my_ip_exact"] == (known and mode != "private")
        for _ in range(5):
            assert (await front.post("/api/auth/login", json=BAD, headers=hdr)).status_code == 401
        r = await front.post("/api/auth/login", json=GOOD, headers=hdr)
        assert r.status_code == 429 and r.json()["detail"].startswith("locked:")
        # человек с определенным адресом входит как обычно
        assert (await front.post("/api/auth/login", json=GOOD, headers={"X-Forwarded-For": "203.0.113.60"})).status_code == 200
    factory = app.state.session_factory
    async with factory() as s:
        bans = [b.key for b in await s.scalars(select(LoginBan))]
    assert bans == [key]


async def test_ipv6_neighbours_share_one_counter(client: httpx.AsyncClient):
    """С IPv6 /64 атакующий менял адрес каждые max_failures попыток: ключ счетчика - сеть /64."""
    assert ratelimit.source_key("2001:db8:5:6::1") == "2001:db8:5:6::/64"
    assert ratelimit.source_key("::ffff:203.0.113.5") == "203.0.113.5"
    assert ratelimit.source_key("203.0.113.5") == "203.0.113.5"
    for i in range(1, ratelimit.MAX_FAILURES + 1):
        r = await client.post("/api/auth/login", json=BAD, headers=_from(f"2001:db8:5:6::{i:x}"))
        assert r.status_code == 401
    r = await client.post("/api/auth/login", json=GOOD, headers=_from("2001:db8:5:6:ffff::1"))
    assert r.status_code == 429 and r.json()["detail"].startswith("locked:")
    # соседняя /64 - другой клиент
    assert (await client.post("/api/auth/login", json=GOOD, headers=_from("2001:db8:5:7::1"))).status_code == 200


async def test_guessing_one_login_from_many_addresses_is_slowed_not_locked(client: httpx.AsyncClient, auth_headers,
                                                                          monkeypatch):
    """Подбор пароля к одной учетке со многих адресов: после USER_FREE неудач за час попытка под
    этим логином ждет, но не дольше USER_DELAY_MAX, и с адреса из белого списка не ждет."""
    from app import config

    client.cookies.clear()  # вход из auth_headers оставил cookie известного устройства
    assert ratelimit.user_delay(ratelimit.USER_FREE - 1) == 0
    assert ratelimit.user_delay(ratelimit.USER_FREE) == 1
    assert ratelimit.user_delay(10**6) == ratelimit.USER_DELAY_MAX
    # с пяти адресов по 4 неудачи: ни один адрес не заблокирован, а логин уже на пороге
    for n in range(ratelimit.USER_FREE // 4):
        for _ in range(4):
            r = await client.post("/api/auth/login", json=BAD, headers=_from(f"198.51.100.{10 + n}"))
            assert r.status_code == 401
    app = client._transport.app  # type: ignore[attr-defined]
    t0 = time.time()
    async with app.state.session_factory() as s:
        for _ in range(5):
            await ratelimit.record_user_failure(s, "admin", now=t0)
        await s.commit()
        wait = await ratelimit.user_wait(s, "admin", now=t0)
        assert 0 < wait <= 32
        # задержка ограничена: после нее пароль снова проверяется
        assert await ratelimit.user_wait(s, "admin", now=t0 + ratelimit.USER_DELAY_MAX + 1) == 0
        # несуществующий логин - так же (иначе задержка выдавала бы, есть ли учетка)
        for _ in range(ratelimit.USER_FREE + 5):
            await ratelimit.record_user_failure(s, "nobody", now=t0)
        await s.commit()
        assert await ratelimit.user_wait(s, "nobody", now=t0) == wait
    r = await client.post("/api/auth/login", json=GOOD, headers=_from("203.0.113.90"))
    assert r.status_code == 429 and "под этим логином" in r.json()["detail"]
    # грубо, вверх до 30 с: точный момент проверки пароля не отдаем
    assert int(r.headers["Retry-After"]) in (30, 60) and f"{r.headers['Retry-After']} сек" in r.json()["detail"]
    # другой логин не задет
    await client.post("/api/users", headers=auth_headers,
                      json={"username": "viewer2", "password": "viewer-pass-2026", "role": "viewer"})
    r = await client.post("/api/auth/login", json={"username": "viewer2", "password": "viewer-pass-2026"},
                          headers=_from("203.0.113.90"))
    assert r.status_code == 200
    # свой офис из белого списка входит сразу
    monkeypatch.setenv("KERVAX_TRUSTED_PROXIES", "172.18.0.5")
    config.get_settings.cache_clear()
    r = await client.put("/api/login-guard", headers=auth_headers, json={
        "max_failures": 5, "ban_minutes": 60, "allow": [{"net": "203.0.113.0/28", "note": "офис"}]})
    assert r.status_code == 200
    assert (await client.post("/api/auth/login", json=GOOD, headers=_from("203.0.113.9"))).status_code == 200


async def _hold_delay(client: httpx.AsyncClient, extra: int = 6) -> None:
    """Две сети атакующего (IPv4 и две /64 IPv6) набирают USER_FREE неудач под admin так, что ни
    один адрес, кроме первого, не заблокирован, и еще extra неудач - задержка с минуту."""
    tries = [("198.51.100.1", 5), ("198.51.100.2", 4), ("198.51.100.3", 4),
             ("2001:db8:1:2::1", 4), ("2001:db8:1:3::1", 3)]
    assert sum(n for _, n in tries) == ratelimit.USER_FREE
    for ip, n in tries:
        for _ in range(n):
            assert (await client.post("/api/auth/login", json=BAD, headers=_from(ip))).status_code == 401
    async with client._transport.app.state.session_factory() as s:  # type: ignore[attr-defined]
        for _ in range(extra):
            await ratelimit.record_user_failure(s, "admin")
        await s.commit()


async def test_known_device_logs_in_while_attackers_hold_the_delay(client: httpx.AsyncClient, monkeypatch):
    """Задержку по логину атакующий держит бессрочно: каждые пару минут неудача с любого адреса.
    Браузер, где уже входили под этим логином, проходит без задержки; блокировка адреса для него
    остается. Алерт о замедлении - один раз."""
    from sqlalchemy import func, select

    from app.models import AuditLog

    sent = await _alerts(monkeypatch)
    r = await client.post("/api/auth/login", json=GOOD, headers=_from("192.0.2.10"))
    assert r.status_code == 200
    head = r.headers["set-cookie"]
    name, value = head.split(";", 1)[0].split("=", 1)
    assert name.startswith("kx_dev_") and "admin" not in name
    low = head.lower()
    assert "httponly" in low and "samesite=strict" in low and "path=/api/auth" in low and "max-age=7776000" in low
    client.cookies.clear()
    dev = {"Cookie": f"{name}={value}"}

    await _hold_delay(client)
    # без cookie, с поддельной и с чужой подписью - ждать
    for extra in ({}, {"Cookie": f"{name}=9999999999.{'0' * 64}"}, {"Cookie": f"{name}={value}x"}):
        r = await client.post("/api/auth/login", json=GOOD, headers={**_from("2001:db8:1:3::7"), **extra})
        assert r.status_code == 429 and "под этим логином" in r.json()["detail"], extra
    # с cookie устройства - сразу, но не с заблокированного адреса
    r = await client.post("/api/auth/login", json=GOOD, headers={**_from("198.51.100.1"), **dev})
    assert r.status_code == 429 and r.json()["detail"].startswith("locked:")
    r = await client.post("/api/auth/login", json=GOOD, headers={**_from("203.0.113.50"), **dev})
    assert r.status_code == 200
    # неверный пароль с известного устройства считается как обычно
    client.cookies.clear()
    r = await client.post("/api/auth/login", json=BAD, headers={**_from("203.0.113.51"), **dev})
    assert r.status_code == 401
    # cookie устройства привязана к логину: другой учетке не помогает
    other = {"username": "nobody", "password": "x"}
    async with client._transport.app.state.session_factory() as s:  # type: ignore[attr-defined]
        for _ in range(ratelimit.USER_FREE + 6):
            await ratelimit.record_user_failure(s, "nobody")
        await s.commit()
    r = await client.post("/api/auth/login", json=other, headers={**_from("203.0.113.52"), **dev})
    assert r.status_code == 429
    # алерт о замедлении - один раз за окно, хотя неудач уже больше USER_FREE, с подсказкой
    await _settle(lambda: any("к учетке admin" in t for t in sent))
    slow = [t for t in sent if "Подбирают пароль к учетке admin" in t]
    assert len(slow) == 1 and "с адреса из белого списка входа" in slow[0]
    async with client._transport.app.state.session_factory() as s:  # type: ignore[attr-defined]
        assert await s.scalar(select(func.count()).select_from(AuditLog)
                              .where(AuditLog.action == "login_slowdown")) == 1


async def _delay(client: httpx.AsyncClient, name: str, *, at: float | None = None, n: int = 0) -> None:
    async with client._transport.app.state.session_factory() as s:  # type: ignore[attr-defined]
        for _ in range(n or ratelimit.USER_FREE + 6):
            await ratelimit.record_user_failure(s, name, now=at)
        await s.commit()


async def _device(client: httpx.AsyncClient, body: dict, ip: str) -> tuple[dict, str]:
    """Вход: cookie известного устройства (заголовком) и токен."""
    client.cookies.clear()
    r = await client.post("/api/auth/login", json=body, headers=_from(ip))
    assert r.status_code == 200, r.text
    client.cookies.clear()
    return {"Cookie": r.headers["set-cookie"].split(";", 1)[0]}, r.json()["access_token"]


async def test_device_cookie_is_revoked_by_password_change_logout_and_failures(client: httpx.AsyncClient,
                                                                              auth_headers):
    """Cookie устройства подписана вместе с token_version: смена пароля и выход (он отзывает все
    токены учетки) ее отзывают. И после DEVICE_FAILS неудач с ней за час обхода задержки нет."""
    pw1, pw2 = "ops-" + "a" * 12, "ops-" + "b" * 12
    r = await client.post("/api/users", headers=auth_headers, json={"username": "ops", "password": pw1, "role": "viewer"})
    assert r.status_code == 201, r.text
    login1, login2 = {"username": "ops", "password": pw1}, {"username": "ops", "password": pw2}

    async def code(body: dict, dev: dict, ip: str) -> int:
        return (await client.post("/api/auth/login", json=body, headers={**_from(ip), **dev})).status_code

    dev, token = await _device(client, login1, "192.0.2.10")
    await _delay(client, "ops")
    assert await code(login1, {}, "203.0.113.20") == 429
    assert await code(login1, dev, "203.0.113.21") == 200
    # смена пароля
    r = await client.post("/api/auth/password", headers={"Authorization": f"Bearer {token}"},
                          json={"current_password": pw1, "new_password": pw2})
    assert r.status_code == 200, r.text
    assert await code(login2, dev, "203.0.113.22") == 429
    # выход
    async with client._transport.app.state.session_factory() as s:  # type: ignore[attr-defined]
        await ratelimit.clear(s, ratelimit.user_claim("ops"))
    dev, token = await _device(client, login2, "192.0.2.11")
    await _delay(client, "ops")
    assert await code(login2, dev, "203.0.113.23") == 200
    assert (await client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})).status_code == 204
    assert await code(login2, dev, "203.0.113.24") == 429
    # неудачи с cookie: каждая с нового адреса, адрес не блокируется, а cookie перестает помогать
    async with client._transport.app.state.session_factory() as s:  # type: ignore[attr-defined]
        await ratelimit.clear(s, ratelimit.user_claim("ops"))
    dev, _ = await _device(client, login2, "192.0.2.12")
    await _delay(client, "ops")
    for i in range(ratelimit.DEVICE_FAILS):
        assert await code({"username": "ops", "password": "bad"}, dev, f"203.0.113.{30 + i}") == 401
    assert await code(login2, dev, "203.0.113.40") == 429


async def _settle(done) -> None:
    """Дождаться фоновых алертов: drain, а без него (старый код) - условия, но не дольше 2 с."""
    from app.api import auth as auth_api

    if hasattr(auth_api, "drain"):
        await auth_api.drain()
    for _ in range(100):
        if done():
            return
        await asyncio.sleep(0.02)


async def test_slowdown_alert_does_not_hold_the_response(client: httpx.AsyncClient, monkeypatch):
    """Алерт о замедлении уходит фоном: ответ на неудачный вход не ждет Telegram и вебхуков,
    поэтому время ответа не выдает, существует ли учетка."""
    gate, sent = asyncio.Event(), []

    async def slow(session, settings, text):
        await gate.wait()
        sent.append(text)

    monkeypatch.setattr("app.alerts.security_alert", slow)
    # неудачи 10 минут назад: задержка уже прошла, эта неудача - USER_FREE-я
    await _delay(client, "admin", at=time.time() - 600, n=ratelimit.USER_FREE - 1)
    r = await asyncio.wait_for(client.post("/api/auth/login", json=BAD, headers=_from("203.0.113.70")), 10)
    assert r.status_code == 401 and sent == []
    gate.set()
    await _settle(lambda: bool(sent))
    assert len(sent) == 1 and "Подбирают пароль к учетке admin" in sent[0]


async def test_slowdown_alert_when_failures_skip_the_threshold(client: httpx.AsyncClient, monkeypatch):
    """Порог - "USER_FREE и больше": неудачи могли перескочить ровно USER_FREE (параллельные
    попытки, неудачи под тем же логином со смены пароля); повтор отсекает журнал."""
    sent = await _alerts(monkeypatch)
    await _delay(client, "admin", at=time.time() - 600, n=ratelimit.USER_FREE + 4)
    assert (await client.post("/api/auth/login", json=BAD, headers=_from("203.0.113.71"))).status_code == 401
    await _settle(lambda: bool(sent))
    assert len(sent) == 1 and "Подбирают пароль к учетке admin" in sent[0]


async def test_logged_in_user_is_not_slowed_by_login_delay(client: httpx.AsyncClient, auth_headers):
    """Смена пароля уже вошедшим пользователем: задержка по логину его не касается."""
    client.cookies.clear()
    await _hold_delay(client)
    r = await client.post("/api/auth/login", json=GOOD, headers=_from("203.0.113.60"))
    assert r.status_code == 429
    r = await client.post("/api/auth/password", headers={**auth_headers, **_from("203.0.113.60")},
                          json={"current_password": "not-the-password", "new_password": "x" * 12})
    assert r.status_code != 429 and "Неверный текущий пароль" in r.json()["detail"]


async def test_lockout_alert_names_only_existing_logins(client: httpx.AsyncClient, monkeypatch):
    """Логины в алерте пишет атакующий: в Telegram - только существующие, остальные "?" и сколько."""
    sent = await _alerts(monkeypatch)
    ip = _from("203.0.113.80")
    for name in ("<b>boss</b>", "root", "root", "admin", "admin"):
        await client.post("/api/auth/login", json={"username": name, "password": "bad"}, headers=ip)
    assert len(sent) == 1
    assert "Логины: admin, ? x2" in sent[0]
    assert "boss" not in sent[0] and "root" not in sent[0]


async def test_alert_does_not_build_existing_logins_from_attacker_input(client: httpx.AsyncClient, monkeypatch):
    """Логин с запятой не дает имени из своих частей, а обрезанный длинный - имени существующей
    учетки: в алерт попадают только точные совпадения."""
    from app.security import hash_password
    from app.models import User

    sent = await _alerts(monkeypatch)
    long_user = "u" * 64
    async with client._transport.app.state.session_factory() as s:  # type: ignore[attr-defined]
        s.add(User(username=long_user, password_hash=hash_password("long-pass-2026"), role="viewer"))
        await s.commit()
    ip = _from("203.0.113.81")
    for name in ("x,admin", "x,admin", long_user + "zz", long_user + "zz", "admin,x"):
        await client.post("/api/auth/login", json={"username": name, "password": "bad"}, headers=ip)
    assert len(sent) == 1
    assert "Логины: ? x3" in sent[0]
    assert "admin" not in sent[0].split("Логины:")[1] and long_user not in sent[0]
