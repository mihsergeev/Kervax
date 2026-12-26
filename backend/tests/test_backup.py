import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import OperationalError

from app import backup, config
from app.models import Server

pytestmark = pytest.mark.pg


def _open(sealed: dict) -> dict:
    return backup.unseal(sealed, config.get_settings())


async def test_backup_export_restore_roundtrip(
    client: httpx.AsyncClient, auth_headers
):
    # создаём монитор и сервер
    r = await client.post(
        "/api/checks",
        json={"name": "m1", "type": "http", "target": "https://ex.com"},
        headers=auth_headers,
    )
    assert r.status_code in (200, 201)
    r = await client.post("/api/servers", json={"name": "s1"}, headers=auth_headers)
    assert r.status_code == 201

    # экспорт: есть монитор, метрик НЕТ
    r = await client.get("/api/backup/export", headers=auth_headers)
    assert r.status_code == 200
    sealed = r.json()
    # файл зашифрован: снаружи только то, по чему его узнают
    assert sealed["app"] == "kervax" and "tables" not in sealed
    assert "ex.com" not in json.dumps(sealed)
    data = _open(sealed)
    assert data["app"] == "kervax"
    assert any(c["name"] == "m1" for c in data["tables"]["checks"])
    assert any(s["name"] == "s1" for s in data["tables"]["servers"])
    assert "server_metrics" not in data["tables"]
    assert "check_samples" not in data["tables"]

    # удаляем все мониторы
    ov = (await client.get("/api/checks/overview", headers=auth_headers)).json()
    for c in ov["checks"]:
        await client.delete(f"/api/checks/{c['id']}", headers=auth_headers)
    ov = (await client.get("/api/checks/overview", headers=auth_headers)).json()
    assert ov["total"] == 0

    # восстановление зашифрованного файла возвращает монитор
    r = await client.post("/api/backup/restore", json=sealed, headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["restored"]["checks"] >= 1

    ov = (await client.get("/api/checks/overview", headers=auth_headers)).json()
    assert any(c["name"] == "m1" for c in ov["checks"])


async def test_backup_restore_advances_ids_after_restoring_rows(client, auth_headers):
    for n in range(2):
        response = await client.post(
            "/api/checks",
            json={"name": f"site-{n}", "type": "http", "target": f"https://site-{n}.example.com"},
            headers=auth_headers,
        )
        assert response.status_code == 201

    sealed = (await client.get("/api/backup/export", headers=auth_headers)).json()
    restored_ids = {row["id"] for row in _open(sealed)["tables"]["checks"]}
    for n in range(2):
        response = await client.post("/api/backup/restore", json=sealed, headers=auth_headers)
        assert response.status_code == 200
        response = await client.post(
            "/api/checks",
            json={"name": f"new-{n}", "type": "http", "target": f"https://new-{n}.example.com"},
            headers=auth_headers,
        )
        assert response.status_code == 201
        assert response.json()["id"] > max(restored_ids)


async def test_backup_keeps_links_windows_hidden_domains_and_old_files_do_not_wipe_them(
    client: httpx.AsyncClient, auth_headers
):
    r = await client.post(
        "/api/checks/discovered/ignore", json={"domains": ["dev.example.com"]}, headers=auth_headers
    )
    assert r.status_code == 200

    # окно видит, что войдет в бэкап, и что автобэкап еще не делался
    r = await client.get("/api/backup/overview", headers=auth_headers)
    assert r.status_code == 200
    ov = r.json()
    parts = {p["key"]: p["rows"] for p in ov["parts"]}
    assert parts["ignored_domains"] == 1
    assert {"server_links", "maintenance_windows", "backup_vault"} <= parts.keys()
    assert ov["last_auto"] is None and ov["files"] == [] and ov["total_bytes"] == 0
    assert ov["next_auto"] is not None  # включен по умолчанию: на ближайшем проходе

    data = _open((await client.get("/api/backup/export", headers=auth_headers)).json())
    assert [d["domain"] for d in data["tables"]["ignored_domains"]] == ["dev.example.com"]
    for k in ("server_links", "maintenance_windows", "backup_vault"):
        assert k in data["tables"]

    # файл старой версии без этих таблиц: скрытые домены остаются как есть
    old = {**data, "tables": {k: v for k, v in data["tables"].items() if k != "ignored_domains"}}
    r = await client.post("/api/backup/restore", json=old, headers=auth_headers)
    assert r.status_code == 200 and "ignored_domains" not in r.json()["restored"]
    again = _open((await client.get("/api/backup/export", headers=auth_headers)).json())
    assert len(again["tables"]["ignored_domains"]) == 1

    # а свежий файл возвращает их из бэкапа
    await client.post(
        "/api/checks/discovered/ignore",
        json={"domains": ["dev.example.com"], "ignore": False},
        headers=auth_headers,
    )
    r = await client.post("/api/backup/restore", json=data, headers=auth_headers)
    assert r.json()["restored"]["ignored_domains"] == 1

    # сделанный сейчас бэкап виден в окне с размером и следующим сроком
    r = await client.post("/api/backup/run", headers=auth_headers)
    assert r.status_code == 200
    ov = (await client.get("/api/backup/overview", headers=auth_headers)).json()
    assert len(ov["files"]) == 1 and ov["total_bytes"] == ov["files"][0]["size"] > 0


async def test_backup_file_on_disk_is_sealed_and_written_whole(
    client: httpx.AsyncClient, auth_headers
):
    await client.post(
        "/api/checks",
        json={"name": "m1", "type": "http", "target": "https://ex.com", "auth_pass": "fakepass"},
        headers=auth_headers,
    )
    name = (await client.post("/api/backup/run", headers=auth_headers)).json()["name"]
    d = backup.backups_dir(config.get_settings())
    import os

    # временный файл после записи не остается
    assert os.listdir(d) == [name]
    raw = open(os.path.join(d, name), encoding="utf-8").read()
    assert "fakepass" not in raw and "ex.com" not in raw
    # файл с диска восстанавливается тем же путем, что и выгрузка
    f = (await client.get(f"/api/backup/file/{name}", headers=auth_headers)).json()
    r = await client.post("/api/backup/restore", json=f, headers=auth_headers)
    assert r.status_code == 200 and r.json()["restored"]["checks"] == 1


async def test_backup_from_another_panel_needs_its_key(
    client: httpx.AsyncClient, auth_headers, monkeypatch
):
    sealed = (await client.get("/api/backup/export", headers=auth_headers)).json()
    # другая панель: свой JWT-секрет, файл не открывается, ответ говорит, что вписать
    monkeypatch.setenv("KERVAX_JWT_SECRET", "other-secret-0123456789abcdef0123456789abcd")
    config.get_settings.cache_clear()
    login = await client.post(
        "/api/auth/login", json={"username": "admin", "password": "testpass-2026"}
    )
    hdr = {"Authorization": f"Bearer {login.json()['access_token']}"}
    r = await client.post("/api/backup/restore", json=sealed, headers=hdr)
    assert r.status_code == 400 and "KERVAX_BACKUP_KEY" in r.json()["detail"]
    with pytest.raises(ValueError, match="KERVAX_BACKUP_KEY"):
        _open(sealed)
    # ключ старой панели в KERVAX_BACKUP_KEY - файл открывается
    monkeypatch.setenv("KERVAX_BACKUP_KEY", "test-secret-0123456789abcdef0123456789abcdef")
    config.get_settings.cache_clear()
    assert _open(sealed)["app"] == "kervax"


def test_backup_key_set_later_still_opens_old_files(monkeypatch):
    monkeypatch.setenv("KERVAX_JWT_SECRET", "jwt-0123456789abcdef0123456789abcdef01")
    config.get_settings.cache_clear()
    old = backup.seal({"app": "kervax", "tables": {}}, config.get_settings())
    monkeypatch.setenv("KERVAX_BACKUP_KEY", "backup-key-0123456789abcdef0123456789")
    config.get_settings.cache_clear()
    new = backup.seal({"app": "kervax", "tables": {}}, config.get_settings())
    assert new["encrypted"]["key_id"] != old["encrypted"]["key_id"]
    assert _open(old)["app"] == _open(new)["app"] == "kervax"
    # испорченный файл - понятная ошибка, а не 500
    bad = {**new, "encrypted": {**new["encrypted"], "data": "AAAA"}}
    with pytest.raises(ValueError):
        _open(bad)
    config.get_settings.cache_clear()


async def test_backup_restore_rejects_foreign_file(
    client: httpx.AsyncClient, auth_headers
):
    r = await client.post(
        "/api/backup/restore", json={"foo": "bar"}, headers=auth_headers
    )
    assert r.status_code == 400


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _report(client, token: str) -> int:
    r = await client.post("/api/agent/report", json={"agent_version": "2.9"}, headers=_bearer(token))
    return r.status_code


async def _server_row(client, sid: int) -> Server:
    async with client._transport.app.state.session_factory() as session:
        return await session.get(Server, sid)


async def test_restore_keeps_current_access_of_existing_records(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "node-a.example.test"}, headers=auth_headers)
    sid, old_agent = r.json()["server"]["id"], r.json()["token"]
    r = await client.post("/api/checks", json={"name": "nightly", "type": "push", "target": "push",
                                               "push_period": 3600}, headers=auth_headers)
    cid, old_push = r.json()["id"], r.json()["push_token"]
    old_ansible = (await client.post("/api/settings/ansible", headers=auth_headers)).json()["token"]
    async with client._transport.app.state.session_factory() as session:
        await session.execute(update(Server).where(Server.id == sid).values(
            relay_user="relay", relay_password="old-relay-secret-example"))
        await session.commit()
    sealed = (await client.get("/api/backup/export", headers=auth_headers)).json()

    # после бэкапа все доступы перевыпустили, а сервер переименовали
    new_agent = (await client.post(f"/api/servers/{sid}/rotate", headers=auth_headers)).json()["token"]
    new_push = (await client.post(f"/api/checks/{cid}/push-token", headers=auth_headers)).json()["push_token"]
    new_ansible = (await client.post("/api/settings/ansible", headers=auth_headers)).json()["token"]
    async with client._transport.app.state.session_factory() as session:
        await session.execute(update(Server).where(Server.id == sid).values(
            name="node-b.example.test", relay_password="new-relay-secret-example"))
        await session.commit()
    current_hash = (await _server_row(client, sid)).token_hash

    r = await client.post("/api/backup/restore", json=sealed, headers=auth_headers)
    assert r.status_code == 200

    server = await _server_row(client, sid)
    # конфигурация из файла, доступы текущие
    assert server.name == "node-a.example.test"
    assert server.token_hash == current_hash and server.relay_password == "new-relay-secret-example"
    assert await _report(client, old_agent) == 401
    assert await _report(client, new_agent) == 200
    assert (await client.post(f"/api/agent/push/{old_push}")).status_code == 404
    assert (await client.post(f"/api/agent/push/{new_push}")).status_code == 200
    assert (await client.get("/api/ansible/servers", headers=_bearer(old_ansible))).status_code == 401
    assert (await client.get("/api/ansible/servers", headers=_bearer(new_ansible))).status_code == 200

    # отозванный доступ ansible тоже не возвращается
    assert (await client.delete("/api/settings/ansible", headers=auth_headers)).status_code == 204
    assert (await client.post("/api/backup/restore", json=sealed, headers=auth_headers)).status_code == 200
    assert (await client.get("/api/ansible/servers", headers=_bearer(old_ansible))).status_code == 401


async def test_restore_does_not_give_a_reused_id_the_access_of_another_record(client, auth_headers):
    await client.post("/api/servers", json={"name": "keep.example.test"}, headers=auth_headers)
    without_a = (await client.get("/api/backup/export", headers=auth_headers)).json()
    r = await client.post("/api/servers", json={"name": "a.example.test"}, headers=auth_headers)
    a_id, a_token = r.json()["server"]["id"], r.json()["token"]
    async with client._transport.app.state.session_factory() as session:
        # сервер A заведен задолго до бэкапа (SQLite хранит время создания с точностью до секунды)
        await session.execute(update(Server).where(Server.id == a_id).values(
            created_at=datetime.now(timezone.utc) - timedelta(days=1)))
        await session.commit()
    with_a = (await client.get("/api/backup/export", headers=auth_headers)).json()

    # бэкап без A удаляет его; id A достается новому серверу C: в SQLite max(id)+1, на PostgreSQL
    # restore ставит sequence на max(id)+1
    assert (await client.post("/api/backup/restore", json=without_a, headers=auth_headers)).status_code == 200
    r = await client.post("/api/servers", json={"name": "c.example.test"}, headers=auth_headers)
    assert r.json()["server"]["id"] == a_id
    c_token = r.json()["token"]
    assert await _report(client, c_token) == 200

    # вернули бэкап с A: токен C не переходит к A, у A токен из файла
    assert (await client.post("/api/backup/restore", json=with_a, headers=auth_headers)).status_code == 200
    assert (await _server_row(client, a_id)).name == "a.example.test"
    assert await _report(client, c_token) == 401
    assert await _report(client, a_token) == 200


async def test_sqlite_restore_reads_current_access_under_its_write_lock(client, auth_headers, monkeypatch):
    factory = client._transport.app.state.session_factory
    async with factory() as session:
        if session.get_bind().dialect.name != "sqlite":
            pytest.skip("на PostgreSQL снимок берется под LOCK TABLE")
    await client.post("/api/servers", json={"name": "node.example.test"}, headers=auth_headers)
    sealed = (await client.get("/api/backup/export", headers=auth_headers)).json()
    original = backup._current_access
    outcome = []

    async def rotate_during_snapshot(session, model):
        # перевыпуск токена из другого соединения в момент снимка должен ждать конца restore
        async with factory() as other:
            await other.execute(text("PRAGMA busy_timeout = 0"))
            try:
                await other.execute(update(Server).values(token_hash="rotated-in-between"))
                await other.commit()
                outcome.append("written")
            except OperationalError as e:
                outcome.append("locked" if "locked" in str(e) else str(e))
        return await original(session, model)

    monkeypatch.setattr(backup, "_current_access", rotate_during_snapshot)
    r = await client.post("/api/backup/restore", json=sealed, headers=auth_headers)
    assert r.status_code == 200
    assert outcome and set(outcome) == {"locked"}


async def test_backup_config_roundtrip(client: httpx.AsyncClient, auth_headers):
    r = await client.put(
        "/api/backup/config",
        json={"interval_hours": 12, "keep": 30},
        headers=auth_headers,
    )
    assert r.status_code == 200 and r.json() == {"interval_hours": 12, "keep": 30}
    r = await client.get("/api/backup/config", headers=auth_headers)
    assert r.json()["interval_hours"] == 12

def test_rotation_overflow_needs_time_and_zero_removals():
    """Мёртвую ротацию видно на вторые сутки: снапшотов больше политики, удалений нет.

    Возраст старейшего снапшота при keep-monthly 6 терпит 231 день — за это время диск
    активного бэкап-сервера кончится дважды. Но переполнение САМО ПО СЕБЕ законно:
    forget группирует по host+tags, и репозиторий с двумя клиентами держит два
    комплекта. Отличает мёртвую ротацию именно ноль удалений.
    """
    from datetime import datetime, timedelta, timezone

    from app import collector

    now = datetime.now(timezone.utc)
    bsrv = {"repos": [
        # ротация встала: снапшотов втрое больше политики и ничего не уходит
        {"name": "мертвый", "snapshots": 42, "keep_daily": 7, "keep_weekly": 4,
         "keep_monthly": 6, "rotation_removed": 0},
        # переполнен, но прогоны что-то удаляют — это просто несколько групп
        {"name": "многогруппный", "snapshots": 34, "keep_daily": 7, "keep_weekly": 4,
         "keep_monthly": 6, "rotation_removed": 5},
        # политики нет — судить не о чем
        {"name": "без-политики", "snapshots": 99, "rotation_removed": 0},
    ]}

    out, seen = collector.rotation_overflow(bsrv, {}, now)
    assert out == [], "сработал в первый же тик — единичный лок дал бы ложную тревогу"
    assert set(seen) == {"мертвый"}, seen

    old = {"мертвый": (now - timedelta(days=4)).isoformat()}
    out, seen = collector.rotation_overflow(bsrv, old, now)
    assert len(out) == 1 and out[0].startswith("мертвый")
    assert "42" in out[0] and "17" in out[0], "в тексте нет ни числа снапшотов, ни политики"

    # ротация ожила — отметка уходит, алерта нет
    bsrv["repos"][0]["rotation_removed"] = 11
    out, seen = collector.rotation_overflow(bsrv, old, now)
    assert out == [] and seen == {}


def test_lock_alert_waits_a_day_and_counts_from_the_oldest_stale_lock():
    """Висячий лок моложе суток снимут сами чистка и клиент (restic unlock перед работой).
    Старше суток - ежедневная чистка на нем уже споткнулась: на backup-a старый общий
    скрипт unlock не делал, и ротация app-a стояла 23 дня."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    bsrv = {"repos": [
        {"name": "idet-bekap", "valid": True, "locked": True, "lock_ts": ts - 120},
        {"name": "vchera-upal", "valid": True, "locked": True, "lock_ts": ts - 5 * 3600},
        {"name": "stoit", "valid": True, "locked": True, "lock_ts": ts - 3 * 86400 - 60},
        {"name": "zaglushen", "valid": True, "locked": True, "lock_ts": ts - 9 * 86400},
        {"name": "bez-vremeni", "valid": True, "locked": True, "lock_ts": 0},
    ]}
    assert collector.long_locked_repos(bsrv, {"zaglushen"}, now) == [("stoit", 3)]
    # лок без времени (очень старый helper) остается в общем алерте: его возраст не узнать
    assert collector._backup_problem_repos(bsrv, set(), now) == ["bez-vremeni"]
    assert collector._backup_repo_reason(bsrv["repos"][4], now) == "залочен"


def test_repo_alert_says_why():
    from datetime import datetime, timezone

    from app import collector

    now = datetime.now(timezone.utc)
    assert collector._backup_repo_reason({"valid": False}, now) == "нет config"
    old = {"valid": True, "last_activity": now.timestamp() - 5 * 86400 - 60}
    assert collector._backup_repo_reason(old, now) == "нет новых бэкапов 5 дн"
    assert collector._backup_repo_reason({"valid": True, "last_activity": now.timestamp()}, now) == ""


def test_rotation_overflow_sees_removals_without_prune_metrics():
    """Репозиторий чистит старый общий скрипт: метрик удалений нет, раньше он не проверялся
    вовсе. Удаления видит helper по пропавшим файлам снапшотов."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    repo = {"name": "legacy", "snapshots": 30, "keep_daily": 7, "keep_weekly": 4,
            "keep_monthly": 6, "rotation_removed": -1, "last_activity": ts - 3600}
    bsrv = {"repos": [repo]}

    def extra(removed_ts, seen_since):
        return {"repos": {"legacy": {"cleaner": "legacy", "removed_ts": removed_ts,
                                     "seen_since": seen_since}}}

    # helper старый - судить не по чему
    assert collector.rotation_overflow(bsrv, {}, now)[0] == []
    # удаляли вчера: ротация живая, просто несколько групп
    assert collector.rotation_overflow(bsrv, {}, now, extra(ts - 86400, ts - 30 * 86400))[0] == []
    # смотрим неделю, удалений не было ни одного
    out, _ = collector.rotation_overflow(bsrv, {}, now, extra(0, ts - 7 * 86400))
    assert len(out) == 1 and "удалений нет 7 дн" in out[0] and "17" in out[0], out
    # бэкапы перестали приходить: удалять нечего, это уже алерт backup_repo
    repo["last_activity"] = ts - 4 * 86400
    assert collector.rotation_overflow(bsrv, {}, now, extra(0, ts - 7 * 86400))[0] == []


def test_backup_server_extra_must_be_fresh():
    from datetime import datetime, timezone

    from app import collector

    ts = datetime.now(timezone.utc).timestamp()
    block = {"v": 1, "ts": ts - 60, "repos": {"a": {"cleaner": "legacy"}}}
    rep = {"clock_unix": ts, "extras": {"backup-server": block}}
    assert collector.bsrv_extra(rep) == block
    rep["extras"]["backup-server"] = dict(block, ts=ts - 3600)
    assert collector.bsrv_extra(rep) == {}
    rep["extras"]["backup-server"] = dict(block, v=2)
    assert collector.bsrv_extra(rep) == {}


def test_rotation_age_trusts_the_policy_when_it_can_keep_everything():
    """keep-daily считает дни с бэкапами, а не календарные. app-d бэкапится раз в
    месяц-другой: 7 снапшотов за 15 месяцев, все семь законно держит --keep-daily 7, хотя
    старейшему 458 дней. А у vpn-c 28 снапшотов: текущая группа обрезается по
    политике, а старая (сменился хост или пути) застыла в 2024 году и не уйдет никогда."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    pol = {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6}
    sparse = dict(pol, name="app-d", snapshots=7, oldest_snapshot=ts - 458 * 86400)
    orphan = dict(pol, name="vpn-c", snapshots=28, oldest_snapshot=ts - 859 * 86400,
                  rotation_removed=-1)
    bsrv = {"repos": [sparse, orphan]}
    out = collector.rotation_stale_repos(bsrv, now)
    assert out == ["vpn-c (старейшему снапшоту 859 дн. при политике до 231)"], out
    # чистка при этом идет: подсказываем, что это старая группа, а не вставшая ротация
    extra = {"repos": {"vpn-c": {"cleaner": "legacy", "removed_ts": ts - 3600,
                                         "seen_since": ts - 86400}}}
    out = collector.rotation_stale_repos(bsrv, now, extra)
    assert len(out) == 1 and "старую группу" in out[0], out


def test_backup_clients_without_an_agent_are_found_by_name():
    """Репозиторий назван по клиенту, и клиента ищем среди нод панели: по имени, hostname и
    имени машины из отчета агента. Устаревшие (клиента, похоже, уже нет) и заглушенные не в счет."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app import collector

    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    nodes = [
        SimpleNamespace(name="stats-a", hostname="", enabled=True, last_report={}),
        SimpleNamespace(name="db", hostname="", enabled=True, last_report={"hostname": "db-dev1.example"}),
        SimpleNamespace(name="node-old", hostname="", enabled=False, last_report={}),
    ]
    names = collector.panel_server_names(nodes)
    bs = {"repos": [
        {"name": "stats-a", "last_activity": ts - 3600},
        {"name": "db-dev1", "last_activity": ts - 3600},     # по имени машины из отчета
        {"name": "app-a", "last_activity": ts - 3600},    # агента нет
        {"name": "node-old", "last_activity": ts - 3600},        # сервер в панели выключен
        {"name": "zaglushen", "last_activity": ts - 3600},
        {"name": "davno-net", "last_activity": ts - 9 * 86400},  # клиента уже нет
    ]}
    assert collector.backup_unmonitored(bs, {"zaglushen"}, names, now) == ["app-a", "node-old"]


async def test_new_backup_client_without_an_agent_alerts_once(tmp_path, monkeypatch):
    """Клиенты, которые уже писали на сервер, когда проверка появилась, запоминаются молча:
    иначе первое сообщение было бы на 60 строк. Алерт приходит про нового и один раз."""
    from datetime import datetime, timedelta, timezone

    from app import collector
    from app.config import Settings
    from app.db import Base, create_engine_and_factory
    from app.models import Server

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'u.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    now = datetime.now(timezone.utc)
    ts = now.timestamp()

    def report(*names):
        return {"cpu_percent": 5, "backup_server": {"present": True, "running": True, "repos": [
            {"name": n, "valid": True, "snapshots": 5, "last_activity": ts - 600} for n in names]}}

    async with factory() as s:
        s.add(Server(name="backup-01", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, last_report=report("stats-a", "app-a"),
                     cpu_alert_percent=0, mem_alert_percent=0, disk_alert_percent=0))
        s.add(Server(name="stats-a", token_hash="y", enabled=True, backup_not_required=True,
                     last_seen=now, last_report={"cpu_percent": 5},
                     cpu_alert_percent=0, mem_alert_percent=0, disk_alert_percent=0))
        await s.commit()

    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    assert not [x for x in sent if "без агента" in x]  # app-a был и раньше

    async with factory() as s:
        bsrv = (await s.scalars(collector.select(Server).where(Server.name == "backup-01"))).first()
        bsrv.last_report = report("stats-a", "app-a", "node-new")
        await s.commit()
    await collector.evaluate_servers(factory, settings, now + timedelta(seconds=30))
    from app.alerts import full_text
    hits = [x for x in sent if "без агента" in x]
    assert len(hits) == 1 and "node-new" in hits[0] and "app-a" not in full_text(hits[0]), sent
    assert hits[0] == "⚠️💾 backup-01\n<b>Бэкап пишет нода без агента</b>\nnode-new", hits[0]
    await collector.evaluate_servers(factory, settings, now + timedelta(seconds=60))
    assert len([x for x in sent if "без агента" in x]) == 1  # не повторяется
    await engine.dispose()


def test_home_page_rotation_matches_the_alert():
    """"Что сломано" на главной берет ротацию теми же правилами, что и алерт: старая группа
    vpn-c там видна, заглушенный репозиторий - нет."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app import collector

    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    pol = {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6}
    s = SimpleNamespace(
        last_report={"backup_server": {"present": True, "repos": [
            dict(pol, name="vpn-c", snapshots=28, oldest_snapshot=ts - 859 * 86400),
            dict(pol, name="zaglushen", snapshots=28, oldest_snapshot=ts - 900 * 86400),
        ]}},
        alert_state={}, backup_repo_mutes=["zaglushen"],
    )
    assert collector.backup_rotation_items(s, now) == ["vpn-c (старейшему снапшоту 859 дн. при политике до 231)"]


def test_failed_integrity_checks():
    """Недельная проверка нашего prune-скрипта: алертим, только если последняя проверка свежая и
    не прошла. Еще не было (-1) и прошедшие давно (скрипт, похоже, не запускается) не в счет."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    bs = {"repos": [{"name": n} for n in ("broken", "ok", "new", "old", "muted")]}
    extra = {"repos": {
        "broken": {"check_ts": ts - 3600, "check_ok": 0},
        "ok": {"check_ts": ts - 3600, "check_ok": 1},
        "new": {"check_ts": ts - 3600, "check_ok": -1},
        "old": {"check_ts": ts - 30 * 86400, "check_ok": 0},
        "muted": {"check_ts": ts - 3600, "check_ok": 0},
    }}
    assert collector.failed_checks(bs, extra, {"muted"}, now) == ["broken"]
    # архив хранится как есть: в списке репозиториев его нет, и плитка не должна считать беду,
    # которую негде увидеть
    assert collector.failed_checks(bs, extra, {"muted"}, now, {"broken": {"why": "сервера нет"}}) == []


def test_backup_server_old_restic():
    """restic самого сервера бэкапов сравниваем с целью из того же блока helper'а, по числам."""
    from datetime import datetime, timezone

    from app import collector

    ts = datetime.now(timezone.utc).timestamp()

    def rep(cur, want="0.19.1", age=60):
        return {"clock_unix": ts, "extras": {"backup-server": {
            "v": 1, "ts": ts - age, "restic": cur, "restic_target": want, "repos": {}}}}

    assert collector.bsrv_restic_old(rep("0.14.0")) == "0.14.0"
    assert collector.bsrv_restic_old(rep("0.9.6")) == "0.9.6"  # не строками: "0.9" > "0.1"
    assert collector.bsrv_restic_old(rep("0.19.1")) == ""
    assert collector.bsrv_restic_old(rep("0.20.0")) == ""
    assert collector.bsrv_restic_old(rep("")) == ""  # helper не нашел restic
    assert collector.bsrv_restic_old(rep("0.14.0", want="")) == ""
    assert collector.bsrv_restic_old(rep("0.14.0", age=3600)) == ""  # helper встал
    assert collector.bsrv_restic_old({}) == ""


async def test_old_restic_on_backup_server_goes_to_server_field_and_ansible(client, auth_headers):
    import time

    r = await client.post("/api/servers", json={"name": "bsrv"}, headers=auth_headers)
    token = r.json()["token"]
    now = int(time.time())
    rep = {"hostname": "bsrv", "os": "Debian", "agent_version": "2.23", "cpu_percent": 5,
           "mem_used": 1, "mem_total": 2, "clock_unix": now,
           "extras": {"backup-server": {"v": 1, "ts": now - 30, "restic": "0.14.0",
                                        "restic_target": "0.19.1", "legacy": None, "repos": {}}}}
    r = await client.post("/api/agent/report", json=rep, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    srv = [x for x in (await client.get("/api/servers", headers=auth_headers)).json() if x["name"] == "bsrv"][0]
    assert srv["bsrv_restic_old"] == "0.14.0"
    r = await client.post("/api/settings/ansible", headers=auth_headers)
    atok = r.json()["token"]
    rows = {x["name"]: x for x in (await client.get(
        "/api/ansible/servers", headers={"Authorization": f"Bearer {atok}"})).json()["servers"]}
    assert rows["bsrv"]["issues"] == ["restic_old"]


def test_backup_cadence_from_the_head_of_the_snapshot_list():
    """Ритм - по самым свежим интервалам, пока они сходятся с самым новым: глубже снапшоты
    проредила политика хранения, и интервалы там длиннее настоящих."""
    from app import collector

    h = 3600
    t0 = 1_800_000_000
    daily = [t0 - i * 24 * h for i in range(8)]
    # как на серверах: после 7 суточных идут 72 и 168 часов
    assert collector.backup_cadence(daily + [daily[-1] - 72 * h, daily[-1] - 240 * h]) == 24 * h
    assert collector.backup_cadence([t0 - i * h for i in range(6)]) == h
    # снапшоты одного прогона (файлы и дампы отдельно) - один бэкап
    assert collector.backup_cadence([t0, t0 - 60, t0 - 24 * h, t0 - 24 * h - 90, t0 - 48 * h]) == 24 * h
    # keep-daily 2: один суточный интервал, дальше недельные - ритм не ясен, а не "раз в неделю"
    assert collector.backup_cadence([t0, t0 - 24 * h, t0 - 192 * h, t0 - 360 * h]) == 0
    # ручной бэкап посреди дня: пока он в голове, ритм не ясен (лучше 3 дня, чем ложный алерт)
    assert collector.backup_cadence([t0, t0 - 2 * h, t0 - 24 * h, t0 - 48 * h]) == 0
    # app-d: редкие и неровные бэкапы
    assert collector.backup_cadence([t0, t0 - 153 * h, t0 - 6549 * h, t0 - 8066 * h]) == 0
    assert collector.backup_cadence([t0]) == 0 and collector.backup_cadence(None) == 0


def test_late_backup_of_a_client_without_an_agent():
    """С известным ритмом клиент без агента опаздывает через интервал и четверть его; у клиента
    с агентом порог не короче прежних 3 дней, а у недельного бэкапа он шире."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)
    ts = now.timestamp()
    h = 3600

    def repo(age_h):
        return {"name": "web-01", "valid": True, "last_activity": ts - age_h * h}

    daily, weekly = 24 * h, 168 * h
    assert collector._backup_repo_reason(repo(29), now, daily, monitored=False) == ""
    assert collector._backup_repo_reason(repo(31), now, daily, monitored=False) == \
        "бэкап опоздал: обычно раз в сутки, последний 31 ч назад"
    assert collector._backup_repo_reason(repo(31), now, daily, monitored=True) == ""
    assert collector._backup_repo_reason(repo(80), now, daily, monitored=True).startswith("бэкап опоздал")
    # недельный: 4 дня - не устарел (раньше был алерт через 3 дня), 9 дней - опоздал
    assert collector._backup_repo_reason(repo(96), now, weekly, monitored=True) == ""
    assert collector._backup_repo_reason(repo(216), now, weekly, monitored=False) == \
        "бэкап опоздал: обычно раз в неделю, последний 9 дн назад"
    # ритм не ясен - как раньше
    assert collector._backup_repo_reason(repo(96), now, 0, monitored=False) == "нет новых бэкапов 4 дн"
    # ритм из блока helper'а и клиент по именам нод панели
    extra = {"repos": {"web-01": {"recent": [ts - 31 * h - i * daily for i in range(5)]}}}
    assert collector.repo_reason(repo(31), now, extra, {"backup-01"}).startswith("бэкап опоздал")
    assert collector.repo_reason(repo(31), now, extra, {"web-01"}) == ""


def test_archive_is_not_a_problem_and_old_groups_are_named():
    """Архив не устаревает, не ротация и не "клиент без агента"; старая группа называется по
    хосту, а убранная в архив больше не делает ротацию встающей."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)
    ts = now.timestamp()
    d = 86400
    pol = {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6}
    gone = {"name": "vpn-b", "valid": True, "snapshots": 14, "last_activity": ts - 700 * d,
            "oldest_snapshot": ts - 900 * d, **pol}
    renamed = {"name": "vpn-a", "valid": True, "snapshots": 29, "last_activity": ts - 3600,
               "oldest_snapshot": ts - 860 * d, "rotation_removed": 1, **pol}
    bs = {"repos": [gone, renamed]}
    extra = {"repos": {"vpn-a": {"groups": {"ts": ts - 3600, "groups": [
        {"host": "server", "n": 17, "first": ts - 200 * d, "last": ts - 3600},
        {"host": "vpn-a", "n": 12, "first": ts - 860 * d, "last": ts - 856 * d},
    ]}}}}
    assert collector._backup_problem_repos(bs, set(), now) == ["vpn-b"]
    assert collector._backup_problem_repos(bs, set(), now, archive={"vpn-b": {}}) == []
    assert collector.backup_unmonitored({"repos": [renamed]}, set(), set(), now) == ["vpn-a"]
    assert collector.backup_unmonitored({"repos": [renamed]}, set(), set(), now, {"vpn-a": {}}) == []
    stale = collector.rotation_stale_repos(bs, now, extra)
    assert stale == ["vpn-a (группа vpn-a больше не бэкапится: 12 снапшотов, по 04.06.2024)"], stale
    assert collector.rotation_stale_repos(bs, now, extra, {"vpn-a|vpn-a": {}}) == []
    assert collector.rotation_stale_repos(bs, now, extra, {"vpn-a": {}}) == []
    assert [g["host"] for g in collector.old_groups(extra, None, "vpn-a", ts)] == ["vpn-a"]
    # группы старше трех суток (prune-скрипт не запускается) - не судим по ним
    stale_groups = {"repos": {"vpn-a": {"groups": dict(extra["repos"]["vpn-a"]["groups"], ts=ts - 5 * d)}}}
    assert collector.old_groups(stale_groups, None, "vpn-a", ts) == []


def test_renamed_server_is_named_as_rename():
    """Сервер переименовали: старая группа кончилась 19.07, с 20.07 те же пути бэкапятся под новым
    именем. forget группирует по хосту, и старая история не уйдет никогда - говорим, что это
    переименование, а не просто "233 дн. > 231"."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime(2026, 10, 19, 12, tzinfo=timezone.utc)
    ts = now.timestamp()
    d = 86400
    jul19 = datetime(2026, 7, 19, 3, tzinfo=timezone.utc).timestamp()
    repo = {"name": "vpn-c", "valid": True, "snapshots": 30, "last_activity": ts - 3600, "oldest_snapshot": ts - 233 * d,
            "rotation_removed": 0, "keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6}
    cur = {"host": "vpn-c", "tags": [], "paths": ["/"], "n": 14, "first": jul19 + d, "last": ts - 3600}
    old = {"host": "vpn-old", "tags": [], "paths": ["/"], "n": 15, "first": ts - 233 * d, "last": jul19}
    extra = {"repos": {"vpn-c": {"groups": {"ts": ts - 3600, "groups": [cur, old]}}}}
    assert collector.rotation_stale_repos({"repos": [repo]}, now, extra) == [
        "vpn-c (сервер переименовали из vpn-old: 15 снапшотов под старым именем, по 19.07.2026)"]
    assert collector.renamed_to([cur, old], old) == "vpn-c"
    # другие пути или перерыв больше недели - не переименование
    assert collector.renamed_to([dict(cur, paths=["/srv"]), old], old) == ""
    assert collector.renamed_to([dict(cur, first=jul19 + 9 * d), old], old) == ""
    assert collector.renamed_to([dict(cur, tags=["db"]), old], old) == ""
    # несколько старых групп: первая словами, остальные числом
    older = dict(old, host="vpn-older", n=1, last=jul19 - 30 * d)
    assert collector.old_group_text([old, older], [cur, old, older]) == (
        "сервер переименовали из vpn-old: 15 снапшотов под старым именем, по 19.07.2026, и еще старых групп: 1")
    assert collector.old_group_text([older], [cur, older]).startswith("группа vpn-older больше не бэкапится: 1 снапшот, по ")


def test_merge_group_renames_an_old_group_by_hand():
    """merge-group отдает совместимую старую группу новому имени (restic rewrite --new-host
    --forget), только старую в живую, без --apply ничего не меняет."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "agent" / "backupserver-setup.sh").read_text(encoding="utf-8")
    fn = src[src.index("cmd_merge_group() {"):]
    fn = fn[:fn.index("\n}\n")]
    rewrite = 'rewrite ${rl[@]+"${rl[@]}"} --new-host "$to" --forget "${ids[@]}"'
    assert rewrite in fn and 'len(tag_sets) != 1' in fn
    assert fn.index('"$apply" != "--apply"') < fn.index(rewrite)
    assert "7 * 86400" in fn and "nothing to merge into" in fn and 'rm -f "$GROUPS_DIR/$repo.json"' in fn
    assert 'merge-group)      shift; with_storage cmd_merge_group "$@" ;;' in src


async def test_archive_endpoint_and_late_reasons_in_the_server_list(client, auth_headers):
    import time

    r = await client.post("/api/servers", json={"name": "backup-02"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    now = int(time.time())
    h = 3600
    rep = {"hostname": "backup-02", "os": "Debian", "agent_version": "2.23", "cpu_percent": 5,
           "mem_used": 1, "mem_total": 2, "clock_unix": now,
           "backup_server": {"present": True, "running": True, "repos": [
               {"name": "gone-client", "valid": True, "snapshots": 9, "size_bytes": 1,
                "last_activity": now - 31 * h},
               {"name": "vpn-b", "valid": True, "snapshots": 14, "size_bytes": 1,
                "last_activity": now - 700 * 86400}]},
           "extras": {"backup-server": {"v": 1, "ts": now - 30, "legacy": None, "repos": {
               "gone-client": {"recent": [now - 31 * h - i * 24 * h for i in range(5)]}}}}}
    r = await client.post("/api/agent/report", json=rep, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text

    def mine(rows):
        return [x for x in rows if x["id"] == sid][0]

    srv = mine((await client.get("/api/servers", headers=auth_headers)).json())
    assert srv["bsrv_cadence"] == {"gone-client": 24 * h}
    assert srv["bsrv_repo_reasons"] == {
        "gone-client": "бэкап опоздал: обычно раз в сутки, последний 31 ч назад",
        "vpn-b": "нет новых бэкапов 700 дн"}
    r = await client.post(f"/api/servers/{sid}/backup/repo-archive", headers=auth_headers,
                          json={"repo": "vpn-b", "note": "сервера больше нет", "archived": True})
    assert r.status_code == 200, r.text
    assert r.json()["backup_repo_archive"]["vpn-b"]["note"] == "сервера больше нет"
    srv = mine((await client.get("/api/servers", headers=auth_headers)).json())
    assert list(srv["bsrv_repo_reasons"]) == ["gone-client"]
    r = await client.post(f"/api/servers/{sid}/backup/repo-archive", headers=auth_headers,
                          json={"repo": "vpn-b", "host": "old host", "archived": True})
    assert r.status_code == 422  # хост только из безопасных символов
    r = await client.post(f"/api/servers/{sid}/backup/repo-archive", headers=auth_headers,
                          json={"repo": "vpn-b", "archived": False})
    assert r.json()["backup_repo_archive"] == {}


async def test_delete_server_can_archive_selected_repositories(client, auth_headers, monkeypatch):
    from datetime import datetime, timezone

    from fastapi import HTTPException

    from app import timeline

    now = int(datetime.now(timezone.utc).timestamp())

    async def enroll(name, report=None):
        response = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
        assert response.status_code == 201, response.text
        data = response.json()
        if report:
            response = await client.post("/api/agent/report", json={
                "hostname": name, "clock_unix": now, "cpu_percent": 5, **report,
            }, headers={"Authorization": f"Bearer {data['token']}"})
            assert response.status_code == 200, response.text
        return data["server"]["id"]

    repo = {"name": "app-client", "valid": True, "snapshots": 13, "last_activity": now - 60}
    unrelated = {**repo, "name": "other-client"}
    custom = {**repo, "name": "custom-repo"}
    backup_id = await enroll("backup-01", {"backup_server": {
        "present": True, "running": True, "repos": [repo, unrelated, custom],
    }})
    node_id = await enroll("app-client", {"backup": {
        "repo_dest": "rest:https://backup-01:8000/custom-repo",
    }})
    archive = {"backup_server_id": backup_id, "repo": repo["name"]}
    path = f"/api/servers/{node_id}"
    preview_path = "/api/servers/delete-preview"
    response = await client.post(preview_path, json=[node_id], headers=auth_headers)
    assert response.json() == {str(node_id): [
        {**archive, "backup_server_name": "backup-01"},
        {**archive, "repo": "custom-repo", "backup_server_name": "backup-01"},
    ]}
    response = await client.post(preview_path, json=[node_id, backup_id], headers=auth_headers)
    assert response.json() == {str(node_id): [], str(backup_id): []}

    async def read_backup():
        response = await client.get("/api/servers", headers=auth_headers)
        return next(row for row in response.json() if row["id"] == backup_id)

    old = await read_backup()
    assert old["bsrv_unmonitored"] == ["custom-repo", "other-client"]
    response = await client.request("DELETE", path, json={
        "archive_repos": [archive, {**archive, "repo": "other-client"}],
    }, headers=auth_headers)
    assert response.status_code == 409
    assert (await client.get(path, headers=auth_headers)).status_code == 200
    assert (await read_backup())["backup_repo_archive"] == old["backup_repo_archive"]

    async def fail_cleanup(*args):
        raise HTTPException(503)

    with monkeypatch.context() as patch:
        patch.setattr(timeline, "forget", fail_cleanup)
        response = await client.request("DELETE", path, json={"archive_repos": [archive]}, headers=auth_headers)
        assert response.status_code == 503
    assert (await client.get(path, headers=auth_headers)).status_code == 200
    assert (await read_backup())["backup_repo_archive"] == old["backup_repo_archive"]

    response = await client.request("DELETE", path, json={"archive_repos": [archive]}, headers=auth_headers)
    assert response.status_code == 204, response.text
    assert (await client.get(path, headers=auth_headers)).status_code == 404
    srv = await read_backup()
    assert set(srv["backup_repo_archive"]) == {"app-client"}
    assert srv["last_report"]["backup_server"]["repos"] == old["last_report"]["backup_server"]["repos"]
    assert srv["bsrv_unmonitored"] == ["custom-repo", "other-client"]


async def test_new_late_repo_alerts_at_once_next_to_an_old_problem(tmp_path, monkeypatch):
    """Опоздавший бэкап клиента без агента приходит сразу, а не с суточным напоминанием про
    репозиторий, который уже был проблемным."""
    from datetime import datetime, timedelta, timezone

    from app import collector
    from app.config import Settings
    from app.db import Base, create_engine_and_factory
    from app.models import Server

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'l.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    now = datetime.now(timezone.utc)
    ts = now.timestamp()
    h = 3600

    def report(late_age_h):
        last = ts - late_age_h * h
        return {"cpu_percent": 5, "clock_unix": ts,
                "backup_server": {"present": True, "running": True, "repos": [
                    {"name": "vpn-b", "valid": True, "snapshots": 14, "last_activity": ts - 700 * 86400},
                    {"name": "web-07", "valid": True, "snapshots": 9, "last_activity": last}]},
                "extras": {"backup-server": {"v": 1, "ts": ts - 30, "repos": {
                    "web-07": {"recent": [last - i * 24 * h for i in range(5)]}}}}}

    async with factory() as s:
        s.add(Server(name="backup-03", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, last_report=report(5),
                     cpu_alert_percent=0, mem_alert_percent=0, disk_alert_percent=0))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    first = [x for x in sent if "vpn-b" in x]
    assert len(first) == 1 and "web-07" not in first[0], sent
    async with factory() as s:
        bsrv = (await s.scalars(collector.select(Server).where(Server.name == "backup-03"))).first()
        bsrv.last_report = report(31)
        bsrv.last_seen = now + timedelta(seconds=30)
        await s.commit()
    await collector.evaluate_servers(factory, settings, now + timedelta(seconds=30))
    late = [x for x in sent if "web-07" in x]
    from app.alerts import full_text
    assert len(late) == 1 and "бэкап опоздал" in full_text(late[0]), sent
    # в чате новое - первым: web-07, а уже объявленный vpn-b после
    assert late[0].split("\n")[2].startswith("web-07"), late[0]
    await engine.dispose()
    # что случилось - про главное (опоздал бэкап web-07), а не общее "репозитории требуют внимания".
    # Сейчас приходит "Репозитории требуют внимания" / "web-07, vpn-b"
    assert "Опаздывает бэкап" in late[0], late[0]
    # и первое сообщение: "700 дн" в чате должно быть словом ("700 дней"), как в остальных сроках
    assert " дн<" not in first[0] and " дн\n" not in first[0], first[0]


def test_prune_problems_say_why_the_cleanup_does_not_work():
    """Чистка не открывает репозиторий (rotation_removed -1), падает, пропущена пустой политикой
    или не запускается: у каждого своя причина. Заглушенные и архив не в счет."""
    from datetime import datetime, timezone

    from app import collector

    now = datetime(2026, 10, 8, 12, tzinfo=timezone.utc)
    ts = now.timestamp()
    h = 3600

    def repo(name, ok, removed, age_h):
        return {"name": name, "rotation_ok": ok, "rotation_removed": removed, "rotation_ts": ts - age_h * h}

    bs = {"repos": [
        repo("ms", 0, -1, 6), repo("ms-old", 0, -1, 6), repo("locked", 0, 0, 6), repo("fine", 1, 1, 6),
        repo("stopped", 1, 1, 100), repo("safe", 1, 0, 6), repo("new", -1, -1, 0), repo("never", -1, -1, 0),
        repo("muted", 0, -1, 6), repo("archived", 0, -1, 6)]}
    for r in bs["repos"]:
        if r["name"] in ("new", "never"):
            r["rotation_ts"] = 0
    extra = {"repos": {
        "ms": {"cleaner": "script", "prune_err": "ERROR: repo not accessible at /app/rest-server/data/ms: Fatal: wrong password or no key found"},
        "ms-old": {"cleaner": "script", "prune_err": "ERROR: repo not accessible at /app/rest-server/data/ms-old"},
        "locked": {"cleaner": "script", "prune_err": "unable to create lock in backend: repository is already locked exclusively by PID 7"},
        "fine": {"cleaner": "script", "prune_err": ""},
        "stopped": {"cleaner": "script"},
        "safe": {"cleaner": "script", "prune_err": "SAFETY: every keep-* is 0 -> forget/prune SKIPPED (protection against wiping everything)"},
        # только что перенесен на свой скрипт (наблюдают давно, скрипт свежий) - ждет ночи
        "new": {"cleaner": "script", "seen_since": ts - 30 * 86400, "prune_mtime": ts - 2 * h},
        "never": {"cleaner": "script", "seen_since": ts - 30 * 86400, "prune_mtime": ts - 5 * 86400},
    }}
    got = collector.prune_problems(bs, extra, now, {"muted"}, {"archived": {}})
    assert got == {
        "ms": ("access", "чистка не открывает репозиторий: Fatal: wrong password or no key found"),
        "ms-old": ("access", "чистка не открывает репозиторий: не подходит пароль в env или env нет"),
        "locked": ("failed", "чистка падает: unable to create lock in backend: repository is already locked exclusively by PID 7"),
        "stopped": ("idle", "чистка не запускается 4 дн"),
        "safe": ("skipped", "чистка пропущена: политика хранения пустая, все keep-* = 0"),
        "never": ("idle", "чистка ни разу не запускалась"),
    }, got


async def test_prune_alert_waits_for_a_second_failure_but_not_for_a_broken_env(tmp_path, monkeypatch):
    """Не открывает репозиторий - алерт сразу. Просто упала - только если не прошла и через сутки
    с лишним: разовый сбой лока проходит сам."""
    from datetime import datetime, timedelta, timezone

    from app import collector
    from app.config import Settings
    from app.db import Base, create_engine_and_factory
    from app.models import Server

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'p.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    now = datetime.now(timezone.utc)

    def report(at):
        t = at.timestamp()
        return {"cpu_percent": 5, "clock_unix": t,
                "backup_server": {"present": True, "running": True, "repos": [
                    {"name": "env-broken", "valid": True, "snapshots": 5, "last_activity": t - 3600,
                     "rotation_ok": 0, "rotation_removed": -1, "rotation_ts": t - 600},
                    {"name": "lock-once", "valid": True, "snapshots": 5, "last_activity": t - 3600,
                     "rotation_ok": 0, "rotation_removed": 0, "rotation_ts": t - 600}]},
                "extras": {"backup-server": {"v": 1, "ts": t - 30, "repos": {
                    "env-broken": {"cleaner": "script", "prune_err": "ERROR: repo not accessible at /x: Fatal: wrong password or no key found"},
                    "lock-once": {"cleaner": "script", "prune_err": "unable to create lock in backend: repository is already locked"}}}}}

    async with factory() as s:
        s.add(Server(name="backup-04", token_hash="x", enabled=True, backup_not_required=True,
                     last_seen=now, last_report=report(now),
                     cpu_alert_percent=0, mem_alert_percent=0, disk_alert_percent=0))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    settings = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, settings, now)
    from app.alerts import full_text
    hits = [x for x in sent if getattr(x, "kind", "") == "backup_prune"]
    assert len(hits) == 1 and "env-broken" in hits[0] and "wrong password" in full_text(hits[0]), sent
    assert "lock-once" not in full_text(hits[0])
    # в чате: что случилось и какой репозиторий, текст ошибки restic - в панели
    assert hits[0] == "🔴🧹 backup-04\n<b>Не работает чистка репозитория</b>\nenv-broken", hits[0]
    later = now + timedelta(hours=27)
    async with factory() as s:
        srv = (await s.scalars(collector.select(Server).where(Server.name == "backup-04"))).first()
        srv.last_report = report(later)
        srv.last_seen = later
        await s.commit()
    await collector.evaluate_servers(factory, settings, later)
    hits = [x for x in sent if getattr(x, "kind", "") == "backup_prune"]
    assert len(hits) == 2 and "lock-once" in hits[1], sent
    assert "env-broken" not in full_text(hits[1])
    later += timedelta(hours=27)
    async with factory() as s:
        srv = (await s.scalars(collector.select(Server))).one()
        srv.last_report = report(later)
        srv.last_seen = later
        await s.commit()
    await collector.evaluate_servers(factory, settings, later)
    assert [x for x in sent if getattr(x, "kind", "") == "backup_prune"] == hits
    await engine.dispose()


async def test_prune_problems_in_the_server_list(client, auth_headers):
    import time

    r = await client.post("/api/servers", json={"name": "backup-05"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    now = int(time.time())
    rep = {"hostname": "backup-05", "os": "Debian", "agent_version": "2.23", "cpu_percent": 5,
           "mem_used": 1, "mem_total": 2, "clock_unix": now,
           "backup_server": {"present": True, "running": True, "repos": [
               {"name": "backup-e", "valid": True, "snapshots": 5, "size_bytes": 1,
                "last_activity": now - 146 * 86400, "rotation_ok": 0, "rotation_removed": -1,
                "rotation_ts": now - 3600}]},
           "extras": {"backup-server": {"v": 1, "ts": now - 30, "legacy": None, "repos": {
               "backup-e": {"cleaner": "script", "prune_err": "ERROR: repo not accessible at /x: Fatal: wrong password or no key found"}}}}}
    r = await client.post("/api/agent/report", json=rep, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    srv = [x for x in (await client.get("/api/servers", headers=auth_headers)).json() if x["id"] == sid][0]
    assert srv["bsrv_prune"] == {"backup-e": "чистка не открывает репозиторий: Fatal: wrong password or no key found"}
    r = await client.post(f"/api/servers/{sid}/backup/repo-archive", headers=auth_headers,
                          json={"repo": "backup-e", "archived": True})
    assert r.json()["bsrv_prune"] == {}


def test_new_client_user_reaches_every_rest_server():
    """Новый клиент получил 401 на первом бэкапе через TLS rest-server: каждый rest-server сам
    перечитывает htpasswd раз в 30 секунд (первый раз через 30 секунд после старта), а выдача
    клиента ждала только HTTP. Теперь SIGHUP всем rest-server над данными и ожидание обоих портов."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[2] / "agent" / "backupserver-setup.sh").read_text(encoding="utf-8")
    assert b"\r" not in src.encode()
    body = src[src.index("cmd_provision_client() {"):]
    hp, sig, tls = body.index("| htpasswd_edit"), body.index("rest_reload_htpasswd"), body.index('"https://127.0.0.1:$TLS_PORT/$name/config"')
    assert hp < sig < tls < body.index("$RESTIC_BIN\" init")
    fn = src[src.index("rest_reload_htpasswd() {"):]
    fn = fn[:fn.index("\n}\n")]
    assert "docker kill -s HUP" in fn and "*rest-server*)" in fn and "$TLS_PORT" in fn


async def test_backup_export_and_download_are_audited(client: httpx.AsyncClient, auth_headers):
    """Выгрузка конфигурации и скачивание файла автобэкапа - в журнале действий, как создание и
    восстановление: раньше их не было видно."""
    assert (await client.get("/api/backup/export", headers=auth_headers)).status_code == 200
    name = (await client.post("/api/backup/run", headers=auth_headers)).json()["name"]
    assert (await client.get(f"/api/backup/file/{name}", headers=auth_headers)).status_code == 200
    acts = [(e["action"], e["target"]) for e in (await client.get("/api/audit", headers=auth_headers)).json()]
    assert ("backup_export", "") in acts and ("backup_download", name) in acts


async def test_backup_export_and_download_need_the_audit_record(client: httpx.AsyncClient, auth_headers, monkeypatch):
    """Журнал не записался - конфигурацию и файл бэкапа не отдаем: 503 с понятным текстом, без файла."""
    from app import audit
    from app.api import backup as backup_api

    name = (await client.post("/api/backup/run", headers=auth_headers)).json()["name"]

    def broken(**_kw):
        raise RuntimeError("audit log unavailable")

    monkeypatch.setattr(audit, "AuditLog", broken)
    for path in ("/api/backup/export", f"/api/backup/file/{name}"):
        r = await client.get(path, headers=auth_headers)
        assert r.status_code == 503, (path, r.status_code, r.text)
        assert r.json() == {"detail": backup_api._AUDIT_DOWN}, path  # только ошибка, без файла
