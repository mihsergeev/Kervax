"""Кривой отчет одной ноды не роняет список серверов, карточку и инвентаризацию для всех
(app/report_data.py): сервер отдается без разборов, с пунктом "данные отчета не разобрались"."""
import logging
import time

import pytest

from app import report_data, report_shape


@pytest.fixture(autouse=True)
def _unknown_shape(monkeypatch):
    """Известные кривые поля прием выбрасывает (app/report_shape.py). Здесь - защита от тех, которых в
    его списке нет, поэтому отчет доходит до разборов как есть."""
    monkeypatch.setattr(report_shape, "clean", lambda rep: [])


async def _enroll(client, auth_headers, name):
    r = await client.post("/api/servers", json={"name": name}, headers=auth_headers)
    assert r.status_code == 201
    return r.json()["server"]["id"], {"Authorization": f"Bearer {r.json()['token']}"}


def _bad_blocks(now: int) -> list[dict]:
    return [
        # репозитории бэкап-сервера строками, а не объектами
        {"backup_server": {"present": True, "running": True, "repos": ["x", 1]}},
        # ноды и поды кластера не того формата
        {"kube": {"present": True, "access": True, "nodes": [1, "x"], "pods": "x", "cronjobs": 5}},
        # блок helper'а со списком вместо словаря
        {"extras": {"cron": {"ts": now, "v": 1, "jobs": 5}}},
        {"extras": {"disk-health": {"ts": now, "v": 1, "disks": 5, "io": 5}}},
        {"db_stats": [{"engine": "pg", "dbs": 5}]},
    ]


@pytest.mark.parametrize("case", range(5))
async def test_bad_report_block_does_not_break_list(client, auth_headers, case, caplog):
    report_data._logged.clear()
    now = int(time.time())
    good_id, good = await _enroll(client, auth_headers, "good-a")
    bad_id, bad = await _enroll(client, auth_headers, "bad-a")
    base = {"hostname": "h", "agent_version": "2.90", "uptime_seconds": 1000, "clock_unix": now}
    assert (await client.post("/api/agent/report", json=base, headers=good)).status_code == 200
    r = await client.post("/api/agent/report", json={**base, **_bad_blocks(now)[case]}, headers=bad)
    assert r.status_code == 200, r.text

    with caplog.at_level(logging.ERROR, logger="kervax.report_data"):
        r = await client.get("/api/servers", headers=auth_headers)
    assert r.status_code == 200, r.text
    by = {s["id"]: s for s in r.json()}
    assert set(by) == {good_id, bad_id}
    assert not [p for p in by[good_id]["problems"] if p["kind"] == report_data.KIND]
    assert [p for p in by[bad_id]["problems"] if p["kind"] == report_data.KIND]
    assert by[bad_id]["online"] is True
    assert any("не разобрался" in m for m in caplog.messages)

    r = await client.get(f"/api/servers/{bad_id}", headers=auth_headers)
    assert r.status_code == 200, r.text
    r = await client.get("/api/report/inventory", headers=auth_headers)
    assert r.status_code == 200, r.text
    assert {s["id"] for s in r.json()["servers"]} == {good_id, bad_id}


async def test_bad_block_marks_only_its_server(client, auth_headers):
    report_data._logged.clear()
    now = int(time.time())
    good_id, good = await _enroll(client, auth_headers, "good-b")
    bad_id, bad = await _enroll(client, auth_headers, "bad-b")
    base = {"hostname": "h", "agent_version": "2.90", "uptime_seconds": 1000, "clock_unix": now}
    assert (await client.post("/api/agent/report", json=base, headers=good)).status_code == 200
    r = await client.post("/api/agent/report", json={**base, "backup_server": {"present": True, "repos": ["x"]}},
                          headers=bad)
    assert r.status_code == 200
    r = await client.get("/api/servers", headers=auth_headers)
    assert r.status_code == 200, r.text
    by = {s["id"]: s for s in r.json()}
    probs = [p for p in by[bad_id]["problems"] if p["kind"] == report_data.KIND]
    assert len(probs) == 1 and probs[0]["level"] == 1 and "не разобралась" in probs[0]["text"]
    # заглушка - по месту поломки, а не одна на все
    assert probs[0]["mute"].startswith("report_data:") and probs[0]["mute"] != "report_data:"
    assert by[bad_id]["name"] == "bad-b" and by[bad_id]["last_report"]["backup_server"]["repos"] == ["x"]


def test_fleet_skips_only_broken_servers():
    class S:
        def __init__(self, sid, v):
            self.id, self.name, self.v = sid, f"s{sid}", v

    def names(servers):
        return {s.name.upper() + s.v.lower() for s in servers}

    report_data._logged.clear()
    assert report_data.fleet(names, [S(1, "a"), S(2, 5), S(3, "b")]) == {"S1a", "S3b"}

    def pair(servers):
        # падает только на сочетании серверов, по отдельности каждый разбирается
        if len(servers) > 1:
            raise ValueError("pair")
        return {s.name for s in servers}

    assert report_data.fleet(pair, [S(1, "a"), S(2, "b")]) == set()


async def test_report_problem_can_be_muted(client, auth_headers, monkeypatch):
    """"Не алертить" у пункта про кривой отчет его прячет - и в списке, и в карточке."""
    from app import autoban

    monkeypatch.setattr(autoban, "_last_ts", {})
    report_data._logged.clear()
    now = int(time.time())
    base = {"hostname": "h", "agent_version": "2.90", "uptime_seconds": 1000, "clock_unix": now}
    view_id, view = await _enroll(client, auth_headers, "mute-view")
    r = await client.post("/api/agent/report", json={**base, "backup_server": {"present": True, "repos": ["x"]}},
                          headers=view)
    assert r.status_code == 200
    ing_id, ing = await _enroll(client, auth_headers, "mute-ingest")
    bans = [{"ip": "198.51.100.9", "since": now - 60, "until": now + 600, "hits": 13}]
    real = autoban.count

    def broken(v, *a):
        if v == 13:
            raise ValueError("bad hits")
        return real(v, *a)

    monkeypatch.setattr(autoban, "count", broken)
    r = await client.post("/api/agent/report", headers=ing,
                          json={**base, "extras": {"autoban": {"v": 1, "ts": now, "bans": bans}}})
    assert r.status_code == 200

    async def shown(sid):
        lst = {s["id"]: s for s in (await client.get("/api/servers", headers=auth_headers)).json()}
        card = (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()
        return ([p for p in lst[sid]["problems"] if p["kind"] == report_data.KIND],
                [p for p in card["problems"] if p["kind"] == report_data.KIND])

    for sid in (view_id, ing_id):
        in_list, in_card = await shown(sid)
        assert in_list and in_card
        # список и карточка разбирают разное, и место поломки у них может быть свое
        keys = sorted({p["mute"] for p in in_list + in_card})
        r = await client.post(f"/api/servers/{sid}/alert-mutes", json={"add": keys}, headers=auth_headers)
        assert r.status_code == 200, r.text
        assert not [p for p in r.json()["problems"] if p["kind"] == report_data.KIND]
        assert await shown(sid) == ([], [])


async def test_broken_block_does_not_hide_safety_findings(client, auth_headers, monkeypatch):
    """Кривой блок бэкапов роняет разбор карточки, но второй root и privileged-контейнер в ней видны.
    Упал и сам разбор безопасности - остальные на месте, о нем свой пункт"""
    from app import ssh_audit

    report_data._logged.clear()
    now = int(time.time())
    sid, agent = await _enroll(client, auth_headers, "bad-e")
    snap = {"v": 1, "ts": now, "seen_since": now - 400 * 86400, "keys": [], "sudo": {},
            "users": [{"n": "toor", "uid": 0, "pw": "P", "last": 0}],
            "ssh": {"pass": "yes", "root": "yes", "rootpass": "yes", "ports": [22], "fail": 0}}
    body = {"hostname": "h", "agent_version": "2.90", "uptime_seconds": 1000, "clock_unix": now,
            "backup_server": {"present": True, "running": True, "repos": ["x", 1]}, "extras": {"changes": snap},
            "docker": {"present": True, "access": True, "containers": [
                {"name": "edge", "image": "shop/web:1", "state": "running", "status": "Up 3 days", "priv": True}]}}
    assert (await client.post("/api/agent/report", json=body, headers=agent)).status_code == 200

    async def card():
        r = await client.get(f"/api/servers/{sid}", headers=auth_headers)
        assert r.status_code == 200, r.text
        return r.json()

    c = await card()
    assert [p["kind"] for p in c["problems"]] == [report_data.KIND]
    assert [(a["name"], a["uid"]) for a in c["access"]["accounts"]] == [("toor", 0)] and c["ssh"]["root_password"]
    assert [x["name"] for x in c["docker_risk"] + c["docker_risk_pending"]] == ["edge"]

    def broken(*_a):
        raise TypeError("x")

    monkeypatch.setattr(ssh_audit, "view", broken)
    monkeypatch.setattr(ssh_audit, "advice", broken)
    c = await card()
    assert c["ssh"] is None and c["access"]["accounts"] and c["docker_risk"] + c["docker_risk_pending"]
    assert [p["kind"] for p in c["problems"]] == [report_data.KIND]  # место одно - пункт один


@pytest.mark.parametrize("bad", ["x", 5, [], None, True])
async def test_changes_block_of_a_wrong_type_is_named(client, auth_headers, bad):
    """Снимок доступов пришел не объектом: учетки и SSH пустеют, и без пункта это выглядело как "замечаний нет"."""
    sid, agent = await _enroll(client, auth_headers, "bad-c")
    body = {"hostname": "h", "agent_version": "2.90", "uptime_seconds": 1000, "extras": {"changes": bad}}
    assert (await client.post("/api/agent/report", json=body, headers=agent)).status_code == 200
    for c in ((await client.get(f"/api/servers/{sid}", headers=auth_headers)).json(), (await client.get("/api/servers", headers=auth_headers)).json()[0]):
        assert any(p["kind"] == report_data.KIND and "(changes)" in p["text"] for p in c["problems"])
    body["extras"] = {}
    assert (await client.post("/api/agent/report", json=body, headers=agent)).status_code == 200
    assert not (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()["problems"]
