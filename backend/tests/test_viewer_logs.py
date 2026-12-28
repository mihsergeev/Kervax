"""Галка "может читать логи" у учетки только для просмотра: открывает только чтение логов
контейнеров, подов и журнала systemd. Рестарт и прочие изменения через те же эндпоинты - нет."""

import itertools
import os
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import update as sa_update

from app import alert_what, alerts, collector, restarts
from app.db import create_engine_and_factory
from app.deps import LOGS_CLOSED, VIEWER_READ_ONLY
from app.models import AlertEvent, DockerCommand, Server

PW = "viewerpass-001"


async def _viewer(client: httpx.AsyncClient, auth_headers, name="watcher", **extra) -> tuple[int, dict]:
    r = await client.post("/api/users", json={"username": name, "password": PW, "role": "viewer", **extra},
                          headers=auth_headers)
    assert r.status_code == 201, r.text
    uid = r.json()["id"]
    r = await client.post("/api/auth/login", json={"username": name, "password": PW})
    assert r.status_code == 200
    return uid, {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _server(client, auth_headers, name="node-a") -> int:
    r = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
    return r.json()["server"]["id"]


def _docker(action: str) -> dict:
    return {"container": "web", "action": action}


def _kube(action: str) -> dict:
    return {"ns": "app", "kind": "pod", "name": "web-0", "action": action}


JOURNAL = {"action": "unit_journal", "unit": "nginx.service"}


async def _set_logs(client, auth_headers, uid: int, on: bool) -> dict:
    r = await client.patch(f"/api/users/{uid}", json={"can_read_logs": on}, headers=auth_headers)
    assert r.status_code == 200, r.text
    return r.json()


async def _audit(client, auth_headers) -> list[dict]:
    return (await client.get("/api/audit?limit=100", headers=auth_headers)).json()


async def test_viewer_without_flag_gets_no_logs(client, auth_headers):
    sid = await _server(client, auth_headers)
    _, vh = await _viewer(client, auth_headers)
    assert (await client.get("/api/auth/me", headers=vh)).json()["can_read_logs"] is False
    base = f"/api/servers/{sid}"
    for path, body in ((f"{base}/docker/command", _docker("logs")),
                       (f"{base}/kube/command", _kube("logs")),
                       (f"{base}/kube/command", _kube("logs_prev")),
                       (f"{base}/backup/command", JOURNAL)):
        r = await client.post(path, json=body, headers=vh)
        assert r.status_code == 403 and r.json()["detail"] == LOGS_CLOSED, (path, body)
    # рестарт - обычный отказ на изменение
    r = await client.post(f"{base}/docker/command", json=_docker("restart"), headers=vh)
    assert r.status_code == 403 and r.json()["detail"] == VIEWER_READ_ONLY


async def test_viewer_with_flag_reads_logs_only(client, auth_headers):
    sid = await _server(client, auth_headers)
    uid, vh = await _viewer(client, auth_headers)
    out = await _set_logs(client, auth_headers, uid, True)
    assert out["can_read_logs"] is True
    assert (await client.get("/api/auth/me", headers=vh)).json()["can_read_logs"] is True
    base = f"/api/servers/{sid}"

    ids = {}
    for kind, path, body in (("docker", f"{base}/docker/command", _docker("logs")),
                             ("kube", f"{base}/kube/command", _kube("logs")),
                             ("kube_prev", f"{base}/kube/command", _kube("logs_prev")),
                             ("backup", f"{base}/backup/command", JOURNAL)):
        r = await client.post(path, json=body, headers=vh)
        assert r.status_code == 200 and r.json()["status"] == "pending", (path, body, r.text)
        ids[kind] = r.json()["id"]
    # свою команду учетка и опрашивает
    assert (await client.get(f"{base}/docker/command/{ids['docker']}", headers=vh)).status_code == 200
    assert (await client.get(f"{base}/kube/command/{ids['kube']}", headers=vh)).status_code == 200
    assert (await client.get(f"{base}/backup/command/{ids['backup']}", headers=vh)).status_code == 200

    # через те же эндпоинты ничего, кроме чтения
    for path, body in ((f"{base}/docker/command", _docker("restart")),
                       (f"{base}/docker/command", _docker("stop")),
                       (f"{base}/docker/command", _docker("start")),
                       (f"{base}/kube/command", _kube("delete_pod")),
                       (f"{base}/kube/command", {**_kube("rollout_restart"), "kind": "deployment"}),
                       (f"{base}/backup/command", {"action": "unit_fix", "mode": "restart", "unit": "nginx.service"}),
                       (f"{base}/backup/command", {"action": "run_now"}),
                       (f"{base}/backup/command", {"action": "disk_fix", "mode": "run", "fix": "analyze", "mount": "/"})):
        r = await client.post(path, json=body, headers=vh)
        assert r.status_code == 403 and r.json()["detail"] == VIEWER_READ_ONLY, (path, body)
    # непонятное тело - не логи (битый JSON FastAPI отбивает еще до проверки учетки)
    r = await client.post(f"{base}/docker/command", content=b"logs", headers={**vh, "Content-Type": "application/json"})
    assert r.status_code in (403, 422)
    r = await client.post(f"{base}/docker/command", json=["logs"], headers=vh)
    assert r.status_code == 403
    # другие изменения тоже закрыты
    assert (await client.post(f"{base}/snooze", json={"minutes": 60}, headers=vh)).status_code == 403
    assert (await client.patch(f"{base}", json={"note": "x"}, headers=vh)).status_code == 403

    # в журнале: кто включил галку, кто и на каком сервере смотрел логи
    log = await _audit(client, auth_headers)
    on = [x for x in log if x["action"] == "user_logs_on"]
    assert on and on[0]["username"] == "admin" and on[0]["target"] == "watcher"
    reads = {x["action"]: x for x in log if x["username"] == "watcher"}
    assert reads["docker_logs"]["target"] == "web" and reads["docker_logs"]["detail"] == "node-a"
    assert reads["kube_logs"]["target"] == "app/pod/web-0" and reads["kube_logs_prev"]["detail"] == "node-a"
    assert reads["backup_unit_journal"]["target"].startswith("nginx.service:journal")
    assert not any(x["username"] == "watcher" and x["action"] in ("docker_restart", "kube_delete_pod")
                   for x in log)


async def test_viewer_cannot_read_others_command_results(client, auth_headers):
    """Лог, который запросил админ, учетке только для просмотра по номеру команды не прочитать."""
    sid = await _server(client, auth_headers)
    uid, vh = await _viewer(client, auth_headers)
    base = f"/api/servers/{sid}"
    adm = (await client.post(f"{base}/docker/command", json=_docker("logs"), headers=auth_headers)).json()["id"]
    assert (await client.get(f"{base}/docker/command/{adm}", headers=vh)).status_code == 404
    await _set_logs(client, auth_headers, uid, True)
    assert (await client.get(f"{base}/docker/command/{adm}", headers=vh)).status_code == 404
    mine = (await client.post(f"{base}/docker/command", json=_docker("logs"), headers=vh)).json()["id"]
    assert (await client.get(f"{base}/docker/command/{mine}", headers=vh)).status_code == 200
    # галку сняли - и свое уже не прочитать
    await _set_logs(client, auth_headers, uid, False)
    assert (await client.get(f"{base}/docker/command/{mine}", headers=vh)).status_code == 404
    r = await client.post(f"{base}/docker/command", json=_docker("logs"), headers=vh)
    assert r.status_code == 403 and r.json()["detail"] == LOGS_CLOSED
    off = [x for x in await _audit(client, auth_headers) if x["action"] == "user_logs_off"]
    assert off and off[0]["username"] == "admin" and off[0]["target"] == "watcher"
    # админ свое и чужое видит, как раньше
    assert (await client.get(f"{base}/docker/command/{mine}", headers=auth_headers)).status_code == 200


async def test_recreated_account_does_not_read_command_results_of_the_deleted_one(client, auth_headers):
    """Учетку удалили и завели заново под тем же именем: логи, запрошенные прежней, ей чужие."""
    sid = await _server(client, auth_headers)
    base = f"/api/servers/{sid}"
    uid, vh = await _viewer(client, auth_headers, name="twin")
    await _set_logs(client, auth_headers, uid, True)
    old = (await client.post(f"{base}/docker/command", json=_docker("logs"), headers=vh)).json()["id"]
    assert (await client.delete(f"/api/users/{uid}", headers=auth_headers)).status_code == 204
    _, factory = create_engine_and_factory(os.environ["KERVAX_DB_URL"])
    async with factory() as s:  # прежняя учетка поставила команду раньше, чем завели новую
        await s.execute(sa_update(DockerCommand).where(DockerCommand.id == old)
                        .values(created_at=datetime.now(timezone.utc) - timedelta(hours=1)))
        await s.commit()
    uid, vh = await _viewer(client, auth_headers, name="twin")
    await _set_logs(client, auth_headers, uid, True)
    assert (await client.get(f"{base}/docker/command/{old}", headers=vh)).status_code == 404
    mine = (await client.post(f"{base}/docker/command", json=_docker("logs"), headers=vh)).json()["id"]
    assert (await client.get(f"{base}/docker/command/{mine}", headers=vh)).status_code == 200


async def test_admin_and_editor_as_before(client, auth_headers):
    sid = await _server(client, auth_headers)
    base = f"/api/servers/{sid}"
    for body in (_docker("logs"), _docker("restart")):
        assert (await client.post(f"{base}/docker/command", json=body, headers=auth_headers)).status_code == 200
    for body in (_kube("logs"), _kube("delete_pod")):
        assert (await client.post(f"{base}/kube/command", json=body, headers=auth_headers)).status_code == 200
    assert (await client.post(f"{base}/backup/command", json=JOURNAL, headers=auth_headers)).status_code == 200
    r = await client.post("/api/users", json={"username": "ed", "password": PW, "role": "editor"}, headers=auth_headers)
    assert r.status_code == 201
    eh = {"Authorization": "Bearer " + (await client.post(
        "/api/auth/login", json={"username": "ed", "password": PW})).json()["access_token"]}
    assert (await client.post(f"{base}/docker/command", json=_docker("restart"), headers=eh)).status_code == 200
    assert (await client.post(f"{base}/docker/command", json=_docker("logs"), headers=eh)).status_code == 200


async def test_flag_only_for_viewer(client, auth_headers):
    """Галка живет только у учетки только для просмотра: другой роли она не нужна, а при смене
    роли снимается, чтобы при возврате к просмотру логи не открылись сами."""
    r = await client.post("/api/users", json={"username": "ed", "password": PW, "role": "editor",
                                              "can_read_logs": True}, headers=auth_headers)
    assert r.status_code == 201 and r.json()["can_read_logs"] is False
    uid, _ = await _viewer(client, auth_headers, can_read_logs=True)
    users = {u["username"]: u for u in (await client.get("/api/users", headers=auth_headers)).json()}
    assert users["watcher"]["can_read_logs"] is True
    assert (await client.patch(f"/api/users/{uid}", json={"role": "editor"}, headers=auth_headers)).json()["can_read_logs"] is False
    assert (await client.patch(f"/api/users/{uid}", json={"role": "viewer"}, headers=auth_headers)).json()["can_read_logs"] is False
    acts = [x["action"] for x in await _audit(client, auth_headers) if x["target"] == "watcher"]
    assert "user_logs_on" in acts and "user_logs_off" in acts
    # саму себе галку учетка не поставит
    _, vh = await _viewer(client, auth_headers, name="other")
    assert (await client.patch(f"/api/users/{uid}", json={"can_read_logs": True}, headers=vh)).status_code == 403


async def test_impersonation_still_read_only(client, auth_headers):
    """Админ под учеткой с галкой смотрит глазами пользователя: команды, и логи тоже, не уходят."""
    sid = await _server(client, auth_headers)
    uid, _ = await _viewer(client, auth_headers, can_read_logs=True)
    r = await client.post(f"/api/users/{uid}/impersonate", headers=auth_headers)
    assert r.status_code == 200, r.text
    imp = {"Authorization": f"Bearer {r.json()['access_token']}"}
    r = await client.post(f"/api/servers/{sid}/docker/command", json=_docker("logs"), headers=imp)
    assert r.status_code == 403


LINE = "panic: cannot charge card of internal-user"


def _pod(name: str, now: datetime, **last) -> dict:
    return {"ns": "shop", "name": name, "owner": "StatefulSet", "ctrl": name[:-2], "phase": "Running", "ready": True,
            "restarts": 9, "last": {"c": "app", "x": 1, "t": int(now.timestamp()) - 60, **last}}


async def test_line_of_a_restarted_pod_is_hidden_from_a_viewer_without_logs(client, auth_headers):
    """Чем кончился под, видно всем, а строку его лога и ответ пробы - только тем, кому открыты логи: карточка,
    "Что сломано", история, отчет, хронология, поиск, заглушки."""
    from tests.test_api_access import _report, _server as reporting

    sid, ah = await reporting(client, auth_headers, "node-a")
    uid, vh = await _viewer(client, auth_headers)
    now = datetime.now(timezone.utc)
    pods = [_pod("api-0", now, r="Error", log=LINE), _pod("web-0", now, r="Error", x=137, msg=LINE),
            _pod("bot-0", now, probe="liveness", pmsg=f"Liveness probe failed: {LINE}"), _pod("job-0", now, r="Error", x=-1, log=LINE)]
    kube = {"access": True, "pods_complete": True, "pods": pods}
    r = await client.post("/api/agent/report", json=_report(agent_version="2.90.0", kube=kube), headers=ah)
    assert r.status_code == 200, r.text
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        srv = await s.get(Server, sid)
        srv.last_report = {**srv.last_report, "kube": kube}
        srv.alert_state = {**(srv.alert_state or {}), "restarts": {f"pod:shop/{p['name']}": {
            "rc": 9, "last": p["last"], "ev": [[(now - timedelta(hours=h)).isoformat(), 1, p["last"]] for h in range(7, 0, -1)]}
            for p in pods}}
        texts = [x["text"] for x in restarts.problems(srv, now)]
        assert len(texts) == 4 and all(LINE in t for t in texts), texts
        srv.alert_state = {**srv.alert_state, "mute_live": {k: {"on": 1, "t": now.isoformat(), "w": texts[0]}
                                                            for k in ("", "kube_restarts", "restarts:pod:shop/api")}}
        srv.alert_mutes = ["restarts:pod:shop/api"]
        for kind in ("kube_restarts", "kube_restarts@tg"):
            s.add(AlertEvent(kind=kind, target="node-a", section="servers", grp="", recovery=False, ts=now,
                             text="🟠 node-a — " + "\n".join(texts)))
        await s.commit()
    urls = [u.replace("{server_id}", str(sid)) for u, ops in client._transport.app.openapi()["paths"].items() if "get" in ops]  # noqa: SLF001
    urls = sorted(u for u in urls if "{" not in u) + ["/api/alert-history?days=30", f"/api/servers/{sid}/timeline?days=30",
                                                      "/api/report?days=30", "/api/search?q=cannot+charge"]

    async def shown(h) -> dict[str, str]:
        return {u: t for u in urls if "internal-user" in (t := (await client.get(u, headers=h)).text)}

    async def found(h, q: str) -> int:
        return len((await client.get("/api/alert-history", params={"q": q}, headers=h)).json()["events"])

    open_to = await shown(auth_headers)
    assert {"/api/alert-history?days=30", f"/api/servers/{sid}/timeline?days=30", f"/api/servers/{sid}",
            "/api/report?days=30", "/api/servers"} <= set(open_to), set(open_to)
    assert not await shown(vh)
    assert await found(auth_headers, "internal-user") == 2 and await found(vh, "internal-user") == 0
    card = (await client.get(f"/api/servers/{sid}", headers=vh)).json()
    whys = {p["name"]: p["why"] for p in card["kube_restarts"]["pods"]}
    assert whys == {"api-0": "exit 1", "web-0": "exit 137 (SIGKILL)", "bot-0": "убит по liveness-пробе", "job-0": "exit -1"}
    history = (await client.get("/api/alert-history?days=30", headers=vh)).json()["events"][0]["text"]
    for cause in ("под shop/api-0 перезапускался", ": exit 1", "exit 137 (SIGKILL)", "убит по liveness-пробе"):
        assert cause in history, history
    await _set_logs(client, auth_headers, uid, True)
    assert set(await shown(vh)) >= {f"/api/servers/{sid}", "/api/alert-history?days=30"} and await found(vh, "internal-user") == 2


def test_no_way_a_pod_ends_shows_its_line():
    """Любой код выхода, в том числе отрицательный, и любая строка: в карточке, истории, личном и коротком сообщении."""
    after = "\nпод shop/b-0 перезапускался 5 раз за сутки: exit 3"
    for code, reason, probe, line in itertools.product(
            (0, 1, 137, 255, -1, -1073741819, 3221225477), ("Error", "", "Completed", "StartError"), ("", "liveness", "startup"),
            (LINE, f"a: {LINE}", f"({LINE})", f"exit 2 (x): {LINE}", f"x\ny {LINE}", f"<b>{LINE}</b> & {LINE}", f"\u2028{LINE}")):
        why = restarts.cause({"x": code, "r": reason, "probe": probe, "pmsg" if probe else "log": line})[1]
        text = f"под shop/a-0 перезапускался 7 раз за сутки: {why}"
        msg = collector._server_alert_text("kube_restarts", "node-a", text + after, "https://panel.example.com/x", short=restarts.tg_short(
            [{"key": "pod:shop/a", "kind": "pod", "name": "shop/a", "n": 7, "text": text}]))
        out = alerts.without_log_text(msg)
        history = alert_what.for_viewer(text + after, "kube_restarts")
        for shown in (alert_what.without_exit_lines(why), history, str(out), out.full, out.line):
            assert "internal-user" not in shown, (why, shown)
        assert history.endswith(after) and "exit 3" in out.full, (why, history)
    assert restarts.cause_short(f"exit 1 (a (b) c): {LINE}") == "exit 1 (a (b) c)"


def test_line_of_a_restarted_pod_is_cut_from_a_private_message():
    text = ('🟠 <a href="https://panel.example.com/x">node-a</a>\n<b>под shop/api-0 перезапускался 7 раз за сутки: exit 1 (Error '
            f'x): {LINE} &lt;x&gt;; exit 2: y</b>\nпод shop/web-0 перезапускался 5 раз за сутки: exit 137 (SIGKILL)')
    out = alerts.without_log_text(alerts.Msg(text, "servers", "", "kube_restarts", full=text))
    want = text.replace(f": {LINE} &lt;x&gt;; exit 2: y", "")
    assert str(out) == want and out.full == want
    for same in ("под a/b перезапускался 5 раз за сутки: OOMKilled при лимите 512Mi", "под a/b перезапускался: exit 1 (Err: x)",
                 "поды перезапускаются пачками: 3 раза за сутки по 4 разом (a, b, c) - подвисает нода n: память 30%"):
        assert alert_what.for_viewer(same, "kube_restarts") == same
    assert alert_what.for_viewer("x: exit 1: y", "units") == "x: exit 1: y"
