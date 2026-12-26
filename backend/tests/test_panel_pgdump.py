"""The panel dump check must accept a complete dump whatever the length of its listing.

With "printf | grep -q" under pipefail, grep left at the first match and the writer's SIGPIPE
failed the check: a complete dump with a long table of contents was rejected night after night."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[2] / "ops/panel-pgdump.sh"
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux Bash diagnostic")

TABLES = ("alembic_version", "servers", "checks", "users", "app_settings")


def _run(tmp_path, tables, filler_lines, detect=False, env_file=True, broken=(), extra=None, log=None):
    """detect: KERVAX_DIR is not given, the panel directory comes from the compose label of the
    database container (the docker stub answers inspect with it). broken: commands that fail, as on a
    disk that has become read-only."""
    panel = tmp_path / "panel"
    panel.mkdir()
    if env_file:
        (panel / ".env").write_text("KERVAX_DB_USER=fixture_admin\nKERVAX_DB_NAME=fixture_database\n"
                                    "KERVAX_DB_PASSWORD=fixture-only-placeholder\n")
    out = tmp_path / "dumps"
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    # pg_restore --list: the needed entries first, then a long tail, as in a real listing
    toc = "".join(f"{n}; 0 1 TABLE DATA public {t} fixture_admin\n" for n, t in enumerate(tables))
    toc += "".join(f"{n}; 0 1 INDEX public fixture_index_{n} fixture_admin\n" for n in range(filler_lines))
    (tmp_path / "toc.txt").write_text(toc)
    docker = bindir / "docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "with open(os.environ['FIXTURE_CALLS'], 'a') as f:\n"
        "    f.write(json.dumps([args, os.environ.get('PGPASSWORD')]) + '\\n')\n"
        "if args[0] == 'inspect' and 'working_dir' in ' '.join(args): print(os.environ['FIXTURE_PANEL']); sys.exit(0)\n"
        "if 'pg_dump' in args: sys.stdout.write('fixture dump\\n'); sys.exit(0)\n"
        "if 'pg_restore' in args:\n"
        "    sys.stdin.read()\n"
        "    sys.stdout.write(open(os.environ['FIXTURE_TOC']).read()); sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    docker.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bindir}:{os.environ['PATH']}",
        "KERVAX_DIR": str(panel),
        "KERVAX_DUMP_DIR": str(out),
        "KERVAX_DUMP_PUSH_URL": "",
        "KERVAX_DUMP_RESTIC_ENV": "",
        "FIXTURE_TOC": str(tmp_path / "toc.txt"),
        "FIXTURE_CALLS": str(tmp_path / "calls"),
        "FIXTURE_PANEL": str(panel),
        "SYSLOG": str(tmp_path / "syslog"),
    }
    if detect:
        del env["KERVAX_DIR"]
    env |= extra or {}
    for name in broken:
        (bindir / name).write_text(f"#!/bin/sh\necho '{name}: Read-only file system' >&2\nexit 1\n")
        (bindir / name).chmod(0o755)
    logger = bindir / "logger"
    logger.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SYSLOG"\n')
    logger.chmod(0o755)
    if log:     # where cron appends the output
        with open(log, "w") as f:
            return subprocess.run(["bash", str(SCRIPT)], env=env, stdout=f, stderr=f, timeout=60), out
    run = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
    return run, out


@pytest.mark.parametrize("attempt", range(5))
def test_long_listing_of_a_complete_dump_is_accepted(tmp_path, attempt):
    run, out = _run(tmp_path, TABLES, filler_lines=20000)
    assert run.returncode == 0, run.stderr
    assert (out / "last.status").read_text().startswith("ok ")
    assert len(list(out.glob("kervax-*.dump"))) == 1


def test_password_reaches_pg_dump_through_the_environment_not_argv(tmp_path):
    """docker exec -e PGPASSWORD=... showed the database password to every user of the host in ps."""
    run, _ = _run(tmp_path, TABLES, filler_lines=10)
    assert run.returncode == 0, run.stderr
    calls = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    assert [env for args, env in calls if "pg_dump" in args] == ["fixture-only-placeholder"]
    assert "PGPASSWORD" in next(args for args, _ in calls if "pg_dump" in args)
    assert not any("fixture-only-placeholder" in a for args, _ in calls for a in args)


def test_missing_table_data_is_still_rejected(tmp_path):
    run, out = _run(tmp_path, [t for t in TABLES if t != "users"], filler_lines=20000)
    assert run.returncode == 1
    assert "no data of table users in the dump" in run.stderr
    assert not list(out.glob("kervax-*.dump*"))


def test_panel_directory_comes_from_the_database_container(tmp_path):
    """Was: /app/kervax unless KERVAX_DIR was set, while quickstart installs into /opt/kervax."""
    run, out = _run(tmp_path, TABLES, filler_lines=10, detect=True)
    assert run.returncode == 0, run.stderr
    assert (out / "last.status").read_text().startswith("ok ")
    assert (out / "dotenv").read_text().startswith("KERVAX_DB_USER=fixture_admin")


def test_missing_env_without_a_push_monitor_reaches_syslog(tmp_path):
    """No .env and no push monitor: the failure goes to syslog, not only to a cron log nobody reads."""
    run, out = _run(tmp_path, TABLES, filler_lines=10, env_file=False)
    assert run.returncode == 1
    assert "kervax-panel-pgdump" in (tmp_path / "syslog").read_text() and ".env" in (tmp_path / "syslog").read_text()
    assert (out / "last.status").read_text().startswith("fail ")


@pytest.mark.parametrize("broken,tables,reason", [
    (("mv", "rm"), TABLES, "could not keep the dump"),
    (("rm",), TABLES[:3], "no data of table users"),
    (("cp",), TABLES, "could not copy .env"),
    # nothing of the script reports this one: set -e ends it
    (("stat",), TABLES, "the script stopped with code 1"),
])
def test_every_failure_is_reported_when_the_cleanup_fails_too(tmp_path, broken, tables, reason):
    """Was: rm of the unfinished file failed as well, set -e ended the script there, and nobody learned of it:
    the last status stayed "ok"."""
    (tmp_path / "dumps").mkdir()
    (tmp_path / "dumps/last.status").write_text("ok 1 yesterday 1\n")
    run, out = _run(tmp_path, tables, filler_lines=10, broken=broken)
    assert run.returncode == 1
    assert reason in run.stderr and run.stderr.count("FAIL: ") == 1
    assert reason in (tmp_path / "syslog").read_text()
    assert (out / "last.status").read_text().startswith("fail ") and reason in (out / "last.status").read_text()


def test_unreadable_restic_settings_are_reported(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/restic").write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "bin/restic").chmod(0o755)
    run, out = _run(tmp_path, TABLES, filler_lines=10, extra={"KERVAX_DUMP_RESTIC_ENV": str(tmp_path / "none")})
    assert run.returncode == 1 and "cannot read" in (out / "last.status").read_text()


def test_an_old_dump_that_cannot_be_removed_does_not_spoil_the_new_one(tmp_path):
    (tmp_path / "dumps").mkdir()
    (tmp_path / "dumps/kervax-20260101-000000.dump").write_text("old")
    run, out = _run(tmp_path, TABLES, filler_lines=10, broken=("rm",), extra={"KERVAX_DUMP_KEEP": "1"})
    assert run.returncode == 0 and "could not remove old dumps" in run.stderr, run.stderr
    assert (out / "last.status").read_text().startswith("ok ") and len(list(out.glob("*.dump"))) == 2


@pytest.mark.parametrize("tables,broken,status,said", [
    (TABLES[:3], (), "fail", "no data of table users"),
    (TABLES, ("stat",), "fail", "the script stopped with code 1"),
    (TABLES, (), "ok", "kervax-"),
])
def test_a_full_log_disk_does_not_hide_the_result(tmp_path, tables, broken, status, said):
    """Was: echo into the log of cron failed on a full disk, and syslog, the push monitor and last.status
    learned nothing."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/curl").write_text('#!/bin/sh\nprintf "%s\\n" "$@" >> "$FIXTURE_CALLS.push"\n')
    (tmp_path / "bin/curl").chmod(0o755)
    run, out = _run(tmp_path, tables, filler_lines=10, broken=broken, log="/dev/full",
                    extra={"KERVAX_DUMP_PUSH_URL": "https://push.example.test/x"})
    assert run.returncode == (0 if status == "ok" else 1)
    last = (out / "last.status").read_text()
    assert last.startswith(status + " ") and said in last
    push = (tmp_path / "calls.push").read_text()
    assert push.count("status=") == 1 and ("status=up" if status == "ok" else "status=down") in push and said in push
    assert (tmp_path / "syslog").exists() == (status == "fail")
