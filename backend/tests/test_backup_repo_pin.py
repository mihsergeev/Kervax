"""Репозиторий бэкапа закреплен за сервером (servers.backup_repo, миграция 0157).

Имя репозитория раньше строилось из hostname, который присылает агент: нода с подмененным
hostname получала при настройке пароль чужого репозитория, а у хозяина ломался доступ (helper
перезаписывал htpasswd). Клоны VM с одинаковым hostname молча сливались в один репозиторий."""

import base64
import importlib.util
import os
import secrets
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from app.api.servers import _orchestrate_setup as REAL_ORCHESTRATE
from app.models import AuditLog, BackupSetupJob, Server

from test_api_access import _user

BODY = {"mode": "exclude", "paths": ["/proc"], "schedule": "12:00", "tls": False, "reinstall": True}


def _app(client):
    return client._transport.app


async def _new(client, auth_headers, name, group=""):
    r = await client.post("/api/servers", json={"name": name, "group_name": group}, headers=auth_headers)
    assert r.status_code == 201, r.text
    return r.json()["server"]["id"]


async def _set(client, sid, **fields):
    async with _app(client).state.session_factory() as s:
        srv = await s.get(Server, sid)
        for k, v in fields.items():
            setattr(srv, k, v)
        await s.commit()


async def _get(client, sid) -> Server:
    async with _app(client).state.session_factory() as s:
        return await s.get(Server, sid)


async def _bsrv(client, auth_headers, repos=(), group="", name="bk-1"):
    bs = await _new(client, auth_headers, name, group)
    await _set(client, bs, agent_ip="192.0.2.50", agent_version="2.81", last_report={
        "backup_server": {"present": True, "running": True, "port": 64100, "tls_port": 64101,
                          "repos": [{"name": n} for n in repos]},
        "setup_versions": {"backupserver-setup": "0.47"}})
    return bs


async def _node(client, auth_headers, name, hostname, group="", **report):
    sid = await _new(client, auth_headers, name, group)
    await _set(client, sid, agent_ip="192.0.2.10", hostname=hostname, last_report={"hostname": hostname, **report})
    return sid


@pytest.fixture
def started(monkeypatch):
    """Параметры оркестрации вместо запуска: какое имя и какое действие ушло бы helper'у."""
    from app.api import servers as srv_api

    out: list[dict] = []

    async def fake(_f, job_id, params):
        out.append(params | {"job_id": job_id})

    monkeypatch.setattr(srv_api, "_orchestrate_setup", fake)
    return out


async def test_spoofed_hostname_does_not_get_pinned_repository(client, auth_headers, started):
    bs = await _bsrv(client, auth_headers, repos=["db-prod"])
    victim = await _node(client, auth_headers, "db-prod", "db-prod")
    await _set(client, victim, backup_repo={"name": "db-prod", "bs": bs})
    attacker = await _node(client, auth_headers, "web-7", "db-prod")

    plan = (await client.get(f"/api/servers/{attacker}/backup/repo-plan", params={"backup_server_id": bs},
                             headers=auth_headers)).json()
    assert plan["repo"] == f"db-prod-{attacker}" and plan["kind"] == "new"
    # чужой закрепленный репозиторий не предлагается к подключению
    assert plan["existing"] is None and plan["taken"] is True

    r = await client.post(f"/api/servers/{attacker}/backup/setup", json=BODY | {"backup_server_id": bs},
                          headers=auth_headers)
    assert r.status_code == 200, r.text
    assert started[-1]["name"] == f"db-prod-{attacker}" and started[-1]["create_only"] is True
    # и явно его тоже не подключить
    r = await client.post(f"/api/servers/{attacker}/backup/setup",
                          json=BODY | {"backup_server_id": bs, "adopt_repo": "db-prod"}, headers=auth_headers)
    assert r.status_code == 400 and "закреплен за другим сервером" in r.json()["detail"]
    assert len(started) == 1


async def test_clone_with_same_hostname_gets_separate_repository(client, auth_headers, started):
    # репозиторий web-1 есть на сервере бэкапов, но ни за кем в панели не закреплен (заведен ansible)
    bs = await _bsrv(client, auth_headers, repos=["web-1"])
    clone = await _node(client, auth_headers, "web-1-clone", "web-1")
    plan = (await client.get(f"/api/servers/{clone}/backup/repo-plan", params={"backup_server_id": bs},
                             headers=auth_headers)).json()
    assert plan == {"repo": f"web-1-{clone}", "kind": "new", "existing": "web-1", "existing_current": False,
                    "taken": False, "missing": False, "can_adopt": True}
    r = await client.post(f"/api/servers/{clone}/backup/setup", json=BODY | {"backup_server_id": bs},
                          headers=auth_headers)
    assert r.status_code == 200, r.text
    assert started[-1]["name"] == f"web-1-{clone}" and started[-1]["create_only"] is True

    # свободное имя - как раньше, из hostname
    fresh = await _node(client, auth_headers, "api-1", "api-1.example.com")
    await client.post(f"/api/servers/{fresh}/backup/setup", json=BODY | {"backup_server_id": bs}, headers=auth_headers)
    assert started[-1]["name"] == "api-1.example.com" and started[-1]["create_only"] is True


async def test_existing_current_when_node_already_backs_up_there(client, auth_headers):
    bs = await _bsrv(client, auth_headers, repos=["web-1"])
    sid = await _node(client, auth_headers, "web-1", "web-1",
                      backup={"repo_dest": "rest:http://192.0.2.50:64100/web-1/"})
    plan = (await client.get(f"/api/servers/{sid}/backup/repo-plan", params={"backup_server_id": bs},
                             headers=auth_headers)).json()
    assert plan["existing"] == "web-1" and plan["existing_current"] is True


async def test_repeat_setup_uses_pinned_name(client, auth_headers, started):
    bs = await _bsrv(client, auth_headers, repos=["old-name"], group="team-a")
    sid = await _node(client, auth_headers, "app-1", "renamed-host", group="team-a")
    await _set(client, sid, backup_repo={"name": "old-name", "bs": bs})
    plan = (await client.get(f"/api/servers/{sid}/backup/repo-plan", params={"backup_server_id": bs},
                             headers=auth_headers)).json()
    assert plan["repo"] == "old-name" and plan["kind"] == "pinned" and plan["existing"] is None
    assert plan["missing"] is False
    r = await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs},
                          headers=auth_headers)
    assert r.status_code == 200, r.text
    assert started[-1]["name"] == "old-name" and started[-1]["create_only"] is False
    # свой закрепленный репозиторий подключает и оператор с группами: пароль уходит той же ноде
    operator = await _user(client, auth_headers, "scoped-op", role="editor", server_groups=["team-a"])
    r = await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs}, headers=operator)
    assert r.status_code == 200, r.text
    assert started[-1]["name"] == "old-name" and started[-1]["create_only"] is False

    # закрепленного репозитория на сервере бэкапов больше нет: окно говорит, что истории не будет
    await _set(client, sid, backup_repo={"name": "gone-repo", "bs": bs})
    plan = (await client.get(f"/api/servers/{sid}/backup/repo-plan", params={"backup_server_id": bs},
                             headers=auth_headers)).json()
    assert plan["kind"] == "pinned" and plan["missing"] is True
    await _set(client, sid, backup_repo={"name": "old-name", "bs": bs})

    # другой сервер бэкапов: закрепленное имя создается там заново, как новый репозиторий
    bs2 = await _bsrv(client, auth_headers, group="team-a", name="bk-2")
    await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs2}, headers=auth_headers)
    assert started[-1]["name"] == "old-name" and started[-1]["create_only"] is True


async def test_explicit_adopt_attaches_existing_and_is_audited(client, auth_headers, started):
    bs = await _bsrv(client, auth_headers, repos=["legacy-repo"], group="team-a")
    sid = await _node(client, auth_headers, "legacy-repo", "legacy-repo", group="team-a")
    scoped = await _user(client, auth_headers, "scoped-admin", role="admin", server_groups=["team-a"])
    plan = (await client.get(f"/api/servers/{sid}/backup/repo-plan", params={"backup_server_id": bs},
                             headers=scoped)).json()
    assert plan["existing"] == "legacy-repo" and plan["can_adopt"] is False
    body = BODY | {"backup_server_id": bs, "adopt_repo": "legacy-repo"}
    r = await client.post(f"/api/servers/{sid}/backup/setup", json=body, headers=scoped)
    assert r.status_code == 403
    assert (await client.post(f"/api/servers/{sid}/backup/setup", json=body | {"adopt_repo": "../x"},
                              headers=auth_headers)).status_code == 422
    assert started == []

    r = await client.post(f"/api/servers/{sid}/backup/setup", json=body, headers=auth_headers)
    assert r.status_code == 200, r.text
    assert started[-1]["name"] == "legacy-repo" and started[-1]["create_only"] is False
    async with _app(client).state.session_factory() as s:
        acts = (await s.scalars(select(AuditLog).where(AuditLog.action == "backup_repo_adopt"))).all()
    assert [(a.target, a.detail) for a in acts] == [("legacy-repo→bk-1", f"srv={sid}")]


async def test_old_backup_server_without_create_only_is_refused(client, auth_headers, started):
    bs = await _bsrv(client, auth_headers)
    await _set(client, bs, agent_version="2.68")
    sid = await _node(client, auth_headers, "new-node", "new-node")
    r = await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs},
                          headers=auth_headers)
    assert r.status_code == 409 and "2.69" in r.json()["detail"]
    # закрепленный свой репозиторий старый helper подключает как раньше
    await _set(client, sid, backup_repo={"name": "new-node", "bs": bs})
    r = await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs},
                          headers=auth_headers)
    assert r.status_code == 200 and started[-1]["create_only"] is False


async def _orchestrate(client, params, outputs, monkeypatch):
    """Настоящая оркестрация с подмененными командами агентам: outputs[action] -> (ok, вывод)."""
    from app.api import servers as srv_api

    sent: list[tuple[int, str, dict]] = []

    async def create(_f, sid, action, payload):
        sent.append((sid, action, payload))
        return len(sent)

    async def wait(_f, cid, _timeout):
        out = outputs.get(sent[cid - 1][1], (True, "ok"))
        return out.pop(0) if isinstance(out, list) else out

    monkeypatch.setattr(srv_api, "_bcmd_create", create)
    monkeypatch.setattr(srv_api, "_bcmd_wait", wait)
    await REAL_ORCHESTRATE(_app(client).state.session_factory, params["job_id"], params)
    async with _app(client).state.session_factory() as s:
        job = await s.get(BackupSetupJob, params["job_id"])
    return job, sent


async def test_successful_setup_pins_repository(client, auth_headers, started, monkeypatch):
    bs = await _bsrv(client, auth_headers)
    sid = await _node(client, auth_headers, "fresh", "fresh-host")
    await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs}, headers=auth_headers)
    job, sent = await _orchestrate(client, started[-1], {"provision_new": (True, "OK provisioned fresh-host")},
                                   monkeypatch)
    assert job.status == "done", job.message
    assert [a for _, a, _ in sent] == ["provision_new", "provision", "run_now"]
    assert (await _get(client, sid)).backup_repo == {"name": "fresh-host", "bs": bs}
    # агент сменил hostname - повторная настройка идет в тот же репозиторий
    await _set(client, sid, hostname="other-host")
    await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs}, headers=auth_headers)
    assert started[-1]["name"] == "fresh-host" and started[-1]["create_only"] is False


async def test_adopt_uses_existing_password_and_pins(client, auth_headers, started, monkeypatch):
    bs = await _bsrv(client, auth_headers, repos=["legacy-repo"])
    sid = await _node(client, auth_headers, "legacy", "legacy-repo")
    await client.post(f"/api/servers/{sid}/backup/setup",
                      json=BODY | {"backup_server_id": bs, "adopt_repo": "legacy-repo"}, headers=auth_headers)
    old = base64.b64encode(b"synthetic-existing-pass").decode()
    job, sent = await _orchestrate(client, started[-1], {
        "provision_client": (True, f"OK existing legacy-repo\nREPOPASS_B64={old}")}, monkeypatch)
    assert job.status == "done", job.message
    assert sent[1][1] == "provision" and sent[1][2]["repopass"] == "synthetic-existing-pass"
    assert old not in str(job.steps)
    assert (await _get(client, sid)).backup_repo == {"name": "legacy-repo", "bs": bs}


async def test_create_only_with_existing_password_is_refused_and_not_pinned(client, auth_headers, started,
                                                                              monkeypatch):
    bs = await _bsrv(client, auth_headers)
    sid = await _node(client, auth_headers, "n1", "n1")
    await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs}, headers=auth_headers)
    old = base64.b64encode(b"synthetic-existing-pass").decode()
    job, sent = await _orchestrate(client, started[-1], {"provision_new": (True, f"REPOPASS_B64={old}")}, monkeypatch)
    assert job.status == "error" and [a for _, a, _ in sent] == ["provision_new"]
    assert (await _get(client, sid)).backup_repo is None


# ------------------------------------------------------------------ миграция 0157

def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0157_backup_repo_pin.py"
    spec = importlib.util.spec_from_file_location("m0157", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step: str) -> None:
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


def _check(conn) -> None:
    import json
    from datetime import datetime, timedelta, timezone

    t0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
    bsrv = {"backup_server": {"present": True}}

    def dest(url, **extra):
        return {"backup": {"repo_dest": url}, **extra}

    servers = [
        (10, "bk-1", "bk-1.example.com", "10.0.0.10", bsrv),
        (11, "bk-2", "bk-2.example.com", "10.0.0.11", {**bsrv, "ips": ["172.17.0.1"]}),
        # настроен панелью, адрес в отчете подтверждает имя из журнала
        (1, "web-1", "web-1.example.com", "10.0.0.1", dest("rest:https://10.0.0.10:64101/web-1")),
        # настроен панелью, записи в журнале и адреса нет - прежнее правило из hostname
        (2, "app", "App.Example.com", "10.0.0.2", {}),
        # настроен вне панели, бэкап идет на сервер бэкапов панели (по его имени)
        # (и отчет с текстом, на котором PostgreSQL не доставал поля из отчетов всех серверов)
        (3, "ans", "ans", "10.0.0.3", dest("rest:http://bk-1.example.com:64100/ansible-node/", x="a\ud83d")),
        # клоны вне панели с одним репозиторием - ни за кем
        (4, "c1", "c1", "10.0.0.4", dest("rest:http://10.0.0.10:64100/shared")),
        (5, "c2", "c2", "10.0.0.5", dest("rest:http://10.0.0.10:64100/shared")),
        # сервер бэкапов не из панели
        (6, "ext", "ext", "10.0.0.6", dest("rest:http://198.51.100.7:64100/ext", x="a\0b")),
        # взломанная нода с настройкой из панели подменила адрес на репозиторий жертвы
        (7, "spoof", "spoof", "10.0.0.7", dest("rest:http://10.0.0.10:64100/victim")),
        # настройка из панели упала
        (8, "failed", "failed", "10.0.0.8", {}),
        (9, "victim", "victim", "10.0.0.9", dest("rest:http://10.0.0.10:64100/victim")),
        # клоны, оба настроены панелью в один репозиторий - ни за кем
        (12, "d1", "dup", "10.0.0.12", dest("rest:http://10.0.0.10:64100/dup")),
        (13, "d2", "dup", "10.0.0.13", dest("rest:http://10.0.0.10:64100/dup")),
        # панель настраивала на bk-1, потом бэкап перенесли на bk-2 вне панели
        (14, "moved", "moved", "10.0.0.14", dest("rest:http://10.0.0.11:64100/moved")),
        # адрес docker bridge из отчета агента сервером бэкапов не считается
        (15, "bridge", "bridge", "10.0.0.15", dest("rest:http://172.17.0.1:64100/bridge")),
        # настройка, потом перевод на https (своей записи в журнале у него нет)
        (17, "web-17", "renamed", "10.0.0.17", dest("rest:https://10.0.0.10:64101/web-17")),
        # у жертвы настройка из панели с записью в журнале, взломанная нода без нее подделала адрес
        (20, "v3", "v3", "10.0.0.20", dest("rest:http://10.0.0.10:64100/v3")),
        (21, "att3", "att3", "10.0.0.21", dest("rest:http://10.0.0.10:64100/v3")),
        # адрес только из отчета на репозиторий удаленного сервера (он в архиве bk-1)
        (22, "att2", "att2", "10.0.0.22", dest("rest:http://10.0.0.10:64100/orphan")),
        # адрес только из отчета на имя другого сервера панели (у того бэкап не настроен)
        (24, "quiet", "quiet.example.com", "10.0.0.24", {}),
        (25, "att4", "att4", "10.0.0.25", dest("rest:http://10.0.0.10:64100/quiet.example.com")),
    ]
    srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("name", sa.String),
                   sa.column("hostname", sa.String), sa.column("agent_ip", sa.String),
                   sa.column("last_report", sa.JSON), sa.column("backup_repo_archive", sa.JSON))
    for sid, name, host, ip, rep in servers:
        arch = {"orphan": {"by": "admin", "at": "2026-10-01T00:00:00+00:00"}} if sid == 10 else None
        conn.execute(sa.insert(srv).values(id=sid, name=name, hostname=host, agent_ip=ip, last_report=rep,
                                           backup_repo_archive=arch))
    jobs = sa.table("backup_setup_jobs", sa.column("id", sa.Integer), sa.column("server_id", sa.Integer),
                    sa.column("backup_server_id", sa.Integer), sa.column("status", sa.String),
                    sa.column("created_at", sa.DateTime(timezone=True)))
    audit = sa.table("audit_log", sa.column("ts", sa.DateTime(timezone=True)), sa.column("action", sa.String),
                     sa.column("target", sa.String), sa.column("detail", sa.Text))
    plan = [  # (сервер, сервер бэкапов, статус, имя в журнале или None, сдвиг в часах)
        (1, 10, "done", "web-1", 0), (2, 10, "error", "app", 1), (2, 10, "done", None, 2),
        (7, 10, "done", "spoof", 3), (8, 10, "error", "failed", 4), (9, 10, "done", "victim", 5),
        (12, 10, "done", "dup", 6), (13, 10, "done", "dup", 7), (14, 10, "done", "moved", 8),
        (10, 10, "done", None, 9), (17, 10, "done", "web-17", 10), (17, 10, "done", None, 34),
        (20, 10, "done", "v3", 11),
    ]
    for jid, (sid, bs, st, logged, h) in enumerate(plan, 1):
        ts = t0 + timedelta(hours=h)
        conn.execute(sa.insert(jobs).values(id=jid, server_id=sid, backup_server_id=bs, status=st, created_at=ts))
        if logged:
            conn.execute(sa.insert(audit).values(ts=ts + timedelta(seconds=1), action="backup_setup",
                                                 target=f"{logged}→bk-1 (exclude)", detail=f"srv={sid}"))
    _run(conn, "upgrade")
    got = {sid: (json.loads(v) if isinstance(v, str) else v)
           for sid, v in conn.execute(sa.text("SELECT id, backup_repo FROM servers ORDER BY id")).all()}
    assert got == {
        1: {"name": "web-1", "bs": 10}, 2: {"name": "app.example.com", "bs": 10},
        3: {"name": "ansible-node", "bs": 10}, 4: None, 5: None, 6: None, 7: None, 8: None,
        9: {"name": "victim", "bs": 10}, 10: None, 11: None, 12: None, 13: None,
        14: {"name": "moved", "bs": 11}, 15: None, 17: {"name": "web-17", "bs": 10},
        20: {"name": "v3", "bs": 10}, 21: None, 22: None, 24: None, 25: None,
    }
    _run(conn, "downgrade")
    assert "backup_repo" not in {c["name"] for c in sa.inspect(conn).get_columns("servers")}


_DDL = (
    "CREATE TABLE servers (id INTEGER PRIMARY KEY, name VARCHAR(128), hostname VARCHAR(255), "
    "external_ip VARCHAR(64), agent_ip VARCHAR(64), last_report {json}, backup_repo_archive {json})",
    "CREATE TABLE backup_setup_jobs (id INTEGER PRIMARY KEY, server_id INTEGER, backup_server_id INTEGER, "
    "status VARCHAR(16), created_at {ts})",
    "CREATE TABLE audit_log (id {pk}, ts {ts}, action VARCHAR(48), target VARCHAR(255), detail TEXT)",
)


def test_migration_pins_existing_backups():
    eng = sa.create_engine("sqlite://")
    with eng.begin() as conn:
        for q in _DDL:
            conn.execute(sa.text(q.format(json="JSON", ts="DATETIME", pk="INTEGER PRIMARY KEY")))
        _check(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            # своя схема: таблицы тестов панели в этой базе не трогаются
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0157 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0157")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0157")
            for q in _DDL:
                await conn.exec_driver_sql(q.format(json="json", ts="timestamptz", pk="serial PRIMARY KEY"))
            await conn.run_sync(_check)
            await conn.exec_driver_sql("DROP SCHEMA mig0157 CASCADE")
    finally:
        await eng.dispose()


# Клиента настраивают заново, а шаг на нем не прошел: сервер бэкапов уже ждет новый пароль, и прежний
# бэкап клиента получал 401, пока настройку не повторят

OLD_LOGIN, OLD_REPO = secrets.token_hex(12), secrets.token_hex(12)


def _creds(login=OLD_LOGIN, host="192.0.2.50", name="n1"):
    """ответ клиента на get_creds: его env, как он есть"""
    lines = {"repo_url": f"rest:http://{name}:{login}@{host}:64100/{name}", "repo_password": OLD_REPO}
    return True, base64.b64encode("".join(f"{k}={v}\n" for k, v in lines.items()).encode()).decode()


async def _setup_again(client, auth_headers, started, monkeypatch, creds, step=(False, "disk is full")):
    bs = await _bsrv(client, auth_headers)
    sid = await _node(client, auth_headers, "n1", "n1")
    await _set(client, sid, backup_repo={"name": "n1", "bs": bs})
    await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs}, headers=auth_headers)
    if callable(creds):
        creds = creds(started[-1])
    old = base64.b64encode(OLD_REPO.encode()).decode()
    job, sent = await _orchestrate(client, started[-1], {
        "provision_client": (True, f"OK existing n1\nREPOPASS_B64={old}"), "provision": step, "get_creds": creds},
        monkeypatch)
    assert job.status == "error" and job.message.startswith("не удалось настроить бэкап на клиенте")
    for value in (OLD_LOGIN, OLD_REPO, old, started[-1]["hpass"]):
        assert value not in f"{job.steps} {job.message}"
    return bs, job, sent, started[-1]


async def test_failed_setup_gives_the_old_password_back(client, auth_headers, started, monkeypatch):
    bs, job, sent, params = await _setup_again(client, auth_headers, started, monkeypatch, _creds())
    assert [a for _, a, _ in sent] == ["provision_client", "provision", "get_creds", "provision_client"]
    where, _, back = sent[-1]
    assert where == bs and back["hpass"] == OLD_LOGIN and back["name"] == "n1"
    assert back == {**sent[0][2], "hpass": OLD_LOGIN, "repopass": OLD_REPO}
    assert sent[0][2]["hpass"] == params["hpass"] != OLD_LOGIN
    assert job.message.endswith("Прежний бэкап клиента продолжает работать")


@pytest.mark.parametrize("creds,told", [
    (lambda p: _creds(login=p["hpass"]), ""),  # новый пароль уже записан
    (_creds(name="other"), ""),  # другой репозиторий
    ((False, "env not found (the backup was not configured by this panel)"), ""),  # возвращать нечего
    ((False, "таймаут ожидания агента"), "Сервер бэкапов уже ждет новый пароль"),
    ((True, "not base64"), "Сервер бэкапов уже ждет новый пароль"),
])
async def test_failed_setup_does_not_return_what_was_not_there(client, auth_headers, started, monkeypatch, creds, told):
    _, job, sent, _ = await _setup_again(client, auth_headers, started, monkeypatch, creds)
    assert [a for _, a, _ in sent] == ["provision_client", "provision", "get_creds"]
    assert (told in job.message) if told else job.message == "не удалось настроить бэкап на клиенте"


async def test_failed_setup_after_the_backup_server_moved(client, auth_headers, started, monkeypatch):
    """У того же сервера бэкапов сменился адрес: прежний пароль не возвращался, и панель об этом молчала"""
    _, job, sent, _ = await _setup_again(client, auth_headers, started, monkeypatch, _creds(host="192.0.2.99"))
    assert [a for _, a, _ in sent] == ["provision_client", "provision", "get_creds", "provision_client"]
    assert sent[-1][2]["hpass"] == OLD_LOGIN
    assert "бэкап идет на 192.0.2.99" in job.message and "повторите настройку" in job.message
    assert "продолжает работать" not in job.message


async def test_failed_first_setup_has_nothing_to_return(client, auth_headers, started, monkeypatch):
    """Новый репозиторий: прежнего пароля у него не было, о нем и говорить нечего"""
    bs = await _bsrv(client, auth_headers)
    sid = await _node(client, auth_headers, "n5", "n5")
    await client.post(f"/api/servers/{sid}/backup/setup", json=BODY | {"backup_server_id": bs}, headers=auth_headers)
    assert started[-1]["create_only"]
    for why in ("disk is full", "таймаут ожидания агента"):
        job, sent = await _orchestrate(client, dict(started[-1]), {
            "provision_new": (True, "OK provisioned n5"), "provision": (False, why)}, monkeypatch)
        assert job.message == "не удалось настроить бэкап на клиенте"
        assert [a for _, a, _ in sent] == ["provision_new", "provision"]


async def test_setup_that_timed_out_may_still_finish_on_the_client(client, auth_headers, started, monkeypatch):
    _, job, sent, _ = await _setup_again(client, auth_headers, started, monkeypatch, _creds(),
                                         (False, "таймаут ожидания агента"))
    assert [a for _, a, _ in sent] == ["provision_client", "provision"]
    assert "сервер бэкапов уже ждет новый пароль" in job.message
