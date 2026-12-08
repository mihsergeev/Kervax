"""Окно "Моя учетка": свои входы и смена пароля, без чужого журнала."""
import os
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import or_, update

from app import audit
from app.db import create_engine_and_factory
from app.models import AuditLog

PW = "twinpass-001"


async def test_my_activity_shows_only_own_logins(client: httpx.AsyncClient, auth_headers):
    _, factory = create_engine_and_factory(os.environ["KERVAX_DB_URL"])
    me = (await client.get("/api/auth/me", headers=auth_headers)).json()["username"]
    async with factory() as s:
        await audit.record(s, me, "login_fail", "203.0.113.7")
        await audit.record(s, me, "login_ok", "203.0.113.8")
        await audit.record(s, "other", "login_ok", "203.0.113.9")
        await audit.record(s, me, "monitor_create", "shop")  # не вход
        await audit.record(s, "root", "user_reset_pw", me)  # сброс админом - тоже смена пароля

    r = await client.get("/api/auth/me/activity", headers=auth_headers)
    assert r.status_code == 200, r.text
    d = r.json()
    ips = [x["ip"] for x in d["logins"]]
    assert "203.0.113.9" not in ips  # чужие входы не видны
    assert ips[:2] == ["203.0.113.8", "203.0.113.7"]  # свежие первыми
    assert {x["action"] for x in d["logins"]} <= {"login_ok", "login_fail", "login_2fa_fail",
                                                   "login_blocked", "login_lockout"}
    assert d["fails_24h"] >= 1 and d["password_changed"]


async def test_recreated_account_does_not_see_logins_of_the_deleted_one(client: httpx.AsyncClient, auth_headers):
    """Учетку удалили и завели заново под тем же именем: входы, адреса и смена пароля прежней не ее."""
    _, factory = create_engine_and_factory(os.environ["KERVAX_DB_URL"])
    user = {"username": "twin", "password": PW, "role": "viewer"}
    r = await client.post("/api/users", json=user, headers=auth_headers)
    assert r.status_code == 201, r.text
    async with factory() as s:
        await audit.record(s, "twin", "login_ok", "203.0.113.21")
        await audit.record(s, "twin", "login_fail", "203.0.113.22")
        await audit.record(s, "admin", "user_reset_pw", "twin")
    assert (await client.delete(f"/api/users/{r.json()['id']}", headers=auth_headers)).status_code == 204
    async with factory() as s:  # все это было раньше, чем завели новую учетку
        await s.execute(update(AuditLog).where(or_(AuditLog.username == "twin", AuditLog.target == "twin"))
                        .values(ts=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()
    assert (await client.post("/api/users", json=user, headers=auth_headers)).status_code == 201
    r = await client.post("/api/auth/login", json={"username": "twin", "password": PW})
    assert r.status_code == 200, r.text
    d = (await client.get("/api/auth/me/activity",
                          headers={"Authorization": f"Bearer {r.json()['access_token']}"})).json()
    assert [x["action"] for x in d["logins"]] == ["login_ok"]
    assert not {"203.0.113.21", "203.0.113.22"} & {x["ip"] for x in d["logins"]}
    assert d["fails_24h"] == 0 and d["password_changed"] is None
