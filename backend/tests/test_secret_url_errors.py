"""В адресе вебхука бывает секрет (Discord, Slack - токен прямо в пути), в адресе Bot API - токен
бота. Ответ не 2xx, в том числе редирект (3xx проходил мимо проверки "код >= 400"), дает ошибку
"HTTP <код>" без адреса: она видна в настройках, в результате кнопки "Тест" и в логе."""

import logging

import httpx
import pytest

from app import alerts, net_guard

SECRET = "SECRET-PATH-TOKEN"


def _redirect(request):
    return httpx.Response(302, headers={"location": "https://other.example.test/"}, request=request)


@pytest.fixture
def no_proxy(monkeypatch):
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize("code", [301, 302, 307, 308, 304])
async def test_webhook_redirect_error_has_no_url(monkeypatch, caplog, no_proxy, code):
    async def resolve(host, timeout):
        return ["192.0.2.10"]

    async def send(self, request):
        return httpx.Response(code, headers={"location": "https://other.example.test/"}, request=request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    cfg = {"telegram_token": "", "telegram_chat": "", "webhook": f"https://chat.example.test/hooks/{SECRET}"}
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.WARNING, logger="httpx")  # как в панели (main.py): строку запроса httpx не пишет
    errors = await alerts.send_alert(cfg, "диск заполнен")
    assert errors == [f"Webhook: HTTP {code}"]
    assert SECRET not in caplog.text


async def test_webhook_state_after_redirect_has_no_url(monkeypatch, no_proxy):
    async def resolve(host, timeout):
        return ["192.0.2.10"]

    async def send(self, request):
        return _redirect(request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    link = alerts._Link()
    try:
        err = await link.hook(f"https://chat.example.test/hooks/{SECRET}", "текст", None)
    finally:
        await link.close()
    assert err == "HTTP 302"
    assert link.hook_err == "HTTP 302"


@pytest.mark.parametrize("code", [301, 302, 307])
async def test_telegram_redirect_error_has_no_token(monkeypatch, no_proxy, code):
    token = f"123456:{SECRET}"

    async def resolve(host, timeout):
        return ["192.0.2.10"]

    async def send(self, request):
        return httpx.Response(code, headers={"location": "https://tg.example.test/"}, request=request)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    with pytest.raises(Exception) as exc:
        await alerts.tg_send("http://tg.example.test", token, "-1001234567890", "текст")
    assert str(exc.value) == f"HTTP {code}"
    assert SECRET not in repr(exc.value)
