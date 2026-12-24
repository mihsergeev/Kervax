"""Автобан сканеров (helper autoban-setup 0.2): блок отчета, где бан не работает, беды для алерта,
история банов, команды режима и разбана, белый список панели и сводка банов."""
import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app import alerts, autoban, collector, setup_scripts, srv_short
from app.db import Base, create_engine_and_factory
from app.models import AutobanBan, BackupCommand, Location, Server

SRC = (Path(__file__).resolve().parents[2] / "agent" / "autoban-setup.sh").read_text(encoding="utf-8")
NOW = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)
T = int(NOW.timestamp())
_NOT_KEYBOARD = re.compile("[\u2014\u2013\u00ab\u00bb\u2026\u00b7\u2265\u2264\u21b3\u2192\u0451\u0401\u00a0]")

BAN = {"ip": "203.0.113.10", "since": T - 600, "until": T - 600 + 86400, "n": 1, "hits": 41,
       "paths": ["/.env", "/.git/config", "/actuator/env"], "more": 12, "where": "api.example.com", "w": 0, "seen": 0}


@pytest.fixture(autouse=True)
def _fresh():
    autoban._last_ts.clear()


def _block(**kw) -> dict:
    b = {"v": 1, "ts": T, "mode": "on", "auto": "", "nft": True, "can": True, "err": "", "err_since": 0, "logs": 3,
         "cls": {"pub": 900, "cf": 0, "priv": 20}, "active": 1, "hour": 1, "day": 1, "drops": 7, "allow_sha": "",
         "bans": [BAN], "own": [], "proxy": [], "self": []}
    b.update(kw)
    return b


def _srv(block: dict | None, exposure=None, mutes=None, web=None, agent="2.55") -> Server:
    rep = {"extras": {"autoban": block} if block else {}, "web_services": web or [{"kind": "ingress-nginx"}]}
    return Server(id=1, name="k8s-a", token_hash="x", enabled=True, backup_not_required=True, last_seen=NOW,
                  offline_after_seconds=120, alert_sustain_seconds=900, last_report=rep, alert_state={},
                  alert_mutes=mutes or [], cpu_alert_percent=0, mem_alert_percent=0, disk_warn_percent=0,
                  disk_alert_percent=0, disk_crit_percent=0, temp_alert_c=0, conntrack_alert_percent=0,
                  disk_temp_alert_c=0, db_conn_alert_percent=0, web_5xx_alert_percent=0, kube_expiry_warn_days=[],
                  external_ip="", local_ip="", exposure=exposure or {}, agent_version=agent)


# --- helper ---

def test_helper_header():
    assert "KERVAX_SETUP_VERSION=0.4  # MAJOR.MINOR" in SRC and "\r" not in SRC
    when = re.search(r'^KERVAX_SETUP_WHEN="([^"]*)"', SRC, re.M).group(1)
    assert not set(when) & set("{}';")
    assert 'chmod 0644 "$STATE_DIR/versions/autoban-setup.ver"' in SRC
    # бан только веб-портов и раньше DNAT docker и kube-proxy
    assert "type filter hook prerouting priority -300" in SRC
    assert "tcp dport { 80, 443 } counter drop" in SRC and "udp dport 443 counter drop" in SRC
    # свежая нода стартует в наблюдении, повторная установка режим не трогает
    assert "[ -f /etc/kervax/autoban.conf ] || printf 'mode=watch\\n'" in SRC
    # ловушки без security.txt и graphql
    parse = SRC[SRC.index("PARSE='"):SRC.index("# Hits within the window")]
    assert "\\/\\.well-known\\/" in parse and "graphql" not in parse
    assert 'c == "priv" && xff && match(l, /"[0-9A-Fa-f.:, ]+"$/)' in parse and "if (pv = proxy(ip)) {" in parse
    assert 'xff=${rest%%"$TAB"*}; [ "$xff" = 1 ] || xff=0' in SRC
    assert "printf '\\001L\\t%s\\t%s\\t%s\\n'" in SRC


def test_private_source_uses_last_ip_only_for_explicit_xff_format(tmp_path):
    awk = shutil.which("awk")
    if not awk:
        pytest.skip("нет awk")
    parse = re.search(r"\nPARSE='\n(.*?\n})'\n", SRC, re.S).group(1)
    program = r'''
function load_allow(f) {}
function allowed(ip) { return (ip == "127.0.0.1") ? "local" : "" }
function proxy(ip) { return ip == "127.0.0.1" }
function addr(ip) { return ip }
''' + parse
    bans = tmp_path / "bans.tsv"
    bans.write_text("", encoding="utf-8")
    line = '127.0.0.1 - - [31/Oct/2026:10:00:00 +0300] "GET /.env HTTP/1.1" 404 0 "-" "203.0.113.77"\n'

    def run(trusted: int) -> str:
        data = f"\x01L\t/access.log\tsite\t{trusted}\n" + line
        out = subprocess.run([awk, "-v", "allowf=x", "-v", f"bansf={bans.as_posix()}", "-v", "now=1",
                              "-v", "grace=0", program], input=data, capture_output=True, text=True, timeout=15)
        assert out.returncode == 0, out.stderr
        return out.stdout

    assert "\t203.0.113.77\t" not in run(0)
    assert "T\t203.0.113.77\t/.env\tsite\t" in run(1)
    # сроки: сутки, неделя, месяц; порог 3 разных ловушки за 10 минут
    assert "return n <= 1 ? 86400 : n == 2 ? 604800 : 2592000" in SRC
    assert "WINDOW=600" in SRC and "TRAPS=3" in SRC
    # Cloudflare и свои сети вшиты
    assert "172.64.0.0/13" in SRC and "100.64.0.0/10" in SRC and "2606:4700::/32" in SRC


# ip -o addr show of the node: loopback, a public address, the docker bridge, a docker network and
# br0, a bridge over the LAN (VMs), which is no container network
IP_ADDRS = ("1: lo    inet 127.0.0.1/8 scope host lo\n"
            "2: eth0    inet 203.0.113.20/24 brd 203.0.113.255 scope global eth0\n"
            "3: docker0    inet 172.17.0.1/16 brd 172.17.255.255 scope global docker0\n"
            "3: docker0    inet6 fe80::42:1/64 scope link \n"
            "4: br-0123456789ab    inet 172.18.0.1/16 brd 172.18.255.255 scope global br-0123456789ab\n"
            "5: br0    inet 10.0.0.2/8 brd 10.255.255.255 scope global br0\n")


def _helper_run(tmp_path, proxies: str = "", realip: str = "", src: str = "172.17.0.1") -> dict:
    """The helper itself, in watch mode, on a log of nginx behind something on src (172.17.0.1, the
    docker bridge of the node: docker-proxy) with X-Forwarded-For: 198.51.100.7. Returns the report."""
    bash, flock = shutil.which("bash"), shutil.which("flock")
    if not bash or not flock or not shutil.which("dd") or not shutil.which("timeout"):
        pytest.skip("нет bash, flock или coreutils")
    tmp_path.mkdir(parents=True, exist_ok=True)
    helper = tmp_path / "kervax-autoban"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "ip").write_text(f"#!/bin/sh\n[ \"$*\" = \"-o addr show\" ] && printf '%s' '{IP_ADDRS}'\n"
                                f"[ \"$1 $2 $3\" = \"-o addr show\" ] && [ \"$4\" = dev ] && printf '%s' '{IP_ADDRS}' | grep \" $5 \"\n"
                                "exit 0\n", encoding="utf-8", newline="\n")
    (bin_dir / "ip").chmod(0o755)
    # /sys/class/net: which interfaces are bridges
    net = tmp_path / "net"
    for name in ("lo", "eth0", "docker0", "br-0123456789ab", "br0"):
        (net / name).mkdir(parents=True)
        if name.startswith(("docker", "br")):
            (net / name / "bridge").mkdir()
    # The helper puts the system directories first in PATH: on a host with iproute2 (a CI runner) the
    # real ip and the host's own docker0 would answer instead of the stub above
    text = re.search(r"<<'HELPER_EOF'\n(.*?\n)HELPER_EOF\n", SRC, re.S).group(1)
    sys_path = "export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}\n"
    assert text.count(sys_path) == 1
    helper.write_text(text.replace(sys_path, f"export PATH={bin_dir.as_posix()}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${{PATH:-}}\n"),
                      encoding="utf-8", newline="\n")
    log, d = tmp_path / "access.log", tmp_path / "state"
    log.write_text("", encoding="utf-8")
    (tmp_path / "web-logs.tsv").write_text(f"{log.as_posix()}\tsite.example\t\t\t\t1\n", encoding="utf-8")
    (tmp_path / "autoban.conf").write_text("mode=watch\n", encoding="utf-8")
    if proxies:
        (tmp_path / "autoban-proxies").write_text(proxies, encoding="utf-8")
    if realip:
        (tmp_path / "web-realip.json").write_text(realip, encoding="utf-8")
    env = {**os.environ, "PATH": f"{bin_dir.as_posix()}{os.pathsep}{os.environ['PATH']}", "KERVAX_AUTOBAN_DIR": d.as_posix(), "KERVAX_AUTOBAN_OUT": (tmp_path / "autoban.json").as_posix(),
           "KERVAX_AUTOBAN_MAP": (tmp_path / "web-logs.tsv").as_posix(),
           "KERVAX_AUTOBAN_CONF": (tmp_path / "autoban.conf").as_posix(),
           "KERVAX_AUTOBAN_ALLOW": (tmp_path / "autoban-allow").as_posix(),
           "KERVAX_AUTOBAN_PROXIES": (tmp_path / "autoban-proxies").as_posix(), "KERVAX_AUTOBAN_SYSNET": net.as_posix(),
           "KERVAX_AUTOBAN_REALIP": (tmp_path / "web-realip.json").as_posix(),
           "KERVAX_AUTOBAN_REQ": (tmp_path / "req").as_posix(), "KERVAX_AUTOBAN_RES": (tmp_path / "res").as_posix(),
           "KERVAX_AUTOBAN_LOCK": (tmp_path / "lock").as_posix(), "KERVAX_AUTOBAN_NFT": "kervax-no-nft"}

    def run():
        r = subprocess.run([bash, helper.as_posix(), "run"], env=env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr

    run()   # the first run starts at the end of the logs
    with log.open("a", encoding="utf-8") as f:
        for i, path in enumerate(("/.env", "/.git/config", "/actuator/env")):
            f.write(f'{src} - - [20/Dec/2026:10:00:0{i} +0000] "GET {path} HTTP/1.1" 404 0 "-" "scan" "198.51.100.7"\n')
    run()
    return json.loads((tmp_path / "autoban.json").read_text(encoding="utf-8"))


def test_xff_is_believed_only_from_trusted_proxies(tmp_path):
    """0.3: any private source had its last X-Forwarded-For field believed. Behind an L4 forwarder
    on the node (docker-proxy, DNAT) the request comes from an address of the node with the header
    the client wrote, and a scanner got any address it named banned (the admin's, the panel's). From
    the node's own addresses, and from private addresses elsewhere (a cloud balancer in TCP mode,
    sslh on another host), it is believed now only from set_real_ip_from of nginx and
    /etc/kervax/autoban-proxies; from a proxy in a container of this node as before."""
    def bans(rep):
        return [b["ip"] for b in rep["bans"]]

    rep = _helper_run(tmp_path / "none")
    assert bans(rep) == [] and rep["cls"]["priv"] == 3
    assert rep["cls"]["xff"] == 3 and rep["cls"]["xff_from"] == "172.17.0.1"
    # Traefik or Caddy in a container in front of nginx in a container: its own address, the real
    # client is the last hop it added
    rep = _helper_run(tmp_path / "container", src="172.18.0.5")
    assert bans(rep) == ["198.51.100.7"] and rep["cls"]["xff"] == 0 and rep["cls"]["xff_from"] == ""
    assert rep["cls"]["xff_box"] == 3 and rep["cls"]["xff_box_from"] == "172.18.0.5"
    allow = (tmp_path / "container" / "state" / "allow.cur").read_text(encoding="utf-8")
    assert "172.17.0.1/16\t\x01box" in allow and "172.18.0.1/16\t\x01box" in allow
    assert "10.0.0.2/8\t\x01box" not in allow and "fe80" not in allow.split("\x01self")[-1]
    # a container passing TCP through (a TCP router of Traefik, sslh) is named in the list
    rep = _helper_run(tmp_path / "passthrough", src="172.18.0.5", proxies="!172.18.0.5\n")
    assert bans(rep) == [] and rep["cls"]["xff"] == 3 and rep["cls"]["xff_box"] == 0
    # a private address that is no container here: a cloud balancer in TCP mode, a host of the LAN
    # behind br0, a container of another host - the header is the client's
    for name, src in (("lb", "10.0.0.5"), ("other", "172.19.0.5")):
        rep = _helper_run(tmp_path / name, src=src)
        assert bans(rep) == [] and rep["cls"]["xff"] == 3 and rep["cls"]["xff_from"] == src, name
    rep = _helper_run(tmp_path / "lb-trusted", src="10.0.0.5", proxies="10.0.0.5\n")
    assert bans(rep) == ["198.51.100.7"] and rep["cls"]["xff_box"] == 0
    # loopback is the node too: sslh or haproxy in tcp mode pass the client's header as is
    assert bans(_helper_run(tmp_path / "lo", src="127.0.0.1")) == []
    assert bans(_helper_run(tmp_path / "lo-trusted", src="127.0.0.1", proxies="127.0.0.1\n")) == ["198.51.100.7"]
    assert bans(_helper_run(tmp_path / "node", proxies="# docker bridge\n172.17.0.0/16\n")) == ["198.51.100.7"]
    nginx = '{"v":1,"ts":1,"items":[{"server":"nginx","where":"host","hdr":["X-Forwarded-For"],"from":["10.0.0.0/8","172.17.0.1"],"ports":[80],"acl":0,"names":[]}]}'
    assert bans(_helper_run(tmp_path / "realip", realip=nginx)) == ["198.51.100.7"]
    # what Caddy or Traefik trusts is not nginx's business; a proxy of the list never becomes allowed
    other = nginx.replace('"server":"nginx"', '"server":"caddy"')
    assert bans(_helper_run(tmp_path / "caddy", realip=other)) == []
    allow = (tmp_path / "node" / "state" / "allow.cur").read_text(encoding="utf-8")
    assert "172.17.0.0/16\t\x01proxy" in allow


def test_needed_where_nginx_runs():
    """Условие на ноде - процесс nginx, а не карта логов webserver-setup: ее таймер пишет через минуты
    после установки, и свежая нода оставалась без autoban, пока панель его просила. Панель смотрит
    то же: nginx у агента (comm, как pgrep -x), логи nginx в web-rate или уже присланный блок"""
    when = re.search(r'^KERVAX_SETUP_WHEN="([^"]*)"', SRC, re.M).group(1)
    assert when == "pgrep -x nginx >/dev/null 2>&1"
    need = lambda rep: setup_scripts.setup_needed("autoban-setup", rep)
    # свежая нода: агент видит nginx, web-rate и карты еще нет
    assert need({"web_services": [{"kind": "nginx"}]})
    # ingress-nginx: отдельного "nginx" агент не показывает, логи подов уже в web-rate
    assert need({"web_services": [{"kind": "ingress-nginx"}],
                 "extras": {"web-rate": {"logs": [{"log": "/var/log/pods/ing_ingress-nginx-a/0.log"}]}}})
    assert need({"extras": {"autoban": {"mode": "watch"}}})
    # только Caddy: у него метрики, а не логи, autoban читать нечего и pgrep -x nginx на ноде ложен
    assert not need({"web_services": [{"kind": "Caddy"}],
                     "extras": {"web-rate": {"logs": [{"log": "caddy:host", "sites": ["web-a.example.com"]}]}}})
    assert not need({"web_services": [{"kind": "Apache"}, {"kind": "Traefik"}]})
    assert not need({})


def test_allow_sha_matches_helper():
    """Отпечаток списка у панели и у helper'а одинаковый (helper: sort | sha256sum | cut -c1-16)"""
    items = [("2001:db8::/48", "меш"), ("192.0.2.50/32", "Мой VPN")]
    want = hashlib.sha256(b"192.0.2.50/32\n2001:db8::/48\n").hexdigest()[:16]
    assert autoban.allow_sha(items) == want == "b543d6c9edc71488"  # значение из прогона helper'а в WSL
    assert autoban.allow_sha([]) == ""


# --- карточка: где бан не работает ---

def test_notes_say_where_ban_does_not_work():
    cf = {"cf": {"n": 7, "total": 7}}
    n = autoban.notes(_srv(_block(), cf), _block())
    assert n[0]["k"] == "cf" and n[0]["level"] == 2 and n[0]["text"].startswith("все сайты за Cloudflare")
    part = autoban.notes(_srv(_block(), {"cf": {"n": 3, "total": 7}}), _block())
    assert part[0]["level"] == 1 and part[0]["text"].startswith("3 из 7 сайтов за Cloudflare")
    caddy = _block(logs=0)
    t = autoban.notes(_srv(caddy, web=[{"kind": "Caddy"}]), caddy)
    assert [x["k"] for x in t] == ["nolog"] and t[0]["text"].startswith("край Caddy без access-лога")
    priv = _block(cls={"pub": 0, "cf": 0, "priv": 300})
    assert autoban.notes(_srv(priv, web=[{"kind": "Caddy"}, {"kind": "nginx"}]), priv)[0]["k"] == "priv"
    # the proxy sends X-Forwarded-For, but from an address of the node: not "a proxy without it"
    xff = _block(cls={"pub": 0, "cf": 0, "priv": 300, "xff": 280, "xff_from": "172.17.0.1"})
    n = autoban.notes(_srv(xff, web=[{"kind": "nginx"}]), xff)
    assert [x["k"] for x in n] == ["xff"] and n[0]["level"] == 2
    assert "172.17.0.1" in n[0]["text"] and "/etc/kervax/autoban-proxies" in n[0]["text"] and "280" in n[0]["text"]
    assert not _NOT_KEYBOARD.search(n[0]["text"])
    part = _block(cls={"pub": 500, "cf": 0, "priv": 30, "xff": 30, "xff_from": "127.0.0.1"})
    assert [(x["k"], x["level"]) for x in autoban.notes(_srv(part), part)] == [("xff", 1)]
    # whom it trusts as a container of the node: said, with the way to take it back
    box = _block(cls={"pub": 500, "cf": 0, "priv": 0, "xff_box": 500, "xff_box_from": "172.18.0.5"})
    n = autoban.notes(_srv(box), box)
    assert [(x["k"], x["level"]) for x in n] == [("xffbox", 0)]
    assert "!172.18.0.5" in n[0]["text"] and "/etc/kervax/autoban-proxies" in n[0]["text"]
    assert not _NOT_KEYBOARD.search(n[0]["text"])
    nonft = _block(nft=False)
    assert "nft" in [x["k"] for x in autoban.notes(_srv(nonft), nonft)]
    assert autoban.notes(_srv(_block()), _block()) == []


def test_view_splits_bans_and_would():
    b = _block(bans=[BAN, {**BAN, "ip": "198.51.100.4", "w": 1, "since": T - 60}],
               own=[{"ip": "192.0.2.50", "label": "Мой VPN", "hits": 154, "paths": ["/.env"], "more": 10, "last": T}])
    v = autoban.view(_srv(b), NOW)
    assert [x["ip"] for x in v["bans"]] == ["203.0.113.10"] and [x["ip"] for x in v["would"]] == ["198.51.100.4"]
    assert v["bans"][0]["why"] == "/.env, /.git/config, /actuator/env +12 - api.example.com, 41 удар"
    assert v["own"][0]["label"] == "Мой VPN" and v["agent_ok"] is True
    # блок протух - helper не работает, блока нет
    assert autoban.view(_srv(_block(ts=T - 3600)), NOW) is None


# --- алерт ---

def test_problems_and_alert():
    assert autoban.problems(_srv(_block()), NOW) == []
    bad = _block(self=[{"ip": "192.0.2.50", "label": "Мой VPN", "ts": T}])
    p = autoban.problems(_srv(bad), NOW)
    assert [x["key"] for x in p] == ["self:192.0.2.50"]
    assert p[0]["text"] == "автобан забанил свой адрес 192.0.2.50 (белый список: Мой VPN), бан снят"
    # не может банить: только после 10 минут подряд
    assert autoban.problems(_srv(_block(can=False, err="nft not found", err_since=T - 60)), NOW) == []
    cant = autoban.problems(_srv(_block(can=False, err="nft not found", err_since=T - 700)), NOW)
    assert cant[0]["key"] == "cant" and cant[0]["text"].endswith(": nft not found")
    # в watch "не может" - не беда
    assert autoban.problems(_srv(_block(mode="watch", can=False, err_since=T - 700)), NOW) == []
    # забаненные снова приходят: бан не действует
    leak = _block(bans=[{**BAN, "ip": f"203.0.113.{i}", "seen": 3 if i < 3 else 0} for i in range(1, 5)])
    assert [x["key"] for x in autoban.problems(_srv(leak), NOW)] == ["noeffect"]
    # лавина
    assert [x["key"] for x in autoban.problems(_srv(_block(hour=31)), NOW)] == ["avalanche"]
    assert "сам перешел в наблюдение" in autoban.problems(_srv(_block(mode="watch", auto=f"avalanche:{T}")), NOW)[0]["text"]
    # заглушено по виду беды
    assert autoban.problems(_srv(_block(hour=31), mutes=["autoban:avalanche"]), NOW) == []

    s = _srv(bad)
    lvl, ctx = collector._server_conditions(s, NOW)["autoban"]
    assert lvl == 2 and ctx["sig"] == ["self:192.0.2.50"]
    probs = [x for x in collector.server_problems(s, NOW) if x.get("kind") == "autoban"]
    assert probs and probs[0]["text"].startswith("автобан забанил свой адрес")
    short = autoban.tg_short(ctx["items"])
    assert short == ("Автобан забанил свой адрес", ["192.0.2.50 (белый список: Мой VPN), бан снят"])
    assert srv_short.TOPIC["autoban"] == "🚫" and srv_short.BASE["autoban"] == 2


# --- сводка ---

def test_digest_due_and_text():
    tz = ZoneInfo("Europe/Moscow")
    morning = datetime(2026, 10, 27, 6, 30, tzinfo=timezone.utc)  # 9:30 МСК
    assert autoban.digest_due("day", None, morning, tz)
    assert not autoban.digest_due("day", morning, morning + timedelta(hours=5), tz)
    assert not autoban.digest_due("day", None, datetime(2026, 10, 27, 5, 0, tzinfo=timezone.utc), tz)  # 8:00 МСК
    assert autoban.digest_due("hour", morning, morning + timedelta(minutes=61), tz)
    assert not autoban.digest_due("off", None, morning, tz)
    s = _srv(None)
    rows = [AutobanBan(server_id=1, ip=f"203.0.113.{i}", since=NOW, until=NOW + timedelta(days=1 if i else 7),
                       n=2 if i == 0 else 1, hits=10, paths=["/.env", "/.git/config", "/x.sql"], more=4, where="x",
                       watch=False, seen=0, end="", digested=False) for i in range(5)]
    txt = autoban.digest_text([(s, rows)], "day", "https://panel.example.com", tz)
    lines = txt.split("\n")
    assert lines[0] == "🚫 <b>Автобан за сутки: 5 адресов на 1 сервере</b>"
    assert lines[1] == '<a href="https://panel.example.com/?server=1&amp;sec=web">k8s-a</a>'
    assert len(lines) == 3 and '203.0.113.' not in txt and '/.env' not in txt
    full = autoban.digest_full_text([(s, rows)], "day", "https://panel.example.com", tz)
    assert '203.0.113.0' in full and '/.env' in full and '03.11 15:00' in full
    assert not _NOT_KEYBOARD.search(re.sub(r"<[^>]+>", "", txt))


async def _factory(tmp_path):
    engine, factory = create_engine_and_factory(f"sqlite+aiosqlite:///{(tmp_path / 'a.db').as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, factory


async def test_store_history_and_digest(tmp_path, monkeypatch):
    engine, factory = await _factory(tmp_path)
    async with factory() as s:
        srv = _srv(_block())
        s.add(srv)
        await s.commit()
        await autoban.store(s, srv, {"autoban": _block()}, NOW)
        await s.commit()
        # тот же блок повторно (агент шлет его каждые 15 с) - не дублирует
        await autoban.store(s, srv, {"autoban": _block()}, NOW)
        await s.commit()
        rows = list(await s.scalars(select(AutobanBan)))
        assert len(rows) == 1 and rows[0].ip == "203.0.113.10" and rows[0].ended_at is None
        # следующий блок без бана: бан закрыт (снят раньше срока - gone)
        await autoban.store(s, srv, {"autoban": _block(ts=T + 60, bans=[])}, NOW + timedelta(minutes=1))
        await s.commit()
        h = await autoban.history(s, 1, now=NOW + timedelta(minutes=1))
        assert h[0]["end"] == "gone" and h[0]["ended"] is not None

    sent = []

    async def fake_dispatch(cfg, enabled, msgs, threshold, **kw):
        sent.extend(msgs)
        return True

    async def cfg(session, settings):
        return {"telegram_token": "t", "telegram_chat": "c", "tz": "Europe/Moscow"}

    monkeypatch.setattr(alerts, "dispatch", fake_dispatch)
    monkeypatch.setattr(autoban.settings_store, "get_alert_config", cfg)
    monkeypatch.setattr(alerts, "alerts_enabled", lambda c: True)

    class St:
        panel_url = "https://panel.example.com"

    morning = datetime(2026, 10, 27, 6, 30, tzinfo=timezone.utc)
    # по умолчанию сводка выключена: ничего не шлет и бан не помечает
    async with factory() as s:
        assert (await autoban.load_settings(s))["digest"] == "off"
    assert await autoban.send_digest(factory, St(), morning) is False and not sent
    async with factory() as s:
        assert not any(r.digested for r in await s.scalars(select(AutobanBan)))
        await autoban.save_settings(s, {"allow": [], "digest": "day"})
    assert await autoban.send_digest(factory, St(), morning) is True
    assert sent[0].kind == "autoban_digest" and "Автобан за сутки: 1 адрес на 1 сервере" in sent[0]
    # в тот же день второй раз не шлет, а бан помечен отправленным
    assert await autoban.send_digest(factory, St(), morning + timedelta(hours=3)) is False
    async with factory() as s:
        assert all(r.digested for r in await s.scalars(select(AutobanBan)))
    await engine.dispose()


async def test_sync_allow_pushes_list_once(tmp_path):
    engine, factory = await _factory(tmp_path)
    async with factory() as s:
        srv = _srv(_block())
        srv.external_ip, srv.external_ip_ok = "198.51.100.20", True
        old = _srv(_block(), agent="2.54")
        old.id, old.name = 2, "web-b"
        s.add_all([srv, old, Location(name="Алматы", url="socks5://x", exit_ip="192.0.2.77")])
        await autoban.save_settings(s, {"allow": [{"net": "192.0.2.50/32", "label": "Мой VPN"}], "digest": "day"})
        await s.commit()
    assert await autoban.sync_allow(factory, NOW) == 1  # у старого агента команды autoban нет
    assert await autoban.sync_allow(factory, NOW + timedelta(minutes=2)) == 0  # не чаще раза в 10 минут
    async with factory() as s:
        c = (await s.scalars(select(BackupCommand))).one()
        assert c.action == "autoban" and c.mode == "allow" and c.origin == "auto"
        # только сети: имена серверов и пометки админа ноде не нужны
        assert c.paths == ["192.0.2.50/32", "192.0.2.77/32", "198.51.100.20/32"]
    await engine.dispose()


async def test_allow_list_only_to_nodes_where_admin_enabled_it_and_only_their_group(tmp_path):
    """Нода с украденным токеном присылала extras.autoban с режимом on и получала адреса и имена
    всех серверов, локаций и пометки белого списка админа. Теперь список уходит только туда, где
    автобан включил админ, без подписей, и из серверов - только группа ноды."""
    import json

    from app import settings_store

    engine, factory = await _factory(tmp_path)
    async with factory() as s:
        node = _srv(_block())
        node.group_name, node.external_ip, node.external_ip_ok = "shop", "198.51.100.20", True
        peer = _srv(_block(mode="watch"))
        peer.id, peer.name, peer.token_hash, peer.group_name = 2, "shop-db", "y", "shop"
        peer.external_ip, peer.external_ip_ok = "198.51.100.21", True
        alien = _srv(_block())  # сам пишет mode=on, админ автобан не включал
        alien.id, alien.name, alien.token_hash, alien.group_name = 3, "bank-a", "z", "bank"
        alien.external_ip, alien.external_ip_ok = "198.51.100.40", True
        s.add_all([node, peer, alien, Location(name="Алматы", url="socks5://x", exit_ip="192.0.2.77")])
        await autoban.save_settings(s, {"allow": [{"net": "192.0.2.50/32", "label": "Мой VPN"}], "digest": "day"})
        await settings_store.set_raw(s, autoban.ON_KEY, json.dumps({"ids": [1, 2]}))
    assert await autoban.sync_allow(factory, NOW) == 1  # peer включен админом, но helper в watch
    async with factory() as s:
        c = (await s.scalars(select(BackupCommand))).one()
    assert c.server_id == 1
    assert c.paths == ["192.0.2.50/32", "192.0.2.77/32", "198.51.100.20/32", "198.51.100.21/32"]
    # админ выключил автобан на ноде: больше не шлем, даже если нода пишет mode=on
    async with factory() as s:
        await autoban.set_enrolled(s, 1, False)
        await s.commit()
    assert await autoban.sync_allow(factory, NOW + timedelta(hours=1)) == 0
    await engine.dispose()


async def test_first_run_keeps_nodes_where_autoban_already_works(tmp_path):
    """Первый тик после обновления: нода, где helper уже в режиме on, остается в рассылке, нода,
    где админ последним нажал watch, - нет. Несвежий отчет (панель обновлялась, нода молчала) тоже
    засевает: иначе нода, вернувшись, осталась бы без списка. Дальше включает только админ."""
    import json

    from app import settings_store

    engine, factory = await _factory(tmp_path)
    async with factory() as s:
        on = _srv(_block())
        on.external_ip, on.external_ip_ok = "198.51.100.20", True
        off = _srv(_block())
        off.id, off.name, off.token_hash = 2, "web-b", "y"
        stale = _srv(_block(ts=T - 7 * 86400))
        stale.id, stale.name, stale.token_hash = 3, "web-s", "w"
        s.add_all([on, off, stale, BackupCommand(server_id=2, action="autoban", mode="on"),
                   BackupCommand(server_id=2, action="autoban", mode="watch")])
        await s.commit()
    assert await autoban.sync_allow(factory, NOW) == 1
    async with factory() as s:
        assert json.loads(await settings_store.get_raw(s, autoban.ON_KEY))["ids"] == [1, 3]
        assert [c.server_id for c in await s.scalars(select(BackupCommand).where(BackupCommand.mode == "allow"))] == [1]
        late = _srv(_block())
        late.id, late.name, late.token_hash = 4, "web-c", "z"
        s.add(late)
        await s.commit()
    assert await autoban.sync_allow(factory, NOW + timedelta(minutes=1)) == 0
    await engine.dispose()


# --- API ---

async def test_api_view_unban_and_settings(client, auth_headers):
    r = await client.post("/api/servers", json={"name": "k8s-a"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    now = int(datetime.now(timezone.utc).timestamp())
    blk = _block(ts=now, mode="watch", bans=[{**BAN, "since": now - 60, "until": now + 86000}])
    rep = {"hostname": "k8s-a", "os": "U", "agent_version": "2.54", "cpu_percent": 5, "mem_used": 1, "mem_total": 2,
           "extras": {"autoban": blk}}
    hdr = {"Authorization": f"Bearer {token}"}
    assert (await client.post("/api/agent/report", json=rep, headers=hdr)).status_code == 200
    got = (await client.get(f"/api/servers/{sid}/autoban", headers=auth_headers)).json()
    assert got["view"]["bans"][0]["ip"] == "203.0.113.10" and got["history"][0]["ip"] == "203.0.113.10"
    # старый агент: кнопок нет
    r = await client.post(f"/api/servers/{sid}/autoban", json={"op": "unban", "ip": "203.0.113.10"}, headers=auth_headers)
    assert r.status_code == 400 and "2.55" in r.json()["detail"]
    rep["agent_version"] = "2.55"
    assert (await client.post("/api/agent/report", json=rep, headers=hdr)).status_code == 200
    r = await client.post(f"/api/servers/{sid}/autoban", json={"op": "unban", "ip": "bad"}, headers=auth_headers)
    assert r.status_code == 400
    r = await client.post(f"/api/servers/{sid}/autoban", json={"op": "ban", "ip": "203.0.113.10"}, headers=auth_headers)
    assert r.status_code == 422  # забанить из панели нельзя
    r = await client.post(f"/api/servers/{sid}/autoban", json={"op": "unban", "ip": "203.0.113.10"}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["action"] == "autoban"
    r = await client.post(f"/api/servers/{sid}/autoban", json={"op": "on"}, headers=auth_headers)
    assert r.status_code == 200
    cmds = (await client.get("/api/agent/commands", headers=hdr)).json()
    bk = [c for c in cmds.get("backup_commands") or [] if c["action"] == "autoban"]
    # при включении белый список уходит раньше режима
    assert [(c["mode"], c.get("name")) for c in bk] == [("unban", "203.0.113.10"), ("allow", None), ("on", None)]

    r = await client.get("/api/autoban/settings", headers=auth_headers)
    assert r.status_code == 200 and r.json()["digest"] == "off"  # сводка по умолчанию выключена
    factory = client._transport.app.state.session_factory
    nowdt = datetime.now(timezone.utc)
    async with factory() as s:
        s.add(AutobanBan(server_id=sid, ip="198.51.100.7", since=nowdt - timedelta(hours=5),
                         until=nowdt + timedelta(days=1), watch=False, digested=False))
        await s.commit()
    r = await client.put("/api/autoban/settings", json={"allow": [{"net": "192.0.2.50", "label": "Мой VPN"},
                                                                  {"net": "192.0.2.50/32"}], "digest": "hour"},
                         headers=auth_headers)
    assert r.status_code == 200 and r.json()["allow"] == [{"net": "192.0.2.50/32", "label": "Мой VPN"}]
    assert r.json()["digest"] == "hour"
    # сводку включили: баны, накопленные при выключенной, в первую сводку не идут; новые - идут
    async with factory() as s:
        assert all(b.digested for b in await s.scalars(select(AutobanBan)))
        s.add(AutobanBan(server_id=sid, ip="198.51.100.8", since=nowdt, until=nowdt + timedelta(days=1),
                         watch=False, digested=False))
        await s.commit()
    r = await client.put("/api/autoban/settings", json={"allow": [], "digest": "day"}, headers=auth_headers)
    assert r.status_code == 200 and r.json()["digest"] == "day"
    async with factory() as s:
        assert not (await s.scalar(select(AutobanBan).where(AutobanBan.ip == "198.51.100.8"))).digested
    r = await client.put("/api/autoban/settings", json={"allow": [{"net": "example.com"}]}, headers=auth_headers)
    assert r.status_code == 400


async def test_api_on_when_node_already_on_enrolls_it(client, auth_headers):
    """Автобан включили на ноде не из панели: карточка говорит, что список панели не идет, а
    кнопка "on" добавляет ноду в рассылку и шлет список, затем (идемпотентную) команду режима."""
    import json

    from app import settings_store

    r = await client.post("/api/servers", json={"name": "k8s-a"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    async with client._transport.app.state.session_factory() as s:
        await settings_store.set_raw(s, autoban.ON_KEY, json.dumps({"ids": []}))
    now = int(datetime.now(timezone.utc).timestamp())
    rep = {"hostname": "k8s-a", "os": "U", "agent_version": "2.55", "cpu_percent": 5, "mem_used": 1, "mem_total": 2,
           "extras": {"autoban": _block(ts=now)}}
    hdr = {"Authorization": f"Bearer {token}"}
    assert (await client.post("/api/agent/report", json=rep, headers=hdr)).status_code == 200
    assert (await client.get(f"/api/servers/{sid}/autoban", headers=auth_headers)).json()["enrolled"] is False
    r = await client.post(f"/api/servers/{sid}/autoban", json={"op": "on"}, headers=auth_headers)
    assert r.status_code == 200
    assert (await client.get(f"/api/servers/{sid}/autoban", headers=auth_headers)).json()["enrolled"] is True
    cmds = (await client.get("/api/agent/commands", headers=hdr)).json()
    assert [c["mode"] for c in cmds.get("backup_commands") or [] if c["action"] == "autoban"] == ["allow", "on"]


def test_panel_allow_takes_only_verified_server_addresses():
    """С украденным токеном одной ноды адрес из отчета (local_ip, ips) или самый левый
    X-Forwarded-For попадал в белый список автобана всего парка. Адреса, которые правит и
    редактор своей группы (IP сервера, адрес подключения, источники агента), тоже не берем."""
    srv = _srv(_block())
    srv.external_ip, srv.local_ip = "192.0.2.66", "192.0.2.67"
    srv.last_report = {**srv.last_report, "ips": ["192.0.2.68", "192.0.2.0"]}
    srv.agent_ip, srv.access_ip, srv.agent_source_ips = "198.51.100.20", "198.51.100.21", ["198.51.100.22"]
    # адрес из старой версии (мог прийти из левого X-Forwarded-For) не проверен
    assert autoban.panel_allow({"allow": []}, [srv], []) == []
    srv.external_ip_ok = True
    assert autoban.panel_allow({"allow": []}, [srv], []) == [("192.0.2.66/32", "k8s-a")]
    srv.external_ip = "10.0.0.7"
    assert autoban.panel_allow({"allow": []}, [srv], []) == []


async def test_agent_report_cannot_widen_the_fleet_allowlist(client, auth_headers, monkeypatch):
    from app import config

    # caddy задан точно (KERVAX_TRUSTED_PROXIES или снимок): адрес агента подтвержден
    monkeypatch.setenv("KERVAX_TRUSTED_PROXIES", "172.18.0.5")
    config.get_settings.cache_clear()
    r = await client.post("/api/servers", json={"name": "k8s-a", "agent_ip": "198.51.100.20"}, headers=auth_headers)
    token, sid = r.json()["token"], r.json()["server"]["id"]
    rep = {"hostname": "k8s-a", "os": "U", "agent_version": "2.55", "cpu_percent": 5, "mem_used": 1, "mem_total": 2,
           "local_ip": "192.0.2.67", "ips": ["192.0.2.68"]}
    # клиент сам пишет самый левый адрес; caddy дописывает адрес соединения, nginx - caddy
    hdr = {"Authorization": f"Bearer {token}", "X-Forwarded-For": "192.0.2.99, 203.0.113.30, 172.18.0.5"}
    assert (await client.post("/api/agent/report", json=rep, headers=hdr)).status_code == 200
    s = (await client.get(f"/api/servers/{sid}", headers=auth_headers)).json()
    assert s["external_ip"] == "203.0.113.30"
    auto = {x["net"] for x in (await client.get("/api/autoban/settings", headers=auth_headers)).json()["auto"]}
    assert auto == {"203.0.113.30/32"}
    # список адресов интерфейсов ограничен: агент шлет не больше 8
    big = {**rep, "ips": [f"192.0.2.{i}" for i in range(1, 18)]}
    assert (await client.post("/api/agent/report", json=big, headers=hdr)).status_code == 422
    assert (await client.post("/api/agent/report", json={**rep, "ips": ["x" * 65]}, headers=hdr)).status_code == 422


async def test_installer_download_is_noted_for_the_real_client(client):
    from app import install_watch

    install_watch._SEEN.clear()
    try:
        hdr = {"X-Forwarded-For": "192.0.2.99, 203.0.113.31, 172.18.0.5"}
        await client.get("/api/agent/install.sh", headers=hdr)
        await client.get("/api/agent/download/amd64", headers=hdr)
        assert not install_watch.seen("192.0.2.99")
        assert set(install_watch.seen("203.0.113.31")) <= {"script", "agent"}
        assert "script" in install_watch.seen("203.0.113.31")
    finally:
        install_watch._SEEN.clear()


async def test_sync_allow_keeps_unreported_addresses_after_start(tmp_path, monkeypatch):
    """После обновления (миграция 0153) подтвержденных адресов нет ни у кого до первого отчета:
    первые SETTLE минут прежний адрес сервера, еще не отчитавшегося после старта, остается в
    списке, а правки админа уходят сразу. Отчитавшийся с неподтвержденным адресом - выпадает."""
    monkeypatch.setattr(autoban, "_STARTED", NOW - timedelta(minutes=1))
    engine, factory = await _factory(tmp_path)
    async with factory() as s:
        old = _srv(_block(allow_sha="0123456789abcdef"))
        old.external_ip, old.external_ip_ok, old.last_seen = "198.51.100.20", False, NOW - timedelta(minutes=5)
        seen = _srv(_block(allow_sha="0123456789abcdef"))
        seen.id, seen.name, seen.token_hash = 2, "web-b", "y"
        seen.external_ip, seen.external_ip_ok, seen.last_seen = "198.51.100.21", False, NOW
        s.add_all([old, seen])
        await autoban.save_settings(s, {"allow": [{"net": "192.0.2.50/32", "label": "Мой VPN"}], "digest": "day"})
        await s.commit()
    assert await autoban.sync_allow(factory, NOW) == 2
    async with factory() as s:
        paths = {c.paths.__repr__() for c in await s.scalars(select(BackupCommand))}
    assert paths == {repr(["192.0.2.50/32", "198.51.100.20/32"])}
    # сервер уже был подтвержден раньше: обычный рестарт его неподтвержденный адрес не держит
    old.confirmed_ip4 = "198.51.100.20"
    assert not autoban._pending(old, NOW)
    old.confirmed_ip4 = ""
    # окно кончилось: неподтвержденный адрес не держим
    assert autoban.panel_allow({"allow": []}, [old], [], frozenset(
        x.id for x in [old] if autoban._pending(x, NOW + autoban.SETTLE))) == []
    await engine.dispose()


@pytest.mark.parametrize("bad", [pytest.param("9" * 5000, id="huge"), "x", [None], 1e308, None])
def test_unreadable_ban_count_does_not_break_problems(bad):
    b = _block(hour=bad, can=False, err="nft: not found", err_since=T - 86400)
    assert "cant" in [x["key"] for x in autoban.problems(_srv(b), NOW)]


def test_odd_paths_do_not_break_the_page():
    assert [autoban._paths({"paths": v}) for v in (True, 5, "/x", {"a": 1}, None, ["/.env", None])] == [[], [], [], [], [], ["/.env"]]
