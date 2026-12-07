"""Тяжелые пути, которые шли через event loop или одну транзакцию: график метрик бакетами в SQL,
сводка 5xx с потолком строк, опрос команд агентом без полной строки сервера, чистка пачками,
простои панели одним проходом. Данные синтетические. На SQLite и на PostgreSQL (pytest -m pg):
SQL-путь графика есть только на PostgreSQL, его сверка с расчетом в Python - там же."""
import os
import random
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, func, null, select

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
    monkeypatch.setattr(servers, "_WEB_ERR_ROWS", 5)
    with _Sql(client) as sql:
        r = await client.get(f"/api/servers/{sid}/web-errors?hours=720", headers=auth_headers)
    assert r.status_code == 200, r.text
    [row] = r.json()
    assert (row["errors"], row["minutes"], row["peak"], row["codes"]) == (4 + 5 + 6 + 7 + 8, 5, 8, {"502": 30})
    assert row["lines"][-1] == "GET /checkout 502 #7" and row["lines_n"] == 5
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
