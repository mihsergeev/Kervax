"""Helper gre-setup (туннель с ноды) и ops/gre-sync.sh (сторона хоста панели).

Синхронизация helper'а - python внутри agent/gre-setup.sh: тест вынимает его из скрипта и гоняет с
подмененными системными вызовами (ip, systemctl, ufw) и ответом панели. Хостовый скрипт гоняется
целиком через sh с заглушками ip и ufw."""
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "agent" / "gre-setup.sh"
HOST = ROOT / "ops" / "gre-sync.sh"


def _part(tag: str) -> str:
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"<<'%s'\n(.*?)\n%s\n" % (tag, tag), src, re.S)
    assert m, tag
    return m.group(1)


ANSWER = {"enabled": True, "remote": "203.0.113.5", "local_addr": "10.254.0.2", "panel_addr": "10.254.0.1",
          "prefix": 30, "mtu": 1476}


@pytest.fixture
def sync(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_loader("gre_sync", loader=None)
    mod = importlib.util.module_from_spec(spec)
    exec(compile(_part("SYNC_EOF"), "kervax-gre-sync.py", "exec"), mod.__dict__)
    agent = tmp_path / "kervax-agent.conf"
    agent.write_text("url=https://panel.example\ntoken=fake-token-example\n", encoding="utf-8")
    for name, val in (("AGENT_CONF", agent), ("CONF", tmp_path / "gre.json"), ("STATE", tmp_path / "gre" / "state.json"),
                      ("VERSION_FILE", tmp_path / "gre-setup.ver"), ("HELPER_DIR", tmp_path),
                      ("POOL_FILE", tmp_path / "gre-pool")):
        monkeypatch.setattr(mod, name, str(val))
    (tmp_path / "gre").mkdir()
    (tmp_path / "gre-setup.ver").write_text("0.1\n")
    calls = []
    env = {"src": "198.51.100.10", "reach": True, "fw": "ufw", "reply": dict(ANSWER), "sent": [],
           # ip -o -4 addr show / ip -4 route show table all of the node
           "addrs": "1: lo    inet 127.0.0.1/8 scope host lo\n2: eth0    inet 198.51.100.10/24 brd 198.51.100.255 scope global eth0\n",
           "routes": "default via 198.51.100.1 dev eth0\n198.51.100.0/24 dev eth0 proto kernel scope link src 198.51.100.10\n"
                     "local 127.0.0.0/8 dev lo table local proto kernel scope host src 127.0.0.1\n"}

    class R:
        def __init__(self, out=""):
            self.returncode, self.stdout = 0, out

    def run(*args):
        calls.append(" ".join(args))
        if args[:4] == ("ip", "-o", "route", "get"):
            return R(f"{args[4]} via 192.0.2.1 dev eth0 src {env['src']} uid 0")
        if args == ("ip", "-o", "-4", "addr", "show"):
            return R(env["addrs"])
        if args == ("ip", "-4", "route", "show", "table", "all"):
            return R(env["routes"])
        return R()

    def request(url, token, body, via=None):
        env["sent"].append((url, token, json.loads(body), via))
        r = env["reply"]
        if isinstance(r, Exception):
            raise r
        if isinstance(r, tuple):
            return r
        if isinstance(r, int):
            return r, b"{}"
        return 200, json.dumps(r).encode()

    mod.run = run
    mod.request = request
    mod.firewall = lambda: env["fw"]
    mod.active = lambda unit: True
    mod.iface_up = lambda: True
    mod.reach = lambda addr, port, timeout=4: env["reach"]
    monkeypatch.setattr(mod.socket, "gethostbyname", lambda h: "203.0.113.80")
    monkeypatch.setattr(mod.os, "chown", lambda *a: None, raising=False)  # на Windows его нет
    return mod, calls, env, tmp_path


def _conf(tmp) -> str:
    return (tmp / "kervax-agent.conf").read_text(encoding="utf-8")


def test_sync_brings_the_tunnel_up_and_points_the_agent_at_it(sync):
    mod, calls, env, tmp = sync
    assert mod.main(["x"]) == 0
    url, token, status, via = env["sent"][0]
    assert url == "https://panel.example" and token == "fake-token-example" and status["version"] == "0.1"
    assert via is None  # туннеля еще нет - напрямую
    conf = json.loads((tmp / "gre.json").read_text())
    assert conf == {"local": "198.51.100.10", "remote": "203.0.113.5", "addr": "10.254.0.2", "peer": "10.254.0.1",
                    "prefix": 30, "mtu": 1476}
    assert "systemctl restart kervax-gre.service" in calls
    assert "ufw allow proto gre from 203.0.113.5 to any comment kervax-gre" in calls
    # панель через туннель отвечает - агенту адрес подключения, токен и url на месте
    assert _conf(tmp).splitlines() == ["url=https://panel.example", "token=fake-token-example", "connect=10.254.0.1"]
    state = json.loads((tmp / "gre" / "state.json").read_text())
    assert state["up"] is True and state["local_ip"] == "198.51.100.10" and state["error"] == ""

    # следующий раз - сначала через туннель, и ничего не перезапускает зря
    calls.clear()
    assert mod.main(["x"]) == 0
    assert env["sent"][-1][3] == "10.254.0.1" and env["sent"][-1][2]["up"] is True
    assert not any("restart" in c or "ufw allow" in c for c in calls)


def test_sync_takes_the_agent_off_the_tunnel_when_the_panel_does_not_answer_there(sync):
    mod, calls, env, tmp = sync
    mod.main(["x"])
    env["reach"] = False
    assert mod.main(["x"]) == 0
    assert "connect=" not in _conf(tmp)
    state = json.loads((tmp / "gre" / "state.json").read_text())
    assert state["up"] is False and "does not answer through the tunnel" in state["error"]


def test_sync_behind_nat_brings_nothing_up(sync):
    mod, calls, env, tmp = sync
    env["src"] = "10.0.0.5"
    assert mod.main(["x"]) == 0
    state = json.loads((tmp / "gre" / "state.json").read_text())
    assert state["nat"] is True and "behind NAT" in state["error"]
    assert not (tmp / "gre.json").exists() and "connect=" not in _conf(tmp)
    assert not any("ufw allow" in c or "restart" in c for c in calls)


def test_sync_waits_for_the_panel_host(sync):
    mod, calls, env, tmp = sync
    env["reply"] = dict(ANSWER, remote="")
    assert mod.main(["x"]) == 0
    state = json.loads((tmp / "gre" / "state.json").read_text())
    assert "waiting for the panel host" in state["error"] and state["local_ip"] == "198.51.100.10"
    assert "ip -o route get 203.0.113.80" in calls  # адрес ноды все равно назван панели
    assert not (tmp / "gre.json").exists()


def test_sync_refuses_a_strange_answer(sync):
    mod, calls, env, tmp = sync
    for bad in (dict(ANSWER, remote="10.1.1.1"), dict(ANSWER, panel_addr="10.254.9.1"), dict(ANSWER, mtu=9000),
                dict(ANSWER, prefix="x")):
        env["reply"] = bad
        assert mod.main(["x"]) == 1, bad
    assert not (tmp / "gre.json").exists()


def test_sync_holds_only_a_30_of_the_pool_that_overlaps_nothing_of_the_node(sync):
    """0.4 took any /24-/30 the panel named: a panel taken over put the node's LAN or a resolver on
    kervax-gre and got the node's traffic to it."""
    mod, calls, env, tmp = sync

    def refused(answer, why):
        env["reply"] = answer
        assert mod.main(["x"]) == 1, answer
        assert not (tmp / "gre.json").exists()
        err = json.loads((tmp / "gre" / "state.json").read_text())["error"]
        assert why in err, err

    lan = dict(ANSWER, local_addr="192.168.1.2", panel_addr="192.168.1.1")
    refused(lan, "outside the GRE pool 10.254.0.0/16")
    refused(dict(ANSWER, local_addr="192.0.2.2", panel_addr="192.0.2.1"), "outside the GRE pool")
    # a wider network is not the panel's /30
    refused(dict(ANSWER, prefix=24, panel_addr="10.254.0.77"), "does not accept")
    refused(dict(ANSWER, local_addr="10.254.0.3", panel_addr="10.254.0.1"), "does not accept")   # broadcast
    # in the pool, but the node has it already: an address of a VPN, a route
    env["addrs"] += "5: wg0    inet 10.254.0.1/24 scope global wg0\n"
    refused(dict(ANSWER), "overlap this node's 10.254.0.1/24 on wg0")
    env["addrs"] = env["addrs"].replace("5: wg0    inet 10.254.0.1/24 scope global wg0\n", "")
    env["routes"] += "10.254.0.0/16 via 192.168.7.1 dev wg1 proto static\n"
    refused(dict(ANSWER), "overlap this node's route 10.254.0.0/16 via 192.168.7.1")
    # its own tunnel and its routes are not a conflict
    env["routes"] = env["routes"].replace("10.254.0.0/16 via 192.168.7.1 dev wg1 proto static\n", "")
    env["addrs"] += "7: kervax-gre    inet 10.254.0.2/30 scope global kervax-gre\n"
    env["routes"] += ("10.254.0.0/30 dev kervax-gre proto kernel scope link src 10.254.0.2\n"
                      "local 10.254.0.2 dev kervax-gre table local proto kernel scope host src 10.254.0.2\n")
    env["reply"] = dict(ANSWER)
    assert mod.main(["x"]) == 0 and json.loads((tmp / "gre.json").read_text())["addr"] == "10.254.0.2"
    # another pool of the panel is the node's own setting, not the panel's answer
    (tmp / "gre-pool").write_text("192.168.1.0/24\n")
    env["reply"] = lan
    assert mod.main(["x"]) == 0 and json.loads((tmp / "gre.json").read_text())["addr"] == "192.168.1.2"


def test_sync_is_not_held_back_by_routes_wider_than_the_pool(sync):
    """A cloud's private network (10.0.0.0/8 via 10.0.0.1) or an OpenVPN redirect-gateway (0.0.0.0/1\n    and 128.0.0.0/1) is wider than the pool: the /30 wins over it by the longest prefix and takes\n    nothing else from it. The first 0.5 counted them as a conflict and kept GRE off on such nodes."""
    mod, calls, env, tmp = sync
    env["addrs"] += ("3: ens10    inet 10.0.0.2/32 brd 10.0.0.2 scope global dynamic ens10\n"
                     "4: tun0    inet 10.8.0.6/24 scope global tun0\n"
                     "7: kervax-gre    inet 10.254.0.2/30 scope global kervax-gre\n")
    env["routes"] += ("10.0.0.0/8 via 10.0.0.1 dev ens10\n10.0.0.1 dev ens10 scope link\n"
                      "0.0.0.0/1 via 10.8.0.1 dev tun0\n128.0.0.0/1 via 10.8.0.1 dev tun0\n"
                      "10.8.0.0/24 dev tun0 proto kernel scope link src 10.8.0.6\n"
                      "10.254.0.0/30 dev kervax-gre proto kernel scope link src 10.254.0.2\n")
    assert mod.main(["x"]) == 0 and json.loads((tmp / "gre.json").read_text())["addr"] == "10.254.0.2"
    # a route of the pool's size or narrower is still a conflict, whatever wider ones there are
    env["routes"] += "10.254.0.0/20 via 10.0.0.1 dev ens10\n"
    env["reply"] = dict(ANSWER, local_addr="10.254.0.6", panel_addr="10.254.0.5")
    assert mod.main(["x"]) == 1
    assert "overlap this node's route 10.254.0.0/20" in json.loads((tmp / "gre" / "state.json").read_text())["error"]
    # with the node's own wider pool, a route as wide as that pool counts
    (tmp / "gre-pool").write_text("10.0.0.0/8\n")
    env["routes"] = env["routes"].replace("10.254.0.0/20 via 10.0.0.1 dev ens10\n", "")
    assert mod.main(["x"]) == 1
    assert "route 10.0.0.0/8 via 10.0.0.1" in json.loads((tmp / "gre" / "state.json").read_text())["error"]


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="chown needs root")
def test_connect_keeps_the_agent_config_root_kervax_0640(sync, monkeypatch):
    """install.sh and agent-watchdog 1.2 make the agent config root:kervax 0640: connect= is
    written with the same owner, group and mode, and the agent still reads it through its group."""
    import posix
    mod, calls, env, tmp = sync
    monkeypatch.setattr(os, "chown", posix.chown)   # the fixture stubs it for Windows
    conf = tmp / "kervax-agent.conf"
    os.chown(conf, 0, 4321)
    os.chmod(conf, 0o640)
    assert mod.set_connect("10.254.0.1")
    st = os.stat(conf)
    assert (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) == (0, 4321, 0o640)
    assert "connect=10.254.0.1" in conf.read_text() and "token=fake-token-example" in conf.read_text()


def test_sync_removes_everything_only_when_explicitly_switched_off(sync):
    mod, calls, env, tmp = sync
    mod.main(["x"])
    helper = tmp / "kervax-gre-sync.py"
    helper.write_text("installed helper", encoding="utf-8")
    calls.clear()
    env["reply"] = {"enabled": False}
    assert mod.main(["x"]) == 0
    assert "connect=" not in _conf(tmp) and "token=fake-token-example" in _conf(tmp)
    assert "ufw delete allow proto gre from 203.0.113.5 to any" in calls
    assert "systemctl disable --now kervax-gre.service" in calls and "ip link del kervax-gre" in calls
    assert "systemctl disable --now kervax-gre-sync.timer" in calls
    assert not (tmp / "gre.json").exists() and not (tmp / "gre-setup.ver").exists() and not helper.exists()


def test_sync_keeps_the_tunnel_when_the_panel_is_unreachable(sync):
    mod, calls, env, tmp = sync
    mod.main(["x"])
    env["reply"] = OSError("timed out")
    assert mod.main(["x"]) == 1 and (tmp / "gre.json").exists() and "connect=10.254.0.1" in _conf(tmp)
    env["reply"] = 502
    assert mod.main(["x"]) == 1 and (tmp / "gre.json").exists()


@pytest.mark.parametrize("code", [401, 403])
def test_sync_preserves_installed_tunnel_on_auth_denial_and_recovers_next_tick(sync, code):
    mod, calls, env, tmp = sync
    assert mod.main(["x"]) == 0
    helper = tmp / "kervax-gre-sync.py"
    helper.write_text("installed helper", encoding="utf-8")
    before = {path: path.read_bytes() for path in tmp.rglob("*") if path.is_file()}
    calls.clear()
    env["sent"].clear()
    # An error body must never be interpreted as a request to disable the tunnel.
    env["reply"] = (code, b'{"enabled":false}')
    for _ in range(2):
        assert mod.main(["x"]) == 1
        assert {path: path.read_bytes() for path in tmp.rglob("*") if path.is_file()} == before
        assert not calls  # no firewall/interface/unit changes, including the sync timer
    assert [request[3] for request in env["sent"]] == ["10.254.0.1", "10.254.0.1"]
    assert all(request[1] == "fake-token-example" for request in env["sent"])
    env["reply"] = dict(ANSWER)
    assert mod.main(["x"]) == 0
    assert _conf(tmp).endswith("connect=10.254.0.1\n") and helper.exists()
    assert not any("restart" in call or "disable" in call or "ufw" in call for call in calls)


@pytest.mark.parametrize("answer", [
    {}, {"enabled": None}, {"enabled": 0}, {"enabled": 1}, {"enabled": "false"},
    {"enabled": "true"}, {"enabled": ""}, {"enabled": []}, {"enabled": {}},
    None, False, 0, "false", [], [{"enabled": False}],
])
def test_sync_preserves_existing_tunnel_on_missing_or_non_boolean_enabled(sync, answer):
    mod, calls, env, tmp = sync
    assert mod.main(["x"]) == 0
    before = {path: path.read_bytes() for path in tmp.rglob("*") if path.is_file()}
    calls.clear()
    env["reply"] = (200, json.dumps(answer).encode())
    assert mod.main(["x"]) == 1
    assert {path: path.read_bytes() for path in tmp.rglob("*") if path.is_file()} == before
    assert not calls


@pytest.mark.parametrize("body", [b"", b"{", b'{"enabled":false', b"<html>unavailable</html>", b"\xff"])
def test_sync_preserves_existing_tunnel_on_malformed_response(sync, body):
    mod, calls, env, tmp = sync
    assert mod.main(["x"]) == 0
    before = {path: path.read_bytes() for path in tmp.rglob("*") if path.is_file()}
    calls.clear()
    env["reply"] = (200, body)
    assert mod.main(["x"]) == 1
    assert {path: path.read_bytes() for path in tmp.rglob("*") if path.is_file()} == before
    assert not calls


def test_sync_does_not_point_an_agent_behind_a_proxy_at_the_tunnel(sync):
    mod, calls, env, tmp = sync
    (tmp / "kervax-agent.conf").write_text("url=https://panel.example\ntoken=fake-token-example\n"
                                          "proxy=http://user:fakepass@proxy.example:3128\n", encoding="utf-8")
    mod.main(["x"])
    assert "connect=" not in _conf(tmp)


def track_created(monkeypatch, mod, root):
    """Права каждого файла, который helper создает под root, - сразу после создания, до записи в него."""
    created = []
    real_open, real_os_open = open, os.open

    def note(path, fd):
        if str(path).startswith(str(root)):
            created.append((os.path.relpath(path, root), stat.S_IMODE(os.fstat(fd).st_mode)))

    def track_open(file, mode="r", *args, **kwargs):
        f = real_open(file, mode, *args, **kwargs)
        if isinstance(file, (str, os.PathLike)) and set(mode) & set("wax+"):
            note(file, f.fileno())
        return f

    def track_os_open(path, flags, *args, **kwargs):
        fd = real_os_open(path, flags, *args, **kwargs)
        if flags & os.O_CREAT:
            note(path, fd)
        return fd

    monkeypatch.setattr(mod, "open", track_open, raising=False)
    monkeypatch.setattr(os, "open", track_os_open)
    return created


@pytest.mark.skipif(os.name == "nt", reason="права файлов POSIX")
def test_sync_never_creates_the_token_or_config_readable_by_others(sync, monkeypatch):
    # таймер работает с umask 022: open(tmp, "w") давал 0644 до chmod после записи, и локальный
    # пользователь успевал открыть временную копию конфига агента с токеном
    mod, calls, env, tmp = sync
    (tmp / "kervax-agent.conf").chmod(0o600)
    victim = tmp / "victim"
    victim.write_text("synthetic\n")
    victim.chmod(0o600)
    (tmp / "kervax-agent.conf.kervax-gre").symlink_to(victim)  # остаток или подложенная ссылка
    created = track_created(monkeypatch, mod, tmp)
    old = os.umask(0o022)
    try:
        assert mod.main(["x"]) == 0
    finally:
        os.umask(old)
    names = {name for name, _ in created}
    assert {"kervax-agent.conf.kervax-gre", "gre.json.tmp", os.path.join("gre", "state.json.tmp")} <= names
    assert all(mode & 0o077 == 0 for _, mode in created), created
    assert victim.read_text() == "synthetic\n" and stat.S_IMODE(victim.stat().st_mode) == 0o600
    for f in ("kervax-agent.conf", "gre.json", os.path.join("gre", "state.json")):
        assert not (tmp / f).is_symlink() and stat.S_IMODE((tmp / f).stat().st_mode) == 0o600, f
    assert "token=fake-token-example" in _conf(tmp) and "connect=10.254.0.1" in _conf(tmp)
    assert not (tmp / "kervax-agent.conf.kervax-gre").exists()

    # конфиг агента 0640 (группа агента) - остается 0640
    (tmp / "kervax-agent.conf").chmod(0o640)
    env["reach"] = False
    created.clear()
    os.umask(0o022)
    try:
        assert mod.main(["x"]) == 0
    finally:
        os.umask(old)
    assert "connect=" not in _conf(tmp) and stat.S_IMODE((tmp / "kervax-agent.conf").stat().st_mode) == 0o640
    assert created and all(mode & 0o077 == 0 for _, mode in created), created


def test_helper_script_rules():
    src = SCRIPT.read_text(encoding="utf-8")
    assert "\r" not in src and "/usr/local" not in src and "/lib65/kervax" in src
    when = re.search(r'^KERVAX_SETUP_WHEN="([^"]+)"', src, re.M).group(1)
    assert not set(when) & set("{}'\\"), when
    assert "/api/agent/gre-wanted" in when
    assert re.search(r"^KERVAX_SETUP_VERSION=0\.5  # ", src, re.M)
    # условие идет до set -e: подстановка в нем выполняется и при запуске самого скрипта
    assert src.index("KERVAX_SETUP_WHEN=") < src.index("set -euo pipefail")
    assert re.search(r"^KERVAX_SETUP_VERSION=[0-9.]+  # ", src, re.M)
    assert 'mv -f "$SYNC.new" "$SYNC"' in src
    assert 'chmod 0644 "$STATE_DIR/versions/gre-setup.ver"' in src
    assert "mtu" in src and "1476" not in _part("SYNC_EOF")  # mtu приходит от панели


# --- сторона хоста панели ---

# ip-заглушка: интерфейсы - файлы в каталоге, по одному на интерфейс (remote, local, адрес)
IP_STUB = r"""#!/bin/sh
D={d}
case "$*" in
  "-o route get "*) echo "$4 via 192.0.2.1 dev eth0 src 203.0.113.5 uid 0" ;;
  "-o tunnel show "*) [ -f "$D/$4" ] && echo "$4: gre/ip remote $(sed -n 1p "$D/$4") local $(sed -n 2p "$D/$4") ttl 64" ;;
  "tunnel add "*) printf '%s\n%s\n\n' "$9" "$7" > "$D/$3" ;;
  "link del "*) [ -f "$D/$3" ] || exit 1; rm -f "$D/$3" ;;
  "-o addr show dev "*) [ -f "$D/$5" ] && a=$(sed -n 3p "$D/$5") && [ -n "$a" ] && echo "9: $5    inet $a scope global $5" ;;
  "addr flush dev "*) [ -f "$D/$4" ] && sed -i 3d "$D/$4" && echo >> "$D/$4" ;;
  "addr add "*) [ -f "$D/$5" ] && { head -n 2 "$D/$5"; echo "$3"; } > "$D/x" && mv "$D/x" "$D/$5" ;;
  "link set "*) [ -f "$D/$3" ] ;;
  "-o -4 addr show") cat "$D/../host-addrs" 2>/dev/null ;;
  "-4 route show table all") cat "$D/../host-routes" 2>/dev/null ;;
  "-o link show") n=10; for f in "$D"/kvxg*; do [ -f "$f" ] && n=$((n+1)) && echo "$n: $(basename "$f")@NONE: <POINTOPOINT,NOARP,UP> mtu 1476"; done; echo "2: eth0: <UP> mtu 1500" ;;
esac
exit 0
"""


@pytest.mark.skipif(shutil.which("sh") is None, reason="нет sh")
def test_host_brings_up_only_its_own_tunnels_and_rules(tmp_path):
    bin_dir, ifs = tmp_path / "bin", tmp_path / "ifs"
    bin_dir.mkdir()
    ifs.mkdir()
    ufw_log = tmp_path / "ufw.log"
    (bin_dir / "ip").write_bytes(IP_STUB.replace("{d}", ifs.as_posix()).encode())
    (bin_dir / "ufw").write_bytes(f"""#!/bin/sh
case "$1" in status) echo "Status: active" ;; *) echo "$*" >> {ufw_log.as_posix()} ;; esac
""".encode())
    for name in ("logger", "flock"):
        (bin_dir / name).write_bytes(b"#!/bin/sh\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    (ifs / "eth0").write_text("")  # чужой интерфейс не трогается (он и не kvxg)
    lst = tmp_path / "gre_tunnels"
    env = dict(os.environ, PATH=f"{bin_dir.as_posix()}{os.pathsep}{os.environ['PATH']}",
               KERVAX_GRE_LIST=lst.as_posix(), KERVAX_GRE_STATE=(tmp_path / "state").as_posix(),
               KERVAX_GRE_LOCK=(tmp_path / "gre.lock").as_posix())

    def run():
        r = subprocess.run(["sh", HOST.as_posix()], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
        assert r.returncode == 0, r.stderr
        return (tmp_path / "gre_tunnels.applied").read_text().splitlines()

    # без заголовка - чужой или недописанный файл: ничего не трогаем
    lst.write_text("kvxg3 198.51.100.10 10.254.0.1/30 10.254.0.2\n")
    run_r = subprocess.run(["sh", HOST.as_posix()], capture_output=True, env=env, timeout=60)
    assert run_r.returncode == 0 and not (tmp_path / "gre_tunnels.applied").exists()

    lst.write_text("# kervax-gre v1\nkvxg3 198.51.100.10 10.254.0.1/30 10.254.0.2\n"
                   "kvxg4 198.51.100.11 10.254.0.5/30 10.254.0.6\nkvxg5 $(reboot) 10.254.0.9/30 x\n")
    applied = run()
    assert applied[0].startswith("# kervax-gre fw=ufw ts=")
    assert applied[1:] == ["kvxg3 198.51.100.10 203.0.113.5 ok", "kvxg4 198.51.100.11 203.0.113.5 ok"]
    assert (ifs / "kvxg3").read_text().split("\n")[:3] == ["198.51.100.10", "203.0.113.5", "10.254.0.1/30"]
    log = ufw_log.read_text().splitlines()
    assert "allow proto gre from 198.51.100.10 to any comment kervax-gre" in log
    assert "allow in on kvxg3 proto tcp to any port 80,443 comment kervax-gre" in log
    assert "route allow in on kvxg3 proto tcp to any port 80,443 comment kervax-gre" in log

    # повторный прогон ничего не добавляет
    ufw_log.write_text("")
    run()
    assert ufw_log.read_text() == ""

    # сервер выключили - его интерфейс и правила уходят, остальное на месте
    lst.write_text("# kervax-gre v1\nkvxg4 198.51.100.11 10.254.0.5/30 10.254.0.6\n")
    applied = run()
    assert applied[1:] == ["kvxg4 198.51.100.11 203.0.113.5 ok"]
    assert not (ifs / "kvxg3").exists() and (ifs / "kvxg4").exists() and (ifs / "eth0").exists()
    log = ufw_log.read_text().splitlines()
    assert "delete allow proto gre from 198.51.100.10 to any" in log
    assert "delete allow in on kvxg3 proto tcp to any port 80,443" in log
    assert "route delete allow in on kvxg3 proto tcp to any port 80,443" in log
    assert not any("198.51.100.11" in x or "kvxg4" in x for x in log)

    # пустой список с заголовком - выключили всех
    lst.write_text("# kervax-gre v1\n")
    assert run()[1:] == []
    assert not (ifs / "kvxg4").exists()


@pytest.mark.skipif(shutil.which("sh") is None, reason="нет sh")
def test_host_takes_only_a_30_of_the_pool_that_overlaps_nothing_of_the_host(tmp_path):
    """The list is the panel container's file: a /30 outside the pool or over a network the host
    already has is not brought up, and a tunnel of it left from before goes away."""
    bin_dir, ifs = tmp_path / "bin", tmp_path / "ifs"
    bin_dir.mkdir()
    ifs.mkdir()
    (bin_dir / "ip").write_bytes(IP_STUB.replace("{d}", ifs.as_posix()).encode())
    (bin_dir / "ufw").write_bytes(b"#!/bin/sh\ncase \"$1\" in status) echo \"Status: active\" ;; esac\n")
    for name in ("logger", "flock"):
        (bin_dir / name).write_bytes(b"#!/bin/sh\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    (tmp_path / "host-addrs").write_text("2: eth0    inet 192.168.77.10/24 brd 192.168.77.255 scope global eth0\n"
                                         "9: kvxg3    inet 10.254.0.1/30 scope global kvxg3\n")
    (tmp_path / "host-routes").write_text("default via 192.168.77.1 dev eth0\n10.254.1.0/24 via 192.168.77.7 dev eth0\n"
                                          "10.254.0.0/30 dev kvxg3 proto kernel scope link src 10.254.0.1\n")
    (ifs / "kvxg6").write_text("198.51.100.12\n203.0.113.5\n192.168.77.1/30\n")   # left from before
    lst = tmp_path / "gre_tunnels"
    lst.write_text("# kervax-gre v1\nkvxg3 198.51.100.10 10.254.0.1/30 10.254.0.2\n"
                   "kvxg6 198.51.100.12 192.168.77.1/30 192.168.77.2\n"
                   "kvxg7 198.51.100.13 10.254.1.1/30 10.254.1.2\n"
                   "kvxg8 198.51.100.14 10.254.0.9/30 10.254.0.9\n"
                   "kvxg9 198.51.100.15 10.254.0.12/30 10.254.0.13\n")
    env = dict(os.environ, PATH=f"{bin_dir.as_posix()}{os.pathsep}{os.environ['PATH']}",
               KERVAX_GRE_LIST=lst.as_posix(), KERVAX_GRE_STATE=(tmp_path / "state").as_posix(),
               KERVAX_GRE_LOCK=(tmp_path / "gre.lock").as_posix())
    r = subprocess.run(["sh", HOST.as_posix()], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    assert r.returncode == 0, r.stderr
    applied = (tmp_path / "gre_tunnels.applied").read_text().splitlines()[1:]
    assert applied == [
        "kvxg3 198.51.100.10 203.0.113.5 ok",
        "kvxg6 198.51.100.12 - err the tunnel network is outside the GRE pool 10.254.0.0/16",
        "kvxg7 198.51.100.13 - err the tunnel network overlaps 10.254.1.0/24 of this host",
        "kvxg8 198.51.100.14 - err the tunnel addresses are not two hosts of its /30",
        "kvxg9 198.51.100.15 - err the tunnel addresses are not two hosts of its /30"], applied
    assert sorted(p.name for p in ifs.iterdir()) == ["kvxg3"]
    # a cloud's private network and an OpenVPN redirect-gateway are wider than the pool: a running
    # tunnel stays as it is (the first 0.5 took it down with its rules and cut its node off)
    (tmp_path / "host-addrs").write_text("2: eth0    inet 203.0.113.5/24 scope global eth0\n"
                                         "3: ens10    inet 10.0.0.3/32 scope global dynamic ens10\n"
                                         "4: tun0    inet 10.8.0.6/24 scope global tun0\n"
                                         "9: kvxg3    inet 10.254.0.1/30 scope global kvxg3\n")
    (tmp_path / "host-routes").write_text("default via 203.0.113.1 dev eth0\n10.0.0.0/8 via 10.0.0.1 dev ens10\n"
                                          "0.0.0.0/1 via 10.8.0.1 dev tun0\n128.0.0.0/1 via 10.8.0.1 dev tun0\n"
                                          "10.8.0.0/24 dev tun0 proto kernel scope link src 10.8.0.6\n"
                                          "10.254.0.0/30 dev kvxg3 proto kernel scope link src 10.254.0.1\n")
    (ifs / "kvxg3").write_text("198.51.100.10\n203.0.113.5\n10.254.0.1/30\nuntouched\n")
    lst.write_text("# kervax-gre v1\nkvxg3 198.51.100.10 10.254.0.1/30 10.254.0.2\n"
                   "kvxg4 198.51.100.11 10.254.0.5/30 10.254.0.6\n")
    r = subprocess.run(["sh", HOST.as_posix()], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "gre_tunnels.applied").read_text().splitlines()[1:] == [
        "kvxg3 198.51.100.10 203.0.113.5 ok", "kvxg4 198.51.100.11 203.0.113.5 ok"]
    assert (ifs / "kvxg3").read_text().splitlines()[3] == "untouched" and (ifs / "kvxg4").exists()
    # a route of the pool's size or narrower still is a conflict
    (tmp_path / "host-routes").write_text((tmp_path / "host-routes").read_text() + "10.254.0.4/30 via 10.0.0.1 dev ens10\n")
    r = subprocess.run(["sh", HOST.as_posix()], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    assert (tmp_path / "gre_tunnels.applied").read_text().splitlines()[2] == \
        "kvxg4 198.51.100.11 - err the tunnel network overlaps 10.254.0.4/30 of this host"
    assert not (ifs / "kvxg4").exists() and (ifs / "kvxg3").read_text().splitlines()[3] == "untouched"
    # the pool of a panel with KERVAX_GRE_POOL of its own is the host's setting
    lst.write_text("# kervax-gre v1\nkvxg6 198.51.100.12 10.99.0.1/30 10.99.0.2\n")
    r = subprocess.run(["sh", HOST.as_posix()], capture_output=True, text=True, encoding="utf-8", timeout=60,
                       env=dict(env, KERVAX_GRE_POOL="10.99.0.0/16"))
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "gre_tunnels.applied").read_text().splitlines()[1:] == ["kvxg6 198.51.100.12 203.0.113.5 ok"]
