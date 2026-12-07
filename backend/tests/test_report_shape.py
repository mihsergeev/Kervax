"""Кривой отчет одной ноды не ломает панель для всего парка: web_services с sites не списком
строк ({"sites": 5}, {"sites": [1]}) ронял привязку локальных проверок на каждом тике и отвечал
500 в мастере мониторов, а соседние поля отчета - учет непокрытого и проверку портов."""
from app import collector, open_ports, probe_scope, setup_scripts, try_probe
from app.api import checks as checks_api
from app.models import Server

AGENT = {"hostname": "bad-node", "os": "U", "agent_version": "2.55", "cpu_percent": 5, "mem_used": 1, "mem_total": 2}


async def test_bad_web_services_do_not_break_monitors_for_the_fleet(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "bad-node"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    rep = {**AGENT, "web_services": [{"kind": "nginx", "sites": [1, None, {"x": 1}, "ok.example.com"]},
                                     {"kind": 5, "sites": 5}, {"kind": "Caddy", "sites": "a.example.com"}]}
    assert (await client.post("/api/agent/report", json=rep, headers={"Authorization": f"Bearer {token}"})).status_code == 200
    got = (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()
    # при приеме: элементы - словари, kind - строка, sites - список строк
    web = got["last_report"]["web_services"]
    assert web == [{"kind": "nginx", "sites": ["ok.example.com"]}, {"kind": "", "sites": []}, {"kind": "Caddy", "sites": []}]
    r = await client.get("/api/checks/discovered", headers=auth_headers)
    assert r.status_code == 200 and [d["domain"] for d in r.json()["domains"]] == ["ok.example.com"]

    # отчет, сохраненный до исправления, читатели тоже переживают
    factory = client._transport.app.state.session_factory
    async with factory() as s:
        srv = await s.get(Server, sid)
        srv.last_report = {**srv.last_report, "web_services": [{"kind": "nginx", "sites": [1, "ok.example.com"]},
                                                               {"kind": "nginx", "sites": 5}, "nginx"]}
        await s.commit()
    r = await client.post("/api/checks", headers=auth_headers, json={
        "name": "ok", "type": "http", "target": "https://ok.example.com", "probe_local": True})
    assert r.status_code == 201, r.text
    await collector.rebind_local_probes(factory)
    r = await client.get("/api/checks/discovered", headers=auth_headers)
    assert r.status_code == 200 and [d["domain"] for d in r.json()["domains"]] == ["ok.example.com"]


def test_readers_skip_malformed_report_fields():
    rep = {"web_services": [{"kind": "nginx", "sites": 5}, {"kind": "nginx", "sites": [1, "a.example.com"]}, 7],
           "docker": {"containers": [1, {"name": "gl", "image": "gitlab/gitlab-ce", "compose": 5, "ports": 5}]},
           "kube": {"nodeports": 5}, "listen": 5, "ips": 5, "extras": {"changes": 5, "gitlab": 5}}
    srv = Server(id=1, name="n1", last_report=rep, external_ip="", local_ip="")
    assert probe_scope.target_host(1) == "" and probe_scope.target_host(None) == ""
    assert [s for _w, s in probe_scope.report_sites(rep)] == ["a.example.com"]
    assert probe_scope.report_sites({"web_services": 5}) == [] and probe_scope.report_sites(None) == []
    assert open_ports.site_names(srv) == ["a.example.com"]
    assert open_ports.targets(srv) == ([], {})
    assert try_probe.serving_web([srv], "a.example.com") == (srv, "nginx")
    assert checks_api._serving_servers([srv]) == {"a.example.com": (1, "n1")}
    assert setup_scripts.setup_needed("dockerproxy-setup", rep) is False
    assert setup_scripts.setup_needed("gitlab-setup", rep) is True
    ssh = Server(id=2, name="n2", last_report={"extras": {"changes": {"ssh": {"ports": 5, "banner": "x"}}}})
    assert open_ports._ssh_block(ssh) == {"ports": [], "banner": "x"}
