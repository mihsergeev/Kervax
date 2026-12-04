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
_JOB_WORDS = re.compile(r"backup|dump|bkp|snapshot|deploy|rollout|upgrade|update|unattended|restic|borg|rclone|"
                        r"duplicity|kopia|barman|wal-?g|rsync")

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
UPGRADE = "gitlab-backup create\nrsync -a /var/opt/gitlab/ /srv/rollback/\napt-get install -y gitlab-ce\n"

# One set of timers for the helper and for the panel's copy of the rule (custom_backups): name,
# script path, description ("{script}" - the script's full path, as systemd-run puts it there),
# body, whether it is an own backup.
TIMERS = [
    # the autodeploy that failed on docker pull
    ("app-deploy", "opt/app/app-deploy.sh", "App autodeploy", DEPLOY, False),
    ("app-rollout", "opt/app/rollout.sh", "Roll out new images", DEPLOY, False),
    # real dumps, also with a neutral name and pg_dump only in the script
    ("db-dump", "opt/app/db-dump.sh", "Database dump", DUMP, True),
    ("nightly", "opt/app/nightly.sh", "Nightly job", DUMP, True),
    # a backup word or a backup tool in the name wins
    ("deploy-backup", "opt/app/deploy-backup.sh", "Deploy and back up", DEPLOY, True),
    ("pgbackrest-deploy", "opt/pg/pgbackrest-deploy.sh", "Differential",
     "pgbackrest --stanza=main --type=diff run\n", True),
    # deploy only in a directory or in the description's free text or path
    ("pg-save", "home/deploy/bin/pg-save.sh", "PostgreSQL copy", DUMP, True),
    ("pg-copy", "opt/app/pg-copy.sh", "PostgreSQL copy before the deploy window", DUMP, True),
    ("run-r5c1d2", "srv/deploy/pgsave.sh", "{script}", DUMP, True),
    # updaters as before: the name decides, not rsync and gitlab-backup in the body; a backup tool
    # in an updater's name does not make it a backup (restic-update renews restic itself)
    ("gitlab-autoupgrade", "opt/scripts/gitlab-autoupgrade.sh", "GitLab autoupgrade ({script})", UPGRADE, False),
    ("restic-update", "opt/scripts/restic-update.sh", "Update restic", "restic self-update\n", False),
]

# cron: script path and arguments, whether it is an own backup
CRON = [
    ("srv/web/web-deploy.sh", "", DEPLOY, False),
    ("srv/web/web-dump.sh", "", DUMP, True),
    ("srv/web/nightly-web.sh", "", DUMP, True),
    ("srv/web/deploy-with-backup.sh", "", DEPLOY, True),
    ("home/deploy/scripts/pgsave.sh", "", DUMP, True),
    # the command line says it backs up: watched as a backup, like "v-update-sys-queue backup"
    ("srv/shop/deploy.sh", " --backup", DEPLOY, True),
]


def _timer_jobs(base: Path) -> list[dict]:
    """The timers as the panel gets them from a helper that lists every one of them"""
    out = []
    for name, rel, desc, _body, _keep in TIMERS:
        script = str(base / rel)
        out.append({"id": f"systemd:{name}.timer", "kind": "systemd", "name": name, "unit": f"{name}.service",
                    "desc": desc.format(script=script), "script": script})
    return out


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
        for name, rel, desc, body, _keep in TIMERS:
            script = _script(base, rel, body)
            _timer(base, name, script, desc.format(script=script))
        _write(base / "etc/cron.d/web", "".join(
            f"{m} * * * * root {_script(base, rel, body)}{args} >> /var/log/web-cron.log 2>&1\n"
            for m, (rel, args, body, _keep) in enumerate(CRON)))

        helper = _write(base / "helper.sh", _helper_source(base), 0o755)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "KERVAX_CB_RUNS": str(base / "state/runs.tsv"),
               "LC_ALL": "C"}
        res = subprocess.run(["bash", str(helper), "custom-scan"], capture_output=True, text=True,
                             timeout=120, env=env)
        assert res.returncode == 0, res.stdout + res.stderr
        yield json.loads(res.stdout), _timer_jobs(base)
    finally:
        shutil.rmtree(base)


def _names(scan, kind):
    return {j["name"] for j in scan[0]["jobs"] if j["kind"] == kind}


def test_deploy_timer_with_pg_dump_is_not_an_own_backup(scan):
    """The autodeploy dumps the database only for its own rollback before migrations. Its
    failed docker pull was reported as "own backup app-deploy failed"."""
    assert not {"app-deploy", "app-rollout"} & _names(scan, "systemd")


def test_deploy_cron_job_with_pg_dump_is_not_an_own_backup(scan):
    assert "web-deploy.sh" not in _names(scan, "cron")


def test_dump_timers_stay_own_backups(scan):
    """A dump timer, also one with a neutral name and pg_dump only in its script, is still found
    and its failure is a failed backup."""
    timers = {j["name"]: j for j in scan[0]["jobs"] if j["kind"] == "systemd"}
    assert {"db-dump", "nightly", "pg-save"} <= set(timers)
    assert timers["nightly"]["engines"] == ["PostgreSQL"] and timers["nightly"]["ok"] == 0
    assert {"web-dump.sh", "nightly-web.sh", "pgsave.sh"} <= _names(scan, "cron")


def test_deployer_named_a_backup_stays(scan):
    """A backup word or a backup tool in the name wins: deploy-backup and pgbackrest-deploy are
    watched as backups."""
    assert {"deploy-backup", "pgbackrest-deploy"} <= _names(scan, "systemd")
    assert "deploy-with-backup.sh" in _names(scan, "cron")


def test_deploy_in_a_description_does_not_decide(scan):
    """systemd-run puts the command into Description (/srv/deploy/pgsave.sh), free text says
    "before the deploy window": both are real backups."""
    assert {"pg-copy", "run-r5c1d2"} <= _names(scan, "systemd")


def test_timers_match_the_rule(scan):
    assert _names(scan, "systemd") == {t[0] for t in TIMERS if t[4]}


def test_cron_jobs_match_the_rule(scan):
    """deploy.sh --backup: the command line says backup, so the job is watched (the panel offers
    "do not watch" for it), the same as an updater with a backup argument."""
    assert _names(scan, "cron") == {Path(c[0]).name for c in CRON if c[3]}


def test_panel_keeps_the_same_timers_as_the_helper(scan):
    """The panel's copy of the rule (for nodes with an older helper) keeps exactly what the helper
    lists, on the same timers."""
    from types import SimpleNamespace

    from app import custom_backups

    srv = SimpleNamespace(last_report={"extras": {"custom-backups": {"v": 1, "ts": NOW, "jobs": scan[1]}}})
    assert {j["name"] for j in custom_backups.jobs_of(srv)} == _names(scan, "systemd")
