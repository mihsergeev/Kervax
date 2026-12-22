"""Значения из отчета ноды в командах от root вне compose: порты SSH, файлы ключей учеток, база и юнит
PostgreSQL, имена Kubernetes. Отчет пишет агент без root, команду админ копирует в свой shell: чужое
значение не должно дать ни своей команды, ни записи от root по чужому пути."""
import json
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import access_audit, collector, compose_cmd, db_health, open_ports, ssh_audit
from app.models import Server
from tests.root_sh import run

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
EVIL = ["x\nid", "x;id", "$(id)", "`id`", "x' id '", "-x", "--privileged", "/tmp/x", "x y", "x\u202ey"]


# -- SSH: порты и ключ --
@pytest.mark.parametrize("bad", ["22'; id > /root/x; echo '", "22\n", "0", "65536", "-22", "2²", "22 23", True, None, [22], 22.5])
def test_ssh_port_is_a_number(bad):
    srv = SimpleNamespace(last_report={"os": "Ubuntu 24.04", "extras": {"changes": {"ssh": {"ports": [bad, 2221, "22"]}}}},
                          changes={}, alert_mutes=[], exposure=None)
    ssh = ssh_audit.block(srv.last_report)
    assert ssh["ports"] == [2221, 22]
    # и там, где блок берут не через block()
    raw = srv.last_report["extras"]["changes"]["ssh"]
    guard = next(x for x in ssh_audit.password_fix(srv, raw, NOW) if x["id"] == "ssh_guard")
    assert guard["arg"] == "2221,22" and "port = 2221,22\\n" in guard["cmd"]
    # одни негодные порты - как будто блока нет
    assert ssh_audit.block({"extras": {"changes": {"ssh": {"ports": [bad]}}}}) is None
    assert ssh_audit.block({"extras": {"changes": {"ssh": {"ports": "22"}}}}) is None


@pytest.mark.parametrize("bad", ["²", "9" * 5000, None])
async def test_ssh_port_does_not_break_the_outside_check(monkeypatch, bad):
    """int() от такого порта ронял бы проверку портов этой ноды снаружи"""
    srv = Server(id=1, name="n1", last_report={"extras": {"changes": {"ssh": {"ports": [bad, 2221]}}}}, exposure={})
    monkeypatch.setattr(open_ports, "targets", lambda srv: ([], {}))
    out = await open_ports.scan_server(srv, None, "", NOW)
    assert out["ts"] == NOW.isoformat()


def test_key_is_added_by_the_account_itself():
    cmd = ssh_audit._add_key("deploy")
    assert "chown" not in cmd and "tee" not in cmd and "\nu=deploy\n" in cmd and '| runuser -u "$u" -- sh -c ' in cmd
    assert all(ssh_audit._add_key(x) is None for x in [*EVIL, "bob\n"])


# -- учетки: файлы ключей --
def _acc(files, uid=1000):
    a = {"name": "bob" if uid else "toor", "uid": uid, "pw": "L"}
    return {s["id"]: s.get("cmd", "") for s in access_audit.disable_fix(a, files, False, False)}


def test_key_paths_of_the_report_never_reach_the_command():
    for path in ("/etc/shadow", "/home/kervax/x", "/x\nid", "/x'; id; '"):
        assert _acc([path]) == _acc(["/home/bob/.ssh/authorized_keys"])


def _home(tmp_path, *names):
    d = tmp_path / "stack" / ".ssh"
    d.mkdir(parents=True)
    for n in names:
        (d / n).write_bytes(n.encode())
    return d


def test_account_renames_its_own_keys_and_back(tmp_path):
    """Каталог учетки: переименовывает она сама (runuser), а не root. Список файлов - из sshd"""
    d = _home(tmp_path, "authorized_keys", "authorized_keys2", "id_ed25519")
    st = _acc(["/any"])
    own = {"OWN_PATH": "*/stack*", "OWNED": "1000 1000 drwx------ bob bob"}
    run(tmp_path, st["acc_off"], **own)
    assert sorted(x.name for x in d.iterdir()) == ["authorized_keys.disabled", "authorized_keys2.disabled", "id_ed25519"]
    log = (tmp_path / "log").read_text(encoding="utf-8").split("\n")
    assert log[:3] == ["usermod -e 1 bob", "runuser bob: mv", "runuser bob: mv"]
    run(tmp_path, st["acc_undo"], USERMOD="3", **own)  # -U отказал - ключи все равно на месте
    assert sorted(x.name for x in d.iterdir()) == ["authorized_keys", "authorized_keys2", "id_ed25519"]
    # свой AuthorizedKeysFile: %h, %u, %U и %%
    (d / "k-bob-1000%").write_bytes(b"k")
    out = run(tmp_path, st["acc_off"], KEYS="none .ssh/nope %h/.ssh/k-%u-%U%%", **own)
    assert (d / "k-bob-1000%.disabled").exists() and (d / "authorized_keys").exists() and any("k-bob-1000% -> " in x for x in out)
    assert out[0] == "сделано: учетка заблокирована" and out[-1] == "готово: рабочих файлов ключей у учетки не осталось"
    # ключей нет - сказать; блокировка не прошла - ключи не трогать
    assert run(tmp_path, st["acc_off"], KEYS=".ssh/nope", **own)[-1] == access_audit.NO_KEYS
    run(tmp_path, st["acc_off"], USERMOD="3", **own)
    assert (d / "authorized_keys").exists()


def test_root_renames_only_where_nobody_else_can_write(tmp_path):
    d = _home(tmp_path, "authorized_keys")
    toor = _acc(["/any"], uid=0)["acc_root_keys"]
    # второй root с каталогом чужого пользователя: runuser был бы тем же root, поэтому стоп
    for owned in ("1000 1000 drwx------ bob bob", "0 0 drwxrwxr-x root root", "0 0 drwxrwxrwt root root"):
        out = run(tmp_path, toor, ACC_UID="0", OWN_PATH="*/stack*", OWNED=owned)
        assert out[-2] == access_audit.STOP_KEYS and out[-1].endswith("/.ssh/authorized_keys") and (d / "authorized_keys").exists(), owned
    # все каталоги только root - переименовывает root
    (tmp_path / "log").write_bytes(b"")
    run(tmp_path, toor, ACC_UID="0")
    assert (d / "authorized_keys.disabled").exists() and "runuser" not in (tmp_path / "log").read_text(encoding="utf-8")


def test_root_does_not_follow_a_symlinked_key_directory(tmp_path):
    """~/.ssh - симлинк в чужой каталог: сам каталог root-овый, но путь ведет через симлинк"""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "authorized_keys").write_bytes(b"k")
    (tmp_path / "stack").mkdir()
    try:
        (tmp_path / "stack" / ".ssh").symlink_to(victim, target_is_directory=True)
    except OSError:
        pytest.skip("симлинки недоступны")
    assert run(tmp_path, _acc(["/any"], uid=0)["acc_root_keys"], ACC_UID="0")[-2] == access_audit.STOP_KEYS
    assert (victim / "authorized_keys").exists()
    # у обычной учетки - от ее имени: чужой каталог ее не пустит
    run(tmp_path, _acc(["/any"])["acc_off"])
    assert "runuser bob: mv" in (tmp_path / "log").read_text(encoding="utf-8")


# -- PostgreSQL --
CF = {"role": "app", "su": "on", "spl_src": "command line", "spl": "timescaledb", "cproj": "app", "csvc": "db",
      "cfiles": "/srv/app/compose.yml", "cdir": "/srv/app"}


def _pg(container="app-db-1", dbs=("postgres",), **cf):
    x = {"engine": "pg", "container": container, "load": {"pss": "off"}, "cfg": CF | cf}
    rep = {"db_stats": [{"engine": "pg", "container": container, "dbs": [{"name": d} for d in dbs], "users": ["app"]}]}
    return db_health.pgss_fix(x, rep)


@pytest.mark.parametrize("field", ["cproj", "csvc", "cdir", "cfiles"])
def test_pg_compose_labels_are_checked(field):
    for bad in EVIL:
        v = {"cdir": f"/srv/{bad}\nid", "cfiles": f"/srv/app/{bad}\n.yml"}.get(field, bad)
        fix = _pg(**{field: v})
        assert [s["id"] for s in fix] == ["pgss_create", "pgss_unsafe", "pgss_check"], bad
        assert not any(v.strip() in s["cmd"] for s in fix) and "sed" not in str(fix), bad


def test_pg_container_pod_unit_and_database_names():
    for bad in EVIL:
        assert _pg(container=bad) == [{"id": "pgss_unsafe"}], bad
        assert _pg(container=f"ns/{bad}", rt="pod") == [{"id": "pgss_unsafe"}], bad
        assert _pg(container="ns/pg-0", rt="pod", kc=bad) == [{"id": "pgss_unsafe"}], bad
        steps = _pg(container="", spl_src="default", unit=bad)
        assert next(s for s in steps if s["id"] == "pgss_restart_host")["cmd"] == "sudo systemctl restart postgresql"
    assert len(_pg(container="ns/pg-0", rt="pod", kc="pg", spl_src="default")) == 5
    # "база" со строкой подключения увела бы psql на чужой сервер
    for bad in ("host=192.0.2.1 user=x", "postgresql://192.0.2.1/x", "-c", "x\ny"):
        assert " -d shop " in _pg(dbs=(bad, "shop"))[0]["cmd"]


def test_pg_shared_directory_is_checked_on_the_node(tmp_path):
    (tmp_path / "stack").mkdir()
    y = tmp_path / "stack" / "compose.yml"
    y.write_bytes(b"services:\n  db:\n    command: -c shared_preload_libraries=timescaledb\n")
    cmd = {s["id"]: s["cmd"] for s in _pg(cproj="stack", cdir="/app/stack", cfiles="/app/stack/compose.yml")}
    lab = {"L_SERVICE": "db", "L_FILES": "/app/stack/compose.yml"}
    assert "СТОП: метки" in run(tmp_path, cmd["pgss_compose"], **lab | {"L_DIR": "/app/other"})[-1]
    assert compose_cmd.STOP_OWNER in run(tmp_path, cmd["pgss_compose"], OWN_PATH="*/stack", OWNED="999 999 drwxr-xr-x kervax kervax", **lab)
    assert b"pg_stat" not in y.read_bytes()
    assert run(tmp_path, cmd["pgss_compose"], **lab)[-1] == "pg_stat_statements добавлен"
    assert b"=timescaledb,pg_stat_statements\n" in y.read_bytes()
    run(tmp_path, cmd["pgss_undo_compose"], **lab)
    assert b"pg_stat" not in y.read_bytes()


# -- Kubernetes --
def test_flux_hint_takes_only_kubernetes_names():
    def text(where):
        return str(collector.flux_state({"flux": [{"ready": False, "reason": "HealthCheckFailed", "kind": "Kustomization", "where": where}]}))
    assert "kubectl -n apps describe kustomization web" in text("apps/web")
    for bad in ("x;id", "$(id)", "-x", "a b"):
        assert f"-n {bad}" not in text(f"{bad}/web") and f"kustomization {bad}" not in text(f"apps/{bad}")


# -- команды, которые собирает фронт --
FRONT = Path(__file__).resolve().parents[2] / "frontend"


def test_front_commands_use_name_lists():
    if not (FRONT / "src").is_dir():
        pytest.skip("нет исходников фронта")
    src = {n: (FRONT / "src" / n).read_text(encoding="utf-8") for n in ("VulnsCard.tsx", "KubeRestarts.tsx", "DockerPage.tsx", "shell.ts")}
    assert ".filter((p) => DEB_PKG_RE.test(p))" in src["VulnsCard.tsx"]
    assert ".every((x) => KUBE_NAME_RE.test(x))" in src["KubeRestarts.tsx"] and "named ? <CopyCmd" in src["KubeRestarts.tsx"]
    assert "!x.autorm && CONTAINER_RE.test(x.name)" in src["DockerPage.tsx"]
    node = shutil.which("node")
    if not node:
        pytest.skip("нет node")
    pkg = re.search(r"DEB_PKG_RE = (/.*/)\n", src["shell.ts"]).group(1)
    names = ["libstdc++6", "openssl", "libc6:amd64", "g++", "-oDPkg::Pre-Invoke::=id", "openssh-server-", "bash=1", "./x.deb", "x y"]
    out = subprocess.run([node, "-e", f"console.log(JSON.stringify({json.dumps(names)}.filter((x) => {pkg}.test(x))))"],
                         capture_output=True, text=True, timeout=60, check=True).stdout
    assert json.loads(out) == names[:4]


def test_match_user_keys_are_disabled_too(tmp_path):
    """Match User root со своим AuthorizedKeysFile: общий ответ sshd -T его не показывает, и шаг писал успех
    при рабочем ключе. Путь с %u - только этой учетки, без него файл может быть и чужим."""
    d = _home(tmp_path, "authorized_keys", "toor-extra")
    toor = _acc(["/any"], uid=0)["acc_root_keys"]
    out = run(tmp_path, toor, ACC_UID="0", KEYS_C="/app/stack/.ssh/%u-extra")
    assert sorted(x.name for x in d.iterdir()) == ["authorized_keys.disabled", "toor-extra.disabled"]
    assert out[-1] == "готово: рабочих файлов ключей у учетки не осталось"
    # файл из общих настроек без %u - ключи всех: не трогаем, но и успеха нет
    (d / "all").write_bytes(b"k")
    out = run(tmp_path, toor, ACC_UID="0", KEYS="/app/stack/.ssh/all")
    assert (d / "all").exists() and out.count(access_audit.KEYS_COMMON) == 1 and out[-2] == access_audit.KEYS_LEFT and out[-1].endswith("/all")
    # sshd молчит: обычные места закрыты, но это не проверка
    (d / "authorized_keys").write_bytes(b"k")
    assert run(tmp_path, toor, ACC_UID="0", NO_SSHD="1")[-1] == ssh_audit.KEYS_UNKNOWN and not (d / "authorized_keys").exists()


def test_stop_on_keys_says_what_is_already_done(tmp_path):
    _home(tmp_path, "authorized_keys")
    a = {"name": "root", "uid": 0, "pw": "P"}
    st = {s["id"]: s.get("cmd", "") for s in access_audit.disable_fix(a, ["/any"], True, False)}
    run(tmp_path, "true")
    (tmp_path / "bin" / "passwd").write_bytes(b"#!/bin/sh\nexit ${USERMOD:-0}\n")
    (tmp_path / "bin" / "passwd").chmod(0o755)
    open_dir = {"ACC_UID": "0", "OWN_PATH": "*/stack*", "OWNED": "0 0 drwxrwxr-x root root"}
    assert run(tmp_path, st["acc_root_off"], **open_dir)[:2] == ["сделано: пароль заблокирован", access_audit.STOP_KEYS]
    assert run(tmp_path, st["acc_root_off"], USERMOD="1", **open_dir) == [access_audit.STOP_LOCK]


def test_second_disable_keeps_the_first_copy(tmp_path):
    d = _home(tmp_path, "authorized_keys")
    st = _acc(["/any"])
    (d / "authorized_keys").write_bytes(b"A")
    run(tmp_path, st["acc_off"])
    (d / "authorized_keys").write_bytes(b"B")
    # новый файл ключей откат не затирает
    out = run(tmp_path, st["acc_undo"])
    assert access_audit.STOP_BUSY in out and (d / "authorized_keys").read_bytes() == b"B"
    run(tmp_path, st["acc_off"])
    assert [x.read_bytes() for x in d.glob("authorized_keys.disabled.20*")] == [b"A"]
    run(tmp_path, st["acc_undo"])
    assert (d / "authorized_keys").read_bytes() == b"B"


def test_added_key_is_readable(tmp_path):
    add = ssh_audit._add_key("deploy")
    assert run(tmp_path, add)[-1] == ssh_audit.STOP_PUB and not (tmp_path / "stack" / ".ssh").exists()  # забыли заменить
    add, f = add.replace("<public-key>", "ssh-ed25519 NEW me"), tmp_path / "stack" / ".ssh" / "authorized_keys"
    ok = "ключ добавлен и читается"
    assert run(tmp_path, add)[-1] == ok and run(tmp_path, add)[-1] == ok
    assert f.read_bytes() == b"ssh-ed25519 NEW me\n"  # повтор не дописывает второй раз
    f.write_bytes(b"ssh-ed25519 OLD x")  # без перевода строки ключи склеились бы
    assert run(tmp_path, add)[-1] == ok and f.read_bytes() == b"ssh-ed25519 OLD x\nssh-ed25519 NEW me\n"


def test_key_is_not_added_where_sshd_does_not_look(tmp_path):
    add = ssh_audit._add_key("deploy").replace("<public-key>", "ssh-ed25519 NEW me")
    out = run(tmp_path, add, KEYS_C="/etc/ssh/keys/%u .ssh/other")
    assert out[0] == ssh_audit.STOP_ELSE and out[1] == "/etc/ssh/keys/deploy" and out[2].endswith("/stack/.ssh/other")
    assert not (tmp_path / "stack" / ".ssh").exists()
    assert run(tmp_path, add, KEYS_C="/etc/ssh/keys/%u %h/.ssh/authorized_keys")[-1] == "ключ добавлен и читается"
    assert ssh_audit.KEYS_UNKNOWN in run(tmp_path, add, NO_SSHD="1")


def test_key_file_of_a_group_is_not_moved(tmp_path):
    """Match Group admins + AuthorizedKeysFile без %u: отключали одного, не входила вся группа."""
    d = _home(tmp_path, "admins")
    for keys in ("/app/stack/.ssh/admins", "/app/stack/.ssh/admins%%u"):
        (d / keys.rsplit("/", 1)[1].replace("%%", "%")).write_bytes(b"k")
        out = run(tmp_path, _acc(["/any"])["acc_off"] + "\necho rc=$?", KEYS_C=keys)
        assert access_audit.KEYS_COMMON in out and access_audit.KEYS_LEFT in out and out[-1] == "rc=1", keys
        assert not list(d.glob("*.disabled"))


def test_key_file_read_by_another_account_stops_the_step(tmp_path):
    """Второй uid 0 с домом /root: файл ключей у них один. До блокировки - стоп и чьи это ключи."""
    d = _home(tmp_path, "authorized_keys")
    passwd = "root:x:0:0::/app/stack:/bin/bash\ntoor:x:0:0::/app/stack:/bin/sh\noperator:x:11:0::/app/stack:/sbin/nologin\nops:x:1001:1001::/home/ops:/bin/sh"
    st = {s["id"]: s.get("cmd", "") for s in access_audit.disable_fix({"name": "toor", "uid": 0, "pw": "P"}, ["/any"], True, False)}
    out = run(tmp_path, st["acc_root_off"] + "\necho rc=$?", ACC_UID="0", PASSWD=passwd)
    assert out[0] == access_audit.KEYS_SHARED and out[-1] == "rc=1" and (d / "authorized_keys").exists()
    assert [x.rsplit("/", 1)[1] for x in out[1:-1]] == ["authorized_keys: root"]
    # ни одного общего файла - обычный порядок
    out = run(tmp_path, _acc(["/any"], uid=0)["acc_root_keys"], ACC_UID="0", PASSWD=passwd.split("\n", 1)[1])
    assert out[-1].startswith("готово") and (d / "authorized_keys.disabled").exists()


@pytest.mark.parametrize("conf,sure", [
    ("Match Address 10.0.0.0/8\n", False), ("match user bob localport 2222\n", False), ("Match Host *.example.com\n", False),
    ("Include sub/*.conf\n", False), ("#Match Address 10.0.0.0/8\nMatch User bob\nMatch Group hosts\nInclude nope/*.conf\n", True)])
def test_match_by_address_is_not_called_checked(tmp_path, conf, sure):
    """Вход мы спрашиваем у sshd только с 127.0.0.1: для офисного адреса файл ключей может быть другим."""
    _home(tmp_path, "authorized_keys")
    etc = tmp_path / "stack" / "etc"
    (etc / "sub").mkdir(parents=True)
    (etc / "sshd_config").write_text("Port 22\n" + conf, encoding="utf-8", newline="\n")
    (etc / "sub" / "a.conf").write_bytes(b"  MATCH user bob Address 192.0.2.0/24")
    out = run(tmp_path, _acc(["/any"])["acc_off"].replace("/etc/ssh", "/app/stack/etc") + "\necho rc=$?")
    assert out[-1] == ("rc=0" if sure else "rc=1") and out[-2] == (
        "готово: рабочих файлов ключей у учетки не осталось" if sure else access_audit.KEYS_ADDR)


@pytest.mark.parametrize("field,bad,what", [("pw", "x", "pw у bob"), ("pw", None, "pw у bob"), ("pw", [], "pw у bob"),
                                            ("t", None, "тип ключа у bob"), ("t", "x", "тип ключа у bob"), ("t", 5, "тип ключа у bob")])
def test_unknown_password_state_and_key_type_are_named(field, bad, what):
    now = int(NOW.timestamp())
    user, key = {"n": "bob", "uid": 1000, "pw": "P", "last": 0}, {"u": "bob", "t": "RSA", "b": 1024, "f": "/x"}
    (user if field == "pw" else key)[field] = bad
    snap = {"v": 1, "ts": now, "seen_since": now - 400 * 86400, "users": [user, {"n": "ops", "uid": 1001, "pw": "L", "last": now}],
            "keys": [key, {"u": "ops", "t": "ED25519-SK", "b": 256, "f": "/y"}], "ssh": {"pass": "yes", "root": "no", "ports": [22]}}
    srv = Server(id=1, name="n1", last_report={"extras": {"changes": snap}}, changes={}, alert_mutes=[])
    [(level, text)] = access_audit.problems(srv)
    assert level == 1 and what in text and "непонятны" in text
    bob = access_audit.view(srv, NOW)["accounts"][0]
    assert bob["access"] and bob["stale"]
    if field == "pw":  # откат снял бы блокировку, которая могла быть и до нас: команд нет
        assert bob["pw"] == "?" and not bob["fix"]


def test_front_tells_to_keep_the_window_open():
    src = Path(__file__).resolve().parents[2] / "frontend" / "src"
    if not src.is_dir():
        pytest.skip("нет исходников фронта")
    text = "Не закрывайте это окно терминала, пока не вошли на сервер в новом."
    assert f"main.cmd && <div className=\"fix-b-foot\">{{t('{text}')}}" in (src / "AccessFix.tsx").read_text(encoding="utf-8")
    assert f"\n  '{text}':" in (src / "i18n.tsx").read_text(encoding="utf-8")
