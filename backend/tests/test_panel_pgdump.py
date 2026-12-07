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


def _run(tmp_path, tables, filler_lines, detect=False, env_file=True):
    """detect: KERVAX_DIR is not given, the panel directory comes from the compose label of the
    database container (the docker stub answers inspect with it)."""
    panel = tmp_path / "panel"
    panel.mkdir()
    if env_file:
        (panel / ".env").write_text("KERVAX_DB_USER=fixture_admin\nKERVAX_DB_NAME=fixture_database\n"
                                    "KERVAX_DB_PASSWORD=fixture-only-placeholder\n")
    out = tmp_path / "dumps"
    bindir = tmp_path / "bin"
    bindir.mkdir()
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
    logger = bindir / "logger"
    logger.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$SYSLOG"\n')
    logger.chmod(0o755)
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
