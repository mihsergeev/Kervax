"""Что открыто в интернет: какие порты проверять, как понимать ответ прокси, что считать новым
портом и опасным сервисом, алерты и строки на главной."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import collector, mute_watch, open_ports, report_data
from app.alerts import full_text
from app.models import Server

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)


def _srv(rep=None, exposure=None, **kw):
    base = dict(id=1, name="n1", token_hash="x", enabled=True, backup_not_required=True, last_seen=NOW,
                offline_after_seconds=120, alert_sustain_seconds=900, last_report=rep or {},
                alert_state={}, alert_mutes=[], cpu_alert_percent=0, mem_alert_percent=0,
                disk_warn_percent=0, disk_alert_percent=0, disk_crit_percent=0, temp_alert_c=0,
                conntrack_alert_percent=0, disk_temp_alert_c=0, db_conn_alert_percent=0,
                web_5xx_alert_percent=0, kube_expiry_warn_days=[], external_ip="", local_ip="",
                exposure=exposure)
    base.update(kw)
    return Server(**base)


REP = {
    "ips": ["203.0.113.5", "10.0.0.5", "100.100.100.100"],
    "listen": [
        {"p": "tcp", "ip": "0.0.0.0", "port": 22, "u": "root"},
        {"p": "tcp", "ip": "0.0.0.0", "port": 5432, "u": "postgres"},
        {"p": "tcp6", "ip": "::", "port": 9100, "u": "node_exporter"},
        {"p": "tcp", "ip": "10.0.0.5", "port": 6379, "u": "redis"},  # внутренний адрес
        {"p": "tcp", "ip": "203.0.113.5", "port": 8443, "u": "www-data"},
        {"p": "udp", "ip": "0.0.0.0", "port": 51820, "u": "0"},  # UDP снаружи не проверить
    ],
    "docker": {"containers": [
        {"name": "cache", "image": "redis:7", "ports": [{"ip": "0.0.0.0", "pub": 6380, "priv": 6379, "proto": "tcp"},
                                                         {"ip": "127.0.0.1", "pub": 6381, "priv": 6379}]},
    ]},
    "kube": {"nodeports": [{"ns": "web", "name": "shop", "type": "NodePort", "port": 80, "node_port": 30080,
                            "proto": "TCP"}]},
}


def test_targets_take_what_listens_outside():
    ips, ports = open_ports.targets(_srv(REP, external_ip="198.51.100.7"))
    # внутренние, CGNAT и меш не проверяем; адрес, с которого агент ходит в панель, - да
    assert ips == ["203.0.113.5", "198.51.100.7"]
    assert sorted(ports) == [22, 5432, 6380, 8443, 9100, 30080]
    assert ports[6380] == "контейнер cache (redis:7)"
    assert ports[30080] == "сервис Kubernetes web/shop (NodePort)"
    assert ports[5432] == "процесс пользователя postgres"


def test_nodeport_with_unreadable_protocol_is_still_checked():
    for bad in (5, True, [None], {"a": 1}, None):
        rep = {**REP, "kube": {"nodeports": [{**REP["kube"]["nodeports"][0], "proto": bad}]}}
        assert 30080 in open_ports.targets(_srv(rep, external_ip="198.51.100.7"))[1], bad


def test_targets_name_the_process_from_the_helper():
    """changes-setup 0.2 видит, какой процесс держит порт; пользователь остается для classify"""
    rep = dict(REP, extras={"changes": {"v": 1, "ts": 1, "listen": {"22": "sshd", "5432": "postgres",
                                                                    "9100": "node_exporter"}}})
    _ips, ports = open_ports.targets(_srv(rep))
    assert ports[22] == "процесс sshd, пользователь root"
    assert ports[5432] == "процесс postgres"
    assert ports[9100] == "процесс node_exporter"
    assert ports[8443] == "процесс пользователя www-data"  # helper про порт не знает
    assert open_ports.classify(3306, "процесс mysqld, пользователь mysql") == ("MySQL", True)
    assert open_ports.classify(10249, "процесс kube-proxy, пользователь root") == ("kube-proxy, метрики", False)
    assert open_ports.classify(2221, "процесс sshd, пользователь root") == ("SSH", False)
    assert open_ports.classify(2376, "процесс dockerd, пользователь root") == ("Docker API", True)
    assert open_ports.classify(12375, "процесс dockerd, пользователь root") == ("Docker API", True)
    assert open_ports.classify(2221, "процесс пользователя root") == ("", False)


def test_targets_behind_nat_check_the_internal_address():
    rep = dict(REP, ips=["10.0.0.5"])
    ips, ports = open_ports.targets(_srv(rep, external_ip="198.51.100.7", local_ip="10.0.0.5"))
    # публичного адреса на интерфейсах нет: снаружи виден внутренний за 1:1 NAT облака
    assert ips == ["198.51.100.7"] and 6379 in ports


def test_targets_public_only_confirmed_first_and_capped():
    """Установка по умолчанию (caddy, TRUSTED_PROXIES=private) не подтверждает адрес агента, и
    проверка портов все равно идет по внешнему адресу и адресам из отчета. Отчет и IP сервера
    не направят ее на частную сеть или на сотню чужих адресов: только публичные, без повторов,
    не больше _MAX_IPS, подтвержденные первыми."""
    # по умолчанию: адрес не подтвержден, а проверять есть что
    assert open_ports.targets(_srv(REP, external_ip="198.51.100.7"))[0] == ["203.0.113.5", "198.51.100.7"]
    # dual-stack: подтвержден IPv6, IPv4 из отчета тоже проверяется
    rep = dict(REP, ips=["203.0.113.5", "2001:db8::5"])
    s = _srv(rep, external_ip="2001:db8::5", external_ip_ok=True, confirmed_ip4="203.0.113.5")
    assert open_ports.targets(s)[0] == ["2001:db8::5", "203.0.113.5"]
    # частные, loopback, link-local, мультикаст и служебные - нет; лишние отбрасываются
    junk = ["10.0.0.9", "127.0.0.1", "169.254.1.1", "224.0.0.1", "100.64.0.1", "0.0.0.0", "fe80::1", "::1", "fd00::1"]
    many = [f"198.51.100.{i}" for i in range(10, 30)]
    s = _srv(dict(REP, ips=[*junk, *many, "198.51.100.10"]), external_ip="203.0.113.77", external_ip_ok=True)
    ips = open_ports.targets(s)[0]
    assert ips[0] == "203.0.113.77" and len(ips) == open_ports._MAX_IPS <= 8 and len(set(ips)) == len(ips)
    assert not set(ips) & set(junk)


def test_classify_by_port_container_and_owner():
    assert open_ports.classify(5432, "процесс пользователя postgres") == ("PostgreSQL", True)
    assert open_ports.classify(15432, "контейнер db (bitnami/postgresql:16)") == ("PostgreSQL", True)
    assert open_ports.classify(3000, "контейнер api (postgrest/postgrest:v12)") == ("", False)
    assert open_ports.classify(9187, "контейнер e (prometheuscommunity/postgres-exporter)") == ("", False)
    assert open_ports.classify(443, "контейнер db (postgres:16)") == ("HTTPS", False)
    assert open_ports.classify(2375, "процесс пользователя root") == ("Docker API", True)
    assert open_ports.classify(22, "") == ("SSH", False)
    assert open_ports.classify(12345, "") == ("", False)


def _row(port, state="open", ip="203.0.113.5", risk=False, name=""):
    return {"ip": ip, "port": port, "state": state, "what": "", "name": name, "risk": risk}


def test_new_port_is_new_against_a_month_of_checks():
    first = open_ports.merge({}, [_row(22), _row(443)], ["203.0.113.5"], "Казахстан, Алматы", NOW)
    assert "new" not in first  # первая проверка - точка отсчета
    t1 = NOW + timedelta(hours=6)
    second = open_ports.merge(first, [_row(22), _row(443), _row(8080)], ["203.0.113.5"], "Казахстан, Алматы", t1)
    assert [x["port"] for x in second["new"]] == [8080] and second["new_ts"] == t1.isoformat()
    # прокси упал на одну проверку: все за файрволом; потом снова открыто - это не новые порты
    t2 = t1 + timedelta(hours=6)
    third = open_ports.merge(second, [_row(22, "filtered"), _row(443, "filtered"), _row(8080, "filtered")],
                             ["203.0.113.5"], "Казахстан, Алматы", t2)
    t3 = t2 + timedelta(hours=6)
    fourth = open_ports.merge(third, [_row(22), _row(443), _row(8080)], ["203.0.113.5"], "Казахстан, Алматы", t3)
    assert fourth["new_ts"] == t1.isoformat()  # новость все та же, с прошлого прироста
    # не был открыт больше месяца - снова новый
    t4 = t3 + timedelta(days=31)
    fifth = open_ports.merge(fourth, [_row(22), _row(443)], ["203.0.113.5"], "Казахстан, Алматы", t4)
    sixth = open_ports.merge(fifth, [_row(22), _row(443), _row(8080)], ["203.0.113.5"], "панель",
                             t4 + timedelta(hours=6))
    assert [x["port"] for x in sixth["new"]] == [8080]


def test_exposed_and_new_rows_on_home():
    ex = {"ts": NOW.isoformat(), "via": "Казахстан, Алматы", "own": False, "ips": ["203.0.113.5"],
          "ports": [_row(22, name="SSH"), _row(6379, risk=True, name="Redis"), _row(5432, "filtered", risk=True)],
          "new": [_row(6379, risk=True, name="Redis")], "new_ts": (NOW - timedelta(hours=2)).isoformat(),
          "seen": {}}
    s = _srv({"listen": [{}]}, ex)
    rows = {p["kind"]: p for p in collector.server_problems(s, NOW)}
    assert rows["exposed"]["level"] == 2 and rows["exposed"]["sec"] == "exposure"
    assert rows["exposed"]["text"] == "открыто в интернет: Redis 6379 на 203.0.113.5"
    assert rows["port_new"]["level"] == 2  # открыт всем - красное
    assert rows["port_new"]["text"] == "в интернет открылся новый порт: Redis 6379 на 203.0.113.5"
    lvl, ctx = collector._server_conditions(s, NOW)["exposed"]
    assert lvl == 2 and ctx["detail"] == "открыто в интернет: Redis 6379 на 203.0.113.5"
    # порт отмечен намеренным - ни алерта, ни строк
    s.alert_mutes = ["exposed:6379"]
    kinds = {p["kind"] for p in collector.server_problems(s, NOW)}
    assert not kinds & {"exposed", "port_new"}
    assert collector._server_conditions(s, NOW)["exposed"][0] == 0
    # проверка давно не шла - не судим; новость старше суток с главной уходит
    s.alert_mutes = []
    later = NOW + timedelta(days=3)
    s.last_seen = later
    kinds = {p["kind"] for p in collector.server_problems(s, later)}
    assert not kinds & {"exposed", "port_new"}
    # карточке служебная история не нужна
    assert "seen" not in open_ports.view(s) and open_ports.view(s)["muted"] == []
    assert open_ports.view(s)["own"] is False


def test_check_from_the_panel_itself_does_not_alert():
    """С адреса панели видно то, что открыто для панели: на одной ноде etcd, kubelet и
    node_exporter были открыты только для нее (белый список файрвола)"""
    ex = {"ts": NOW.isoformat(), "via": "панель", "own": True, "ips": ["203.0.113.5"],
          "ports": [_row(2380, risk=True, name="etcd"), _row(10250, risk=True, name="kubelet")],
          "new": [_row(2380, risk=True, name="etcd")], "new_ts": (NOW - timedelta(hours=2)).isoformat(),
          "seen": {}}
    s = _srv({"listen": [{}]}, ex)
    assert not {p["kind"] for p in collector.server_problems(s, NOW)} & {"exposed", "port_new"}
    lvl, ctx = collector._server_conditions(s, NOW)["exposed"]
    assert lvl == 0 and ctx["own"] is True
    assert open_ports.view(s)["own"] is True
    # горевший алерт уходит с объяснением, а не "опасных сервисов больше нет"
    assert collector._recovery_detail("exposed", {}, ctx).startswith("проверка шла с адреса панели")
    assert collector._recovery_detail("exposed", {}, {"own": False}) == (
        "опасных и служебных портов, открытых в интернет, больше нет")
    # проверки до 1.4.135 без флага: с панели - значит via "панель"
    del ex["own"]
    assert open_ports.from_panel(s) is True
    s.exposure = dict(ex, via="Казахстан, Алматы")
    assert open_ports.from_panel(s) is False


def test_labels_follow_the_fresh_report():
    """helper прислал имена процессов после проверки: подписи берутся из свежего отчета сразу"""
    old = {"ip": "203.0.113.5", "port": 2221, "state": "open", "what": "процесс пользователя root", "name": "",
           "risk": False}
    gone = {"ip": "203.0.113.5", "port": 7000, "state": "open", "what": "процесс пользователя app", "name": "",
            "risk": False}
    ex = {"ts": NOW.isoformat(), "via": "Казахстан, Алматы", "own": False, "ips": ["203.0.113.5"],
          "ports": [old, gone], "seen": {}}
    rep = {"ips": ["203.0.113.5"], "listen": [{"p": "tcp", "ip": "0.0.0.0", "port": 2221, "u": "root"},
                                               {"p": "tcp", "ip": "0.0.0.0", "port": 8132, "u": "konnectivity-server"}],
           "extras": {"changes": {"v": 1, "ts": 1, "listen": {"2221": "dockerd", "8132": "konnectivity-se"}}}}
    s = _srv(rep, ex)
    rows = {x["port"]: x for x in open_ports.view(s)["ports"]}
    assert rows[2221]["what"] == "процесс dockerd, пользователь root" and rows[2221]["name"] == "Docker API"
    assert rows[7000]["what"] == "процесс пользователя app"  # порт ушел из отчета - подпись прежняя
    # опасность тоже по свежей подписи: Docker API на 2221 - алерт без новой проверки
    assert [x["port"] for x in open_ports.exposed(s, NOW)] == [2221]
    assert s.exposure["ports"][0]["what"] == "процесс пользователя root"  # сохраненное не трогаем
    _ips, ports = open_ports.targets(s)
    assert ports[8132] == "процесс konnectivity-server"


def test_service_ports_should_be_closed_too():
    """Служебные порты Kubernetes, агентов и экспортеров снаружи не нужны: желтое и предупреждение.
    Проверка здоровья балансировщика (kube-proxy на порту NodePort) - часть сервиса, не служебное"""
    assert open_ports.label(10249, "процесс kube-proxy, пользователь root") == {
        "name": "kube-proxy, метрики", "risk": False, "svc": True}
    assert open_ports.label(8080, "процесс kube-router, пользователь root")["svc"] is True
    assert open_ports.label(6443, "процесс kube-apiserver")["svc"] is True
    assert open_ports.label(9187, "контейнер e (prometheuscommunity/postgres-exporter)") == {
        "name": "экспортер метрик", "risk": False, "svc": True}
    assert open_ports.label(9100, "процесс node_exporter, пользователь nobody") == {
        "name": "node_exporter", "risk": True, "svc": False}
    assert open_ports.label(32530, "процесс kube-proxy, пользователь root") == {
        "name": "проверка здоровья балансировщика (kube-proxy)", "risk": False, "svc": False}
    assert open_ports.label(2221, "процесс sshd, пользователь root") == {"name": "SSH", "risk": False, "svc": False}
    assert open_ports.label(30300, "сервис Kubernetes monitoring/grafana (NodePort)")["svc"] is False

    rep = {"ips": ["203.0.113.5"], "listen": [{"p": "tcp6", "ip": "::", "port": 10249, "u": "root"},
                                               {"p": "tcp6", "ip": "::", "port": 2380, "u": "etcd"}],
           "extras": {"changes": {"v": 1, "ts": 1, "listen": {"10249": "kube-proxy", "2380": "etcd"}}}}
    svc_row = {"ip": "203.0.113.5", "port": 10249, "state": "open", "what": "", "name": "", "risk": False}
    etcd_row = {"ip": "203.0.113.5", "port": 2380, "state": "open", "what": "", "name": "", "risk": False}
    ex = {"ts": NOW.isoformat(), "via": "Казахстан, Алматы", "own": False, "ips": ["203.0.113.5"],
          "ports": [svc_row], "seen": {}}
    s = _srv(rep, ex)
    lvl, ctx = collector._server_conditions(s, NOW)["exposed"]
    assert lvl == 1 and ctx["detail"] == (
        "служебное открыто в интернет: kube-proxy, метрики 10249 (процесс kube-proxy, пользователь root) на 203.0.113.5")
    rows = [p for p in collector.server_problems(s, NOW) if p["kind"] == "exposed"]
    assert [p["level"] for p in rows] == [1]
    # открылся и etcd - уже проблема, в тексте сначала опасное
    s.exposure = dict(ex, ports=[svc_row, etcd_row])
    lvl, ctx = collector._server_conditions(s, NOW)["exposed"]
    assert lvl == 2 and ctx["detail"].startswith("открыто в интернет: etcd 2380 (процесс etcd) на 203.0.113.5; служебное")
    # служебный порт открыт намеренно - остается только etcd
    s.alert_mutes = ["exposed:10249"]
    assert [x["port"] for x in open_ports.exposed(s, NOW)] == [2380]


async def test_scan_without_proxy_marks_own_check(monkeypatch):
    async def fake_probe(ip, port, proxy):
        return "open"

    monkeypatch.setattr(open_ports, "probe", fake_probe)
    srv = _srv(REP)
    out = await open_ports.scan_server(srv, None, "панель", NOW)
    assert out["own"] is True
    out = await open_ports.scan_server(srv, "socks5://127.0.0.1:1080", "Казахстан, Алматы", NOW)
    assert out["own"] is False


def test_text_names_unknown_ports():
    assert open_ports.new_text([_row(8080), _row(6379, risk=True, name="Redis")]) == (
        "Redis 6379 на 203.0.113.5; порт 8080 на 203.0.113.5")


# ---- проверка порта ----

async def _serve(handler):
    srv = await asyncio.start_server(handler, "127.0.0.1", 0)
    return srv, srv.sockets[0].getsockname()[1]


async def test_direct_probe_open_and_closed():
    async def h(r, w):
        w.close()

    srv, port = await _serve(h)
    async with srv:
        assert await open_ports._direct("127.0.0.1", port) == "open"
    assert await open_ports._direct("127.0.0.1", port) == "closed"


async def test_http_connect_answers():
    for code, want in ((200, "open"), (502, "closed"), (504, "filtered"), (407, "unknown")):
        seen: list[bytes] = []

        async def h(r, w, code=code):
            seen.append(await r.readuntil(b"\r\n\r\n"))
            w.write(f"HTTP/1.1 {code} X\r\n\r\n".encode())
            await w.drain()
            w.close()

        srv, port = await _serve(h)
        async with srv:
            got = await open_ports._via_proxy(f"http://u:p%40ss@127.0.0.1:{port}", "203.0.113.5", 6379)
        assert got == want, code
        assert seen[0].startswith(b"CONNECT 203.0.113.5:6379 HTTP/1.1\r\n")
        assert b"Proxy-Authorization: Basic dTpwQHNz\r\n" in seen[0]  # u:p@ss


async def test_socks5_answers():
    for rep_code, want in ((0, "open"), (5, "closed"), (4, "filtered"), (1, "unknown")):
        got_req: list[bytes] = []

        async def h(r, w, rep_code=rep_code):
            await r.readexactly(3)
            w.write(b"\x05\x00")
            await w.drain()
            got_req.append(await r.readexactly(10))
            w.write(bytes([5, rep_code, 0, 1, 0, 0, 0, 0, 0, 0]))
            await w.drain()
            w.close()

        srv, port = await _serve(h)
        async with srv:
            got = await open_ports._via_proxy(f"socks5://127.0.0.1:{port}", "203.0.113.5", 6379)
        assert got == want, rep_code
        assert got_req[0] == b"\x05\x01\x00\x01" + bytes([203, 0, 113, 5]) + (6379).to_bytes(2, "big")


async def test_proxy_only_no_direct_fallback():
    async def h(r, w):
        w.close()

    srv, port = await _serve(h)
    async with srv:
        # прокси не отвечает: не знаем, а не "открыт" - напрямую панель видит то, что открыто
        # только для нее
        dead = await _serve(h)
        dead[0].close()
        await dead[0].wait_closed()
        assert await open_ports.probe("127.0.0.1", port, f"socks5://127.0.0.1:{dead[1]}") == "unknown"
        assert await open_ports.probe("127.0.0.1", port, None) == "open"


async def test_pick_proxy_prefers_socks(tmp_path):
    from app.db import Base, create_engine_and_factory
    from app.models import Location

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'x.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        assert await open_ports.pick_proxy(s) == (None, "панель")
        s.add_all([Location(name="web", url="http://203.0.113.9:3128", enabled=True),
                   Location(name="off", url="socks5://203.0.113.8:1080", enabled=False),
                   Location(name="sock", url="socks5://203.0.113.7:1080", enabled=True)])
        await s.commit()
        assert await open_ports.pick_proxy(s) == ("socks5://203.0.113.7:1080", "sock")
        # локация только для портов (мониторы через нее не ходят) - первой, даже HTTP
        s.add(Location(name="ports", url="http://203.0.113.6:3128", enabled=True, monitors=False))
        await s.commit()
        assert await open_ports.pick_proxy(s) == ("http://203.0.113.6:3128", "ports")
    await engine.dispose()


async def test_ports_only_location_is_not_used_by_monitors(tmp_path, monkeypatch):
    """Сайты, открытые лишь сети панели, через локацию "только порты" не проверяются"""
    from app.config import Settings
    from app.db import Base, create_engine_and_factory
    from app.models import Check, Location

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'm.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with factory() as s:
        s.add_all([Location(name="ports", url="http://203.0.113.6:3128", enabled=True, monitors=False),
                   Check(name="dev", type="http", target="https://dev.example.com", enabled=True,
                         check_locations=True)])
        await s.commit()
    probed: list[str] = []

    async def fake_probe(check, proxy):
        probed.append(proxy)

    monkeypatch.setattr("app.checks.probe_via_proxy", fake_probe)
    assert await collector.run_location_probes(factory, Settings()) == 0
    assert probed == []
    await engine.dispose()


# ---- алерт "новый порт" ----

async def test_port_new_alert_once_per_check(tmp_path, monkeypatch):
    from app.config import Settings
    from app.db import Base, create_engine_and_factory

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'p.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    now = datetime.now(timezone.utc)
    base = open_ports.merge({}, [_row(22, name="SSH")], ["203.0.113.5"], "Казахстан, Алматы", now - timedelta(hours=6))
    async with factory() as s:
        s.add(Server(name="node", token_hash="x", enabled=True, backup_not_required=True, last_seen=now,
                     cpu_alert_percent=0, mem_alert_percent=0, last_report={"uptime_seconds": 100000},
                     exposure=base))
        await s.commit()
    sent: list[str] = []

    async def fake_send(cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", fake_send)
    cfg = Settings(alert_webhook="http://hook")
    await collector.evaluate_servers(factory, cfg, now)
    assert sent == []
    async with factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        srv.exposure = open_ports.merge(srv.exposure, [_row(22, name="SSH"), _row(6379, risk=True, name="Redis")],
                                        ["203.0.113.5"], "Казахстан, Алматы", now)
        await s.commit()
    await collector.evaluate_servers(factory, cfg, now + timedelta(seconds=30))
    news = [m for m in sent if getattr(m, "kind", "") == "port_new"]
    assert len(news) == 1 and "в интернет открылся новый порт: Redis 6379 на 203.0.113.5" in full_text(news[0]), sent
    # в чате: какой порт и что на нем, без адреса проверки
    assert news[0] == "🔴🚪 node\n<b>Открылся новый порт</b>\n6379 Redis", news[0]
    # опасный сервис - еще и состояние (без выдержки: проверка раз в 6 часов)
    exp = [m for m in sent if getattr(m, "kind", "") == "exposed"]
    assert len(exp) == 1 and "открыто в интернет: Redis 6379" in full_text(exp[0]), sent
    assert exp[0] == "🔴🔓 node\n<b>Открыто в интернет</b>\nRedis 6379", exp[0]
    n = len(sent)
    await collector.evaluate_servers(factory, cfg, now + timedelta(seconds=60))
    assert len(sent) == n  # та же проверка - второго сообщения нет
    await engine.dispose()


async def test_ssh_banner_direct_and_through_socks():
    """Баннер SSH читается и напрямую, и через socks5: ответ прокси (с адресом привязки) должен быть
    прочитан целиком, иначе его хвост принимался бы за начало баннера"""
    async def sshd(r, w):
        w.write(b"SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13.19\r\n")
        await w.drain()
        w.close()

    async def socks(r, w):
        await r.readexactly(3)  # ver, 1 method, no auth
        w.write(b"\x05\x00")
        await w.drain()
        await r.readexactly(4 + 4 + 2)  # CONNECT IPv4
        w.write(b"\x05\x00\x00\x01" + bytes([10, 0, 0, 1]) + (4242).to_bytes(2, "big"))
        w.write(b"SSH-2.0-OpenSSH_7.4\r\n")  # дальше в туннеле - сам сервис
        await w.drain()
        w.close()

    srv, port = await _serve(sshd)
    async with srv:
        assert await open_ports.ssh_banner("127.0.0.1", port, None) == "SSH-2.0-OpenSSH_9.6p1 Ubuntu-3ubuntu13.19"
    proxy, pport = await _serve(socks)
    async with proxy:
        assert await open_ports.ssh_banner("203.0.113.5", 2221, f"socks5://127.0.0.1:{pport}") == "SSH-2.0-OpenSSH_7.4"
    # не SSH - не баннер
    async def http(r, w):
        w.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
        await w.drain()
        w.close()
    srv2, port2 = await _serve(http)
    async with srv2:
        assert await open_ports.ssh_banner("127.0.0.1", port2, None) == ""


# ---- порты LoadBalancer и сайты через Cloudflare ----

LB_REP = {
    "ips": ["203.0.113.5"],
    "listen": [{"p": "tcp", "ip": "0.0.0.0", "port": 2221, "u": "root"}],
    "kube": {"nodeports": [
        {"ns": "default", "name": "envoy-main", "type": "LoadBalancer", "port": 80, "node_port": 31196, "proto": "TCP"},
        {"ns": "default", "name": "envoy-main", "type": "LoadBalancer", "port": 443, "node_port": 31996, "proto": "TCP"},
        {"ns": "default", "name": "metrics", "type": "NodePort", "port": 9100, "node_port": 30100, "proto": "TCP"},
    ]},
    "web_services": [{"kind": "Envoy", "source": "kubernetes", "sites": ["a.example.com", "b.example.com"]},
                     {"kind": "nginx", "sites": ["*.example.com", "203.0.113.5", "c.example.org"]}],
}


def test_targets_take_load_balancer_ports():
    """Шлюз в кластере слушает 80 и 443 через DNAT kube-proxy: сокета нет, а снаружи порт есть"""
    _ips, ports = open_ports.targets(_srv(LB_REP))
    assert sorted(ports) == [80, 443, 2221, 30100, 31196, 31996]
    assert ports[443] == "сервис Kubernetes default/envoy-main (LoadBalancer)"
    assert ports[30100] == "сервис Kubernetes default/metrics (NodePort)"
    assert open_ports.label(443, ports[443]) == {"name": "HTTPS", "risk": False, "svc": False}
    # ingress-nginx в сети хоста слушает 443 сам: подпись - процесс
    rep = dict(LB_REP, listen=[*LB_REP["listen"], {"p": "tcp", "ip": "0.0.0.0", "port": 443, "u": "www-data"}])
    assert open_ports.targets(_srv(rep))[1][443] == "процесс пользователя www-data"


def test_new_rules_are_a_baseline_not_new_ports():
    """Старая проверка (до порта LoadBalancer): 443 был открыт и раньше, просто не проверялся"""
    old = {"ts": NOW.isoformat(), "via": "Казахстан, Алматы", "ips": ["203.0.113.5"], "ports": [_row(2221)],
           "seen": {"203.0.113.5|2221": NOW.isoformat()}}
    t1 = NOW + timedelta(hours=1)
    first = open_ports.merge(old, [_row(2221), _row(443)], ["203.0.113.5"], "Казахстан, Алматы", t1)
    assert "new" not in first and first["rules"] == open_ports.RULES and "203.0.113.5|443" in first["seen"]
    second = open_ports.merge(first, [_row(2221), _row(443), _row(8080)], ["203.0.113.5"], "Казахстан, Алматы",
                              t1 + timedelta(hours=6))
    assert [x["port"] for x in second["new"]] == [8080]


def test_site_names_and_cloudflare_addresses():
    assert open_ports.site_names(_srv(LB_REP)) == ["a.example.com", "b.example.com", "c.example.org"]
    assert open_ports.is_cloudflare("188.114.96.1") and open_ports.is_cloudflare("104.18.30.120")
    assert open_ports.is_cloudflare("2606:4700::6810:1e78") and open_ports.is_cloudflare("8.6.112.0")
    assert not open_ports.is_cloudflare("203.0.113.5") and not open_ports.is_cloudflare("nope")


async def test_cloudflare_only_and_bypass(monkeypatch):
    """Сайты идут через Cloudflare: 443 напрямую закрыт - открыт только для Cloudflare, 80 открыт -
    Cloudflare можно обойти. Без таких сайтов отметок нет."""
    dns = {"a.example.com": ["188.114.96.1", "2606:4700::1"], "b.example.com": ["188.114.97.4"],
           "c.example.org": ["203.0.113.5"]}

    async def fake_resolve(name):
        return dns.get(name, [])

    async def fake_probe(ip, port, proxy):
        return "open" if port in (80, 2221) else "filtered"

    monkeypatch.setattr(open_ports, "_resolve", fake_resolve)
    monkeypatch.setattr(open_ports, "probe", fake_probe)
    srv = _srv(LB_REP)
    srv.exposure = await open_ports.scan_server(srv, "socks5://127.0.0.1:1080", "Казахстан, Алматы", NOW)
    assert srv.exposure["cf"] == {"sites": ["a.example.com", "b.example.com"], "n": 2, "checked": 3, "total": 3}
    marks = {x["port"]: x.get("cf") for x in open_ports.view(srv)["ports"]}
    assert marks == {80: "also", 443: "only", 2221: None, 31196: None, 31996: None, 30100: None}
    assert open_ports.exposed(srv, NOW) == []  # закрытый для мира порт - не алерт

    dns.update({"a.example.com": ["203.0.113.5"], "b.example.com": []})
    srv.exposure = await open_ports.scan_server(srv, "socks5://127.0.0.1:1080", "Казахстан, Алматы", NOW)
    assert srv.exposure["cf"]["n"] == 0
    assert all("cf" not in x for x in open_ports.view(srv)["ports"])


# ---- белый список с адресом проверки (changes-setup 0.7) ----

FW = {"src": "iptables", "p4": "DROP", "p6": "DROP", "idrop": "46", "fdrop": "4",
      "in": ["4 198.51.100.20/32 2221", "4 198.51.100.20/32 64100", "46 * 80", "4 192.0.2.0/24 *"],
      "fwd": ["4 198.51.100.20/32 8000", "4 * 9000"]}
VIA = ["198.51.100.20"]


def _fw_rep(fw=None):
    return {"ips": ["203.0.113.5"],
            "listen": [{"p": "tcp", "ip": "0.0.0.0", "port": 2221, "u": "root"},
                       {"p": "tcp", "ip": "0.0.0.0", "port": 80, "u": "www-data"},
                       {"p": "tcp", "ip": "0.0.0.0", "port": 5432, "u": "postgres"}],
            "docker": {"containers": [{"name": "rest", "image": "restic/rest-server", "ports": [
                {"ip": "0.0.0.0", "pub": 64100, "priv": 8000, "proto": "tcp"},
                {"ip": "0.0.0.0", "pub": 9001, "priv": 9000, "proto": "tcp"}]}]},
            "kube": {"nodeports": [{"ns": "web", "name": "shop", "type": "NodePort", "port": 80, "node_port": 30080,
                                    "proto": "TCP"}]},
            "extras": {"changes": {"v": 1, "ts": 1, "listen": {"2221": "sshd"}, "fw": FW if fw is None else fw}}}


def test_only_allowlist_with_the_check_address():
    s = _srv(_fw_rep())

    def ok(port, ip="203.0.113.5", via=VIA, srv=s):
        return open_ports.only_allowlist(srv, ip, port, via)

    assert ok(2221)  # SSH пускают только по белому списку, а в нем адрес проверки
    assert ok(64100)  # контейнер: правило ufw-docker на порт контейнера 8000
    assert not ok(80)  # открыт всем
    assert not ok(9001)  # контейнер, а порт 9000 открыт всем
    assert not ok(5432)  # правила для адреса проверки нет, а порт открыт: правила не все - считаем открытым
    assert not ok(30080)  # порт Kubernetes: правила kube-proxy не разбираем
    assert not ok(2221, via=["198.51.100.99"])  # проверка шла с другого адреса - ей правда открыто
    assert not ok(2221, via=[])  # адреса проверки не знаем (проверка до 1.4.263)
    assert not ok(2221, ip="2001:db8::5")  # IPv6: правило для v4-адреса проверки не про него
    assert ok(5432, via=["192.0.2.7"])  # адрес проверки в разрешенной сети - тоже белый список
    # политика ACCEPT и никакого "отбросить остальное" - открыто всем, что бы ни разрешали отдельно
    acc = _srv(_fw_rep(dict(FW, p4="ACCEPT", idrop="", fdrop="")))
    assert not ok(2221, srv=acc) and not ok(64100, srv=acc)
    # ACCEPT, но в конце INPUT "-j DROP" - отказ по умолчанию
    assert ok(2221, srv=_srv(_fw_rep(dict(FW, p4="ACCEPT", idrop="4"))))
    # сеть шире /8 - не белый список
    assert not ok(2221, srv=_srv(_fw_rep(dict(FW, **{"in": ["4 0.0.0.0/1 *", "4 198.51.100.20/32 2221"]}))))
    # helper старше 0.7 - не знаем, значит открыто
    old = _fw_rep()
    del old["extras"]["changes"]["fw"]
    assert not ok(2221, srv=_srv(old))
    assert open_ports._covers("1000:2000", 1500) and open_ports._covers("8000:", 9000)
    assert open_ports._covers("22,80,443", 80) and not open_ports._covers("80,443", 8080)


def test_allowlisted_port_is_not_new_nor_exposed():
    """Сервер бэкапов: адрес проверки (он же адрес мониторов) стоял в белом списке ufw, и про SSH
    на 2221 пришло "в интернет открылся новый порт", хотя снаружи до него не достучаться"""
    s = _srv(_fw_rep())
    first = open_ports.merge({}, [_row(80)], ["203.0.113.5"], "Казахстан, Алматы", NOW - timedelta(hours=6),
                             via_ips=VIA)
    rows = open_ports.mark_allow(s, [_row(80), _row(2221), _row(5432, risk=True)], VIA)
    ex = open_ports.merge(first, rows, ["203.0.113.5"], "Казахстан, Алматы", NOW, via_ips=VIA)
    assert [x["port"] for x in ex["new"]] == [5432] and "203.0.113.5|2221" not in ex["seen"]
    s.exposure = ex
    probs = {p["kind"]: p for p in collector.server_problems(s, NOW)}
    assert probs["port_new"]["level"] == 2
    assert probs["port_new"]["text"] == "в интернет открылся новый порт: PostgreSQL 5432 (процесс пользователя postgres) на 203.0.113.5"
    v = open_ports.view(s)
    assert [x["port"] for x in v["ports"] if x.get("allow")] == [2221] and v["via_ips"] == VIA
    # опасный порт только белому списку - не "открыто в интернет"
    s.last_report["extras"]["changes"]["fw"] = dict(FW, **{"in": FW["in"] + ["4 198.51.100.20/32 5432"]})
    assert open_ports.exposed(s, NOW) == [] and open_ports.new_ports(s, NOW) == []
    # потом SSH открыли всем: на следующей проверке он новый порт
    s.last_report["extras"]["changes"]["fw"] = dict(FW, **{"in": FW["in"] + ["4 * 2221"]})
    rows = open_ports.mark_allow(s, [_row(80), _row(2221), _row(5432, risk=True)], VIA)
    ex2 = open_ports.merge(ex, rows, ["203.0.113.5"], "Казахстан, Алматы", NOW + timedelta(hours=6), via_ips=VIA)
    assert [x["port"] for x in ex2["new"]] == [2221]


def test_old_news_about_an_allowlisted_port_goes_away():
    """Новость, записанная до 1.4.263, держится до следующего прироста: после перепроверки с
    адресами проверки она про порт, открытый только белому списку, и не показывается"""
    ex = {"ts": NOW.isoformat(), "via": "Казахстан, Алматы", "own": False, "ips": ["203.0.113.5"],
          "ports": [_row(2221, name="SSH")], "new": [_row(2221, name="SSH")],
          "new_ts": (NOW - timedelta(hours=2)).isoformat(), "seen": {}, "rules": open_ports.RULES}
    s = _srv(_fw_rep(), ex)
    assert [x["port"] for x in open_ports.new_ports(s, NOW)] == [2221]  # адреса проверки еще неизвестны
    s.exposure = dict(ex, via_ips=VIA)
    assert open_ports.new_ports(s, NOW) == [] and "port_new" not in {p["kind"] for p in collector.server_problems(s, NOW)}
    assert open_ports.view(s)["new"] == []


async def test_scan_remembers_the_check_address(monkeypatch):
    """Проверка через прокси запоминает его адреса; хост прокси по имени резолвится"""
    async def fake_probe(ip, port, proxy):
        return "open"

    async def fake_resolve(name):
        return ["198.51.100.20"] if name == "proxy.example.com" else []

    async def no_banner(ip, port, proxy):
        return ""

    monkeypatch.setattr(open_ports, "probe", fake_probe)
    monkeypatch.setattr(open_ports, "_resolve", fake_resolve)
    monkeypatch.setattr(open_ports, "ssh_banner", no_banner)
    s = _srv(_fw_rep())
    ex = await open_ports.scan_server(s, "http://u:p@proxy.example.com:3128", "Казахстан, Алматы", NOW)
    assert ex["via_ips"] == VIA
    assert {x["port"] for x in ex["ports"] if x.get("allow")} == {2221, 64100}
    assert await open_ports.proxy_ips("socks5://198.51.100.30:1080") == ["198.51.100.30"]
    assert await open_ports.proxy_ips(None) == []


# ---- нода за общим NAT ----

def test_nat_gateway_only_when_interfaces_have_no_public_address():
    lan = {"ips": ["10.20.0.12"], "listen": REP["listen"]}
    assert open_ports.nat_gateway(_srv(lan, external_ip="198.51.100.7")) == "198.51.100.7"
    assert open_ports.nat_gateway(_srv(REP, external_ip="198.51.100.7")) == ""  # свой публичный адрес
    assert open_ports.nat_gateway(_srv({"listen": REP["listen"]}, external_ip="198.51.100.7")) == ""  # без ips
    assert open_ports.nat_gateway(_srv(lan, external_ip="10.1.1.1")) == ""


async def test_shared_nat_counts_other_servers_behind_the_gateway(tmp_path, monkeypatch):
    """четыре ноды за одним адресом (шлюз пробрасывает каждой свои порты): у каждой отметка
    nat с адресом шлюза; одиночная нода за NAT 1:1 облака проверяется как раньше - без отметки"""
    from app.db import Base, create_engine_and_factory

    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'n.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    lan = lambda ip: {"ips": [ip], "listen": [{"p": "tcp", "ip": "0.0.0.0", "port": 22, "u": "root"}]}  # noqa: E731
    async with factory() as s:
        for i, ip in enumerate(("10.20.0.10", "10.20.0.11", "10.20.0.12")):
            s.add(Server(name=f"gpu{i}", token_hash=f"t{i}", enabled=True, last_report=lan(ip),
                         external_ip="198.51.100.7", local_ip=ip))
        s.add(Server(name="cloud", token_hash="c", enabled=True, last_report=lan("10.0.0.5"),
                     external_ip="203.0.113.9", local_ip="10.0.0.5"))
        await s.commit()
        rows = {r.name: r for r in (await s.execute(select(Server))).scalars()}
        assert await open_ports.shared_nat(s, rows["gpu2"]) == {"gateway": "198.51.100.7", "n": 2}
        assert await open_ports.shared_nat(s, rows["cloud"]) is None

        async def closed(ip, port, proxy):
            return "filtered"

        monkeypatch.setattr(open_ports, "probe", closed)
        ex = await open_ports.scan_server(rows["gpu2"], "socks5://127.0.0.1:1080", "Казахстан, Алматы", NOW,
                                          await open_ports.shared_nat(s, rows["gpu2"]))
        assert ex["nat"] == {"gateway": "198.51.100.7", "n": 2} and ex["ports"][0]["state"] == "filtered"
        rows["gpu2"].exposure = ex
        assert open_ports.view(rows["gpu2"])["nat"] == {"gateway": "198.51.100.7", "n": 2}
        ex = await open_ports.scan_server(rows["cloud"], "socks5://127.0.0.1:1080", "Казахстан, Алматы", NOW,
                                          await open_ports.shared_nat(s, rows["cloud"]))
        assert "nat" in ex and ex["nat"] is None  # ключ есть всегда: по его отсутствию перепроверка
    await engine.dispose()


# ---- временный порт cert-manager (проверка домена HTTP-01) ----

IP = "203.0.113.5"
ACME = {"ns": "shop", "name": "cm-acme-http-solver-abcde", "type": "NodePort", "port": 8089, "node_port": 31234,
        "proto": "TCP"}
SHOP = {"ns": "web", "name": "shop", "type": "NodePort", "port": 80, "node_port": 30080, "proto": "TCP"}


class Node:
    """Нода Kubernetes на планировщике: отчет агента каждые пять минут, проверка снаружи - по просьбе."""

    def __init__(self, tmp_path, monkeypatch):
        self.path, self.sent = tmp_path / "acme.db", []
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.svc, self.kube, self.rep = [], {}, {}

        async def fake_send(cfg, text, parse_mode=None):
            self.sent.append(text)
            return []

        async def probe(ip, port, proxy):
            return "open"

        async def no_banner(ip, port, proxy):
            return ""

        monkeypatch.setattr("app.alerts.send_alert", fake_send)
        monkeypatch.setattr(open_ports, "probe", probe)
        monkeypatch.setattr(open_ports, "ssh_banner", no_banner)

    async def start(self):
        from app.config import Settings
        from app.db import Base, create_engine_and_factory

        self.cfg = Settings(alert_webhook="http://hook")
        self.engine, self.factory = create_engine_and_factory(f"sqlite+aiosqlite:///{self.path.as_posix()}")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with self.factory() as s:
            s.add(Server(name="node", token_hash="x", enabled=True, backup_not_required=True, last_seen=self.now,
                         cpu_alert_percent=0, mem_alert_percent=0, last_report=self.report()))
            await s.commit()
        await self.scan()
        await self.tick()
        assert self.sent == []

    def report(self):
        return {"uptime_seconds": 100000, "clock_unix": int(self.now.timestamp()), "ips": [IP],
                "listen": [{"p": "tcp", "ip": "0.0.0.0", "port": 22, "u": "root"}],
                "kube": {"present": True, "access": True, "nodeports": self.svc, "nodeports_complete": True,
                         **self.kube}, **self.rep}

    async def server(self):
        async with self.factory() as s:
            return (await s.execute(select(Server))).scalars().one()

    async def scan(self):
        async with self.factory() as s:
            srv = (await s.execute(select(Server))).scalars().one()
            srv.last_report = self.report()
            srv.exposure = await open_ports.scan_server(srv, "socks5://127.0.0.1:1080", "Казахстан, Алматы",
                                                        self.now)
            await s.commit()

    async def tick(self, minutes=0):
        """Прошло столько минут; что пришло про новые порты - полным текстом."""
        n = len(self.sent)
        for step in range(max(minutes // 5, 1)):
            self.now += timedelta(minutes=5 if minutes else 0, seconds=0 if minutes else 10)
            async with self.factory() as s:
                srv = (await s.execute(select(Server))).scalars().one()
                srv.last_seen, srv.last_report = self.now, self.report()
                await s.commit()
            await collector.evaluate_servers(self.factory, self.cfg, self.now)
        return [full_text(m) for m in self.sent[n:] if getattr(m, "kind", "") == "port_new"]

    async def home(self):
        return [p["text"] for p in collector.server_problems(await self.server(), self.now) if p["kind"] == "port_new"]


@pytest.fixture
async def node(tmp_path, monkeypatch):
    n = Node(tmp_path, monkeypatch)
    await n.start()
    yield n
    await n.engine.dispose()


async def test_certificate_check_port_alerts_only_after_an_hour(node):
    node.svc = [ACME]
    await node.scan()
    assert await node.tick() == [] and await node.home() == []
    assert await node.tick(55) == []
    assert (await node.server()).alert_state[open_ports.ACME_STATE]["31234"]["t"]  # отсчет в базе, не в памяти
    text = "\n".join(await node.tick(10))
    assert "в интернет открылся новый порт: порт 31234 (сервис Kubernetes shop/cm-acme-http-solver-abcde (NodePort)) на " \
           f"{IP}. Так cert-manager проверяет домен, обычно это минуты, а тут больше часа: выпуск сертификата, " \
           "похоже, застрял" in text
    short = [m for m in node.sent if m.kind == "port_new"]
    assert len(short) == 1 and "выпуск сертификата cert-manager, похоже, застрял" in short[0], short
    assert len(await node.home()) == 1 and "застрял" in (await node.home())[0]
    # один раз, и следующая проверка через шесть часов его не повторяет
    assert await node.tick(300) == []
    await node.scan()
    assert await node.tick(120) == [] and len(await node.home()) == 1
    # закрылся: без отбоя, с главной ушел
    node.svc = []
    n = len(node.sent)
    await node.tick(30)
    assert node.sent[n:] == [] and await node.home() == []


async def test_certificate_check_port_closed_in_time_is_silent(node):
    node.svc = [ACME]
    await node.scan()
    assert await node.tick(30) == []
    node.svc = []
    assert await node.tick(180) == [] and await node.home() == []
    await node.scan()
    assert await node.tick(60) == []
    assert not (await node.server()).alert_state[open_ports.ACME_STATE]
    assert not [m for m in node.sent if m.kind == "port_new"]
    # следующий выпуск на том же порту ждет свой час, а не остаток прежнего
    node.svc = [{**ACME, "name": "cm-acme-http-solver-fghij"}]
    await node.scan()
    assert await node.tick(50) == []
    assert len(await node.tick(20)) == 1


async def test_other_new_ports_do_not_wait_for_the_certificate_check(node):
    node.svc = [ACME, SHOP]
    await node.scan()
    got = await node.tick()
    assert len(got) == 1 and "30080" in got[0] and "31234" not in got[0], got
    assert await node.tick(50) == []
    got = await node.tick(20)
    assert len(got) == 1 and "31234" in got[0] and "30080" not in got[0], got


@pytest.mark.parametrize("gap", ("kube", "partial", "kept", "lost"))
async def test_missing_list_of_services_is_not_a_closed_port(node, gap):
    node.svc = [ACME]
    await node.scan()
    assert await node.tick(30) == []
    if gap == "kube":
        node.rep = {"kube": {"present": True, "access": False}}
    elif gap == "partial":
        node.svc, node.kube = [], {"nodeports_complete": False}
    elif gap == "kept":
        node.kube = {"nodeports_complete": False}
        node.rep = {"kube_kept_since": {"nodeports": node.now.timestamp()}}
    else:
        node.svc, node.rep = [], {report_data.INGEST_KEY: ["kube.nodeports"]}
    assert await node.tick(60) == []  # не видно - не судим: ни алерта, ни сброса
    node.svc, node.kube, node.rep = [ACME], {}, {}
    assert len(await node.tick(5)) == 1  # отсчет шел с первой встречи


async def test_port_of_a_finished_check_is_new_for_another_service(node):
    node.svc = [ACME]
    await node.scan()
    await node.tick(30)
    node.svc = [{**SHOP, "node_port": ACME["node_port"]}]
    await node.scan()
    got = await node.tick()
    assert len(got) == 1 and "сервис Kubernetes web/shop" in got[0] and "cert-manager" not in got[0], got


@pytest.mark.parametrize("rep", (
    {"listen": [{"p": "tcp", "ip": "0.0.0.0", "port": 31234, "u": "app", "proc": "cm-acme-http-solver-abcde"}]},
    {"listen": [{"p": "tcp", "ip": "0.0.0.0", "port": 31234,
                 "u": "сервис Kubernetes shop/cm-acme-http-solver-abcde (NodePort)"}]},
    {"docker": {"containers": [{"name": "cm-acme-http-solver-abcde", "image": "app:1",
                                "ports": [{"ip": "0.0.0.0", "pub": 31234, "priv": 80, "proto": "tcp"}]}]}},
    {"kube": {"present": True, "access": True, "nodeports": [{**ACME, "type": "LoadBalancer"}]}},
    {"kube": {"present": True, "access": True, "nodeports": [{**ACME, "name": "my-cm-acme-http-solver-x"}]}},
))
async def test_only_a_service_of_the_cluster_gets_the_delay(node, rep):
    node.rep = rep
    await node.scan()
    got = await node.tick()
    assert len(got) == 1 and "31234" in got[0], got


async def test_muted_certificate_check_port_stays_silent(node):
    async with node.factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        srv.alert_mutes = ["port_new"]
        await s.commit()
    node.svc = [ACME]
    await node.scan()
    assert await node.tick(120) == []


async def test_undelivered_alert_about_a_stuck_check_is_repeated(node, monkeypatch):
    node.svc = [ACME]
    await node.scan()
    await node.tick(55)
    ok = collector.alerts.send_alert

    async def broken(cfg, text, parse_mode=None):
        return ["HTTP 502"]

    monkeypatch.setattr("app.alerts.send_alert", broken)
    await node.tick(10)
    monkeypatch.setattr("app.alerts.send_alert", ok)
    await node.tick(30)
    assert len([m for m in node.sent if m.kind == "port_new"]) == 1


def test_first_check_with_a_certificate_port_is_the_baseline():
    row = {**_row(31234), "acme": True}
    first = open_ports.merge({}, [_row(22), row], [IP], "Казахстан, Алматы", NOW)
    assert "new" not in first and not first["ports"][1]["acme"]
    again = open_ports.merge(first, [_row(22), {**row, "acme": True}], [IP], "Казахстан, Алматы",
                             NOW + timedelta(hours=6))
    assert "new" not in again and not again["ports"][1]["acme"]


async def _put(node, **fields):
    async with node.factory() as s:
        srv = (await s.execute(select(Server))).scalars().one()
        for k, v in fields.items():
            setattr(srv, k, v)
        await s.commit()


async def _snooze_over(node, which, days=0):
    """Сутки снуза (вида или сервера) прошли, и еще days дней с проверкой каждые шесть часов."""
    until = node.now + timedelta(hours=24)
    await _put(node, **({"alert_snoozes": {"port_new": until.isoformat()}} if which == "kind" else {"snooze_until": until}))
    await node.tick(5)
    for _ in range(3):
        node.now += timedelta(hours=6)
        await node.scan()
        await node.tick(10)
    node.now = until - timedelta(minutes=15)
    await node.tick(30)
    for _ in range(4 * days):
        node.now += timedelta(hours=6)
        await node.scan()
        await node.tick(15)


@pytest.mark.parametrize("which", ("kind", "server"))
async def test_stuck_certificate_port_does_not_hide_other_ports_under_a_snooze(node, which):
    """Порт cert-manager висит дольше снуза: сам он снуз сервера не держит, а новый порт приходит при любом."""
    node.svc = [ACME]
    await node.scan()
    assert len(await node.tick(90)) == 1
    await _snooze_over(node, which, days=4)
    srv = await node.server()
    assert mute_watch.SERVER not in (srv.alert_state.get(mute_watch.OVER) or {}), srv.alert_state
    node.svc = [ACME, SHOP]
    await node.scan()
    got = await node.tick(60)
    assert len(got) == 1 and "30080" in got[0] and "31234" not in got[0], got


async def _hold_ports(node, which) -> str:
    """Порт 30080 открылся под снузом (вида или сервера), сутки кончились, снуз держится сам. Ключ удержания."""
    until = node.now + timedelta(hours=24)
    await _put(node, **({"alert_snoozes": {"port_new": until.isoformat()}} if which == "kind" else {"snooze_until": until}))
    await node.tick(5)
    node.now, node.svc = until - timedelta(minutes=40), [SHOP]
    await node.scan()
    key = "port_new" if which == "kind" else mute_watch.SERVER
    assert await node.tick(60) == [] and key in (await node.server()).alert_state[mute_watch.OVER]
    return key


@pytest.mark.parametrize("which", ("kind", "server"))
async def test_new_port_ends_a_held_snooze(node, which):
    """Снуз удержан из-за одного нового порта: другой его снимает."""
    key = await _hold_ports(node, which)
    node.svc = [SHOP, {**SHOP, "name": "api", "node_port": 30081}]
    await node.scan()
    got = await node.tick(15)
    assert len(got) == 1 and "30081" in got[0] and "30080" not in got[0], got
    assert key not in ((await node.server()).alert_state.get(mute_watch.OVER) or {})


async def test_certificate_port_stuck_under_a_held_snooze_ends_it(node):
    """Проверка домена началась под удержанием и застряла: через час о ней говорим, раньше - нет."""
    await _hold_ports(node, "kind")
    node.svc = [SHOP, ACME]
    await node.scan()
    assert await node.tick(55) == [] and "port_new" in (await node.server()).alert_state[mute_watch.OVER]
    got = await node.tick(15)
    assert len(got) == 1 and "31234" in got[0] and "застрял" in got[0], got


async def test_new_port_in_a_quiet_mode_keeps_the_held_snooze(node):
    """Режим "только аварии" под удержанием: порт учтен молча и после смены режима старым не приходит."""
    await _hold_ports(node, "kind")
    await _put(node, alert_mode="critical")
    node.svc = [SHOP, {**SHOP, "name": "api", "node_port": 30081}]
    await node.scan()
    assert await node.tick(30) == []
    await _put(node, alert_mode="prod")
    assert await node.tick(60) == [] and "port_new" in (await node.server()).alert_state[mute_watch.OVER]
