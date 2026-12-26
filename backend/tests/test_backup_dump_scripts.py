"""The generated dump scripts (backup-setup 0.62): what is published, what is rotated, and that a
script of any older helper is rebuilt.

A nightly dump of a stopped container used to "succeed" with an empty archive, and the rotation
removed the good dumps one by one. Everything here runs the real installer and the real generated
scripts in a private root-owned tree; the databases are stubs, names are synthetic.
"""
import base64
import contextlib
import gzip
import io
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest

from tests.test_backup_dump_paths_security import installed, setup_dump  # noqa: F401

FIXTURES = Path(__file__).parent / "fixtures" / "dump_scripts"
SRC = (Path(__file__).resolve().parents[2] / "agent" / "backup-setup.sh").read_text(encoding="utf-8")

pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="the isolated installer needs real Linux root ownership",
)

DOCKER = r"""#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
state = os.environ.get("FX_STATE", "running")
if args[0] == "info":
    sys.exit(1 if state == "nodocker" else 0)
if args[0] == "inspect":
    if state in ("gone", "nodocker"):
        sys.exit(1)
    if ".State.Status" in " ".join(args):
        print(state)
    elif ".Config.Env" in " ".join(args):
        print("POSTGRES_USER=owner")
    elif ".State.Pid" in " ".join(args):
        print(os.environ.get("FX_PID", "0"))
    sys.exit(0)
assert args.pop(0) == "exec", sys.argv
user = ""
if args[0] == "-u":
    user = args[1]; del args[:2]
if args[0] == "-i":
    args.pop(0)
args.pop(0)
if state != "running":
    sys.exit(1)
if args[:2] == ["sh", "-c"]:  # the password form: sh -c '<snippet> exec "$@"' sh <command>
    if user == "" and os.environ.get("FX_COUNT"):
        open(os.environ["FX_COUNT"], "a").write("password form\n")
    os.execvp("sh", args)
os.execvp(args[0], args)
"""


def tool(scratch, name, text):
    path = scratch / "bin" / name
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)


def stubs_first(scratch, helper):
    """the helper puts the system directories first: a real sudo, pg_dump or cp there would be taken"""
    code = helper.read_text(encoding="utf-8")
    assert code.count('export PATH="') == 1
    helper.write_text(code.replace('export PATH="', f'export PATH="{scratch}/bin:'), encoding="utf-8")


def environ(scratch, **extra):
    return {**os.environ, "PATH": f"{scratch}/bin{os.pathsep}{os.environ['PATH']}", **extra}


def run(path, env, timeout=60):
    return subprocess.run(["bash", str(path)], env=env, capture_output=True, text=True, timeout=timeout)


def config(helper, env):
    out = subprocess.run(["bash", str(helper), "get-config"], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def slots(helper, env):
    return {d["engine"] + ("@" + d["container"] if d["container"] else ""): d for d in config(helper, env)["dumps"]}


def pg_tools(scratch):
    tool(scratch, "docker", DOCKER)
    tool(scratch, "sudo", '#!/bin/sh\nshift 2\nexec "$@"\n')
    tool(scratch, "pg_dumpall", "#!/bin/sh\n[ -z \"$FX_FAIL\" ] || exit 1\necho '-- roles'\n")
    tool(scratch, "psql", "#!/bin/sh\ncase \"$*\" in *'select 1'*) echo 1 ;; *) printf 'appdb\\0' ;; esac\n")
    tool(scratch, "pg_dump", r"""#!/bin/sh
[ "$1" != --version ] || { echo "pg_dump (PostgreSQL) ${FX_PG:-16.4}"; exit 0; }
# PostgreSQL 9.2 of CentOS 7 has no -d
case " $FX_PG $* " in *" 9.2 "*" -d "*) echo "pg_dump: invalid option -- 'd'" >&2; exit 1 ;; esac
case " $* " in
  *" -C "*) cat <<'SQL'
--
-- PostgreSQL database dump
--

SET client_encoding = 'UTF8';
SET lock_timeout = 0;

--
-- Name: appdb; Type: DATABASE; Schema: -; Owner: app
--

CREATE DATABASE appdb WITH TEMPLATE = template0 ENCODING = 'UTF8' LOCALE = 'C';


ALTER DATABASE appdb OWNER TO app;

\connect appdb

SET lock_timeout = 0;

--
-- Name: DATABASE appdb; Type: ACL; Schema: -; Owner: app
--

REVOKE CONNECT,TEMPORARY ON DATABASE appdb FROM PUBLIC;


--
-- Name: public; Type: SCHEMA; Schema: -; Owner: app
--

CREATE SCHEMA public;

--
-- Name: appdb; Type: DATABASE PROPERTIES; Schema: -; Owner: app
--

ALTER DATABASE appdb SET search_path TO 'app';


\connect appdb

--
-- PostgreSQL database dump complete
--
SQL
  exit 0 ;;
esac
if [ -n "$FX_CUT" ] && [ ! -e "$FX_CUT" ]; then
  : > "$FX_CUT"; printf -- '--\n-- PostgreSQL database dump\n--\nhalf of the data\n'; exit 1
fi
printf -- '--\n-- PostgreSQL database dump\n--\nthe data\n--\n-- PostgreSQL database dump complete\n--\n'
""")


def pg_run_dir(base, name):
    d = base / name
    d.mkdir(parents=True)
    (d / "appdb.sql.gz").write_bytes(gzip.compress(b"-- PostgreSQL database dump\ngood\n-- PostgreSQL database dump complete\n"))
    (d / "globals.sql.gz").write_bytes(gzip.compress(b"-- PostgreSQL database cluster dump\n-- PostgreSQL database cluster dump complete\n"))
    return d


# ---------------------------------------------------------------- rotation and removal

def test_host_dump_rotates_and_removes_only_its_own_runs(installed):
    """container slots live next to the runs of the host slot, and people keep things there too"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    for container in ("", "app-pg"):
        assert setup_dump(helper, scratch / "backup", container=container, engine="pg").returncode == 0
    base = scratch / "backup/pg"
    for day in range(1, 5):
        pg_run_dir(base, f"2026010{day}-000000")
        pg_run_dir(base / "app-pg", f"2026010{day}-000000")
    foreign = [base / "before the upgrade", base / "20260101-000000 copy", base / "20260101",
               base / "app-pg" / "keep me 20260101-000000"]
    for d in foreign:
        d.mkdir()
        (d / "a file.sql.gz").write_bytes(b"kept")
    (base / "20250101-000000").symlink_to(foreign[0], target_is_directory=True)

    result = run(scratch / "lib65/dumps.d/pg.sh", env)

    assert result.returncode == 0, result.stderr
    runs = sorted(p.name for p in base.iterdir() if re.fullmatch(r"\d{8}-\d{6}", p.name) and not p.is_symlink())
    assert runs[0] == "20260104-000000" and len(runs) == 2  # the new one and the best of the old
    assert all((d / "a file.sql.gz").read_bytes() == b"kept" for d in foreign)
    assert (base / "20250101-000000").is_symlink()
    assert len([p for p in (base / "app-pg").iterdir()]) == 5  # nothing of the other slot

    state = slots(helper, env)
    assert state["pg"]["files"] == 5 and state["pg@app-pg"]["files"] == 8  # 3 new files and 2 old ones

    removed = subprocess.run(["bash", str(helper), "dump-remove", "pg"], env=env, capture_output=True, text=True)
    assert removed.returncode == 0, removed.stderr
    assert "no file backup" in removed.stdout  # nothing else holds them, and it says so
    assert not [p for p in base.iterdir() if re.fullmatch(r"\d{8}-\d{6}", p.name) and not p.is_symlink()]
    assert all((d / "a file.sql.gz").read_bytes() == b"kept" for d in foreign)
    assert len([p for p in (base / "app-pg").iterdir()]) == 5
    assert "pg" not in slots(helper, env) and slots(helper, env)["pg@app-pg"]["files"] == 8


def test_archives_with_nothing_inside_do_not_count_and_do_not_push_out_good_ones(installed):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="app-pg", engine="pg").returncode == 0
    base = scratch / "backup/pg/app-pg"
    good = pg_run_dir(base, "20260101-000000")
    for day in (2, 3, 4):  # what the old script left for a stopped container
        d = base / f"2026010{day}-000000"
        d.mkdir()
        (d / "globals.sql.gz").write_bytes(gzip.compress(b""))
    d = base / "20260105-000000"
    d.mkdir()
    (d / "globals.sql.gz").write_bytes(gzip.compress(b"-- roles\n"))
    (d / "appdb.sql.gz").write_bytes(gzip.compress(b""))

    before = slots(helper, env)["pg@app-pg"]
    assert before["files"] == 2 and before["last_ts"] == int((good / "appdb.sql.gz").stat().st_mtime)

    assert run(scratch / "lib65/dumps.d/pg@app-pg.sh", env).returncode == 0
    left = sorted(p.name for p in base.iterdir())
    assert left[0] == "20260101-000000" and len(left) == 2


@pytest.mark.parametrize("state,why", [("exited", "stopped"), ("gone", "gone")])
def test_stopped_or_removed_container_is_an_error_told_once(installed, state, why):
    scratch, helper = installed
    pg_tools(scratch)
    assert setup_dump(helper, scratch / "backup", container="app-pg", engine="pg").returncode == 0
    base = scratch / "backup/pg/app-pg"
    for day in (1, 2):
        pg_run_dir(base, f"2026010{day}-000000")
    env = environ(scratch, FX_STATE=state)
    script = scratch / "lib65/dumps.d/pg@app-pg.sh"

    result = run(script, env)
    assert result.returncode != 0 and "app-pg" in result.stderr
    assert len(list(base.iterdir())) == 2
    error = scratch / "lib65/dumps.d/pg@app-pg.error"
    first = error.read_text()
    assert first.strip().split("\t")[1] == why
    assert slots(helper, env)["pg@app-pg"]["error_why"] == why
    error.write_text(first.replace(first.split("\t")[0], "1000"))
    assert run(script, env).returncode != 0
    assert error.read_text().startswith("1000\t")  # the same event, not a new one every night

    assert run(script, environ(scratch)).returncode == 0
    assert not error.exists()


def test_a_broken_container_session_is_not_glued_to_a_second_one(installed):
    scratch, helper = installed
    pg_tools(scratch)
    assert setup_dump(helper, scratch / "backup", container="app-pg", engine="pg").returncode == 0
    base = scratch / "backup/pg/app-pg"
    pg_run_dir(base, "20260101-000000")
    env = environ(scratch, FX_CUT=str(scratch / "cut"))
    result = run(scratch / "lib65/dumps.d/pg@app-pg.sh", env)
    assert result.returncode != 0 and "database appdb" in result.stderr
    assert [p.name for p in base.iterdir()] == ["20260101-000000"]
    # the next night
    assert run(scratch / "lib65/dumps.d/pg@app-pg.sh", env).returncode == 0
    new = max(base.iterdir())
    assert gzip.decompress((new / "appdb.sql.gz").read_bytes()).count(b"-- PostgreSQL database dump\n") == 1


def test_owner_grants_and_settings_of_the_database_are_kept_apart(installed):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    assert run(scratch / "lib65/dumps.d/pg.sh", env).returncode == 0
    new = next(p for p in (scratch / "backup/pg").iterdir())
    props = gzip.decompress((new / "create+databases.sql.gz").read_bytes()).decode()
    for line in ("CREATE DATABASE appdb WITH TEMPLATE", "ALTER DATABASE appdb OWNER TO app;",
                 "REVOKE CONNECT,TEMPORARY ON DATABASE appdb FROM PUBLIC;", "ALTER DATABASE appdb SET search_path"):
        assert line in props
    # nothing that would connect to a live database or write into one
    assert "\\connect" not in props and "SCHEMA public" not in props
    assert b"CREATE DATABASE" not in gzip.decompress((new / "appdb.sql.gz").read_bytes())


@pytest.mark.parametrize("container", ["", "kv-cont"])
def test_pg_dump_9_2_without_the_d_option(installed, container):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch, FX_PG="9.2")
    assert setup_dump(helper, scratch / "backup", container=container, engine="pg").returncode == 0
    slot = "pg@kv-cont" if container else "pg"
    result = run(scratch / f"lib65/dumps.d/{slot}.sh", env)
    assert result.returncode == 0 and "invalid option" not in result.stderr, result.stderr
    assert len(list((scratch / "backup" / slot.replace("@", "/")).glob("*/appdb.sql.gz"))) == 1


@pytest.mark.parametrize("container", ["", "kv-cont"])
def test_the_probe_of_postgres_calls_what_the_dump_calls(installed, container):
    """The probe went through pg_dumpall alone: dump-setup said OK about a pg_dump that could not run"""
    scratch, helper = installed
    pg_tools(scratch)
    stubs_first(scratch, helper)
    log = scratch / "calls"
    for name in ("pg_dumpall", "psql", "pg_dump"):
        path = scratch / "bin" / name
        path.write_text(path.read_text().replace("#!/bin/sh\n", f'#!/bin/sh\necho "{name} $*" >> {log}\n', 1))
    code = helper.read_text(encoding="utf-8").rsplit('\ncase "${1:-}" in\n', 1)[0]
    code = code.replace("dump_probe() { return 0; }", "")
    env = environ(scratch)

    def probe():
        log.unlink(missing_ok=True)
        got = subprocess.run(["bash", "-s"], input=f"{code}\ndump_probe pg {container}\n", env=env, capture_output=True, text=True, timeout=60)
        return got, log.read_text().splitlines()

    got, calls = probe()
    assert got.returncode == 0 and not got.stdout, got.stdout + got.stderr
    assert setup_dump(helper, scratch / "backup", container=container, engine="pg").returncode == 0
    log.unlink()
    assert run(scratch / "lib65/dumps.d" / ("pg@kv-cont.sh" if container else "pg.sh"), env).returncode == 0
    dumped = log.read_text().splitlines()
    assert [c.replace("--schema-only ", "") for c in calls] == [c for c in dumped if " -C " not in c and c != "pg_dump --version"]
    tool(scratch, "pg_dump", "#!/bin/sh\necho 'pg_dump: no such option' >&2\nexit 1\n")
    got = subprocess.run(["bash", "-s"], input=f"{code}\ndump_probe pg {container}\n", env=env, capture_output=True, text=True, timeout=60)
    assert got.returncode != 0 and "no such option" in got.stderr


def test_leftovers_of_a_killed_run_are_removed_by_the_next_one(installed):
    scratch, helper = installed
    pg_tools(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    left = scratch / "backup/pg/.partial-20260101-000000"
    left.mkdir()
    (left / "appdb.sql.gz").write_bytes(b"cut off")
    assert run(scratch / "lib65/dumps.d/pg.sh", environ(scratch)).returncode == 0
    assert not left.exists()
    assert not [p for p in (scratch / "backup/pg").iterdir() if p.name.startswith(".")]


# ---------------------------------------------------------------- Kubernetes

def k3s(scratch, tmp, body):
    tool(scratch, "k3s", f"#!/bin/sh\n{body}\n")
    ctl = scratch / "bin/systemctl"
    ctl.write_text(ctl.read_text().replace('case "$1" in ', f'case "$1" in show) echo "ExecStart={{ argv[]=k3s server --data-dir {tmp} ; }}"; exit 0;; '))


def tar_names(path):
    with tarfile.open(path) as archive:
        return {Path(m.name).name: archive.extractfile(m).read() for m in archive if m.isfile()}


def test_k8s_failed_or_empty_snapshot_is_an_error(installed):
    scratch, helper = installed
    data = scratch / "k3s-data"
    (data / "server/db/etcd/member").mkdir(parents=True)
    (data / "server/token").write_text("K10synthetic::server:token\n")
    k3s(scratch, data, "echo 'level=fatal msg=\"etcd datastore disabled\"' >&2; exit ${FX_RC:-1}")
    assert setup_dump(helper, scratch / "backup", container="", engine="k8s").returncode == 0
    base = scratch / "backup/k8s"
    old = base / "cluster-20260101-000000.tar.gz"
    with tarfile.open(old, "w:gz") as archive:
        info = tarfile.TarInfo("cluster/snap")
        info.size = 4
        archive.addfile(info, io.BytesIO(b"etcd"))
    with tarfile.open(base / "cluster-20260102-000000.tar.gz", "w:gz") as archive:
        info = tarfile.TarInfo("cluster")
        info.type = tarfile.DIRTYPE
        archive.addfile(info)
    for rc in ("1", "0"):  # a failure, and a command that says yes and leaves nothing
        env = environ(scratch, FX_RC=rc)
        result = run(scratch / "lib65/dumps.d/k8s.sh", env)
        assert result.returncode != 0, result.stdout
        assert ("etcd datastore disabled" if rc == "1" else "snapshot is empty") in result.stderr
        assert old.exists()
    state = slots(helper, env)["k8s"]
    assert state["files"] == 1 and state["last_ts"] == int(old.stat().st_mtime) and state["error_ts"] > 0


def test_k3s_on_sqlite_is_dumped_with_its_token(installed):
    scratch, helper = installed
    data = scratch / "k3s-data"
    (data / "server/db").mkdir(parents=True)
    (data / "server/token").write_text("K10synthetic::server:token\n")
    db = sqlite3.connect(data / "server/db/state.db")
    db.execute("pragma journal_mode=wal")
    db.execute("create table kine(name text)")
    db.execute("insert into kine values('/registry/pods/default/web')")
    db.commit()  # stays open, in the WAL: a plain copy of the file would miss it
    k3s(scratch, data, "exit 1")
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="k8s").returncode == 0
    result = run(scratch / "lib65/dumps.d/k8s.sh", env)
    assert result.returncode == 0, result.stderr
    files = tar_names(next((scratch / "backup/k8s").glob("cluster-*.tar.gz")))
    assert set(files) == {"token", "state.db"}
    assert files["token"] == b"K10synthetic::server:token\n"
    copy = scratch / "copy.db"
    copy.write_bytes(files["state.db"])
    assert sqlite3.connect(copy).execute("select name from kine").fetchall() == [("/registry/pods/default/web",)]
    db.close()

    (data / "server/db/state.db").write_bytes(b"not a database at all" * 500)
    result = run(scratch / "lib65/dumps.d/k8s.sh", env)
    assert result.returncode != 0 and "SQLite copy" in result.stderr
    assert len(list((scratch / "backup/k8s").glob("cluster-*.tar.gz"))) == 1


@pytest.mark.parametrize("message,rc", [
    ("open /etc/k0s/k0s.yaml: no such file or directory", 0),
    ("something else is broken", 1),
])
def test_k0s_without_a_config_file_is_dumped(installed, message, rc):
    """"k0s backup" wants the config file; a cluster on the defaults has none, and must not get one."""
    scratch, helper = installed
    message = message.replace("/etc/", re.search(r"open (\S+)/k0s/k0s.yaml: no such", helper.read_text()).group(1) + "/")
    tool(scratch, "k0s", f"#!/bin/sh\necho 'Error: {message}' >&2\nexit 1\n")
    tool(scratch, "unshare", '#!/bin/sh\nwhile [ "$1" != _ ]; do shift; done\necho "$3" > "$2/k0s_backup.tar.gz"\n')
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="k8s").returncode == 0
    result = run(scratch / "lib65/dumps.d/k8s.sh", env)
    assert result.returncode == rc, result.stderr
    made = list((scratch / "backup/k8s").glob("cluster-*.tar.gz"))
    if rc:
        assert message in result.stderr and not made
    else:
        assert tar_names(made[0]) == {"k0s_backup.tar.gz": b"etcd\n"}


# ---------------------------------------------------------------- MySQL

@pytest.mark.parametrize("denied,flags,warn", [
    ("", {"--routines", "--events"}, ""),
    ("--events", {"--routines"}, "events"),
    ("--routines", {"--events"}, "routines"),
    ("--routines --events", set(), "routines events"),
])
def test_mysql_dumps_routines_and_events_when_the_account_may(installed, denied, flags, warn):
    scratch, helper = installed
    tool(scratch, "docker", DOCKER)
    for name in ("mysqldump", "mariadb-dump"):
        tool(scratch, name, """#!/bin/bash
for f in $FX_DENIED; do case " $* " in *" $f "*) echo "-- MySQL dump"; echo "Access denied" >&2; exit 2 ;; esac; done
echo "-- MySQL dump"; echo "-- called with $*"
""")
    env = environ(scratch, FX_DENIED=denied)
    assert setup_dump(helper, scratch / "backup", container="app-db", engine="mysql").returncode == 0
    result = run(scratch / "lib65/dumps.d/mysql@app-db.sh", env)
    assert result.returncode == 0, result.stderr
    text = gzip.decompress(next((scratch / "backup/mysql/app-db").iterdir()).read_bytes()).decode()
    assert text.count("-- MySQL dump") == 1
    called = set(text.split("called with", 1)[1].split())
    assert called & {"--routines", "--events"} == flags and "--no-data" not in called
    assert slots(helper, env)["mysql@app-db"]["warn"] == warn


def test_mysql_dump_has_its_last_line_whatever_my_cnf_says(installed):
    """skip-comments in a my.cnf: a whole dump had no "Dump completed" and was reported as cut off"""
    scratch, helper = installed
    tool(scratch, "docker", DOCKER)
    for name in ("mysqldump", "mariadb-dump"):
        tool(scratch, name, """#!/bin/bash
case " $* " in *" --comments "*) c=1 ;; *) c= ;; esac
[ -z "$c" ] || echo "-- MySQL dump 10.13"
echo "CREATE TABLE t (i int);"
[ -z "$c" ] || echo "-- Dump completed on 2026-01-01"
""")
    assert setup_dump(helper, scratch / "backup", container="app-db", engine="mysql").returncode == 0
    result = run(scratch / "lib65/dumps.d/mysql@app-db.sh", environ(scratch))
    assert result.returncode == 0, result.stderr
    text = gzip.decompress(next((scratch / "backup/mysql/app-db").iterdir()).read_bytes()).decode()
    assert text.startswith("-- MySQL dump") and text.endswith("-- Dump completed on 2026-01-01\n")


# ---------------------------------------------------------------- Neo4j

NEO4J_DOCKER = r"""#!/bin/bash
S=$FX_DIR/up
case "$1" in
  info) exit 0 ;;
  inspect) case "$*" in *Running*) [ -e "$S" ] && echo true || echo false ;; *Image*) echo neo4j ;; esac ;;
  stop) rm -f "$S" ;;
  start) touch "$S" ;;
  rm) exit 0 ;;
  run) [ -z "$FX_SLOW" ] || { touch "$FX_DIR/dumping"; sleep "$FX_SLOW"; }
       [ -z "$FX_FAIL" ] || { echo "no space" >&2; exit 1; }
       for a; do case "$a" in *:/kvdump) echo data > "${a%:/kvdump}/neo4j.dump" ;; esac; done ;;
esac
"""


@pytest.mark.parametrize("client", [True, False])
def test_clickhouse_image_without_a_shell_is_read_by_its_own_program(installed, client):
    """the official image has no sh since 26.x: "printed nothing" was all the panel showed"""
    scratch, helper = installed
    tool(scratch, "docker", r"""#!/bin/bash
[ "$1" = inspect ] && { case "$*" in *State.Status*) echo running ;; esac; exit 0; }
[ "$1" = exec ] || exit 1
shift 2
if [ "$1" != clickhouse ] || [ -n "$FX_NOCLIENT" ]; then
  echo "OCI runtime exec failed: exec: \"$1\": executable file not found in \$PATH"; exit 127
fi
case "$2" in
  extract-from-config) echo /data/ch/ ;;
  local) case "$*" in
      *"select 1") echo 1 ;;
      *"file('/data/ch/metadata/*.sql'"*"file('/data/ch/metadata/*/*.sql'"*)
        printf '\036S\n\n\036D shop\nATTACH DATABASE _ UUID '"'u'"'\nENGINE = Atomic\n\n'
        printf '\n\036T shop t%%2C1\nATTACH TABLE _\n(\n    `a` UInt32\n)\nENGINE = Memory\n\n' ;;
      *) exit 9 ;; esac ;;
  *) exit 9 ;;
esac
""")
    env = environ(scratch, FX_NOCLIENT="" if client else "1")
    out = subprocess.run(["bash", str(helper), "dump-setup", "ch", "app-ch"], env=env, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stdout + out.stderr
    got = run(scratch / "lib65/dumps.d/ch@app-ch.sh", env)
    if not client:
        assert got.returncode != 0 and "executable file not found" in got.stderr, got.stdout + got.stderr
        assert not list((scratch / "backup/ch/app-ch").iterdir())
        return
    assert got.returncode == 0, got.stdout + got.stderr
    (dump,) = (scratch / "backup/ch/app-ch").glob("*.sql.gz")
    text = gzip.decompress(dump.read_bytes()).decode()
    assert "CREATE DATABASE IF NOT EXISTS `shop` UUID 'u'" in text and "CREATE TABLE `shop`.`t,1`" in text, text


def test_two_refreshes_at_once_do_not_take_each_others_file(installed):
    """cron refreshes the report every minute; a command of the panel at that moment came back as failed"""
    scratch, helper = installed
    env = environ(scratch)
    runs = [subprocess.Popen(["bash", str(helper), "refresh"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            for _ in range(8)]
    assert [(p.communicate(timeout=60)[0], p.returncode) for p in runs] == [(b"", 0)] * 8
    assert not list(scratch.rglob("backup-config.json.*"))


def neo4j(installed, up=True):
    scratch, helper = installed
    tool(scratch, "docker", NEO4J_DOCKER)
    state = scratch / "neo"
    state.mkdir()
    if up:
        (state / "up").touch()
    assert setup_dump(helper, scratch / "backup", container="app-neo", engine="neo4j").returncode == 0
    return scratch, helper, state, scratch / "lib65/dumps.d/neo4j@app-neo.sh"


@pytest.mark.parametrize("up", [True, False])
@pytest.mark.parametrize("fail", ["", "1"])
def test_neo4j_is_left_as_it_was(installed, up, fail):
    scratch, helper, state, script = neo4j(installed, up)
    result = run(script, environ(scratch, FX_DIR=str(state), FX_FAIL=fail))
    assert (result.returncode != 0) == bool(fail), result.stderr
    assert (state / "up").exists() == up
    assert not (scratch / "lib65/dumps.d/neo4j@app-neo.stopped").exists()


@pytest.mark.parametrize("how", [signal.SIGTERM, signal.SIGKILL])
def test_neo4j_comes_back_after_an_interrupted_dump(installed, how):
    scratch, helper, state, script = neo4j(installed)
    env = environ(scratch, FX_DIR=str(state), FX_SLOW="30")
    process = subprocess.Popen(["bash", str(script)], env=env, start_new_session=True)
    for _ in range(200):
        if (state / "dumping").exists():
            break
        time.sleep(0.05)
    assert not (state / "up").exists()
    os.killpg(process.pid, how)  # systemd signals the whole cgroup
    process.wait(timeout=30)
    if how == signal.SIGKILL:  # nothing could run: the next refresh does it
        # the helper looks into the system directories first: the stub has to come before a real docker
        helper.write_text(helper.read_text().replace('export PATH="', f'export PATH="{scratch}/bin:', 1))
        assert not (state / "up").exists()
        refresh(helper, env)
    assert (state / "up").exists()
    assert not (scratch / "lib65/dumps.d/neo4j@app-neo.stopped").exists()


# ---------------------------------------------------------------- scripts of older helpers

def old_script(scratch, name, slot, out, keep=5):
    """a script an older helper really generated, moved into the scratch tree"""
    text = (FIXTURES / name).read_text(encoding="utf-8")
    text = text.replace("/lib65/kervax", str(scratch / "lib65"))
    text = re.sub(r"^OUT=/.*$", f"OUT={out}", text, count=1, flags=re.M)
    text = re.sub(r"^KEEP=.*$", f"KEEP={keep}", text, count=1, flags=re.M)
    path = scratch / "lib65/dumps.d" / f"{slot}.sh"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o700)
    return path


def refresh(helper, env):
    out = subprocess.run(["bash", str(helper), "refresh"], env=env, capture_output=True, text=True, timeout=90)
    assert out.returncode == 0, out.stderr


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("pg@*.sh")))
def test_every_old_postgres_body_is_rebuilt(installed, name):
    """the reported case: the marker says 0.61, the script is from the first versions"""
    scratch, helper = installed
    pg_tools(scratch)
    out = scratch / "backup/pg/kv-cont"
    out.mkdir(parents=True)
    script = old_script(scratch, name, "pg@kv-cont", out)
    os.utime(script, (1_700_000_000, 1_700_000_000))
    before = script.read_text()
    refresh(helper, environ(scratch))

    text = script.read_text()
    assert "# kervax-dump-script: " in text and f"OUT={out}\nKEEP=5\nCONT=kv-cont\nKT=''\n" in text
    assert int(script.stat().st_mtime) == 1_700_000_000  # "enabled since" of the panel
    assert script.with_name(script.name + ".kervax-prev").read_text() == before
    # a slot without .meta gets it back
    assert (scratch / "lib65/dumps.d/pg@kv-cont.meta").read_text().startswith(f"dir={out}\nkeep=5\n")
    pg_run_dir(out, "20260101-000000")
    assert run(script, environ(scratch, FX_STATE="exited")).returncode != 0
    assert [p.name for p in out.iterdir()] == ["20260101-000000"]
    assert run(script, environ(scratch)).returncode == 0
    refresh(helper, environ(scratch))
    assert script.read_text() == text
    assert slots(helper, environ(scratch))["pg@kv-cont"]["legacy"] == ""


def test_paused_slot_stays_paused_and_edited_ones_are_reported(installed):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    name = sorted(p.name for p in FIXTURES.glob("pg@*.sh"))[0]
    paused = old_script(scratch, name, "pg@kv-cont", scratch / "backup/pg/kv-cont")
    paused.chmod(0o600)
    kept = {}
    for slot, change in (("pg@edited", lambda t: t + "curl -fsS https://monitor.example/ping\n"),
                         ("pg@foreign", lambda t: t.replace("# generated by kervax", "# based on kervax")),
                         ("pg@writable", lambda t: t)):
        path = old_script(scratch, name, slot, scratch / "backup/pg/x")
        path.write_text(change(path.read_text().replace("kv-cont", slot[3:])))
        path.chmod(0o722 if slot == "pg@writable" else 0o700)
        kept[slot] = path.read_text()
    fresh = setup_dump(helper, scratch / "backup", container="fresh", engine="pg")
    assert fresh.returncode == 0
    new = scratch / "lib65/dumps.d/pg@fresh.sh"
    new.write_text(new.read_text().replace("KEEP=2", "KEEP=20"))  # edited after 0.62
    for _ in range(2):
        refresh(helper, env)
    assert "# kervax-dump-script: " in paused.read_text() and stat.S_IMODE(paused.stat().st_mode) == 0o600
    state = slots(helper, env)
    assert {s: state[s]["legacy"] for s in state} == {
        "pg@kv-cont": "", "pg@edited": "edited", "pg@foreign": "foreign", "pg@writable": "unsafe", "pg@fresh": "edited"}
    for slot in ("pg@foreign", "pg@writable"):
        assert (scratch / f"lib65/dumps.d/{slot}.sh").read_text() == kept[slot]
    assert "monitor.example/ping" in (scratch / "lib65/dumps.d/pg@edited.sh").read_text()
    assert "KEEP=20" in new.read_text()
    out = subprocess.run(["bash", str(helper), "dump-legacy"], env=env, capture_output=True, text=True).stdout
    assert sorted(out.split("\n")[:-1]) == ["pg@edited edited", "pg@foreign foreign", "pg@fresh edited", "pg@writable unsafe"]
    # set again in the panel, it is ours
    assert setup_dump(helper, scratch / "backup", container="edited", engine="pg").returncode == 0
    assert slots(helper, env)["pg@edited"]["legacy"] == ""


# What scripts that are not ours left on the nodes: the single file of the old helpers, archives of the
# owner's own program behind a link, runs in directories of their own
OWN = {
    "single": ("pg_dumpall-20260102-030405.sql.gz", b"-- PostgreSQL database cluster dump\n\n-- PostgreSQL database cluster dump complete\n"),
    "tar": ("pg-20260102T030405Z-0a1b2c3d.tar.gz", None),
    "nested": ("2026-01-02/appdb.sql.gz", b"-- PostgreSQL database dump\n\n-- PostgreSQL database dump complete\n"),
}


def own_dump(directory, kind, when):
    name, body = OWN[kind]
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if body is None:
        with tarfile.open(path, "w:gz") as archive:
            info = tarfile.TarInfo("appdb.dump")
            info.size = 4
            archive.addfile(info, io.BytesIO(b"PGDM"))
    else:
        path.write_bytes(gzip.compress(body))
    os.utime(path, (when, when))
    return path


def own_script(scratch, helper, how, container="own"):
    """Слот, скрипт которого helper не писал: ссылка на программу владельца или правка руками."""
    assert setup_dump(helper, scratch / "backup", container=container, engine="pg").returncode == 0
    script = scratch / f"lib65/dumps.d/pg@{container}.sh"
    if how == "link":
        target = scratch / "archive.py"
        target.write_text("#!/usr/bin/env python3\n")
        target.chmod(0o755)
        script.unlink()
        script.symlink_to(target)
    else:
        script.write_text(script.read_text().replace("KEEP=2", "KEEP=3"))
    return script


@pytest.mark.parametrize("how", ["link", "edited"])
@pytest.mark.parametrize("kind", sorted(OWN))
def test_dumps_of_a_script_that_is_not_ours_are_counted_by_any_name(installed, how, kind):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    own_script(scratch, helper, how)
    directory = scratch / "backup/pg/own"
    when = int(time.time()) - 3600
    refresh(helper, env)
    got = slots(helper, env)["pg@own"]
    assert (got["files"], got["last_ts"]) == (0, 0)  # no dump at all is still seen
    path = own_dump(directory, kind, when)
    fresh = directory / "empty.sql.gz"
    fresh.write_bytes(gzip.compress(b""))  # nothing in it: not a fresh dump
    partial = directory / ".partial/x.sql.gz"
    partial.parent.mkdir()
    partial.write_bytes(gzip.compress(b"unfinished"))
    trap = directory / "x\n9999999999 BASH_VERSINFO[$(touch${IFS}trap)] z.gz"  # a name is not numbers, nor a command
    trap.write_bytes(gzip.compress(b"data"))
    # the same behind a byte that is not UTF-8: find of musl let it through
    deep = os.fsencode(directory) + b"/\xff\n9999999999 BASH_VERSINFO[$(touch${IFS}trap)] "
    os.makedirs(deep + os.fsencode(path.parent))  # the second line ends with the path of a real dump
    with open(deep + os.fsencode(path), "wb") as f:
        f.write(gzip.compress(b"data"))
    got = slots(helper, env)["pg@own"]
    assert (got["files"], got["size_bytes"], got["last_ts"]) == (1, path.stat().st_size, when)


def test_a_script_of_the_owner_without_settings_beside_it(installed):
    scratch, helper = installed
    pg_tools(scratch)
    own_script(scratch, helper, "edited")
    (scratch / "lib65/dumps.d/pg@own.meta").unlink()
    assert slots(helper, environ(scratch))["pg@own"]["files"] == 0  # the report is still whole
    own_dump(scratch / "backup/pg/own", "single", int(time.time()))
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    host = scratch / "lib65/dumps.d/pg.sh"
    host.write_text(host.read_text().replace("KEEP=2", "KEEP=3"))
    got = slots(helper, environ(scratch))
    assert (got["pg@own"]["files"], got["pg"]["files"]) == (1, 0)  # the dump of one is not that of the other


def test_empty_archives_of_a_script_that_is_not_ours_never_look_fresh(installed):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    script = own_script(scratch, helper, "edited")
    directory = scratch / "backup/pg/own"
    directory.mkdir(parents=True, exist_ok=True)
    now = int(time.time())
    for n in range(25):
        (directory / f"db{n}.sql.gz").write_bytes(gzip.compress(b""))
    (directory / "globals.sql.gz").write_bytes(gzip.compress(b"CREATE ROLE app;"))
    assert slots(helper, env)["pg@own"]["files"] == 0
    own_dump(directory, "single", now - 90000)
    got = slots(helper, env)["pg@own"]
    assert (got["files"], got["last_ts"]) == (1, now - 90000)
    # a slash at the end of the directory, and a directory that is a link
    script.write_text(re.sub(r"^OUT=.*$", f"OUT={directory}/", script.read_text(), flags=re.M))
    assert slots(helper, env)["pg@own"]["files"] == 1
    moved = scratch / "data"
    directory.rename(moved)
    directory.symlink_to(moved)
    assert slots(helper, env)["pg@own"]["files"] == 1


def test_dumps_of_other_slots_and_strange_files_beside_our_script_do_not_count(installed):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    for container in ("", "app-pg"):
        assert setup_dump(helper, scratch / "backup", container=container, engine="pg").returncode == 0
    host = scratch / "lib65/dumps.d/pg.sh"
    pg_run_dir(scratch / "backup/pg/app-pg", "20260101-000000")
    own_dump(scratch / "backup/pg", "single", int(time.time()) - 60)
    assert slots(helper, env)["pg"]["files"] == 0  # our script does not write such names
    host.write_text(host.read_text().replace("KEEP=2", "KEEP=3"))
    assert slots(helper, env)["pg"]["files"] == 1  # the own file, not the run of app-pg


@pytest.mark.parametrize("kind, state, code", [
    ("single", True, ""), ("tar", True, ""), ("nested", None, "not_checked"), ("cut", False, ""), ("none", False, ""),
    ("custom", True, ""), ("error", None, "not_checked"), ("newer", None, "newer"), ("latin", True, ""), ("behind an empty one", True, "")])
def test_restore_check_reads_the_dumps_of_a_script_that_is_not_ours(installed, kind, state, code):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    script = own_script(scratch, helper, "edited")
    directory = scratch / "backup/pg/own"
    old = time.time() - 7200
    path = directory
    if kind != "none":
        path = own_dump(directory, {"cut": "tar", "nested": "nested", "tar": "tar"}.get(kind, "single"), old)
    if kind == "custom":  # pg_dump -Fc under the name of a text dump
        path.write_bytes(gzip.compress(b"PGDMP\0" + b"data" * 9))
        os.utime(path, (old, old))
    if kind == "error":  # the script wrote what the tool said, and nothing else
        path.write_bytes(gzip.compress(b"pg_dump: error: connection to server failed\n"))
        os.utime(path, (old, old))
    if kind == "newer":
        os.utime(path, None)
    if kind == "latin":  # one such byte in the JSON, and the panel refuses the whole report
        path = path.rename(os.fsdecode(os.fsencode(directory) + b"/d\xe9.sql.gz"))
    if kind == "behind an empty one":
        empty = directory / "later.sql.gz"
        empty.write_bytes(gzip.compress(b""))
        os.utime(empty, (old + 60, old + 60))
    if kind == "cut":
        path.write_bytes(path.read_bytes()[:-20])
        os.utime(path, (old, old))
    os.utime(script, (old, old))
    probe = scratch / "verify.sh"
    probe.write_text(helper.read_text().split('case "${1:-}" in\n')[0].replace("/lib65/kervax", str(scratch / "lib65")) + r"""
verify_ctx() { return 0; }
verify_locks_clear() { echo 0; }
verify_locks() { :; }
VSCRIPT=""
verify_restic() {
  case "$1" in
    snapshots) printf '[{"time":"%s","id":"%064d"}]' "$(date -d '-1 hour' +%FT%T%:z)" 7 ;;
    dump) [ -f "${@: -1}" ] && cat "${@: -1}" ;;
  esac
}
cmd_verify
""")
    out = subprocess.run(["bash", str(probe)], env=env, capture_output=True, timeout=120)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout.decode("utf-8"))["dumps"]
    shown = {"nested": directory, "newer": directory, "latin": directory / "d.sql.gz"}.get(kind, path)
    assert [(d["engine"], d["ok"], d["code"], d["file"]) for d in got] == [("pg@own", state, code, str(shown))], got


SIX = [f"db-{n}" for n in "abcdef"]


def test_two_refreshes_at_once_rebuild_every_script_once_and_pause_none(installed):
    """the installer ends with a refresh, cron starts one in the same minute: the mode of the new script was
    read from the copy the other one had closed already, and the slot stayed paused for good"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    dumps = scratch / "lib65/dumps.d"
    scripts = {name: dumps / f"pg@{name}.sh" for name in SIX}
    bad = []
    for attempt in range(12):
        for path in dumps.glob("*"):
            path.unlink()
        before = {}
        for name, path in scripts.items():
            old_script(scratch, "pg@v47.sh", f"pg@{name}", scratch / f"backup/pg/{name}")
            path.write_text(path.read_text().replace("kv-cont", name))
            path.chmod(0o600 if name == "db-c" else 0o700)  # db-c was paused by a person
            os.utime(path, (1_700_000_000, 1_700_000_000))
            before[name] = path.read_text()
        first = subprocess.Popen(["bash", str(helper), "refresh"], env=env)
        time.sleep(attempt * 0.04)
        second = subprocess.Popen(["bash", str(helper), "refresh"], env=env)
        assert (first.wait(timeout=90), second.wait(timeout=90)) == (0, 0)
        for name, path in scripts.items():
            old = path.with_name(path.name + ".kervax-prev")
            got = ("# kervax-dump-script: " in path.read_text(), stat.S_IMODE(path.stat().st_mode),
                   int(path.stat().st_mtime), old.read_text() == before[name], stat.S_IMODE(old.stat().st_mode))
            if got != (True, 0o600 if name == "db-c" else 0o700, 1_700_000_000, True, 0o600):
                bad.append((attempt, name, *got))
    assert not bad
    assert not [p.name for p in dumps.iterdir() if p.name.startswith(".")]


def test_a_held_lock_delays_the_refresh_only_and_commands_say_nothing_was_done(installed):
    import fcntl
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    old = old_script(scratch, "pg@v47.sh", "pg@kv-cont", scratch / "backup/pg/kv-cont")
    before = old.read_text()
    helper.write_text(helper.read_text().replace("with_lock 60 ", "with_lock 1 ").replace("with_lock 10 ", "with_lock 1 "))
    report = scratch / "state/backup-config.json"
    report.unlink()
    with open(scratch / "lib65/.helper.lock", "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        refresh(helper, env)
        assert report.exists() and old.read_text() == before
        got = setup_dump(helper, scratch / "backup", container="new", engine="pg")
        assert got.returncode != 0 and "nothing was changed" in got.stderr, got.stdout + got.stderr
        assert not (scratch / "lib65/dumps.d/pg@new.sh").exists()
        got = subprocess.run(["bash", str(helper), "dump-remove", "pg", "kv-cont"], env=env, capture_output=True, text=True)
        assert got.returncode != 0 and "nothing was changed" in got.stderr and old.exists()
    refresh(helper, env)
    assert old.read_text() != before
    assert stat.S_IMODE((scratch / "lib65/.helper.lock").stat().st_mode) == 0o600


def test_a_lock_that_cannot_be_written_is_named(installed):
    """a read-only /lib65 was reported as another run of the helper"""
    scratch, helper = installed
    pg_tools(scratch)
    (scratch / "lib65/.helper.lock").unlink(missing_ok=True)
    (scratch / "lib65/.helper.lock").mkdir()
    got = setup_dump(helper, scratch / "backup", container="new", engine="pg")
    assert got.returncode != 0 and "another run" not in got.stderr, got.stderr
    assert f"cannot write to {scratch}/lib65 (Is a directory), nothing was changed" in got.stderr
    assert not (scratch / "lib65/dumps.d/pg@new.sh").exists()


def test_what_a_command_starts_does_not_keep_the_lock(installed):
    scratch, helper = installed
    pg_tools(scratch)
    ctl = scratch / "bin/systemctl"
    ctl.write_text(ctl.read_text().replace("#!/bin/sh\n", f"#!/bin/sh\nls -l /proc/$$/fd >> {scratch}/fds\nsleep 20 >/dev/null 2>&1 &\n"))
    assert setup_dump(helper, scratch / "backup", container="a", engine="pg").returncode == 0
    fds = (scratch / "fds").read_text()
    assert "/dev/null" in fds and ".helper.lock" not in fds
    assert subprocess.run(["flock", "-n", str(scratch / "lib65/.helper.lock"), "true"]).returncode == 0


def test_a_flock_without_a_timeout_option_is_enough(installed):
    """the one of busybox"""
    scratch, helper = installed
    pg_tools(scratch)
    tool(scratch, "flock", "#!/bin/sh\ncase \"$1\" in -w) echo \"flock: invalid option -- 'w'\" >&2; exit 1 ;; esac\nexec /usr/bin/flock \"$@\"\n")
    stubs_first(scratch, helper)
    env = environ(scratch)
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", scratch / "backup/pg/kv-cont")
    (scratch / "backup/pg/kv-cont").mkdir(parents=True)
    refresh(helper, env)
    assert "# kervax-dump-script: " in script.read_text()
    got = run(script, env)
    assert got.returncode == 0, got.stderr


def test_a_request_is_carried_out_once_by_two_readers_of_the_spool(installed):
    """the path unit and the installer go through the spool at the same time"""
    scratch, helper = installed
    code = helper.read_text()
    assert code.count('    case "$action" in\n') == 1
    helper.write_text(code.replace('    case "$action" in\n', f'    echo "$id" >> {scratch}/done\n    case "$action" in\n'))
    ids = [f"{n}-1" for n in range(150)]
    for i in ids:
        (scratch / f"state/backup-req/{i}.req").write_text("action=none\n")
    runs = [subprocess.Popen(["bash", str(helper), "process-spool"]) for _ in range(3)]
    assert [p.wait(timeout=90) for p in runs] == [0, 0, 0]
    assert sorted((scratch / "done").read_text().split()) == sorted(ids)


def test_a_copy_edited_by_hand_is_not_pushed_out_by_a_script_of_the_helper(installed):
    scratch, helper = installed
    pg_tools(scratch)
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", scratch / "backup/pg/kv-cont")
    kept = script.with_name(script.name + ".kervax-prev")
    kept.write_text(script.read_text() + "curl -fsS https://monitor.example/ping\n")
    refresh(helper, environ(scratch))
    assert "# kervax-dump-script: " in script.read_text() and "monitor.example" in kept.read_text()


def _drop(pattern):
    def change(text):
        out = re.sub(pattern, "", text, count=1, flags=re.M)
        assert out != text
        return out
    return change


def _swap(old, new):
    def change(text):
        assert old in text, old
        return text.replace(old, new, 1)
    return change


EDITS = {
    "container found by a command": _swap("CONT=kv-cont\n", "CONT=$(docker ps -q -f name=kv-cont | head -1)\n"),
    "container in quotes": _swap("CONT=kv-cont\n", 'CONT="kv-cont"\n'),
    "another container": _swap("CONT=kv-cont\n", "CONT=kv-other\n"),
    "no container": _swap("CONT=kv-cont\n", "CONT=''\n"),
    "container line gone": _drop(r"^CONT=.*\n"),
    "container set again": _swap("KT=''\n", "KT=''\nCONT=kv-other\n"),
    "keep set again": _swap("KEEP=5\n", "KEEP=5\nKEEP=30\n"),
    "keep set again further on": _swap("TS=$(date", "KEEP=30\nTS=$(date"),
    "keep with a comment": _swap("KEEP=5\n", "KEEP=5  # weekly copies elsewhere\n"),
    "directory set again": _swap("KEEP=5\n", "KEEP=5\nOUT=/srv/other/pg/kv-cont\n"),
    "directory of another slot": lambda t: re.sub(r"^OUT=(/.*)/kv-cont$", r"OUT=\1/kv-other", t, count=1, flags=re.M),
    "rotation gone": _drop(r"^ *ls -1dt .*rm -rf.*\n"),
    "rotation changed": lambda t: re.sub(r"^( *ls -1dt .*KEEP)(.*rm -rf.*)$", r"\1+20\2", t, count=1, flags=re.M),
    "inside a function": _swap("    [ \"$depth\" -lt 40 ]", "    [ \"$depth\" -lt 4 ]"),
    "a line inside a function": _swap("dump_sys_dir () \n{ \n", "dump_sys_dir () \n{ \n    return 1;\n"),
    "inside cg_of": _swap("cg_of () \n{ \n", "cg_of () \n{ \n    return 1;\n"),
    "lines in another order": lambda t: re.sub(r"^(KEEP=.*\n)(CONT=.*\n)", r"\2\1", t, count=1, flags=re.M),
    "a line at the end": lambda t: t + "curl -fsS https://monitor.example/ping\n",
    "exit at the start": _swap("set -uo pipefail\n", "set -uo pipefail\nexit 0\n"),
}


@pytest.mark.parametrize("edit", EDITS)
def test_a_script_edited_in_any_way_is_left_alone_and_reported(installed, edit):
    """A setting read wrong turned the dump of a container into one of the host, or 30 kept dumps into 5"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    out = scratch / "backup/pg/kv-cont"
    for day in range(1, 13):
        pg_run_dir(out, f"202601{day:02d}-000000")
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", out)
    text = EDITS[edit](script.read_text())
    assert text != script.read_text()
    script.write_text(text)
    for _ in range(2):
        refresh(helper, env)
    assert script.read_text() == text
    assert not script.with_name(script.name + ".kervax-prev").exists()
    assert slots(helper, env)["pg@kv-cont"]["legacy"] == "edited"
    assert len(list(out.iterdir())) == 12


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("*@v*.sh") if not p.name.startswith("runner")))
def test_an_untouched_script_is_known_with_any_settings(installed, name):
    scratch, helper = installed
    env = environ(scratch)
    slot = name.split("@")[0] + ("" if name.startswith("mysql") else "@kv-cont")
    out = scratch / "data/kervax-dumps" / slot.replace("@", "/")
    script = old_script(scratch, name, slot, out, keep=17)
    script.write_text(re.sub(r"^MINFREE=.*$", "MINFREE=0", script.read_text(), flags=re.M))
    refresh(helper, env)
    text = script.read_text()
    assert "# kervax-dump-script: " in text and f"OUT={out}\nKEEP=17\n" in text and "MINFREE=0\n" in text
    assert slots(helper, env)[slot]["legacy"] == ""


def test_enabling_an_edited_dump_again_keeps_the_edited_script_next_to_it(installed):
    scratch, helper = installed
    pg_tools(scratch)
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", scratch / "backup/pg/kv-cont")
    script.write_text(script.read_text() + "curl -fsS https://monitor.example/ping\n")
    text = script.read_text()
    assert setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg").returncode == 0
    prev = script.with_name(script.name + ".kervax-prev")
    assert prev.read_text() == text and stat.S_IMODE(prev.stat().st_mode) == 0o600
    assert "monitor.example" not in script.read_text()


def test_turning_off_a_dump_with_an_unknown_directory_removes_no_files(installed):
    """Without .meta the directory comes from the script; not readable, it was taken for the default one"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    out = scratch / "backup/pg/kv-cont"
    pg_run_dir(out, "20260101-000000")
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", out)
    script.write_text(re.sub(r"^OUT=/.*$", 'OUT="$(cat /etc/dump-dir)"', script.read_text(), count=1, flags=re.M))
    result = subprocess.run(["bash", str(helper), "dump-remove", "pg", "kv-cont"], env=env, capture_output=True, text=True)
    assert result.returncode == 0 and "left in place" in result.stdout, result.stdout + result.stderr
    assert (out / "20260101-000000").is_dir() and not script.exists()


# ---------------------------------------------------------------- the restore check

def test_restore_check_reads_the_dumps_of_every_slot(installed):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    for engine, container in (("pg", ""), ("pg", "app-pg"), ("redis", "cache"), ("mysql", "empty"), ("k8s", "")):
        assert setup_dump(helper, scratch / "backup", container=container, engine=engine).returncode == 0
    run_a = pg_run_dir(scratch / "backup/pg", "20260101-000000")
    pg_run_dir(scratch / "backup/pg/app-pg", "20260101-000000")
    (scratch / "backup/redis/cache/redis-20260101-000000.rdb.gz").write_bytes(gzip.compress(b"garbage, not a dump"))
    with tarfile.open(scratch / "backup/k8s/cluster-20260101-000000.tar.gz", "w:gz") as archive:
        info = tarfile.TarInfo("cluster/state.db")
        info.size = 4
        archive.addfile(info, io.BytesIO(b"data"))
    old = time.time() - 7200
    for path in [*(scratch / "backup").rglob("*"), *(scratch / "lib65/dumps.d").iterdir()]:
        os.utime(path, (old, old))
    never = scratch / "lib65/dumps.d/mysql@later.sh"
    assert setup_dump(helper, scratch / "backup", container="later", engine="mysql").returncode == 0
    assert never.exists()
    # restic is a stub that reads the files of the node; one file of a run is not in the snapshot
    body = helper.read_text().split('case "${1:-}" in\n')[0]
    stub = r"""
verify_ctx() { return 0; }
verify_locks_clear() { echo 0; }
verify_locks() { :; }
VSCRIPT=""
verify_restic() {
  case "$1" in
    snapshots) printf '[{"time":"%s","id":"%064d"}]' "$(date -d '-1 hour' +%FT%T%:z)" 7 ;;
    ls) shift 3; ls -d "$1"/* | grep -v 'app-pg/.*appdb' ;;
    dump) [ -f "${@: -1}" ] && cat "${@: -1}" ;;
  esac
}
"""
    probe = scratch / "verify.sh"
    probe.write_text(body.replace("/lib65/kervax", str(scratch / "lib65")) + stub + "cmd_verify\n")
    out = subprocess.run(["bash", str(probe)], env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    got = {d["engine"]: d for d in json.loads(out.stdout)["dumps"]}
    assert got["pg"]["ok"] is True and got["pg"]["file"] == str(run_a), got
    assert got["pg@app-pg"]["ok"] is False and "appdb.sql.gz is not in the snapshot" in got["pg@app-pg"]["why"]
    assert got["redis@cache"]["ok"] is False
    assert got["k8s"]["ok"] is True
    assert got["mysql@empty"]["ok"] is False  # enabled long ago, no dump
    assert got["mysql@later"]["ok"] is None  # enabled after the backup: not an alert


def test_k3s_on_sqlite_with_the_empty_etcd_directory(installed):
    """k3s makes server/db/etcd with a file "name" on SQLite too: taken for etcd, nothing was dumped"""
    scratch, helper = installed
    data = scratch / "k3s-data"
    (data / "server/db/etcd").mkdir(parents=True)
    (data / "server/db/etcd/name").write_text("node-a-1a2b3c4d")
    (data / "server/token").write_text("K10synthetic::server:token\n")
    with sqlite3.connect(data / "server/db/state.db") as db:
        db.execute("create table kine(name text)")
    k3s(scratch, data, "echo 'level=fatal msg=\"etcd datastore disabled\"' >&2; exit 1")
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="k8s").returncode == 0
    result = run(scratch / "lib65/dumps.d/k8s.sh", env)
    assert result.returncode == 0, result.stderr
    assert set(tar_names(next((scratch / "backup/k8s").glob("cluster-*.tar.gz")))) == {"token", "state.db"}


@pytest.mark.parametrize("free,taken", [
    (30, "yes"),    # 18 MB stay, the threshold is 13
    (20, "warn"),   # 5.6 MB stay: less than the threshold, and the dump surely fits
    (16, "no"),     # 1.6 MB would stay
    (12, "no"),     # under the threshold before the dump
])
def test_a_nearly_full_disk_does_not_stop_a_dump_that_fits(installed, free, taken):
    """A disk of 130 MB, the threshold 10%, dumps of 12 MB: counted into the reserve, they stopped for good"""
    scratch, helper = installed
    pg_tools(scratch)
    tool(scratch, "df", f"#!/bin/sh\necho Filesystem\necho fs {130 * 1024} 0 {free * 1024} 0% /\n")
    out = subprocess.run(["bash", str(helper), "dump-setup", "pg", ""], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "KV_DUMP_DIR": str(scratch / "backup"), "KV_DUMP_MINFREE": "10"})
    assert out.returncode == 0, out.stderr
    old = pg_run_dir(scratch / "backup/pg", "20260101-000000")
    (old / "appdb.sql.gz").write_bytes(gzip.compress(os.urandom(12 * 1024 * 1024)))
    env = environ(scratch)
    result = run(scratch / "lib65/dumps.d/pg.sh", env)
    assert result.returncode == 0, result.stderr
    state = slots(helper, env)["pg"]
    assert state["skipped"] is (taken == "no"), result.stderr
    assert len(list((scratch / "backup/pg").iterdir())) == (1 if taken == "no" else 2)
    assert state["warn"] == ("space" if taken == "warn" else "")


@pytest.mark.parametrize("runner,covered", [
    ('INCLUDE_MODE="include"\nINCLUDES_STR=""/etc" "/srv/www""\n', False),
    ('INCLUDE_MODE="include"\nINCLUDES_STR=""/etc" "@BASE@""\n', True),
    ('INCLUDE_MODE="exclude"\nEXCLUDES_STR="--exclude=/proc --exclude=@BASE@/pg"\n', False),
    ('INCLUDE_MODE="exclude"\nEXCLUDES_STR="--exclude=/proc --exclude=@BASE@/pgx"\n', True),
])
def test_dumps_outside_the_backup_are_one_reason_and_not_a_failure_of_each(installed, runner, covered):
    scratch, helper = installed
    pg_tools(scratch)
    for container in ("", "app-pg"):
        assert setup_dump(helper, scratch / "backup", container=container, engine="pg").returncode == 0
    pg_run_dir(scratch / "backup/pg", "20260101-000000")
    old = time.time() - 7200
    for path in [*(scratch / "backup").rglob("*"), *(scratch / "lib65/dumps.d").iterdir()]:
        os.utime(path, (old, old))
    pg_run_dir(scratch / "backup/pg/app-pg", "20260102-000000")  # by hand after the backup, KEEP=1
    (scratch / "runner").write_text(runner.replace("@BASE@", str(scratch / "backup")))
    body = helper.read_text().split('case "${1:-}" in\n')[0]
    probe = scratch / "verify.sh"
    probe.write_text(body + r"""
verify_ctx() { return 0; }
verify_locks_clear() { echo 0; }
verify_locks() { :; }
VSCRIPT=""" + str(scratch / "runner") + r"""
verify_restic() {
  case "$1" in
    snapshots) printf '[{"time":"%s","id":"%064d"}]' "$(date -d '-1 hour' +%FT%T%:z)" 7 ;;
    ls) [ -z "$FX_IN" ] || ls -d "${@: -1}"/* ;;
    dump) [ -n "$FX_IN" ] && [ -f "${@: -1}" ] && cat "${@: -1}" || { echo "path not found in snapshot" >&2; return 1; } ;;
  esac
}
cmd_verify
""")
    out = subprocess.run(["bash", str(probe)], env=environ(scratch, FX_IN="1" if covered else ""),
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    got = {d["engine"]: (d["ok"], d.get("code")) for d in json.loads(out.stdout)["dumps"]}
    assert got == ({"pg": (True, ""), "pg@app-pg": (None, "newer")} if covered
                   else {"pg": (False, "not_in_backup"), "pg@app-pg": (False, "not_in_backup")}), out.stdout


def test_enabling_a_dump_again_does_not_lower_keep_silently(installed):
    """KEEP=20 written into the script by hand became the 2 of the defaults, and 18 dumps were removed"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    script = scratch / "lib65/dumps.d/pg.sh"
    text = re.sub(r"^KEEP=.*$", "KEEP=20", script.read_text(), flags=re.M)
    script.write_text(text)
    assert slots(helper, env)["pg"]["keep"] == 20
    again = setup_dump(helper, scratch / "backup", container="", engine="pg")
    assert again.returncode == 0 and "had been changed by hand" in again.stdout, again.stdout + again.stderr
    assert "KEEP=20\n" in script.read_text()
    assert script.with_name("pg.sh.kervax-prev").read_text() == text
    fewer = subprocess.run(["bash", str(helper), "dump-setup", "pg", ""], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "KV_DUMP_DIR": str(scratch / "backup"), "KV_DUMP_KEEP": "3"})
    assert "WARNING: it kept 20 dumps, now it is 3" in fewer.stdout, fewer.stdout + fewer.stderr
    assert "KEEP=3\n" in script.read_text() and "changed by hand" not in fewer.stdout


def test_grants_and_settings_of_the_database_before_postgres_11(installed):
    """pg_dump -C leaves them out there, they are only in pg_dumpall"""
    scratch, helper = installed
    pg_tools(scratch)
    tool(scratch, "pg_dumpall", r"""#!/bin/sh
case "$*" in *--schema-only*) ;; *) echo '-- roles'; exit 0 ;; esac
[ -z "$FX_NOPROPS" ] || exit 1
cat <<'SQL'
--
-- PostgreSQL database cluster dump
--
\connect postgres

CREATE ROLE app;
--
-- Database creation
--

CREATE DATABASE appdb WITH TEMPLATE = template0 OWNER = app;
REVOKE ALL ON DATABASE appdb FROM PUBLIC;
GRANT CONNECT ON DATABASE appdb TO reader;
ALTER DATABASE appdb SET work_mem TO '64MB';


\connect appdb

CREATE TABLE in_the_dump_already (n integer);
SQL
""")
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    env = environ(scratch, FX_PG="9.2")
    result = run(scratch / "lib65/dumps.d/pg.sh", env)
    assert result.returncode == 0, result.stderr
    text = gzip.decompress(next((scratch / "backup/pg").glob("*/create+databases.sql.gz")).read_bytes()).decode()
    assert "GRANT CONNECT ON DATABASE appdb TO reader;\nALTER DATABASE appdb SET work_mem TO '64MB';" in text
    assert "CREATE DATABASE appdb" in text and "\\connect" not in text and "in_the_dump_already" not in text
    assert "globals.sql.gz" in text  # says in what order to load the files
    assert slots(helper, env)["pg"]["warn"] == ""
    time.sleep(1.1)
    env = environ(scratch, FX_PG="9.2", FX_NOPROPS="1")
    assert run(scratch / "lib65/dumps.d/pg.sh", env).returncode == 0
    assert slots(helper, env)["pg"]["warn"] == "dbprops"


def test_a_hung_run_does_not_hold_the_backup_forever(installed):
    import fcntl
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    script = scratch / "lib65/dumps.d/pg.sh"
    assert '"$KV_N" -ge 3600' in script.read_text()
    script.write_text(script.read_text().replace("3600", "1").replace("sleep 5", "sleep 1"))
    with open(scratch / "lib65/dumps.d/pg.lock", "w") as hung:
        fcntl.flock(hung, fcntl.LOCK_EX)
        result = run(script, env, timeout=15)
    assert result.returncode != 0 and "has not ended" in result.stderr
    assert slots(helper, env)["pg"]["error_why"] == "busy"


def test_a_script_left_unfinished_by_a_killed_refresh_is_removed(installed):
    scratch, helper = installed
    left, fresh = (scratch / "lib65/dumps.d" / name for name in (".dump-new.AAAAAA", ".dump-new.BBBBBB"))
    left.parent.mkdir(exist_ok=True)
    left.write_text("half")
    fresh.write_text("another refresh is writing it")
    os.utime(left, (time.time() - 3600,) * 2)
    refresh(helper, environ(scratch))
    assert not left.exists() and fresh.exists()


# ---------------------------------------------------------------- the disk fills up during the dump

SLOW_DUMP = r"""#!/bin/sh
[ "$1" != --version ] || { echo "pg_dump (PostgreSQL) 16.4"; exit 0; }
echo $$ >> "$FX_PIDS"
echo "-- PostgreSQL database dump"
echo "fs 1000000 0 $FX_FREE 0% /" > "$FX_DF"
trap '' TERM
while :; do head -c 65536 /dev/urandom | base64; sleep 0.1; done
"""

# as docker does it: the command is not a child of the client and outlives it, with the -e of the client
DETACHED = r"""#!/usr/bin/env python3
import os, subprocess, sys
args = sys.argv[1:]
if args[:2] == ["exec", "--help"]:
    print("  -e, --env list   Set environment variables"); sys.exit(0)
if args[0] == "inspect":
    print("running" if ".State.Status" in " ".join(args) else "POSTGRES_USER=owner"); sys.exit(0)
if args[0] != "exec":
    sys.exit(0)
args.pop(0)
env = {k: v for k, v in os.environ.items() if k != "KV_DUMP_ID"}
while args[0] in ("-u", "-e", "-i"):
    if args.pop(0) == "-e":
        k, v = args[0].split("=", 1); env[k] = v
    if "=" in args[0] or args[0] == "postgres":
        args.pop(0)
args.pop(0)
if "pg_dump" not in args or "--version" in args:
    os.execvpe(args[0], args, env)
r, w = os.pipe()
if os.fork() == 0:
    os.setsid()
    if os.fork() == 0:
        os.close(r)
        os.execvpe(args[0], args, env)
    os._exit(0)
os.close(w)
while True:
    data = os.read(r, 65536)
    if not data:
        break
    os.write(1, data)
"""


@pytest.mark.parametrize("container", ["", "kv-cont"])
@pytest.mark.parametrize("free,why", [(19000, "space"), (21000, None)])
def test_a_dump_that_fills_the_disk_is_stopped_with_everything_it_started(installed, container, free, why):
    """The 2% were checked before the dump only: a first or a grown one took the disk down to nothing"""
    scratch, helper = installed
    pg_tools(scratch)
    slot = "pg" + (f"@{container}" if container else "")
    out = subprocess.run(["bash", str(helper), "dump-setup", "pg", container], capture_output=True, text=True, timeout=60,
                         env={**os.environ, "KV_DUMP_DIR": str(scratch / "backup"), "KV_DUMP_MINFREE": "10", "KV_DUMP_KEEP": "2"})
    assert out.returncode == 0, out.stderr
    if container:
        tool(scratch, "docker", DETACHED)
    tool(scratch, "pg_dump", SLOW_DUMP)
    tool(scratch, "df", f"#!/bin/sh\necho Filesystem\ncat {scratch}/df\n")
    (scratch / "df").write_text("fs 1000000 0 600000 0% /\n")
    base = scratch / "backup/pg" / container
    kept = [pg_run_dir(base, f"2026010{n}-000000") for n in (1, 2, 3)]
    script = scratch / f"lib65/dumps.d/{slot}.sh"
    script.write_text(script.read_text().replace('export PATH="', f'export PATH="{scratch}/bin:'))
    env = environ(scratch, FX_PIDS=str(scratch / "pids"), FX_DF=str(scratch / "df"), FX_FREE=str(free))
    proc = subprocess.Popen(["bash", str(script)], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    alive = lambda: [p for p in (scratch / "pids").read_text().split() if Path(f"/proc/{p}/cmdline").exists()
                     and Path(f"/proc/{p}/cmdline").read_bytes()]
    try:
        if why:
            err = proc.communicate(timeout=30)[1]
            assert proc.returncode != 0 and "less than 2% of the filesystem is free" in err, err
            assert alive() == []
            assert (scratch / f"lib65/dumps.d/{slot}.error").read_text().split("\t")[1].strip() == "space"
            assert slots(helper, environ(scratch))[slot]["error_why"] == "space"
            assert sorted(p.name for p in base.iterdir()) == [k.name for k in kept]
        else:
            time.sleep(7)
            assert proc.poll() is None and alive()
    finally:
        for p in (scratch / "pids").read_text().split() if (scratch / "pids").exists() else []:
            try:
                os.kill(int(p), signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.communicate(timeout=30)


def left_alive(scratch):
    pids = (scratch / "pids").read_text().split() if (scratch / "pids").exists() else []
    return [p for p in pids if Path(f"/proc/{p}/cmdline").exists() and Path(f"/proc/{p}/cmdline").read_bytes()]


def wait_for(what, seconds):
    end = time.time() + seconds
    while not what() and time.time() < end:
        time.sleep(0.2)
    return what()


@pytest.mark.parametrize("container,minfree", [("", "10"), ("kv-cont", "10"), ("", "0")])
def test_a_killed_script_leaves_nothing_writing(installed, container, minfree):
    """kill -9 or the OOM killer: pg_dump | gzip went on filling the disk with nobody to watch it"""
    scratch, helper = installed
    pg_tools(scratch)
    slot = "pg" + (f"@{container}" if container else "")
    out = subprocess.run(["bash", str(helper), "dump-setup", "pg", container], capture_output=True, text=True, timeout=60,
                         env=environ(scratch, KV_DUMP_DIR=str(scratch / "backup"), KV_DUMP_MINFREE=minfree, KV_DUMP_KEEP="2"))
    assert out.returncode == 0, out.stderr
    if container:
        tool(scratch, "docker", DETACHED)
    tool(scratch, "pg_dump", SLOW_DUMP)
    script = scratch / f"lib65/dumps.d/{slot}.sh"
    script.write_text(script.read_text().replace('export PATH="', f'export PATH="{scratch}/bin:'))
    proc = subprocess.Popen(["bash", str(script)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=environ(scratch, FX_PIDS=str(scratch / "pids"), FX_DF=str(scratch / "df"), FX_FREE="600000"))
    other = subprocess.Popen(["sleep", "60"], env={**os.environ, "KV_DUMP_ID": f"{slot}.1.1"})
    try:
        assert wait_for(lambda: left_alive(scratch), 20)
        proc.kill()
        proc.wait(timeout=10)
        assert wait_for(lambda: not left_alive(scratch), 20)
        assert other.poll() is None
        lock = ["flock", "-n", str(scratch / f"lib65/dumps.d/{slot}.lock"), "true"]
        assert wait_for(lambda: subprocess.run(lock).returncode == 0, 10)
    finally:
        other.kill()
        other.wait()
        for p in left_alive(scratch):
            os.kill(int(p), signal.SIGKILL)


def test_a_loop_of_a_killed_script_ends_too(installed):
    """a loop before a pipe is a fork of the script: it has no mark and would start the next command"""
    scratch, helper = installed
    probe = scratch / "head.sh"
    probe.write_text(helper.read_text().split('case "${1:-}" in\n')[0] + "\ndump_script_head\n")
    head = subprocess.run(["bash", str(probe)], capture_output=True, text=True, check=True).stdout
    tool(scratch, "tick", f"#!/bin/sh\necho >> {scratch}/ticks\nsleep 0.3\n")
    script = scratch / "loop.sh"
    script.write_text(f"#!/bin/bash\nset -euo pipefail\nSLOT=x CONT= MINFREE=0 ERRF={scratch}/x.error\n{head}\n"
                      f"FINAL={scratch}/out; mkdir -p $FINAL; kv_watch\nwhile :; do tick; done | cat > $FINAL/.partial\n")
    proc = subprocess.Popen(["bash", str(script)], env=environ(scratch), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            start_new_session=True)
    ticks = lambda: len((scratch / "ticks").read_text()) if (scratch / "ticks").exists() else 0
    try:
        assert wait_for(lambda: ticks() > 3, 20)
        proc.kill()
        proc.wait(timeout=10)
        time.sleep(9)
        seen = ticks()
        time.sleep(2)
        assert ticks() == seen
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def test_dump_scripts_need_no_room_in_tmp(installed):
    """bash before 5.1 keeps a here-string in a file in /tmp: with a full /tmp the free space read as nothing"""
    scratch, helper = installed
    pg_tools(scratch)
    for engine in ("pg", "mysql", "redis", "rabbitmq", "ch", "neo4j", "k8s"):
        setup_dump(helper, scratch / "backup", container="app", engine=engine)
        setup_dump(helper, scratch / "backup", container="", engine=engine)
    scripts = list((scratch / "lib65/dumps.d").glob("*.sh"))
    assert len(scripts) > 3
    for script in scripts:
        code = [line for line in script.read_text().splitlines() if not line.lstrip().startswith("#")]
        assert [line for line in code if "<<" in line] == [], script.name


# ---------------------------------------------------------------- how many dumps are kept

def panel_setup(helper, scratch, keep):
    """as the panel sends it: through the spool, the number is always there"""
    req = scratch / "state/backup-req"
    (req / "41.req").write_text(f"action=dump_setup\nengine=pg\ncontainer=kv-cont\ndump_keep={keep}\ndump_minfree=0\n")
    subprocess.run(["bash", str(helper), "process-spool"], env=environ(scratch), capture_output=True, timeout=60, check=True)
    return "".join(p.read_text() for p in (scratch / "state/backup-res").glob("41*"))


@pytest.mark.parametrize("change", [
    lambda s: re.sub(r"^KEEP=.*$", 'KEEP="${KEEP_DUMPS:-40}"', s, flags=re.M),
    lambda s: re.sub(r"^KEEP=(.*)$", r"KEEP=\1\nKEEP=40", s, flags=re.M),
    lambda s: re.sub(r"^.*tail -n .*KEEP.*$", ":", s, flags=re.M),
])
def test_dumps_of_an_unclear_number_are_not_left_to_the_rotation(installed, change):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    base = scratch / "backup/pg/kv-cont"
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", base)
    script.write_text(change(script.read_text()))
    text = script.read_text()
    for n in range(1, 9):
        pg_run_dir(base, f"2026010{n}-000000")
    # neither the number of the form nor the default of the helper is taken for an answer
    for res in (panel_setup(helper, scratch, 5), panel_setup(helper, scratch, 8)):
        assert "holds 8 dumps" in res and "Nothing was changed" in res, res
    ask = subprocess.run(["bash", str(helper), "dump-setup", "pg", "kv-cont"], env=env, capture_output=True, text=True)
    assert ask.returncode == 2 and "holds 8 dumps" in ask.stderr
    assert script.read_text() == text and len(list(base.iterdir())) == 8
    assert "keeping 9" in panel_setup(helper, scratch, 9)
    assert run(script, env).returncode == 0
    assert len(list(base.iterdir())) == 9


def test_a_number_typed_on_the_node_is_an_answer(installed):
    scratch, helper = installed
    pg_tools(scratch)
    base = scratch / "backup/pg/kv-cont"
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", base)
    script.write_text(re.sub(r"^KEEP=.*$", 'KEEP="${N:-40}"', script.read_text(), flags=re.M))
    for n in range(1, 9):
        pg_run_dir(base, f"2026010{n}-000000")
    out = subprocess.run(["bash", str(helper), "dump-setup", "pg", "kv-cont"], capture_output=True, text=True,
                         env=environ(scratch, KV_DUMP_KEEP="3"))
    assert out.returncode == 0 and "holds 8 dumps, the next run leaves 3" in out.stdout, out.stdout + out.stderr


# ---------------------------------------------------------------- the restore check: the end, links

VERIFY_STUB = r"""
verify_ctx() { return 0; }
verify_locks_clear() { echo 0; }
verify_locks() { :; }
VSCRIPT="$FX_RUNNER"
# the snapshot is a tree of its own: nothing is found through a link of the node
verify_restic() {
  local p="${@: -1}"
  [ "$1" = snapshots ] || [ "$(realpath -m "$FX_SNAP$p")" = "$FX_SNAP$p" ] || return 1
  case "$1" in
    snapshots) printf '[{"time":"%s","id":"%064d"}]' "$(date -d '-1 hour' +%FT%T%:z)" 7 ;;
    ls) case "$*" in
      *--json*) [ ! -f "$FX_SNAP$p" ] || printf '{"name":"x","type":"file","path":"%s","size":%s,"mode":384}\n' "$p" "$(stat -c %s "$FX_SNAP$p")" ;;
      *) [ ! -d "$FX_SNAP$p" ] || ls -d "$FX_SNAP$p"/* | sed "s|^$FX_SNAP||" ;; esac ;;
    dump) [ -f "$FX_SNAP$p" ] && cat "$FX_SNAP$p" || { echo "path not found in snapshot" >&2; return 1; } ;;
  esac
}
cmd_verify
"""


def verify(scratch, helper, runner="", within=()):
    probe = scratch / "verify.sh"
    probe.write_text(helper.read_text().split('case "${1:-}" in\n')[0] + VERIFY_STUB)
    (scratch / "runner").write_text(runner)
    out = subprocess.run([*within, "bash", str(probe)], capture_output=True, text=True, timeout=120,
                         env=environ(scratch, FX_SNAP=str(scratch / "snap"), FX_RUNNER=str(scratch / "runner")))
    assert out.returncode == 0, out.stderr
    return {d["engine"]: d for d in json.loads(out.stdout)["dumps"]}


def snapshot_of(scratch, path):
    """the way restic stores it: links stay links"""
    to = Path(f"{scratch}/snap{path}")
    to.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["cp", "-a", str(path), str(to)], check=True)


def make_old(*roots):
    old = time.time() - 7200
    for path in [p for r in roots for p in r.rglob("*")]:
        os.utime(path, (old, old), follow_symlinks=False)


SQL = b"-- MySQL dump 10.13\n" + b"INSERT INTO t VALUES (1);\n" * 2000 + b"-- Dump completed on 2026-01-01\n"


@pytest.mark.parametrize("case,why", [
    ("whole", None), ("cut", "cut off or damaged"), ("no end", "the end of the dump is missing"),
    ("big", None), ("big cut", "cut off or damaged"), ("big no end", "the end of the dump is missing"),
    ("big short in snapshot", "bytes in the snapshot"),
    # taken before --comments, with skip-comments in a my.cnf: there is no last line to ask for
    ("bare", None), ("bare cut", "cut off or damaged"), ("bare other", "not a dump of mysql"), ("big bare", None),
])
def test_restore_check_reads_a_dump_to_its_end(installed, case, why):
    """Only the first 4 KB were looked at: a dump cut in half was reported as good"""
    scratch, helper = installed
    pg_tools(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="mysql").returncode == 0
    sql = SQL if "no end" not in case else SQL[:-40]
    if "bare" in case:
        sql = b"\n/*!40101 SET NAMES utf8mb4 */;\n" + b"\n".join(SQL.splitlines()[1:-1]) + b"\n"
    if case == "bare other":
        sql = b"something else\n" * 1000
    data = gzip.compress(sql)
    if case.startswith("big"):
        head, tail = sql[:len(sql) // 2], sql[len(sql) // 2:]
        data = gzip.compress(head) + gzip.compress(os.urandom(9 * 1024 * 1024), 1) + gzip.compress(tail)
    if case.endswith("cut"):
        data = data[:-60]
    dump = scratch / "backup/mysql/mysqldump-all-20260101-000000.sql.gz"
    dump.write_bytes(data)
    make_old(scratch / "backup", scratch / "lib65/dumps.d")
    snapshot_of(scratch, scratch / "backup")
    if case == "big short in snapshot":
        Path(f"{scratch}/snap{dump}").write_bytes(data[:-1000])
    got = verify(scratch, helper)["mysql"]
    assert got["ok"] is (why is None) and (why or "") in got["why"], got


@pytest.mark.parametrize("damaged", [False, True])
def test_restore_check_without_time_for_the_end_is_not_a_good_dump(installed, damaged):
    """and what was found wrong in another file of the same dump counts more"""
    scratch, helper = installed
    pg_tools(scratch)
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    assert helper.read_text().count("date +%s) + 180 ))") == 1
    helper.write_text(helper.read_text().replace("date +%s) + 180 ))", "date +%s) - 1 ))"))
    dump = pg_run_dir(scratch / "backup/pg", "20260101-000000")
    big = gzip.compress(b"-- PostgreSQL database dump\n") + gzip.compress(os.urandom(9 * 1024 * 1024), 1)
    (dump / "big.sql.gz").write_bytes(big)
    small = gzip.compress(b"-- PostgreSQL database dump\n" * 500 + b"-- PostgreSQL database dump complete\n")
    (dump / "small.sql.gz").write_bytes(small[:-20] if damaged else small)
    for f in dump.glob("*.sql.gz"):
        if f.name not in ("big.sql.gz", "small.sql.gz"):
            f.unlink()
    make_old(scratch / "backup", scratch / "lib65/dumps.d")
    snapshot_of(scratch, scratch / "backup")
    got = verify(scratch, helper)["pg"]
    if damaged:
        assert got["ok"] is False and "small.sql.gz: cut off or damaged" in got["why"], got
    else:
        assert (got["ok"], got["code"]) == (None, "not_checked") and "no time" in got["why"], got


@pytest.mark.parametrize("listed,slot_dir,saved,ok", [
    ("source", "mount", True, True),
    ("mount", "source", True, True),
    ("other", "mount", False, False),
])
def test_restore_check_finds_dumps_of_a_bind_mount(installed, listed, slot_dir, saved, ok):
    """/backup is a bind mount and the list of paths has its source: a good dump was reported as missing"""
    scratch, helper = installed
    pg_tools(scratch)
    names = {"source": scratch / "data/bk", "mount": scratch / "backup", "other": scratch / "other"}
    for path in names.values():
        path.mkdir(parents=True, exist_ok=True)
    unshare = ["unshare", "-m"] if os.geteuid() == 0 else ["unshare", "-rm"]
    if subprocess.run([*unshare, "mount", "--bind", str(names["source"]), str(names["mount"])], capture_output=True).returncode:
        pytest.skip("no mounts here")
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    script = scratch / "lib65/dumps.d/pg.sh"
    script.write_text(re.sub(r"^OUT=/.*$", f"OUT={names[slot_dir]}/pg", script.read_text(), count=1, flags=re.M))
    pg_run_dir(names["source"] / "pg", "20260101-000000")
    make_old(scratch / "data", scratch / "lib65/dumps.d")
    if saved:
        subprocess.run(["mkdir", "-p", f"{scratch}/snap{names[listed]}"], check=True)
        subprocess.run(["cp", "-a", f"{names['source']}/pg", f"{scratch}/snap{names[listed]}/"], check=True)
    before = ("mount", "--bind", str(names["source"]), str(names["mount"]))
    got = verify(scratch, helper, f'INCLUDE_MODE="include"\nINCLUDES_STR=""/etc" "{names[listed]}""\n', [*unshare, "sh", "-c",
                 f'{" ".join(before)} && exec "$@"', "sh"])["pg"]
    assert (got["ok"], got["code"]) == ((True, "") if ok else (False, "not_in_backup")), got


@pytest.mark.parametrize("listed,slot_dir,ok", [
    ("target", "link", True),
    ("link/pg", "target", True),
    ("target", "target", True),
    ("link", "link", False),   # restic saves the link alone
    ("link", "target", False),
])
def test_restore_check_finds_dumps_behind_a_link(installed, listed, slot_dir, ok):
    """/backup is a link and the list of paths has what it leads to: a good dump was reported as missing"""
    scratch, helper = installed
    pg_tools(scratch)
    (scratch / "data/bk").mkdir(parents=True)
    names = {"link": scratch / "backup", "target": scratch / "data/bk", "link/pg": scratch / "backup/pg"}
    names["link"].symlink_to(names["target"])
    assert setup_dump(helper, scratch / "backup", container="", engine="pg").returncode == 0
    script = scratch / "lib65/dumps.d/pg.sh"
    script.write_text(re.sub(r"^OUT=/.*$", f"OUT={names[slot_dir]}/pg", script.read_text(), count=1, flags=re.M))
    pg_run_dir(scratch / "data/bk/pg", "20260101-000000")
    make_old(scratch / "data", scratch / "lib65/dumps.d")
    snapshot_of(scratch, names[listed])
    got = verify(scratch, helper, f'INCLUDE_MODE="include"\nINCLUDES_STR=""/etc" "{names[listed]}""\n')["pg"]
    assert (got["ok"], got["code"]) == ((True, "") if ok else (False, "not_in_backup")), got
    assert ok or "is a link" in got["why"]


# ---------------------------------------------------------------- a full disk

def no_room(helper, *args, env):
    """The helper on a disk with no room left: every write to a file fails, a new file stays empty"""
    return subprocess.run(["bash", "-c", 'trap "" XFSZ; ulimit -f 0; exec bash "$@"', "_", str(helper), *args],
                          env=env, capture_output=True, text=True, timeout=120)


def test_an_update_on_a_full_disk_leaves_every_script_as_it_was(installed):
    """0.63 moved an empty file into the place of the script: it ran, ended with 0 and dumped nothing"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch, KV_DUMP_DIR=str(scratch / "backup"), KV_DUMP_MINFREE="0", KV_DUMP_KEEP="5")
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", scratch / "backup/pg/kv-cont")
    assert setup_dump(helper, scratch / "backup", container="kv-new", engine="pg").returncode == 0
    lib = scratch / "lib65"
    files = [script, lib / "dumps.d/pg@kv-new.sh", lib / "dumps.d/pg@kv-new.meta", lib / "run-dumps.sh",
             scratch / "etc/systemd/system/kervax-dumps.service"]
    before = {f: (f.read_text(), f.stat().st_mode) for f in files}
    assert all(text for text, _ in before.values())
    assert no_room(helper, "refresh", env=env).returncode == 0
    result = no_room(helper, "dump-setup", "pg", "kv-new", env=env)
    assert result.returncode != 0 and "OK" not in result.stdout, result.stdout
    assert {f: (f.read_text(), f.stat().st_mode) for f in files} == before
    assert not [p.name for p in lib.rglob(".*new*")]
    refresh(helper, env)
    assert "# kervax-dump-script: " in script.read_text() and "KEEP=5\n" in script.read_text()


@pytest.mark.parametrize("left", [0, 4096])
@pytest.mark.parametrize("mode", [0o700, 0o600])
def test_a_script_cut_short_is_made_anew_from_the_copy_beside_it(installed, left, mode):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    out = scratch / "backup/pg/kv-cont"
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", out)
    script.chmod(mode)
    os.utime(script, (1_700_000_000, 1_700_000_000))
    refresh(helper, env)
    prev = script.with_name(script.name + ".kervax-prev")
    whole, copy = script.read_text(), prev.read_text()
    assert whole != copy
    script.write_text(whole[:left])
    os.utime(script, (1_700_000_000, 1_700_000_000))
    refresh(helper, env)
    assert script.read_text() == whole and prev.read_text() == copy
    assert stat.S_IMODE(script.stat().st_mode) == mode and int(script.stat().st_mtime) == 1_700_000_000
    assert slots(helper, env)["pg@kv-cont"]["legacy"] == ""

    # cut while the dump was being set again: the settings asked for then
    script.write_text("")
    script.with_name("pg@kv-cont.meta").write_text(f"dir={out}\nkeep=9\nminfree=20\n")
    refresh(helper, env)
    assert script.read_text() == whole.replace("KEEP=5\n", "KEEP=9\n").replace("MINFREE=10\n", "MINFREE=20\n").replace(
        whole.splitlines()[-1], script.read_text().splitlines()[-1])


@pytest.mark.parametrize("meta", ["", "dir=/srv/x\nkee", None])
def test_a_number_of_dumps_nobody_knows_is_not_taken_from_an_older_copy(installed, meta):
    """2 dumps were kept, then 20 were asked for, and a full disk emptied the script and .meta: written anew
    from the older copy, the script left 2 of the 20"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    out = scratch / "backup/pg/kv-cont"
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", out, keep=2)
    os.utime(script, (1_700_000_000, 1_700_000_000))
    refresh(helper, env)
    assert setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg", KV_DUMP_KEEP="20").returncode == 0
    for i in range(1, 21):
        pg_run_dir(out, f"202611{i:02d}-000000")
    script.write_text("")
    file = script.with_name("pg@kv-cont.meta")
    file.unlink() if meta is None else file.write_text(meta)
    refresh(helper, env)
    assert script.read_text() == "" and slots(helper, env)["pg@kv-cont"]["legacy"] == "broken"
    run(script, env)
    assert len(list(out.iterdir())) == 20
    # the form sends a number in any case: it is not taken for the owner's
    result = setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg", KV_DUMP_KEEP="2", KV_DUMP_FORM="1")
    assert result.returncode == 2 and "holds 20 dumps" in result.stderr


def test_a_broken_dump_is_enabled_again_with_the_number_it_had(installed):
    """the panel advises to enable it again, and the helper refused: the number of dumps to keep was not
    known, though .meta next to it says it"""
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    out = scratch / "backup/pg/kv-cont"

    def setup(keep):
        return setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg", KV_DUMP_KEEP=keep, KV_DUMP_FORM="1")

    assert setup("5").returncode == 0
    script = scratch / "lib65/dumps.d/pg@kv-cont.sh"
    for i in range(1, 6):
        pg_run_dir(out, f"202611{i:02d}-000000")
    script.write_text("")
    refresh(helper, env)
    assert slots(helper, env)["pg@kv-cont"]["legacy"] == "broken"
    result = setup("5")
    assert result.returncode == 0, result.stderr
    assert "KEEP=5\n" in script.read_text() and slots(helper, env)["pg@kv-cont"]["legacy"] == ""
    # fewer than it had is said, as for any other dump
    script.write_text("")
    result = setup("3")
    assert result.returncode == 0 and "it kept 5 dumps, now it is 3" in result.stdout, result.stdout + result.stderr


@pytest.mark.parametrize("copy", ["none", "cut", "edited"])
def test_a_script_cut_short_without_a_whole_copy_is_reported(installed, copy):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    script = old_script(scratch, "pg@v47.sh", "pg@kv-cont", scratch / "backup/pg/kv-cont")
    text = script.read_text()
    prev = script.with_name(script.name + ".kervax-prev")
    if copy != "none":
        prev.write_text(text[:4096] if copy == "cut" else text.replace("KEEP=5\n", "KEEP=5\nKEEP=30\n"))
    script.write_text("")
    for _ in range(2):
        refresh(helper, env)
    assert script.read_text() == ""
    assert slots(helper, env)["pg@kv-cont"]["legacy"] == "broken"
    out = subprocess.run(["bash", str(helper), "dump-legacy"], env=env, capture_output=True, text=True).stdout
    assert out == "pg@kv-cont broken\n"
    # an edited script that still publishes its dump is nobody's accident
    assert setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg").returncode == 0
    script.write_text("".join(script.read_text().splitlines(keepends=True)[:-1]))
    refresh(helper, env)
    assert slots(helper, env)["pg@kv-cont"]["legacy"] == "edited"


@pytest.mark.parametrize("case,word", [
    ("safe", "foreign"), ("over another link", "foreign"), ("program others write to", "unsafe"),
    ("directory others write to", "unsafe"), ("program of another user", "unsafe"), ("nothing there", "broken")])
def test_a_script_of_the_owner_behind_a_link_is_judged_by_what_is_there(installed, case, word):
    scratch, helper = installed
    env = environ(scratch)
    script = own_script(scratch, helper, "link")
    own = scratch / "own"
    own.mkdir(mode=0o755)
    program = own / "dump.py"
    program.write_text("#!/usr/bin/env python3\n")
    program.chmod(0o755)
    script.unlink()
    script.symlink_to(program)
    refresh(helper, env)
    assert slots(helper, env)["pg@own"]["legacy"] == "foreign"
    if case == "over another link":
        (scratch / "way").symlink_to(own)
        script.unlink()
        script.symlink_to(scratch / "way/dump.py")
    elif case == "program others write to":
        program.chmod(0o775)
    elif case == "directory others write to":
        own.chmod(0o1777)
    elif case == "program of another user":
        os.chown(program, 65534, 65534)
    elif case == "nothing there":
        program.unlink()
    target = os.readlink(script)
    refresh(helper, env)
    assert script.is_symlink() and os.readlink(script) == target
    legacy = (scratch / "lib65/dumps.d/pg@own.legacy").read_text().splitlines()[0]
    assert legacy == word


@pytest.mark.parametrize("path", ["/var/lib/docker/volumes/app_grafana-data/_data/grafana.db", "/srv/app/data/grafana.db",
                                  "/var/lib/grafana/grafana.db"])
def test_old_grafana_scripts_are_known_with_a_real_path_of_the_database(installed, path):
    """The sums were made with a path no node has, so all of them were taken for edited ones"""
    scratch, helper = installed
    env = environ(scratch)
    script = old_script(scratch, "grafana@v58.sh", "grafana@kv-cont", scratch / "backup/grafana/kv-cont")
    text = re.sub(r"^DB=.*$", f"DB={path}", script.read_text(), count=1, flags=re.M)
    assert text != script.read_text() or path in text
    script.write_text(text)
    refresh(helper, env)
    assert "# kervax-dump-script: " in script.read_text() and "KEEP=5\n" in script.read_text()
    # with a line of the owner in it, it stays his
    script.write_text(text + "curl -fsS https://monitor.example/ping\n")
    refresh(helper, env)
    assert script.read_text().endswith("/ping\n") and slots(helper, env)["grafana@kv-cont"]["legacy"] == "edited"


@pytest.mark.parametrize("name", ["kv-cont", "grafana", "my-grafana", "db", "d", "OUT", "if", "path"])
def test_an_old_grafana_script_is_known_whatever_the_container_is_called(installed, name):
    """0.61 wrote the name of the container into a line that has other words in it: with a container called
    grafana, which most of them are, the script passed for an edited one and got no fixes"""
    scratch, helper = installed
    env = environ(scratch)
    slot = f"grafana@{name}"
    script = old_script(scratch, "grafana@v61.sh", slot, scratch / f"backup/grafana/{name}")
    text = script.read_text()
    assert 'if ! DB="$(grafana_db_path kv-cont)"; then\n' in text
    script.write_text(text.replace("kv-cont", name))
    refresh(helper, env)
    assert "# kervax-dump-script: " in script.read_text() and "KEEP=5\n" in script.read_text()
    # another container in that line is an edit
    script.write_text(text.replace("grafana_db_path kv-cont", "grafana_db_path other").replace("kv-cont", name))
    refresh(helper, env)
    assert slots(helper, env)[slot]["legacy"] == "edited"


@pytest.mark.parametrize("last_mb,free_kb,slow,why", [
    (40, 30_000, 0, "space"),   # the last one was bigger than what is left: not even begun
    (40, 100_000, 0, None),
    (0, 30_000, 0, None),       # nobody knows the size: taken as before
    (0, 5_000, 1, "space"),     # and stopped when the disk runs out
])
def test_redis_does_not_fill_the_disk_of_docker(installed, last_mb, free_kb, slow, why):
    """redis-cli writes an unpacked copy into /tmp of the container, and only the disk of the dumps was watched"""
    scratch, helper = installed
    tool(scratch, "docker", DOCKER)
    tool(scratch, "df", f"""#!/bin/sh
case "$*" in
  *"/proc/"*) printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\noverlay 1000000 0 {free_kb} 0%% /\n' ;;
  *) printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/x 1000000 0 900000 0%% /\n' ;;
esac
""")
    tool(scratch, "redis-cli", f"""#!/bin/sh
echo "$*" >> {scratch}/redis.log
printf 'REDIS0011 synthetic' > "$2"
[ {slow} = 0 ] || sleep 20
""")
    env = environ(scratch, FX_PID=str(os.getpid()))
    result = subprocess.run(["bash", str(helper), "dump-setup", "redis", "kv-cont"], capture_output=True, text=True,
                            env={**env, "KV_DUMP_DIR": str(scratch / "backup"), "KV_DUMP_KEEP": "2"})
    assert result.returncode == 0, result.stderr
    out = scratch / "backup/redis/kv-cont"
    old = out / "redis-20260101-000000.rdb.gz"
    if last_mb:
        old.write_bytes(gzip.compress(b"REDIS0011" + b"\0" * (last_mb << 20)))
    result = run(scratch / "lib65/dumps.d/redis@kv-cont.sh", env)
    state = scratch / "lib65/dumps.d/redis@kv-cont.error"
    assert (result.returncode != 0, state.exists()) == (bool(why), bool(why)), result.stderr
    if why:
        assert state.read_text().split("\t")[1].strip() == why
        assert (scratch / "redis.log").exists() == bool(slow)
    assert len(list(out.glob("*.gz"))) == bool(last_mb) + (not why)


# ---------------------------------------------------------------- names and dates

@pytest.mark.parametrize("props", [True, False])
def test_databases_whose_names_meet_in_one_file_name(installed, props):
    """Two Cyrillic names of the same length, or a database called globals, ended every dump of the server"""
    scratch, helper = installed
    pg_tools(scratch)
    names = ["appdb", "a_b", "a b", "globals", "\u0441\u043a\u043b\u0430\u0434", "\u043a\u0430\u0441\u0441\u0430", "x\ny"]
    listed = "".join("".join(f"\\{b:03o}" for b in n.encode()) + "\\000" for n in names)
    tool(scratch, "psql", f"#!/bin/sh\ncase \"$*\" in *'select 1'*) echo 1 ;; *) printf '{listed}' ;; esac\n")
    if not props:  # pg_dump -C says nothing: which file is whose must be there all the same
        real = scratch / "bin/pg_dump"
        real.rename(real.with_name("pg_dump.real"))
        tool(scratch, "pg_dump", f'#!/bin/sh\ncase " $* " in *" -C "*) exit 1 ;; esac\nexec {real}.real "$@"\n')
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg").returncode == 0
    out = scratch / "backup/pg/kv-cont"
    for day in (1, 2, 3):  # with the names of 0.63
        pg_run_dir(out, f"2026010{day}-000000")
    result = run(scratch / "lib65/dumps.d/pg@kv-cont.sh", env)
    assert result.returncode == 0, result.stderr
    runs = sorted(p.name for p in out.iterdir())
    assert len(runs) == 2 and runs[0] == "20260103-000000"  # the old ones go by KEEP as before
    files = {p.name for p in (out / runs[1]).iterdir()} - {"globals.sql.gz", "create+databases.sql.gz"}
    assert len(files) == len(names) and {"appdb.sql.gz", "a_b.sql.gz"} <= files
    head = gzip.decompress((out / runs[1] / "create+databases.sql.gz").read_bytes()).decode()
    told = dict(re.findall(r"^-- (\S+\.sql\.gz) is the database (.*)$", head, flags=re.M))
    assert set(told) == files - {"appdb.sql.gz", "a_b.sql.gz"}
    assert set(told.values()) == {"a b", "globals", names[4], names[5], "$'x\\ny'"}
    assert ("CREATE DATABASE" in head) is props and ("createdb them" in head) is not props
    assert b"-- roles" in gzip.decompress((out / runs[1] / "globals.sql.gz").read_bytes())


def test_dumps_of_a_clock_that_ran_ahead_do_not_take_the_place_of_real_ones(installed):
    scratch, helper = installed
    pg_tools(scratch)
    env = environ(scratch)
    assert setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg").returncode == 0
    out = scratch / "backup/pg/kv-cont"
    for name in ("20260101-000000", "20260102-000000", "20990101-000000", "20990102-000000"):
        pg_run_dir(out, name)
    assert run(scratch / "lib65/dumps.d/pg@kv-cont.sh", env).returncode == 0
    left = sorted(p.name for p in out.iterdir())
    assert len(left) == 2 and left[0] == "20260102-000000" and not left[1].startswith("2099")


# ---------------------------------------------------------------- setting the backup up

def provision(scratch, helper, mode, *paths, full=False, url="rest:http://node-a:fake-http-word@203.0.113.9:64100/node-a",
              cert="-", fail=""):
    """cmd_provision of the real helper without the user, restic and the unit manager"""
    code = helper.read_text(encoding="utf-8")
    lib = scratch / "provision.sh"
    lib.write_text(code[:code.rindex('case "${1:-}" in\n')] + """
ensure_restic() { :; }
backup_perms_maybe() { :; }
metrics_dir_prepare() { :; }
[ -z "${FX_FAIL:-}" ] || eval "$FX_FAIL() { return 2; }"
[ -z "${FX_FULL:-}" ] || { trap '' XFSZ; ulimit -f 0; }
cmd_provision "$@"
""", encoding="utf-8")
    (scratch / "restic").mkdir(exist_ok=True)
    return subprocess.run(["bash", str(lib), url, "fake-repo-word",
                           mode, "03:30", "1h", "-", cert, *map(str, paths)], capture_output=True, text=True, timeout=60,
                          env=environ(scratch, FX_FULL="1" if full else "", FX_FAIL=fail))


@pytest.mark.parametrize("mode,paths,added", [("include", ["/etc"], True), ("include", ["/etc", "@"], False),
                                              ("exclude", ["/var/cache"], False)])
def test_setting_the_backup_up_takes_the_enabled_dumps_along(installed, mode, paths, added):
    scratch, helper = installed
    pg_tools(scratch)
    assert setup_dump(helper, scratch / "backup", container="kv-cont", engine="pg").returncode == 0
    result = provision(scratch, helper, mode, *[str(scratch) if p == "@" else p for p in paths])
    assert result.returncode == 0, result.stderr
    runner = (scratch / "etc/backup.sh").read_text()
    assert (f'"{scratch}/backup"' in re.search(r"^INCLUDES_STR=.*$", runner, re.M).group()) is added
    assert ("added for the database dumps" in result.stdout) is added


def test_setting_the_backup_up_on_a_full_disk_keeps_the_old_one(installed):
    """The env was opened for writing first: with it went the only copy of the repository password on the node"""
    scratch, helper = installed
    assert provision(scratch, helper, "include", "/etc").returncode == 0
    files = [scratch / "etc/backup.env", scratch / "etc/backup.sh"]
    before = [f.read_text() for f in files]
    assert "fake-repo-word" in before[0]
    result = provision(scratch, helper, "include", "/etc", "/home", full=True)
    assert result.returncode != 0 and "OK" not in result.stdout
    assert [f.read_text() for f in files] == before


HTTPS, HTTP = (f"rest:{p}://node-a:fake-http-word@203.0.113.9:{n}/node-a" for p, n in (("https", 64101), ("http", 64100)))


def cert(word):
    return base64.b64encode(f"-----BEGIN CERTIFICATE-----\n{word}\n-----END CERTIFICATE-----\n".encode()).decode()


@pytest.mark.parametrize("before,after", [((HTTPS, cert("one")), (HTTP, "-")), ((HTTP, "-"), (HTTPS, cert("one"))),
                                          ((HTTPS, cert("one")), (HTTPS, cert("two")))])
@pytest.mark.parametrize("fails", ["disk", "write_runner", "put_file"])
def test_the_certificate_changes_together_with_the_address(installed, before, after, fails):
    """The certificate was removed or replaced before the env was written: on a full disk the node was left
    with https and no certificate for it, and the backup that had worked failed every night"""
    scratch, helper = installed
    ca, env, runner = scratch / "restic/backup-ca.pem", scratch / "etc/backup.env", scratch / "etc/backup.sh"

    def state():
        return [f.read_text() if f.exists() else None for f in (ca, env, runner)]

    def rest():
        return sorted(p.name for d in ("restic", "etc") for p in (scratch / d).iterdir())

    result = provision(scratch, helper, "include", "/etc", url=before[0], cert=before[1])
    assert result.returncode == 0, result.stderr
    was, names = state(), rest()
    assert (was[0] is not None) is before[0].startswith("rest:https") and ("--cacert" in was[2]) is (was[0] is not None)
    result = provision(scratch, helper, "include", "/etc", url=after[0], cert=after[1], full=fails == "disk",
                       fail="" if fails == "disk" else fails)
    assert result.returncode != 0 and "OK" not in result.stdout and "mv: " not in result.stderr
    assert state() == was and rest() == names
    # and with room on the disk all three change
    assert provision(scratch, helper, "include", "/etc", url=after[0], cert=after[1]).returncode == 0
    now = state()
    assert now[0] == (None if after[1] == "-" else base64.b64decode(after[1]).decode())
    assert after[0] in now[1] and ("--cacert" in now[2]) is (now[0] is not None)


def test_a_first_setup_that_did_not_fit_leaves_nothing_behind(installed):
    scratch, helper = installed
    result = provision(scratch, helper, "include", "/etc", url=HTTPS, cert=cert("one"), fail="write_runner")
    assert result.returncode != 0
    assert not (scratch / "etc/backup.env").exists() and not list((scratch / "restic").iterdir())
