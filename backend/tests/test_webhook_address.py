"""Адрес вебхука и API Telegram: метаданные облака и link-local закрыты при сохранении, а вебхук
и при каждой отправке - на адресе, к которому идет соединение (DNS мог смениться после
сохранения). Внутренний адрес, который задал админ, работает как раньше (app/net_guard.py)."""

import httpx
import pytest

from app import alerts, net_guard
from app.api import alerts as alerts_api

_GOOD = {"telegram_token": "123456:TEST-token", "telegram_chat": "-1001234567890",
         "telegram_api": "", "webhook": ""}


@pytest.mark.parametrize("field, value, detail", [
    ("webhook", "http://169.254.169.254/latest/meta-data", alerts_api.HOOK_CLOSED_TEXT),
    ("webhook", "http://[fd00:ec2::254]/hook", alerts_api.HOOK_CLOSED_TEXT),
    ("webhook", "https://meta.example.test/hook", alerts_api.HOOK_CLOSED_TEXT),
    ("telegram_api", "http://100.100.100.200:8081", alerts_api.API_CLOSED_TEXT),
    ("telegram_api", "http://metadata.google.internal", alerts_api.API_CLOSED_TEXT),
])
async def test_closed_address_is_not_saved(client, auth_headers, monkeypatch, field, value, detail):
    async def resolve(host, timeout):
        return ["169.254.169.254"] if host == "meta.example.test" else []

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    r = await client.put("/api/alerts", json={**_GOOD, field: value}, headers=auth_headers)
    assert r.status_code == 400, r.text
    assert r.json()["detail"] == detail
    assert (await client.get("/api/alerts", headers=auth_headers)).json()[field] != value


@pytest.mark.parametrize("hook", ["http://mattermost:8065/hooks/x", "http://192.0.2.10/hooks/x",
                                  "https://chat.example.test/hooks/x"])
async def test_internal_webhook_is_still_saved(client, auth_headers, monkeypatch, hook):
    async def resolve(host, timeout):
        return ["192.0.2.10"]

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    r = await client.put("/api/alerts", json={**_GOOD, "webhook": hook}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert r.json()["webhook"] == hook


async def test_webhook_send_is_pinned_and_refuses_rebinding_to_metadata(monkeypatch):
    answers = {"chat.example.test": ["192.0.2.10"]}
    sent = []

    async def resolve(host, timeout):
        return list(answers.get(host, []))

    async def send(self, request):
        sent.append((request.url.host, request.headers.get("host"), request.extensions.get("sni_hostname")))
        return httpx.Response(200)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    cfg = {"telegram_token": "", "telegram_chat": "", "webhook": "https://chat.example.test/hooks/x"}

    # внутренний адрес, заданный админом, - законный: соединение идет на проверенный адрес
    assert await alerts.send_alert(cfg, "диск заполнен") == []
    assert sent == [("192.0.2.10", "chat.example.test", "chat.example.test")]

    # имя после сохранения стало указывать на метаданные облака: POST не уходит никуда
    answers["chat.example.test"] = ["169.254.169.254"]
    errors = await alerts.send_alert(cfg, "диск заполнен")
    assert errors == [f"Webhook: {alerts.HOOK_FORBIDDEN_TEXT}"]
    assert len(sent) == 1

    # адрес метаданных прямо в URL (например, из переменной окружения панели) - тоже нет
    errors = await alerts.send_alert({**cfg, "webhook": "http://[fd00:ec2::254]/hook"}, "диск заполнен")
    assert errors == [f"Webhook: {alerts.HOOK_FORBIDDEN_TEXT}"]
    assert len(sent) == 1


async def test_webhook_through_env_proxy_checks_the_name(monkeypatch):
    """Прокси из окружения резолвит адрес сам, закрепить его нельзя: имя проверяется по DNS панели."""
    answers = {"chat.example.test": ["169.254.169.254"]}
    posted = []

    async def resolve(host, timeout):
        return list(answers.get(host, []))

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None):
            posted.append(url)
            return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(alerts.httpx, "AsyncClient", Client)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    cfg = {"telegram_token": "", "telegram_chat": "", "webhook": "https://chat.example.test/hooks/x"}
    assert await alerts.send_alert(cfg, "диск заполнен") == [f"Webhook: {alerts.HOOK_FORBIDDEN_TEXT}"]
    assert posted == []
    answers["chat.example.test"] = ["192.0.2.10"]
    assert await alerts.send_alert(cfg, "диск заполнен") == []
    assert posted == ["https://chat.example.test/hooks/x"]
