"""Тексты ошибок с ноды: докер, поды, Flux и helper'ы - через маску на приеме, в перепроверке и в уже сохраненном
(миграция 0164). Учетке без права на логи видно, чем упал контейнер, но не команду, которую цитирует докер."""
import asyncio
import functools
import importlib.util
import json
import os
import time
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app import alert_what, alerts, collector, report_shape, unobserved
from app.models import (
    AlertEvent,
    NotificationDelivery,
    NotificationEvent,
    NotificationStream,
    NotificationTransport,
    Server,
    TimelineState,
)
from app.report_data import INGEST_KEY
from app.secret_masks import clean_helper_report, mask_message, mask_pod_text, may_hide
from tests.test_api_access import _report, _server
from tests.test_viewer_logs import _viewer

S = "s3cr3t-example"
ERR = f"failed to create task: exec: \"/entry.sh --password {S}\": no such file; DB_PASSWORD={S}"
CLEAN_ERR = "failed to create task: exec: \"/entry.sh --password ***\": no such file; DB_PASSWORD=***"


def _rep():
    return {"docker": {"present": True, "access": True, "containers_complete": True, "containers": [
                {"id": "a", "name": "web", "state": "exited", "policy": "always", "exit": 127, "err": ERR}]},
            "kube": {"pods": [{"ns": "a", "name": "p", "phase": "Pending", "reason": "CreateContainerConfigError",
                               "msg": f"cannot mount: token={S}"}]},
            "flux": [{"kind": "GitRepository", "where": "a/b", "ready": False, "reason": "GitOperationFailed",
                      "message": f"failed to clone https://bot:{S}@git.example.com/x.git: authentication required"}],
            "extras": {"gre": {"tunnels": [{"error": f"PASSWORD={S}"}]}}}


async def test_error_texts_are_masked_on_the_way_in(client, auth_headers):
    sid, ah = await _server(client, auth_headers, "node-a")
    assert (await client.post("/api/agent/report", json=_report(**_rep()), headers=ah)).status_code == 200
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        srv = await s.get(Server, sid)
        rep = srv.last_report
        assert S not in json.dumps(rep) and S not in json.dumps(srv.alert_state)
    assert rep["docker"]["containers"][0]["err"] == CLEAN_ERR
    assert rep["kube"]["pods"][0]["msg"] == "cannot mount: token=***"
    assert rep["flux"][0]["message"] == "failed to clone https://bot:***@git.example.com/x.git: authentication required"
    # по тексту панель и дальше узнает, что делать
    assert collector.docker_down_why(rep["docker"]["containers"][0]) == f"докер не смог его запустить: {CLEAN_ERR}"
    assert collector._flux_msg_hint(rep["flux"][0]["message"])
    again = json.loads(json.dumps(rep))
    clean_helper_report(again)
    assert again == rep


def test_every_text_the_mask_changes_is_looked_at():
    """Быстрый отбор строк не пропускает ничего из того, что скрывает маска."""
    from tests import test_helper_secret_mask as v

    texts = [x if isinstance(x, str) else x[0] for x in (*v.MASKED, *v.OLD_LINES)]
    lost = [t for t in texts if not may_hide(t) and mask_pod_text(t) != t]
    assert not lost and sum(mask_pod_text(t) != t for t in texts) > 100
    assert not may_hide("🔴 node-1\nДиск / заполнен на 95% (190 из 200 ГБ), был 80%")


def test_usual_errors_stay_as_they_are():
    texts = ["driver failed programming external connectivity on endpoint web (4b1c): Bind for 0.0.0.0:80 failed: port is already allocated",
             "0/5 nodes are available: 3 Insufficient memory, 2 node(s) had untolerated taint {node-role: infra}.",
             "Back-off pulling image \"registry.example.com/shop/api:1.2.3\": ErrImagePull: 401 Unauthorized",
             "Helm upgrade failed for release shop/api with chart api@1.2.3: context deadline exceeded",
             "timeout", "http 401", "no_namespace", "CrashLoopBackOff"]
    rep = {"docker": {"containers": [{"name": str(i), "err": t} for i, t in enumerate(texts)]}}
    clean_helper_report(rep)
    assert [c["err"] for c in rep["docker"]["containers"]] == texts


def test_answers_and_field_checks_are_not_values():
    """После двоеточия - не секрет, а что с ним не так. Значение, которое назвала проверка поля, закрыто."""
    for t in ("failed to fetch oauth token: 401 Unauthorized", "oauth token: 403 Forbidden, retry in 5s",
              "auth token: 500 Internal Server Error: denied", "spec.password: Required value",
              "Secret db is invalid: spec.password: Required value: must be set", "spec.token: Forbidden: field is immutable",
              "spec.password: Too long: may not be more than 5 bytes"):
        assert mask_pod_text(t) == t
    for t in (f'spec.password: Invalid value: "{S}": bad', f"spec.password: Invalid value: {S} two: bad", f"token: Duplicate value: '{S}'",
              f'spec.password: Invalid value: "a\\"{S}": bad', f'spec.secret: Invalid value: {{"a": "x: {S}"}}: bad',
              f"token: Not found: {S}", f'spec.password: Invalid value: "{S}', f"token: 401 {S}", f"password: {S} 401 Unauthorized",
              f"token: 401 Unauthorized{S}", f"token: 401 Unauthorized.{S}", f"token: 401 Unauthorized password: {S}"):
        out = mask_pod_text(t)
        assert S not in out and "***" in out and mask_pod_text(out) == out, (t, out)
    assert mask_pod_text(f'spec.password: Invalid value: "{S}": bad') == 'spec.password: Invalid value: "***": bad'


def test_masks_are_quick_on_any_text():
    for piece in ("password: Invalid value: ", "password: Invalid value: {", 'token: Invalid value: "\\"', "token: 401 Unauthorized ",
                  "cookie: ", "a:b@tcp(", "password: ", '\\"', '"\\"', "`'", "<a", "&quot;"):
        t0 = time.process_time()
        mask_message(piece * 2000, markup=True)
        for tail in ("", "\\"):
            alert_what.without_quotes('"' + piece * 50_000 + tail)
            alert_what.without_quotes(piece * 50_000 + tail, markup=True)
        assert time.process_time() - t0 < 3, piece


def test_error_texts_have_a_budget():
    """Тысячи злых строк не занимают прием; ошибка при этом не пропадает - упавший остается упавшим."""
    rep = {"docker": {"containers": [{"name": str(i), "err": f"-p={i} " * 100, "state": "exited", "policy": "always"}
                                     for i in range(3000)]},
           "extras": {str(k): {"err": f"{k} " + "a=" * 299} for k in range(5000)}}
    t0 = time.process_time()
    clean_helper_report(rep)
    assert time.process_time() - t0 < 5
    errs = [c["err"] for c in rep["docker"]["containers"]] + [x["err"] for x in rep["extras"].values()]
    assert all(errs) and "***" in errs


async def test_viewer_without_logs_sees_the_cause_but_not_the_command(client, auth_headers):
    sid, ah = await _server(client, auth_headers, "node-a")
    _, vh = await _viewer(client, auth_headers)
    await client.post("/api/agent/report", json=_report(**_rep()), headers=ah)
    uid = next(u["id"] for u in (await client.get("/api/users", headers=auth_headers)).json() if u["username"] == "watcher")
    seen = []
    for h in (auth_headers, vh):
        d = (await client.get(f"/api/servers/{sid}", headers=h)).json()
        seen.append(d["last_report"]["docker"]["containers"][0])
    assert seen[0]["err"] == CLEAN_ERR
    assert seen[1] == {**seen[0], "err": 'failed to create task: exec: "...": no such file; DB_PASSWORD=***'}
    await client.patch(f"/api/users/{uid}", json={"can_read_logs": True}, headers=auth_headers)
    d = (await client.get(f"/api/servers/{sid}", headers=vh)).json()
    assert d["last_report"]["docker"]["containers"][0]["err"] == CLEAN_ERR


CMD = "/srv/run.sh --mode internal-cmd"


async def test_viewer_without_logs_never_reads_the_quoted_command(client, auth_headers):
    """Команда из ошибки запуска не видна ни на одной ручке: карточка, история, отчет, хронология, поиск."""
    from datetime import datetime, timezone

    sid, ah = await _server(client, auth_headers, "node-a")
    vid, vh = await _viewer(client, auth_headers)
    rep = _rep()
    err = rep["docker"]["containers"][0]["err"] = f'exec: "{CMD}": no such file'
    assert (await client.post("/api/agent/report", json=_report(**rep), headers=ah)).status_code == 200
    now = datetime.now(timezone.utc)
    pod = f"поды не работают: a/p (RunContainerError: {err})"
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        for kind, text in (("docker_down", f"🔴 node-a — не работает контейнер web: докер не смог его запустить: {err}"),
                           ("docker_down@tg", f"web: {err}"), ("kube_pod", pod), ("kube_restarts", pod)):
            s.add(AlertEvent(kind=kind, target="node-a", section="servers", grp="", recovery=False, text=text, ts=now))
        srv = await s.get(Server, sid)
        srv.alert_state = {**(srv.alert_state or {}), "mute_live": {
            k: {"on": now.isoformat(), "at": now.isoformat(), "w": err} for k in ("", "docker_down", "docker_down:web")}}
        srv.alert_mutes = ["docker_down", "docker_down:web"]
        await s.commit()
    urls = [u.replace("{server_id}", str(sid)) for u, ops in client._transport.app.openapi()["paths"].items() if "get" in ops]  # noqa: SLF001
    urls = sorted(u for u in urls if "{" not in u) + ["/api/alert-history?days=30", f"/api/servers/{sid}/timeline?days=30",
                                                      "/api/report?days=30"]
    shown = {}
    for name, h in (("admin", auth_headers), ("viewer", vh)):
        shown[name] = {u for u in urls if "internal-cmd" in (await client.get(u, headers=h)).text}
    assert not shown["viewer"], shown["viewer"]
    assert {"/api/alert-history?days=30", f"/api/servers/{sid}/timeline?days=30", f"/api/servers/{sid}"} <= shown["admin"]

    async def found(h, q):
        return len((await client.get("/api/alert-history", params={"q": q}, headers=h)).json()["events"])

    assert await found(auth_headers, "internal-cmd") == 4 and await found(vh, "internal-cmd") == 0
    # причина видна и ей
    text = (await client.get("/api/alert-history?days=30", headers=vh)).text
    assert "no such file" in text and "не работает контейнер web" in text
    await client.patch(f"/api/users/{vid}", json={"can_read_logs": True}, headers=auth_headers)
    assert await found(vh, "internal-cmd") == 4


def test_private_chat_without_logs_gets_no_quoted_command():
    text = f'<b>web</b> <a href="https://panel.example.com/x">node</a>\nexec: &quot;{CMD} &lt;x&gt;&quot;: no such file'
    raw = f'web: exec: "{CMD}": no such file'
    out = alerts.without_log_text(alerts.Msg(text, "servers", "", "docker_down", full=text, line=raw))
    assert "internal-cmd" not in out + out.full + out.line and "no such file" in out
    assert '<a href="https://panel.example.com/x">node</a>' in out
    same = alerts.Msg(text, "servers", "", "cpu", full=text)
    assert alerts.without_log_text(same) is same


def test_quoted_command_is_cut_and_the_cause_is_not():
    from app.api.servers import _strip_logs

    def cut(err):
        return _strip_logs({"docker": {"containers": [{"err": err}]}})["docker"]["containers"][0]["err"]

    port = "Bind for 0.0.0.0:80 failed: port is already allocated"
    assert cut(port) == port and cut("can't find user app") == "can't find user app"
    assert cut('exec: "sh -c \\"run x\\" y": not found') == 'exec: "...": not found'
    assert cut('exec: "/run --opt value cut at the end') == 'exec: "..."'
    assert cut('"/run"') == '"..."'  # пустая ошибка значила бы, что ее нет


def test_ready_message_keeps_its_markup():
    text = f"🔴🐳 node\n<b>Не работает контейнер web</b>\nдокер: run --password {S}&quot; &lt;x&gt;<i>TOKEN={S}</i>\nхвост"
    out = mask_message(text, markup=True)
    assert S not in out and out.count("\n") == 3 and "<b>Не работает контейнер web</b>" in out
    assert "<i>TOKEN=***</i>" in out and "&lt;x&gt;" in out and mask_message(out, markup=True) == out
    plain = "диск 85% на /srv: password не нужен\n↳ за час до этого: перезапущен app-1"
    assert mask_message(plain) == plain


DDL = ("CREATE TABLE servers (id integer PRIMARY KEY, last_report json, alert_state json, alert_mutes json, "
       "alert_snoozes json, known_issues json)",
       "CREATE TABLE timeline_state (server_id integer PRIMARY KEY, state json)",
       "CREATE TABLE notification_events (id integer PRIMARY KEY, stream_key varchar(64), members json, payload json)",
       "CREATE TABLE notification_deliveries (id integer PRIMARY KEY, target json)",
       "CREATE TABLE notification_streams (key varchar(64) PRIMARY KEY, members json)",
       "CREATE TABLE audit_log (id integer PRIMARY KEY, action varchar(48), detail text)",
       "CREATE TABLE alert_events (id integer PRIMARY KEY, kind varchar(40), section varchar(20), text text)",
       "CREATE TABLE tg_alerts (id integer PRIMARY KEY, kind varchar(40), ref varchar(64), text text, undo json)")


@functools.cache
def _migration():
    p = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "0164_error_texts_and_sizes.py"
    spec = importlib.util.spec_from_file_location("m0164", p)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _run(conn, step="upgrade"):
    with Operations.context(MigrationContext.configure(conn)):
        getattr(_migration(), step)()


def _dump(conn) -> dict:
    out = {}
    for table, cols in (("servers", ("last_report", "alert_state")), ("timeline_state", ("state",)),
                        ("notification_events", ("payload",)), ("notification_deliveries", ("target",)),
                        ("alert_events", ("text",)), ("tg_alerts", ("text",))):
        key = "server_id" if table == "timeline_state" else "id"
        for row in conn.execute(sa.text(f"SELECT {key}, {', '.join(cols)} FROM {table} ORDER BY 1")):  # noqa: S608
            for c, v in zip(cols, row[1:]):
                out[table, row[0], c] = json.loads(v) if isinstance(v, str) and c != "text" else v
    return out


def _check(conn) -> None:
    def add(table, **kw):
        js = "CAST(:%s AS JSON)" if conn.dialect.name == "postgresql" else ":%s"
        vals = ", ".join(js % k if isinstance(v, (dict, list)) else f":{k}" for k, v in kw.items())
        conn.execute(sa.text(f"INSERT INTO {table} ({', '.join(kw)}) VALUES ({vals})"),  # noqa: S608
                     {k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in kw.items()})

    msg = {"text": f"<b>web</b> {ERR}", "full": f"web\n{ERR}", "line": "web", "section": "servers", "kind": "docker_down",
           "mutes": ["docker_down:web"], "notice": {"stream": "server:1:docker_down:web"}}
    site = {"text": f"key=site {S}", "section": "sites", "kind": "down"}
    big = {str(i): {"rc": 0, "loops": [], "down": False, "down_since": None} for i in range(30_000)}
    add("servers", id=1, last_report=_rep(), alert_state={"cpu": 1, "mute_live": {"docker_down": {"on": 1, "w": ERR}}})
    add("servers", id=2, last_report={"docker": {"access": True, "containers": [{"name": str(i)} for i in range(30_000)]}},
        alert_state={"cpu": 1, "docker": big, "restarts": {f"docker:{i}": {"rc": 1, "ev": ["x" * 300]} for i in range(30_000)}})
    add("servers", id=3, last_report={"cpu_percent": 1}, alert_state={"docker": {"web": {"rc": 2, "alerted_down": True}}})
    add("timeline_state", server_id=1, state={"snap": {"c": {"web": {"i": "a"}}, "p": {}}, "pend": {}})
    add("timeline_state", server_id=2, state={"snap": {"c": big}, "pend": {}})
    add("notification_events", id=1, payload={"message": msg})
    add("notification_events", id=2, payload={"message": site})
    add("notification_events", id=3, payload={"message": {"text": "диск 85%", "section": "servers", "kind": "disk"}})
    add("notification_deliveries", id=1, target={"chat": "1", "policy_message": msg})
    add("alert_events", id=1, kind="docker_down", section="servers", text=f"web: {ERR}")
    add("alert_events", id=2, kind="access_change", section="servers", text="изменился ключ: key: SHA256:abc")
    add("tg_alerts", id=1, kind="docker_down", ref="srv:1", text=f"<b>web</b> {ERR}")
    before = _dump(conn)
    _run(conn)
    now = _dump(conn)
    for k in (("notification_events", 2, "payload"), ("notification_events", 3, "payload"), ("alert_events", 2, "text"),
              ("servers", 3, "last_report"), ("servers", 3, "alert_state"), ("timeline_state", 1, "state")):
        assert now[k] == before[k], k
    assert S not in json.dumps([v for k, v in now.items() if k != ("notification_events", 2, "payload")])
    got = now["notification_events", 1, "payload"]["message"]
    assert got == {**msg, "text": f"<b>web</b> {CLEAN_ERR}", "full": f"web\n{CLEAN_ERR}"}
    assert now["servers", 1, "last_report"]["docker"]["containers"][0]["err"] == CLEAN_ERR
    assert now["servers", 1, "alert_state"]["mute_live"]["docker_down"]["w"] == CLEAN_ERR
    # раздутое: отчет обрезан и назван обрезанным, состояние в пределах, остальное в нем цело
    rep, state = now["servers", 2, "last_report"], now["servers", 2, "alert_state"]
    assert len(rep["docker"]["containers"]) == report_shape.MAX_CONTAINERS and rep[INGEST_KEY] == ["docker.containers"]
    assert state["cpu"] == 1 and len(state["docker"]) == unobserved.HELD_MAX
    assert len(json.dumps(state)) <= collector._STATE_MAX
    assert now["timeline_state", 2, "state"] == {}
    _run(conn)
    _run(conn, "downgrade")
    assert _dump(conn) == now


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
@pytest.mark.parametrize("held", ["event", "server"])
async def test_migration_keeps_what_the_scheduler_writes_meanwhile(client, auth_headers, held):
    """Режим scale: пока обновляется база, прежний планировщик пишет. Его запись остается, и секретов в ней нет - ни
    в исправленных строках, ни в новых, которые стали видны, пока миграция ждала строку истории или сервер."""
    from datetime import datetime, timezone

    from sqlalchemy.ext.asyncio import create_async_engine

    now = datetime.now(timezone.utc)
    key = f"cron:root|/srv/dump app:{S}@tcp(db:3306)/shop"
    sid, _ = await _server(client, auth_headers, "node-a")
    factory = client._transport.app.state.session_factory  # noqa: SLF001

    def fill(srv, tl, ev, new: str):
        """Прежнее ("") и записанное во время обновления: и то и другое миграции есть за что править."""
        srv.alert_state = {"mark": new, "docker": {"web": {"rc": 0, "loops": [], "down": False, "down_since": None}},
                           "mute_live": {"docker_down": {"on": 1, "w": ERR}}}
        srv.last_report = {**_rep(), "hostname": new}
        srv.alert_mutes, srv.alert_snoozes = [key, *([new] if new else [])], {key: "2027-01-01T00:00:00+00:00"}
        tl.state = {"mark": new, "snap": {"c": {str(i): {"i": "x"} for i in range(30_000)}, "p": {}}, "pend": {}} if not new else {
            "mark": new, "snap": {"c": {}, "p": {}}, "pend": {}}
        ev.text = f"web {new}: {ERR}"

    async with factory() as s:
        srv, tl, ev = await s.get(Server, sid), TimelineState(server_id=sid), AlertEvent(kind="docker_down", section="servers", ts=now)
        fill(srv, tl, ev, "")
        s.add_all((tl, ev))
        await s.commit()
        eid = ev.id
    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])

    async def upgrade():
        async with eng.begin() as conn:
            await conn.run_sync(_run)

    try:
        async with factory() as s:
            srv = await s.get(Server, sid, with_for_update=True)
            ev = await s.get(AlertEvent, eid) if held == "event" else AlertEvent(kind="docker_down", section="servers", ts=now)
            fill(srv, await s.get(TimelineState, sid), ev, "fresh")
            s.add(ev)
            await s.flush()
            async with factory() as other:  # номер больше, а видна раньше
                other.add(AlertEvent(kind="docker_down", section="servers", ts=now, text=f"next: {ERR}"))
                await other.commit()
            task = asyncio.create_task(upgrade())
            await asyncio.wait([task], timeout=2)
            assert not task.done()
            s.add(AlertEvent(kind="docker_down", section="servers", ts=now, text=f"late: {ERR}"))
            await s.commit()
        await asyncio.wait_for(task, 30)
    finally:
        await eng.dispose()
    async with factory() as s:
        srv, tl = await s.get(Server, sid), await s.get(TimelineState, sid)
        texts = list(await s.scalars(sa.select(AlertEvent.text).order_by(AlertEvent.id)))
        assert srv.alert_state["mark"] == srv.last_report["hostname"] == tl.state.get("mark") == "fresh"
        assert srv.alert_mutes[1:] == ["fresh"] and texts == [
            *([f"web : {CLEAN_ERR}"] if held == "server" else []), f"web fresh: {CLEAN_ERR}", f"next: {CLEAN_ERR}", f"late: {CLEAN_ERR}"]
        assert S not in json.dumps([srv.alert_state, srv.last_report, srv.alert_mutes, srv.alert_snoozes])


# сборщик берет два сервера по возрастанию, хронология пишет строки как придется, чистка очереди - доставку, потом событие
PAIRS = {"servers": ("SELECT id FROM servers WHERE id = :a FOR UPDATE", "SELECT id FROM servers WHERE id = :b FOR UPDATE"),
         "timeline": ("UPDATE timeline_state SET state = '{}' WHERE server_id = :b", "UPDATE timeline_state SET state = '{}' WHERE server_id = :a"),
         "queue": ("SELECT id FROM notification_deliveries FOR UPDATE", "SELECT id FROM notification_events FOR UPDATE"),
         "streams": ("SELECT key FROM notification_streams WHERE key = 't' FOR UPDATE", "UPDATE notification_streams SET level = 3 WHERE key = 's'"),
         "admission": ("UPDATE notification_streams SET level = 3 WHERE key = 't'", "SELECT id FROM servers WHERE id = :a FOR UPDATE")}


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
@pytest.mark.parametrize("pair", PAIRS)
async def test_migration_and_the_scheduler_do_not_wait_for_each_other(client, auth_headers, pair):
    from datetime import datetime, timezone

    from sqlalchemy.ext.asyncio import create_async_engine

    now = datetime.now(timezone.utc)
    ids = sorted([(await _server(client, auth_headers, n))[0] for n in ("node-a", "node-b")])
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    async with factory() as s:
        # исправлять есть что: у последнего сервера отчет, у первого состояние
        (await s.get(Server, ids[1])).last_report = _rep()
        (await s.get(Server, ids[0])).alert_state = {"mute_live": {"docker_down": {"on": 1, "w": ERR}}}
        big = {"snap": {"c": {str(i): {"i": "x"} for i in range(30_000)}, "p": {}}, "pend": {}}
        s.add_all([TimelineState(server_id=i, state=big) for i in ids])
        s.add_all([*(NotificationStream(key=k, observed_at=now, members=[f"root|/srv/x --password {S}|level:1"]) for k in "st"), NotificationTransport(key="t")])
        await s.flush()
        ev = NotificationEvent(stream_key="s", seq=1, episode=1, phase="fire", level=2, members=[], occurred_at=now, updated_at=now,
                               payload={"message": {"text": ERR, "section": "servers", "kind": "docker_down"}})
        s.add(ev)
        await s.flush()
        s.add(NotificationDelivery(event_id=ev.id, recipient_key="r", transport_key="t", status="confirmed", next_attempt_at=now, created_at=now,
                                   target={"policy_message": {"text": ERR, "section": "servers", "kind": "docker_down"}}))
        await s.commit()
    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])

    async def upgrade():
        async with eng.begin() as conn:
            await conn.run_sync(_run)

    first, second = PAIRS[pair]
    names = {"a": ids[0], "b": ids[1]}
    try:
        async with factory() as s:
            await s.execute(sa.text(first), {k: v for k, v in names.items() if f":{k}" in first})
            task = asyncio.create_task(upgrade())
            await asyncio.wait([task], timeout=3)
            assert not task.done()
            await s.execute(sa.text(second), {k: v for k, v in names.items() if f":{k}" in second})
            await s.commit()
        await asyncio.wait_for(task, 30)
    finally:
        await eng.dispose()
    async with factory() as s:
        assert S not in json.dumps([x.last_report or x.alert_state for x in await s.scalars(sa.select(Server))])


def test_migration_on_sqlite():
    with sa.create_engine("sqlite://").begin() as conn:
        for q in DDL:
            conn.execute(sa.text(q))
        _check(conn)


@pytest.mark.pg
@pytest.mark.skipif(not os.getenv("KERVAX_TEST_PG"), reason="PostgreSQL: KERVAX_TEST_PG")
async def test_migration_on_postgresql():
    from sqlalchemy.ext.asyncio import create_async_engine

    eng = create_async_engine(os.environ["KERVAX_TEST_PG"])
    try:
        async with eng.begin() as conn:
            await conn.exec_driver_sql("DROP SCHEMA IF EXISTS mig0164 CASCADE")
            await conn.exec_driver_sql("CREATE SCHEMA mig0164")
            await conn.exec_driver_sql("SET LOCAL search_path TO mig0164")
            for q in DDL:
                await conn.exec_driver_sql(q)
            await conn.run_sync(_check)
            await conn.exec_driver_sql("DROP SCHEMA mig0164 CASCADE")
    finally:
        await eng.dispose()
