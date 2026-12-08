"""Кривой отчет одной ноды не роняет список серверов, карточку и инвентаризацию для всех
(app/report_data.py): сервер отдается без разборов, с пунктом "данные отчета не разобрались"."""
import logging
import time

import pytest

from app import report_data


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
        {"os_upd": {"reboot": True, "reboot_pkgs": 5}},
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
