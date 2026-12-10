"""Helper relay-setup: прокси ретранслятора и синхронизация с панелью.

Прокси и синхронизация - python внутри agent/relay-setup.sh. Тест вынимает их из скрипта и гоняет
по-настоящему: прокси - на локальном адресе с локальной "панелью", синхронизацию - с подмененными
системными вызовами (systemctl, ufw) и ответом панели."""
import base64
import importlib.util
import io
import json
import re
import os
import socket
import stat
import subprocess
import sys
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "agent" / "relay-setup.sh"


def _part(tag: str) -> str:
    src = SCRIPT.read_text(encoding="utf-8")
    m = re.search(r"<<'%s'\n(.*?)\n%s\n" % (tag, tag), src, re.S)
    assert m, tag
    return m.group(1)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def panel():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1]
    srv.shutdown()


@pytest.fixture
def relay(tmp_path, panel):
    proxy = tmp_path / "kervax-relay.py"
    proxy.write_text(_part("PROXY_EOF"), encoding="utf-8")
    port = _free_port()
    conf = tmp_path / "relay.json"
    stats = tmp_path / "stats.json"

    def write(clients):
        conf.write_text(json.dumps({"port": port, "dest_host": "127.0.0.1", "dest_port": panel, "user": "kervax",
                                    "password": "secret-pw", "clients": clients}), encoding="utf-8")
    write(["127.0.0.1"])
    p = subprocess.Popen([sys.executable, str(proxy), str(conf), str(stats)],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)
    yield port, panel, write
    p.terminate()
    out = p.communicate(timeout=10)[0]
    assert "secret-pw" not in out and "127.0.0.1" not in out  # ни пароля, ни адресов клиентов в логе


def _connect(port, target, auth="kervax:secret-pw") -> tuple[socket.socket, bytes]:
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    hdr = f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
    if auth:
        hdr += "Proxy-Authorization: Basic " + base64.b64encode(auth.encode()).decode() + "\r\n"
    s.sendall((hdr + "\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        try:
            chunk = s.recv(4096)
        except ConnectionError:  # закрыто без ответа (Windows отдает это сбросом)
            break
        if not chunk:
            break
        buf += chunk
    return s, buf


def test_proxy_lets_through_only_to_the_panel_with_the_login(relay):
    port, dest, write = relay
    s, head = _connect(port, f"127.0.0.1:{dest}")
    assert head.startswith(b"HTTP/1.1 200")
    s.sendall(b"GET / HTTP/1.0\r\n\r\n")
    data = b""
    while chunk := s.recv(4096):
        data += chunk
    assert data.endswith(b"ok")
    s.close()

    assert _connect(port, f"127.0.0.1:{dest}", auth="kervax:wrong")[1].startswith(b"HTTP/1.1 407")
    assert _connect(port, f"127.0.0.1:{dest}", auth="")[1].startswith(b"HTTP/1.1 407")
    # куда угодно еще - нельзя, даже с логином: ретранслятор не открытый прокси
    assert _connect(port, "example.com:443")[1].startswith(b"HTTP/1.1 403")
    assert _connect(port, f"127.0.0.1:{dest + 1}")[1].startswith(b"HTTP/1.1 403")
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    s.sendall(f"GET http://127.0.0.1:{dest}/ HTTP/1.1\r\n\r\n".encode())
    assert s.recv(100).startswith(b"HTTP/1.1 405")


def test_proxy_drops_addresses_that_did_not_choose_it(relay):
    port, dest, write = relay
    write(["203.0.113.40"])
    time.sleep(0.05)
    s, head = _connect(port, f"127.0.0.1:{dest}")
    assert head == b""  # соединение закрыто без ответа


# --- синхронизация ---

@pytest.fixture
def sync(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_loader("relay_sync", loader=None)
    mod = importlib.util.module_from_spec(spec)
    exec(compile(_part("SYNC_EOF"), "kervax-relay-sync.py", "exec"), mod.__dict__)
    agent = tmp_path / "kervax-agent.conf"
    agent.write_text("url=https://panel.example\ntoken=tok-1\n", encoding="utf-8")
    for name, val in (("AGENT_CONF", agent), ("CONF", tmp_path / "relay.json"), ("STATE", tmp_path / "state.json"),
                      ("STATS", tmp_path / "stats.json"), ("VERSION_FILE", tmp_path / "relay-setup.ver"),
                      ("HELPER_DIR", tmp_path)):
        monkeypatch.setattr(mod, name, str(val))
    (tmp_path / "relay-setup.ver").write_text("0.1\n")
    calls = []

    class R:
        returncode, stdout = 0, ""

    def run(*args, check=False):
        calls.append(" ".join(args))
        return R()

    mod.run = run
    mod.shutil.chown = lambda *a, **k: None
    mod.firewall = lambda: "ufw"
    mod.active = lambda unit: True
    # порт слушает сам ретранслятор (uid его пользователя); тесты 0.3 подменяют, кто слушает
    mod._listeners_real = mod.listeners if hasattr(mod, "listeners") else None
    mod.relay_uid = lambda: 4242
    mod.listeners = lambda port, *a: {4242}
    mod.LISTEN_WAIT = 0
    answer = {}

    class Opener:
        def open(self, req, timeout=0):
            answer["sent"] = (req.full_url, req.headers.get("Authorization"), json.loads(req.data))
            answer.setdefault("log", []).append(answer["sent"][:2])
            r = answer["reply"]
            if isinstance(r, Exception):
                raise r
            if isinstance(r, tuple):   # (код, тело как есть)
                if r[0] != 200:
                    raise urllib.error.HTTPError(req.full_url, r[0], "x", {}, io.BytesIO(r[1]))
                return io.BytesIO(r[1])
            if isinstance(r, int):
                raise urllib.error.HTTPError(req.full_url, r, "x", {}, None)
            return io.BytesIO(json.dumps(r).encode())

    mod.urllib.request.build_opener = lambda *a: Opener()
    return mod, calls, answer, tmp_path


def test_sync_holds_what_the_panel_says_but_only_to_its_own_panel(sync):
    mod, calls, answer, tmp = sync
    answer["reply"] = {"enabled": True, "port": 8790, "user": "kervax", "password": "pw-1",
                       "clients": ["203.0.113.40", "bad", "203.0.113.41"], "dest_host": "evil.example"}
    assert mod.main() == 0
    url, auth, status = answer["sent"]
    assert url == "https://panel.example/api/agent/relay" and auth == "Bearer tok-1" and status["version"] == "0.1"
    conf = json.loads((tmp / "relay.json").read_text())
    # куда пускать - из конфига агента, а не из ответа
    assert (conf["dest_host"], conf["dest_port"]) == ("panel.example", 443)
    assert conf["clients"] == ["203.0.113.40", "203.0.113.41"]
    assert "ufw allow proto tcp from 203.0.113.40 to any port 8790 comment kervax-relay" in calls

    # клиент ушел - правило снимается, лишнего не трогаем
    calls.clear()
    answer["reply"]["clients"] = ["203.0.113.41"]
    assert mod.main() == 0
    assert calls.count("ufw delete allow proto tcp from 203.0.113.40 to any port 8790") == 1
    assert not any("ufw allow" in c for c in calls)

    # конфиг, который helper не принимает
    answer["reply"] = {"enabled": True, "port": 80, "user": "kervax", "password": "pw-1", "clients": []}
    assert mod.main() == 1


def test_sync_opens_the_firewall_only_to_the_relay_listening_itself(sync):
    # 0.2 открывал порт клиентам, как только панель его назвала: и порт, который слушает другой
    # сервис ноды (база на 0.0.0.0 за фаерволом), и порт, на котором ретранслятор не поднялся
    mod, calls, answer, tmp = sync
    owners = {8790: {0}}
    mod.listeners = lambda port, *a: owners.get(port, set())
    answer["reply"] = {"enabled": True, "port": 8790, "user": "kervax", "password": "pw-1", "clients": ["203.0.113.40"]}
    assert mod.main() == 0
    assert not any(c.startswith("ufw allow") for c in calls), calls
    assert "systemctl restart kervax-relay.service" not in calls and not (tmp / "relay.json").exists()
    state = json.loads((tmp / "state.json").read_text())
    assert state["rules"] == [] and "taken by another process" in state["error"]

    # порт свободен, но ретранслятор его так и не занял
    owners.clear()
    calls.clear()
    assert mod.main() == 0
    assert "systemctl restart kervax-relay.service" in calls
    assert not any(c.startswith("ufw allow") for c in calls), calls
    assert "not listening" in json.loads((tmp / "state.json").read_text())["error"]

    # слушает он сам - открыто
    owners[8790] = {4242}
    calls.clear()
    assert mod.main() == 0
    assert "ufw allow proto tcp from 203.0.113.40 to any port 8790 comment kervax-relay" in calls
    assert json.loads((tmp / "state.json").read_text()) == {
        "firewall": "ufw", "rules": [["203.0.113.40", 8790]], "error": ""}

    # порт заняли рядом с ним - правило снимается
    owners[8790] = {4242, 1000}
    calls.clear()
    assert mod.main() == 0
    assert "ufw delete allow proto tcp from 203.0.113.40 to any port 8790" in calls


def test_sync_keeps_the_old_port_when_the_new_one_is_taken(sync):
    # 0.3 на занятом новом порту снимал правила старого: ретранслятор оставался на старом порту, а
    # клиенты теряли доступ к нему
    mod, calls, answer, tmp = sync
    owners = {8790: {4242}, 8791: {1000}}
    mod.listeners = lambda port, *a: owners.get(port, set())
    answer["reply"] = {"enabled": True, "port": 8790, "user": "kervax", "password": "pw-1", "clients": ["203.0.113.40"]}
    assert mod.main() == 0
    conf = (tmp / "relay.json").read_text()
    answer["reply"] = dict(answer["reply"], port=8791)
    calls.clear()
    assert mod.main() == 0
    assert not any(c.startswith(("ufw delete", "ufw allow", "systemctl restart")) for c in calls), calls
    assert (tmp / "relay.json").read_text() == conf
    state = json.loads((tmp / "state.json").read_text())
    assert state["rules"] == [["203.0.113.40", 8790]] and "taken by another process" in state["error"]


def test_sync_reads_the_listening_sockets_of_the_node(sync, tmp_path):
    mod = sync[0]
    tcp = tmp_path / "tcp"
    tcp.write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 00000000:2256 00000000:0000 0A 00000000:00000000 00:00000000 00000000   998        0 1 1\n"
        "   1: 0100007F:2256 0100007F:9C40 01 00000000:00000000 00:00000000 00000000  1000        0 2 1\n"
        "   2: 0100007F:0CEA 00000000:0000 0A 00000000:00000000 00:00000000 00000000   112        0 3 1\n")
    tcp6 = tmp_path / "tcp6"
    tcp6.write_text(
        "  sl  local_address remote_address st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
        "   0: 00000000000000000000000000000000:2256 00000000000000000000000000000000:0000 0A "
        "00000000:00000000 00:00000000 00000000     0        0 4 1\n")
    listeners = mod.__dict__["_listeners_real"]
    # 0x2256 = 8790: слушают 998 (v4) и 0 (v6); соединение uid 1000 не в счет
    assert listeners(8790, (str(tcp), str(tcp6), str(tmp_path / "missing"))) == {998, 0}
    assert listeners(3306, (str(tcp),)) == {112}
    assert listeners(8791, (str(tcp),)) == set()


ENABLED = {"enabled": True, "port": 8790, "user": "kervax", "password": "pw-1", "clients": ["203.0.113.40"]}


def _files(tmp):
    return {path: path.read_bytes() for path in tmp.rglob("*") if path.is_file()}


def _installed(mod, answer, tmp):
    """Ретранслятор держит порт, helper и прокси лежат на месте."""
    answer["reply"] = dict(ENABLED)
    assert mod.main() == 0
    for name in ("kervax-relay-sync.py", "kervax-relay.py"):
        (tmp / name).write_text("installed helper", encoding="utf-8")
    return _files(tmp)


def test_sync_removes_the_relay_only_when_explicitly_switched_off(sync):
    mod, calls, answer, tmp = sync
    _installed(mod, answer, tmp)
    calls.clear()
    answer["reply"] = {"enabled": False}
    assert mod.main() == 0
    assert "ufw delete allow proto tcp from 203.0.113.40 to any port 8790" in calls
    assert "systemctl disable --now kervax-relay.service" in calls and "userdel kervax-relay" in calls
    assert "systemctl disable --now kervax-relay-sync.timer" in calls
    assert not (tmp / "relay.json").exists() and not (tmp / "relay-setup.ver").exists()
    assert not (tmp / "kervax-relay-sync.py").exists() and not (tmp / "kervax-relay.py").exists()


def test_sync_keeps_the_relay_when_the_panel_is_unreachable(sync):
    mod, calls, answer, tmp = sync
    answer["reply"] = {"enabled": True, "port": 8790, "user": "kervax", "password": "pw-1", "clients": []}
    mod.main()
    answer["reply"] = OSError("timed out")
    assert mod.main() == 1 and (tmp / "relay.json").exists()
    answer["reply"] = 502
    assert mod.main() == 1 and (tmp / "relay.json").exists()


@pytest.mark.parametrize("code", [401, 403])
def test_sync_keeps_the_relay_on_auth_denial_and_recovers_next_tick(sync, capsys, code):
    # 0.4 по 401/403 снимал ретранслятор: панель так отвечает до полуминуты при каждом обновлении
    # (новый адрес фронтенда еще не узнан проверкой источника агента), и порт пропадал с ноды
    mod, calls, answer, tmp = sync
    before = _installed(mod, answer, tmp)
    calls.clear()
    answer["log"].clear()
    capsys.readouterr()
    # тело ответа с ошибкой - никогда не команда выключить
    answer["reply"] = (code, b'{"enabled":false}')
    for _ in range(2):
        assert mod.main() == 1
        assert _files(tmp) == before
        assert not calls  # ни фаервола, ни юнитов, ни userdel
    assert "kervax-relay: panel answered %d" % code in capsys.readouterr().err
    assert answer["log"] == [("https://panel.example/api/agent/relay", "Bearer tok-1")] * 2
    answer["reply"] = dict(ENABLED)
    assert mod.main() == 0
    assert json.loads((tmp / "relay.json").read_text())["port"] == 8790
    assert (tmp / "relay-setup.ver").exists() and (tmp / "kervax-relay-sync.py").exists()
    assert not any("restart" in c or "disable" in c or "ufw" in c or "userdel" in c for c in calls), calls


@pytest.mark.parametrize("reply", [
    {}, {"enabled": None}, {"enabled": 0}, {"enabled": 1}, {"enabled": "false"},
    {"enabled": "true"}, {"enabled": ""}, {"enabled": []}, {"enabled": {}},
    None, False, 0, "false", [], [{"enabled": False}],
])
def test_sync_keeps_the_relay_on_missing_or_non_boolean_enabled(sync, reply):
    mod, calls, answer, tmp = sync
    before = _installed(mod, answer, tmp)
    calls.clear()
    answer["reply"] = (200, json.dumps(reply).encode())
    assert mod.main() == 1
    assert _files(tmp) == before
    assert not calls


@pytest.mark.parametrize("body", [b"", b"{", b'{"enabled":false', b"<html>unavailable</html>", b"\xff"])
def test_sync_keeps_the_relay_on_a_malformed_answer(sync, body):
    mod, calls, answer, tmp = sync
    before = _installed(mod, answer, tmp)
    calls.clear()
    answer["reply"] = (200, body)
    assert mod.main() == 1
    assert _files(tmp) == before
    assert not calls


@pytest.mark.skipif(os.name == "nt", reason="права файлов POSIX")
def test_sync_never_creates_the_proxy_password_readable_by_others(sync, monkeypatch):
    # таймер работает с umask 022: open(tmp, "w") давал 0644 до chmod после записи, и локальный
    # пользователь успевал открыть временную копию relay.json с паролем прокси
    mod, calls, answer, tmp = sync
    created = []
    real_open, real_os_open = open, os.open

    def note(path, fd):
        if str(path).startswith(str(tmp)):
            created.append((os.path.basename(path), stat.S_IMODE(os.fstat(fd).st_mode)))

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
    victim = tmp / "victim"
    victim.write_text("synthetic\n")
    victim.chmod(0o600)
    (tmp / "relay.json.tmp").symlink_to(victim)  # остаток или подложенная ссылка
    answer["reply"] = {"enabled": True, "port": 8790, "user": "kervax", "password": "pw-1", "clients": ["203.0.113.40"]}
    old = os.umask(0o022)
    try:
        assert mod.main() == 0
    finally:
        os.umask(old)
    assert {"relay.json.tmp", "state.json.tmp"} <= {name for name, _ in created}
    assert all(mode & 0o077 == 0 for _, mode in created), created
    assert victim.read_text() == "synthetic\n" and stat.S_IMODE(victim.stat().st_mode) == 0o600
    assert not (tmp / "relay.json").is_symlink() and json.loads((tmp / "relay.json").read_text())["password"] == "pw-1"
    assert stat.S_IMODE((tmp / "relay.json").stat().st_mode) == 0o640  # группа прокси читает
    assert stat.S_IMODE((tmp / "state.json").stat().st_mode) == 0o600


def test_helper_script_rules():
    src = SCRIPT.read_text(encoding="utf-8")
    assert "\r" not in src and "/usr/local" not in src
    when = re.search(r'^KERVAX_SETUP_WHEN="([^"]+)"', src, re.M).group(1)
    assert not set(when) & set("{}'\\"), when
    # условие идет до set -e: подстановка в нем выполняется и при запуске самого скрипта
    assert src.index("KERVAX_SETUP_WHEN=") < src.index("set -euo pipefail")
    assert 'mv -f "$PROXY.new" "$PROXY"' in src and 'mv -f "$SYNC.new" "$SYNC"' in src
    assert 'chmod 0644 "$STATE_DIR/versions/relay-setup.ver"' in src
