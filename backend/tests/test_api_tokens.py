"""API-токены учеток (app/api_token.py, api/api_tokens.py): выпуск и отзыв админом, доступ по токену
с правами учетки, scope read, закрытые для токена маршруты, секреты в ответах, отметка
использования, журнал и схема API. Учетки, имена и адреса синтетические."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select, update

from app import api_token, client_ip, deps
from app.deps import VIEWER_READ_ONLY
from app.models import ApiToken, AuditLog, Check
from app.security import hash_agent_token

PW = "token-pass-2026"
ADMIN_PW = "testpass-2026"  # tests/conftest.py
UNAUTHORIZED = "Недействительный или отсутствующий токен"


@pytest.fixture(autouse=True)
def _fresh_denials():
    # частота записей об отказах - в памяти процесса, а id токенов в новой базе теста те же
    api_token._denied_at.clear()
    yield
    api_token._denied_at.clear()


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _factory(client):
    return client._transport.app.state.session_factory  # type: ignore[attr-defined]


def _app(client):
    return client._transport.app  # type: ignore[attr-defined]


async def _user(client, auth_headers, name: str, role: str = "editor", **extra) -> int:
    r = await client.post("/api/users", json={"username": name, "password": PW, "role": role},
                          headers=auth_headers)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    if extra:
        r = await client.patch(f"/api/users/{uid}", json=extra, headers=auth_headers)
        assert r.status_code == 200, r.text
    return uid


async def _login(client, name: str, password: str = PW) -> dict:
    r = await client.post("/api/auth/login", json={"username": name, "password": password})
    assert r.status_code == 200, r.text
    return _bearer(r.json()["access_token"])


async def _issue(client, auth_headers, scope: str = "read", name: str = "ai-bot", **who) -> dict:
    body = {"name": name, "scope": scope, "password": ADMIN_PW, **(who or {"username": "admin"})}
    r = await client.post("/api/api-tokens", json=body, headers=auth_headers)
    assert r.status_code == 201, r.text
    return r.json()


async def _row(client, token_id: int) -> ApiToken:
    async with _factory(client)() as s:
        return await s.get(ApiToken, token_id)


async def _audit(client, action: str) -> list[AuditLog]:
    async with _factory(client)() as s:
        return list(await s.scalars(select(AuditLog).where(AuditLog.action == action).order_by(AuditLog.id)))


# ---------------------------------------------------------------- выпуск, список, отзыв


async def test_issue_shows_the_token_once_and_stores_only_its_hash(client, auth_headers):
    out = await _issue(client, auth_headers)
    raw = out["token"]
    assert raw.startswith("kvx_") and len(raw) > 40
    assert out["prefix"] == raw[:10] and out["username"] == "admin" and out["scope"] == "read"
    assert out["status"] == "active" and out["created_by"] == "admin"
    # по умолчанию 90 дней
    exp = datetime.fromisoformat(out["expires_at"])
    assert timedelta(days=89) < exp - datetime.now(timezone.utc) <= timedelta(days=90)

    row = await _row(client, out["id"])
    assert row.token_hash == hash_agent_token(raw)
    stored = [str(getattr(row, c.name)) for c in ApiToken.__table__.columns]
    assert not any(raw in v or raw[4:] in v for v in stored)
    async with _factory(client)() as s:
        logged = [f"{a.target} {a.detail}" for a in await s.scalars(select(AuditLog))]
    assert not any(raw[4:] in x or ADMIN_PW in x for x in logged)
    # в журнале выпуска: кто, кому, имя#номер, права и срок
    rec = (await _audit(client, "api_token_create"))[0]
    assert rec.username == "admin" and rec.target == "admin"
    assert f"ai-bot#{out['id']}" in rec.detail and "для admin" in rec.detail and "чтение" in rec.detail
    assert exp.date().isoformat() in rec.detail

    listed = (await client.get("/api/api-tokens", headers=auth_headers)).json()
    assert [x["id"] for x in listed] == [out["id"]]
    assert "token" not in listed[0] and listed[0]["prefix"] == out["prefix"]


async def test_issue_input_checks_and_lifetime_up_to_a_year(client, auth_headers):
    uid = await _user(client, auth_headers, "ci-runner")
    out = await _issue(client, auth_headers, scope="write", user_id=uid, expires_days=365)
    assert out["username"] == "ci-runner" and out["scope"] == "write"
    exp = datetime.fromisoformat(out["expires_at"])
    assert timedelta(days=364) < exp - datetime.now(timezone.utc) <= timedelta(days=365)
    base = {"name": "x", "scope": "read", "password": ADMIN_PW}
    bad = [
        {**base},  # нет учетки
        {**base, "user_id": uid, "username": "ci-runner"},  # обе сразу
        {**base, "scope": "admin", "username": "admin"},
        {**base, "username": "admin", "expires_days": None},  # бессрочных нет
        {**base, "username": "admin", "expires_days": 366},
        {**base, "username": "admin", "expires_days": 3650},
        {**base, "username": "admin", "expires_days": 0},
        {**base, "name": "  ", "username": "admin"},
        {**base, "name": "x" * 65, "username": "admin"},
    ]
    for body in bad:
        r = await client.post("/api/api-tokens", json=body, headers=auth_headers)
        assert r.status_code == 422, (body, r.text)
    r = await client.post("/api/api-tokens", json={**base, "username": "nobody"}, headers=auth_headers)
    assert r.status_code == 404


async def test_issue_needs_the_current_password(client, auth_headers):
    for password in ("", "not-the-password"):
        r = await client.post("/api/api-tokens", json={"name": "x", "username": "admin", "password": password},
                              headers=auth_headers)
        assert r.status_code == 403 and r.json()["detail"] == "Неверный пароль или код 2FA", r.text
    fails = await _audit(client, "api_token_create_fail")
    assert len(fails) == 2 and fails[0].username == "admin"
    assert (await client.get("/api/api-tokens", headers=auth_headers)).json() == []
    assert not await _audit(client, "api_token_create")


async def test_issue_with_2fa_needs_a_fresh_code(client, auth_headers, monkeypatch):
    from types import SimpleNamespace

    from app import totp

    step = 1000
    monkeypatch.setattr(totp, "time", SimpleNamespace(time=lambda: step * 30 + 1))
    secret = (await client.post("/api/auth/2fa/setup", headers=auth_headers)).json()["secret"]
    r = await client.post("/api/auth/2fa/enable", headers=auth_headers,
                          json={"otp": totp._hotp(secret, step), "current_password": ADMIN_PW})
    assert r.status_code == 200, r.text
    h = _bearer(r.json()["access_token"])
    body = {"name": "x", "username": "admin", "password": ADMIN_PW}
    r = await client.post("/api/api-tokens", json=body, headers=h)
    assert r.status_code == 403 and r.json()["detail"] == "Введите код 2FA"
    # уже использованный код (им включали 2FA) не подходит
    r = await client.post("/api/api-tokens", json={**body, "otp": totp._hotp(secret, step)}, headers=h)
    assert r.status_code == 403 and r.json()["detail"] == "Неверный пароль или код 2FA"
    assert len(await _audit(client, "api_token_create_fail")) == 1
    r = await client.post("/api/api-tokens", json={**body, "otp": totp._hotp(secret, step + 1)}, headers=h)
    assert r.status_code == 201, r.text
    # и второй раз тем же кодом нельзя
    r = await client.post("/api/api-tokens", json={**body, "otp": totp._hotp(secret, step + 1)}, headers=h)
    assert r.status_code == 403


async def test_token_for_another_admin_is_issued_only_by_that_admin(client, auth_headers):
    uid = await _user(client, auth_headers, "second-admin", role="admin")
    r = await client.post("/api/api-tokens", json={"name": "x", "user_id": uid, "password": ADMIN_PW},
                          headers=auth_headers)
    assert r.status_code == 403 and "другого администратора" in r.json()["detail"]
    # не-админу и себе - можно; второй админ себе - тоже
    await _issue(client, auth_headers, user_id=await _user(client, auth_headers, "ops-bot"))
    other = await _login(client, "second-admin")
    r = await client.post("/api/api-tokens", json={"name": "x", "user_id": uid, "password": PW}, headers=other)
    assert r.status_code == 201, r.text


async def test_revoke_keeps_the_row_and_the_token_stops_working(client, auth_headers):
    out = await _issue(client, auth_headers)
    assert (await client.get("/api/servers", headers=_bearer(out["token"]))).status_code == 200
    assert (await client.delete(f"/api/api-tokens/{out['id']}", headers=auth_headers)).status_code == 204
    r = await client.get("/api/servers", headers=_bearer(out["token"]))
    assert r.status_code == 401 and r.json()["detail"] == UNAUTHORIZED
    listed = (await client.get("/api/api-tokens", headers=auth_headers)).json()
    assert listed[0]["status"] == "revoked" and listed[0]["revoked_at"]
    # повторный отзыв ничего не меняет и в журнал второй раз не пишется
    assert (await client.delete(f"/api/api-tokens/{out['id']}", headers=auth_headers)).status_code == 204
    assert (await client.delete("/api/api-tokens/999", headers=auth_headers)).status_code == 404
    async with _factory(client)() as s:
        acts = [(a.action, a.username, a.target) for a in await s.scalars(select(AuditLog).order_by(AuditLog.id))]
    assert acts.count(("api_token_create", "admin", "admin")) == 1
    assert acts.count(("api_token_revoke", "admin", "admin")) == 1


async def test_password_reset_by_admin_revokes_tokens_of_the_account_and_issued_by_it(client, auth_headers):
    boss = await _user(client, auth_headers, "second-admin", role="admin")
    boss_h = await _login(client, "second-admin")
    helper = await _user(client, auth_headers, "helper-bot")
    own = (await client.post("/api/api-tokens", json={"name": "own", "user_id": boss, "password": PW},
                             headers=boss_h)).json()
    issued = (await client.post("/api/api-tokens", json={"name": "issued", "user_id": helper, "password": PW},
                                headers=boss_h)).json()
    mine = await _issue(client, auth_headers, user_id=helper, name="by-admin")
    # обычная смена своего пароля токены не трогает
    r = await client.post("/api/auth/password", headers=boss_h,
                          json={"current_password": PW, "new_password": PW + "-new"})
    assert r.status_code == 200, r.text
    for t in (own, issued, mine):
        assert (await client.get("/api/servers", headers=_bearer(t["token"]))).status_code == 200
    # сброс пароля админом - отзыв своих и выпущенных этой учеткой
    r = await client.post(f"/api/users/{boss}/password", json={"new_password": PW + "-reset"}, headers=auth_headers)
    assert r.status_code == 204, r.text
    for t in (own, issued):
        assert (await client.get("/api/servers", headers=_bearer(t["token"]))).status_code == 401
    assert (await client.get("/api/servers", headers=_bearer(mine["token"]))).status_code == 200
    statuses = {x["name"]: x["status"] for x in (await client.get("/api/api-tokens", headers=auth_headers)).json()}
    assert statuses == {"own": "revoked", "issued": "revoked", "by-admin": "active"}
    assert (await _audit(client, "user_reset_pw"))[-1].detail == "отозвано API-токенов: 2"


async def test_break_glass_reset_revokes_admin_tokens(client, auth_headers, monkeypatch):
    from app import bootstrap, config

    out = await _issue(client, auth_headers)
    monkeypatch.setenv("KERVAX_ADMIN_PASSWORD_RESET", "1")
    config.get_settings.cache_clear()
    await bootstrap.ensure_admin(_factory(client), config.get_settings())
    assert (await _row(client, out["id"])).revoked_at is not None


async def test_expired_and_unknown_tokens_get_the_same_401(client, auth_headers):
    out = await _issue(client, auth_headers)
    async with _factory(client)() as s:
        await s.execute(update(ApiToken).where(ApiToken.id == out["id"])
                        .values(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)))
        await s.commit()
    for token in (out["token"], "kvx_" + "A" * 43, "kvx_"):
        r = await client.get("/api/servers", headers=_bearer(token))
        assert r.status_code == 401 and r.json()["detail"] == UNAUTHORIZED
    assert (await client.get("/api/api-tokens", headers=auth_headers)).json()[0]["status"] == "expired"


async def test_token_of_a_deleted_user_is_gone(client, auth_headers):
    uid = await _user(client, auth_headers, "old-bot")
    out = await _issue(client, auth_headers, user_id=uid)
    assert (await client.delete(f"/api/users/{uid}", headers=auth_headers)).status_code == 204
    # учетка с тем же именем (и на SQLite, возможно, с тем же id) токен не наследует
    await _user(client, auth_headers, "old-bot")
    assert (await client.get("/api/servers", headers=_bearer(out["token"]))).status_code == 401
    assert (await client.get("/api/api-tokens", headers=auth_headers)).json() == []


async def test_only_admin_with_a_session_manages_tokens(client, auth_headers):
    await _user(client, auth_headers, "ops", role="editor")
    editor = await _login(client, "ops")
    assert (await client.get("/api/api-tokens", headers=editor)).status_code == 403
    r = await client.post("/api/api-tokens", json={"name": "x", "username": "ops", "password": PW}, headers=editor)
    assert r.status_code == 403
    # токен админа с записью тоже не управляет токенами: не выпускает новые и не отзывает себя
    tok = await _issue(client, auth_headers, scope="write")
    h = _bearer(tok["token"])
    assert (await client.get("/api/api-tokens", headers=h)).status_code == 403
    r = await client.post("/api/api-tokens", json={"name": "x", "username": "admin", "password": ADMIN_PW}, headers=h)
    assert r.status_code == 403 and r.json()["detail"] == api_token.FORBIDDEN
    assert (await client.delete(f"/api/api-tokens/{tok['id']}", headers=h)).status_code == 403


# ---------------------------------------------------------------- права по токену


async def test_read_token_reads_and_never_writes(client, auth_headers):
    h = _bearer((await _issue(client, auth_headers, scope="read"))["token"])
    assert (await client.get("/api/servers", headers=h)).status_code == 200
    assert (await client.get("/api/audit", headers=h)).status_code == 200
    for method, path, body in (
        ("POST", "/api/servers", {"name": "node-a"}),
        ("POST", "/api/panel-errors/report", {"message": "x"}),
        ("PUT", "/api/settings/retention", {}),
        ("DELETE", "/api/servers/1", None),
    ):
        r = await client.request(method, path, json=body, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == api_token.READ_ONLY, (path, r.text)
    assert (await client.get("/api/servers", headers=auth_headers)).json() == []


async def test_write_token_works_with_the_role_and_marks_the_audit(client, auth_headers):
    tok = await _issue(client, auth_headers, scope="write", name="deploy-bot")
    h = _bearer(tok["token"])
    r = await client.post("/api/servers", json={"name": "node-a.example.test"}, headers=h)
    assert r.status_code == 201, r.text
    sid = r.json()["server"]["id"]
    assert (await client.post(f"/api/servers/{sid}/snooze", json={"hours": 2}, headers=h)).status_code == 200
    audit = (await client.get("/api/audit", headers=auth_headers)).json()
    by_token = {a["action"]: a for a in audit if a["via_api"]}
    label = f"deploy-bot#{tok['id']}"
    assert by_token["server_create"]["username"] == "admin"
    assert by_token["server_create"]["via_api"] == label
    assert by_token["server_snooze"]["via_api"] == label
    # выпуск токена админом по входу в панель - без пометки
    assert [a["via_api"] for a in audit if a["action"] == "api_token_create"] == [""]


async def test_admin_settings_stay_open_to_an_admin_write_token(client, auth_headers):
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    for path in ("/api/alerts", "/api/alerts/server-rules", "/api/autoban/settings", "/api/settings/retention",
                 "/api/backup/config", "/api/branding", "/api/locations", "/api/settings/ansible/nodes"):
        assert (await client.get(path, headers=h)).status_code == 200, path
    r = await client.post("/api/alerts/dup-pause", json={"op": "2h"}, headers=h)
    assert r.status_code == 200, r.text
    r = await client.put("/api/backup/config", json={"interval_hours": 12, "keep": 5}, headers=h)
    assert r.status_code == 200, r.text


async def test_alert_secrets_are_hidden_from_a_token_and_kept_on_save(client, auth_headers):
    bot = "123456789:" + "S" * 35
    hook = "https://203.0.113.50/hooks/synthetic"
    cfg = (await client.get("/api/alerts", headers=auth_headers)).json()
    cfg.update(telegram_token=bot, telegram_chat="-100200300", webhook=hook)
    body = {k: cfg[k] for k in ("telegram_token", "telegram_chat", "telegram_api", "webhook", "flood_threshold",
                                "muted", "tg_buttons", "tz")}
    assert (await client.put("/api/alerts", json=body, headers=auth_headers)).status_code == 200
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    seen = (await client.get("/api/alerts", headers=h)).json()
    assert seen["telegram_token"] == "***" and seen["webhook"] == "***"
    assert seen["telegram_chat"] == "-100200300"
    # прочитал, поменял порог, отправил обратно со звездочками - секреты на месте
    back = {**{k: seen[k] for k in body}, "flood_threshold": 9}
    r = await client.put("/api/alerts", json=back, headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["telegram_token"] == "***"
    full = (await client.get("/api/alerts", headers=auth_headers)).json()
    assert full["telegram_token"] == bot and full["webhook"] == hook and full["flood_threshold"] == 9


async def test_viewer_with_a_write_token_still_only_reads(client, auth_headers):
    uid = await _user(client, auth_headers, "watcher", role="viewer")
    out = await _issue(client, auth_headers, scope="write", user_id=uid)
    h = _bearer(out["token"])
    r = await client.post("/api/servers", json={"name": "node-b"}, headers=h)
    assert r.status_code == 403 and r.json()["detail"] == VIEWER_READ_ONLY
    # отказ не отмечает использование
    assert (await _row(client, out["id"])).last_used_at is None
    assert (await client.get("/api/servers", headers=h)).status_code == 200
    assert (await _row(client, out["id"])).last_used_at is not None


async def test_read_token_of_a_viewer_with_logs_cannot_post_log_commands(client, auth_headers):
    uid = await _user(client, auth_headers, "log-reader", role="viewer", can_read_logs=True)
    r = await client.post("/api/servers", json={"name": "node-c"}, headers=auth_headers)
    sid = r.json()["server"]["id"]
    h = _bearer((await _issue(client, auth_headers, scope="read", user_id=uid))["token"])
    r = await client.post(f"/api/servers/{sid}/docker/command", json={"container": "web", "action": "logs"}, headers=h)
    assert r.status_code == 403 and r.json()["detail"] == api_token.READ_ONLY


async def test_sections_and_groups_of_the_account_apply_to_its_token(client, auth_headers):
    for name, group in (("node-infra", "infra"), ("node-shop", "shop")):
        r = await client.post("/api/servers", json={"name": name, "group_name": group}, headers=auth_headers)
        assert r.status_code == 201
    servers = {s["name"]: s["id"] for s in (await client.get("/api/servers", headers=auth_headers)).json()}
    uid = await _user(client, auth_headers, "infra-bot", role="editor", server_groups=["infra"])
    h = _bearer((await _issue(client, auth_headers, scope="write", user_id=uid))["token"])
    assert [s["name"] for s in (await client.get("/api/servers", headers=h)).json()] == ["node-infra"]
    assert (await client.get(f"/api/servers/{servers['node-shop']}", headers=h)).status_code == 404
    assert (await client.get(f"/api/servers/{servers['node-infra']}", headers=h)).status_code == 200

    uid = await _user(client, auth_headers, "sites-bot", role="editor", sections=["sites"])
    h = _bearer((await _issue(client, auth_headers, scope="read", user_id=uid))["token"])
    assert (await client.get("/api/servers", headers=h)).status_code == 403
    assert (await client.get("/api/checks", headers=h)).status_code == 200


# ---------------------------------------------------------------- закрытые маршруты

# закрытые для токена роутеры целиком (кроме GET /api/auth/me) и отдельные шаблоны
CLOSED_PREFIXES = ("/api/auth/", "/api/users", "/api/api-tokens", "/api/vault", "/api/login-guard")
CLOSED_ROUTES = {
    ("POST", "/api/servers/{server_id}/rotate"),
    ("POST", "/api/servers/{server_id}/backup/credentials"),
    ("POST", "/api/servers/{server_id}/backup/setup"),
    ("POST", "/api/servers/{server_id}/backup/repo-mirror"),
    ("POST", "/api/servers/{server_id}/backup/repo-mirrors"),
    ("POST", "/api/servers/{server_id}/backup/mirror-role"),
    ("POST", "/api/servers/{server_id}/backup/mirror-sync"),
    ("POST", "/api/servers/{server_id}/backup/mirror-pull"),
    ("POST", "/api/servers/{server_id}/backup-server/deploy"),
    ("POST", "/api/servers/{server_id}/backup-server/storage"),
    ("POST", "/api/servers/{server_id}/backup-server/enable-tls"),
    ("POST", "/api/servers/{server_id}/backup-server/to-https"),
    ("POST", "/api/servers/{server_id}/backup/to-https"),
    ("GET", "/api/settings/ansible"),
    ("POST", "/api/settings/ansible"),
    ("DELETE", "/api/settings/ansible"),
    ("GET", "/api/backup/export"),
    ("GET", "/api/backup/file/{name}"),
    ("POST", "/api/backup/restore"),
}


def _uses_login(dependant) -> bool:
    return any(d.call is deps.get_current_user or _uses_login(d) for d in dependant.dependencies)


def _routes(app):
    """(метод, шаблон, маршрут) всех маршрутов API. Старые FastAPI копируют маршрут подключенного
    роутера с префиксом, новые держат роутер целиком, а префикс - в include_context."""
    def walk(routes, prefix):
        for r in routes:
            inner = getattr(r, "original_router", None)
            if inner is not None:
                yield from walk(inner.routes, prefix + r.include_context.prefix)
            elif isinstance(r, APIRoute):
                for m in sorted(r.methods):
                    yield m, prefix + r.path, r
    return list(walk(app.routes, ""))


def test_route_walk_sees_every_documented_route(client):
    app = _app(client)
    walked = {(m.lower(), p) for m, p, r in _routes(app) if r.include_in_schema}
    documented = {(m, p) for p, ops in app.openapi()["paths"].items() for m in ops}
    assert walked == documented


def test_closed_routes_are_exactly_the_documented_list(client):
    routes = _routes(_app(client))
    closed = {(m, p) for m, p, r in routes if api_token.endpoint_denied(r.endpoint) and _uses_login(r.dependant)}
    expected = {(m, p) for m, p, r in routes if _uses_login(r.dependant) and (
        (m, p) in CLOSED_ROUTES or (p.startswith(CLOSED_PREFIXES) and (m, p) != ("GET", "/api/auth/me")))}
    assert closed == expected
    assert CLOSED_ROUTES <= closed  # шаблоны списка существуют
    assert ("GET", "/api/auth/me") not in closed and ("GET", "/api/auth/me/activity") in closed


# "+1", "%2B1", "1_0", "%201" FastAPI приводит к числу: регулярка по адресу их пропускала
VARIANTS = ("1", "+1", "%2B1", "1.0", "1_0", "%201", "1%20", "01")


async def test_closed_routes_refuse_every_spelling_of_an_id(client, auth_headers):
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    checked = 0
    for method, path, route in _routes(_app(client)):
        if not (api_token.endpoint_denied(route.endpoint) and _uses_login(route.dependant)):
            continue
        spellings = VARIANTS if "{" in path else ("",)
        for v in spellings:
            url = path
            for name in route.param_convertors:
                url = url.replace("{" + name + "}", v)
            r = await client.request(method, url, json={}, headers=h)
            assert r.status_code == 403 and r.json()["detail"] == api_token.FORBIDDEN, (method, url, r.text)
            checked += 1
    assert checked > 100
    # панель за префиксом прокси (root_path): сверка по обработчику, а не по адресу
    import httpx

    transport = httpx.ASGITransport(app=_app(client), root_path="/panel")
    async with httpx.AsyncClient(transport=transport, base_url="http://panel.example.com") as prefixed:
        for url in ("/panel/api/servers/+1/rotate", "/panel/api/servers/%201/backup/credentials"):
            r = await prefixed.post(url, json={}, headers=h)
            assert r.status_code == 403 and r.json()["detail"] == api_token.FORBIDDEN, (url, r.text)


async def test_me_is_open_to_a_token_and_names_it(client, auth_headers):
    tok = await _issue(client, auth_headers, scope="write", name="ai-bot")
    h = _bearer(tok["token"])
    me = (await client.get("/api/auth/me", headers=h)).json()
    assert me["username"] == "admin" and me["role"] == "admin"
    assert me["api_token"]["name"] == "ai-bot" and me["api_token"]["scope"] == "write"
    assert me["api_token"]["expires_at"][:10] == tok["expires_at"][:10]
    assert (await client.get("/api/auth/me", headers=auth_headers)).json()["api_token"] is None
    for method, path in (("GET", "/api/auth/me/activity"), ("GET", "/api/auth/2fa"), ("POST", "/api/auth/logout"),
                         ("POST", "/api/auth/password"), ("GET", "/api/auth/telegram")):
        r = await client.request(method, path, json={}, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == api_token.FORBIDDEN, (path, r.text)
    # выход по токену не сбросил вход админа
    assert (await client.get("/api/auth/me", headers=auth_headers)).status_code == 200


async def test_refusals_are_logged_once_per_token_and_route_in_ten_minutes(client, auth_headers):
    read = await _issue(client, auth_headers, scope="read", name="reader")
    h = _bearer(read["token"])
    for _ in range(3):
        assert (await client.get("/api/users", headers=h)).status_code == 403
        assert (await client.post("/api/servers/7/snooze", json={"hours": 1}, headers=h)).status_code == 403
    assert (await client.get("/api/users/overview", headers=h)).status_code == 403
    rows = await _audit(client, "api_token_denied")
    got = sorted((r.target, r.detail.split(";")[0]) for r in rows)
    assert got == [("/api/servers/{server_id}/snooze", "POST /api/servers/{server_id}/snooze"),
                   ("/api/users", "GET /api/users"), ("/api/users/overview", "GET /api/users/overview")]
    assert all(r.username == "admin" and r.via_api == f"reader#{read['id']}" for r in rows)
    assert all(f"reader#{read['id']}" in r.detail for r in rows)
    # через 10 минут - снова
    for key in list(api_token._denied_at):
        api_token._denied_at[key] -= api_token.DENIED_EVERY + 1
    assert (await client.get("/api/users", headers=h)).status_code == 403
    assert len(await _audit(client, "api_token_denied")) == 4


# ---------------------------------------------------------------- секреты в ответах


async def _private_check(client, auth_headers) -> int:
    r = await client.post("/api/checks", headers=auth_headers, json={
        "name": "private-site", "type": "http",
        "target": "https://user:fakepass@shop.example.com/?token=fake-token-example",
        "http_headers": "Authorization: Bearer fake-monitor-token",
        "auth_method": "basic", "auth_user": "probe", "auth_pass": "fake-monitor-password",
    })
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_monitor_secrets_are_hidden_from_any_token(client, auth_headers):
    cid = await _private_check(client, auth_headers)
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    secrets = ("fakepass", "fake-token-example", "fake-monitor-token", "fake-monitor-password")
    for path in ("/api/checks", f"/api/checks/{cid}", "/api/depmap", "/api/search?q=private-site"):
        r = await client.get(path, headers=h)
        assert r.status_code == 200, (path, r.text)
        assert not any(s in r.text for s in secrets), path
        # по входу в панель админ видит все
        assert "fake-monitor-password" in (await client.get(f"/api/checks/{cid}", headers=auth_headers)).text
    r = await client.post("/api/locations", headers=auth_headers,
                          json={"name": "loc-a", "url": "http://user:proxy-secret@proxy.example:3128"})
    assert r.status_code in (200, 201), r.text
    assert "proxy-secret" not in (await client.get("/api/locations", headers=h)).text
    assert "proxy-secret" in (await client.get("/api/locations", headers=auth_headers)).text


async def test_token_moving_a_monitor_drops_its_password_and_headers(client, auth_headers):
    cid = await _private_check(client, auth_headers)
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])

    async def stored():
        async with _factory(client)() as s:
            c = await s.get(Check, cid)
            return c.auth_pass, c.http_headers

    # правка без смены адреса и точки проверки секреты не трогает
    r = await client.patch(f"/api/checks/{cid}", json={"interval_seconds": 120}, headers=h)
    assert r.status_code == 200, r.text
    assert await stored() == ("fake-monitor-password", "Authorization: Bearer fake-monitor-token")
    r = await client.patch(f"/api/checks/{cid}", json={"target": "https://shop.example.com/other"}, headers=h)
    assert r.status_code == 200, r.text
    assert await stored() == ("", "")
    # переданные в том же запросе - сохраняются
    r = await client.patch(f"/api/checks/{cid}", headers=h, json={
        "target": "https://shop.example.com/again", "auth_pass": "new-fake-password"})
    assert r.status_code == 200, r.text
    assert await stored() == ("new-fake-password", "")
    # по входу в панель смена адреса секреты не сбрасывает
    r = await client.patch(f"/api/checks/{cid}", headers=auth_headers, json={
        "target": "https://shop.example.com/", "http_headers": "X-Synthetic: 1"})
    r = await client.patch(f"/api/checks/{cid}", json={"target": "https://shop.example.com/x"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert await stored() == ("new-fake-password", "X-Synthetic: 1")
    # массовая правка по токену: смена точки проверки - тоже сброс
    r = await client.patch("/api/checks/bulk", json={"ids": [cid], "check_locations": True}, headers=h)
    assert r.status_code == 200, r.text
    assert await stored() == ("", "")


async def test_install_via_with_proxy_credentials_is_closed_to_a_token(client, auth_headers):
    sid = (await client.post("/api/servers", json={"name": "blocked-a"}, headers=auth_headers)).json()["server"]["id"]
    rid = (await client.post("/api/servers", json={"name": "relay-a"}, headers=auth_headers)).json()["server"]["id"]
    secret_loc = (await client.post("/api/locations", headers=auth_headers, json={
        "name": "loc-a", "url": "http://user:proxy-secret@proxy.example:3128"})).json()["id"]
    plain_loc = (await client.post("/api/locations", headers=auth_headers, json={
        "name": "loc-b", "url": "http://proxy-b.example:3128"})).json()["id"]
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    for body in ({"mode": "relay", "relay_id": rid, "ip": "203.0.113.40"},
                 {"mode": "location", "location_id": secret_loc}):
        r = await client.post(f"/api/servers/{sid}/install-via", json=body, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == api_token.NO_SECRETS, (body, r.text)
    r = await client.post(f"/api/servers/{sid}/install-via", json={"mode": "location", "location_id": plain_loc},
                          headers=h)
    assert r.status_code == 200 and r.json()["proxy"] == "http://proxy-b.example:3128"
    r = await client.post(f"/api/servers/{sid}/install-via", json={"mode": "direct"}, headers=h)
    assert r.status_code == 200, r.text


async def test_backup_setup_is_closed_to_a_token(client, auth_headers):
    sid = (await client.post("/api/servers", json={"name": "source"}, headers=auth_headers)).json()["server"]["id"]
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    r = await client.post(f"/api/servers/{sid}/backup/setup", headers=h, json={"backup_server_id": sid})
    assert r.status_code == 403 and r.json()["detail"] == api_token.FORBIDDEN


SECRETS = ("fakepass", "fake-token-example", "fake-monitor-token", "fake-monitor-password")


def _no_secrets(r, what):
    assert r.status_code in (200, 201), (what, r.text)
    assert not any(x in r.text for x in SECRETS), (what, r.text)


async def test_every_monitor_change_answers_without_secrets_to_a_token(client, auth_headers):
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    # создание по токену: пароль, который прислали, обратно не приходит
    r = await client.post("/api/checks", headers=h, json={
        "name": "made-by-token", "type": "http", "target": "https://user:fakepass@shop.example.com/",
        "auth_method": "basic", "auth_user": "probe", "auth_pass": "fake-monitor-password",
        "http_headers": "Authorization: Bearer fake-monitor-token",
    })
    _no_secrets(r, "create")
    assert r.json()["auth_pass"] == "***" and r.json()["auth_user"] == "***"
    cid = await _private_check(client, auth_headers)
    for what, method, url, body in (
        ("patch", "PATCH", f"/api/checks/{cid}", {"interval_seconds": 300}),
        ("snooze", "POST", f"/api/checks/{cid}/snooze", {"hours": 1}),
        ("expiry-snooze", "POST", f"/api/checks/{cid}/expiry-snooze", {"kind": "ssl"}),
        ("note", "PUT", f"/api/checks/{cid}/note", {"text": "synthetic note"}),
        ("known", "PUT", f"/api/checks/{cid}/known", {"text": "synthetic known"}),
        ("known-drop", "DELETE", f"/api/checks/{cid}/known", None),
    ):
        _no_secrets(await client.request(method, url, json=body, headers=h), what)
    # push-монитор: новый адрес отдается (за ним и пришли), остальное - маска
    r = await client.post("/api/checks", headers=h, json={"name": "cron-push", "type": "push", "target": "push"})
    assert r.status_code == 201 and r.json()["push_token"], r.text
    pid = r.json()["id"]
    first = r.json()["push_token"]
    assert (await client.get(f"/api/checks/{pid}", headers=h)).json()["push_token"] == ""
    r = await client.post(f"/api/checks/{pid}/push-token", headers=h)
    assert r.status_code == 200 and r.json()["push_token"] and r.json()["push_token"] != first


async def test_masked_values_sent_back_keep_the_stored_secrets(client, auth_headers):
    cid = await _private_check(client, auth_headers)
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    seen = (await client.get(f"/api/checks/{cid}", headers=h)).json()
    assert seen["auth_pass"] == seen["http_headers"] == seen["auth_user"] == "***"
    assert "fakepass" not in seen["target"]
    # прочитал и отправил обратно с правкой одного поля - секреты и адрес на месте
    back = {k: seen[k] for k in ("target", "auth_user", "auth_pass", "http_headers")}
    r = await client.patch(f"/api/checks/{cid}", json={**back, "interval_seconds": 240}, headers=h)
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        c = await s.get(Check, cid)
        assert (c.auth_user, c.auth_pass, c.http_headers) == (
            "probe", "fake-monitor-password", "Authorization: Bearer fake-monitor-token")
        assert "fakepass" in c.target and c.interval_seconds == 240
    # пустое значение по-прежнему очищает
    r = await client.patch(f"/api/checks/{cid}", json={"http_headers": ""}, headers=h)
    assert r.status_code == 200
    async with _factory(client)() as s:
        assert (await s.get(Check, cid)).http_headers == ""


async def test_ignore_tls_by_token_drops_monitor_secrets(client, auth_headers):
    cid = await _private_check(client, auth_headers)
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    r = await client.patch(f"/api/checks/{cid}", json={"ignore_tls": True}, headers=h)
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        c = await s.get(Check, cid)
        assert (c.auth_pass, c.http_headers) == ("", "")


async def test_locations_by_token_keep_their_proxy(client, auth_headers):
    r = await client.post("/api/locations", headers=auth_headers,
                          json={"name": "loc-a", "url": "http://user:proxy-secret@proxy.example:3128"})
    lid = r.json()["id"]
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    r = await client.post("/api/locations", headers=h, json={"name": "loc-b", "url": "http://proxy-b.example:3128"})
    assert r.status_code == 403 and r.json()["detail"] == api_token.NO_SECRETS
    for url in ("http://evil.example:3128", "", "http://user:other-secret@proxy.example:3128"):
        r = await client.patch(f"/api/locations/{lid}", json={"url": url}, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == api_token.NO_SECRETS, url
    # имя, включение и адрес в том виде, как его отдает GET (с маской) - можно
    shown = next(x for x in (await client.get("/api/locations", headers=h)).json() if x["id"] == lid)
    r = await client.patch(f"/api/locations/{lid}", json={"name": "loc-renamed", "enabled": False, "url": shown["url"]},
                           headers=h)
    assert r.status_code == 200, r.text
    assert "proxy-secret" not in r.text and r.json()["name"] == "loc-renamed"
    full = next(x for x in (await client.get("/api/locations", headers=auth_headers)).json() if x["id"] == lid)
    assert full["url"] == "http://user:proxy-secret@proxy.example:3128" and full["enabled"] is False
    assert (await client.delete(f"/api/locations/{lid}", headers=h)).status_code == 204


async def test_telegram_api_address_is_not_changed_by_a_token(client, auth_headers):
    cfg = (await client.get("/api/alerts", headers=auth_headers)).json()
    body = {k: cfg[k] for k in ("telegram_token", "telegram_chat", "telegram_api", "webhook", "flood_threshold",
                                "muted", "tg_buttons", "tz")}
    body.update(telegram_token="123456789:" + "S" * 35, telegram_chat="-100200300",
                telegram_api="https://203.0.113.60")
    assert (await client.put("/api/alerts", json=body, headers=auth_headers)).status_code == 200
    h = _bearer((await _issue(client, auth_headers, scope="write"))["token"])
    seen = (await client.get("/api/alerts", headers=h)).json()
    send = {k: seen[k] for k in body}
    for api in ("https://203.0.113.66", ""):
        r = await client.put("/api/alerts", json={**send, "telegram_api": api}, headers=h)
        assert r.status_code == 403 and r.json()["detail"] == api_token.NO_SECRETS, api
    r = await client.put("/api/alerts", json={**send, "flood_threshold": 7}, headers=h)
    assert r.status_code == 200, r.text
    full = (await client.get("/api/alerts", headers=auth_headers)).json()
    assert full["telegram_api"] == "https://203.0.113.60" and full["flood_threshold"] == 7


async def test_promotion_to_admin_revokes_tokens_issued_by_others(client, auth_headers):
    uid = await _user(client, auth_headers, "ops-editor")
    by_admin = await _issue(client, auth_headers, scope="write", user_id=uid, name="given")
    r = await client.patch(f"/api/users/{uid}", json={"role": "admin"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert (await client.get("/api/servers", headers=_bearer(by_admin["token"]))).status_code == 401
    assert "отозвано" in (await _audit(client, "user_scope"))[-1].detail
    # свой токен нового админа переживает смену роли
    own_h = await _login(client, "ops-editor")
    own = (await client.post("/api/api-tokens", json={"name": "own", "user_id": uid, "password": PW},
                             headers=own_h)).json()
    r = await client.patch(f"/api/users/{uid}", json={"role": "editor"}, headers=auth_headers)
    r = await client.patch(f"/api/users/{uid}", json={"role": "admin"}, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert (await client.get("/api/servers", headers=_bearer(own["token"]))).status_code == 200


# ---------------------------------------------------------------- отметка использования


async def test_last_used_is_written_at_most_once_a_minute(client, auth_headers):
    out = await _issue(client, auth_headers)
    h = _bearer(out["token"])
    assert (await _row(client, out["id"])).last_used_at is None
    assert (await client.get("/api/servers", headers=h)).status_code == 200
    first = await _row(client, out["id"])
    assert first.last_used_at is not None
    assert first.last_used_ip == client_ip.client_key("127.0.0.1", "")
    assert (await client.get("/api/servers", headers=h)).status_code == 200
    assert (await _row(client, out["id"])).last_used_at == first.last_used_at
    # минуту спустя - снова
    past = datetime.now(timezone.utc) - timedelta(seconds=61)
    async with _factory(client)() as s:
        await s.execute(update(ApiToken).where(ApiToken.id == out["id"]).values(last_used_at=past))
        await s.commit()
    assert (await client.get("/api/servers", headers=h)).status_code == 200
    again = (await _row(client, out["id"])).last_used_at
    again = again if again.tzinfo else again.replace(tzinfo=timezone.utc)
    assert again > past + timedelta(seconds=30)
    listed = (await client.get("/api/api-tokens", headers=auth_headers)).json()
    assert listed[0]["last_used_at"] and listed[0]["last_used_ip"]


async def test_a_failed_last_used_mark_does_not_fail_the_request(client, auth_headers, monkeypatch):
    out = await _issue(client, auth_headers, scope="write")
    h = _bearer(out["token"])

    def broken(*_a, **_k):
        raise RuntimeError("synthetic database failure")

    monkeypatch.setattr(api_token, "update", broken)
    assert (await client.get("/api/servers", headers=h)).status_code == 200
    r = await client.post("/api/servers", json={"name": "node-d"}, headers=h)
    assert r.status_code == 201, r.text
    assert (await _row(client, out["id"])).last_used_at is None


# ---------------------------------------------------------------- схема API и журнал ошибок


async def test_openapi_needs_a_login_and_describes_bearer(client, auth_headers):
    r = await client.get("/api/openapi.json")
    assert r.status_code == 401
    assert (await client.get("/api/openapi.json", headers=_bearer("kvx_" + "B" * 43))).status_code == 401
    assert (await client.get("/api/docs")).status_code == 404  # Swagger UI с CDN - только в debug
    h = _bearer((await _issue(client, auth_headers, scope="read"))["token"])
    r = await client.get("/api/openapi.json", headers=h)
    assert r.status_code == 200
    schema = r.json()
    assert "/api/servers" in schema["paths"] and "/api/api-tokens" in schema["paths"]
    assert len(schema["paths"]) > 100
    assert schema["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
    assert "/api/openapi.json" not in schema["paths"]
    assert (await client.get("/api/openapi.json", headers=auth_headers)).status_code == 200


async def test_panel_errors_name_the_token_and_skip_its_refusals(client, auth_headers):
    from app import panel_errors
    from app.models import PanelError

    panel_errors.reset()
    for text in (api_token.FORBIDDEN, api_token.READ_ONLY, api_token.NO_SECRETS):
        assert panel_errors.expected_refusal(403, f'{{"detail":"{text}"}}'.encode())
    raw = "kvx_" + "C" * 43
    for text in (f"token {raw}", f"/api/x?token%3D{raw}", f"a=1&t={raw}", f"Bearer{raw}"):
        masked = panel_errors.mask_text(text)
        assert "C" * 16 not in masked and "kvx_***" in masked, text

    read = _bearer((await _issue(client, auth_headers, scope="read"))["token"])
    write = _bearer((await _issue(client, auth_headers, scope="write", name="deploy-bot"))["token"])
    assert (await client.post("/api/servers", json={"name": "x"}, headers=read)).status_code == 403
    assert (await client.get("/api/users", headers=write)).status_code == 403
    assert (await client.delete("/api/checks/99999", headers=write)).status_code == 404
    await panel_errors.drain()
    async with _factory(client)() as s:
        rows = list(await s.scalars(select(PanelError)))
    assert [(r.status, r.username) for r in rows] == [(404, "admin (API: deploy-bot)")]
