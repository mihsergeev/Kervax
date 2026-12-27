"""Очень большой отчет одной ноды не занимает панель: длина списков ограничена, а обрезанный конец списка не
читается как "удалено" или "починилось" (report_shape.shorten). Файл *_pg.py: в CI идет и на PostgreSQL."""
import copy
import gzip
import json
import time
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app import autoban, collector, gzip_request, listen_watch, oom, report_shape, row_limit, timeline, unobserved
from app.config import Settings
from app.models import AutobanBan, OomKill, Server, ServerEvent, ServerMetric, TimelineState, WebErrorSample
from app.report_data import INGEST_KEY, LOST_KEY
from tests.test_api_access import _report, _server


def _c(name, state="running", **kw):
    return {"id": name, "name": name, "image": "example/app:1", "state": state, "status": "Up 2 hours", "policy": "always",
            "restarts": 0, "exit": 0, "err": "", "compose": {}, **kw}


def _docker(names, **kw):
    return {"docker": {"present": True, "access": True, "version": "29.1", "containers_complete": True,
                       "containers": [_c(n, **kw) for n in names]}}


async def _send(client, ah, rep):
    r = await client.post("/api/agent/report", json=rep, headers=ah)
    assert r.status_code == 200, r.text[:300]


class _Node:
    """Сервер, его отчеты и тики сборщика с часами теста."""

    def __init__(self, client, monkeypatch, sid, ah):
        self.client, self.sid, self.ah, self.sent = client, sid, ah, []
        self.factory = client._transport.app.state.session_factory  # noqa: SLF001
        self.now = datetime.now(timezone.utc) - timedelta(hours=2)

        async def fake_send(cfg, text, parse_mode=None):
            self.sent.append(str(text))
            return []

        monkeypatch.setattr("app.alerts.send_alert", fake_send)

    async def tick(self, rep, minutes=1):
        """Отчет прошел прием, время записи - по часам теста; затем хронология и алерты."""
        self.now += timedelta(minutes=minutes)
        up = 10**6 + int(self.now.timestamp()) % 10**6
        await _send(self.client, self.ah, {**_report(), **rep, "uptime_seconds": up, "clock_unix": 0})
        async with self.factory() as s:
            srv = await s.get(Server, self.sid)
            srv.last_seen, srv.created_at = self.now, self.now - timedelta(days=30)
            srv.onboard_done_at, srv.alert_sustain_seconds = srv.created_at, 0
            srv.last_report = {**srv.last_report, "clock_unix": int(self.now.timestamp())}
            await s.commit()
        timeline._last_track = None
        await timeline.track(self.factory, self.now)
        await collector.evaluate_servers(self.factory, Settings(alert_webhook="http://hook"), self.now)
        return await self.state()

    async def state(self):
        async with self.factory() as s:
            return (await s.get(Server, self.sid)).alert_state or {}

    async def events(self):
        async with self.factory() as s:
            return [(e.kind, e.obj) for e in await s.scalars(select(ServerEvent).where(ServerEvent.server_id == self.sid)
                                                             .order_by(ServerEvent.id))]


@pytest.fixture
async def node(client, auth_headers, monkeypatch):
    sid, ah = await _server(client, auth_headers, "node-big")
    n = _Node(client, monkeypatch, sid, ah)
    n.admin = auth_headers
    return n


def test_real_sizes_pass_untouched():
    rep = {**_docker([f"app-{i}" for i in range(1000)]), "kube": {"pods": [{"name": f"p{i}"} for i in range(5000)]},
           "listen": [{"p": "tcp", "ip": "::", "port": i} for i in range(150)],
           "disks": [{"mount": f"/tank/{i}", "used": 1, "total": 2} for i in range(1500)],
           "net_ifaces": [{"if": f"cali{i}"} for i in range(1000)],
           "web_services": [{"kind": "nginx", "sites": [f"s{i}.example.com" for i in range(9000)]}],
           "extras": {"units": {"units": [{"unit": f"u{i}.service"} for i in range(3000)]}}}
    was = copy.deepcopy(rep)
    assert report_shape.shorten(rep) == [] and rep == was


def test_long_lists_are_cut_and_named():
    rep = {**_docker([f"c{i}" for i in range(20_000)]), "listen": [{"port": i} for i in range(5000)],
           "disks": [{"mount": f"/{i}"} for i in range(9000)], "strange": {str(i): i for i in range(30_000)},
           "extras": {"units": {"units": [{"unit": "u"}] * 50_000}, "x": "a" * 200_000}}
    rep["docker"]["containers"][5]["ports"] = [{}] * 50_000
    out, lost = report_shape.storable(rep)
    assert len(out["docker"]["containers"]) == report_shape.MAX_CONTAINERS and len(out["listen"]) == 1000
    assert len(out["disks"]) == 2000 and len(out["strange"]) == 10_000 and len(out["extras"]["units"]["units"]) == 4000
    assert len(out["extras"]["x"]) == 64 * 1024
    assert set(lost) == {"docker.containers", "docker.containers.ports", "listen", "disks", "strange",
                         "extras.units.units", "extras.x"}
    assert out["docker"]["containers"][5][LOST_KEY] == ["ports"] and LOST_KEY not in out["docker"]["containers"][4]


def test_a_name_too_long_to_be_one_is_dropped():
    rep = _docker(["web", "db"])
    rep["docker"]["containers"][1]["name"] = "x" * 300
    assert report_shape.clean(rep) == ["docker.containers.name"]
    assert "name" not in rep["docker"]["containers"][1] and rep["docker"]["containers"][0]["name"] == "web"


async def test_huge_report_leaves_a_small_state(node):
    """Имена в каждом отчете новые, список каждый раз обрезан: прежние записи держим, но не без конца."""
    await node.tick(_docker(["web"]))
    for n in range(6):
        st = await node.tick(_docker([f"r{n}-{i}" for i in range(9000)], restarts=n))
    async with node.factory() as s:
        srv = await s.get(Server, node.sid)
        tl = (await s.get(TimelineState, node.sid)).state
        assert len(srv.last_report["docker"]["containers"]) == report_shape.MAX_CONTAINERS
        assert "docker.containers" in srv.last_report[INGEST_KEY]
        card = (await node.client.get(f"/api/servers/{node.sid}", headers=node.admin)).json()["problems"]
    assert any(p["mute"].startswith("report_data:ingest") and "docker.containers" in p["text"] for p in card)
    limit = unobserved.HELD_MAX + report_shape.MAX_CONTAINERS
    assert len(st["docker"]) <= limit and len(st["restarts"]) <= limit and len(tl["snap"]["c"]) <= limit
    assert len(json.dumps(st)) < 4 * 2**20 and len(json.dumps(tl)) < 4 * 2**20
    # нода снова прислала обычный отчет - лишнее ушло само
    await node.tick(_docker(["web"]))
    st = await node.tick(_docker(["web"]))
    assert set(st["docker"]) == {"web"} and len(json.dumps(st)) < 10_000


async def test_cut_list_is_not_a_removal(node):
    """Упавший контейнер, порт и обычный контейнер оказались за обрезом: ни отбоя, ни "удален", ни "закрыт"."""
    ports = {"listen": [{"p": "tcp", "ip": "0.0.0.0", "port": p} for p in (80, 5432)]}
    base = _docker(["web", "db"])
    await node.tick({**base, **ports})
    base["docker"]["containers"][1].update(state="exited", exit=128, restarts=2, err="port is already allocated")
    await node.tick({**base, **ports})
    st = await node.tick({**base, **ports})
    assert st["docker"]["db"]["alerted_down"] and len([t for t in node.sent if "db" in t]) == 1
    sent, seen = len(node.sent), await node.events()
    # тот же сервер, но впереди тысячи чужих записей, и web, db и порты в отчет не попали
    many = _docker([f"m{i}" for i in range(4000)])
    many["docker"]["containers"] += base["docker"]["containers"]
    many["listen"] = [{"p": "tcp", "ip": "0.0.0.0", "port": 2000 + i} for i in range(1200)] + ports["listen"]
    for _ in range(25):
        st = await node.tick(many)
    assert st["docker"]["db"]["alerted_down"] and st["docker"]["db"]["down_since"] and "web" in st["docker"]
    assert st["restarts"]["docker:db"] and len(node.sent) == sent, node.sent[sent:]
    fresh = (await node.events())[len(seen):]
    assert not [e for e in fresh if e[0] in ("gone", "close", "stop", "start", "restart")], fresh[:5]
    # полный отчет вернулся, контейнер поднялся: один обычный отбой
    base["docker"]["containers"][1].update(state="running", exit=0, err="")
    for _ in range(3):
        st = await node.tick({**base, **ports})
    assert not st["docker"]["db"].get("alerted_down") and len([t for t in node.sent[sent:] if "db" in t]) == 1


async def test_restart_counting_survives_the_slim_state(node):
    """Нулевой счетчик в состоянии остается: первый же перезапуск считается, выдержка и отметка алерта на месте."""
    st = await node.tick(_docker(["web"]))
    assert st["docker"] == {"web": {"rc": 0}}
    for n in range(1, 4):
        rep = _docker(["web"], restarts=n)
        st = await node.tick(rep)
        assert len(st["docker"]["web"]["loops"]) == n
    assert st["docker"]["web"]["loop"] and st["docker"]["web"]["alerted_loop"]


def test_state_of_one_server_has_a_ceiling():
    srv = Server(name="n")
    state = {"cpu": 1, "restarts": {f"pod:{i}": {"rc": 1, "ev": ["x" * 50]} for i in range(150_000)}, "docker": {"web": {"rc": 1}}}
    out = collector.state_fit(srv, state)
    assert out == {"cpu": 1, "docker": {"web": {"rc": 1}}} and collector.state_fit(srv, out) is out


async def _ids(node, model) -> list[int]:
    async with node.factory() as s:
        return list(await s.scalars(select(model.id).where(model.server_id == node.sid).order_by(model.id)))


async def test_one_report_writes_few_events(node, monkeypatch):
    names = [f"c{i}" for i in range(2000)]
    await node.tick(_docker(names))
    await node.tick(_docker(names, image="example/app:2"))
    ev = await node.events()
    assert len(ev) == 501 and [k for k, _ in ev].count("image") == 500 and ev[-1] == ("more", "")
    # место кончилось: уходят старые, новые записаны
    monkeypatch.setattr(row_limit, "EVENTS", 501)
    last = (await _ids(node, ServerEvent))[-1]
    await node.tick(_docker(names, image="example/app:3"))
    ids = await _ids(node, ServerEvent)
    assert len(ids) == 501 and ids[0] > last


async def test_graph_point_is_bounded(node):
    rep = {"net_ifaces": [{"if": f"{i:0200d}", "rx": 1.5, "tx": 2.5} for i in range(2000)],
           "disks": [{"mount": "/" + "m" * 900 + str(i), "used": 1, "total": 2} for i in range(2000)],
           "disk_devs": [{"dev": f"sd{i}", "util": 1, "x": "y" * 2000} for i in range(1000)]}
    await _send(node.client, node.ah, {**_report(), **rep})
    async with node.factory() as s:
        m = await s.scalar(select(ServerMetric))
    size = sum(len(json.dumps(v or [])) for v in (m.net_ifaces, m.disks, m.disk_devs))
    assert size <= 200 * 1024 and m.disks[0]["mount"][0] == "/" and len(m.disks) > 100


def _web(ts, logs):
    return {"extras": {"web-rate": {"v": 1, "ts": ts, "rpm": 100, "logs": logs}}, "clock_unix": ts}


async def test_web_errors_more_often_than_a_minute_are_added_up(node):
    """Перепроверка по кнопке приносит блок раньше минуты: ошибки прибавились, строк не прибавилось."""
    t = int(time.time()) - 5

    def log(n, codes):
        return {"log": "/var/log/nginx/a.log", "name": "", "sites": ["a.example.com"], "rpm": 50, "e5": n, "c5": codes,
                "p5": [{"p": "/x" * 5000, "n": n, "y": {"z": [1] * 100}}], "l5": [f"line {n}"],
                "hosts": [{"h": "a.example.com" if n == 3 else "b.example.com", "e5": n}]}
    for i, (n, codes) in enumerate([(3, {"502": 3}), (4, {"502": 1, "504": 3}), (5, {f"c{k}": 1 for k in range(5000)})]):
        await _send(node.client, node.ah, {**_report(), **_web(t + i, [log(n, codes)])})
        await _send(node.client, node.ah, {**_report(), **_web(t + i, [log(n, codes)])})  # тот же блок с другим отчетом
    await _send(node.client, node.ah, {**_report(), **_web(t, [log(3, {"502": 3})])})  # опоздавший повтор
    async with node.factory() as s:
        rows = list(await s.scalars(select(WebErrorSample)))
    assert len(rows) == 1 and rows[0].e5 == 12 and rows[0].codes["502"] == 4 and rows[0].codes["504"] == 3
    assert len(json.dumps(rows[0].codes)) < 1000 and len(json.dumps(rows[0].paths)) < 1000
    # пути, домены и строки - из всех трех блоков, а не только из последнего
    assert [(p["p"][:4], p["n"]) for p in rows[0].paths] == [("/x/x", 12)]
    assert rows[0].hosts == [{"h": "b.example.com", "n": 9}, {"h": "a.example.com", "n": 3}]
    assert rows[0].lines == ["line 3", "line 4", "line 5"]
    # через минуту - новая строка, как и раньше
    async with node.factory() as s:
        (await s.get(WebErrorSample, rows[0].id)).ts = datetime.now(timezone.utc) - timedelta(minutes=1)
        await s.commit()
    await _send(node.client, node.ah, {**_report(), **_web(t + 4, [log(2, {"502": 2})])})
    async with node.factory() as s:
        assert sorted(await s.scalars(select(WebErrorSample.e5))) == [2, 12]


async def test_disks_and_cards_stay_on_the_graph_of_a_node_with_thousands_of_interfaces(node):
    rep = {"net_ifaces": [{"if": f"cali{i:011x}", "rx": 1234567.891 + i, "tx": 234567.123 + i, "errs": 0, "drops": 0}
                          for i in range(5000)],
           "disks": [{"mount": "/", "used": 96, "total": 100, "avail": 4}],
           "disk_devs": [{"dev": "sda", "util": 1, "await": 1, "temp": 60}],
           "extras": {"gpu": {"v": 1, "ts": int(time.time()), "ok": True, "gpus": [
               {"i": 0, "name": "GPU", "util": 50, "mem": 1, "memt": 2, "temp": 70}]}}}
    await _send(node.client, node.ah, {**_report(), **rep})
    async with node.factory() as s:
        m = await s.scalar(select(ServerMetric))
    assert [d["mount"] for d in m.disks] == ["/"] and m.disk_devs[0]["temp"] == 60 and m.gpu[0]["t"] == 70
    assert m.net_ifaces[0]["if"] == "cali" + "0" * 11 and len(m.net_ifaces) > 1000


async def test_history_rows_of_one_server_are_bounded(node, monkeypatch):
    monkeypatch.setattr(row_limit, "KILLS", 5)
    monkeypatch.setattr(row_limit, "BANS", 7)
    now = datetime.now(timezone.utc)
    async with node.factory() as s:
        srv = await s.get(Server, node.sid)
        for n in range(3):
            t = now.timestamp() - 100 + n
            oom._STORED.clear()
            await oom.store(s, srv, {oom.EXTRA_KEY: {"ts": t, "kills": [{"ts": t - k, "pid": n * 100 + k, "name": "x"}
                                                                       for k in range(10)]}}, now)
            await autoban.store(s, srv, {"autoban": {"v": 1, "ts": t, "mode": "on", "bans": [
                {"ip": f"198.51.100.{20 * n + k}", "since": t - 5, "until": t + 900, "n": 1, "hits": 3}
                for k in range(20)]}}, now)
            await s.commit()
        pids = [x["pid"] for x in await s.scalars(select(OomKill.data).order_by(OomKill.id))]
        assert len(pids) == 5 and all(p >= 200 for p in pids)  # последние из записанных
        # баны прошлых отчетов закончились и ушли, действующие 20 остались, хотя их больше предела
        bans = list(await s.scalars(select(AutobanBan)))
        assert {b.ip for b in bans} == {f"198.51.100.{40 + k}" for k in range(20)}
        assert all(b.ended_at is None for b in bans)


async def test_only_rows_of_this_server_go_and_not_all_at_once(node, monkeypatch):
    now = datetime.now(timezone.utc)
    other, _ = await _server(node.client, node.admin, "node-b")
    async with node.factory() as s:
        s.add_all(ServerEvent(server_id=i, ts=now, cat="deploy", kind="new", obj=str(n), text="x", n=1)
                  for n in range(60) for i in (node.sid, other))
        await s.flush()
        monkeypatch.setattr(row_limit, "_BATCH", 20)
        assert await row_limit.trim(s, ServerEvent, node.sid, 10, 0) == 0
        assert [await row_limit.trim(s, ServerEvent, node.sid, 10, 5) for _ in range(3)] == [25, 25, 0]
        await s.commit()
    async with node.factory() as s:
        left = list(await s.scalars(select(ServerEvent.obj).where(ServerEvent.server_id == node.sid).order_by(ServerEvent.id)))
        assert left == [str(n) for n in range(50, 60)]
        assert await s.scalar(select(func.count()).select_from(ServerEvent).where(ServerEvent.server_id == other)) == 60


SMALL = {"going-down": {"kind": "reboot"}, "site-probe-result": {"site_probes": []}, "docker-result": {"id": 1, "ok": True},
         "kube-result": {"id": 1, "ok": True}, "backup-result": {"id": 1, "ok": True}, "gre": {}, "relay": {},
         "packages": {"h": "a", "part": 0, "parts": 1, "items": []}, "alert-recheck-result": {}}


@pytest.mark.parametrize("path", SMALL)
@pytest.mark.parametrize("packed", [True, False])
async def test_millions_of_values_are_refused_before_parsing(client, auth_headers, path, packed):
    _, ah = await _server(client, auth_headers, "node-a")
    body = json.dumps(SMALL[path])[:-1] + (", " if SMALL[path] else "") + '"zz": [' + "0," * 1_000_000 + "0]}"
    raw = body.encode()
    head = {"Content-Type": "application/json", **ah, **({"Content-Encoding": "gzip"} if packed else {})}
    r = await client.post(f"/api/agent/{path}", content=gzip.compress(raw, 1) if packed else raw, headers=head)
    assert r.status_code == 413 and "значений" in r.json()["detail"]


async def test_usual_bodies_are_not_refused(client, auth_headers):
    """Полный кусок пакетов и вывод docker и kubectl в мегабайты, где запятых и кавычек больше предела."""
    _, ah = await _server(client, auth_headers, "node-a")
    text = '{"level":"info","msg":"a, b, \\"c\\", d"}\n' * 200_000
    bodies = {"packages": {"h": "a", "mgr": "dpkg", "part": 0, "parts": 10,
                           "items": [[f"lib,{i}", "1:2.3,4"] for i in range(600)]},
              "docker-result": {"id": 1, "ok": True, "output": text}, "kube-result": {"id": 1, "ok": True, "output": text}}
    for path, body in bodies.items():
        r = await client.post(f"/api/agent/{path}", json=body, headers=ah)
        assert r.status_code != 413, (path, r.text)


def test_counting_values_stops_at_the_limit():
    bad = b'{"a": [' + b'"",' * 2_600_000 + b'""]}'
    t0 = time.process_time()
    assert gzip_request._too_many("/api/agent/packages", bad)
    assert time.process_time() - t0 < 0.5
    assert not gzip_request._too_many("/api/agent/docker-result", b'{"output": "' + b'\\"' * 10_000_000)
    assert time.process_time() - t0 < 3


EVIL = {"slashes": b"\\", "quote after slash": b'\\"', "pairs": b'\\\\"', "mixed": b'\\\\\\"a', "open strings": b'"a\\",', "empty strings": b'""',
        "strings": b'"",', "quotes in a string": b'\\"\\\\', "commas in a string": b"a, b", "nested": b"[", "objects": b'{"a":',
        "control": b"\n\x00"}


@pytest.mark.parametrize("path", ["docker-result", "report"])
def test_counting_values_is_linear_on_any_body(path):
    """Тело полного допустимого размера: незакрытая строка, черта в самом конце, пары черт вперемешку с кавычками."""
    size = gzip_request._MAX_RAW.get(f"/api/agent/{path}", gzip_request._MAX_DECOMPRESSED)
    for name, piece in EVIL.items():
        for tail in (b"", b"\\", b'"', b'\\"', b'"}'):
            # запятых в строке больше предела: тогда тело разбирается подробно
            body = b'{"output": "' + b"," * 25_000 + piece * (size // len(piece)) + tail
            t0 = time.process_time()
            gzip_request._too_many(f"/api/agent/{path}", body)
            assert time.process_time() - t0 < 2, (name, tail)


def test_values_are_counted_outside_strings():
    def few(text: str, n: int = 0) -> bool:
        body = json.dumps({"output": text, "items": [1] * n}).encode()
        return not gzip_request._too_many("/api/agent/docker-result", body)

    for text in ("a,b[{" * 30_000, '\\"' * 30_000 + ",", '\\' * 30_001 + "," * 30_000, '","' * 30_000):
        assert few(text) and few(text, 1000) and not few(text, 30_000), text[:10]
    assert gzip_request._too_many("/api/agent/docker-result", b"[" * 30_000)
    assert gzip_request._too_many("/api/agent/report", b'{"a":' * 500_000)


@pytest.mark.parametrize("packed", [True, False])
async def test_open_string_is_answered_quickly(client, auth_headers, packed):
    _, ah = await _server(client, auth_headers, "node-a")
    raw = b'{"output": "' + b'\\",' * 2_000_000
    head = {"Content-Type": "application/json", **ah, **({"Content-Encoding": "gzip"} if packed else {})}
    t0 = time.process_time()
    r = await client.post("/api/agent/docker-result", content=gzip.compress(raw, 1) if packed else raw, headers=head)
    assert r.status_code in (400, 413, 422) and time.process_time() - t0 < 5


@pytest.mark.parametrize("packed", [True, False])
@pytest.mark.parametrize("code", ["utf-16", "utf-16-le", "utf-32-be"])
async def test_only_utf8_bodies_are_counted_and_parsed(client, auth_headers, code, packed):
    """Другую кодировку json понял бы, а подсчет значений - нет: предел был бы обойден."""
    _, ah = await _server(client, auth_headers, "node-a")
    head = {"Content-Type": "application/json", **ah, **({"Content-Encoding": "gzip"} if packed else {})}
    for path, text in (("report", json.dumps(_report())), ("docker-result", '{"id": 1, "ok": true, "output": "\\"", "zz": [' + "[]," * 100_000 + "[]]}")):
        raw = text.encode(code)
        r = await client.post(f"/api/agent/{path}", content=gzip.compress(raw, 1) if packed else raw, headers=head)
        assert r.status_code == 400 and "UTF-8" in r.json()["detail"], (path, r.status_code)


def test_listeners_beyond_the_limit_are_not_a_full_list():
    assert report_shape._MAX_LIST[("listen",)] >= listen_watch.TRUNCATED
