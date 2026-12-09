"""Ошибки отправки алерта ("Тест", проверка чата) бэкенд пишет по-русски, а AlertsModal склеивал
их без перевода: английская панель показывала "Webhook: адрес закрыт ..." и "не отвечает (...)"
по-русски. Тексты берутся из настоящей отправки (alerts.send_alert) и переводятся тем же
trBackend, что и в панели (frontend/tests/backupText.check.ts)."""

import json
import re
import shutil
import subprocess

import httpx
import pytest

from app import alerts, net_guard
from tests.test_backup_text_front import CLI, FRONT

CYR = re.compile("[а-яё]", re.I)
_CFG = {"telegram_token": "", "telegram_chat": "", "webhook": "https://chat.example.test/hooks/x"}


async def _errors(monkeypatch, answers, send) -> list[str]:
    async def resolve(host, timeout):
        return list(answers)

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return await alerts.send_alert(_CFG, "диск заполнен")


async def _ok(self, request):
    return httpx.Response(200, request=request)


async def _refused(self, request):
    raise httpx.ConnectError("refused", request=request)


async def _slow(self, request):
    raise httpx.ConnectTimeout("timed out", request=request)


async def backend_errors(monkeypatch) -> list[str]:
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    out = [
        *await _errors(monkeypatch, ["169.254.169.254"], _ok),
        *await _errors(monkeypatch, [], _ok),
        *await _errors(monkeypatch, ["192.0.2.10"], _refused),
        *await _errors(monkeypatch, ["192.0.2.10"], _slow),
    ]
    tg = {"telegram_token": "123456:TEST-token", "telegram_chat": "-1001234567890",
          "telegram_api": "https://tg.example.test", "webhook": ""}
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", _slow)
    async with alerts._link():
        await alerts.send_alert(tg, "первое")
        out += await alerts.send_alert(tg, "второе")  # Telegram уже не ответил: остальное не шлем
    # адрес Bot API проверяется так же, как вебхук: метаданные, нет имени в DNS (test_telegram_address.py)
    for answers in (["169.254.169.254"], []):
        async def resolve(host, timeout, answers=answers):
            return list(answers)

        monkeypatch.setattr(net_guard, "_resolve", resolve)
        out += await alerts.send_alert(tg, "третье")
    out.append(f"Telegram: {alerts.TG_INTERNAL_TEXT}")
    # смена имени на внутренний адрес посреди пачки (test_webhook_transport.py) - текст тот же
    out.append(f"Webhook: {alerts.HOOK_INTERNAL_TEXT}")
    return list(dict.fromkeys(out))


async def test_send_errors_are_translated_whole(monkeypatch, tmp_path):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    texts = await backend_errors(monkeypatch)
    for part in ("Webhook: " + alerts.HOOK_FORBIDDEN_TEXT, "Webhook: " + alerts.HOOK_DNS_TEXT,
                 "Webhook: не отвечает (ConnectError)", "Webhook: не отвечает (ConnectTimeout)",
                 "Telegram не отвечает (ConnectTimeout)", "Telegram: " + alerts.TG_FORBIDDEN_TEXT,
                 "Telegram: " + alerts.TG_DNS_TEXT):
        assert any(part in t for t in texts), (part, texts)
    src = tmp_path / "texts.json"
    src.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/backupText.check.ts", "--format", "esm", "--platform", "node", "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    translated = dict(zip(texts, json.loads(run.stdout)))
    left = {ru: en for ru, en in translated.items() if CYR.search(en)}
    assert not left, left
    assert translated["Webhook: не отвечает (ConnectError)"] == "Webhook: not responding (ConnectError)"


def test_alerts_modal_translates_send_errors():
    """Обе точки показа ошибок отправки в AlertsModal идут через перевод."""
    src = (FRONT / "src" / "AlertsModal.tsx").read_text(encoding="utf-8")
    assert "r.errors.join(" not in src
    assert src.count("sendErrors(r.errors)") == 2
