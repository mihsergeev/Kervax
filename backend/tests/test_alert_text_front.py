"""Тексты алертов, которые английская панель показывала по-русски. Бэкенд пишет алерты и ошибки
отправки только по-русски, английская панель переводит поля ответа по фразам (frontend/src/
backendText.ts, trBackend): строка, где после перевода осталась кириллица, остается русской.

- отказы Telegram с подсказкой, что делать (alerts._TG_HINTS): "Тест", проверка чата и сбой чата
  по группам в настройках алертов;
- алерт 5xx: полный текст в истории алертов и его отбой, строка "что шумело" (alert_what) и
  хвост "Что сломано".

Тексты берутся из настоящего кода бэкенда: новая подсказка или новый вид отказа upstream без
перевода роняют тест. Перевод - тем же trBackend через frontend/tests/backupText.check.ts."""

import html
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone

import httpx
import pytest

from app import alert_what, alerts, collector, net_guard, open_ports, settings_store, web_upstream
from app.models import Server
from tests.test_backup_text_front import CLI, FRONT

CYR = re.compile("[а-яё]", re.I)
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
TG = {"telegram_token": "123456:TEST-token", "telegram_chat": "-1001234567890",
      "telegram_api": "https://tg.example.test", "webhook": ""}
# описание отказа Telegram для каждой подсказки: так его пишет Bot API
_TG_ANSWERS = {
    "chat not found": (400, "Bad Request: chat not found"),
    "bot was blocked by the user": (403, "Forbidden: bot was blocked by the user"),
    "bot can't initiate conversation": (403, "Forbidden: bot can't initiate conversation with a user"),
    "bot was kicked": (403, "Forbidden: bot was kicked from the supergroup chat"),
    "bot is not a member": (403, "Forbidden: bot is not a member of the channel chat"),
    "need administrator rights": (400, "Bad Request: need administrator rights in the channel chat"),
    "not enough rights": (400, "Bad Request: not enough rights to send text messages to the chat"),
    "upgraded to a supergroup": (400, "Bad Request: group chat was upgraded to a supergroup chat"),
    "unauthorized": (401, "Unauthorized"),
    "not found": (404, "Not Found"),
}


def _run_check(check: str, texts: list[str], tmp_path) -> list:
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    src = tmp_path / "texts.json"
    src.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "check.mjs"
    subprocess.run([node, str(CLI), f"tests/{check}", "--format", "esm", "--platform", "node",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return json.loads(run.stdout)


def _translate(texts: list[str], tmp_path) -> dict[str, str]:
    return dict(zip(texts, _run_check("backupText.check.ts", texts, tmp_path)))


def _left(translated: dict[str, str]) -> dict[str, str]:
    return {ru: en for ru, en in translated.items() if CYR.search(en)}


async def _tg_errors(monkeypatch, code: int, body) -> list[str]:
    """Ошибка "Теста" (send_alert) и то, что запоминается как сбой чата по группам (str отказа)."""
    async def send(self, request):
        if isinstance(body, dict):
            return httpx.Response(code, json=body, request=request)
        return httpx.Response(code, text=body, request=request)

    async def resolve(host, timeout):
        return ["192.0.2.10"]  # адрес API закрепляется по DNS панели на каждом запросе

    monkeypatch.setattr(net_guard, "_resolve", resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    out = list(await alerts.send_alert(TG, "диск заполнен"))
    try:
        await alerts.tg_send(TG["telegram_api"], TG["telegram_token"], "@ops_example", "диск заполнен")
    except Exception as exc:  # noqa: BLE001
        out.append(str(exc))
    return out


async def tg_texts(monkeypatch) -> list[str]:
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    assert {part for part, _ in alerts._TG_HINTS} == set(_TG_ANSWERS), "новой подсказке нужен ответ Telegram"
    out = []
    for part, (code, why) in _TG_ANSWERS.items():
        body = {"ok": False, "error_code": code, "description": why}
        if part == "upgraded to a supergroup":
            body["parameters"] = {"migrate_to_chat_id": -1009876543210}
        out += await _tg_errors(monkeypatch, code, body)
    # без описания: отказ и сбой Telegram, ответ не JSON
    out += await _tg_errors(monkeypatch, 400, "<html>bad gateway</html>")
    out += await _tg_errors(monkeypatch, 502, "<html>bad gateway</html>")
    return list(dict.fromkeys(out))


async def test_telegram_hints_are_translated_whole(monkeypatch, tmp_path):
    texts = await tg_texts(monkeypatch)
    for _, hint in alerts._TG_HINTS:
        head = hint.split("{")[0]
        assert any(head in t for t in texts), (hint, texts)
    assert "Telegram: HTTP 400: без описания" in texts and "HTTP 502: без описания" in texts
    translated = _translate(texts, tmp_path)
    assert not _left(translated), _left(translated)
    assert translated["Telegram: бот не состоит в чате -1001234567890: добавьте его в группу, а в личке откройте "
                      "бота и нажмите Start (HTTP 400: Bad Request: chat not found)"] == (
        "Telegram: the bot is not in chat -1001234567890: add it to the group, or open the bot in a private chat "
        "and press Start (HTTP 400: Bad Request: chat not found)")
    assert translated["группа @ops_example стала супергруппой, у нее новый id -1009876543210: впишите его в чаты "
                      "(HTTP 400: Bad Request: group chat was upgraded to a supergroup chat)"].startswith(
        "group @ops_example became a supergroup with a new id -1009876543210: put it into the chats (")


async def test_alert_settings_show_backend_errors_by_panel_language(monkeypatch, tmp_path):
    """Ошибки "Теста" и сбой чата по группам (routes_state.err) настройки алертов показывают через
    backendFor: английской панели - перевод целиком, русской - как пришло, непереводимое - как пришло."""
    texts = await tg_texts(monkeypatch) + ["синтетический отказ без перевода"]
    shown = dict(zip(texts, _run_check("alertText.check.ts", texts, tmp_path)))
    for ru, both in shown.items():
        assert both["ru"] == ru
    assert shown["синтетический отказ без перевода"]["en"] == "синтетический отказ без перевода"
    left = {ru: both["en"] for ru, both in shown.items() if CYR.search(both["en"]) and "синтетический" not in ru}
    assert not left, left
    assert shown["HTTP 502: без описания"]["en"] == "HTTP 502: no description"
    # обе точки показа в AlertsModal идут через backendFor: и "Тест" с проверкой чата, и сбой чата
    src = (FRONT / "src" / "AlertsModal.tsx").read_text(encoding="utf-8")
    assert "err: backendFor(lang, state[c.chat].err)," in src
    assert "errors.map((e) => backendFor(lang, e))" in src
    assert "err: state[c.chat].err," not in src


def test_stuck_certificate_port_is_translated(tmp_path):
    """Временный порт cert-manager, который держится дольше часа: полный текст, главная и пояснение для чата."""
    rows = [{"ip": "203.0.113.5", "port": 31234, "acme": True, "name": "",
             "what": "сервис Kubernetes shop/cm-acme-http-solver-abcde (NodePort)"}]
    why = open_ports.tg_short_new(rows)[1][1]
    got = _translate([open_ports.acme_text(rows), why], tmp_path)
    assert got[open_ports.acme_text(rows)] == (
        "new port open to the internet: port 31234 (Kubernetes service shop/cm-acme-http-solver-abcde (NodePort)) on "
        "203.0.113.5. cert-manager checks the domain this way, usually for a few minutes, but it has been over an hour: "
        "the certificate issue seems stuck")
    assert got[why] == "Open for over an hour: the cert-manager certificate issue seems stuck"


# --- алерт 5xx ---

ROUTES = {"shop-prod/web": {"h": ["shop.example.test", "www.shop.example.test"], "n": 3}}


def _ups(*items) -> dict:
    acc: dict = {}
    web_upstream.add(acc, list(items))
    return acc


def _wheres() -> list[dict]:
    pod = "shop-prod/web-7d9f8b6c5d-x2kqz"
    base = {"codes": {"502": 30, "504": 11}, "paths": {"/api/v1/form": 38, "/": 3}, "hosts": {}}
    out = [
        # три лога, домены пода из маршрутов, домены общего лога
        {**base, "logs": [[pod, 41], ["nginx (form.shop.example.test, mobile.shop.example.test +2)", 5], ["web", 1]],
         "hosts": {"form.shop.example.test": 5}, "ups": {}},
        # пустое "где": коды и пути не пришли
        {"logs": [], "codes": {}, "paths": {}, "hosts": {}, "ups": {}},
        # нет живых подов (helper 0.28): главная причина
        {**base, "logs": [["ingress-nginx/ingress-nginx-controller", 41]], "codes": {"503": 41},
         "ups": _ups({"u": "shop-prod-web-80", "k": "noep", "n": 41, "s": "shop-prod/web", "i": "web",
                      "h": "shop.example.test"})},
    ]
    # каждый вид отказа upstream: главной причиной ("Почему") и в меньшинстве ("В журнале nginx")
    for k in web_upstream.KINDS:
        if k == "noep":
            continue
        up = {"u": "192.0.2.10:8000", "k": k, "c": "app-backend-1"}
        out.append({**base, "logs": [["app-frontend", 41]], "ups": _ups({**up, "n": 41})})
        out.append({**base, "logs": [["app-frontend", 41]], "ups": _ups({**up, "n": 2})})
    return out


def _history(where: dict) -> str:
    """Текст срабатывания в истории алертов: полный текст без разметки, как его пишет alerts.py."""
    s = Server(name="k8s-a", group_name="")
    detail = collector._fmt_rule(settings_store.SERVER_ALERT_KINDS["web_5xx"][1], s,
                                 {"value": "5.10", "errs": 41, "total": 800,
                                  "where": collector.web_where_text(where, ROUTES)})
    msg = collector._server_alert_text("web_5xx", s.name, detail, "https://panel.example.test/s/1")
    return html.unescape(alerts._TAG.sub("", msg.full))


def _problem_texts(monkeypatch) -> list[str]:
    """Хвост "Что сломано": "ошибки 5xx: ... - в последнем замере: <почему>"."""
    from tests.test_autoban import _srv

    monkeypatch.setattr(collector, "web_5xx_now", lambda s, web_err, now: (True, 41.0, 800.0, 5.0))
    out = []
    main_cause = web_upstream.main_cause
    for where in _wheres():
        cause = main_cause(where)
        monkeypatch.setattr(web_upstream, "main_cause", lambda w, c=cause: c)
        s = _srv(None)
        s.last_seen = datetime.now(timezone.utc)
        out += [p["text"] for p in collector._server_problems(s, s.last_seen, None, (800.0, 41.0, 15, {}, 0.0))
                if p["kind"] == "web_5xx"]
    return out


def five_xx_texts(monkeypatch) -> list[str]:
    out = []
    for where in _wheres():
        text = _history(where)
        out.append(text)
        # строка "что шумело" длиннее предела обрезана на полуслове ("..."): такую фразу не перевести
        out += [x for item in alert_what.items("web_5xx", text) for x in item if not x.endswith("...")]
    url = "https://panel.example.test/s/1"
    out.append(str(collector._server_alert_text("web_5xx", "k8s-a", collector._recovery_detail("web_5xx", {}, {}),
                                                url, recovery=True)))
    out += _problem_texts(monkeypatch)
    return [html.unescape(alerts._TAG.sub("", t)) for t in dict.fromkeys(x for x in out if x)]


async def test_5xx_alert_texts_are_translated_whole(monkeypatch, tmp_path):
    texts = five_xx_texts(monkeypatch)
    for part in ("Больше всего: shop-prod/web-7d9f8b6c5d-x2kqz (shop.example.test, www.shop.example.test +1) - 41",
                 "и ещё 1 лог(а)", "По доменам:", "Коды:", "Почему: нет живых подов", "В журнале nginx:",
                 "Чаще всего падает:", "ошибок 5xx нет уже час", "ошибки 5xx на ", ", чаще /api/v1/form",
                 "nginx отвечает 503", " - в последнем замере: "):
        assert any(part in t for t in texts), (part, texts)
    translated = _translate(texts, tmp_path)
    assert not _left(translated), _left(translated)
    full = next(t for t in texts if "shop-prod/web-7d9f8b6c5d-x2kqz (" in t)
    assert translated[full].startswith(
        "🔴🌐 k8s-a — 5.10% of requests in 15 minutes ended with a 5xx error (41 of 800). Most errors: "
        "shop-prod/web-7d9f8b6c5d-x2kqz (shop.example.test, www.shop.example.test +1) - 41, "
        "nginx (form.shop.example.test, mobile.shop.example.test +2) - 5 and 1 more log(s). "
        "By domain: form.shop.example.test - 5. Codes: 502 - 30, 504 - 11. Fails most often: /api/v1/form - 38"), \
        translated[full]
