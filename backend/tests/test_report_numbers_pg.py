"""Числа отчета вне диапазона колонок и NaN не теряют отчет агента целиком. На PostgreSQL
переполнение INTEGER/BIGINT и NaN в json - ошибка базы на коммите, а она роняла прием всего
отчета; SQLite такое молча хранил. Файл *_pg.py: входит в прогон pytest -m pg."""
import json
import time

from sqlalchemy import select

from app import report_data
from app.models import AutobanBan, CheckIncident, Server, ServerTraffic, ServerUsage
from tests.test_manual_run import REPORT, _alerts_on, _capture_alerts, _incidents, _local_setup, _open_incident


async def _enroll(client, auth_headers, name):
    r = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
    assert r.status_code == 201
    return r.json()["server"]["id"], {"Authorization": f"Bearer {r.json()['token']}"}


def _factory(client):
    return client._transport.app.state.session_factory


def _body(**kw) -> dict:
    return {"hostname": "h", "agent_version": "2.90", "uptime_seconds": 1000, "clock_unix": int(time.time()),
            "cpu_percent": 4, **kw}


async def test_autoban_numbers_out_of_range(client, auth_headers, monkeypatch):
    from app import autoban

    monkeypatch.setattr(autoban, "_last_ts", {})
    sid, h = await _enroll(client, auth_headers, "ab-n")
    now = int(time.time())
    bans = [{"ip": "198.51.100.7", "since": now - 60, "until": 1e300, "n": 1e300, "hits": 2**70,
             "more": 1e300, "seen": 1e300},
            {"ip": "198.51.100.8", "since": 1e300, "until": now + 600}]
    body = _body(extras={"autoban": {"v": 1, "ts": now, "bans": bans}})
    r = await client.post("/api/agent/report", json=body, headers=h)
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        rows = list(await s.scalars(select(AutobanBan).where(AutobanBan.server_id == sid)))
        srv = await s.get(Server, sid)
    assert [x.ip for x in rows] == ["198.51.100.7"]
    assert rows[0].hits == rows[0].n == rows[0].more == rows[0].seen == report_data.I32
    assert report_data.INGEST_KEY not in srv.last_report and srv.last_report["cpu_percent"] == 4


async def test_traffic_counters_out_of_range(client, auth_headers):
    sid, h = await _enroll(client, auth_headers, "tr-n")

    def ifaces(v: int) -> list[dict]:
        return [{"if": f"eth{i}", "phys": True, "rx_total": v, "tx_total": 1} for i in range(3)] + [
            {"if": "eth9", "phys": True, "rx_total": 2**70 if v else 0, "tx_total": 1}]

    assert (await client.post("/api/agent/report", json=_body(net_ifaces=ifaces(0)), headers=h)).status_code == 200
    r = await client.post("/api/agent/report", json=_body(net_ifaces=ifaces(2**62)), headers=h)
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        row = await s.scalar(select(ServerTraffic).where(ServerTraffic.server_id == sid))
    assert row.rx == report_data.I64


async def test_usage_out_of_range(client, auth_headers):
    sid, h = await _enroll(client, auth_headers, "us-n")
    users = [{"kind": "proc", "name": "a", "rx": 1e300, "tx": 5, "s": 3600}]
    r = await client.post("/api/agent/report", json=_body(net_users=users), headers=h)
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        rows = list(await s.scalars(select(ServerUsage).where(ServerUsage.server_id == sid)))
    assert rows and max(x.a for x in rows) == report_data.I64


async def test_nan_and_infinity_are_dropped(client, auth_headers):
    """Разбор JSON принимает NaN и Infinity, а колонка json в PostgreSQL - нет."""
    sid, h = await _enroll(client, auth_headers, "nan-a")
    nan, inf = float("nan"), float("inf")
    body = _body(cpu_percent=nan, net_rx=inf, load=[nan, 1.0, 2.0], cpu_cores_pct=[5.0, -inf, 7.0],
                 extras={"x": {"v": inf, "w": 1, "l": [1, -inf, {"z": nan}]}})
    r = await client.post("/api/agent/report", content=json.dumps(body),
                          headers={**h, "Content-Type": "application/json"})
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        rep = (await s.get(Server, sid)).last_report
    assert rep["cpu_percent"] == 0.0 and rep["net_rx"] == 0.0
    # позиции в списках не съезжают: load - [1м, 5м, 15м], cpu_cores_pct - по ядрам
    assert rep["load"] == [0.0, 1.0, 2.0] and rep["cpu_cores_pct"] == [5.0, 0.0, 7.0]
    assert rep["extras"]["x"] == {"v": None, "w": 1, "l": [1, None, {"z": None, report_data.LOST_KEY: ["z"]}]}
    assert (await client.get("/api/servers", headers=auth_headers)).status_code == 200


async def test_top_level_numbers_out_of_range(client, auth_headers):
    """Поле верхнего уровня вне BIGINT - как не присланное; скачок счетчика OOM - в пределах колонки."""
    sid, h = await _enroll(client, auth_headers, "top-n")
    assert (await client.post("/api/agent/report", json=_body(oom_total=0), headers=h)).status_code == 200
    r = await client.post("/api/agent/report", headers=h,
                          json=_body(oom_total=2**40, mem_used=10**400, cpu_percent=10**400, mem_slab=2**70))
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        srv = await s.get(Server, sid)
    assert srv.oom_total == report_data.I32
    assert srv.last_report["mem_used"] == 0 and srv.last_report["cpu_percent"] == 0.0


async def test_recovery_is_sent_when_later_part_fails(client, auth_headers, monkeypatch):
    """Ответ на ручную проверку закрыл инцидент, а разбор дальше в той же части упал: закрытие
    коммитится вместе с отчетом, и отбой уходит, а не теряется вместе с очередью алертов."""
    from app.api import servers as servers_api

    await _alerts_on(client, auth_headers)
    sent = _capture_alerts(monkeypatch)
    cid, _sid, ah = await _local_setup(client, auth_headers, monkeypatch)
    await _open_incident(client, cid, notified=True)
    rid = (await client.post(f"/api/checks/{cid}/run", headers=auth_headers)).json()["run_pending"]
    assert rid

    async def broken(*_a, **_k):
        raise ValueError("bad path probes")

    monkeypatch.setattr(servers_api, "_store_path_probes", broken)
    r = await client.post("/api/agent/report", headers=ah, json=dict(REPORT, site_probes=[
        {"id": -rid, "code": 200, "latency_ms": 7, "kw_up_found": True}]))
    assert r.status_code == 200, r.text
    incs = await _incidents(client, cid)
    assert isinstance(incs[0], CheckIncident) and incs[0].ended_at is not None
    assert any("✅" in m for m in sent), sent


async def test_number_in_text_field_is_rejected(client, auth_headers):
    """Число в строковом поле - кривой отчет: 422, а не отчет с умолчаниями, который затер бы версию
    агента и снял выставленную админом цель обновления."""
    from app import schemas

    assert {"cpu_percent", "mem_used", "oom_total"} <= schemas._REPORT_NUMBERS
    assert not {"agent_version", "hostname", "platform"} & schemas._REPORT_NUMBERS
    sid, h = await _enroll(client, auth_headers, "ver-a")
    assert (await client.post("/api/agent/report", json=_body(), headers=h)).status_code == 200
    async with _factory(client)() as s:
        srv = await s.get(Server, sid)
        srv.target_agent_version = "2.91"
        await s.commit()
    # hostname - как остальные строковые поля: не строка - 422 (раньше schemas._hostname_ok превращал
    # ее в "" и принимал отчет). Кривая строка по-прежнему не роняет отчет, имя просто не берется
    for bad in ({"agent_version": 1e300}, {"agent_version": 2**70}, {"platform": 2**70},
                {"hostname": 2**70}, {"hostname": 1e300}, {"hostname": 7}, {"hostname": None},
                {"hostname": ["h"]}, {"hostname": {"n": "h"}}):
        r = await client.post("/api/agent/report", json=_body(**bad), headers=h)
        assert r.status_code == 422, (bad, r.text)
    async with _factory(client)() as s:
        srv = await s.get(Server, sid)
    assert srv.agent_version == "2.90" and srv.target_agent_version == "2.91" and srv.hostname == "h"
    r = await client.post("/api/agent/report", json=_body(hostname="h; rm -rf /"), headers=h)
    assert r.status_code == 200, r.text
    async with _factory(client)() as s:
        srv = await s.get(Server, sid)
    assert srv.hostname == "h"  # кривое имя не берется, прежнее остается
