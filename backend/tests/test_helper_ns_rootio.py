"""Границы root-helper'ов при входе в чужие namespace и чтении файлов процесса (аудит 12.2026).

Функции берутся из самих скриптов и гоняются в bash по-настоящему: /proc подменен синтетическим
деревом, nsenter - заглушкой, которая записывает свои аргументы. Ничего не входит в настоящие
namespace и не запускается от root."""
import ast
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not BASH or "system32" in BASH.lower(), reason="нужны Linux, bash и GNU stat")
PID = "4242"
HOST_NS = "mnt:[4026531840]"
OWN_NS = "mnt:[4026532999]"
CG = "/kvx.slice/docker-c.scope"


def _src(name):
    return (AGENT / name).read_text(encoding="utf-8")


def _heredoc(src, tag):
    m = re.search(r"<<'%s'\n(.*?)\n%s\n" % (tag, tag), src, re.S)
    return m.group(1) if m else ""


def _defs(text, *names):
    """Определения функций по именам; отсутствующей в старой версии скрипта нет и здесь."""
    lines, out = text.split("\n"), []
    for name in names:
        for i, line in enumerate(lines):
            if not line.startswith(name + "() {"):
                continue
            if re.search(r";\s*}\s*(#.*)?$", line):
                out.append(line)
            else:
                j = i + 1
                while lines[j] != "}":
                    j += 1
                out.append("\n".join(lines[i:j + 1]))
            break
    return "\n".join(out)


def _lines(text, *prefixes):
    return "\n".join(x for x in text.split("\n") if x.startswith(prefixes))


def _proc(tmp, uid=1000, host=False, root="/", exe=None, **files):
    """Синтетический /proc: PID 1 и процесс PID со своим (или хостовым) mount namespace."""
    fake = tmp / "proc"
    (fake / "1/ns").mkdir(parents=True)
    (fake / "1/ns/mnt").symlink_to(HOST_NS)
    (fake / "self").symlink_to("/proc/self")   # nsx пишет oom_score_adj своего процесса
    p = fake / PID
    (p / "ns").mkdir(parents=True)
    (p / "ns/mnt").symlink_to(HOST_NS if host else OWN_NS)
    (p / "root").symlink_to(root)
    if exe:
        (p / "exe").symlink_to(exe)
    (p / "status").write_text(f"Name:\tx\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\nGid:\t{uid}\t{uid}\t{uid}\t{uid}\n")
    (p / "environ").write_bytes(b"")
    # cgroup v2: процесс в своем cgroup, nsx переводит туда дочерний процесс
    (p / "cgroup").write_text(f"0::{CG}\n")
    sysfs = tmp / "sys/fs/cgroup"
    (sysfs / CG.lstrip("/")).mkdir(parents=True, exist_ok=True)
    (sysfs / "cgroup.controllers").write_text("cpu memory pids\n")
    (sysfs / CG.lstrip("/") / "cgroup.procs").write_text("")
    for name, value in files.items():
        (p / name).write_bytes(value if isinstance(value, bytes) else value.encode())
    return fake


def _stubs(tmp):
    """nsenter, который записывает аргументы (через \\x1f, вызов на строку) и с NS_EXEC=1 запускает
    команду после --."""
    d = tmp / "stub"
    d.mkdir()
    ns = d / "nsenter"
    ns.write_text('#!/bin/bash\n{ printf \'%s\\x1f\' "$@"; printf \'\\n\'; } >> "$NSLOG"\n'
                  'if [ "${NS_EXEC:-}" = 1 ]; then\n'
                  '  while [ $# -gt 0 ] && [ "$1" != -- ]; do shift; done; shift; exec "$@"\nfi\n'
                  'cat > /dev/null; echo 1\n')
    ns.chmod(0o755)
    return d


def _run(tmp, code, env=None):
    log = tmp / "nsenter.log"
    log.touch()
    e = {**os.environ, "PATH": f"{tmp / 'stub'}:{os.environ['PATH']}", "NSLOG": str(log), **(env or {})}
    r = subprocess.run([BASH, "-c", code], env=e, capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    calls = [x.split("\x1f")[:-1] for x in log.read_text().splitlines()]
    return r, calls


def _opts(call):
    return call[:call.index("--")]


def _sys(code, fake):
    """/sys/fs/cgroup синтетического /proc (рядом с ним)."""
    return code.replace("/sys/fs/cgroup", f"{fake.parent}/sys/fs/cgroup")


def _joined(fake):
    return (fake.parent / "sys/fs/cgroup" / CG.lstrip("/") / "cgroup.procs").read_text().split()


# ---- queues-setup: клиент БД ----

def _queues(fake):
    body = _heredoc(_src("queues-setup.sh"), "HELPER_EOF")
    code = _lines(body, "HOSTMNT=", "HOSTROOT=", "MYUIDS=") + "\n" + _defs(
        body, "on_host", "mine_only", "trusted_db", "roots", "ns_as", "cg_of", "nsx", "in_read", "spec_env", "spec_of",
        "secret_of", "uid_of", "own_user", "pgrun", "myrun")
    return "set -u\n" + _sys(code.replace("/proc/", f"{fake}/"), fake) + "\n"


MY = ('P=%s SPEC=%s M_PW="" M_DEF="" M_USER=root M_HOST=/run/mysqld/mysqld.sock M_PORT=3306 TMPD=%s DB_TO=10 '
      'IPATH=/usr/bin:/bin MY_PRE="set session transaction read only;"\n')


@pytest.mark.parametrize("uid", [1000, 0])
def test_queues_root_never_runs_in_a_mount_namespace_of_somebody_else(tmp_path, uid):
    # процесс mysqld в своем mount namespace (unshare -Urm) с корнем хоста: проверка "корень тот
    # же" проходила, клиент хоста от root запускался внутри, где /usr/bin/env подменен
    fake = _proc(tmp_path, uid=uid)
    _stubs(tmp_path)
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"\n')
    assert calls, r.stderr
    o = _opts(calls[0])
    assert "-m" in o and "-p" in o, o
    assert o[o.index("-S") + 1] == ("65534" if uid == 0 else "1000"), o
    assert o[o.index("-G") + 1] != "0", o


def test_queues_host_client_runs_without_entering_a_mount_namespace(tmp_path):
    fake = _proc(tmp_path, uid=0, host=True)
    _stubs(tmp_path)
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"\n')
    assert calls, r.stderr
    o = _opts(calls[0])
    # клиент хоста, root-овый: от root (debian.cnf), но в namespace хоста, без -m
    assert "-m" not in o and o[o.index("-S") + 1] == "0", o
    # и сервер не может попросить у клиента локальный файл
    assert "--local-infile=0" in calls[0]


@pytest.mark.parametrize("engine", ["pg", "mysql"])
def test_queues_database_password_is_not_in_any_command_line(tmp_path, engine):
    fake = _proc(tmp_path)
    _stubs(tmp_path)
    spec = tmp_path / "config.json"
    pws = {"pg": "synthetic-pg-pw-1", "mysql": "synthetic-my-pw-1"}
    env = [f"{k}={pws[e]}" for k, e in (("POSTGRES_PASSWORD", "pg"), ("MYSQL_ROOT_PASSWORD", "mysql"))]
    spec.write_text(json.dumps({"process": {"env": env}}))
    cli = tmp_path / "client"
    if engine == "pg":
        cli.write_text('#!/bin/sh\necho "PW=${PGPASSWORD:-}"\necho 1\n')
        run = (f"P={PID} SPEC={spec} M_PW=POSTGRES_PASSWORD M_CLI={cli} M_HOST=/run/postgresql M_PORT=5432 "
               f"M_USER=postgres TMPD={tmp_path} DB_TO=10 TAB=x IPATH=/usr/bin:/bin\npgrun postgres 'select 1'\n")
        pw = pws["pg"]
    else:
        cli.write_text('#!/bin/sh\necho "PW=${MYSQL_PWD:-}"\nwhile IFS= read -r l; do echo "SQL=$l"; done\n')
        run = MY % (PID, spec, tmp_path) + f"M_PW=MYSQL_ROOT_PASSWORD M_CLI={cli}\nmyrun 'select 1'\n"
        pw = pws["mysql"]
    cli.chmod(0o755)
    r, calls = _run(tmp_path, _queues(fake) + run, {"NS_EXEC": "1"})
    assert calls, r.stderr
    # ни в аргументах nsenter (их видно в ps, как и у timeout и env), ни где-либо еще
    assert not any(pw in a for c in calls for a in c), calls
    # клиент пароль получил, а SQL у mysql пришел целым, без строки пароля
    assert f"PW={pw}" in r.stdout.splitlines(), r.stdout + r.stderr
    if engine == "mysql":
        sql = [x for x in r.stdout.splitlines() if x.startswith("SQL=")]
        assert len(sql) == 1 and "select 1;" in sql[0] and pw not in sql[0], r.stdout


def _unix_sock(path):
    s = socket.socket(socket.AF_UNIX)
    s.bind(str(path))
    return s


# root-овые учетные данные (debian.cnf, /root/.my.cnf, root по сокету): только серверу хоста, которому
# root может доверять; хостовая MariaDB под ProtectSystem (свой mount ns) - как раз такой
@pytest.mark.parametrize("case", ["own-ns-mysql", "own-ns-mysql-tcp", "host-ns-user", "container-root", "exe-not-roots",
                                  "sock-in-tmp"])
def test_queues_root_credentials_only_for_a_trusted_server(tmp_path, case):
    stray = tmp_path / "mysqld"
    stray.write_text("synthetic\n")
    croot = tmp_path / "croot"
    croot.mkdir()
    kw = {"own-ns-mysql": dict(uid=999), "own-ns-mysql-tcp": dict(uid=999), "host-ns-user": dict(uid=1000, host=True),
          "container-root": dict(uid=0, root=str(croot)), "exe-not-roots": dict(uid=0, host=True),
          "sock-in-tmp": dict(uid=999)}[case]
    fake = _proc(tmp_path, exe=str(stray) if case == "exe-not-roots" else "/usr/bin/env", **kw)
    _stubs(tmp_path)
    host = "127.0.0.1"
    keep = None
    if case in ("sock-in-tmp", "own-ns-mysql"):
        host = str(tmp_path / "mysqld.sock")   # в каталоге, куда пишут все (/tmp): сокет мог поставить любой
        keep = _unix_sock(host)
    # сокет сервера хоста в каталоге только root-а и mysql: тот же путь, но каталоги "свои" (mine_only)
    mine = "mine_only() { return 0; }\n" if case.startswith("own-ns-mysql") else ""
    run = (MY % (PID, tmp_path / "none", tmp_path) + 'MYUIDS=" 0 999 "\n' + mine
           + f"M_HOST={host} M_DEF=/etc/mysql/debian.cnf M_USER='' M_CLI=/usr/bin/env\nmyrun 'select 1'\n")
    try:
        r, calls = _run(tmp_path, _queues(fake) + run)
    finally:
        if keep:
            keep.close()
    if case == "own-ns-mysql":
        # сервер хоста в своем mount ns: root-овый клиент хоста, в namespace хоста (без -m), с debian.cnf
        assert calls, r.stderr
        o = _opts(calls[0])
        assert "-m" not in o and o[o.index("-S") + 1] == "0", o
        assert "--defaults-file=/etc/mysql/debian.cnf" in calls[0]
    else:
        # 0.10 при сокете в чужом каталоге шел по TCP на 127.0.0.1 и порт сервера: там слушает кто угодно.
        # Никакого запуска с файлом root-а: ни от root, ни от кого-либо еще
        assert not any("--defaults-file=/etc/mysql/debian.cnf" in c for c in calls), calls


def test_queues_root_login_to_an_untrusted_server_runs_as_that_server(tmp_path):
    # процесс mysqld локального пользователя в namespace хоста: root без пароля (unix_socket) - не от root
    fake = _proc(tmp_path, uid=1000, host=True, exe="/usr/bin/env")
    _stubs(tmp_path)
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'MYUIDS=" 0 999 "\nM_CLI=/usr/bin/env\nmyrun "select 1"\n')
    assert calls, r.stderr
    o = _opts(calls[0])
    assert "-m" not in o and o[o.index("-S") + 1] == "1000" and o[o.index("-G") + 1] == "1000", o


def test_queues_root_client_reads_no_option_files_for_an_untrusted_server(tmp_path):
    # root без пароля по TCP: 0.10 считал TCP доверенным, клиент шел от root с HOME=/root и читал
    # /root/.my.cnf - пароль root уходил тому, кто слушает порт
    fake = _proc(tmp_path, uid=0, host=True, exe="/usr/bin/env")
    _stubs(tmp_path)
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'MYUIDS=" 0 999 "\nM_CLI=/usr/bin/env M_HOST=127.0.0.1\nmyrun "select 1"\n')
    assert calls, r.stderr
    c = calls[0]
    assert "HOME=/root" not in c and "HOME=/nonexistent" in c, c
    assert "--no-defaults" in c and not any(a.startswith("--defaults-file") for a in c), c
    # первым ключом mysql: иначе он игнорируется
    assert c[c.index("/usr/bin/env", c.index("--") + 2):].index("--no-defaults") == 1, c


def test_queues_client_runs_in_the_cgroup_of_the_server(tmp_path):
    # nsenter не меняет cgroup: клиент из образа шел вне device cgroup контейнера (узел устройства,
    # сделанный root-ом контейнера, открывался)
    fake = _proc(tmp_path, uid=1000)
    _stubs(tmp_path)
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"\n')
    assert calls and "-m" in _opts(calls[0]), r.stderr
    assert len(_joined(fake)) == 1, r.stderr


@pytest.mark.parametrize("cgroup", ["gone", "v1-no-devices", "not-v2-path"])
def test_queues_nothing_runs_when_the_cgroup_cannot_be_joined(tmp_path, cgroup):
    fake = _proc(tmp_path, uid=1000)
    _stubs(tmp_path)
    sysfs = tmp_path / "sys/fs/cgroup"
    if cgroup == "gone":
        (fake / PID / "cgroup").write_text("0::/kvx.slice/deleted.scope\n")
    elif cgroup == "not-v2-path":
        (fake / PID / "cgroup").write_text("0::\n")
    else:
        (sysfs / "cgroup.controllers").unlink()
        (sysfs / "pids/docker/x").mkdir(parents=True)
        (sysfs / "pids/docker/x/cgroup.procs").write_text("")
        (fake / PID / "cgroup").write_text("5:pids:/docker/x\n0::/\n")
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"; echo rc=$?\n')
    assert calls == [], calls
    # причина - в stderr вызова (у myrun это dberr; в helper-е - журнал через NSX_ERR)
    assert "rc=125" in r.stdout and "cannot join its cgroup" in (tmp_path / "dberr").read_text(), r.stdout + r.stderr


def test_queues_cgroup_v1_joins_devices_and_pids_not_memory(tmp_path):
    # 0.11 переводил клиента и в memory cgroup: у контейнера на лимите OOM убивал его же процесс
    fake = _proc(tmp_path, uid=1000)
    _stubs(tmp_path)
    sysfs = tmp_path / "sys/fs/cgroup"
    (sysfs / "cgroup.controllers").unlink()
    for c in ("devices", "pids", "memory"):
        (sysfs / c / "docker/x").mkdir(parents=True)
        (sysfs / c / "docker/x/cgroup.procs").write_text("")
    (fake / PID / "cgroup").write_text("7:cpu,cpuacct:/docker/x\n5:devices:/docker/x\n4:pids:/docker/x\n"
                                       "3:memory:/docker/x\n1:name=systemd:/docker/x\n0::/\n")
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"\n')
    assert calls, r.stderr
    got = {c: (sysfs / c / "docker/x/cgroup.procs").read_text().split() for c in ("devices", "pids", "memory")}
    assert len(got["devices"]) == 1 and got["pids"] == got["devices"] and got["memory"] == [], got


def _levels(tmp, **files):
    """Файлы cgroup v2 по уровням: {"kvx.slice": {"memory.max": "..."}, ...}"""
    for rel, kv in files.items():
        for name, value in kv.items():
            (tmp / "sys/fs/cgroup" / rel / name).write_text(value)


M = 1 << 20


@pytest.mark.parametrize("case,rc", [
    ("plenty", 0), ("no-limit", 0), ("own-tight", 122), ("parent-tight", 122), ("own-frozen", 123),
    ("parent-frozen", 123), ("cache-at-limit", 0), ("anon-at-limit", 122), ("shmem-at-limit", 122),
    ("old-kernel-cache", 0), ("old-kernel-active-cache", 122), ("parent-cache-at-limit", 0)])
def test_queues_memory_headroom_and_freeze_along_the_chain(tmp_path, case, rc):
    # 0.11 входил в memcg контейнера на его лимите: клиент на 20 МБ - и OOM убивал приложение (с
    # memory.oom.group - весь контейнер); в приостановленный контейнер - ждал таймаут
    fake = _proc(tmp_path, uid=1000)
    _stubs(tmp_path)
    own, parent = CG.lstrip("/"), CG.lstrip("/").rsplit("/", 1)[0]
    lv = {own: {"memory.max": str(256 * M), "memory.current": str(100 * M), "cgroup.freeze": "0"},
          parent: {"memory.max": "max", "memory.current": str(900 * M), "cgroup.freeze": "0"}}
    if case == "no-limit":
        lv[own]["memory.max"] = "max"
    elif case == "own-tight":
        lv[own]["memory.current"] = str(256 * M - 63 * M)
    elif case == "parent-tight":
        lv[parent]["memory.max"] = str(1000 * M)       # у самого cgroup запас есть, у slice выше - 36 МиБ
        lv[parent]["memory.current"] = str(964 * M)
    elif case == "own-frozen":
        lv[own]["cgroup.freeze"] = "1"
    elif case == "parent-frozen":
        lv[parent]["cgroup.freeze"] = "1"
    # 5267105 считал page cache занятым: лимит 256m, anon ~50 KB, file 250 MB - и опрос не шел (122).
    # Свободно то, что ядро может выбросить: file без shmem (tmpfs остается), без shmem в memory.stat -
    # inactive_file; нет memory.stat - весь current занят (own-tight выше)
    elif case.endswith("at-limit") or case.startswith("old-kernel"):
        lvl = parent if case.startswith("parent") else own
        if lvl == parent:
            lv[parent]["memory.max"] = str(1000 * M)
        lv[lvl]["memory.current"] = str(int(lv[lvl]["memory.max"]) - 1 * M)
        file = 250 * M if case != "anon-at-limit" else 1 * M
        stat = {"cache-at-limit": f"anon 49152\nfile {file}\nshmem 0\ninactive_file {file - 10 * M}\n",
                "parent-cache-at-limit": f"anon 49152\nfile {file}\nshmem 0\ninactive_file {file}\n",
                "anon-at-limit": f"anon {200 * M}\nfile {file}\nshmem 0\ninactive_file {file}\n",
                "shmem-at-limit": f"anon 49152\nfile {file}\nshmem {file - 20 * M}\ninactive_file {file}\n",
                "old-kernel-cache": f"anon 49152\nfile {file}\ninactive_file {file - 10 * M}\n",
                "old-kernel-active-cache": f"anon 49152\nfile {file}\ninactive_file {10 * M}\n"}[case]
        lv[lvl]["memory.stat"] = stat
    _levels(tmp_path, **lv)
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"; echo rc=$?\n')
    if rc == 0:
        assert calls and len(_joined(fake)) == 1, r.stdout + r.stderr
    else:
        assert calls == [] and _joined(fake) == [], calls
        why = {122: "memory limit", 123: "frozen"}[rc]
        assert f"rc={rc}" in r.stdout and why in (tmp_path / "dberr").read_text(), r.stdout + r.stderr



@pytest.mark.parametrize("limit,used,group,rc", [
    (64, 30, "0", 0), (64, 52, "0", 122), (32, 22, "0", 0), (128, 90, "0", 0), (128, 90, "1", 122),
    (64, 30, "1", 0), (64, 40, "1", 122), (1024, 1024 - 63, "0", 122), (1024, 1024 - 65, "0", 0)])
def test_queues_memory_headroom_is_relative_to_the_limit(tmp_path, limit, used, group, rc):
    # 0.13 требовал 64 МиБ запаса на любом лимите: socket-proxy (mem=64m), nginx и redis с лимитом
    # 64-128 МиБ не опрашивались никогда. Запас - четверть лимита (8..64 МиБ), с memory.oom.group
    # (OOM убьет весь контейнер) - половина (16..64 МиБ)
    fake = _proc(tmp_path, uid=1000)
    _stubs(tmp_path)
    own, parent = CG.lstrip("/"), CG.lstrip("/").rsplit("/", 1)[0]
    _levels(tmp_path, **{own: {"memory.max": str(limit * M), "memory.current": str(used * M), "cgroup.freeze": "0",
                               "memory.oom.group": group},
                         parent: {"memory.max": "max", "memory.current": str(900 * M), "cgroup.freeze": "0"}})
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"; echo rc=$?\n')
    if rc == 0:
        assert calls and len(_joined(fake)) == 1, r.stdout + r.stderr
    else:
        assert calls == [] and f"rc={rc}" in r.stdout, (calls, r.stdout)
        assert "too little memory" in (tmp_path / "dberr").read_text()


def _fn_copies(name, fn):
    return re.findall(r"^%s\(\) \{.*?^\}$" % fn, _src(name), re.S | re.M)


@pytest.mark.parametrize("fn", ["cg_of", "nsx", "dx_why", "dxe"])
def test_cgroup_guards_are_the_same_in_every_helper(fn):
    # одна и та же проверка в семи helper-ах (в webserver - дважды): правка одной копии без
    # остальных оставляла бы разные пороги
    names = ("queues-setup.sh", "workers-setup.sh", "dbstat-setup.sh", "webserver-setup.sh", "backup-setup.sh",
             "gitlab-setup.sh", "backupserver-setup.sh")
    copies = [(n, c) for n in names for c in _fn_copies(n, fn)]
    assert copies and len({c for _, c in copies}) == 1, [n for n, _ in copies]
    if fn == "cg_of":
        assert len(copies) == 8, [n for n, _ in copies]


@pytest.mark.parametrize("cgroup", ["two-v2", "v2-and-newline", "tab", "v1-devices-twice", "same-hierarchy-twice"])
def test_queues_cgroup_file_named_twice_or_with_control_characters_is_refused(tmp_path, cgroup):
    # имя cgroup с переводом строки (его создает тот, кому cgroup делегирован) добавляет строку
    # "0::/..." или "N:devices:/..." - и nsx переводил бы клиента туда, куда укажет хозяин контейнера
    fake = _proc(tmp_path, uid=1000)
    _stubs(tmp_path)
    text = {"two-v2": f"0::{CG}\n0::/\n", "v2-and-newline": f"0::{CG}/x\n0::/\n",
            "tab": f"0::{CG}\tx\n", "v1-devices-twice": "5:devices:/docker/x\n9:devices:/\n0::/\n",
            "same-hierarchy-twice": "5:devices:/docker/x\n5:pids:/\n0::/\n"}[cgroup]
    (fake / PID / "cgroup").write_text(text)
    if cgroup.startswith(("v1", "same")):
        sysfs = tmp_path / "sys/fs/cgroup"
        (sysfs / "cgroup.controllers").unlink()
        for d in ("devices/docker/x", "devices", "pids"):
            (sysfs / d).mkdir(parents=True, exist_ok=True)
            (sysfs / d / "cgroup.procs").write_text("")
    r, calls = _run(tmp_path, _queues(fake) + MY % (PID, tmp_path / "none", tmp_path)
                    + 'M_CLI=/usr/bin/env\nmyrun "select 1"; echo rc=$?\n')
    assert calls == [] and "rc=125" in r.stdout, (calls, r.stdout)


def test_queues_client_asks_the_oom_killer_to_take_it_first(tmp_path):
    fake = _proc(tmp_path, uid=1000)
    _stubs(tmp_path)
    r, _ = _run(tmp_path, _queues(fake) + "nsx " + PID + " 5 '-m -p' /bin/cat /proc/self/oom_score_adj\n",
                {"NS_EXEC": "1"})
    assert r.stdout.split() == ["1000"], r.stdout + r.stderr


def _dx(tmp, name, body_tag="HELPER_EOF", *extra):
    fake = _proc(tmp, uid=1000)
    own = CG.lstrip("/")
    _levels(tmp, **{own: {"memory.max": str(256 * M), "memory.current": str(100 * M), "cgroup.freeze": "0"}})
    stub = tmp / "stub"
    stub.mkdir(exist_ok=True)
    (stub / "docker").write_text('#!/bin/sh\necho "$*" >> "$DOCKLOG"\n'
                                 'case "$*" in "inspect -f {{.State.Pid}} gone") echo 0 ;; inspect*) echo ' + PID + ' ;; esac\n')
    (stub / "docker").chmod(0o755)
    body = _heredoc(_src(name), body_tag)
    return fake, "set -u\n" + _sys(_defs(body, "cg_of", "dx_why", *extra).replace("/proc/", f"{fake}/"), fake) + "\n"


@pytest.mark.parametrize("case,out", [("plenty", "rc=1"), ("tight", "memory rc=0"), ("frozen", "frozen rc=0"),
                                      ("gone", "rc=1"), ("no-cgroup", "rc=1")])
def test_docker_exec_is_skipped_for_a_container_at_its_memory_limit_or_frozen(tmp_path, case, out):
    # docker exec клиента на 20 МБ в контейнер 64m с приложением на 52 МБ - и OOM убивал приложение;
    # 125 (cgroup не присоединить) здесь не причина: docker exec изолирует сам
    fake, code = _dx(tmp_path, "workers-setup.sh")
    own = tmp_path / "sys/fs/cgroup" / CG.lstrip("/")
    if case == "tight":
        (own / "memory.current").write_text(str(256 * M - 10 * M))
    elif case == "frozen":
        (own / "cgroup.freeze").write_text("1")
    elif case == "no-cgroup":
        (fake / PID / "cgroup").write_text("0::/nowhere\n")
    c = "gone" if case == "gone" else "c1"
    r, _ = _run(tmp_path, code + f"w=$(dx_why {c}) && echo $w rc=0 || echo rc=$?\n", {"DOCKLOG": str(tmp_path / "dk")})
    assert r.stdout.strip() == out, r.stdout + r.stderr


def test_dbstat_names_a_container_docker_exec_was_not_run_in(tmp_path):
    fake, code = _dx(tmp_path, "dbstat-setup.sh", "HELPER_EOF", "dx_ok", "pod_fail", "esc", "inst_name")
    (tmp_path / "sys/fs/cgroup" / CG.lstrip("/") / "memory.current").write_text(str(256 * M - 10 * M))
    code += (f'PERR={tmp_path}/perr; : > "$PERR"; FAILS=""\nhave() {{ command -v "$1" >/dev/null; }}\n'
             'dx_ok db1 && echo ran1; dx_ok db1 && echo ran2; pod_fail pg db1\n'
             'printf "%s\\n" "$FAILS"; grep -c "inspect" "$DOCKLOG"\n')
    r, _ = _run(tmp_path, code, {"DOCKLOG": str(tmp_path / "dk")})
    lines = r.stdout.split("\n")
    assert "ran" not in r.stdout, r.stdout + r.stderr
    assert lines[0] == '{"engine":"pg","container":"db1","why":"memory","err":""}', r.stdout + r.stderr
    assert lines[1] == "1", r.stdout       # один docker inspect на контейнер за прогон


@pytest.mark.parametrize("name", ["workers-setup.sh", "dbstat-setup.sh", "webserver-setup.sh"])
def test_every_docker_exec_into_a_container_checks_its_memory_and_freeze_first(name):
    src = _src(name)
    lines = src.split("\n")
    bad, fn, start = [], None, 0
    for i, line in enumerate(lines):
        m = re.match(r"^([a-z_0-9]+)\(\) \{", line)
        if m:
            fn, start = m.group(1), i
        elif line == "}":
            fn = None
        # dxe - сама обертка docker exec, проверяют места ее вызова
        if line.lstrip().startswith("#") or fn == "dxe" or not re.search(r"\bdocker exec\b|\bdxe [0-9\"]", line):
            continue
        scope = lines[start:i] if fn else lines[max(0, i - 4):i]
        if not any(re.search(r"\bdx_(ok|why)\b", x) for x in scope + [line]):
            bad.append((fn, line.strip()))
    assert not bad, bad


def test_scripts_run_by_docker_exec_ask_the_oom_killer_to_take_them_first():
    w, d = _src("workers-setup.sh"), _src("dbstat-setup.sh")
    sup = w.split("\nSUP_PY='", 1)[1].split("\n'", 1)[0]
    pm2 = w.split("\nPM2_JS='", 1)[1].split("\n'", 1)[0]
    my = d.split("\nMY_SH='", 1)[1].split("'", 1)[0]
    assert '"/proc/self/oom_score_adj", "w"' in sup.split("import xmlrpc", 1)[0]
    assert 'writeFileSync("/proc/self/oom_score_adj", "1000")' in pm2.split("let axon", 1)[0]
    assert my.startswith("{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null\n")


@pytest.mark.parametrize("name", ["dbstat-setup.sh", "webserver-setup.sh", "gitlab-setup.sh", "backupserver-setup.sh"])
def test_every_docker_exec_runs_under_a_shell_that_asks_the_oom_killer_first(name):
    # 0.25/0.37: psql, printenv, clickhouse-client, redis-cli без пароля, cat конфига и nginx -T шли
    # docker exec как есть - с oom_score_adj контейнера, и OOM у лимита мог взять базу или nginx
    lines, bad, fn = _src(name).split("\n"), [], None
    for i, line in enumerate(lines):
        m = re.match(r"^([a-z_0-9]+)\(\) \{", line)
        if m:
            fn = m.group(1)
        elif line == "}":
            fn = None
        if fn == "dxe" or line.lstrip().startswith("#") or not re.search(r"\bdocker exec [-\"$]", line):
            continue
        if not any("echo 1000 > /proc/self/oom_score_adj" in x or '"$MY_SH"' in x or '"$DX_SH"' in x
                   for x in lines[i:i + 3]):
            bad.append(line.strip())
    assert not bad, bad


def _dxe(tmp, docker):
    stub = tmp / "stub"
    stub.mkdir(exist_ok=True)
    (stub / "docker").write_text("#!/bin/bash\n" + docker)
    (stub / "docker").chmod(0o755)
    body = _heredoc(_src("dbstat-setup.sh"), "HELPER_EOF")
    return "set -u\n" + _defs(body, "dxe") + "\n"


def test_dxe_runs_the_command_under_sh_with_oom_score_adj_1000(tmp_path):
    # docker exec C sh -c ... sh CMD: заглушка выполняет команду после имени контейнера здесь же,
    # под /bin/sh узла теста (dash или busybox) - он и должен поднять oom_score_adj
    code = _dxe(tmp_path, 'while [ "${1#-}" != "$1" ] || [ "$1" = exec ]; do shift; done; shift; exec "$@"\n')
    r = subprocess.run([BASH, "-c", code + "dxe 5 c1 cat /proc/self/oom_score_adj; echo rc=$?"],
                       env={**os.environ, "PATH": f"{tmp_path / 'stub'}:{os.environ['PATH']}"},
                       capture_output=True, text=True, timeout=30)
    assert r.stdout.split() == ["1000", "rc=0"], r.stdout + r.stderr


# Как настоящие среды выполнения говорят, что в образе нет sh (ревью: проверено на docker 19.03-29 и
# podman 4.9): docker - в STDOUT, stderr пуст, rc 126 (29: 127), старый runc экранирует кавычки;
# podman - в stderr, rc 127. Заглушка docker повторяет это на любой "sh -c"
NO_SH = {
    "docker126": ("out", 126, 'OCI runtime exec failed: exec failed: unable to start container process: '
                              'exec: "sh": executable file not found in $PATH: unknown'),
    "docker127": ("out", 127, 'OCI runtime exec failed: exec failed: unable to start container process: '
                              'exec: "sh": executable file not found in $PATH'),
    "old-runc": ("out", 126, 'OCI runtime exec failed: exec failed: container_linux.go:349: starting container '
                             'process caused "exec: \\"sh\\": executable file not found in $PATH": unknown'),
    "podman": ("err", 127, 'Error: crun: executable file `sh` not found in $PATH: No such file or directory: '
                           'OCI runtime attempted to invoke a command that was not found'),
}

# DMODE: sh (в образе есть sh) или один из NO_SH; stopped - контейнер остановлен, slow - нет ответа.
# Команда (psql или nginx) выполняется здесь же и пишет свой вызов в $DOCKLOG. docker inspect
# отвечает id контейнера из $DIDDIR/<имя> (dxe 0.27/0.39 идет в контейнер по id) и в лог не пишет
ID = {"c1": "c1" + "a" * 62, "c2": "c2" + "b" * 62}
DOCKER_STUB = r'''
if [ "$1" = inspect ]; then
  cat "$DIDDIR/${*: -1}" 2>/dev/null || { echo "Error: No such object: ${*: -1}" >&2; exit 1; }
  exit 0
fi
printf "%s|" "$@" >> "$DOCKLOG"; echo >> "$DOCKLOG"
case "$DMODE" in
  stopped) echo "Error response from daemon: container c1 is not running" >&2; exit 1 ;;
  slow) exec sleep 20 ;;
esac
case "$*" in
  *" sh -c "*)
    case "$DMODE" in
      sh) [ "${*: -1}" != : ] || exit 0
          while [ "$1" != sh ]; do shift; done; shift 2; exec /bin/sh -c "$@" ;;
      *) if [ "$DWHERE" = out ]; then echo "$DMSG"; else echo "$DMSG" >&2; fi; exit "$DRC" ;;
    esac ;;
esac
while :; do case $1 in c1*|c2*) break ;; esac; shift; done; shift
"$@"
'''


def _stub_env(tmp, mode, **extra):
    (tmp / "ids").mkdir(exist_ok=True)
    for name, cid in ID.items():
        (tmp / "ids" / name).write_text(cid + "\n")
    env = {**os.environ, "PATH": f"{tmp / 'stub'}:{tmp / 'bin'}:{os.environ['PATH']}", "DOCKLOG": str(tmp / "dk"),
           "DMODE": mode, "DIDDIR": str(tmp / "ids"), **extra}
    if mode in NO_SH:
        env.update(DWHERE=NO_SH[mode][0], DRC=str(NO_SH[mode][1]), DMSG=NO_SH[mode][2])
    return env


def _bin(tmp, name, script):
    (tmp / "bin").mkdir(exist_ok=True)
    (tmp / "bin" / name).write_text("#!/bin/bash\n" + script)
    (tmp / "bin" / name).chmod(0o755)


@pytest.mark.parametrize("mode", ["sh", *NO_SH])
@pytest.mark.parametrize("case", ["ok", "fails", "cmd-127", "stdin"])
def test_dxe_asks_once_whether_the_image_has_sh_and_runs_the_command_exactly_once(tmp_path, mode, case):
    # ревью 0b30423: dxe искал сообщение docker про sh в stderr, а docker пишет его в stdout - в
    # образе без sh команда не выполнялась вовсе, а текст ошибки уходил в вывод (printenv, nginx -T).
    # Теперь sh -c : спрашивается раз на контейнер за прогон (DXSH), команда идет ровно один раз:
    # под sh с oom_score_adj или как есть; 126/127 и stderr самой команды - ее ответ
    _bin(tmp_path, "psql", {"ok": 'echo "out $*"\n', "fails": 'echo "psql: FATAL: role missing" >&2; exit 1\n',
                            "cmd-127": 'exit 127\n', "stdin": 'echo "in $(cat)"\n'}[case])
    code = _dxe(tmp_path, DOCKER_STUB)
    opts = "-i -u postgres" if case == "stdin" else "-u postgres -w /x"
    run = f"dxe 5 {opts} c1 psql -c 'select 1'; echo rc=$?; "
    r = subprocess.run([BASH, "-c", code + f'DXSH="{tmp_path}/dxsh"\n' + run + run + "dxe 5 c2 psql; echo rc=$?"],
                       env=_stub_env(tmp_path, mode), input="pw\n" if case == "stdin" else "",
                       capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "dk").read_text().splitlines()
    probes = [c for c in calls if c.endswith("|sh|-c|:|")]
    assert probes == [f"exec|{ID['c1']}|sh|-c|:|", f"exec|{ID['c2']}|sh|-c|:|"], calls  # раз на контейнер
    runs = [c for c in calls if c not in probes]
    assert len(runs) == 3, calls                                                # команда - ровно раз на вызов
    if mode == "sh":
        assert all("|sh|-c|{ echo 1000 > /proc/self/oom_score_adj; } 2>/dev/null; exec \"$@\"|sh|psql|" in c
                   for c in runs), runs
    else:
        assert runs[0] == f"exec|{opts.replace(' ', '|')}|{ID['c1']}|psql|-c|select 1|", runs
    rc = {"ok": 0, "fails": 1, "cmd-127": 127, "stdin": 0}[case]
    out = [x for x in r.stdout.splitlines() if not x.startswith("rc=")]
    assert r.stdout.count(f"rc={rc}") == 3, r.stdout + r.stderr
    if mode in NO_SH:
        assert "sh" not in r.stdout.replace("psql", "") and "OCI" not in r.stderr, (r.stdout, r.stderr)
    if case == "ok":
        assert out == ["out -c select 1", "out -c select 1", "out "], r.stdout
    elif case == "stdin":
        assert out[0] == "in pw", r.stdout                                      # stdin дошел до команды
    elif case == "fails":
        assert r.stderr.splitlines() == ["psql: FATAL: role missing"] * 3, r.stderr
    else:
        assert out == [] and r.stderr == "", (r.stdout, r.stderr)


@pytest.mark.parametrize("mode", ["stopped", "slow"])
def test_dxe_runs_nothing_when_the_container_does_not_answer_whether_it_has_sh(tmp_path, mode):
    # остановленный контейнер или нет ответа вовремя - не "нет sh": голая команда не идет, ответ
    # не запоминается, ошибка docker - в stderr и его код
    _bin(tmp_path, "psql", 'echo ran\n')
    code = _dxe(tmp_path, DOCKER_STUB)
    r = subprocess.run([BASH, "-c", code + f'DXSH="{tmp_path}/dxsh"\ndxe 2 c1 psql; echo rc=$?'],
                       env=_stub_env(tmp_path, mode), capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "dk").read_text().splitlines()
    assert calls == [f"exec|{ID['c1']}|sh|-c|:|"], calls
    assert r.stdout.split() == ["rc=1" if mode == "stopped" else "rc=124"], r.stdout
    assert not (tmp_path / "dxsh").exists() or (tmp_path / "dxsh").read_text() == ""
    if mode == "stopped":
        assert "is not running" in r.stderr, r.stderr


def test_dxe_without_a_time_limit_still_bounds_the_question_about_sh(tmp_path):
    code = _dxe(tmp_path, 'printf "%s|" "$@" >> "$DOCKLOG"; echo >> "$DOCKLOG"\n')
    _bin(tmp_path, "timeout", 'echo "$1" >> "$TOLOG"; shift; exec "$@"\n')
    subprocess.run([BASH, "-c", code + "dxe 0 c1 nginx -T; dxe 300 c2 nginx -T; dxe 7 c3 nginx -T"],
                   env=_stub_env(tmp_path, "sh", TOLOG=str(tmp_path / "to")), capture_output=True, text=True, timeout=60)
    # docker inspect за id - со своим пределом в 10 с
    assert (tmp_path / "to").read_text().split() == ["10", "30", "0", "10", "30", "300", "10", "7", "7"]


def test_dxe_asks_again_when_the_container_of_that_name_is_another_one(tmp_path):
    # ревью: ответ "есть ли sh" хранился по имени на весь прогон. Контейнер пересоздан под тем же
    # именем из другого образа - ответ старого, и команда шла в новый. Теперь ключ и цель - id
    _bin(tmp_path, "psql", 'echo "out $*"\n')
    code = _dxe(tmp_path, DOCKER_STUB)
    env = _stub_env(tmp_path, "sh")
    new = "c1" + "c" * 62
    run = f'DXSH="{tmp_path}/dxsh"\ndxe 5 c1 psql; echo rc=$?\necho {new} > "$DIDDIR/c1"\ndxe 5 c1 psql; echo rc=$?\n'
    r = subprocess.run([BASH, "-c", code + run], env=env, capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "dk").read_text().splitlines()
    probes = [c for c in calls if c.endswith("|sh|-c|:|")]
    assert probes == [f"exec|{ID['c1']}|sh|-c|:|", f"exec|{new}|sh|-c|:|"], calls
    runs = [c for c in calls if c not in probes]
    assert [c.split("|")[1] for c in runs] == [ID["c1"], new], runs
    assert r.stdout.split() == ["out", "rc=0", "out", "rc=0"], r.stdout + r.stderr
    assert (tmp_path / "dxsh").read_text().split() == [ID["c1"], "sh", new, "sh"]


def test_dxe_without_an_id_goes_by_the_name(tmp_path):
    # среда без docker inspect --type (или чужой ответ) - по имени, как до 0.27
    _bin(tmp_path, "psql", 'echo "out $*"\n')
    code = _dxe(tmp_path, DOCKER_STUB)
    env = _stub_env(tmp_path, "sh")
    (tmp_path / "ids" / "c1").write_text("<no value>\n")
    r = subprocess.run([BASH, "-c", code + f'DXSH="{tmp_path}/dxsh"\ndxe 5 c1 psql; echo rc=$?\n'],
                       env=env, capture_output=True, text=True, timeout=60)
    calls = (tmp_path / "dk").read_text().splitlines()
    assert calls[0] == "exec|c1|sh|-c|:|" and calls[1].startswith("exec|c1|sh|-c|"), calls
    assert r.stdout.split() == ["out", "rc=0"], r.stdout + r.stderr


@pytest.mark.parametrize("name", ["dbstat-setup.sh", "webserver-setup.sh"])
def test_the_answer_about_sh_lives_in_a_file_of_the_run(name):
    # dxe зовется в $(...) - переменная оболочки там не доживает до следующего вызова
    body = _heredoc(_src(name), "HELPER_EOF")
    head = body.split("\ndxe() {", 1)[0]
    assert re.search(r'^DXSH="\$PDIR/sh"', head, re.M) or re.search(r'^DXSH=\$\(mktemp 2>/dev/null\) \|\| DXSH=""$', head, re.M)
    trap = re.search(r"^trap '(rm [^']*)' EXIT$", head, re.M).group(1)
    assert "$PDIR" in trap or '${DXSH:+"$DXSH"}' in trap, trap


@pytest.mark.parametrize("mode", ["sh", *NO_SH])
@pytest.mark.parametrize("conf", ["good", "broken"])
def test_webserver_config_test_in_an_image_without_sh_still_gives_a_verdict(tmp_path, mode, conf):
    # ревью: nginx:alpine без busybox. 88c613e не запускал nginx -t вовсе (сообщение docker про sh в
    # stdout), и строки не было ни для хорошего, ни для сломанного конфига (в 1.8.195 была)
    _bin(tmp_path, "nginx", {
        "good": 'echo "nginx: the configuration file /etc/nginx/nginx.conf syntax is ok" >&2\n'
                'echo "nginx: configuration file /etc/nginx/nginx.conf test is successful" >&2\n',
        "broken": 'echo \'nginx: [emerg] unknown directive "foo" in /etc/nginx/conf.d/x.conf:3\' >&2\n'
                  'echo "nginx: configuration file /etc/nginx/nginx.conf test failed" >&2; exit 1\n'}[conf])
    (tmp_path / "stub").mkdir()
    (tmp_path / "stub" / "docker").write_text("#!/bin/bash\n" + DOCKER_STUB)
    (tmp_path / "stub" / "docker").chmod(0o755)
    body = _heredoc(_src("webserver-setup.sh"), "HELPER_EOF")
    na = re.search(r"^CFG_NA=.*$", body, re.M).group(0)
    code = "\n".join(["set -u", 'CFG=""; CFG_ENVS=(); CFG_CWD=""', na, _defs(body, "cesc", "dxe", "cfg_run"),
                      'cfg_run nginx "container web" dxe 30 c1 nginx -t', 'echo "$CFG"'])
    r = subprocess.run([BASH, "-c", code], env=_stub_env(tmp_path, mode), capture_output=True, text=True, timeout=60)
    want = ('{"server":"nginx","where":"container web","ok":true,"err":""}' if conf == "good" else
            '{"server":"nginx","where":"container web","ok":false,'
            '"err":"[emerg] unknown directive \\"foo\\" in /etc/nginx/conf.d/x.conf:3"}')
    assert r.stdout.strip() == want, r.stdout + r.stderr


def test_webserver_keeps_the_log_map_rows_of_a_container_it_skipped(tmp_path):
    # 0.36 пропускал контейнер у лимита памяти целиком, и при перезаписи карты счетчик его nginx замолкал
    fake, code = _dx(tmp_path, "webserver-setup.sh", "HELPER_EOF", "dx_ok", "container_logs")
    (tmp_path / "sys/fs/cgroup" / CG.lstrip("/") / "memory.current").write_text(str(256 * M - 10 * M))
    (tmp_path / "stub/docker").write_text(
        '#!/bin/sh\ncase "$*" in\n'
        '  *State.Pid*) echo ' + PID + ' ;;\n'
        '  *Mounts*) printf "/var/log/nginx|/srv/app/logs/\\n/etc/nginx|/srv/app/conf\\n" ;;\n'
        '  *LogPath*) echo /var/lib/docker/containers/c1/c1-json.log ;;\n'
        '  *LogConfig*) echo json-file ;;\n  *.Name*) echo /web1 ;;\n  *) echo "<no value>" ;;\nesac\n'
        '[ "$1" = exec ] && echo EXEC >> "$DOCKLOG"\nexit 0\n')
    old = ["docker:web1\ta.example\tweb1\tmain\t\t1", "/srv/app/logs/access.log\tb.example\tweb1\t\t\t1",
           "/var/lib/docker/containers/c1/c1-json.log\tc.example\tweb1\t\t\t1"]
    other = ["docker:other\td.example\tother\t\t\t1", "/srv/app/logsx/access.log\te.example\tx\t\t\t1",
             "/var/log/nginx/access.log\tf.example\thost\t\t\t1", "caddy:host\tg.example\tcaddy"]
    m = tmp_path / "web-logs.tsv"
    m.write_text("\n".join(old[:1] + other[:2] + old[1:] + other[2:]) + "\n")
    code = code.replace("/var/lib/kervax/web-logs.tsv", str(m)) + "NSX_ERR=2\ncontainer_logs c1\n"
    r, _ = _run(tmp_path, code, {"DOCKLOG": str(tmp_path / "dk")})
    assert r.stdout.splitlines() == old, r.stdout + r.stderr
    assert not (tmp_path / "dk").exists() and "docker exec skipped" in r.stderr


def test_dbstat_keeps_its_scratch_files_in_a_directory_of_its_own(tmp_path):
    # 0.24: "$PERR.dx" рядом с mktemp-файлом в /tmp - локальный пользователь создавал его заранее
    # ("<контейнер>\tmemory") и опрос контейнера не шел
    body = _heredoc(_src("dbstat-setup.sh"), "HELPER_EOF")
    head = body[body.index("\nPERR=") - 400:body.index("\nPOD_ADD=")]
    head = "\n".join(x for x in head.split("\n") if x.startswith(("PDIR=", "PERR=", ": >", "trap ")))
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    code = head.replace("/tmp/", f"{tmp}/").replace("$(mktemp)", f"$(mktemp -p {tmp})") + (
        '\nprintf "%s %s\\n" "$PERR" "$(stat -c %a "$(dirname "$PERR")")"\n')
    r = subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=30)
    perr, mode = r.stdout.split()
    assert os.path.dirname(perr) != str(tmp) and mode == "700", r.stdout + r.stderr
    assert list(tmp.iterdir()) == [], list(tmp.iterdir())       # trap убрал каталог целиком


def test_no_helper_enters_a_mount_namespace_but_through_nsx():
    # все места, где запускается код из mount namespace контейнера (queues, workers, webserver, dbstat),
    # идут через nsx; nsenter без него - только сетевой namespace с бинарником хоста
    bad = []
    for name in ("queues-setup.sh", "workers-setup.sh", "webserver-setup.sh", "dbstat-setup.sh"):
        src = _src(name)
        for m in re.finditer(r"^nsx\(\) \{.*?^\}$", src, re.S | re.M):
            src = src.replace(m.group(0), "")
        for line in src.split("\n"):
            code = line.split("#", 1)[0] if line.lstrip().startswith("#") else line
            if re.search(r"\bnsenter\s+(-t|--target)\b", code) and not re.search(r"nsenter -t \S+ -n (--? )?\w", code):
                bad.append((name, line.strip()))
    assert not bad, bad


def test_queues_container_spec_only_for_a_process_of_that_container(tmp_path):
    # cgroup называет тот, кто его создает (systemd-run --user --scope --unit=docker-<id>): процесс
    # пользователя с именем cgroup контейнера не получает пароли из его config.json
    cid = "c" * 64
    bundle = tmp_path / "run/containerd/io.containerd.runtime.v2.task/moby" / cid
    bundle.mkdir(parents=True)
    (bundle / "config.json").write_text('{"process":{"env":["POSTGRES_USER=app"]}}')
    (bundle / "init.pid").write_text("77")
    out = {}
    for name, host in (("same", False), ("spoof", True)):
        d = tmp_path / name
        d.mkdir()
        fake = _proc(d, host=host)
        (fake / "77/ns").mkdir(parents=True)
        (fake / "77/ns/mnt").symlink_to(OWN_NS)
        code = _queues(fake).replace("/run/containerd/io.containerd", f"{tmp_path}/run/containerd/io.containerd")
        r = subprocess.run([BASH, "-c", code + f"spec_of {cid} {PID}\n"], capture_output=True, text=True, timeout=30)
        out[name] = r.stdout.strip()
    assert out["same"] == str(bundle / "config.json"), out
    assert out["spoof"] == "", out


# ---- workers-setup: тот же шаблон ns_as ----

def _workers_code(fake, rootio=None):
    src = _src("workers-setup.sh")
    body = _heredoc(src, "HELPER_EOF")
    code = _lines(body, "HOSTMNT=") + "\n" + _defs(body, "on_host", "roots", "ids_of", "ns_as", "cg_of", "nsx", "root_cat",
                                                   "sup_ini", "sup_call", "sup_here")
    code = "set -u\nCURL_UNIX=1\n" + _sys(code.replace("/proc/", f"{fake}/"), fake)
    if rootio:
        code = f"ROOTIO={rootio}\nROOTIO_PY={sys.executable}\n" + code
    return code + "\n"


def _rootio(tmp, setup):
    text = _heredoc(_src(setup), "ROOTIO_EOF")
    if not text:
        return None  # версия скрипта до rootio
    f = tmp / "rootio.py"
    f.write_text(text + "\n", encoding="utf-8")
    return f


@pytest.mark.parametrize("host", [False, True])
def test_workers_root_never_runs_in_a_mount_namespace_of_somebody_else(tmp_path, host):
    fake = _proc(tmp_path, uid=0, host=host)
    r = subprocess.run([BASH, "-c", _workers_code(fake) + f"ns_as {PID} /usr/bin/env"], capture_output=True,
                       text=True, timeout=30)
    o = r.stdout.split()
    assert o, r.stderr
    if host:
        assert o == ["-n", "-S", "0", "-G", "0"]
    else:
        assert o == ["-m", "-n", "-p", "-S", "65534", "-G", "65534"]


# ---- чтение файлов процесса внутри его корня ----

def _container(tmp):
    """Корень контейнера и файлы хоста, на которые контейнер ставит ссылки."""
    croot = tmp / "croot"
    host = tmp / "hostfiles"
    host.mkdir()
    return croot, host


@pytest.mark.parametrize("escape", ["absolute", "dotdot"])
def test_workers_config_is_read_inside_the_container_root(tmp_path, escape):
    croot, host = _container(tmp_path)
    conf = croot / "etc/supervisor"
    (conf / "conf.d").mkdir(parents=True)
    (conf / "supervisord.conf").write_text(
        "[unix_http_server]\nfile=/run/supervisor.sock\n[include]\nfiles = /etc/supervisor/conf.d/*.conf\n")
    (conf / "conf.d/app.conf").write_text("[program:app]\ncommand=/bin/true\n")
    # абсолютная ссылка внутри контейнера - на его же файл
    (croot / "opt/app").mkdir(parents=True)
    (croot / "opt/app/sup.conf").write_text("[inet_http_server]\nport=127.0.0.1:9001\n")
    (conf / "conf.d/link.conf").symlink_to("/opt/app/sup.conf")
    secret = host / "secret.conf"
    secret.write_text("[supervisorctl]\nserverurl=unix:///run/host.sock\nusername=hostuser\npassword=synthetic-host-pw\n")
    (conf / "conf.d/evil.conf").symlink_to(str(secret) if escape == "absolute"
                                           else "../" * 40 + str(secret).lstrip("/"))
    fake = _proc(tmp_path, root=str(croot))
    rootio = _rootio(tmp_path, "workers-setup.sh")
    r = subprocess.run([BASH, "-c", _workers_code(fake, rootio) + f"TMPD={tmp_path}\nsup_ini {PID} "
                        "/etc/supervisor/supervisord.conf\n"],
                       capture_output=True, text=True, timeout=30,
                       env={**os.environ, "KERVAX_ROOTIO_PROC": str(fake)})
    assert "synthetic-host-pw" not in r.stdout and "/run/host.sock" not in r.stdout, r.stdout
    assert "unix:///run/supervisor.sock" in r.stdout, r.stdout + r.stderr
    assert "http://127.0.0.1:9001" in r.stdout, r.stdout + r.stderr


class _Sock:
    """Unix-сокет, который отвечает 200 и запоминает запросы."""

    def __init__(self, path):
        self.got = []
        self.s = socket.socket(socket.AF_UNIX)
        self.s.bind(str(path))
        self.s.listen(4)
        self.s.settimeout(15)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                c, _ = self.s.accept()
            except OSError:
                return
            with c:
                c.settimeout(5)
                data = b""
                try:
                    while b"\r\n\r\n" not in data:
                        chunk = c.recv(4096)
                        if not chunk:
                            break
                        data += chunk
                    self.got.append(data)
                    c.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: 2\r\n\r\nok")
                except OSError:
                    pass

    def close(self):
        self.s.close()


def _curl_unix():
    curl = shutil.which("curl")
    if not curl:
        return False
    out = subprocess.run([curl, "-q", "--help", "all"], capture_output=True, text=True).stdout
    return "--unix-socket" in out


@pytest.mark.skipif(not _curl_unix(), reason="нужен curl с --unix-socket")
def test_workers_socket_is_reached_inside_the_container_root(tmp_path):
    croot, host = _container(tmp_path)
    (croot / "run").mkdir(parents=True)
    hostsock = _Sock(host / "h.sock")   # сокет хоста (другой supervisord)
    (croot / "run/supervisor.sock").symlink_to(str(host / "h.sock"))
    own = _Sock(croot / "run/own.sock")
    (croot / "var/run").mkdir(parents=True)
    (croot / "var/run/sv.sock").symlink_to("/run/own.sock")   # ссылка внутри контейнера
    fake = _proc(tmp_path, root=str(croot))
    rootio = _rootio(tmp_path, "workers-setup.sh")
    code = _workers_code(fake, rootio) + f"TMPD={tmp_path}\n" + (
        f"sup_call {PID} unix:///run/supervisor.sock kv synthetic-sock-pw '<x/>'; echo rc=$?\n"
        f"sup_call {PID} unix:///var/run/sv.sock kv synthetic-sock-pw '<x/>'; echo rc=$?\n")
    try:
        r = subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "KERVAX_ROOTIO_PROC": str(fake)})
    finally:
        hostsock.close()
        own.close()
    assert hostsock.got == [], hostsock.got   # учетные данные контейнера на сокет хоста не ушли
    assert r.stdout.split() == ["rc=2", "rc=0"], r.stdout + r.stderr
    assert len(own.got) == 1 and b"Authorization: Basic" in own.got[0]


def _web_code(fake, rootio, *names):
    body = _heredoc(_src("webserver-setup.sh"), "HELPER_EOF")
    code = _lines(body, "HOSTMNT=") + "\n" + _defs(body, "cg_of", "nsx", "root_cat", *names)
    code = "set -u\n" + _sys(code.replace("/proc/", f"{fake}/"), fake)
    if rootio:
        code = f"ROOTIO={rootio}\nROOTIO_PY={sys.executable}\n" + code
    return code + "\n"


def test_webserver_pod_nginx_config_is_read_inside_its_root(tmp_path):
    croot, host = _container(tmp_path)
    ng = croot / "etc/nginx"
    for d in ("conf.d", "sites-enabled", "sites-available"):
        (ng / d).mkdir(parents=True)
    (ng / "nginx.conf").write_text("http {\nserver {\nlisten 80;\nserver_name in.example;\n"
                                   "set_real_ip_from 10.0.0.0/8;\nreal_ip_header X-Forwarded-For;\n}\n}\n")
    (ng / "sites-available/site").write_text("server {\nlisten 8080;\nset_real_ip_from 192.0.2.0/24;\n"
                                             "real_ip_header CF-Connecting-IP;\n}\n")
    (ng / "sites-enabled/site").symlink_to("../sites-available/site")
    secret = host / "host.conf"
    secret.write_text("server {\nlisten 81;\nset_real_ip_from 198.51.100.7/32;\nreal_ip_header X-Real-IP;\n}\n")
    (ng / "conf.d/evil.conf").symlink_to(str(secret))
    fake = _proc(tmp_path, root=str(croot))
    rootio = _rootio(tmp_path, "webserver-setup.sh")
    code = _web_code(fake, rootio, "cesc", "extract_realip", "realip_item", "pod_of", "collect_realip_nginx")
    code += f"nginx() {{ return 1; }}\nnginx_container_ids() {{ echo {'a' * 64} {PID}; }}\ncollect_realip_nginx\n"
    r = subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "KERVAX_ROOTIO_PROC": str(fake)})
    assert "198.51.100.7" not in r.stdout, r.stdout
    assert "10.0.0.0/8" in r.stdout and "192.0.2.0/24" in r.stdout, r.stdout + r.stderr


def test_webserver_traefik_static_config_is_read_inside_its_root(tmp_path):
    croot, host = _container(tmp_path)
    (croot / "etc/traefik").mkdir(parents=True)
    (croot / "etc/traefik/dyn.yml").write_text(
        "entryPoints:\n  web:\n    forwardedHeaders:\n      trustedIPs:\n        - 10.1.0.0/16\n")
    secret = host / "traefik.yml"
    secret.write_text("entryPoints:\n  web:\n    forwardedHeaders:\n      trustedIPs:\n        - 198.51.100.9/32\n")
    (croot / "etc/traefik/traefik.yml").symlink_to(str(secret))
    fake = _proc(tmp_path, root=str(croot), comm="traefik\n", cgroup=f"0::/kubepods/pod1/{'b' * 64}\n",
                 cmdline=b"traefik\0--configfile=/etc/traefik/dyn.yml\0")
    rootio = _rootio(tmp_path, "webserver-setup.sh")
    code = _web_code(fake, rootio, "cesc", "realip_item", "words", "pod_of", "label_containers",
                     "collect_realip_traefik")
    code += "collect_realip_traefik\n"
    r = subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "KERVAX_ROOTIO_PROC": str(fake)})
    assert "198.51.100.9" not in r.stdout, r.stdout
    assert "10.1.0.0/16" in r.stdout, r.stdout + r.stderr


def test_rootio_is_the_same_in_both_helpers():
    a = _heredoc(_src("workers-setup.sh"), "ROOTIO_EOF")
    assert a and a == _heredoc(_src("webserver-setup.sh"), "ROOTIO_EOF")


_OPENS = """
import os, sys
real, log = os.open, []
def rec(path, flags, *a, **k):
    log.append((str(path), flags))
    return real(path, flags, *a, **k)
os.open = rec
sys.argv = %r
try:
    exec(compile(open(%r).read(), "rootio", "exec"), {"__name__": "__main__"})
finally:
    sys.stderr.write(repr(log))
"""


def test_rootio_does_not_open_a_device_or_a_fifo_under_a_config_name(tmp_path):
    # 0.8/0.32 открывали файл на чтение до проверки типа: узел устройства или fifo в контейнере
    # открывал root хоста
    croot, _ = _container(tmp_path)
    conf = croot / "etc/nginx/conf.d"
    conf.mkdir(parents=True)
    os.mkfifo(conf / "a.conf")
    (conf / "b.conf").write_text("server_name ok.example;\n")
    odd = {"a.conf"}
    if os.geteuid() == 0:
        os.mknod(conf / "c.conf", 0o600 | stat.S_IFCHR, os.makedev(1, 3))
        odd.add("c.conf")
    fake = _proc(tmp_path, root=str(croot))
    rootio = _rootio(tmp_path, "webserver-setup.sh")
    r = subprocess.run([sys.executable, "-I", "-c", _OPENS % (["rootio", "cat", PID, "1000", "/etc/nginx/conf.d/*.conf"],
                                                              str(rootio))],
                       capture_output=True, text=True, timeout=30, env={**os.environ, "KERVAX_ROOTIO_PROC": str(fake)})
    assert r.stdout.strip() == "server_name ok.example;", r.stdout + r.stderr
    log = ast.literal_eval(r.stderr[r.stderr.rindex("[("):])
    seen = [(p, f) for p, f in log if p in odd]
    assert seen and all(f & os.O_PATH for _, f in seen), seen


def test_rootio_expands_a_pattern_in_any_component(tmp_path):
    # [include] files = /etc/supervisor/*/x.conf раскрывался, пока файлы читались через /proc/PID/root
    croot, _ = _container(tmp_path)
    for d in ("one", "two"):
        (croot / "etc/supervisor" / d).mkdir(parents=True)
        (croot / "etc/supervisor" / d / "x.conf").write_text(f"[program:{d}]\n")
    fake = _proc(tmp_path, root=str(croot))
    rootio = _rootio(tmp_path, "workers-setup.sh")
    r = subprocess.run([sys.executable, "-I", str(rootio), "cat", PID, "1000", "/etc/supervisor/*/x.conf"],
                       capture_output=True, text=True, timeout=30, env={**os.environ, "KERVAX_ROOTIO_PROC": str(fake)})
    assert r.stdout.split() == ["[program:one]", "[program:two]"], r.stdout + r.stderr


def test_webserver_without_python_reads_a_container_config_inside_it(tmp_path):
    # без python3 на хосте 0.32 не читал конфиги контейнеров и подов вовсе (домены, realip, ingress)
    fake = _proc(tmp_path, uid=0)
    _stubs(tmp_path)
    code = _web_code(fake, None) + 'ROOTIO_PY=""\n' + f"root_cat {PID} /etc/nginx/nginx.conf; echo rc=$?\n"
    r, calls = _run(tmp_path, code)
    assert calls, r.stdout + r.stderr
    o = _opts(calls[0])
    # внутри его namespace, root контейнера - как nobody
    assert "-m" in o and o[o.index("-S") + 1] == "65534" and o[o.index("-G") + 1] == "65534", o
    assert calls[0][-1] == "/etc/nginx/nginx.conf"
    # 0.33: sh контейнера шел в его mount и PID namespace, но в cgroup helper-а и сети хоста
    assert "-n" in o and len(_joined(fake)) == 1, (o, r.stderr)


@pytest.mark.parametrize("host", [False, True])
def test_workers_without_python_asks_a_container_supervisord_inside_it(tmp_path, host):
    # без python3 на хосте 0.8 отдавал supervisord контейнера как noconf; теперь его спрашивает его же python
    fake = _proc(tmp_path, uid=0, host=host)
    code = _workers_code(fake) + 'ROOTIO_PY=""\n' + f"sup_here {PID} /etc/supervisord.conf; echo rc=$?\n"
    r = subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=30)
    assert r.stdout.split() == (["rc=0"] if host else ["rc=1"]), r.stdout + r.stderr


# ---- dbstat-setup: config.json пода ----

def test_dbstat_pod_spec_lookup_goes_on_past_a_config_without_a_valid_init(tmp_path):
    # 0.22 выходил на первом config.json без init.pid и до podman в /var/lib не доходил
    cid = "e" * 64
    stale = tmp_path / "run/containerd/io.containerd.runtime.v2.task/moby" / cid
    stale.mkdir(parents=True)
    (stale / "config.json").write_text("{}")
    good = tmp_path / "var/lib/containers/storage/overlay-containers" / cid / "userdata"
    good.mkdir(parents=True)
    (good / "config.json").write_text("{}")
    run = tmp_path / "run/containers/storage/overlay-containers" / cid / "userdata"
    run.mkdir(parents=True)
    (run / "pidfile").write_text("77\n")
    fake = _proc(tmp_path, cgroup=f"0::/machine.slice/libpod-{cid}.scope/container\n")
    (fake / "77/ns").mkdir(parents=True)
    (fake / "77/ns/mnt").symlink_to(OWN_NS)
    body = _heredoc(_src("dbstat-setup.sh"), "HELPER_EOF")
    code = "set -u\n" + (_defs(body, "pod_cfg").replace("/proc/", f"{fake}/").replace(" /run/", f" {tmp_path}/run/")
                         .replace(" /var/lib/", f" {tmp_path}/var/lib/"))
    r = subprocess.run([BASH, "-c", code + f"\npod_cfg {PID}\n"], capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == str(good / "config.json"), r.stdout + r.stderr


@pytest.mark.parametrize("runtime", ["containerd", "crio", "podman"])
def test_dbstat_pod_spec_only_for_a_process_of_that_container(tmp_path, runtime):
    # 0.21 брал config.json по id из имени cgroup: процесс пользователя в cgroup docker-<id>.scope
    # (systemd-run --user --scope) получал окружение пода с паролями
    cid = "d" * 64
    if runtime == "containerd":
        bundle = tmp_path / "run/containerd/io.containerd.runtime.v2.task/k8s.io" / cid
        pidf = "init.pid"
    else:
        bundle = tmp_path / "run/containers/storage/overlay-containers" / cid / "userdata"
        pidf = "pidfile"
    piddir = bundle
    if runtime == "podman":   # config.json у podman - в /var/lib, pidfile - в /run
        bundle = tmp_path / "var/lib/containers/storage/overlay-containers" / cid / "userdata"
        piddir.mkdir(parents=True)
    bundle.mkdir(parents=True)
    (bundle / "config.json").write_text('{"process":{"env":["POSTGRES_PASSWORD=synthetic"]}}')
    body = _heredoc(_src("dbstat-setup.sh"), "HELPER_EOF")
    out = {}
    for name, host, pid in (("same", False, True), ("spoof", True, True), ("nopid", False, False)):
        d = tmp_path / name
        d.mkdir()
        fake = _proc(d, host=host, cgroup=f"0::/user.slice/docker-{cid}.scope\n")
        (fake / "77/ns").mkdir(parents=True)
        (fake / "77/ns/mnt").symlink_to(OWN_NS)
        if pid:
            (piddir / pidf).write_text("77\n")
        elif (piddir / pidf).exists():
            (piddir / pidf).unlink()
        code = "set -u\n" + (_defs(body, "pod_cfg").replace("/proc/", f"{fake}/").replace(" /run/", f" {tmp_path}/run/")
                             .replace(" /var/lib/", f" {tmp_path}/var/lib/"))
        r = subprocess.run([BASH, "-c", code + f"\npod_cfg {PID}\n"], capture_output=True, text=True, timeout=30)
        out[name] = r.stdout.strip()
    assert out["same"] == str(bundle / "config.json"), out
    assert out["spoof"] == "" and out["nopid"] == "", out
