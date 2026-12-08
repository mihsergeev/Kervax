"""Транспорт вебхука с закреплением адреса (net_guard.MonitorTransport) не хуже подключения по
имени: медленный DNS (до таймаута соединения) не ломает доставку, таймаут соединения на одном
адресе (AAAA без маршрута) переключает на следующий, а отказ по смене адреса посреди пачки
объясняется словами, а не "не отвечает (ConnectError)"."""

import asyncio
import time

import httpx
import pytest

from app import alerts, net_guard

_V6, _V4 = "2001:db8::10", "192.0.2.10"


@pytest.fixture(autouse=True)
def no_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY",
                 "https_proxy", "http_proxy", "all_proxy", "no_proxy"):
        monkeypatch.delenv(name, raising=False)


async def _hook(url: str, times: int = 1) -> list[str]:
    link = alerts._Link()
    try:
        return [await link.hook(url, "диск заполнен", None) for _ in range(times)]
    finally:
        await link.close()


async def test_webhook_dns_gets_the_connect_timeout(monkeypatch):
    waited = []

    async def resolve(host, timeout):
        waited.append(timeout)
        return [_V4]

    async def send(self, request):
        return httpx.Response(200, request=request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await _hook("https://chat.example.test/hooks/x") == [""]
    assert waited == [alerts.TG_TIMEOUT.connect]


async def test_webhook_through_proxy_checks_dns_with_the_connect_timeout(monkeypatch):
    waited = []

    async def resolve(host, timeout):
        waited.append(timeout)
        return [_V4]

    async def send(self, request):
        return httpx.Response(200, request=request)

    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await _hook("https://chat.example.test/hooks/x") == [""]
    assert waited == [alerts.TG_TIMEOUT.connect]


async def test_connect_timeout_moves_to_the_next_address(monkeypatch):
    tried = []

    async def resolve(host, timeout):
        return [_V6, _V4]

    async def send(self, request):
        tried.append((request.url.host, request.extensions["timeout"]["connect"]))
        if request.url.host == _V6:
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(200, request=request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await _hook("https://chat.example.test/hooks/x") == [""]
    assert [host for host, _ in tried] == [_V6, _V4]
    assert all(0 < connect <= alerts.TG_TIMEOUT.connect for _, connect in tried)


async def test_dead_addresses_share_one_time_limit(monkeypatch):
    """Пачка адресов без ответа держит запрос не дольше двух таймаутов соединения."""
    tried = []

    async def resolve(host, timeout):
        return [f"192.0.2.{i}" for i in range(10, 20)]

    async def send(self, request):
        connect = request.extensions["timeout"]["connect"]
        tried.append(connect)
        await asyncio.sleep(connect)
        raise httpx.ConnectTimeout("timed out", request=request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    transport = net_guard.MonitorTransport(verify=True, allow_internal=True, timeout=0.2)
    async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(5, connect=0.2)) as http:
        started = time.monotonic()
        with pytest.raises(httpx.ConnectTimeout):
            await http.get("https://chat.example.test/")
        elapsed = time.monotonic() - started
    assert 2 <= len(tried) <= 3
    assert elapsed < 0.2 * 2 + 0.5


async def test_other_errors_do_not_try_the_next_address(monkeypatch):
    tried = []

    async def resolve(host, timeout):
        return [_V6, _V4]

    async def send(self, request):
        tried.append(request.url.host)
        raise httpx.ReadTimeout("timed out", request=request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await _hook("https://chat.example.test/hooks/x") == ["не отвечает (ReadTimeout)"]
    assert tried == [_V6]


async def test_name_turning_internal_mid_batch_is_explained(monkeypatch):
    answers = {"chat.example.test": ["198.51.100.10"]}
    real_class = net_guard.ip_class

    async def resolve(host, timeout):
        return list(answers[host])

    async def send(self, request):
        answers["chat.example.test"] = [_V4]  # после первого сообщения имя ведет во внутреннюю сеть
        return httpx.Response(200, request=request)

    monkeypatch.setattr(net_guard, "ip_class", lambda ip: net_guard.PUBLIC if ip == "198.51.100.10" else real_class(ip))
    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    assert await _hook("https://chat.example.test/hooks/x", times=3) == [
        "", alerts.HOOK_INTERNAL_TEXT, alerts.HOOK_INTERNAL_TEXT]


async def test_name_without_dns_answer_is_explained(monkeypatch):
    async def resolve(host, timeout):
        return []

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    assert await _hook("https://chat.example.test/hooks/x") == [alerts.HOOK_DNS_TEXT]
