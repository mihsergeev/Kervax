"""The playbook that updates the helpers: what it says about the dumps of a node."""

import gzip
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

BOOK = Path(__file__).resolve().parents[2] / "ops" / "ansible" / "kervax_helpers.yml"


def _tasks():
    for play in yaml.safe_load(BOOK.read_text(encoding="utf-8")):
        yield from play.get("tasks") or []


def _names(tasks):
    return [t.get("name") for t in tasks or []]


def test_dump_scripts_left_alone_are_named_even_when_a_helper_failed():
    block = next(t for t in _tasks() if t.get("name") == "Установить helper'ы")
    assert "Скрипты дампов НЕ обновлены" in _names(block["always"])
    assert "Скрипты дампов НЕ обновлены" not in _names(_tasks())


@pytest.mark.skipif(sys.platform != "linux", reason="runs the shell of the playbook")
@pytest.mark.parametrize("free,said", [(30, ""), (20, "warn"), (16, "skip"), (12, "skip")])
def test_nodes_without_room_for_the_next_dump_are_named_before_the_update(tmp_path, free, said):
    names = _names(_tasks())
    assert names.index("Дампам не хватает запаса места") < names.index("Установить helper'ы")
    task = next(t for t in _tasks() if t.get("name") == "Спросить, каким дампам не хватает запаса места")
    dumps, out, bin_ = tmp_path / "dumps.d", tmp_path / "backup/pg", tmp_path / "bin"
    for d in (dumps, bin_, out / "20260101-000000", out / "20260102-000000"):
        d.mkdir(parents=True)
    (out / "20260101-000000/appdb.sql.gz").write_bytes(b"x")
    os.utime(out / "20260101-000000", (1, 1))
    (out / "20260102-000000/appdb.sql.gz").write_bytes(gzip.compress(os.urandom(12 * 1024 * 1024)))
    for name, minfree in (("pg", 10), ("pg@off", 0)):
        script = dumps / f"{name}.sh"
        script.write_text(f"#!/bin/bash\nOUT={out}\nKEEP=2\nMINFREE={minfree}\nOUT=\"$OUT/.partial\"\n")
        script.chmod(0o755)
    (bin_ / "df").write_text(f"#!/bin/sh\necho Filesystem\necho fs {130 * 1024} 0 {free * 1024} 0% /\n")
    (bin_ / "df").chmod(0o755)
    got = subprocess.run(["bash", "-c", task["ansible.builtin.shell"].replace("/lib65/kervax/dumps.d", str(dumps))],
                         env={**os.environ, "PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"},
                         capture_output=True, text=True, timeout=60)
    assert got.returncode == 0 and not got.stderr, got.stderr
    rows = [line.split("|") for line in got.stdout.splitlines()]
    assert [r[:3] for r in rows] == ([["pg", said, str(free)]] if said else [])
