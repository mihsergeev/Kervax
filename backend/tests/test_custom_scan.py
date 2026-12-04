"""The search for the node's own backups (backup-setup custom-scan) on a synthetic node.

The helper the installer writes runs as is. Only the unit manager, the journal and docker are
stubs, and the cron, metrics and state paths point into a scratch tree. Nothing on the machine
running the test is read or changed.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform != "linux" or shutil.which("bash") is None,
                                reason="the helper is a Linux bash script")

NOW = 1_790_000_000
# a word in the scratch path must not decide for the job: the scan sees full script paths
_JOB_WORDS = re.compile(r"backup|dump|bkp|snapshot|deploy|rollout|upgrade|update|unattended")

SYSTEMCTL = r"""#!/usr/bin/env bash
d="$(dirname "$0")/../units"
case "$1" in
  list-unit-files)
    for f in "$d"/*.timer; do [ -e "$f" ] && echo "$(basename "$f") enabled enabled"; done ;;
  show)
    u="$2"; shift 2; props=()
    while [ $# -gt 0 ]; do case "$1" in -p) props+=("$2"); shift 2 ;; *) shift ;; esac; done
    [ -f "$d/$u" ] || exit 0
    for p in "${props[@]}"; do grep "^$p=" "$d/$u"; done ;;
  is-enabled) exit 0 ;;
esac
exit 0
"""


def _helper_source(base: Path) -> str:
    src = (ROOT / "agent/backup-setup.sh").read_text(encoding="utf-8")
    start = "<<'HELPER_EOF'\n"
    assert src.count(start) == 1
    helper = src.split(start, 1)[1].split("\nHELPER_EOF\n", 1)[0]
    path_line = 'export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin${PATH:+:$PATH}"'
    assert helper.count(path_line) == 1
    for old, new in (
        (path_line, f'export PATH="{base}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"'),
        ("/var/spool/cron", f"{base}/spool/cron"),
        ("/etc/cron", f"{base}/etc/cron"),
        ("/var/lib/node_exporter/textfile_collector", f"{base}/metrics"),
        ("/var/lib/prometheus/node-exporter", f"{base}/metrics"),
        ("/var/lib/kervax", f"{base}/state"),
    ):
        helper = helper.replace(old, new)
    return helper


def _write(path: Path, text: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _script(base: Path, rel: str, body: str) -> str:
    return str(_write(base / rel, "#!/bin/sh\nset -e\n" + body, 0o755))


def _timer(base: Path, name: str, script: str, desc: str, failed: bool = True):
    units = base / "units"
    _write(units / f"{name}.timer", f"Unit={name}.service\n"
           f"TimersCalendar={{ OnCalendar=*-*-* *:00/5:00 ; next_elapse=@{NOW + 300} }}\n"
           "LastTriggerUSecMonotonic=0\n")
    _write(units / f"{name}.service",
           f"Result={'exit-code' if failed else 'success'}\nExecMainStatus={1 if failed else 0}\n"
           f"ExecMainExitTimestamp=@{NOW - 60}\nActiveState={'failed' if failed else 'inactive'}\n"
           f"ExecStart={{ path={script} ; argv[]={script} ; ignore_errors=no ; start_time=[n/a] }}\n"
           f"Description={desc}\n")


# what an autodeploy does before its migrations: pull, a dump for its own rollback, restart
DEPLOY = ("docker compose pull\n"
          "docker compose exec -T db pg_dump -U app app | gzip > /srv/app/pre-migrate.sql.gz\n"
          "docker compose up -d\n")
DUMP = "pg_dump -U app app | gzip > /srv/app/nightly.sql.gz\n"


@pytest.fixture(scope="module")
def scan():
    while True:  # the scratch path itself must carry no word the scan reacts to
        base = Path(tempfile.mkdtemp(prefix="kv-scan-"))
        if not _JOB_WORDS.search(str(base).lower()):
            break
        shutil.rmtree(base)
    try:
        _write(base / "bin/systemctl", SYSTEMCTL, 0o755)
        for tool in ("journalctl", "docker"):
            _write(base / f"bin/{tool}", "#!/bin/sh\nexit 0\n", 0o755)
        (base / "metrics").mkdir()
        (base / "state").mkdir()

        # systemd: the autodeploy timer that failed on docker pull, the real dumps next to it
        _timer(base, "app-deploy", _script(base, "opt/app/app-deploy.sh", DEPLOY), "App autodeploy")
        _timer(base, "app-rollout", _script(base, "opt/app/rollout.sh", DEPLOY), "Roll out new images")
        _timer(base, "db-dump", _script(base, "opt/app/db-dump.sh", DUMP), "Database dump")
        _timer(base, "nightly", _script(base, "opt/app/nightly.sh", DUMP), "Nightly job")
        _timer(base, "deploy-backup", _script(base, "opt/app/deploy-backup.sh", DEPLOY), "Deploy and back up")
        # a deploy user's home is a directory, not the job's name
        _timer(base, "pg-save", _script(base, "home/deploy/bin/pg-save.sh", DUMP), "PostgreSQL copy")

        # cron: the same jobs as cron lines
        cdeploy = _script(base, "srv/web/web-deploy.sh", DEPLOY)
        cdump = _script(base, "srv/web/web-dump.sh", DUMP)
        cneutral = _script(base, "srv/web/nightly-web.sh", DUMP)
        cdbk = _script(base, "srv/web/deploy-with-backup.sh", DEPLOY)
        chome = _script(base, "home/deploy/scripts/pgsave.sh", DUMP)
        _write(base / "etc/cron.d/web", "".join(f"{m} * * * * root {cmd} >> /var/log/web-cron.log 2>&1\n"
                                                for m, cmd in ((5, cdeploy), (10, cdump), (15, cneutral),
                                                               (20, cdbk), (25, chome))))

        helper = _write(base / "helper.sh", _helper_source(base), 0o755)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "KERVAX_CB_RUNS": str(base / "state/runs.tsv"),
               "LC_ALL": "C"}
        res = subprocess.run(["bash", str(helper), "custom-scan"], capture_output=True, text=True,
                             timeout=120, env=env)
        assert res.returncode == 0, res.stdout + res.stderr
        yield json.loads(res.stdout)
    finally:
        shutil.rmtree(base)


def _names(scan, kind):
    return {j["name"] for j in scan["jobs"] if j["kind"] == kind}


def test_deploy_timer_with_pg_dump_is_not_an_own_backup(scan):
    """The autodeploy dumps the database only for its own rollback before migrations. Its
    failed docker pull was reported as "own backup app-deploy failed"."""
    assert not {"app-deploy", "app-rollout"} & _names(scan, "systemd")


def test_deploy_cron_job_with_pg_dump_is_not_an_own_backup(scan):
    assert "web-deploy.sh" not in _names(scan, "cron")


def test_dump_timers_stay_own_backups(scan):
    """A dump timer, also one with a neutral name and pg_dump only in its script, is still found
    and its failure is a failed backup."""
    timers = {j["name"]: j for j in scan["jobs"] if j["kind"] == "systemd"}
    assert {"db-dump", "nightly", "pg-save"} <= set(timers)
    assert timers["nightly"]["engines"] == ["PostgreSQL"] and timers["nightly"]["ok"] == 0
    assert {"web-dump.sh", "nightly-web.sh", "pgsave.sh"} <= _names(scan, "cron")


def test_deployer_named_a_backup_stays(scan):
    """A backup word in the name wins: deploy-backup is watched as a backup."""
    assert "deploy-backup" in _names(scan, "systemd")
    assert "deploy-with-backup.sh" in _names(scan, "cron")
