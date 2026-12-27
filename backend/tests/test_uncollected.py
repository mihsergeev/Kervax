"""Агент 2.83 говорит, чего не узнал (uncollected, nodeports_complete и соседи): открытые алерты ждут, новых
нет, а в отчете остается прежнее, а не пустота."""
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app import collector, disk_forecast, uncollected
from app.models import Server
from tests.test_alert_observation_gaps import _server
from tests.test_alert_repeat import _env, _tick

GB = 10**9
S = "s3cr3t-example"


def _rep(now, **kw):
    return {"agent_version": "2.83", "disks": [{"mount": "/", "total": 100 * GB, "used": 97 * GB, "avail": 3 * GB}],
            "backup": {"present": True, "restic_found": True, "configured": True, "timer_enabled": True, "timer_active": True,
                       "metric_present": True, "success": 0, "last_backup_ts": int(now.timestamp()) - 3 * 86400}, **kw}


async def _open(factory, cfg, now, rep):
    for _ in range(45):
        now += timedelta(minutes=1)
        await _tick(factory, cfg, now, rep(now))
    return now


@pytest.mark.parametrize("blank", ["last", "null"])
async def test_unknown_backup_keeps_alerts(tmp_path, monkeypatch, blank):
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        now = await _open(factory, cfg, datetime.now(timezone.utc) + timedelta(days=1), _rep)
        st = (await _server(factory)).alert_state
        assert st.get("backup_failed") and st.get("backup_stale") and st.get("disk")
        n = len(sent)
        for i in range(60):  # источники молчат больше суток
            now += timedelta(minutes=30)
            rep = _rep(now, uncollected=["backup", "clock", "disks", "llm", "services"])
            if blank == "null":
                rep["backup"] = None
            await _tick(factory, cfg, now, rep)
        st = (await _server(factory)).alert_state
        assert sent[n:] == [] and st.get("backup_failed") and st.get("backup_stale") and st.get("disk")
        assert not st.get("backup_missing")
        for _ in range(45):  # узнали: бэкап прошел - отбои приходят
            now += timedelta(minutes=1)
            rep = _rep(now)
            rep["backup"] |= {"success": 1, "last_backup_ts": int(now.timestamp()) - 60}
            await _tick(factory, cfg, now, rep)
        st = (await _server(factory)).alert_state
        assert not st.get("backup_failed") and not st.get("backup_stale"), st
    finally:
        await engine.dispose()


async def test_unknown_backup_does_not_open_missing(tmp_path, monkeypatch):
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        async with factory() as s:
            await s.execute(update(Server).values(backup_not_required=False, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc)))
            await s.commit()
        now = datetime.now(timezone.utc) + timedelta(days=1)
        for _ in range(60):
            now += timedelta(minutes=30)
            await _tick(factory, cfg, now, _rep(now, backup=None, uncollected=["backup"]))
        assert not (await _server(factory)).alert_state.get("backup_missing")
        for _ in range(60):  # а это уже "бэкапа нет"
            now += timedelta(minutes=30)
            await _tick(factory, cfg, now, _rep(now, backup=None))
        assert (await _server(factory)).alert_state.get("backup_missing")
    finally:
        await engine.dispose()


async def test_unknown_disks_keep_forecast(tmp_path, monkeypatch):
    engine, factory, _cfg, _sent = await _env(tmp_path, monkeypatch)
    try:
        now = datetime.now(timezone.utc)
        old = {"ts": int(now.timestamp()) - 7200, "items": [{"mount": "/", "kind": "space", "pct": 97, "rate": 1, "eta_h": 9}]}
        async with factory() as s:
            await s.execute(update(Server).values(disk_forecast=old, last_seen=now, last_report=_rep(now, uncollected=["disks"])))
            await s.commit()
        await disk_forecast.update_disk_forecasts(factory, now)
        assert (await _server(factory)).disk_forecast == old
        async with factory() as s:
            await s.execute(update(Server).values(last_report=_rep(now)))
            await s.commit()
        await disk_forecast.update_disk_forecasts(factory, now)
        assert (await _server(factory)).disk_forecast["ts"] == int(now.timestamp())
    finally:
        await engine.dispose()


KUBE = {"present": True, "access": True, "nodeports_complete": True, "volumes_complete": True, "routes_complete": True,
        "nodeports": [{"ns": "demo", "name": "web", "type": "NodePort", "port": 80, "node_port": 30080}],
        "volumes": [{"name": "pv1", "kind": "hostPath", "path": "/srv/pv1"}],
        "route_hosts": {"demo/web": {"h": ["shop.example.test"], "n": 1}}}
WEB = [{"kind": "ingress-nginx", "source": "kubernetes", "sites": ["shop.example.test"]}, {"kind": "nginx", "sites": ["a.example.test"]}]
SILENT = {"present": True, "access": True, "nodeports_complete": False, "volumes_complete": False, "routes_complete": False}


def test_kube_sections_survive_silence_but_not_forever():
    rep = {"kube": dict(SILENT), "web_services": [{"kind": "ingress-nginx"}, {"kind": "nginx", "sites": ["a.example.test"]}]}
    uncollected.carry({"kube": KUBE, "web_services": WEB}, rep, 1000)
    assert {k: rep["kube"][k] for k in ("nodeports", "volumes", "route_hosts")} == {
        k: KUBE[k] for k in ("nodeports", "volumes", "route_hosts")}
    assert rep["web_services"] == WEB and rep[uncollected.KEPT] == {"nodeports": 1000, "volumes": 1000, "route_hosts": 1000}
    # кластер молчит дальше: срок считается от первого раза, а не от прошлого отчета
    nxt = {"kube": dict(SILENT, access=False), "web_services": []}
    uncollected.carry(rep, nxt, 1000 + uncollected.KEEP)
    assert nxt["kube"]["nodeports"] == KUBE["nodeports"] and nxt["web_services"] == WEB[:1]
    assert nxt[uncollected.KEPT]["nodeports"] == 1000
    last = {"kube": dict(SILENT), "web_services": []}
    uncollected.carry(nxt, last, 1001 + uncollected.KEEP)
    assert "nodeports" not in last["kube"] and last["web_services"] == [] and uncollected.KEPT not in last


@pytest.mark.parametrize("kube", [
    {"present": True, "access": True, "nodeports_complete": True, "volumes_complete": True, "routes_complete": True},  # сервис удалили
    {"present": True, "access": True},  # агент до 2.83
    None, "x", {"present": False}])
def test_read_sections_are_not_kept(kube):
    rep = {"kube": kube, "web_services": []}
    want = json.loads(json.dumps(rep))
    uncollected.carry({"kube": KUBE, "web_services": WEB}, rep, 1000)
    assert rep == want


def test_odd_values():
    for odd in ("x", 5, {"a": 1}, [None, 7, "nope"], None):
        rep = {"uncollected": odd, "kube": dict(SILENT)}
        uncollected.carry({"kube": "x", uncollected.KEPT: "x"}, rep, 1000)
        assert "uncollected" not in rep and uncollected.problem(rep) == ""
    uncollected.carry(None, {}, 1000)
    assert uncollected.problem(None) == ""


async def test_report_keeps_known_and_shows_the_gap(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "k1"}, headers=auth_headers)
    sid, head = r.json()["server"]["id"] if "server" in r.json() else r.json()["id"], {"Authorization": f"Bearer {r.json()['token']}"}
    now = datetime.now(timezone.utc)
    ok = _rep(now, kube=KUBE, web_services=WEB, services=[{"kind": "rabbitmq", "source": "mq", "queues": []}], llm=[{"engine": "vllm", "ok": True}])
    assert (await client.post("/api/agent/report", json=ok, headers=head)).status_code == 200
    miss = {"agent_version": "2.83", "disks": ok["disks"], "backup": None, "kube": SILENT, "web_services": [],
            "uncollected": ["backup", "disks", "llm", "services", "нет такого"]}
    assert (await client.post("/api/agent/report", json=miss, headers=head)).status_code == 200
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        rep = (await s.scalars(select(Server))).one().last_report
    assert rep["backup"]["metric_present"] and rep["services"] and rep["llm"] and rep["kube"]["nodeports"] == KUBE["nodeports"]
    assert rep["uncollected"] == ["backup", "disks", "llm", "services"] and rep["web_services"] == WEB[:1]
    assert set(rep[uncollected.SINCE]) == set(rep["uncollected"])
    texts = [p["text"] for p in (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()["problems"]]
    assert "агент давно не может собрать: бэкап, диски, LLM-сервисы, очереди и базы - показано прежнее" in texts, texts
    assert (await client.post("/api/agent/report", json=ok, headers=head)).status_code == 200
    async with factory() as s:
        rep = (await s.scalars(select(Server))).one().last_report
    assert not {"uncollected", uncollected.SINCE, uncollected.KEPT} & set(rep)


def _late(now, h, *src):
    return {"uncollected": list(src), uncollected.SINCE: {k: now.timestamp() - h * 3600 for k in src}}


async def test_a_day_of_silence_is_an_alert(tmp_path, monkeypatch):
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)

    async def ticks(rep, n=17):
        nonlocal now
        for _ in range(n):
            now += timedelta(minutes=1)
            await _tick(factory, cfg, now, rep(now))
        return (await _server(factory)).alert_state.get(uncollected.KIND)

    try:
        now = datetime.now(timezone.utc) + timedelta(days=1)
        async with factory() as s:
            await s.execute(update(Server).values(backup_not_required=False))
            await s.commit()
        ok = _rep(now)["disks"][0] | {"used": 40 * GB, "avail": 60 * GB}

        def rep(h, *src):
            return lambda t: _rep(t, disks=[ok], backup=None, **(_late(t, h, *src) if src else {}))

        assert not await ticks(rep(23, "backup", "llm")) and not [x for x in sent if "не видит" in str(x)]
        assert await ticks(rep(25, "backup", "llm")) == 1
        said = [str(x) for x in sent if "не видит" in str(x)]
        assert len(said) == 1 and "бэкап, LLM-сервисы" in said[0], sent
        assert await ticks(rep(26, "backup", "llm")) == 1 and len([x for x in sent if "не видит" in str(x)]) == 1
        n = len(sent)
        assert not await ticks(rep(0))
        assert any("снова собирает" in str(x) for x in sent[n:]), sent[n:]
        # заглушенный вид молчит, "не требуется бэкап" и заглушенные алерты источника - тоже
        n = len(sent)
        async with factory() as s:
            await s.execute(update(Server).values(alert_mutes=[uncollected.KIND]))
            await s.commit()
        await ticks(rep(30, "backup"))
        async with factory() as s:
            await s.execute(update(Server).values(alert_mutes=["llm"], backup_not_required=True))
            await s.commit()
        assert not await ticks(rep(30, "backup", "llm"))
        assert not [x for x in sent[n:] if "не видит" in str(x)], sent[n:]
    finally:
        await engine.dispose()


@pytest.mark.parametrize("why", ["mutes", "agent", "dev", "alive"])
async def test_close_is_said_only_when_the_source_answered(tmp_path, monkeypatch, why):
    """Источники глушат, агента откатили, сервер стал сервером разработки - отбоя нет, ожили - есть"""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        now = datetime.now(timezone.utc) + timedelta(days=1)
        ok = _rep(now)["disks"][0] | {"used": 40 * GB, "avail": 60 * GB}
        src = ("llm", "services") if why == "dev" else ("backup", "llm")
        async with factory() as s:
            await s.execute(update(Server).values(backup_not_required=False))
            await s.commit()

        def rep(t, blind=True, **kw):
            return _rep(t, disks=[ok], backup=None, **(_late(t, 30, *src) if blind else {}), **kw)

        now = await _open(factory, cfg, now, rep)
        assert (await _server(factory)).alert_state.get(uncollected.KIND) == 1
        n, new = len(sent), {"mutes": {"alert_mutes": ["backup_failed", "backup_stale", "llm"]}, "dev": {"alert_mode": "dev"}}
        if why in new:
            async with factory() as s:
                await s.execute(update(Server).values(**new[why]))
                await s.commit()
        last = {"agent": lambda t: rep(t, False) | {"agent_version": "2.82"}, "alive": lambda t: rep(t, False)}.get(why, rep)
        await _open(factory, cfg, now, last)
        assert not (await _server(factory)).alert_state.get(uncollected.KIND)
        assert len([x for x in sent[n:] if "снова собирает" in str(x)]) == (why == "alive"), sent[n:]
    finally:
        await engine.dispose()


def test_dev_server_is_silent_about_apps_only():
    def srv(mode, *src):
        return Server(name="d", alert_mode=mode, alert_mutes=[], last_report=_late(datetime.fromtimestamp(10**9, timezone.utc), 30, *src))

    assert uncollected.condition(srv("dev", "llm", "services"), {}, 10**9) is None
    assert uncollected.condition(srv("prod", "llm", "services"), {}, 10**9)[1]["sig"] == ["llm", "services"]
    assert uncollected.condition(srv("dev", "llm", "disks", "backup"), {}, 10**9)[1]["sig"] == ["backup", "disks"]


def test_words_of_many_dumps_are_dropped(monkeypatch):
    """Маска слов стоит дорого: тысячи дампов от злой ноды держали прием десять секунд"""
    from app import backup_state, secret_masks

    calls = []
    real = secret_masks._mask
    monkeypatch.setattr(secret_masks, "_mask", lambda v, pod=False: calls.append(1) or real(v, pod))
    word = {"error_why": "memory", "warn": "dbprops", "legacy": "edited"}
    dumps = [{"engine": "pg", "n": i, **(word if i >= 5 else {})} for i in range(3200)]
    got = backup_state.clean_reasons({"dumps": dumps})["dumps"]
    assert len(calls) <= 200 and len(got) == 3200 and got[:55] == dumps[:55]
    assert got[55:] == [{"engine": "pg", "n": i} for i in range(55, 3200)]


def test_silence_is_counted_from_its_start():
    a = {"uncollected": ["backup", "llm"]}
    uncollected.carry({}, a, 1000)
    b = {"uncollected": ["backup", "clock"], uncollected.SINCE: {"backup": 1}}  # чужому сроку в отчете не верим
    uncollected.carry(a, b, 5000)
    assert b[uncollected.SINCE] == {"backup": 1000, "clock": 5000}
    c = {}
    uncollected.carry(b, c, 9000)
    assert uncollected.SINCE not in c


def test_run_of_a_unit_without_metric_is_kept():
    """Метрики restic нет, systemd молчит: итог прошлого прогона - из прежнего отчета"""
    run = {"ts_source": "systemd", "service_result": "exit-code", "last_backup_ts": 500, "duration_sec": 7}
    base = {"present": True, "configured": True, "metric_present": False}
    rep = {"backup": dict(base), "uncollected": ["backup"]}
    uncollected.carry({"backup": {**base, **run, "timer_enabled": True}}, rep, 1000)
    assert rep["backup"] == {**base, **run}
    rep = {"backup": dict(base)}  # агент ответил: юнит не запускался
    uncollected.carry({"backup": {**base, **run}}, rep, 1000)
    assert rep["backup"] == base


def test_recheck_moves_or_drops_the_kept_mark():
    prev = {"kube": {**KUBE, **SILENT, "nodeports": KUBE["nodeports"]}, "web_services": [], uncollected.KEPT: {"nodeports": 10, "volumes": 10}}
    read = {**prev, "kube": dict(KUBE)}  # разовая проверка прочитала кластер целиком
    uncollected.carry(prev, read, 1000)
    assert uncollected.KEPT not in read
    other = dict(prev)  # проверяли другое: срок идет дальше
    uncollected.carry(prev, other, 1000)
    assert other[uncollected.KEPT] == {"nodeports": 10, "volumes": 10}
    # раздел замолчал снова: сутки считаются заново
    again = {"kube": dict(SILENT), "web_services": []}
    uncollected.carry(read, again, 50 + uncollected.KEEP)
    assert again["kube"]["nodeports"] and again[uncollected.KEPT]["nodeports"] == 50 + uncollected.KEEP


async def test_dump_reasons_are_accepted(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "k2"}, headers=auth_headers)
    head = {"Authorization": f"Bearer {r.json()['token']}"}
    bk = {"present": True, "configured": True, "missing": ["/srv/data", 5, "x" * 900], "dumps": [
        {"engine": "pg", "error_ts": 5, "error_why": "memory", "warn": "routines dbprops", "legacy": "edited"},
        {"engine": "mysql", "error_why": ["x"], "warn": "y" * 900, "legacy": f"psql postgres://app:{S}@192.0.2.5/app"}]}
    assert (await client.post("/api/agent/report", json={"agent_version": "2.83", "backup": bk}, headers=head)).status_code == 200
    async with client._transport.app.state.session_factory() as s:
        got = (await s.scalars(select(Server))).one().last_report["backup"]
    assert got["dumps"][0] == bk["dumps"][0]
    assert "error_why" not in got["dumps"][1] and len(got["dumps"][1]["warn"]) <= 70 and S not in got["dumps"][1]["legacy"]
    assert got["missing"][0] == "/srv/data" and len(got["missing"]) == 2 and len(got["missing"][1]) <= 260


async def test_fields_the_panel_dropped_are_told_once(tmp_path, monkeypatch):
    """Поле выбрасывает прием, а не агент: о том, что алерты по нему ждут, говорит тот же алерт, один раз."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        now, prev = datetime.now(timezone.utc) + timedelta(days=1), {}
        for i in range(120):
            now += timedelta(minutes=5 if i < 60 else 60)
            rep = {"ingest_failed": ["docker.containers", "docker.version"], "docker": {"present": True, "access": True}}
            uncollected.carry(prev, rep, now.timestamp())
            prev = rep = uncollected.note(rep, now.timestamp())
            await _tick(factory, cfg, now, rep)
            assert bool(sent) >= (i > 30) and (i > 11 or not sent)  # больше часа, а не сутки
        assert len(sent) == 1 and "Панель не читает часть отчета" in str(sent[0]), sent
        assert "Docker: контейнер упал" in sent[0].full and "docker.containers" in sent[0].full
        assert "docker.version" not in sent[0].full
        # поле без алертов (версия) и целый отчет - говорить не о чем
        for i in range(60):
            now += timedelta(minutes=1)
            only = {"ingest_failed": ["docker.version"]}
            uncollected.carry(prev, only, now.timestamp())
            prev = only = uncollected.note(only, now.timestamp())
            await _tick(factory, cfg, now, only)
            assert i > 28 or len(sent) == 1
        assert uncollected.UNREAD not in only
        assert len(sent) == 2 and sent[1].recovery and "снова читается целиком" in str(sent[1])
    finally:
        await engine.dispose()


@pytest.mark.parametrize("every,hours", [(2, 2), (3, 3), (20, 20)])
async def test_field_unread_in_some_reports_is_told_by_the_total_time(tmp_path, monkeypatch, every, hours):
    """Кривой каждый второй (третий, двадцатый) отчет: алерты ждут и так. Время копится, целый отчет его не
    обнуляет, а между ними нет ни отбоя, ни повторов."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        now, prev, told = datetime.now(timezone.utc).replace(minute=0, second=0) + timedelta(days=1), {}, None
        start = now
        for i in range(60 * (hours + 4)):
            now += timedelta(minutes=1)
            rep = {"docker": {"present": True, "access": True, "containers_complete": True, "containers": []}}
            if i % every == 0:
                rep["ingest_failed"] = ["docker.containers.state"]
            uncollected.carry(prev, rep, now.timestamp())
            prev = rep = uncollected.note(rep, now.timestamp())
            if i % 5 == 0 or not sent:
                await _tick(factory, cfg, now, rep)
            if sent and told is None:
                told = (now - start).total_seconds() / 3600
        assert len(sent) == 1 and hours <= told <= hours + 1.3, (told, sent)  # срок до начала часа и выдержка
        assert "docker.containers.state" in sent[0].full
    finally:
        await engine.dispose()


def test_unread_time_stops_while_the_server_is_silent():
    bad = {"ingest_failed": ["docker.containers.state"]}
    rep = uncollected.note(uncollected.note(bad, 0), 60)
    assert rep[uncollected.UNREAD]["sum"] == 60
    rep = uncollected.note(rep, 60 + 50 * 3600)  # двое суток не на связи
    assert rep[uncollected.UNREAD]["sum"] == 660 and "due" not in rep[uncollected.UNREAD]
    # отметка не вытесняется разовой проверкой и не берется из присланного
    one = {uncollected.UNREAD: {"due": 0}}
    uncollected.carry(rep, one, 1)
    assert one[uncollected.UNREAD] == rep[uncollected.UNREAD]
    uncollected.carry({}, one, 1)
    assert uncollected.UNREAD not in one
    assert uncollected.note({"ingest_failed": ["docker.version"]}, 5) == {"ingest_failed": ["docker.version"]}


def _unread(name, rep, **kw):
    for t in range(0, 7200, 60):
        rep = uncollected.note(rep, t)
    srv = Server(id=len(name), name=name, token_hash="x", last_report=rep, **kw)
    return srv, uncollected.condition(srv, {}, 3 * 3600)


def test_suspended_alerts_name_the_field_and_the_record():
    box = [{"name": "web", "ingest_lost": ["state"]}, {"name": "db"}, {"name": "job", "ingest_lost": ["state", "exit"]}]
    rep = {"ingest_failed": ["docker.containers.state", "kube_expiry.expires", "extras.backup-server.repos.check_ts"],
           "docker": {"containers": box}, "kube_expiry": [{"kind": "cert", "where": "shop/tls", "ingest_lost": ["expires"]}],
           "extras": {"backup-server": {"repos": {"web-a": {"ingest_lost": ["check_ts"]}, "db": {"check_ts": 1}}}}}
    srv, (lvl, ctx) = _unread("a", rep, alert_mutes=["docker_sock"])
    assert lvl == 1 and ctx["items"]["fields"] == [
        "docker.containers.state (web, job)", "kube_expiry.expires (shop/tls)", "extras.backup-server.repos.check_ts (web-a)"]
    assert "Docker: контейнер упал" in ctx["detail"] and "docker.containers.state (web, job)" in ctx["detail"]
    held = uncollected.held(srv)[0]
    assert "Kubernetes: истекает срок" in held and "Docker: внешний прокси с docker-сокетом" not in held
    # все виды этого поля заглушены - говорить не о чем
    assert _unread("b", {"ingest_failed": ["kube_expiry.expires"]}, alert_mutes=["kube_expiry"])[1] is None


def _said(i, rep):
    from app import collector, srv_short

    srv, (lvl, ctx) = _unread(f"node-{i}", rep)
    return collector._server_alert_text("agent_blind", srv.name, ctx["detail"], ref=f"srv:{i}",
                                        short=srv_short.short("agent_blind", ctx, srv, ctx["detail"], lvl))


def test_many_servers_with_unread_fields_make_one_message():
    """Панель перестала понимать поле у половины парка, у части - другое: одно сообщение."""
    from app import alerts

    def rep(i, path):
        return {"ingest_failed": [path], "docker": {"containers": [{"name": f"web-{i}", "ingest_lost": ["state"]}]}}

    paths = ["docker.containers.state", "docker.containers.state", "kube_expiry.expires", "llm"]
    msg, = alerts.merge_storm([_said(i, rep(i, p)) for i, p in enumerate(paths)])
    text = str(msg)
    assert "4 сервера" in text and "Панель не читает часть отчета" in text and "node-0" in text
    assert "docker.containers.state" in text and "kube_expiry.expires" in text and "web-0" not in text
    assert all(f"node-{i}" in msg.full for i in range(4)) and "web-1" in msg.full and "llm" in msg.full
    # у всех одно и то же: слова прежние
    same, = alerts.merge_storm([_said(i, rep(0, paths[0])) for i in range(3)])
    assert "3 сервера" in str(same) and "Поля: docker.containers.state (web-0)" in str(same)


def test_card_says_which_alerts_are_suspended():
    from app import report_data

    srv, _ = _unread("a", {"ingest_failed": ["kube_expiry.expires"]})
    p = report_data.ingest_problem(srv.last_report["ingest_failed"], uncollected.some(uncollected.held(srv)[0], 6))
    assert p["text"] == "часть отчета агента не принята (kube_expiry.expires), приостановлены алерты: Kubernetes: истекает срок"
    assert "приостановлены" not in report_data.ingest_problem(["docker.version"])["text"]


def test_marks_of_dropped_fields_travel_with_the_kept_block():
    """Прежний блок без выброшенного поля - не целый блок: отметка едет с ним, пока источник не ответит."""
    prev = {"services": [{"kind": "rabbitmq"}], "llm": [{"kind": "ollama"}], "backup": {"ts_source": "systemd"},
            "ingest_failed": ["backup.service_result", "docker.containers", "services.queues"]}
    rep = {"uncollected": ["services", "llm", "backup"], "backup": {"present": True}, "ingest_failed": ["kube.nodes"]}
    uncollected.carry(prev, rep, 1000.0)
    assert rep["ingest_failed"] == ["backup.service_result", "kube.nodes", "services.queues"]
    again = {"uncollected": ["services"]}  # молчит дальше
    uncollected.carry(rep, again, 2000.0)
    assert again["ingest_failed"] == ["services.queues"] and again["uncollected_since"] == {"services": 1000.0}
    fresh = {"services": [{"kind": "rabbitmq", "queues": []}]}  # ответил сам
    uncollected.carry(again, fresh, 3000.0)
    assert set(fresh) == {"services"}
    uncollected.carry({"services": [1], "ingest_failed": "x"}, odd := {"uncollected": ["services"]}, 1.0)
    assert "ingest_failed" not in odd


async def test_queue_alert_survives_a_dropped_field_and_then_silence(tmp_path, monkeypatch):
    """Поле очередей было кривым, следом источник замолчал: отбоя нет, пока очередь не увидели разобранной."""
    from app import report_shape
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)

    def rep(ready, junk=False):
        q = {"name": "jobs", "vhost": "/", "ready": ready, "unacked": 0, "consumers": 1}
        r = {"services": [{"kind": "rabbitmq", "source": "mq", "queues": 5 if junk else [q]}]}
        if odd := report_shape.clean(r):
            r["ingest_failed"] = odd
        return r

    try:
        async with factory() as s:
            await s.execute(update(Server).values(queue_alert_depth=1000, alert_mutes=["queue_stuck"]))
            await s.commit()
        now, prev = datetime.now(timezone.utc) + timedelta(days=1), {}

        async def run(n, make):
            nonlocal now, prev
            for _ in range(n):
                now += timedelta(minutes=5)
                r = make()
                uncollected.carry(prev, r, now.timestamp())
                prev = r
                await _tick(factory, cfg, now, r)

        await run(9, lambda: rep(5000))
        assert len(sent) == 1
        await run(6, lambda: rep(5000, junk=True))
        await run(12, lambda: {"uncollected": ["services"], "services": []})
        assert prev["services"][0].get("queues") is None and prev["ingest_failed"] == ["services.queues"]
        assert len(sent) == 1
        await run(12, lambda: rep(0))
        assert len(sent) == 2 and sent[1].recovery
    finally:
        await engine.dispose()


async def test_kept_marks_survive_when_another_part_fails(client, auth_headers):
    """Прием пишет список отметок заново, когда не разобралась другая часть отчета: перенесенные остаются."""
    from tests.test_api_access import _report
    from tests.test_api_access import _server as add_server
    sid, ah = await add_server(client, auth_headers, "web-a")

    async def marks(**kw):
        r = await client.post("/api/agent/report", headers=ah, json=_report(**kw))
        assert r.status_code == 200, r.text
        async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
            return (await s.get(Server, sid)).last_report.get("ingest_failed")

    bad = {"kind": "rabbitmq", "source": "mq", "queues": [{"name": "q", "ready": []}]}
    assert await marks(services=[bad]) == ["services.queues.ready"]
    assert await marks(uncollected=["services"], extras={"units": "x"}) == ["extras.units", "services.queues.ready"]
    assert await marks(services=[{**bad, "queues": []}]) is None


def test_dropped_fields_and_agent_version_do_not_mix():
    """Выброшенные поля отмечает панель: для них "агент старый" - не повод закрыть алерт молча."""
    def srv(**rep):
        return Server(name="a", token_hash="x", last_report=rep, alert_mutes=[])

    old = {"agent_version": "2.70"}
    assert not uncollected.not_back(srv(**old), {"fields"})  # поля снова читаются - обычный отбой
    assert uncollected.not_back(srv(**old, fields_unread={"since": 0}), {"fields"})
    assert uncollected.not_back(srv(**old), {"disks"}) and not uncollected.not_back(srv(**old), {"disks", "fields"})
    assert uncollected.not_back(srv(agent_version="2.83", uncollected=["disks"]), {"disks"})
    assert not uncollected.not_back(srv(agent_version="2.83", uncollected=["disks"]), {"disks", "llm"})


def _stopped(now, days: float, **kw):
    ts = int(now.timestamp())
    return {"clock_unix": ts, "agent_version": "2.90.0", "uptime_seconds": 10**6,
            "setup_versions": {"units-setup": "0.12", "diskhealth-setup": "0.9"},
            "extras": {"units": {"v": 1, "ts": ts - int(days * 86400), "units": []},
                       "disk-health": {"v": 1, "ts": ts - int(days * 86400), "disks": [], "raid": []}}, **kw}


def _rows(rep, now, **kw):
    s = Server(id=1, name="web-a", token_hash="x", enabled=True, last_seen=now, offline_after_seconds=120,
               last_report=rep, alert_state={}, alert_mutes=[], backup_not_required=True, **kw)
    return [p for p in collector.server_problems(s, now) if p["kind"] == uncollected.KIND]


def test_stopped_helper_is_shown_on_the_home_page():
    now = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)
    rows = _rows(_stopped(now, 3), now)
    assert [r["text"] for r in rows] == [
        "не видны упавшие юниты systemd: скрипт units-setup не обновляет данные 3 дн, "
        "проверьте на сервере systemctl status kervax-units.timer",
        "не видны поломки дисков и RAID: скрипт diskhealth-setup не обновляет данные 3 дн, "
        "проверьте на сервере systemctl status kervax-disk-health.timer"]
    assert {(r["level"], r["mute"], r["since"]) for r in rows} == {(1, "agent_blind", (now - timedelta(days=3)).isoformat())}
    assert "данные 25 ч" in _rows(_stopped(now, 25 / 24), now)[0]["text"]
    assert _rows(_stopped(now, 0.9), now) == []
    # helper'а на сервере нет (сняли, а файл остался) или сервер только что включили: говорить не о чем
    assert _rows(_stopped(now, 3, setup_versions={"backup-setup": "0.60"}), now) == []
    assert _rows(_stopped(now, 3, setup_versions=None), now) == []
    assert _rows(_stopped(now, 3, uptime_seconds=60), now) == []
    s = Server(name="w", token_hash="x", last_report=_stopped(now, 3), alert_mutes=["units"])
    assert [t.split(":")[0] for t, _at in uncollected.stopped(s, now.timestamp())] == ["не видны поломки дисков и RAID"]


async def test_stopped_helper_sends_nothing_and_does_not_hold_a_snooze(tmp_path, monkeypatch):
    """Ни сообщения (после обновления панели они пришли бы разом), ни снуза, который держался бы из-за строки."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    try:
        now = datetime.now(timezone.utc) + timedelta(days=1)
        await _tick(factory, cfg, now, _stopped(now, 3))
        async with factory() as s:
            await s.execute(update(Server).values(snooze_until=now + timedelta(days=3), backup_not_required=True))
            await s.commit()
        for i in range(60):
            now += timedelta(minutes=30)
            await _tick(factory, cfg, now, _stopped(now, 3))
        srv = await _server(factory)
        assert sent == [] and srv.snooze_until is None, (sent, srv.alert_state)
    finally:
        await engine.dispose()
