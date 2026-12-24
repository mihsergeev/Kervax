"""The script of the file backup (backup-setup 0.62): a directory that was in the backup and is gone
makes the run incomplete, and a lock of a live process of this host is not removed. Both a script written
by the new helper and one of the previous version, patched by the update, are run against a stub restic.
"""
import os
import subprocess
from pathlib import Path

import pytest

from tests.test_backup_dump_paths_security import installed  # noqa: F401
from tests.test_backup_dump_scripts import pytestmark  # noqa: F401

OLD = (Path(__file__).parent / "fixtures/dump_scripts/runner@v61.sh").read_text(encoding="utf-8")
RESTIC = r"""#!/bin/bash
echo "$*" >> "$FX_DIR/calls"
case "$1" in
  list) [ -f "$FX_DIR/lock" ] && printf '%064d\n' 1 ;;
  cat) cat "$FX_DIR/lock" ;;
  backup) exit "${FX_RC:-0}" ;;
esac
exit 0
"""


@pytest.fixture(params=["new", "updated"])
def runner(request, installed):  # noqa: F811
    scratch, helper = installed
    restic = scratch / "bin/restic"
    restic.write_text(RESTIC, encoding="utf-8")
    restic.chmod(0o755)
    for name in ("etc", "home", "metrics", "restic"):
        (scratch / name).mkdir(exist_ok=True)
    (scratch / "etc/backup.env").write_text("RESTIC_PASSWORD=synthetic\nRESTIC_REPOSITORY=rest:http://127.0.0.1:1/x\n")
    data = [scratch / "data-a", scratch / "data-b"]
    for d in data:
        d.mkdir()
        (d / "file").write_text("x")
    script = scratch / "etc/backup.sh"
    env = {**os.environ, "FX_DIR": str(scratch)}
    if request.param == "new":
        code = helper.read_text(encoding="utf-8").rsplit('\ncase "${1:-}" in\n', 1)[0]
        code += f"\nRESTIC_BIN={restic}\nwrite_runner include {data[0]} {data[1]} {scratch}/never\n"
        got = subprocess.run(["bash", "-s"], input=code, env=env, capture_output=True, text=True, timeout=60)
        assert script.exists(), got.stdout + got.stderr
    else:
        script.write_text(OLD.replace("@T@", str(scratch)).replace("/srv/a", str(data[0]))
                          .replace("/srv/b", f'{data[1]}" "{scratch}/never'), encoding="utf-8")
        script.chmod(0o700)
        got = subprocess.run(["bash", str(helper), "refresh"], env=env, capture_output=True, text=True, timeout=60)
        assert got.returncode == 0, got.stderr
    text = script.read_text(encoding="utf-8")
    assert "kv_lost_paths()" in text and "kv_unlock()" in text and "restic unlock" not in text
    calls = scratch / "calls"

    def start(**extra):
        calls.unlink(missing_ok=True)
        got = subprocess.run(["bash", str(script)], env={**env, **extra}, capture_output=True, text=True, timeout=60)
        ok = (scratch / "metrics/restic-backup.prom").read_text().splitlines()[0].rsplit(" ", 1)[1]
        return got.returncode, ok, got.stdout + got.stderr, calls.read_text()

    return scratch, helper, start, env


def test_a_path_that_was_in_the_backup_and_is_gone_fails_the_run(runner):
    scratch, helper, start, env = runner
    # a path that was never there is only noted: no wave of alerts after the update
    rc, ok, out, calls = start()
    assert (rc, ok) == (0, "1") and f"not in the backup: {scratch}/never" in out, out
    assert "backup" in calls
    (scratch / "data-b").rename(scratch / "elsewhere")
    for _ in range(2):  # not told once and forgotten
        rc, ok, out, calls = start()
        assert rc != 0 and ok == "0" and "Fatal: gone from the backup" in out and f"before: {scratch}/data-b " in out, out
        assert "backup" in calls  # the rest is still backed up
    (scratch / "elsewhere").rename(scratch / "data-b")
    assert start()[:2] == (0, "1")
    # restic ends with 3 for a path that does not exist; with anything unreadable the 3 stays
    journal = scratch / "bin/journalctl"
    journal.write_text(f'#!/bin/sh\necho "{scratch}/never does not exist, skipping"\n[ -z "$FX_ERR" ] || echo "$FX_ERR"\n')
    journal.chmod(0o755)
    path = f"{scratch}/bin{os.pathsep}{os.environ['PATH']}"
    assert start(FX_RC="3", PATH=path)[:2] == (3, "1")  # not a run of the service: nothing to tell by
    assert start(FX_RC="3", PATH=path, INVOCATION_ID="1", FX_ERR="error: open /x: permission denied")[:2] == (3, "1")
    assert start(FX_RC="3", PATH=path, INVOCATION_ID="1")[:2] == (0, "1")


@pytest.mark.parametrize("owner,kept", [("live", True), ("dead", False), ("old", False), ("other", False)])
def test_a_lock_of_a_live_process_of_this_host_is_kept(runner, owner, kept):
    scratch, _helper, start, _env = runner
    gone = subprocess.Popen(["true"])
    gone.wait()
    pid = gone.pid if owner == "dead" else os.getpid()
    host = "other-host" if owner == "other" else os.uname().nodename
    now = subprocess.run(["date", "-d", "-3 hours" if owner == "old" else "now", "+%Y-%m-%dT%H:%M:%S.123456789%:z"],
                         capture_output=True, text=True).stdout.strip()
    (scratch / "lock").write_text('{\n  "time": "%s",\n  "exclusive": true,\n  "hostname": "%s",\n  "username": "root",\n'
                                  '  "pid": %d\n}\n' % (now, host, pid))
    rc, ok, out, calls = start()
    assert (rc, ok) == (0, "1"), out
    assert ("unlock" not in calls.splitlines()) is kept, calls
    assert ("locked by a running process" in out) is kept


@pytest.mark.parametrize("unit,home", [
    ("ExecStart=@T@/etc/backup.sh", True),
    ("User=root\nExecStart=@T@/etc/backup.sh", True),
    ("User=keeper\nExecStart=@T@/etc/backup.sh", False),
    ("Environment=HOME=/srv/x\nExecStart=@T@/etc/backup.sh", False),
    ("EnvironmentFile=-@T@/etc/backup.env\nExecStart=@T@/etc/backup.sh", False),
])
def test_a_root_unit_without_home_gets_it(installed, unit, home):  # noqa: F811
    """restic 0.20 does not start without HOME, and systemd sets it only for a unit with User="""
    scratch, helper = installed
    units = scratch / "etc/systemd/system"
    units.mkdir(parents=True, exist_ok=True)
    (scratch / "etc/backup.env").write_text("HOME=/srv/y\n")
    text = "[Service]\n" + unit.replace("@T@", str(scratch)) + "\n"
    (units / "systemd-rest.service").write_text(text)
    own = scratch / "own.sh"
    own.write_text("#!/bin/sh\nrestic backup /srv\n")
    (units / "nightly.service").write_text(f"[Service]\nExecStart=/bin/bash {own}\n")
    (units / "web.service").write_text("[Service]\nExecStart=/usr/bin/web\n")
    ctl = scratch / "bin/systemctl"
    ctl.write_text(f"""#!/bin/sh
for a; do unit=$a; done
case "$1" in
  cat) cat {units}/$unit 2>/dev/null ;;
  show) [ "$3" = User ] || exit 1; echo "User=$(sed -n s/^User=//p {units}/$unit)" ;;
  daemon-reload|enable) ;;
  *) exit 1 ;;
esac
""")
    env = dict(os.environ)
    assert subprocess.run(["bash", str(helper), "refresh"], env=env, timeout=60).returncode == 0
    dropin = units / "systemd-rest.service.d/kervax-home.conf"
    assert dropin.exists() is home
    if home:
        assert "Environment=HOME=/root" in dropin.read_text()
    assert not (units / "nightly.service.d").exists()  # the node's own units are only named
    code = helper.read_text(encoding="utf-8").rsplit('\ncase "${1:-}" in\n', 1)[0] + "\nown_no_home\n"
    got = subprocess.run(["bash", "-s"], input=code, env=env, capture_output=True, text=True, timeout=60)
    assert got.stdout == " nightly.service", got.stdout + got.stderr
