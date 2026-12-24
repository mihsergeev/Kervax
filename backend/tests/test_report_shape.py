"""Форма вложенных блоков отчета (app/report_shape.py): кривое поле одной ноды роняло разделы панели
у всех. Негодное выбрасывается и названо в карточке, остальное доходит как пришло."""
import copy
import json
import re
from pathlib import Path

import pytest

from app import report_data, report_shape
from app.models import Server
from tests.test_api_access import _report, _server

AGENT = Path(__file__).resolve().parents[2] / "agent"
C, P, R = {"name": "c", "image": "i"}, {"ns": "n", "name": "p"}, {"name": "r", "valid": True}
# что прислала нода, путь в отчете, что осталось (None - поля нет), как названо в карточке
CASES = [
    *(({"docker": {"present": True, "containers": v}}, "docker.containers", left, "docker.containers")
      for v, left in (("x", None), (5, None), ([None], []), ([None, C, "x"], [C]))),
    *(({"kube": {"access": True, "pods": v}}, "kube.pods", left, "kube.pods")
      for v, left in (("x", None), (5, None), ([None, P], [P]))),
    *(({"backup": {"service_result": v}}, "backup.service_result", left, "backup.service_result")
      for v, left in (({"a": 1}, None), ([], None), (True, None))),
    ({"backup": {"service_result": 5}}, "backup.service_result", "5", ""),
    ({"backup": {"restic_version": {}, "schedule": "03:20"}}, "backup", {"schedule": "03:20"}, "backup.restic_version"),
    *(({"backup_server": {"repos": v}}, "backup_server.repos", left, "backup_server.repos")
      for v, left in ((5, None), ([None, R], [R]))),
    ({"docker": {"version": {"a": 1}}}, "docker", {}, "docker.version"),
    ({"kube": {"flavor": {}}}, "kube", {}, "kube.flavor"),
    ({"services": [{"kind": "rabbitmq", "queues": [None, {"name": "q", "ready": "x"}]}]}, "services",
     [{"kind": "rabbitmq", "queues": [{"name": "q"}]}], "services.queues"),
    ({"services": [{"kind": {}, "queues": "x"}]}, "services", [{}], "services.kind"),
    ({"dns": {"servers": 5, "miss_ts": "x", "miss_ms": "7"}}, "dns", {"miss_ms": 7.0}, "dns.miss_ts"),
    ({"extras": {"disk-health": {"v": 1, "ts": [], "raid": "x"}}}, "extras.disk-health", {"v": 1}, "extras.disk-health.ts"),
    ({"disk_devs": [{"dev": {}, "util": []}, {"dev": "sda"}]}, "disk_devs", [{"dev": "sda"}], "disk_devs.dev"),
    ({"disk_writers": [{"name": {}, "w": 1}]}, "disk_writers", [{"w": 1}], "disk_writers.name"),
    ({"top_cpu": [{"comm": [], "cpu": 1}]}, "top_cpu", [{"cpu": 1}], "top_cpu.comm"),
    ({"top_cpu": [{"comm": "a", "cpu": None}, {"comm": "b", "cpu": 0}]}, "top_cpu", [{"comm": "b", "cpu": 0}], "top_cpu"),
    *(({"backup_server": {"repos": [{**R, "name": v}, R]}}, "backup_server.repos", [R], "backup_server.repos")
      for v in (None, {}, "__proto__")),
    ({"backup_server": {"repos": [{"name": 7}]}}, "backup_server.repos", [{"name": "7"}], ""),
    *(({"extras": {"backup-server": {"restic": {}, "repos": v}}}, "extras.backup-server", left, "extras.backup-server.repos")
      for v, left in (([None], {}), ({"a": None, "b": {"check_ts": "x", "z": 1}}, {"repos": {"b": {"z": 1}}}))),
    ({"extras": {"backup-runs": {"runs": [None, {"add": {}, "st": 1}]}}}, "extras.backup-runs", {"runs": [{"st": 1}]},
     "extras.backup-runs.runs"),
    ({"extras": {"gpu": [1], "own": [1]}}, "extras", {"own": [1]}, "extras.gpu"),
    ({"extras": {"vpn": {"ts": 1e300}}}, "extras.vpn", {}, "extras.vpn.ts"),
    ({"extras": {"web-rate": {"logs": "x"}}}, "extras.web-rate", {}, "extras.web-rate.logs"),
    ({"extras": {"queues": {"brokers": [{"queues": [{"ready": {}}]}]}}}, "extras.queues", {"brokers": [{"queues": [{}]}]},
     "extras.queues.brokers.queues.ready"),
    ({"extras": {"disk-health": {"missing": [{"dev": {}}]}}}, "extras.disk-health", {"missing": [{}]},
     "extras.disk-health.missing.dev"),
]


def _bare(v):
    """Без отметок о выброшенном (report_data.LOST_KEY): "*" - от записи ничего не осталось."""
    if isinstance(v, list):
        return [_bare(x) for x in v]
    if isinstance(v, dict):
        return {k: _bare(x) for k, x in v.items() if k != report_data.LOST_KEY and x != {report_data.LOST_KEY: ["*"]}}
    return v


@pytest.mark.parametrize("n", range(len(CASES)))
def test_odd_value_is_dropped_and_named(n):
    rep, path, left, name = CASES[n]
    rep = copy.deepcopy(rep)
    bad = report_shape.clean(rep)
    for part in path.split("."):
        rep = (rep or {}).get(part)
    assert _bare(rep) == left and (name in bad if name else not bad)


async def test_card_names_the_dropped_field(client, auth_headers, caplog):
    report_data._logged.clear()
    sid, ah = await _server(client, auth_headers, "node-shape")
    for _ in range(2):
        r = await client.post("/api/agent/report", headers=ah, json=_report(
            docker={"present": True, "access": True, "containers": "x", "version": "27.1"}, load=[1.0, 2.0, 3.0]))
        assert r.status_code == 200, r.text
    r = await client.get("/api/servers", headers=auth_headers)
    [srv] = r.json()
    assert srv["last_report"]["docker"] == {"present": True, "access": True, "version": "27.1"}
    assert srv["last_report"]["load"] == [1.0, 2.0, 3.0]
    assert any(p["kind"] == report_data.KIND and "docker.containers" in p["text"] for p in srv["problems"])
    assert len([m for m in caplog.messages if "docker.containers" in m]) == 1
    # исправный отчет снимает пометку
    assert (await client.post("/api/agent/report", headers=ah, json=_report())).status_code == 200
    async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
        assert report_data.INGEST_KEY not in (await s.get(Server, sid)).last_report


def _go_types() -> dict[str, dict[str, str]]:
    src = "\n".join((AGENT / f).read_text(encoding="utf-8") for f in ("main.go", "qdrant.go"))
    return {m[1]: dict((x[1], x[0].lstrip("*")) for x in re.findall(r'^\s*\w+\s+(\S+)\s+`json:"([^",]+)', m[2], re.M))
            for m in re.finditer(r"^type (\w+) struct \{\n(.*?)^\}", src, re.S | re.M)}


def test_shape_matches_the_agent():
    """Поле, которое агент шлет другим видом, здесь выбросило бы настоящие данные."""
    types = _go_types()
    num = {"int", "int64", "uint64", "float64"}
    seen = 0
    for path, kinds in report_shape._FIELDS.items():
        if path.startswith("extras."):
            continue  # блоки helper'ов: их вид проверяют тесты helper'ов
        t = "report"
        for part in path.replace("[]", "").split("."):
            t = types[t][part].lstrip("[]*")
        for kind, names in kinds.items():
            for f in names.split() if kind != "r" else ():
                go = types[t][f]
                ok = {"s": go == "string", "n": go in num, "l": go == "[]string",
                      "o": go.startswith("[]") and go[2:] in types}[kind]
                assert ok, (path, f, go)
                seen += 1
    assert seen > 100


def test_real_report_is_untouched():
    """Нормальные, пустые и незнакомые поля не меняются: старый агент и новый helper данных не теряют."""
    rep = {"docker": {"present": True, "containers": [{**C, "mem": 1, "cpu": 0.5, "ports": None, "new": {"a": [1]}}]},
           "kube": {"access": True, "pods": None, "nodes": [{"name": "n", "pressure": None}], "x": {}},
           "backup": {"service_result": "success", "success": 1, "dumps": []}, "dns": None, "services": [],
           "extras": {"disk-usage": {"v": 1, "ts": 1.5, "fs": [{"mount": "/"}], "items": []}, "own": [1], "z": {"ts": None}}}
    was = copy.deepcopy(rep)
    assert report_shape.clean(rep) == [] and rep == was
    assert report_shape.clean({"docker": "x", "extras": None, "kube": []}) == []


def test_every_helper_block_is_known():
    """Блоки, которые пишут helper'ы, перечислены все, а полный образец проходит без потерь."""
    names = {n for p in AGENT.glob("*.sh") for n in re.findall(r"report\.d/([a-z0-9-]+)\.json", p.read_text(encoding="utf-8"))}
    assert len(names) > 25 and names == report_shape._HELPERS
    rep = json.loads((Path(__file__).parent / "fixtures" / "report_full.json").read_text(encoding="utf-8"))
    was = copy.deepcopy(rep)
    assert report_shape.clean(rep) == [] and rep == was
