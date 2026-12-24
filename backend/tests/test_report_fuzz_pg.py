"""Порченые отчеты против всей панели: прием, стадии планировщика, страницы парка и карточка.

Берем полный синтетический отчет (fixtures/report_full.json, собран из отчетов остальных тестов),
портим случайные значения на любой глубине и смотрим, что одна нода не мешает другим. Зерно
постоянное, поэтому набор один и тот же; больше случаев - KERVAX_FUZZ=<число порций>. Файл *_pg.py:
в CI идет и на PostgreSQL (pytest -m pg), половина этих ошибок на SQLite не видна."""
import json
import logging
import os
import random
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app import (autoban, bsrv_mirror, changes, collector, disk_forecast, disk_wear, gitlab, heartbeat, liveness,
                 open_ports, report_data, request_watch, software, timeline, webfiles)
from app.config import get_settings
from app.models import Server
from tests.test_api_access import _server

FULL = json.loads((Path(__file__).parent / "fixtures" / "report_full.json").read_text(encoding="utf-8"))
ROUNDS = int(os.getenv("KERVAX_FUZZ", "4"))
NODES, PER_NODE = 10, 6  # нод в порции и порченых блоков в отчете каждой
ODD = [None, "x", "", "a\x00b", "a\ud83d", "\u00b2", "9.x", "NaN", "2026-13-45T99:99:99", "я" * 3000, 5, -1, 1.5, 1e300, -1e300,
       2**70, 10**400, True, [], [1], [None], ["x", None, {}], {}, {"a": 1}, {"x": None}]
PAGES = ["/api/servers", "/api/checks", "/api/checks/overview", "/api/checks/known-hosts", "/api/checks/discovered",
         "/api/checks/local-probe-suggestions", "/api/search?q=nginx", "/api/depmap", "/api/report", "/api/report/inventory",
         "/api/vulns", "/api/servers/fleet-rollout", "/api/settings/ansible/nodes", "/api/alerts/coverage",
         "/api/backup/overview", "/api/locations/overview", "/api/alert-history", "/api/panel-requests"]
CARD = ["", "/software", "/vulns", "/timeline", "/packages", "/oom", "/oom-events", "/autoban", "/links", "/traffic", "/usage",
        "/metrics?hours=1", "/web-errors"]


def _paths(v, pre=()):
    """Пути значений; у списка - первый элемент, у остальных та же форма."""
    out = [pre] if pre else []
    for k, x in v.items() if isinstance(v, dict) else list(enumerate(v))[:1] if isinstance(v, list) else ():
        out += _paths(x, (*pre, k))
    return out


def _fresh(v, shift: int):
    """Время в отчете - к сегодняшнему дню: по старому блоку разборы молчат."""
    if isinstance(v, dict):
        return {k: _fresh(x, shift) for k, x in v.items()}
    if isinstance(v, list):
        return [_fresh(x, shift) for x in v]
    return v + shift if type(v) in (int, float) and 1.6e9 < v < 2.1e9 else v


def _report() -> dict:
    now = int(time.time())
    rep = {k: _fresh(v, now - FULL["clock_unix"]) for k, v in FULL.items()}
    return rep | {"clock_unix": now}


def _spoil(rnd: random.Random, rep: dict, blocks: list) -> list[str]:
    done = []
    for path in rnd.sample(blocks, PER_NODE):
        root = rep
        for part in path[:-1]:
            root = root[part]
        # поле верхнего уровня не того вида прием отклоняет целиком (422): портим вложенное
        inner = rnd.choice(([()] if len(path) > 1 else []) + _paths(root[path[-1]]))
        full = (*path, *inner)
        cur = rep
        for part in full[:-1]:
            cur = cur[part]
        odd = rnd.choice(ODD)
        if rnd.random() < 0.1:
            del cur[full[-1]]
        elif isinstance(cur[full[-1]], list) and rnd.random() < 0.3:
            cur[full[-1]] = [odd, *cur[full[-1]]]
        else:
            cur[full[-1]] = odd
        done.append(f"{'.'.join(map(str, full))} = {ascii(odd)[:40]}")
    return done


def _stages(f, st, now):
    return {
        "changes": lambda: changes.track(f, now), "timeline": lambda: timeline.track(f, now),
        "webfiles": lambda: webfiles.track(f, now), "forecast": lambda: disk_forecast.update_disk_forecasts(f, now),
        "wear": lambda: disk_wear.refresh(f, now, collector.disk_health_block), "software": lambda: software.refresh(f, now),
        "alerts": lambda: collector.evaluate_servers(f, st, now), "again": lambda: collector.evaluate_servers(f, st, now),
        "maintenance": lambda: collector.maintenance_tick(f, st, now), "autofix": lambda: collector.autofix_disks(f, now),
        "analysis": lambda: collector.request_disk_analysis(f, now), "logs": lambda: collector.request_job_logs(f, now),
        "rebind": lambda: collector.rebind_local_probes(f), "uncovered": lambda: collector._track_uncovered(f, now),
        "daily": lambda: collector._daily_uncovered(f, st), "tamper": lambda: collector.tamper_alerts(f, st, now),
        "locations": lambda: collector.evaluate_location_alerts(f, st, now), "gitlab": lambda: gitlab.refresh(f, now),
        "ports": lambda: open_ports._scan_due(f, now), "liveness": lambda: liveness._base_due(f, now),
        "pulls": lambda: bsrv_mirror.queue_pulls(f, now, collector.seen_online), "allow": lambda: autoban.sync_allow(f, now),
        "requests": lambda: request_watch.check(f, st, now),
    }


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    async def closed(*a, **k):
        return "closed"

    async def nothing(*a, **k):
        return {"tags": {}, "stops": {}}

    monkeypatch.setattr(open_ports, "probe", closed)
    monkeypatch.setattr(gitlab, "fetch", nothing)
    monkeypatch.setattr(collector, "_NEW_SERVER_QUIET", 0, raising=False)
    heartbeat.reset()
    report_data._logged.clear()
    yield
    heartbeat.reset()


def test_full_report_covers_the_panel():
    assert len(_paths(FULL)) > 700 and len(FULL["extras"]) > 20


async def test_spoiled_reports_do_not_break_the_panel(client, auth_headers, monkeypatch, caplog):
    caplog.set_level(logging.CRITICAL)
    rnd = random.Random(20261224)
    f, st = client._transport.app.state.session_factory, get_settings()  # noqa: SLF001
    _, good = await _server(client, auth_headers, "node-good")
    nodes = [await _server(client, auth_headers, f"node-{i}") for i in range(NODES)]
    blocks = [(k,) for k, v in FULL.items() if k != "extras" and _paths(v)] + [("extras", k) for k in FULL["extras"]]
    failed, taken = [], 0
    base = datetime.now(timezone.utc)
    for n in range(ROUNDS):
        assert (await client.post("/api/agent/report", headers=good, json=_report())).status_code == 200
        what = {}
        for sid, ah in nodes:
            rep = _report()
            what[sid] = _spoil(rnd, rep, blocks)
            # как шлет агент: половина пары и NUL - экранированными, ascii-текстом
            r = await client.post("/api/agent/report", headers={**ah, "Content-Type": "application/json"}, content=json.dumps(rep))
            if r.status_code != 200 and not (r.status_code == 422 and r.json()["detail"][0]["loc"][0] == "body"):
                failed.append((f"прием {r.status_code}", what[sid]))
            taken += r.status_code == 200
        now = base + timedelta(minutes=n)
        for mod in (changes, timeline, disk_wear, software, webfiles):
            for a in ("_last_track", "_last_run"):
                if hasattr(mod, a):
                    monkeypatch.setattr(mod, a, None)
        for name, run in _stages(f, st, now).items():
            try:
                await run()
            except Exception as exc:  # noqa: BLE001
                failed.append((f"стадия {name}", repr(exc)[:300], what))
        for url in PAGES + [f"/api/servers/{sid}{x}" for sid, _ in nodes[:3] for x in CARD]:
            try:
                code = (await client.get(url, headers=auth_headers)).status_code
            except Exception as exc:  # noqa: BLE001
                code = repr(exc)[:300]
            if code != 200:
                failed.append((url, code, what))
        # соседняя нода оценена как обычно
        mine = next(x for x in (await client.get("/api/servers", headers=auth_headers)).json() if x["name"] == "node-good")
        odd = [p for p in mine["problems"] if p["kind"] == report_data.KIND]
        if odd or not mine["online"]:
            failed.append(("соседняя нода", odd, what))
    assert not failed, "\n".join(str(x)[:1500] for x in failed[:10])
    assert taken > ROUNDS * NODES / 2
    # после исправного отчета следов порчи не остается
    for sid, ah in nodes:
        assert (await client.post("/api/agent/report", headers=ah, json=_report())).status_code == 200
    await collector.evaluate_servers(f, st, base + timedelta(minutes=ROUNDS))
    async with f() as s:
        assert all(report_data.INGEST_KEY not in x.last_report for x in await s.scalars(select(Server)))
