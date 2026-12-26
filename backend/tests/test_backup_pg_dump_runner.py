"""Exercise the complete generated PG runner, including partial-run cleanup."""

import gzip
import json
import os
import re
import subprocess
import sys

import pytest

from tests.test_backup_dump_paths_security import installed, setup_dump  # noqa: F401


pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not hasattr(os, "geteuid") or os.geteuid() != 0,
    reason="the full isolated installer needs real Linux root ownership",
)


def pg_runner(installed, names):
    scratch, helper = installed
    result = setup_dump(helper, scratch / "backup", container="db-a", engine="pg")
    assert result.returncode == 0, result.stdout + result.stderr
    names_file = scratch / "database-names.json"
    names_file.write_text(json.dumps(names), encoding="utf-8")
    docker = scratch / "bin/docker"
    docker.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "args = sys.argv[1:]\n"
        "if args[0] == 'inspect':\n"
        "    print('running' if '.State.Status' in ' '.join(args) else 'POSTGRES_USER=owner_without_named_database')\n"
        "    sys.exit(0)\n"
        "assert args.pop(0) == 'exec'\n"
        "if args[0] == '-u': del args[:2]\n"
        "args.pop(0)\n"
        "command = args.pop(0)\n"
        "failure = os.environ.get('PG_FIXTURE_FAIL', '')\n"
        "if command == 'pg_dumpall':\n"
        "    if failure == 'globals': sys.exit(2)\n"
        "    print('-- roles fixture'); sys.exit(0)\n"
        "if command == 'psql' and 'select 1' in args: print(1); sys.exit(0)\n"
        "if command == 'psql':\n"
        "    if '-d' not in args or args[args.index('-d')+1] != 'postgres': sys.exit(2)\n"
        "    if failure == 'list': sys.exit(2)\n"
        "    names = json.load(open(os.environ['PG_FIXTURE_NAMES']))\n"
        "    separator = '\\0' if any('0' in x for x in args if x.startswith('-')) else '\\n'\n"
        "    sys.stdout.write(separator.join(names) + separator); sys.exit(0)\n"
        "assert command == 'pg_dump'\n"
        # a connection string, never a bare name: one with "=" in it would be read as such by pg_dump
        # and without -d: pg_dump 9.2 does not know it
        "assert '-d' not in args and args[-1].startswith(\"dbname='\") and args[-1].endswith(\"'\")\n"
        "name = args[-1][8:-1].replace(\"\\\\'\", \"'\").replace('\\\\\\\\', '\\\\')\n"
        "if failure == name: sys.exit(2)\n"
        "print('-- database fixture ' + repr(name) + '\\n-- PostgreSQL database dump complete')\n",
        encoding="utf-8",
    )
    docker.chmod(0o755)
    env = {
        **os.environ,
        "PATH": str(scratch / "bin") + os.pathsep + os.environ["PATH"],
        "PG_FIXTURE_NAMES": str(names_file),
    }
    return scratch, scratch / "lib65/dumps.d/pg@db-a.sh", env


def dump_file(run, name):
    """The dump of a database: a name that had to be changed for the file has a checksum of the real one"""
    safe = re.sub(rb"[^A-Za-z0-9._-]", b"_", name.encode()).decode()
    if safe != name:
        safe += "-" + subprocess.run(["cksum"], input=name.encode(), capture_output=True).stdout.split()[0].decode()
    return run / f"{safe}.sql.gz"


@pytest.mark.parametrize("failure", ["globals", "list", "alpha"])
def test_failed_pg_stage_never_publishes_or_rotates_previous_dump(installed, failure):
    scratch, runner, env = pg_runner(installed, ["alpha", "omega"])
    destination = scratch / "backup/pg/db-a"
    previous = destination / "20260101-000000"
    previous.mkdir()
    old = gzip.compress(b"-- previous known good database")
    (previous / "alpha.sql.gz").write_bytes(old)

    result = subprocess.run(
        ["bash", str(runner)], env={**env, "PG_FIXTURE_FAIL": failure},
        capture_output=True, text=True, timeout=30,
    )

    assert result.returncode != 0, result.stdout + result.stderr
    assert "pg@db-a dump failed" in result.stderr
    assert (previous / "alpha.sql.gz").read_bytes() == old
    assert list(destination.iterdir()) == [previous]


def test_pg_names_with_spaces_quotes_newlines_and_non_ascii_are_dumped_whole(installed):
    names = ["app data", 'quote"db', "line\ndb", "кириллица", "-option"]
    scratch, runner, env = pg_runner(installed, names)

    result = subprocess.run(
        ["bash", str(runner)], env=env, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    runs = list((scratch / "backup/pg/db-a").iterdir())
    assert len(runs) == 1
    assert not runs[0].name.startswith(".")
    # every database, the roles and the list of which file is whose (there are no properties here)
    assert len(list(runs[0].glob("*.sql.gz"))) == len(names) + 2
    listed = gzip.decompress((runs[0] / "create+databases.sql.gz").read_bytes()).decode()
    assert " is the database app data\n" in listed
    for name in names:
        assert gzip.decompress(dump_file(runs[0], name).read_bytes()) == (
            "-- database fixture " + repr(name) + "\n-- PostgreSQL database dump complete\n"
        ).encode()


def test_colliding_pg_filenames_do_not_silently_overwrite_a_database(installed):
    names = ["app data", "app_data", "app=data"]
    scratch, runner, env = pg_runner(installed, names)

    result = subprocess.run(
        ["bash", str(runner)], env=env, capture_output=True, text=True, timeout=30,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    run, = (scratch / "backup/pg/db-a").iterdir()
    assert dump_file(run, "app_data") == run / "app_data.sql.gz"
    for name in names:
        assert gzip.decompress(dump_file(run, name).read_bytes()).startswith(f"-- database fixture {name!r}\n".encode())
