"""Сеть связи алертов (alerts._Link) с закреплением адреса: задержки при мертвом адресе, DNS через
прокси, keepalive и TLS - на настоящих сокетах, где это возможно.

Закрепленный транспорт перебирает адреса по очереди, а обычный httpx пробовал их параллельно (happy
eyeballs): мертвый IPv6 при AAAA у api.telegram.org стоил каждому сообщению и каждому вызову бота
весь connect. Теперь на адрес, кроме последнего, - TG_ADDRESS_CONNECT, семейства через одно, а
адрес, с которым вышло, идет первым."""

import asyncio
import time

import httpx
import pytest

from app import alerts, net_guard, tg_bot

TOKEN = "123456:TEST-token"
_V6A, _V6B, _V4 = "2001:db8::10", "2001:db8::11", "192.0.2.10"


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                 "https_proxy", "http_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


def _cfg(api="http://tg.example.test:8081", webhook=""):
    return {"telegram_token": TOKEN, "telegram_chat": "-1001234567890", "telegram_api": api, "webhook": webhook}


def _ok(request):
    return httpx.Response(200, json={"ok": True, "result": {"message_id": 7}}, request=request)


async def test_dead_ipv6_costs_one_short_attempt(monkeypatch):
    monkeypatch.setattr(alerts, "TG_ADDRESS_CONNECT", 0.3)
    tried = []

    async def resolve(host, timeout):
        return [_V6A, _V6B, _V4]

    async def send(self, request):
        connect = request.extensions["timeout"]["connect"]
        tried.append((request.url.host, connect))
        if ":" in request.url.host:  # IPv6 до хоста не доходит: молчит до таймаута
            await asyncio.sleep(connect)
            raise httpx.ConnectTimeout("timed out", request=request)
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    started = time.monotonic()
    async with alerts._link():
        for text in ("первое", "второе", "третье"):
            assert await alerts.send_alert(_cfg(), text) == []
    # бот: своя связь на каждый вызов, long polling с timeout=40
    assert (await tg_bot._call(_cfg(), "getUpdates", {"offset": 1, "timeout": 25}, timeout=40))["ok"]
    assert (await tg_bot._call(_cfg(), "getMe", {}))["ok"]
    elapsed = time.monotonic() - started
    # мертвый IPv6 - одна короткая попытка, вторым идет IPv4, а не соседний IPv6; дальше IPv4 первым
    assert tried[0] == (_V6A, 0.3)
    assert [host for host, _ in tried] == [_V6A, _V4, _V4, _V4, _V4, _V4]
    assert all(connect <= alerts.TG_TIMEOUT.connect for _, connect in tried)
    assert elapsed < 0.3 + 1.0


async def test_single_address_keeps_the_whole_connect(monkeypatch):
    """Единственный (или последний) адрес не урезается: медленный, но живой сервер доступен."""
    tried = []

    async def resolve(host, timeout):
        return [_V4]

    async def send(self, request):
        tried.append(request.extensions["timeout"]["connect"])
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await alerts.send_alert(_cfg(), "диск заполнен") == []
    assert (await tg_bot._call(_cfg(), "getMe", {}, timeout=15))["ok"]
    assert tried == [alerts.TG_TIMEOUT.connect] * 2


async def test_monitor_transport_order_and_connect_are_unchanged(monkeypatch):
    """Мониторы (без address_connect) идут по адресам в порядке DNS с полным connect, как раньше."""
    tried = []

    async def resolve(host, timeout):
        return [_V6A, _V6B, _V4]

    async def send(self, request):
        tried.append((request.url.host, request.extensions["timeout"]["connect"]))
        if ":" in request.url.host:
            raise httpx.ConnectError("refused", request=request)
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    for _ in range(2):
        transport = net_guard.MonitorTransport(True, True, 2)
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(5, connect=2)) as http:
            assert (await http.get("https://chat.example.test/")).status_code == 200
    assert tried == [(_V6A, 2), (_V6B, 2), (_V4, 2)] * 2


async def test_name_through_proxy_is_checked_once_per_batch(monkeypatch):
    """Через прокси имя проверяет DNS панели один раз на пачку, а не на каждое сообщение."""
    asked = []

    async def resolve(host, timeout):
        asked.append(host)
        return ["192.0.2.10"]

    async def send(self, request):
        return _ok(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example.test:3128")
    cfg = _cfg("https://tg.example.test", "https://chat.example.test/hooks/x")
    async with alerts._link():
        for text in ("первое", "второе", "третье"):
            assert await alerts.send_alert(cfg, text) == []
    assert sorted(asked) == ["chat.example.test", "tg.example.test"]
    assert await alerts.send_alert(cfg, "следующая пачка") == []
    assert len(asked) == 4
