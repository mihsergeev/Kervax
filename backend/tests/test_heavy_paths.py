"""Тяжелые пути, которые шли через event loop или одну транзакцию: график метрик бакетами в SQL,
сводка 5xx с потолком строк, опрос команд агентом без полной строки сервера, чистка пачками,
простои панели одним проходом. Данные синтетические. На SQLite и на PostgreSQL (pytest -m pg):
SQL-путь графика есть только на PostgreSQL, его сверка с расчетом в Python - там же."""
import json
import os
import random
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, func, insert, null, select, text

from app import collector, retention
from app.api import servers
from app.config import Settings
from app.models import Server, ServerMetric, WebErrorSample
from app.schemas import ServerMetricOut

pytestmark = pytest.mark.pg
PG = bool(os.environ.get("KERVAX_TEST_PG"))


def _factory(client):
    return client._transport.app.state.session_factory  # noqa: SLF001


class _Sql:
    """Тексты запросов к базе за время блока."""

    def __init__(self, client):
        self.engine = client._transport.app.state.engine.sync_engine  # noqa: SLF001
        self.stmts: list[str] = []

    def _on(self, conn, cursor, statement, params, context, executemany):
        self.stmts.append(statement)

    def __enter__(self):
        event.listen(self.engine, "before_cursor_execute", self._on)
        return self

    def __exit__(self, *exc):
        event.remove(self.engine, "before_cursor_execute", self._on)


async def _server(client, auth_headers, name="heavy-node") -> tuple[int, str]:
    r = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
    assert r.status_code == 201, r.text
    return r.json()["server"]["id"], r.json()["token"]


# --- график метрик ---------------------------------------------------------------------------

def test_metric_lists_cover_every_output_field():
    """Поле графика, забытое в списках SQL-пути, на PostgreSQL молча отдавалось бы пустым."""
    listed = ([*servers._METRIC_AVG] + [c for c, *_ in servers._METRIC_NAMED]
              + [c for c, *_ in servers._METRIC_PARTS])
    assert len(listed) == len(set(listed))
    assert set(listed) | {"ts", "cpu_cores_pct", "oom_kill", "disks"} == set(ServerMetricOut.model_fields)


def _metric_rows(sid: int, now: datetime, n: int, seed: int = 7) -> list[ServerMetric]:
    """Строка в минуту. Числа кратны 0.25: сумма точная в любом порядке, и среднее в SQL
    побитово совпадает с Python. Пустое - то SQL NULL, то JSON null, как бывает в базе."""
    rnd = random.Random(seed)

    def q(hi: float = 100):
        return rnd.randrange(0, int(hi * 4)) / 4

    def nothing():
        return rnd.choice([None, null()])

    def some(items):
        return [x for x in items if rnd.random() < 0.7]

    rows = []
    for i in range(n):
        m = ServerMetric(server_id=sid, ts=(now - timedelta(minutes=i)).replace(microsecond=0))
        for c in servers._METRIC_AVG:
            setattr(m, c, None if rnd.random() < 0.1 else q())
        m.oom_kill = rnd.choice([None, 0.0, 1.0, 3.0])
        m.cpu_cores_pct = rnd.choice([nothing(), [], [q() for _ in range(rnd.choice([2, 4, 4, 4]))]])
        m.net_ifaces = rnd.choice([nothing(), some([
            {"if": "eth0", "rx": q(1e6), "tx": q(1e6), "errs": q(3), "drops": rnd.choice([None, q(2)])},
            {"if": "eth1", "rx": q(1e3), "tx": q(1e3), "errs": 0, "drops": 0},
            {"if": "", "rx": 5},  # без имени - мимо
            {"if": "wg0", "rx": q(10)},  # без части значений
        ])])
        m.disk_devs = rnd.choice([nothing(), some([
            {"dev": "sda", "util": q(), "await": q(50), "temp": rnd.choice([None, q(60)])},
            {"dev": "nvme0n1", "util": q(), "await": q(5), "temp": q(70)},
        ])])
        m.gpu = rnd.choice([nothing(), some([{"g": "0", "u": q(), "m": q(), "t": q(90), "p": None},
                                             {"g": "1", "u": q(), "m": q(), "t": q(90), "p": q()}])])
        m.llm = rnd.choice([nothing(), some([{"k": "svc-a", "run": q(8), "wait": q(4), "kv": q(1), "gen": q(900),
                                              "req": q(5), "ttft": q(2), "tpot": q(1), "e2e": q(9)}])])
        m.web_top = rnd.choice([nothing(), [], some([{"k": "shop.example.com", "r": rnd.randint(0, 900), "e": rnd.randint(0, 9)},
                                                     {"k": "api.example.com", "r": rnd.randint(0, 300), "e": 0}])])
        m.web_codes = rnd.choice([nothing(), [], some([{"c": "502", "n": rnd.randint(0, 9)}, {"c": "504", "n": 1}])])
        m.disks = rnd.choice([nothing(), [], [{"mount": "/", "pct": q()}, {"mount": "/data", "pct": q()}]])
        rows.append(m)
    return rows


async def _store_metrics(client, auth_headers, n: int) -> tuple[int, datetime]:
    sid, _token = await _server(client, auth_headers)
    now = datetime.now(timezone.utc)
    async with _factory(client)() as s:
        s.add_all(_metric_rows(sid, now, n))
        await s.commit()
    return sid, now


async def test_metric_buckets_in_sql_match_python(client, auth_headers):
    """Бакеты в PostgreSQL дают то же, что прежний расчет в Python по тем же строкам: окна графика
    (1 ч - точка на строку, 6 и 24 ч, неделя) и зум произвольного диапазона."""
    if not PG:
        pytest.skip("SQL-путь графика только на PostgreSQL")
    sid, now = await _store_metrics(client, auth_headers, 1500)
    windows = [(now - timedelta(hours=h), now, float(h)) for h in (1, 6, 24, 168)]
    windows.append((now - timedelta(hours=20), now - timedelta(hours=17, minutes=30), 2.5))
    async with _factory(client)() as s:
        for lo, hi, hours in windows:
            rows = list(await s.scalars(select(ServerMetric).where(
                ServerMetric.server_id == sid, ServerMetric.ts >= lo, ServerMetric.ts <= hi).order_by(ServerMetric.ts)))
            ref = [m.model_dump() for m in servers._bin_metrics(rows, hours)]
            got = [m.model_dump() for m in await servers._metrics_pg(s, sid, lo, hi, hours)]
            assert len(got) == len(ref) > 0
            assert got == ref, hours
            # в данных есть все виды значений, сверка не прошла по пустым
            for f in ("cpu_cores_pct", "net_ifaces", "disk_devs", "gpu", "llm", "web_top", "web_codes", "disks"):
                assert any(p[f] for p in ref), f


async def test_metrics_endpoint_never_loads_rows_on_pg(client, auth_headers, monkeypatch):
    """На PostgreSQL эндпоинт не читает строки окна: каждый запрос к server_metrics сводит их
    в SQL, а Python-расчет не вызывается. На SQLite ответ - прежний расчет."""
    sid, _now = await _store_metrics(client, auth_headers, 300)
    if PG:
        def boom(*_a, **_k):
            raise AssertionError("строки окна в Python")
        monkeypatch.setattr(servers, "_bin_metrics", boom)
    with _Sql(client) as sql:
        r = await client.get(f"/api/servers/{sid}/metrics?hours=24", headers=auth_headers)
    assert r.status_code == 200, r.text
    pts = r.json()
    assert pts and set(pts[0]) == set(ServerMetricOut.model_fields)
    touching = [s for s in sql.stmts if "server_metrics" in s]
    assert touching
    if PG:
        assert all("GROUP BY" in s or "DISTINCT ON" in s for s in touching), touching
        # окно читается из таблицы один раз, сколько бы столбцов ни было на графиках
        assert sum(s.count("FROM server_metrics") for s in touching) == 1


# Что прежний расчет в Python переваривал: \u0000 в имени, true/false в числе, имя-число, пустая
# строка вместо числа в разбивке, пропущенное имя
EDGE_OK = [
    dict(net_ifaces=[{"if": "a\x00b", "rx": 1, "tx": 2}, {"if": "eth0", "rx": True, "tx": False}]),
    dict(net_ifaces=[{"if": "a\x00b", "rx": 3}, {"rx": 9}, {"if": "", "rx": 9}]),
    dict(web_top=[{"k": "h\x00", "r": 1, "e": 0}, {"k": "shop", "r": "", "e": True}]),
    dict(web_top=[{"k": "h\x00", "r": 1, "e": 0}]),  # тот же объект: в одной точке он дважды
    dict(gpu=[{"g": 0, "u": 5}, {"g": "1", "u": 7}]),
    dict(disk_devs=[{"dev": "sda", "util": 1.5, "temp": None}], cpu_cores_pct=[1, True]),
    dict(llm=[{"k": 2, "run": 1}]),  # имя-число (вперемешку со строками прежний расчет падал)
]
# А на этом он падал (не объект в списке, имя-список, строка в числе): теперь график отвечает
EDGE_BROKEN = [
    dict(net_ifaces=[None, {"if": "eth0", "rx": 4}, {"if": ["x\x00"], "rx": 1}]),
    dict(disk_devs=["sda"], web_codes=[{"c": ["x"], "n": 1}]),
    dict(disk_devs=[{"dev": "sda", "util": "5"}], cpu_cores_pct=[1, None], disks={"/": 1}),
]


async def _edge_rows(client, auth_headers, name, specs):
    """Строки, какими они лежат в базе с прежних версий: теперь запись сама чистит \\u0000
    (report_data.to_json), поэтому значения кладутся текстом, мимо нее."""
    sid, _token = await _server(client, auth_headers, name)
    base = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
    async with _factory(client)() as s:
        for j, kw in enumerate(specs):
            m = ServerMetric(server_id=sid, ts=base + timedelta(seconds=40 * j), cpu_percent=10.0)
            s.add(m)
            await s.flush()
            for k, v in kw.items():
                await s.execute(text(f"UPDATE server_metrics SET {k} = CAST(:v AS json) WHERE id = :id"),
                                {"v": json.dumps(v), "id": m.id})
        await s.commit()
    return sid, base - timedelta(minutes=30), base + timedelta(minutes=30)


async def test_metric_sql_survives_odd_json(client, auth_headers):
    """Одна странная строка не роняет график: где прежний расчет работал, результат тот же,
    где падал - ответ есть."""
    if not PG:
        pytest.skip("SQL-путь графика только на PostgreSQL")
    sid, lo, hi = await _edge_rows(client, auth_headers, "edge-ok", EDGE_OK)
    async with _factory(client)() as s:
        rows = list(await s.scalars(select(ServerMetric).where(ServerMetric.server_id == sid).order_by(ServerMetric.ts)))
        for hours in (1.0, 24.0):  # точка на строку и все строки в одной точке
            ref = [m.model_dump() for m in servers._bin_metrics(rows, hours)]
            got = [m.model_dump() for m in await servers._metrics_pg(s, sid, lo, hi, hours)]
            assert got == ref, hours
    pts = [m.model_dump() for m in servers._bin_metrics(rows, 1.0)]
    assert pts[0]["net_ifaces"] == [{"if": "a\x00b", "rx": 1.0, "tx": 2.0, "errs": None, "drops": None},
                                    {"if": "eth0", "rx": 1.0, "tx": 0.0, "errs": None, "drops": None}]
    assert pts[1]["net_ifaces"] == [{"if": "a\x00b", "rx": 3.0, "tx": None, "errs": None, "drops": None}]
    assert pts[2]["web_top"] == [{"k": "h\x00", "r": 1.0, "e": 0.0}, {"k": "shop", "r": 0.0, "e": 1.0}]
    assert [x["g"] for x in pts[4]["gpu"]] == ["1"]  # имя 0 пустое и раньше
    assert pts[5]["cpu_cores_pct"] == [1.0, 1.0] and pts[6]["llm"][0]["k"] == 2
    sid, lo, hi = await _edge_rows(client, auth_headers, "edge-broken", EDGE_BROKEN)
    async with _factory(client)() as s:
        rows = list(await s.scalars(select(ServerMetric).where(ServerMetric.server_id == sid)))
        with pytest.raises(Exception):
            servers._bin_metrics(rows, 1.0)
    r = await client.get(f"/api/servers/{sid}/metrics?from_ts={lo.timestamp()}&to_ts={hi.timestamp()}",
                         headers=auth_headers)
    assert r.status_code == 200, r.text
    pts = r.json()
    assert len(pts) == 3
    assert pts[0]["net_ifaces"] == [{"if": "eth0", "rx": 4.0, "tx": None, "errs": None, "drops": None}]
    assert pts[1]["disk_devs"] is None and pts[1]["web_codes"] == []
    assert pts[2]["disk_devs"] == [{"dev": "sda", "util": None, "await": None, "temp": None}]
    assert pts[2]["cpu_cores_pct"] is None and pts[2]["disks"] is None


# --- сводка 5xx --------------------------------------------------------------------------------

async def test_web_errors_reads_only_newest_rows(client, auth_headers, monkeypatch):
    """Выборка ограничена последними строками окна и только нужными столбцами."""
    sid, _token = await _server(client, auth_headers, "web-heavy")
    now = datetime.now(timezone.utc).replace(microsecond=0)
    async with _factory(client)() as s:
        for i in range(8):  # e5 = 1..8, свежая - последняя
            s.add(WebErrorSample(server_id=sid, ts=now - timedelta(minutes=8 - i), src_ts=i + 1,
                                 log="/var/log/nginx/shop.log", label="shop.example.com", e5=i + 1, rpm=50,
                                 codes={"502": i + 1}, lines=[f"GET /checkout 502 #{i}"]))
        await s.commit()
    full = (await client.get(f"/api/servers/{sid}/web-errors?hours=24", headers=auth_headers)).json()
    assert (full[0]["errors"], full[0]["minutes"], full[0]["lines_n"]) == (36, 8, 8)
    assert all(r["truncated"] is False for r in full)
    monkeypatch.setattr(servers, "_WEB_ERR_ROWS", 5)
    with _Sql(client) as sql:
        r = await client.get(f"/api/servers/{sid}/web-errors?hours=720", headers=auth_headers)
    assert r.status_code == 200, r.text
    [row] = r.json()
    assert (row["errors"], row["minutes"], row["peak"], row["codes"]) == (4 + 5 + 6 + 7 + 8, 5, 8, {"502": 30})
    assert row["lines"][-1] == "GET /checkout 502 #7" and row["lines_n"] == 5
    assert row["truncated"] is True  # уперлись в потолок: сводка не за все окно
    [q] = [s for s in sql.stmts if "FROM web_error_samples" in s]
    assert "LIMIT" in q.upper() and "src_ts" not in q and "rpm" not in q


# --- опрос команд агентом ----------------------------------------------------------------------

async def test_agent_poll_locks_only_light_server_columns(client, auth_headers):
    """Опрос раз в несколько секунд с каждой ноды: строка сервера под замком, но без last_report
    и прочего JSON. Windows-нода по-прежнему получает пустую очередь."""
    sid, token = await _server(client, auth_headers, "poll-node")
    agent = {"Authorization": f"Bearer {token}"}
    async with _factory(client)() as s:
        srv = await s.get(Server, sid)
        srv.last_report = {"platform": "linux", "pad": "x" * 200_000}
        await s.commit()
    cmd = await servers._bcmd_create(_factory(client), sid, "snapshots", {})
    with _Sql(client) as sql:
        r = await client.get("/api/agent/commands", headers=agent)
    assert r.status_code == 200, r.text
    assert [c["id"] for c in r.json()["backup_commands"]] == [cmd]
    assert r.json()["site_probes"] == [] and r.json()["alert_rechecks"] == []
    [q] = [s for s in sql.stmts if re.search(r"FROM servers\b", s) and "token_hash" in s]
    for heavy in ("servers.alert_state", "servers.exposure", "servers.changes", "servers.disk_forecast", "servers.note"):
        assert heavy not in q
    # из last_report - только платформа и caps (JSON_EXTRACT на SQLite, ->> и #> на PostgreSQL)
    assert not re.search(r"(?<!JSON_EXTRACT\()servers\.last_report\s*(,|\n|FROM)", q), q
    if PG:
        assert "FOR UPDATE" in q
    # Windows: очередь пустая, даже если команда стоит
    async with _factory(client)() as s:
        srv = await s.get(Server, sid)
        srv.last_report = {"platform": "windows"}
        await s.commit()
    await servers._bcmd_create(_factory(client), sid, "snapshots", {})
    r = await client.get("/api/agent/commands", headers=agent)
    assert r.json() == {"docker_commands": [], "kube_commands": [], "backup_commands": [],
                        "site_probes": [], "alert_rechecks": []}


async def test_agent_poll_light_row_covers_source_check(client, auth_headers, tmp_path, monkeypatch):
    """Легкая строка опроса (_poll_server) проходит все ветки проверки источника и выдачи заданий
    без полной строки. Обращение к незагруженному столбцу падает сразу (raiseload): новый столбец
    в require_agent_source, fast_agent или _open без правки _poll_server ловит этот тест, а не
    MissingGreenlet на проде."""
    from types import SimpleNamespace

    from sqlalchemy import inspect as sa_inspect
    from sqlalchemy.exc import InvalidRequestError

    from app import agent_auth, gre, manual_probe
    from tests.test_agent_source_acl import OTHER, PRIMARY, _request, _snapshot

    monkeypatch.setattr(agent_auth, "get_settings", lambda: SimpleNamespace(
        agent_source_guard=True, data_dir=str(tmp_path)))
    _snapshot(tmp_path, frontend_peer_ips=[], forwarded_proxy_ips=[])
    factory = _factory(client)
    async with factory() as s:
        relay = Server(name="relay-node", token_hash="fixture-relay", enabled=True, relay_enabled=True, agent_ip=OTHER)
        s.add(relay)
        await s.flush()
        s.add(Server(name="light-node", token_hash="fixture-light", enabled=True, agent_ip=PRIMARY,
                     agent_source_ips=["198.51.100.30"], gre_enabled=True, gre_net="10.254.0.0/30",
                     relay_via_id=relay.id, agent_version="2.60", last_report={"platform": "linux"}))
        await s.commit()
    node = gre.addrs("10.254.0.0/30")[1]
    async with factory() as s:
        server, platform, caps = (await s.execute(servers._poll_server("fixture-light"))).first()
        assert (platform, caps) == ("linux", None)
        assert {"last_report", "alert_state", "token_hash"} <= sa_inspect(server).unloaded
        with pytest.raises(InvalidRequestError):
            _ = server.last_report  # без raiseload здесь была бы ленивая загрузка
        for ip in (PRIMARY, "198.51.100.30", node, OTHER):  # свой, доп., через GRE, через relay
            assert await agent_auth.require_agent_source(server, _request(ip), s) == ip
        assert manual_probe.fast_agent(server)
        assert await manual_probe.take_fast_tasks(s, server, datetime.now(timezone.utc)) == []
        with pytest.raises(Exception) as denied:  # чужой адрес: отказ и запись подсказки
            await agent_auth.require_agent_source(server, _request("192.0.2.77"), s)
        assert getattr(denied.value, "status_code", None) == 403


# --- чистка ------------------------------------------------------------------------------------

async def _count(factory, model, *cond) -> int:
    async with factory() as s:
        return await s.scalar(select(func.count()).select_from(model).where(*cond))


async def test_prune_commits_each_batch_and_resumes(client, auth_headers, monkeypatch):
    """Пачка - своя транзакция: кончился бюджет - сделанное остается, остаток доделывает
    следующий запуск. Свежие строки не трогаются."""
    factory = _factory(client)
    sid, _token = await _server(client, auth_headers, "prune-node")
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=4000)  # старше любого срока хранения (до 3650 дней)
    async with factory() as s:
        s.add_all([ServerMetric(server_id=sid, ts=old + timedelta(minutes=i)) for i in range(7)])
        s.add_all([ServerMetric(server_id=sid, ts=now - timedelta(minutes=i)) for i in range(2)])
        s.add_all([WebErrorSample(server_id=sid, ts=old + timedelta(minutes=i), src_ts=i, e5=1) for i in range(4)])
        await s.commit()
    day = now - timedelta(days=1)
    jobs = [("server_metrics", ServerMetric, ServerMetric.ts < day, None),
            ("web_error_samples", WebErrorSample, WebErrorSample.ts < day, None)]
    ticks = iter([0.0, 0.0])  # срок и одна пачка, дальше бюджет кончился
    monkeypatch.setattr(retention, "_clock", lambda: next(ticks, 1e9))
    done, left = await retention.prune_batches(factory, jobs, batch=3)
    assert done == {"server_metrics": 3, "web_error_samples": 0}
    assert left == ["server_metrics", "web_error_samples"]
    assert await _count(factory, ServerMetric) == 9 - 3  # пачка закоммичена, хоть запуск и не дошел до конца
    ticks = iter([0.0, 0.0, 0.0])  # две пачки: по кругу, по одной на таблицу
    done, left = await retention.prune_batches(factory, jobs, batch=3)
    assert done == {"server_metrics": 3, "web_error_samples": 3} and len(left) == 2

    monkeypatch.setattr(retention, "PRUNE_BATCH", 3)
    monkeypatch.setattr(retention, "_clock", lambda: 0.0)
    commits = []

    def on_commit(conn):
        commits.append(1)

    engine = client._transport.app.state.engine.sync_engine  # noqa: SLF001
    event.listen(engine, "commit", on_commit)
    try:
        await collector._prune(factory, Settings())
    finally:
        event.remove(engine, "commit", on_commit)
    assert await _count(factory, ServerMetric) == 2
    assert await _count(factory, WebErrorSample) == 0
    assert len(commits) >= 3  # остаток (по строке в двух таблицах) и прочие таблицы - отдельными транзакциями


async def test_prune_backlog_reruns_before_the_hour(client, auth_headers, monkeypatch):
    """Чистка не уложилась в бюджет - следующая через PRUNE_CATCHUP_S, а не через час: остаток
    после снижения срока хранения по минуте в час разбирался сутками. Доделала - снова раз в час."""
    factory = _factory(client)
    sid, _token = await _server(client, auth_headers, "backlog-node")
    now = datetime.now(timezone.utc)
    old = now - timedelta(days=4000)
    async with factory() as s:
        s.add_all([ServerMetric(server_id=sid, ts=old + timedelta(minutes=i)) for i in range(5)])
        await s.commit()
    jobs = [("server_metrics", ServerMetric, ServerMetric.ts < now - timedelta(days=1), None)]
    hour = 3600
    soon = now + timedelta(seconds=retention.PRUNE_CATCHUP_S + 1)
    assert retention.prune_due(factory, None, now, hour)
    ticks = iter([0.0, 0.0])  # срок и одна пачка, дальше бюджет кончился
    monkeypatch.setattr(retention, "_clock", lambda: next(ticks, 1e9))
    _done, left = await retention.prune_batches(factory, jobs, batch=2)
    assert left == ["server_metrics"]
    assert not retention.prune_due(factory, now, now + timedelta(seconds=60), hour)
    assert retention.prune_due(factory, now, soon, hour)
    monkeypatch.setattr(retention, "_clock", lambda: 0.0)
    _done, left = await retention.prune_batches(factory, jobs, batch=2)
    assert left == [] and await _count(factory, ServerMetric) == 0
    assert not retention.prune_due(factory, now, soon, hour)
    assert retention.prune_due(factory, now, now + timedelta(seconds=hour), hour)


async def test_prune_backlog_of_the_notification_queue_reruns_before_the_hour(client, monkeypatch):
    """Очередь уведомлений чистится своим бюджетом после таблиц. Не уложилась - следующая чистка тоже
    через PRUNE_CATCHUP_S: остаток событий после простоя иначе разбирался по 10 с в час."""
    from app import notification_store

    factory = _factory(client)
    now = datetime.now(timezone.utc)
    hour = 3600
    soon = now + timedelta(seconds=retention.PRUNE_CATCHUP_S + 1)
    monkeypatch.setattr(retention, "_clock", lambda: 0.0)  # таблицы доделаны
    ticks = iter([0.0])  # срок очереди, дальше ее бюджет кончился
    monkeypatch.setattr(notification_store, "_monotonic", lambda: next(ticks, 1e9))
    await collector._prune(factory, Settings())
    assert notification_store.backlog(factory)
    assert retention.prune_due(factory, now, soon, hour)
    monkeypatch.setattr(notification_store, "_monotonic", lambda: 0.0)
    await collector._prune(factory, Settings())
    assert not notification_store.backlog(factory)
    assert not retention.prune_due(factory, now, soon, hour)


async def test_prune_clears_web_lines_once(client, auth_headers):
    """Строки 5xx старше недели обнуляются один раз: уже пустые (JSON null из ORM или NULL)
    повторно не переписываются, свежие остаются."""
    factory = _factory(client)
    sid, _token = await _server(client, auth_headers, "lines-node")
    now = datetime.now(timezone.utc)
    band = now - retention.WEB_LINES_KEEP - timedelta(days=1)
    async with factory() as s:
        s.add(WebErrorSample(server_id=sid, ts=band, src_ts=1, e5=3, lines=["GET /a 502"]))
        s.add(WebErrorSample(server_id=sid, ts=band, src_ts=2, e5=3, lines=None))
        s.add(WebErrorSample(server_id=sid, ts=band, src_ts=3, e5=3, lines=null()))
        s.add(WebErrorSample(server_id=sid, ts=now, src_ts=4, e5=3, lines=["GET /b 502"]))
        await s.commit()
    first = await collector._prune(factory, Settings())
    assert first["web_error_lines"] == 1
    second = await collector._prune(factory, Settings())
    assert second["web_error_lines"] == 0
    async with factory() as s:
        got = {r.src_ts: r.lines for r in await s.scalars(select(WebErrorSample).where(WebErrorSample.server_id == sid))}
    assert got == {1: None, 2: None, 3: None, 4: ["GET /b 502"]}


async def test_prune_clears_web_lines_missed_by_the_band(client, auth_headers):
    """Чистка не шла дольше двух дней (панель стояла, стадия падала): строки 5xx за пропущенные
    дни тоже обнуляются, а не живут весь срок хранения метрик. Дальше - полосой с прошлой чистки."""
    factory = _factory(client)
    sid, _token = await _server(client, auth_headers, "missed-node")
    now = datetime.now(timezone.utc)
    missed = now - retention.WEB_LINES_KEEP - timedelta(days=13)  # моложе server_days (30)
    async with factory() as s:
        s.add(WebErrorSample(server_id=sid, ts=missed, src_ts=1, e5=3, lines=["GET /a?ip=203.0.113.9 502"]))
        await s.commit()
    first = await collector._prune(factory, Settings())
    assert first["web_error_lines"] == 1
    async with factory() as s:
        assert await s.scalar(select(WebErrorSample.lines).where(WebErrorSample.src_ts == 1)) is None
    assert retention.lines_floor(factory) is not None
    with _Sql(client) as sql:
        await collector._prune(factory, Settings())
    upd = [q for q in sql.stmts if q.lstrip().upper().startswith("UPDATE WEB_ERROR_SAMPLES")]
    assert upd and all(q.count("web_error_samples.ts") >= 2 for q in upd)  # полоса: снизу и сверху


async def test_prune_batches_continue_after_the_last_id(client, auth_headers, monkeypatch):
    """Каждая следующая пачка начинается после последнего id предыдущей: обнуление строк 5xx без
    нижней границы (первый запуск процесса) перечитывало уже обработанное каждой пачкой, и время
    пачки росло с таблицей. Все строки в окне обнулены, пустые и свежие не тронуты."""
    from sqlalchemy import Text, and_, cast

    factory = _factory(client)
    sid, _token = await _server(client, auth_headers, "after-id-node")
    now = datetime.now(timezone.utc)
    old = now - retention.WEB_LINES_KEEP - timedelta(days=20)
    async with factory() as s:
        for i in range(9):
            s.add(WebErrorSample(server_id=sid, ts=old + timedelta(minutes=i), src_ts=i, e5=3,
                                 lines=None if i in (2, 5) else [f"GET /{i} 502"]))
        s.add(WebErrorSample(server_id=sid, ts=now, src_ts=99, e5=3, lines=["GET /new 502"]))
        await s.commit()
    W = WebErrorSample
    cond = and_(W.server_id == sid, W.ts < now - retention.WEB_LINES_KEEP, W.lines.is_not(None),
                cast(W.lines, Text) != "null")
    monkeypatch.setattr(retention, "_clock", lambda: 0.0)
    with _Sql(client) as sql:
        done, left = await retention.prune_batches(factory, [("lines", W, cond, {"lines": null()})], batch=2)
    assert done == {"lines": 7} and left == []
    async with factory() as s:
        got = {r.src_ts: r.lines for r in await s.scalars(select(W).where(W.server_id == sid))}
    assert got == {**{i: None for i in range(9)}, 99: ["GET /new 502"]}
    upd = [q for q in sql.stmts if q.lstrip().upper().startswith("UPDATE WEB_ERROR_SAMPLES")]
    assert len(upd) == 4  # 2 + 2 + 2 + 1
    assert "web_error_samples.id >" not in upd[0]
    assert all("web_error_samples.id >" in q for q in upd[1:])


# --- простои в отчете --------------------------------------------------------------------------

def test_overlap_servers_matches_pairwise():
    """Один проход по границам дает то же, что попарное сравнение: со смежными и вложенными
    простоями, с пересечениями внутри одного сервера."""
    from app.api.report import _overlap_servers

    rnd = random.Random(3)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for _ in range(300):
        flat = []
        for sid in range(rnd.randint(1, 8)):
            t = rnd.randint(0, 20)
            for _ in range(rnd.randint(0, 6)):
                d = rnd.randint(1, 25)
                flat.append((sid, base + timedelta(minutes=t), base + timedelta(minutes=t + d)))
                t += rnd.choice([d, max(1, d - 5), d + rnd.randint(0, 15)])
        rnd.shuffle(flat)
        ref = [len({o for o, oa, ob in flat if oa < b and ob > a}) for _sid, a, b in flat]
        assert _overlap_servers(flat) == ref
    assert _overlap_servers([]) == []
    # пустые интервалы и полностью совпадающие простои разных серверов
    t0 = base + timedelta(hours=1)
    t1 = t0 + timedelta(minutes=10)
    flat = [(1, t0, t1), (2, t0, t1), (3, t0, t1), (4, t0, t0), (5, t1, t1), (1, t1, t1 + timedelta(minutes=1)),
            (6, t0 - timedelta(minutes=5), t0), (7, t1, t1 + timedelta(minutes=5))]
    for _ in range(20):
        rnd.shuffle(flat)
        ref = [len({o for o, oa, ob in flat if oa < b and ob > a}) for _sid, a, b in flat]
        assert _overlap_servers(flat) == ref
    assert _overlap_servers([(1, t0, t0)]) == [0]


async def test_period_report_reads_metrics_once(client, auth_headers):
    """Простои за период и за прошлый такой же - из одного прохода по метрикам; числа те же, что у двух."""
    from app.api import report

    now = datetime.now(timezone.utc).replace(microsecond=0)
    since, prev_since = now - timedelta(days=7), now - timedelta(days=14)
    # часы молчания (от конца периода назад): через границу периодов, через сутки до нее, целиком в прошлом
    quiet = {"a": [(166, 170)], "b": [(150, 200)], "c": [(20, 22), (190, 191), (300, 340)], "d": [(330, 400)], **{f"e{i}": [] for i in range(4)}}
    async with _factory(client)() as s:
        for name, off in quiet.items():
            srv = Server(name=name, token_hash=name, last_seen=now, enabled=True)
            s.add(srv)
            await s.flush()
            await s.execute(insert(ServerMetric), [
                {"server_id": srv.id, "ts": now - timedelta(minutes=m)} for m in range(0, 24 * 60 * 17, 3)
                if not any(a * 60 < m < b * 60 for a, b in off)])
        await s.commit()
    with _Sql(client) as sql:
        r = await client.get("/api/report?days=7", headers=auth_headers)
    assert r.status_code == 200, r.text
    # каждые сутки читаются один раз: два периода и сутки до них
    assert sum("lag(" in x for x in sql.stmts) == 15
    async with _factory(client)() as s:
        srvs = list(await s.scalars(select(Server)))
        both = await report._metric_gaps(s, srvs, prev_since, now)
        # то же, что подряд по всем точкам, в том числе через границу суток и через молчавшие целиком сутки
        want = []
        for srv in srvs:
            ts = [report._aware(t) for t in await s.scalars(select(ServerMetric.ts).where(
                ServerMetric.server_id == srv.id, ServerMetric.ts >= prev_since - timedelta(days=1), ServerMetric.ts < now).order_by(ServerMetric.ts))]
            want += [(srv.id, a, b) for a, b in zip(ts, ts[1:]) if (b - a).total_seconds() > report._silent_after(srv)]
        assert sorted(both) == sorted(want) and len(want) >= 5
        for lo, hi in ((since, now), (prev_since, since)):
            one = report._offline_gaps(await report._metric_gaps(s, srvs, lo, hi), srvs, lo, hi, now, tail=False)
            got = report._offline_gaps(both, srvs, lo, hi, now, tail=False)
            assert {k: sorted(v) for k, v in one[0].items()} == {k: sorted(v) for k, v in got[0].items()}
            assert one[1] == got[1] and any(one[0].values())
