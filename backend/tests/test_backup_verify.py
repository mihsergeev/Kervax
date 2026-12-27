"""Проверка восстановления бэкапа: файлы из снапшота сверяются с диском, дампы читаются, итог
недельной проверки - в алерт, "Что сломано" и карточку бэкапа."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from app import backup_verify, collector
from app.models import AlertEvent, Server
from tests.test_alert_repeat import _env, _tick

NOW = datetime(2026, 10, 11, 12, 0, tzinfo=timezone.utc)
T = int(NOW.timestamp())


def _rep(**kw):
    b = {"v": 1, "ts": T - 3600, "secs": 14, "snap": "5e288fd8", "snap_ts": T - 7200,
         "files": {"ok": 8, "skipped": 1, "bad": []},
         "dumps": [{"engine": "pg@db-1", "file": "/backup/pg@db-1/all.sql.gz", "ok": True}], "err": ""}
    b.update(kw)
    return {"extras": {"backup-verify": b}}


def _srv(rep):
    return Server(id=1, name="n1", token_hash="x", enabled=True, backup_not_required=True, last_seen=NOW,
                  offline_after_seconds=120, alert_sustain_seconds=900, last_report=rep,
                  alert_state={}, alert_mutes=[], cpu_alert_percent=0, mem_alert_percent=0,
                  disk_warn_percent=0, disk_alert_percent=0, disk_crit_percent=0, temp_alert_c=0,
                  conntrack_alert_percent=0, disk_temp_alert_c=0, db_conn_alert_percent=0,
                  web_5xx_alert_percent=0, kube_expiry_warn_days=[])


def test_passing_check():
    assert backup_verify.problems(_rep(), NOW) == []
    v = backup_verify.view(_rep(), NOW)
    assert v["files_ok"] == 8 and v["dumps_ok"] == ["pg@db-1"] and v["level"] == 0
    assert backup_verify.problems({"extras": {"backup-verify": {"v": 1, "ts": T, "skip": "no backup"}}}, NOW) == []
    assert backup_verify.view({}, NOW) is None


def test_dump_that_was_not_read_to_the_end_is_neither_good_nor_bad():
    late = {"engine": "pg@db-1", "file": "/backup/pg@db-1/all.sql.gz", "ok": None, "code": "not_checked"}
    for files in ({"ok": 8, "bad": []}, {"ok": 0, "bad": []}):
        rep = _rep(files=files, dumps=[late])
        assert backup_verify.problems(rep, NOW) == [] and not backup_verify.proven(rep)
        v = backup_verify.view(rep, NOW)
        assert (v["level"], v["dumps_ok"], v["dumps_unchecked"]) == (0, [], ["pg@db-1"])
        s = _srv(rep)
        assert collector._server_conditions(s, NOW)["backup_restore"][0] == 0  # новой тревоги нет
        s.alert_state = {"backup_restore": 2}
        assert "backup_restore" not in collector._server_conditions(s, NOW)  # и отбоя открытой тоже
    # рядом с прочитанным и с поврежденным судят по ним
    good, bad = {"engine": "mysql", "file": "/b/x", "ok": True}, {"engine": "mysql", "file": "/b/x", "ok": False}
    assert backup_verify.proven(_rep(dumps=[late, good])) and not backup_verify.proven(_rep(dumps=[late, bad]))
    assert backup_verify.problems(_rep(dumps=[late, bad]), NOW) == [(2, "дамп mysql из снапшота не читается (/b/x)")]
    assert backup_verify.view(_rep(), NOW)["dumps_unchecked"] == []


def test_failures():
    rep = _rep(files={"ok": 6, "skipped": 0, "bad": ["/etc/a.conf", "/etc/b.conf"]},
               dumps=[{"engine": "pg@db-1", "file": "/backup/pg@db-1/x.gz", "ok": False}])
    assert backup_verify.problems(rep, NOW) == [
        (2, "проверка восстановления: 2 файла из снапшота не совпали с диском (/etc/a.conf, /etc/b.conf)"),
        (2, "дамп pg@db-1 из снапшота не читается (/backup/pg@db-1/x.gz)"),
    ]
    assert backup_verify.problems(_rep(err="snapshots: Fatal: unable to open repository"), NOW) == [
        (1, "проверка восстановления не выполнилась: snapshots: Fatal: unable to open repository")]
    old = _rep(ts=T - 12 * 86400)
    assert backup_verify.problems(old, NOW) == [(1, "восстановление не проверялось 12 дней")]


def test_dumps_that_could_not_be_judged():
    """helper 0.62: каталог дампов вне бэкапа - один пункт на сервер, дамп новее бэкапа или еще не снятый - не беда."""
    def d(engine, code, file, why=""):
        return {"engine": engine, "file": file, "ok": None, "code": code, "why": why}

    out = backup_verify.problems(_rep(dumps=[
        d("pg@a", "not_in_backup", "/data/dumps/pg@a/all.sql.gz", "the dump directory /data/dumps is not in the backup"),
        d("pg@b", "not_in_backup", "/data/dumps", "the dump directory /data/dumps is not in the backup")]), NOW)
    assert out == [(1, "каталог дампов не входит в бэкап, копии дампов есть только на самой ноде: /data/dumps")]
    what, facts = backup_verify.tg_short(out)
    assert what == "Дампы есть только на самой ноде" and "/data/dumps" in facts[0]
    # ни файлов, ни проверенных дампов, но ждать нечего: следующий бэкап их возьмет
    assert backup_verify.problems(_rep(files={"ok": 0, "bad": []}, dumps=[
        d("pg", "newer", "/backup"), d("mysql", "not_yet", "/backup")]), NOW) == []
    assert backup_verify.problems(_rep(dumps=[d("pg", "odd", "/backup")]), NOW) == [(1, "дамп pg не проверен: odd")]


def test_no_recovery_samples_is_unknown():
    rep = _rep(files={"ok": 0, "skipped": 1, "bad": []}, dumps=[])
    assert backup_verify.problems(rep, NOW) == [(1, "проверка восстановления не нашла файлов и дампов для проверки")]
    assert backup_verify.view(rep, NOW)["level"] == 1
    rep["extras"]["backup-verify"]["dumps"] = [{"engine": "pg", "ok": True}]
    assert backup_verify.problems(rep, NOW) == []


def test_alert_and_home_row():
    s = _srv(_rep(files={"ok": 7, "bad": ["/etc/a.conf"]}))
    lvl, ctx = collector._server_conditions(s, NOW)["backup_restore"]
    assert lvl == 2 and ctx["detail"] == "проверка восстановления: 1 файл из снапшота не совпал с диском (/etc/a.conf)"
    rows = [p for p in collector.server_problems(s, NOW) if p["kind"] == "backup_restore"]
    assert [(p["level"], p["section"], p["srv"]) for p in rows] == [(2, "backups", False)]
    s.last_report = _rep()
    assert collector._server_conditions(s, NOW)["backup_restore"][0] == 0
    s.last_report = {}
    assert "backup_restore" not in collector._server_conditions(s, NOW)


@pytest.mark.parametrize("ok", [None, False])
def test_dump_directory_outside_the_backup_is_not_a_damaged_dump(ok):
    """not_in_backup приходит и с ok: null, и с ok: false: один общий пункт, а не "дамп не читается"."""
    s = _srv(_rep(dumps=[{"engine": e, "file": f"/data/dumps/{e}/all.sql.gz", "ok": ok, "code": "not_in_backup",
                          "why": "the dump directory /data/dumps is not in the backup"} for e in ("pg@a", "pg@b")]))
    text = "каталог дампов не входит в бэкап, копии дампов есть только на самой ноде: /data/dumps"
    assert backup_verify.problems(s.last_report, NOW) == [(1, text)]
    s.alert_state = {"backup_restore": 2}  # был поврежденный дамп: это не отбой
    lvl, ctx = collector._server_conditions(s, NOW)["backup_restore"]
    assert lvl == 1 and ctx["detail"] == text


def test_recovery_needs_something_proven():
    """Открытый алерт закрывает проверенное (ok: true) без проваленного. Пустой итог и "судить рано" - не отбой."""
    def d(ok, code=""):
        return {"engine": "pg", "file": "/backup/x.gz", "ok": ok, "code": code}

    def closes(**kw):
        s = _srv(_rep(**kw))
        assert collector._server_conditions(s, NOW).get("backup_restore", (0,))[0] <= 1
        s.alert_state = {"backup_restore": 2}
        return collector._server_conditions(s, NOW).get("backup_restore", (None,))[0] == 0

    empty = {"ok": 0, "bad": []}
    for dumps in ([d(None, "newer")], [d(None, "not_yet")], [d(None, "newer"), d(None, "not_yet")]):
        assert not closes(files=empty, dumps=dumps)
        assert not closes(dumps=dumps)  # файлы совпали, а о дампах по-прежнему ничего не известно
    assert not closes(files=empty, dumps=[])
    assert not closes(dumps=[d(True), d(False, "not_in_backup")])
    assert closes(dumps=[d(True), d(None, "newer")])
    assert closes(dumps=[])  # дампов на сервере нет, файлы восстановились


def test_helper_has_verify():
    """helper отдает проверку командой verify и запускает её из ежеминутного refresh"""
    src = (Path(__file__).resolve().parents[2] / "agent" / "backup-setup.sh").read_text(encoding="utf-8")
    assert "KERVAX_SETUP_VERSION=0.64" in src and "verify_bin()" in src
    # настройки бэкапа - из юнита (EnvironmentFile=, User=), файл переменных читается как данные:
    # на старых нодах /etc/systemd-resta.conf - скрипт уведомления с curl, "." слал ложное
    # "бэкап с ошибкой"; под cron PATH без /usr/sbin, и runuser не находился
    assert "verify_ctx()" in src and "verify_env()" in src and "EnvironmentFiles" in src
    body = src[src.index("verify_restic() {"):src.index("verify_json_str()")]
    assert '. "$PROV_ENV"' not in body and "source" not in body
    assert 'export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin' in src
    assert "  verify)        cmd_verify ;;" in src and "verify_maybe || true" in src
    assert "\r" not in src


# ---------------- блокировки restic: проверка не оставляет их в репозитории (backup-setup 0.46) ----------------
# Найдено на живом клиенте: дамп из снапшота читался через head -c 8M, restic умирал от SIGPIPE, его блокировка
# оставалась в репозитории, и prune клиентского скрипта (без unlock) падал каждую неделю.

HSRC = (Path(__file__).resolve().parents[2] / "agent" / "backup-setup.sh").read_text(encoding="utf-8")

# restic-заглушка: пишет вызовы в calls, чтение без --no-lock отмечает в locked (настоящий restic
# положил бы блокировку), блокировки - файлы в locks/, unlock убирает старше 30 минут, как restic
FAKE_RESTIC = r'''#!/usr/bin/env bash
T=@T@
echo "$*" >> "$T/calls"
nl=0; a=()
for x in "$@"; do if [ "$x" = --no-lock ]; then nl=1; else a+=("$x"); fi; done
case "${a[0]}" in
  --help) echo "  --no-lock   --retry-lock duration"; exit 0 ;;
  snapshots|dump|ls|cat|list|find|stats) [ "$nl" = 1 ] || echo "${a[0]}" >> "$T/locked" ;;
esac
case "${a[0]}" in
  snapshots) printf '[{"time":"%s","id":"%s"}]\n' "$(date -u -d "@$(cat "$T/snapts")" +%Y-%m-%dT%H:%M:%SZ)" \
               "$(printf 'ab%.0s' $(seq 32))" ;;
  list) ls "$T/locks" ;;
  cat) cat "$T/locks/${a[2]}" || exit 1 ;;
  unlock) for f in "$T"/locks/*; do
            [ -f "$f" ] || continue
            t=$(sed -n 's/.*"time": *"\([^"]*\)".*/\1/p' "$f")
            [ $(( $(date +%s) - $(date -d "$t" +%s) )) -gt 1800 ] && rm -f "$f"
          done; echo unlocked >> "$T/unlocks" ;;
  ls) find "${a[2]}" ;;
  dump) cat "${a[2]}" ;;
esac
'''

VERIFY_CASE = r'''
mklock() {  # id host user exclusive age_s
  printf '{\n  "time": "%s",\n  "exclusive": %s,\n  "hostname": "%s",\n  "username": "%s",\n  "pid": 4194305,\n  "uid": 0,\n  "gid": 0\n}\n' \
    "$(date -u -d "@$(( $(date +%s) - $5 ))" +%Y-%m-%dT%H:%M:%SZ)" "$4" "$2" "$3" > "$T/locks/$1"
}
id64() { printf "$1%.0s" $(seq 64); }
mkdir -p "$T/locks" "$T/data" "$T/dumps.d" "$T/dumpdir/pg/db-1/20260101-000000"
now=$(date +%s); echo $((now - 3600)) > "$T/snapts"
for i in 1 2 3; do echo "file $i" > "$T/data/f$i.conf"; done
: > "$T/dumps.d/pg@db-1.sh"; chmod 0700 "$T/dumps.d/pg@db-1.sh"
# дамп больше 8 МБ: head обрывает чтение посередине
{ echo "-- PostgreSQL database dump"; head -c 9000000 /dev/urandom; printf "\n-- PostgreSQL database dump complete\n"; } | gzip -1 > "$T/dumpdir/pg/db-1/20260101-000000/app.sql.gz"
touch -d "@$((now - 7200))" "$T"/data/* "$T/dumpdir/pg/db-1/20260101-000000"/* "$T/dumpdir/pg/db-1/20260101-000000"
# путь от каталога теста: в полном пути есть /tmp/, а такие каталоги проверка пропускает
printf 'INCLUDE_MODE="include"\nINCLUDES_STR="data"\nEXCLUDES_STR=""\n' > "$T/script"; cd "$T"
echo "RESTIC_REPOSITORY=rest:https://backup.example/n1/" > "$T/env"
RESTIC_BIN="$T/restic"; PROV_CACERT="$T/none.pem"; DUMPS_D="$T/dumps.d"; DUMP_DIR_BASE="$T/dumpdir"
verify_ctx() { VENV="$T/env"; VUSER=root; VHOME="$T"; VSCRIPT="$T/script"; }
sleep() { echo "sleep $*" >> "$T/sleeps"; }
'''


def _helper_body() -> str:
    body = re.search(r"<<'HELPER_EOF'\n(.*?)\nHELPER_EOF\n", HSRC, re.S).group(1)
    return body[:body.index('\ncase "${1:-}" in\n')]


def _verify(tmp_path: Path, locks: str = "") -> tuple[dict, dict]:
    bash = shutil.which("bash")
    if not bash or not shutil.which("gzip"):
        pytest.skip("нет bash или gzip")
    (tmp_path / "restic").write_text(FAKE_RESTIC.replace("@T@", tmp_path.as_posix()), encoding="utf-8", newline="\n")
    (tmp_path / "restic").chmod(0o755)
    fd, path = tempfile.mkstemp(suffix=".sh")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(_helper_body() + '\nT="$(cd "$1" && pwd)"\n' + VERIFY_CASE + locks + "\ncmd_verify\n")
        out = subprocess.run([bash, path, tmp_path.as_posix()], capture_output=True, text=True, timeout=120,
                             encoding="utf-8")
    finally:
        os.unlink(path)
    assert out.returncode == 0, out.stderr
    assert "unbound variable" not in out.stderr
    rd = lambda n: (tmp_path / n).read_text(encoding="utf-8") if (tmp_path / n).exists() else ""  # noqa: E731
    files = {n: rd(n) for n in ("calls", "locked", "unlocks", "sleeps")}
    files["locks"] = sorted(p.name[:4] for p in (tmp_path / "locks").iterdir())
    return json.loads(out.stdout.strip().splitlines()[-1]), files


def test_verify_reads_without_locks(tmp_path):
    """все чтения restic в проверке с --no-lock и без --retry-lock: блокировка не пишется, обрывать restic можно"""
    rep, f = _verify(tmp_path)
    assert rep["err"] == "" and rep["files"]["ok"] == 3 and rep["dumps"][0]["ok"] is True
    assert rep["locks_cleared"] == 0
    assert f["locked"] == "", f"restic без --no-lock: {f['locked']}"
    calls = f["calls"].splitlines()
    assert any(c.startswith("dump ") for c in calls) and any(c.startswith("snapshots ") for c in calls)
    assert all("--no-lock" in c for c in calls if not c.startswith("--help")), calls
    assert not any("--retry-lock" in c for c in calls) and f["unlocks"] == ""


def test_verify_clears_only_its_own_stale_lock(tmp_path):
    """своя брошенная блокировка (этот хост, пользователь бэкапа, общая, процесса нет) снимается"""
    rep, f = _verify(tmp_path, 'mklock "$(id64 a)" "$(hostname)" root false 86400\n')
    assert rep["locks_cleared"] == 1 and f["unlocks"] and f["locks"] == [] and rep["err"] == ""


def test_verify_keeps_locks_when_a_foreign_one_is_stale(tmp_path):
    """restic unlock снял бы и чужую старую блокировку - тогда не трогаем ничего, свою тоже"""
    rep, f = _verify(tmp_path, 'mklock "$(id64 a)" "$(hostname)" root false 86400\n'
                               'mklock "$(id64 b)" other-host root false 86400\n')
    assert rep["locks_cleared"] == 0 and f["unlocks"] == "" and f["locks"] == ["aaaa", "bbbb"]
    # чужой пользователь на этом же хосте и свежая своя (процесс мог только что выйти) - тоже не свои
    rep, f = _verify(tmp_path, 'rm -f "$T"/locks/* "$T/unlocks"\n'
                               'mklock "$(id64 c)" "$(hostname)" someone false 86400\n'
                               'mklock "$(id64 d)" "$(hostname)" root false 60\n')
    assert rep["locks_cleared"] == 0 and f["unlocks"] == "" and f["locks"] == ["cccc", "dddd"]


def test_verify_waits_out_an_exclusive_lock(tmp_path):
    """живая эксклюзивная блокировка (prune или check сервера бэкапов): проверка ждет, как раньше --retry-lock"""
    rep, f = _verify(tmp_path, 'mklock "$(id64 e)" backup-server root true 60\n')
    assert "locked exclusively" in rep["err"] and f["sleeps"].count("sleep 30") == 39
    assert rep["snap"] == "" and rep["snap_ts"] == 0
    assert not any(c.startswith(("dump ", "snapshots ")) for c in f["calls"].splitlines())
    assert f["locks"] == ["eeee"] and f["unlocks"] == ""


def test_verify_does_not_sample_the_working_directory_without_includes(tmp_path):
    rep, f = _verify(tmp_path, 'sed -i \'s/INCLUDES_STR="data"/INCLUDES_STR=""/\' "$T/script"\n')
    assert rep["files"]["ok"] == 0
    assert rep["dumps"][0]["ok"] is True
    assert not any(" ./data/" in call for call in f["calls"].splitlines())


@pytest.mark.skipif(sys.platform != "linux" or not shutil.which("restic"), reason="needs Linux and restic")
def test_verify_selects_latest_snapshot_after_backup_paths_change(tmp_path):
    base = ["restic", "--repo", str(tmp_path / "repo"), "--password-file", str(tmp_path / "password")]
    (tmp_path / "password").write_text("fixture-password\n", encoding="utf-8")
    (tmp_path / "dumps").mkdir()
    subprocess.run(base + ["init", "--quiet"], check=True)
    host = subprocess.check_output(["hostname"], text=True).strip()
    for directory, when, backup_host in (("old", "2020-01-01 10:00:00", host),
                                          ("current", "2020-01-02 10:00:00", host),
                                          ("other", "2020-01-03 10:00:00", "other-fixture-host")):
        (tmp_path / directory).mkdir()
        (tmp_path / directory / "file").write_text(directory, encoding="utf-8")
        subprocess.run(base + ["backup", "--quiet", "--time", when, "--host", backup_host, directory],
                       cwd=tmp_path, check=True)
    newest = json.loads(subprocess.check_output(base + ["snapshots", "--json", "--host", host, "latest"]))[0]
    check = tmp_path / "check.sh"
    check.write_text(_helper_body() + r'''
cd "$1"
DUMPS_D="$PWD/dumps"
verify_ctx() { return 0; }
verify_restic() { restic --repo "$PWD/repo" --password-file "$PWD/password" "$@"; }
VSCRIPT="$PWD/runner"
printf 'INCLUDE_MODE="include"\nINCLUDES_STR="current"\n' > "$VSCRIPT"
touch -t 201901011000 current/file
cmd_verify
''', encoding="utf-8")
    out = subprocess.run(["bash", str(check), str(tmp_path)], capture_output=True, text=True, check=True)
    report = json.loads(out.stdout)
    assert report["err"] == ""
    assert report["snap"] == newest["short_id"] and report["files"]["ok"] == 1


def test_verify_reruns_after_an_old_helper():
    """проверка старого helper'а (без locks_cleared) могла оставить блокировку: следующая идет сразу"""
    body = HSRC[HSRC.index("verify_maybe() {"):HSRC.index("\ncase \"${1:-}\" in\n")]
    assert """grep -q '"locks_cleared":' "$VERIFY_JSON" """ in body and "&& age=" in body
    # head в проверке только у restic с --no-lock
    for line in HSRC.splitlines():
        if "verify_restic" in line and "| head" in line:
            assert "--no-lock" in line, line
    assert 'lock="--no-lock"' in HSRC


def _dump(engine, ok, code="", why=""):
    return {"engine": engine, "file": f"/backup/{engine}/x.gz", "ok": ok, "code": code, "why": why}


LATE = ("not_checked", "read for 180 seconds, the rest was not checked")
LAYOUT = ("not_checked", "the dumps are in directories of their own, the check does not know this layout")
ODD = ("not_checked", "all.txt: whole, but it does not start like a dump")


@pytest.mark.parametrize("dumps,want", [
    ([_dump("pg@a", True), _dump("mysql", True)], ""),
    ([_dump("pg@a", None, *LATE), _dump("mysql", True)], None),  # второй дамп прочитан, но алерт был не о нем
    ([_dump("pg@a", None, "newer"), _dump("mysql", True)], None),
    ([_dump("mysql", True)], None),  # не проверялся, но настроен
    ([_dump("pg@a", None, *LAYOUT), _dump("mysql", True)], "прочитать не умеет"),
    ([_dump("pg@a", None, *ODD)], "прочитать не умеет"),
])
@pytest.mark.parametrize("since", [None, NOW - timedelta(days=14)])
def test_alert_about_a_dump_closes_by_that_dump(dumps, want, since):
    rep = {**_rep(dumps=dumps), "backup": {"dumps": [{"engine": "pg", "container": "a"}, {"engine": "mysql"}]}}
    got = backup_verify.verdict(rep, ["pg@a"], since, NOW)
    assert got == want if not want else want in got, got


def test_alert_about_a_dump_that_is_no_longer_taken_or_never_judged():
    rep = {**_rep(dumps=[_dump("mysql", True)]), "backup": {"dumps": [{"engine": "mysql"}]}}
    assert backup_verify.verdict(rep, ["pg@a"], None, NOW) == "дамп pg@a больше не снимается"
    assert backup_verify.verdict({**rep, "backup": None}, ["pg@a"], None, NOW) is None  # о бэкапе сейчас не известно
    # конфиг бэкапа пропал или битый: что настроено, неизвестно. Прочитан без дампов - их больше нет
    for lost in ({"present": True, "manageable": False}, {"present": True, "manageable": False, "dumps": []},
                 {"present": True}, {"manageable": True, "dumps": "?"}):
        assert backup_verify.verdict({**rep, "backup": lost}, ["pg@a"], None, NOW) is None, lost
    assert "не снимается" in backup_verify.verdict({**rep, "backup": {"manageable": True}}, ["pg@a"], None, NOW)
    late = _rep(dumps=[_dump("pg@a", None, *LATE)])
    assert "больше 15 дней" in backup_verify.verdict(late, ["pg@a"], NOW - timedelta(days=16), NOW)
    # алерт открыт панелью, которая не помнила, о каких он дампах
    assert backup_verify.verdict(late, [], None, NOW) is None
    assert "не умеет" in backup_verify.verdict(_rep(dumps=[_dump("pg@a", None, *LAYOUT)]), [], None, NOW)
    assert backup_verify.verdict(_rep(dumps=[_dump("pg@a", None, *LAYOUT), _dump("mysql", True)]), [], None, NOW) == ""


@pytest.mark.calm  # закрытие тоже ждет _SETTLE_S
@pytest.mark.parametrize("end,said,why", [
    ("read", 1, ""), ("layout", 0, "прочитать не умеет"), ("removed", 0, "больше не снимается"), ("late", 0, "15 дней")])
async def test_broken_dump_alert_ends_honestly(tmp_path, monkeypatch, end, said, why):
    """Дамп не читался, потом проверка о нем ничего не сказала: "снова проходит" не приходит. Прочиталась -
    отбой, прочитать не сможет никогда или дамп убрали - закрыто строкой в истории. Сломается снова - алерт."""
    engine, factory, cfg, sent = await _env(tmp_path, monkeypatch)
    now = [datetime.now(timezone.utc) + timedelta(days=1)]

    async def run(dumps, hours, taken=("pg", "mysql")):
        start = len(sent)
        for _ in range(hours * 12):
            now[0] += timedelta(minutes=5)
            rep = _rep(ts=int(now[0].timestamp()) - 3600, dumps=dumps)
            rep["backup"] = {"present": False, "dumps": [
                {"engine": e, "files": 3, "last_ts": int(now[0].timestamp()) - 3600} for e in taken]}
            await _tick(factory, cfg, now[0], rep)
        return [x for x in sent[start:] if "осстан" in x or "Дамп" in x or "дамп" in x]

    try:
        assert len(await run([_dump("pg", False), _dump("mysql", True)], 3)) == 1
        assert await run([_dump("pg", None, *LATE), _dump("mysql", True)], 3) == []
        now[0] += timedelta(days=15 if end == "late" else 2)
        async with factory() as s:
            assert (await s.get(Server, 1)).alert_state["backup_restore_who"] == ["pg"]
        out = await run([_dump("pg", True) if end == "read" else _dump("pg", None, *(LATE if end == "late" else LAYOUT)),
                         _dump("mysql", True)][end == "removed":], 3,
                        ("mysql",) if end == "removed" else ("pg", "mysql"))
        assert len(out) == said and all("✅" in x for x in out), out
        async with factory() as s:
            st = (await s.get(Server, 1)).alert_state
            closed = [e.text for e in await s.scalars(select(AlertEvent)) if "без отбоя" in e.text]
        assert not any(st.get(k) for k in ("backup_restore", "backup_restore_who", "backup_restore_wait")), st
        assert len(closed) == (not said) and (said or why in closed[0]), closed
        assert len(await run([_dump("pg", False), _dump("mysql", True)], 4)) == 1
    finally:
        await engine.dispose()


@pytest.mark.calm
@pytest.mark.parametrize("step", [1, 5])
async def test_dump_never_read_again_closes_on_a_frequent_tick(tmp_path, monkeypatch, step):
    """Срок ожидания дампа вышел: алерт закрывается через _SETTLE_S, хотя между тиками меньше выдержки."""
    engine, factory, cfg, _sent = await _env(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc) + timedelta(days=1)

    async def run(minutes, *dumps):
        nonlocal now
        for _ in range(minutes // step):
            now += timedelta(minutes=step)
            await _tick(factory, cfg, now, _rep(ts=int(now.timestamp()) - 3600, dumps=[*dumps, _dump("mysql", True)]))
        async with factory() as s:
            return dict((await s.get(Server, 1)).alert_state)

    try:
        assert (await run(30, _dump("pg", False)))["backup_restore"] == 2
        waits = (await run(30, _dump("pg", None, *LATE)))["backup_restore_wait"]
        now += timedelta(days=15) - timedelta(minutes=40)
        st = await run(20, _dump("pg", None, *LATE))
        assert st["backup_restore"] == 2 and st["backup_restore_wait"] == waits
        st = await run(20, _dump("pg", None, *LATE))
        assert not any(st.get(k) for k in ("backup_restore", "backup_restore_who", "backup_restore_wait")), st
    finally:
        await engine.dispose()
