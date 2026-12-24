"""Контрольные точки чтения журналов cron и OOM, на синтетическом journalctl."""

import json
import os
import re
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


AGENT = Path(__file__).resolve().parents[2] / "agent"
NOW = 1_790_000_000
LAST = NOW - 60
WEEK_START = NOW - 7 * 86400
JOB = "/bin/work"
CRON_ROW = f"{NOW - 5}.000000 node CRON[7]: (root) CMD ({JOB})\n"
LEGACY_HEADER = "-- Logs begin at Mon 2026-09-21 00:00:00 UTC, end at Tue 2026-09-22 00:00:00 UTC. --\n"
NEW_HEADER = "-- Journal begins at Mon 2026-09-21 00:00:00 UTC, ends at Tue 2026-09-22 00:00:00 UTC. --\n"
# После грязного выключения journalctl пропускает поврежденный файл журнала, пишет об этом в
# stderr и читает остальное с кодом 0.
TRUNCATED = "Journal file /var/log/journal/0123/system@0456.journal~ is truncated, ignoring file.\n"
CORRUPTED = "Journal file /var/log/journal/0123/user-1000@0789.journal~ corrupted, ignoring file.\n"
READ_ERROR = "Failed to iterate through journal: Input/output error\n"


def _helper(name):
    source = (AGENT / f"{name}-setup.sh").read_text(encoding="utf-8")
    return source.split("<<'HELPER_EOF'\n", 1)[1].split("\nHELPER_EOF\n", 1)[0]


@pytest.fixture
def journal(tmp_path):
    bash = shutil.which("bash")
    if not bash or not shutil.which("awk"):
        pytest.skip("нужны bash и awk")

    def response(mode, code, stdout="", stderr=""):
        (tmp_path / f"{mode}.rc").write_text(str(code), encoding="utf-8")
        (tmp_path / f"{mode}.out").write_text(stdout, encoding="utf-8", newline="\n")
        (tmp_path / f"{mode}.err").write_text(stderr, encoding="utf-8", newline="\n")

    def run(body):
        script = tmp_path / "run.sh"
        # Git Bash can't set Unix permissions on a Windows test directory.
        if os.name == "nt":
            body = 'install() { mkdir -p "${@: -1}"; }\n' + body
        script.write_text(f'''\
set -u -o pipefail  # as the helpers run: pipefail changes what a pipeline in a condition answers
export LC_ALL=C
JOURNAL_TEST_DIR=$PWD
# the journal directory of the test (jfiles): none unless the test writes its path to "jdirs"
KERVAX_JOURNAL_DIRS=$(cat "$JOURNAL_TEST_DIR/jdirs" 2>/dev/null)
date() {{ printf '%s\\n' {NOW}; }}
timeout() {{ shift; "$@"; }}
journalctl() {{
  # given files, journalctl stops at the first one it cannot open: the test writes "broken" in it
  local a
  for a in "$@"; do
    case $a in
      --file=*)
        if [ ! -e "${{a#--file=}}" ] || [ "$(cat "${{a#--file=}}")" = broken ]; then
          printf '%s\\n' "$*" >> "$JOURNAL_TEST_DIR/opened"
          echo "Failed to open files: No data available" >&2
          return 1
        fi ;;
    esac
  done
  # systemd 219 (CentOS 7) knows no short-unix: the test leaves the iso-only mark
  case " $* " in
    *' -n 0 '*)
      printf '%s\\n' "$*" >> "$JOURNAL_TEST_DIR/probes"
      [ ! -f "$JOURNAL_TEST_DIR/iso-only" ] || {{ echo "Unknown output format 'short-unix'." >&2; return 1; }}
      return 0 ;;
    *' -o short-unix '*)
      [ ! -f "$JOURNAL_TEST_DIR/iso-only" ] || {{ echo "Unknown output format 'short-unix'." >&2; return 1; }} ;;
  esac
  printf '%s\\n' "$*" >> "$JOURNAL_TEST_DIR/calls"
  # journald closes the active file while the read goes on
  if [ -f "$JOURNAL_TEST_DIR/rotate" ]; then
    rm -f "$JOURNAL_TEST_DIR/rotate"
    mv "$KERVAX_JOURNAL_DIRS/system.journal" "$KERVAX_JOURNAL_DIRS/system@rotated.journal"
    : > "$KERVAX_JOURNAL_DIRS/system.journal"
  fi
  local mode=tail
  case " $* " in
    *' --after-cursor='*) mode=cursor ;;
    *' --since '*) mode=since ;;
  esac
  cat "$JOURNAL_TEST_DIR/$mode.out"
  cat "$JOURNAL_TEST_DIR/$mode.err" >&2
  return "$(cat "$JOURNAL_TEST_DIR/$mode.rc")"
}}
: > "$JOURNAL_TEST_DIR/calls"
{body}
''', encoding="utf-8", newline="\n")
        result = subprocess.run([bash, script.name], cwd=tmp_path, capture_output=True, text=True, timeout=15)
        assert result.returncode == 0, result.stderr
        return (tmp_path / "calls").read_text(encoding="utf-8").splitlines()

    return response, run


@pytest.fixture
def cron(tmp_path, journal):
    cache = tmp_path / "cron.cache"
    cache.write_text(f"C\t{LAST}\tbefore\nL\thost|{JOB}\t{LAST}\t{LAST // 3600}:2\nX\t\n",
                     encoding="utf-8", newline="\n")
    (tmp_path / "rows").write_text(f"M\t42\tcron\thost\t1\nT\t42\t/etc/crontab\troot\t* * * * *\tset\t{JOB}\n",
                                  encoding="utf-8", newline="\n")
    (tmp_path / "tree").touch()
    response, run = journal

    def collect():
        # Обнаружение процессов заменено готовыми строками, запись отчета и кэша настоящие.
        calls = run(f'''
TMPD=$PWD
CACHE=$PWD/cron.cache
OUT=$PWD/cron.json
NOW={NOW}
FIRST_S=86400
MAX_RUN=5
MAX_JOBS=300
HOSTCRON=1
''' + _helper("cron").split("# -- the journal of the host cron:", 1)[1].split("\n", 1)[1])
        return calls, json.loads((tmp_path / "cron.json").read_text(encoding="utf-8"))

    return cache, response, collect


@pytest.mark.parametrize("status", [1, 124, 137])
def test_cron_failed_read_does_not_process_partial_stdout(cron, status):
    cache, response, collect = cron
    before = cache.read_bytes()
    response("cursor", status, CRON_ROW + "-- cursor: partial\n")
    response("since", status, CRON_ROW + "-- cursor: partial\n")

    calls, report = collect()

    assert len(calls) == 1 and "--after-cursor=before" in calls[0]
    if status == 1:
        assert cache.read_bytes() == before
    else:
        lines = cache.read_bytes().splitlines(keepends=True)
        assert lines.pop(1) == b"B\t1000\n"
        assert b"".join(lines) == before
    assert report["journal"] is False and report["jobs"][0]["runs"] == -1


@pytest.mark.parametrize(("status", "stdout"), [
    (0, "-- No entries --\n"),
    (1, "-- No entries --\n"),
    (1, LEGACY_HEADER + "-- No entries --\n"),
    (1, LEGACY_HEADER),
])
def test_cron_empty_selection_keeps_cursor_without_fallback(cron, status, stdout):
    cache, response, collect = cron
    response("cursor", status, stdout)

    calls, report = collect()

    assert len(calls) == 1
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tbefore"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 2


def test_cron_retries_timed_out_cursor_in_batches_and_counts_only_committed_reads(cron):
    cache, response, collect = cron
    response("cursor", 124, CRON_ROW + "-- cursor: discarded\n")
    collect()
    calls, report = collect()
    assert len(calls) == 1 and "--after-cursor=before --lines=1000" in calls[0]
    assert cache.read_text(encoding="utf-8").splitlines()[:2] == [f"C\t{LAST}\tbefore", "B\t500"]
    assert report["journal"] is False

    # Use a small cap to exercise a complete batch without making a large test journal.
    cache.write_text(cache.read_text(encoding="utf-8").replace("B\t500", "B\t2"), encoding="utf-8", newline="\n")
    response("cursor", 0, CRON_ROW * 2 + "-- cursor: before\n")
    calls, report = collect()
    assert "--after-cursor=before --lines=2" in calls[0] and report["journal"] is False
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{LAST}\tbefore"

    response("cursor", 0, CRON_ROW * 2 + "-- cursor: batch\n")
    calls, report = collect()
    assert "--after-cursor=before --lines=2" in calls[0] and report["journal"] is False
    assert cache.read_text(encoding="utf-8").splitlines()[:2] == [f"C\t{NOW - 5}\tbatch", "B\t4"]

    response("cursor", 0, CRON_ROW + "-- cursor: after\n")
    calls, report = collect()
    assert "--after-cursor=batch --lines=4" in calls[0]
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tafter"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 5

    response("cursor", 1, "-- No entries --\n")
    calls, report = collect()
    assert len(calls) == 1 and "--after-cursor=after" in calls[0] and "--lines=" not in calls[0]
    assert report["journal"] is True and report["jobs"][0]["runs"] == 5


def test_cron_retries_rejected_cursor_from_last_success(cron):
    cache, response, collect = cron
    before = cache.read_bytes()
    response("cursor", 1, stderr="Failed to seek to cursor: Invalid argument\n")
    response("since", 1, CRON_ROW + "-- cursor: partial\n", "Failed to iterate through journal: Input/output error\n")

    calls, report = collect()

    assert len(calls) == 2 and f"--since @{LAST}" in calls[1]
    assert cache.read_bytes() == before
    assert report["journal"] is False

    response("since", 0, CRON_ROW + "-- cursor: after\n")
    calls, report = collect()
    assert f"--since @{LAST}" in calls[1]
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tafter"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 3


def test_cron_second_run_reads_after_cursor_without_cap(cron):
    """Обычное состояние со второго запуска: курсор есть, ограничения чтения нет (JCAP=0)."""
    cache, response, collect = cron
    cache.write_text(f"L\thost|{JOB}\t{LAST}\t{LAST // 3600}:2\nX\t\n", encoding="utf-8", newline="\n")
    response("since", 0, CRON_ROW + "-- cursor: first\n")

    calls, report = collect()
    assert len(calls) == 1 and f"--since @{NOW - 86400}" in calls[0]
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tfirst"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 3

    response("cursor", 0, CRON_ROW + "-- cursor: second\n")
    calls, report = collect()
    assert calls == ["-t CRON -t CROND --after-cursor=first -o short-unix --no-pager --show-cursor"]
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tsecond"
    assert "B\t" not in cache.read_text(encoding="utf-8")
    assert report["journal"] is True and report["jobs"][0]["runs"] == 4


@pytest.mark.parametrize("stderr", [TRUNCATED, CORRUPTED, TRUNCATED + CORRUPTED, "any other note\n"],
                         ids=["truncated", "corrupted", "both", "other"])
def test_cron_status_0_with_stderr_is_a_read(cron, stderr):
    cache, response, collect = cron
    response("cursor", 0, CRON_ROW + "-- cursor: after\n", stderr)

    calls, report = collect()

    assert len(calls) == 1 and "--after-cursor=before" in calls[0]
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tafter"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 3


@pytest.mark.parametrize(("stdout", "stderr"), [
    ("", "-- No entries --\n"),
    ("-- No entries --\n", TRUNCATED),
    (LEGACY_HEADER, CORRUPTED + "-- No entries --\n"),
    (NEW_HEADER + "-- No entries --\n", ""),
], ids=["stderr-marker", "marker-and-note", "header-note-marker", "new-header"])
def test_cron_status_1_empty_selection_is_not_an_error(cron, stdout, stderr):
    cache, response, collect = cron
    response("cursor", 1, stdout, stderr)

    calls, report = collect()

    assert len(calls) == 1
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tbefore"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 2


@pytest.mark.parametrize(("stdout", "stderr"), [
    ("", READ_ERROR),
    ("-- No entries --\n", READ_ERROR),
    ("", TRUNCATED),
    (CRON_ROW + "-- cursor: partial\n", TRUNCATED),
], ids=["read-error", "marker-and-error", "note-only", "partial-stdout"])
def test_cron_status_1_with_a_real_error_keeps_cursor(cron, stdout, stderr):
    cache, response, collect = cron
    before = cache.read_bytes()
    response("cursor", 1, stdout, stderr)

    calls, report = collect()

    assert len(calls) == 1
    assert cache.read_bytes() == before
    assert report["journal"] is False and report["jobs"][0]["runs"] == -1


def _leftovers(base, prefix):
    """Каталоги, которые оставляет запуск, убитый SIGKILL: старый и свежий свои, старый чужой."""
    old, fresh, foreign = (base / f"{prefix}abc123", base / f"{prefix}def456", base / ".other.ghi789")
    for d in (old, fresh, foreign):
        d.mkdir()
        (d / "j").write_text("x", encoding="utf-8")
    stale = time.time() - 2 * 3600
    for d in (old, foreign):
        os.utime(d, (stale, stale))
    link = None
    if os.name != "nt":
        # симлинк на старый чужой каталог: find -H разыменует только стартовую точку, внутри по ссылкам не идет и цель не трогает
        outside = base.parent / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x", encoding="utf-8")
        os.utime(outside, (stale, stale))
        link = base / f"{prefix}lnk000"
        link.symlink_to(outside, target_is_directory=True)
    return old, fresh, foreign, link


def _assert_cleaned(base, old, fresh, foreign, link):
    # остался только свежий свой, чужой и ссылка; каталог самого запуска убран ловушкой EXIT
    kept = {p.name for p in base.iterdir() if p.name.startswith(".")}
    assert kept == {fresh.name, foreign.name} | ({link.name} if link else set())
    if link is not None:
        assert link.is_symlink() and (base.parent / "outside" / "keep").is_file()


def test_cron_removes_only_own_stale_staging_dirs(tmp_path, journal):
    _, run = journal
    state = tmp_path / "state"
    state.mkdir()
    dirs = _leftovers(state, ".cron.")
    helper = _helper("cron")
    start = helper.index("NOW=$(date +%s)\n")
    run("CACHE=$PWD/state/cron.cache\n" + helper[start:helper.index("\n# -- cron daemons", start)] + "\n")

    _assert_cleaned(state, *dirs)


@pytest.fixture
def oom(tmp_path, journal):
    response, run = journal
    state = tmp_path / "oom"
    state.mkdir()
    report_path = tmp_path / "oom.json"
    (tmp_path / "passwd").write_text("test:x:1000:1000::/home/test:/bin/sh\n", encoding="utf-8", newline="\n")

    def collect():
        helper = _helper("units").split('\ncase "${1:-scan}"', 1)[0]
        return run(helper.replace("/etc/passwd", '"$PWD/passwd"') + '''
OOM_DIR=$PWD/oom
OOM_OUT=$PWD/oom.json
oom_scan
''')

    return state, report_path, response, collect


def _unit_line(when, unit):
    return f"{when}.000000 node systemd[1]: {unit}.service: Failed with result 'oom-kill'.\n"


def test_oom_backfill_timeout_does_not_advance_to_tail(oom):
    state, path, response, collect = oom
    row = _unit_line(WEEK_START + 1000, "worker")
    response("since", 124, row + "-- cursor: partial\n")
    response("tail", 0, row + "-- cursor: tail\n")

    calls = collect()

    assert len(calls) == 1 and f"--since @{WEEK_START} --until @{WEEK_START + 86400}" in calls[0]
    assert {p.name for p in state.iterdir()} == {"backfill_span"}
    assert (state / "backfill_span").read_text(encoding="utf-8").strip() == "43200"
    assert not path.exists()

    response("since", 0, row)
    calls = collect()
    assert f"--since @{WEEK_START} --until @{WEEK_START + 43200}" in calls[0]
    assert (state / "backfill_until").read_text(encoding="utf-8").strip() == str(WEEK_START + 43200)
    assert "worker.service" in (state / "kills.tsv").read_text(encoding="utf-8")
    assert not (state / "cursor").exists() and not path.exists()

    response("since", 0, "-- No entries --\n")
    calls = collect()
    assert f"--since @{WEEK_START + 43200 - 30}" in calls[0]
    assert (state / "backfill_until").read_text(encoding="utf-8").strip() == str(WEEK_START + 129600)
    assert not path.exists()


@pytest.mark.parametrize("status", [1, 124, 137])
def test_oom_failed_cursor_read_preserves_history_and_report(oom, status):
    state, path, response, collect = oom
    known = _unit_line(NOW - 50, "known")
    (state / "backfill_until").write_text(str(LAST), encoding="utf-8")
    response("since", 0, known + "-- cursor: before\n")
    collect()
    before = {p.name: p.read_bytes() for p in state.iterdir()}
    report_before = path.read_bytes()
    response("cursor", status, _unit_line(NOW - 5, "new") + "-- cursor: partial\n")

    calls = collect()

    assert len(calls) == 1 and "--after-cursor=before" in calls[0]
    after = {p.name: p.read_bytes() for p in state.iterdir()}
    if status in (124, 137):
        assert after.pop("backfill_span") == b"43200\n"
    assert after == before
    assert path.read_bytes() == report_before

    if status in (124, 137):
        response("since", 0, _unit_line(WEEK_START + 3, "retained"))
        calls = collect()
        assert len(calls) == 1 and f"--since @{WEEK_START} --until @{WEEK_START + 43200}" in calls[0]
        assert (state / "backfill_until").read_text(encoding="utf-8").strip() == str(WEEK_START + 43200)
        assert (state / "cursor").read_bytes() == before["cursor"]
        assert "retained.service" in (state / "kills.tsv").read_text(encoding="utf-8")
        assert "new.service" not in (state / "kills.tsv").read_text(encoding="utf-8")
        assert path.read_bytes() == report_before


def test_oom_cursor_read_out_of_time_is_replayed_from_the_cursor_not_a_week_back(oom):
    # ревью L1 (units 0.10): после таймаута чтения по курсору повтор шел с начала недели, окном за
    # запуск, и oom.json стоял 14 запусков и дольше. Теперь - со времени записи курсора (поле t=)
    state, path, response, collect = oom
    at = NOW - 120
    cursor = f"s={SEQID};i=454fa1;b={SEQID};m=16d103d6e40;t={at * 1_000_000:x};x=df30fb9b1f5a48a9"
    (state / "backfill_until").write_text(str(LAST), encoding="utf-8")
    response("since", 0, _unit_line(NOW - 3000, "known") + f"-- cursor: {cursor}\n")
    collect()
    assert (state / "cursor").read_text(encoding="utf-8").strip() == cursor
    report_before = path.read_bytes()

    response("cursor", 124, _unit_line(NOW - 60, "new") + "-- cursor: partial\n")
    calls = collect()
    assert len(calls) == 1 and f"--after-cursor={cursor}" in calls[0]
    assert (state / "backfill_until").read_text(encoding="utf-8").strip() == str(at)
    assert (state / "cursor").read_text(encoding="utf-8").strip() == cursor and path.read_bytes() == report_before

    # следующий запуск читает с курсора (минус 30 с), до конца, и отчет снова идет
    response("since", 0, _unit_line(NOW - 60, "new") + "-- cursor: after\n")
    calls = collect()
    assert len(calls) == 1 and f"--since @{at - 30}" in calls[0], calls
    assert "--until" not in calls[0] and "--show-cursor" in calls[0]
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "after"
    assert not (state / "backfill_until").exists() and not (state / "backfill_span").exists()
    report = json.loads(path.read_text(encoding="utf-8"))
    assert [u["unit"] for u in report["units"]] == ["known.service", "new.service"]


def test_oom_replays_rejected_cursor_without_duplicate_events(oom):
    state, path, response, collect = oom
    (state / "backfill_until").write_text(str(LAST), encoding="utf-8")
    known = _unit_line(NOW - 50, "known")
    killed = (f"{NOW - 51}.000001 node kernel: Memory cgroup out of memory: Killed process 42 (worker) "
              "total-vm:100kB, anon-rss:50kB, UID:1000\n")
    detail = (f"{NOW - 51}.000000 node kernel: oom-kill:constraint=CONSTRAINT_MEMCG,task_memcg=/test.slice,pid=42\n")
    response("since", 0, killed + known + "-- cursor: before\n")
    collect()
    before = path.read_bytes()

    response("cursor", 1, stderr="Failed to seek to cursor: Invalid argument\n")
    older = _unit_line(WEEK_START + 86400, "older")
    response("since", 0, older)
    calls = collect()
    assert len(calls) == 2 and f"--since @{WEEK_START} --until @{WEEK_START + 86400}" in calls[1]
    assert "--show-cursor" not in calls[1] and path.read_bytes() == before
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "before"

    response("since", 0, older)
    calls = collect()
    assert len(calls) == 1 and f"--since @{WEEK_START + 86400 - 30}" in calls[0]
    response("since", 0, "-- No entries --\n")
    for _ in range(4):
        assert len(collect()) == 1
    assert path.read_bytes() == before

    response("since", 0, detail + killed + known + _unit_line(NOW - 5, "new") + "-- cursor: after\n")
    calls = collect()
    assert len(calls) == 1 and f"--since @{NOW - 86400 - 30}" in calls[0]
    assert "--until" not in calls[0] and "--show-cursor" in calls[0]
    assert not (state / "backfill_until").exists()
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "after"
    report = json.loads(path.read_text(encoding="utf-8"))
    assert [event["unit"] for event in report["units"]] == ["older.service", "known.service", "new.service"]
    assert [event["pid"] for event in report["kills"]] == [42]

    response("cursor", 1, "-- No entries --\n")
    calls = collect()
    assert len(calls) == 1 and "--after-cursor=after" in calls[0]
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "after"


def test_oom_empty_recent_journal_resumes_at_watermark(oom):
    state, path, response, collect = oom
    (state / "backfill_until").write_text(str(LAST), encoding="utf-8")
    response("since", 1, LEGACY_HEADER + "-- No entries --\n")

    calls = collect()

    assert len(calls) == 1 and f"--since @{LAST - 30}" in calls[0]
    assert (state / "backfill_until").read_text(encoding="utf-8").strip() == str(NOW)
    assert not (state / "cursor").exists()
    assert json.loads(path.read_text(encoding="utf-8"))["kills"] == []

    calls = collect()
    assert len(calls) == 1 and f"--since @{NOW - 30}" in calls[0]


def test_oom_status_0_with_stderr_advances_cursor_and_records_kill(oom):
    state, path, response, collect = oom
    (state / "cursor").write_text("before\n", encoding="utf-8")
    response("cursor", 0, _unit_line(NOW - 5, "new") + "-- cursor: after\n", TRUNCATED + CORRUPTED)

    calls = collect()

    assert len(calls) == 1 and "--after-cursor=before" in calls[0]
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "after"
    assert "new.service" in (state / "kills.tsv").read_text(encoding="utf-8")
    assert [event["unit"] for event in json.loads(path.read_text(encoding="utf-8"))["units"]] == ["new.service"]


def test_oom_window_read_with_stderr_advances_watermark(oom):
    state, path, response, collect = oom
    response("since", 0, _unit_line(WEEK_START + 10, "old"), TRUNCATED)

    calls = collect()

    assert len(calls) == 1 and f"--since @{WEEK_START} --until @{WEEK_START + 86400}" in calls[0]
    assert (state / "backfill_until").read_text(encoding="utf-8").strip() == str(WEEK_START + 86400)
    assert "old.service" in (state / "kills.tsv").read_text(encoding="utf-8")


@pytest.mark.parametrize(("stdout", "stderr", "empty"), [
    ("", "-- No entries --\n", True),
    (LEGACY_HEADER + "-- No entries --\n", TRUNCATED, True),
    ("", READ_ERROR, False),
    ("", TRUNCATED, False),
    (_unit_line(NOW - 5, "new") + "-- cursor: partial\n", TRUNCATED, False),
], ids=["stderr-marker", "header-marker-note", "read-error", "note-only", "partial-stdout"])
def test_oom_status_1_tells_empty_selection_from_error(oom, stdout, stderr, empty):
    state, path, response, collect = oom
    (state / "cursor").write_text("before\n", encoding="utf-8")
    response("cursor", 1, stdout, stderr)

    calls = collect()

    assert len(calls) == 1 and "--after-cursor=before" in calls[0]
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "before"
    if empty:
        assert json.loads(path.read_text(encoding="utf-8"))["units"] == []
    else:
        assert not path.exists() and not (state / "kills.tsv").exists()


def test_oom_removes_only_own_stale_scan_dirs(oom):
    state, path, response, collect = oom
    dirs = _leftovers(state, ".scan.")
    response("since", 0, "-- No entries --\n")

    collect()

    _assert_cleaned(state, *dirs)


# Массивы, которые раскрываются под set -u как "${a[@]}" и пустыми там не бывают: константы,
# проверка длины (или запасной список) прямо перед раскрытием, либо функция под set +u.
# Все остальные раскрываются как ${a[@]+"${a[@]}"} (срез - ${a[@]+"${a[@]:0:N}"}).
NON_EMPTY = {
    "backup-setup.sh": {
        "SCRIPT_CANDS": "константа", "TIMER_CANDS": "константа", "MY_CNFS": "константа",
        "UNIT_SVCS": "константа", "CB_PROM_DIRS": "константа", "rules": "константа",
        "GRAFANA_ROOTS": "константа, всегда непуст", "GRAFANA_HOST_DBS": "константа, всегда непуст",
        "props": "перед systemd-run в нем всегда есть EnvironmentFile",
        "paths": "проверка длины в cmd_set_paths/cmd_provision, у adopt запасной список",
        "targets": "проверка длины", "inc": "проверка длины", "dirs": "проверка длины",
        "CB_CONTAINERS": "cmd_custom_scan идет под set +u", "toks": "cmd_custom_scan идет под set +u",
        "cron_rows": "cmd_custom_scan идет под set +u", "jobs": "cmd_custom_scan идет под set +u",
        "all": "процессы ноды, в списке есть и сам скрипт", "left": "проверка длины", "names": "path_names всегда печатает сам путь",
    },
    "backupserver-setup.sh": {
        "KEEP": "в созданном скрипте очистки всегда четыре --keep-*",
        "options": "константа", "retention": "проверка длины", "names": "проверка длины", "old": "проверка длины",
        "need": "непуст или выход раньше", "details": "mapfile строки, n > 0 проверен",
        "ids": "длина сверена с n > 0",
    },
    "dbstat-setup.sh": {"dirs": "проверка длины"},
    "fpm-setup.sh": {"args": "проверка длины"},
    "mirror-setup.sh": {"SSH": "собран из константы", "kvs": "awk всегда печатает десять полей"},
    "queues-setup.sh": {"args": "всегда содержит -N -B ..."},
    "webfiles-setup.sh": {"paths": "список непуст ([ -s ])", "untracked": "проверка длины",
                          "GIT_SAFE": "константа, всегда непуст"},
    "webserver-setup.sh": {
        "CFG_ENVS": "проверка длины", "CFG_ARGV": "cfg_find успешен только с непустым",
        "extra": "проверка длины (haproxy)", "CFG_CMD": "задан, когда cfg_* успешен",
    },
}
SAFE_ARRAY = re.compile(r'\$\{(\w+)\[@\]\+"\$\{\1\[@\](?::[^}"]*)?\}"\}|\$\{[#!]\w+\[@\]\}|\$\{\w+\[\*\]-\}')


@pytest.mark.parametrize("script", sorted(p.name for p in AGENT.glob("*.sh")))
def test_agent_script_runs_on_bash_42(script):
    """CentOS 7: bash 4.2. Под set -u bash младше 4.4 считает пустой "${a[@]}" несвязанным."""
    source = (AGENT / script).read_text(encoding="utf-8")
    allowed = NON_EMPTY.get(script, {})
    unsafe = set()
    for line in source.splitlines():
        if line.lstrip().startswith("#"):
            continue
        unsafe |= set(re.findall(r"\$\{(\w+)\[[@*]\]", SAFE_ARRAY.sub("", line)))
    assert unsafe <= set(allowed), sorted(unsafe - set(allowed))
    # исключения не устаревают молча
    assert set(allowed) <= unsafe, sorted(set(allowed) - unsafe)
    # и ничего из bash 4.3+
    code = "\n".join(x for x in source.splitlines() if not x.lstrip().startswith("#"))
    for construct in ("declare -n", "local -n", "mapfile -d", "readarray -d", "wait -n", "@Q}", "@E}", "@P}", "@A}"):
        assert construct not in code, construct


# -- systemd 219 (CentOS 7): no -o short-unix, the journal is read as short-iso --
MSK = timezone(timedelta(hours=3))


def _iso(when, tz=MSK):
    """Строка времени short-iso systemd 219: 2026-12-01T14:45:05+0300."""
    return datetime.fromtimestamp(when, tz).strftime("%Y-%m-%dT%H:%M:%S%z")


def _iso_awk():
    programs = {name: _helper(name).split("JISO_AWK='", 1)[1].split("\n{ print }'", 1)[0] + "\n{ print }"
                for name in ("cron", "units", "changes")}
    assert programs["cron"] == programs["units"] == programs["changes"]
    return programs["cron"]


def _to_unix(lines):
    awk = shutil.which("awk")
    if not awk:
        pytest.skip("нужен awk")
    result = subprocess.run([awk, _iso_awk()], input="".join(lines), capture_output=True, text=True,
                            encoding="utf-8", timeout=15)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()


@pytest.mark.parametrize("stamp", [
    "2026-12-01T14:45:05+0300", "2026-12-01T14:45:05-0500", "2026-12-01T14:45:05+00:00",
    "2026-12-01T14:45:05+05:30", "2026-12-01T14:45:05Z", "2026-12-31T23:59:59-0500",
    "2027-01-01T00:00:00+0300", "2028-02-29T12:00:00+0300", "2024-02-29T23:30:00-0100",
    "2100-03-01T00:00:00Z", "1970-01-01T00:00:00Z", "2038-01-19T03:14:08Z", "2026-12-01T14:45:05.123456+03:00",
])
def test_short_iso_time_becomes_epoch(stamp):
    expected = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    [line] = _to_unix([f"{stamp} node kernel: Out of memory\n"])
    seconds, rest = line.split(" ", 1)
    assert re.fullmatch(r"[0-9]+\.[0-9]{6}", seconds) and rest == "node kernel: Out of memory"
    assert float(seconds) == pytest.approx(expected, abs=1e-6)


def test_short_iso_leaves_other_lines_alone():
    lines = [LEGACY_HEADER, "-- cursor: s=0123;i=42\n", "-- No entries --\n",
             "    continuation 2026-12-01T14:45:05+0300 x\n", "2026-12-01 14:45:05 not iso\n"]
    assert _to_unix(lines) == [x.rstrip("\n") for x in lines]


def test_cron_reads_short_iso_where_short_unix_is_unknown(tmp_path, cron):
    cache, response, collect = cron
    (tmp_path / "iso-only").touch()
    row = f"{_iso(NOW - 5)} node CROND[7]: (root) CMD ({JOB})\n"
    cache.write_text(f"L\thost|{JOB}\t{LAST}\t{LAST // 3600}:2\nX\t\n", encoding="utf-8", newline="\n")
    response("since", 0, LEGACY_HEADER + row + "-- cursor: first\n")

    calls, report = collect()
    assert len(calls) == 1 and f"--since @{NOW - 86400} -o short-iso " in calls[0]
    assert (tmp_path / "probes").read_text(encoding="utf-8").count("\n") == 1
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tfirst"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 3
    assert report["jobs"][0]["last"] == NOW - 5

    response("cursor", 0, row + "-- cursor: second\n")
    calls, report = collect()
    assert calls == ["-t CRON -t CROND --after-cursor=first -o short-iso --no-pager --show-cursor"]
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tsecond"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 4

    response("cursor", 1, LEGACY_HEADER + "-- No entries --\n")
    calls, report = collect()
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tsecond"
    assert report["journal"] is True and report["jobs"][0]["runs"] == 4


def test_oom_reads_short_iso_where_short_unix_is_unknown(tmp_path, oom):
    state, path, response, collect = oom
    (tmp_path / "iso-only").touch()
    (state / "cursor").write_text("before\n", encoding="utf-8")
    kill = (f"{_iso(NOW - 51)} node kernel: Memory cgroup out of memory: Killed process 42 (worker) "
            "total-vm:100kB, anon-rss:50kB, UID:1000\n")
    unit = f"{_iso(NOW - 50)} node systemd[1]: worker.service: Failed with result 'oom-kill'.\n"
    response("cursor", 0, LEGACY_HEADER + kill + unit + "-- cursor: after\n")

    calls = collect()

    assert len(calls) == 1 and "--after-cursor=before --show-cursor -o short-iso " in calls[0]
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "after"
    report = json.loads(path.read_text(encoding="utf-8"))
    assert [(k["ts"], k["pid"], k["name"]) for k in report["kills"]] == [(NOW - 51, 42, "worker")]
    assert [(u["ts"], u["unit"]) for u in report["units"]] == [(NOW - 50, "worker.service")]

    # окно по дате (первый запуск без курсора) тоже читается в short-iso
    (state / "cursor").unlink()
    (state / "kills.tsv").unlink()
    response("since", 0, f"{_iso(WEEK_START + 10)} node systemd[1]: old.service: Failed with result 'oom-kill'.\n")
    calls = collect()
    assert len(calls) == 1 and "-o short-iso " in calls[0]
    assert (state / "backfill_until").read_text(encoding="utf-8").strip() == str(WEEK_START + 86400)
    assert f"U\t{WEEK_START + 10}.000000\told.service" in (state / "kills.tsv").read_text(encoding="utf-8")


def _ssh_line(when, user, how="publickey", iso=False):
    stamp = _iso(when) if iso else f"{when}.000000"
    return f"{stamp} node sshd[7]: Accepted {how} for {user} from 203.0.113.7 port 50000 ssh2\n"


def _lastseen(tmp_path, run):
    """changes-setup: lastseen_update на синтетическом journalctl, файл записи - в каталоге теста."""
    head = _helper("changes").split("\nnow=$(date +%s)\n", 1)[0]
    run(head + f'\nLASTSEEN=$PWD/lastseen\nlastseen_update {NOW}\n')
    lines = (tmp_path / "lastseen").read_text(encoding="utf-8").splitlines()
    return lines[0], sorted(lines[1:])


@pytest.mark.parametrize("iso", [False, True], ids=["short-unix", "short-iso"])
def test_changes_records_ssh_logins_where_short_unix_is_unknown(tmp_path, journal, iso):
    # changes 0.10 читал журнал sshd только в short-unix: на systemd 219 (CentOS 7) каждое чтение
    # падало, и последние входы по SSH не записывались. Заголовок "-- Logs begin at" journalctl до 250
    # первой строкой делал началом записи момент первого запуска
    response, run = journal
    if iso:
        (tmp_path / "iso-only").touch()
    old, recent = NOW - 3 * 86400, NOW - 600
    response("tail", 0, LEGACY_HEADER + _ssh_line(old, "alice", iso=iso)
             + _ssh_line(recent, "bob", "password", iso=iso))
    since, users = _lastseen(tmp_path, run)
    assert since == f"#since {old}" and users == [f"alice {old}", f"bob {recent}"]
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert ("-o short-iso" in calls) == iso and ("-o short-unix" in calls) != iso
    # следующие запуски - последние минуты, тем же форматом
    response("since", 0, _ssh_line(NOW - 60, "alice", iso=iso))
    since, users = _lastseen(tmp_path, run)
    assert since == f"#since {old}" and users == [f"alice {NOW - 60}", f"bob {recent}"]


def test_jfmt_is_the_same_in_every_helper_that_reads_the_journal_as_text():
    texts = {_function(_helper(n), "jfmt") for n in ("cron", "units", "changes")}
    assert len(texts) == 1


def test_short_unix_stays_where_journalctl_knows_it(tmp_path, oom):
    state, path, response, collect = oom
    (state / "cursor").write_text("before\n", encoding="utf-8")
    response("cursor", 0, _unit_line(NOW - 5, "new") + "-- cursor: after\n")

    calls = collect()

    assert len(calls) == 1 and "-o short-unix " in calls[0]
    assert (tmp_path / "probes").read_text(encoding="utf-8").splitlines() == ["-n 0 -o short-unix --no-pager"]
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "after"


@pytest.mark.parametrize("script", sorted(p.name for p in AGENT.glob("*.sh")))
def test_agent_script_ps_columns_one_per_option(script):
    """procps-ng 3.3.10 (CentOS 7) reads "-o pid=,ppid=,args=" as one column: pid with the header
    ",ppid=,args=". The helpers then saw no process at all (no crond, php-fpm or supervisord there).
    Each column with an empty header needs its own -o."""
    src = (AGENT / script).read_text(encoding="utf-8")
    bad = re.findall(r"-o +[a-z_]+=,[a-z_]", src)
    assert not bad, f"{script}: {bad}"


# -- the journal files one read opens (units-setup 0.10, cron-setup 0.7) --
# journalctl without --file opens every journal file; on a small VM with an 8 MB disk read-ahead
# that read 0.5 GB of a 2.7 GB journal per call. The helpers name the files a read can need.
SEQID = "0123456789abcdef0123456789abcdef"
JOURNAL_HELPERS = ("units", "cron", "fpm", "diskhealth", "changes")


def _archived(d, first, last, kind="system", seq=1):
    """Archived file: the time of its first entry is in its name, the mtime is its last entry."""
    f = d / f"{kind}@{SEQID}-{seq:016x}-{first * 1_000_000:016x}.journal"
    f.write_bytes(b"x")
    os.utime(f, (last, last))
    return f.name


def _jdir(tmp_path):
    d = tmp_path / "jdir"
    d.mkdir()
    for name in ("system.journal", "user-1000.journal"):
        (d / name).write_bytes(b"x")
        os.utime(d / name, (NOW, NOW))
    (tmp_path / "jdirs").write_text("jdir", encoding="utf-8")
    return d


def _files(call):
    return sorted(a.split("/")[-1] for a in call.split() if a.startswith("--file="))


def _function(src, name):
    return re.search(rf"\n{name}\(\) \{{\n.*?\n\}}\n", src, re.S).group(0)


def _units():
    return _helper("units").split('\ncase "${1:-scan}"', 1)[0]


def test_journal_file_functions_are_the_same_in_every_helper():
    sources = {n: _helper(n) for n in JOURNAL_HELPERS}
    for fn, where in (("jfiles", JOURNAL_HELPERS), ("jctl", JOURNAL_HELPERS),
                      ("jsame", ("units", "cron", "fpm")), ("jcur_ts", ("units", "cron", "fpm"))):
        texts = {_function(sources[n], fn) for n in where}
        assert len(texts) == 1, fn


def test_every_journal_read_of_a_minute_helper_names_its_files():
    # the first fill of the SSH logins in changes-setup reads the whole history once per node
    once = {"since=$(timeout 20 journalctl -o \"$JFMT\" --no-pager 2>/dev/null | jiso"
            " | awk '!/^-- / { print; exit }' | cut -d. -f1)",
            'timeout 60 journalctl -r -u ssh -u sshd -o "$JFMT" --no-pager 2>/dev/null | jiso | lastseen_parse > "$raw"'}
    for name in JOURNAL_HELPERS:
        src = _helper(name)
        assert re.search(r"\bjctl [0-9\"$]", src), name
        for line in src.replace(_function(src, "jctl"), "\n").splitlines():
            line = line.strip()
            if line.startswith("#") or "journalctl" not in line or "command -v journalctl" in line:
                continue
            assert line in once, f"{name}: {line}"


def test_jfiles_picks_files_by_time(tmp_path, journal):
    d = _jdir(tmp_path)
    old = _archived(d, NOW - 10 * 86400, NOW - 9 * 86400, seq=1)
    day = _archived(d, NOW - 86400, NOW - 1800, seq=2)
    user_old = _archived(d, NOW - 10 * 86400, NOW - 9 * 86400, kind="user-1000", seq=3)
    user_day = _archived(d, NOW - 86400, NOW - 1800, kind="user-1000", seq=4)
    broken = d / "system@00000000000abcde-0000000000012345.journal~"
    broken.write_bytes(b"x")
    os.utime(broken, (NOW - 600, NOW - 600))
    for name in ("system.journal.tmp", "notes.txt"):
        (d / name).write_bytes(b"x")
    _, run = journal
    run(_units() + f'''
pick() {{ jfiles "$@"; printf '%s\\n' "${{JF[*]-}}" >> picked; }}
pick {NOW - 60}
pick {NOW - 60} "" all
pick {NOW - 9 * 86400 - 100} {NOW - 9 * 86400 + 100}
pick 0
pick {NOW - 60}x
''')
    lines = (tmp_path / "picked").read_text(encoding="utf-8").splitlines()
    assert _files(lines[0]) == sorted(["system.journal", day, broken.name])
    assert _files(lines[1]) == sorted(["system.journal", day, broken.name, "user-1000.journal", user_day])
    # around a moment 9 days ago: the file that ends then, not the one that begins later
    assert _files(lines[2]) == sorted(["system.journal", old, broken.name])
    assert _files(lines[3]) == sorted(["system.journal", old, day, broken.name])
    # anything but a number reads everything rather than nothing
    assert _files(lines[4]) == _files(lines[3])
    assert user_old not in " ".join(lines)


def test_jfiles_without_a_journal_directory_opens_everything(tmp_path, journal):
    (tmp_path / "jdirs").write_text("missing", encoding="utf-8")
    _, run = journal
    run(_units() + f'\njfiles {NOW}; printf "%s|%s\\n" "${{#JF[@]}}" "${{JF[*]-}}" > picked\n')
    assert (tmp_path / "picked").read_text(encoding="utf-8") == "0|\n"


@pytest.mark.parametrize(("cursor", "seconds"), [
    (f"s={SEQID};i=454fa1;b={SEQID};m=16d103d6e40;t=661bcbf1bc9c6;x=df30fb9b1f5a48a9", 0x661bcbf1bc9c6 // 1_000_000),
    ("before", 0), ("s=1;t=;x=2", 0), ("s=1;t=zz;x=2", 0),
])
def test_cursor_time(tmp_path, journal, cursor, seconds):
    _, run = journal
    run(_units() + f"\njcur_ts '{cursor}' > ts\n")
    assert int((tmp_path / "ts").read_text(encoding="utf-8")) == seconds


def test_cron_cursor_read_opens_files_since_the_last_read(tmp_path, cron):
    cache, response, collect = cron
    d = _jdir(tmp_path)
    old = _archived(d, NOW - 3 * 86400, NOW - 2 * 86400, seq=1)
    recent = _archived(d, NOW - 86400, LAST - 600, seq=2)
    response("cursor", 0, CRON_ROW + "-- cursor: after\n")

    calls, report = collect()

    assert len(calls) == 1 and "--after-cursor=before" in calls[0]
    assert _files(calls[0]) == sorted(["system.journal", recent]) and old not in calls[0]
    assert (tmp_path / "probes").read_text(encoding="utf-8").startswith("--file=jdir/system.journal ")
    assert report["journal"] is True and report["jobs"][0]["runs"] == 3

    # the first read looks a day back: the files of that day
    cache.write_text(f"L\thost|{JOB}\t{LAST}\t{LAST // 3600}:2\nX\t\n", encoding="utf-8", newline="\n")
    response("since", 0, CRON_ROW + "-- cursor: first\n")
    calls, _ = collect()
    assert f"--since @{NOW - 86400}" in calls[0] and _files(calls[0]) == sorted(["system.journal", recent])


def test_cron_rotation_during_the_read_keeps_the_cursor(tmp_path, cron):
    cache, response, collect = cron
    _jdir(tmp_path)
    before = cache.read_bytes()
    (tmp_path / "rotate").touch()
    response("cursor", 0, CRON_ROW + "-- cursor: after\n")

    calls, report = collect()

    assert len(calls) == 1 and cache.read_bytes() == before
    assert report["journal"] is False and report["jobs"][0]["runs"] == -1
    # the next run reads after the same cursor, with the file just closed
    calls, report = collect()
    assert "--after-cursor=before" in calls[0] and "system@rotated.journal" in calls[0]
    assert cache.read_text(encoding="utf-8").splitlines()[0] == f"C\t{NOW}\tafter"
    assert report["journal"] is True


def test_oom_cursor_read_opens_files_since_the_last_read(tmp_path, oom):
    state, path, response, collect = oom
    d = _jdir(tmp_path)
    old = _archived(d, NOW - 4 * 86400, NOW - 3 * 86400 + 600, seq=1)
    cursor = f"s={SEQID};i=1;t={(NOW - 3 * 86400) * 1_000_000:x};x=2"
    (state / "cursor").write_text(cursor + "\n", encoding="utf-8")
    response("cursor", 1, "-- No entries --\n")

    # no read since the cursor is known: the files from the cursor on
    calls = collect()
    assert len(calls) == 1 and f"--after-cursor={cursor}" in calls[0]
    assert _files(calls[0]) == sorted(["system.journal", "user-1000.journal", old])
    assert (state / "read_at").read_text(encoding="utf-8").strip() == str(NOW)
    assert (state / "cursor").read_text(encoding="utf-8").strip() == cursor

    # then the read that went to the end is the floor, and the file of the cursor's entry stays:
    # journalctl before 255 skips the first entry after a cursor it cannot find
    calls = collect()
    assert _files(calls[0]) == sorted(["system.journal", "user-1000.journal", old])


def test_oom_rotation_during_the_read_keeps_the_cursor(tmp_path, oom):
    state, path, response, collect = oom
    _jdir(tmp_path)
    (state / "cursor").write_text("before\n", encoding="utf-8")
    (state / "read_at").write_text(f"{LAST}\n", encoding="utf-8")
    (tmp_path / "rotate").touch()
    response("cursor", 0, _unit_line(NOW - 5, "new") + "-- cursor: after\n")

    collect()
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "before"
    assert (state / "read_at").read_text(encoding="utf-8").strip() == str(LAST)
    assert not path.exists()

    calls = collect()
    assert "system@rotated.journal" in calls[0]
    assert (state / "cursor").read_text(encoding="utf-8").strip() == "after"
    assert [e["unit"] for e in json.loads(path.read_text(encoding="utf-8"))["units"]] == ["new.service"]


def test_oom_date_window_opens_the_files_of_the_window(tmp_path, oom):
    state, path, response, collect = oom
    d = _jdir(tmp_path)
    first = _archived(d, WEEK_START - 86400, WEEK_START + 3600, seq=1)
    later = _archived(d, WEEK_START + 3 * 86400, WEEK_START + 4 * 86400, seq=2)
    # the systemd of a user notes in its own journal which of its units lost a process
    user = _archived(d, WEEK_START - 86400, WEEK_START + 3600, kind="user-1000", seq=3)
    response("since", 0, "-- No entries --\n")

    calls = collect()

    assert f"--since @{WEEK_START} --until @{WEEK_START + 86400}" in calls[0]
    assert _files(calls[0]) == sorted(["system.journal", "user-1000.journal", first, user])
    assert later not in calls[0]


def test_failed_unit_log_is_read_once_per_failure(tmp_path, journal):
    response, run = journal
    d = _jdir(tmp_path)
    failed = NOW - 10 * 86400
    around = _archived(d, failed - 7200, failed + 3600, seq=1)
    before = _archived(d, failed - 5 * 86400, failed - 3 * 86400, seq=2)
    after = _archived(d, failed + 2 * 86400, failed + 3 * 86400, seq=3)
    user = _archived(d, failed - 7200, failed + 3600, kind="user-1000", seq=4)
    hours_before = _archived(d, failed - 86400, failed - 3 * 3600, seq=5)
    response("tail", 0, "worker: cannot open /srv/data: Permission denied\n")

    calls = run(_units() + f'''
LOG_DIR=$PWD/ulog
install -d -m 0700 "$LOG_DIR"
failed_log worker.service one {failed} 555
failed_log worker.service two {failed} 555
failed_log worker.service three {failed + 60} 777
''')

    assert len(calls) == 2 and all("-u worker.service -n 40" in c for c in calls)
    assert _files(calls[0]) == sorted(["system.journal", "user-1000.journal", around, user])
    assert before not in calls[0] and after not in calls[0] and hours_before not in calls[0]
    for name in ("one", "two", "three"):
        assert (tmp_path / name).read_text(encoding="utf-8") == "worker: cannot open /srv/data: Permission denied\n"
    assert (tmp_path / "ulog" / "worker.service").read_text(encoding="utf-8").splitlines()[0] == "777"


def test_helper_units_run_at_low_io_priority_with_a_soft_memory_limit():
    for name in ("units", "cron"):
        src = (AGENT / f"{name}-setup.sh").read_text(encoding="utf-8")
        unit = src.split(f"cat > /etc/systemd/system/kervax-{name}.service <<", 1)[1].split("\nEOF\n", 1)[0]
        assert "IOSchedulingClass=best-effort" in unit and "IOSchedulingPriority=7" in unit
        assert "MemoryHigh=256M" in unit and "MemoryMax" not in unit


def test_jfiles_adds_the_files_around_a_cursor(tmp_path, journal):
    d = _jdir(tmp_path)
    at = NOW - 2 * 86400
    holds = _archived(d, at - 7200, at + 600, seq=1)
    before = _archived(d, at - 86400, at - 7200, seq=2)
    after = _archived(d, at + 3 * 3600, at + 5 * 3600, seq=3)
    recent = _archived(d, NOW - 86400, NOW - 1800, seq=4)
    _, run = journal
    run(_units() + f'''
pick() {{ jfiles "$@"; printf '%s\\n' "${{JF[*]-}}" >> picked; }}
pick {NOW - 60} "" system {at}
pick {NOW - 60} "" system {NOW - 120}
pick {NOW - 60} "" system 0
''')
    lines = (tmp_path / "picked").read_text(encoding="utf-8").splitlines()
    assert _files(lines[0]) == sorted(["system.journal", holds, recent])
    assert before not in lines[0] and after not in lines[0]
    assert _files(lines[1]) == _files(lines[2]) == sorted(["system.journal", recent])


def test_cron_cursor_read_opens_the_file_of_the_cursor(tmp_path, cron):
    cache, response, collect = cron
    d = _jdir(tmp_path)
    at = NOW - 3 * 3600
    holds = _archived(d, at - 600, at + 600, seq=1)
    cursor = f"s={SEQID};i=5;t={at * 1_000_000:x};x=6"
    cache.write_text(cache.read_text(encoding="utf-8").replace("\tbefore\n", f"\t{cursor}\n"),
                     encoding="utf-8", newline="\n")
    response("cursor", 0, CRON_ROW + "-- cursor: after\n")

    calls, report = collect()

    assert f"--after-cursor={cursor}" in calls[0] and _files(calls[0]) == sorted(["system.journal", holds])
    assert report["journal"] is True


def test_a_journal_file_that_does_not_open_is_left_out(tmp_path, journal):
    response, run = journal
    d = _jdir(tmp_path)
    good = _archived(d, NOW - 7200, NOW - 1800, seq=1)
    bad = d / "system@00000000000abcde-0000000000012345.journal~"
    bad.write_text("broken", encoding="utf-8")
    response("tail", 0, "kernel: something\n")

    calls = run(_units() + f'''
jfiles {NOW - 60}
jctl 30 -k -n 5 -o cat > out1 2> err1; echo $? > rc1
''')
    # the files that open are read, the one that does not is left out
    assert _files(calls[0]) == sorted(["system.journal", good])
    assert bad.name in (tmp_path / "opened").read_text(encoding="utf-8")
    assert (tmp_path / "out1").read_text(encoding="utf-8") == "kernel: something\n"
    assert (tmp_path / "rc1").read_text(encoding="utf-8").strip() == "0"
    assert (tmp_path / "err1").read_text(encoding="utf-8") == ""

    # none opens: the directories, as before
    for f in d.iterdir():
        f.write_text("broken", encoding="utf-8")
    (tmp_path / "calls").unlink()
    calls = run(_units() + f"\njfiles {NOW - 60}\njctl 30 -k -n 5 -o cat > out2\n")
    assert calls == ["-k -n 5 -o cat"]

    # an error of the read itself is the caller's
    response("tail", 1, "", "Failed to iterate through journal: Input/output error\n")
    for f in d.iterdir():
        f.write_text("x", encoding="utf-8")
    calls = run(_units() + f"\njfiles {NOW - 60}\njctl 30 -k > out3 2> err3; echo $? > rc3\n")
    assert len(calls) == 1 and (tmp_path / "rc3").read_text(encoding="utf-8").strip() == "1"
    assert "Input/output error" in (tmp_path / "err3").read_text(encoding="utf-8")


def test_fpm_kernel_read_is_repeated_after_a_rotation(tmp_path, journal):
    response, run = journal
    _jdir(tmp_path)
    src = _helper("fpm")
    funcs = "".join(_function(src, f) for f in ("jfiles", "jctl", "jsame", "jcur_ts"))
    section = src.split('\n: > "$TMPD/kern"\n', 1)[1].split("\n# -- together:", 1)[0]
    (tmp_path / "state").write_text(f"KC\tbefore\nKT\t{LAST}\n", encoding="utf-8", newline="\n")
    (tmp_path / "rotate").touch()
    response("cursor", 0, f"{NOW - 5}.000000 node kernel: php-fpm[42]: segfault at 0 ip 0 sp 0\n-- cursor: after\n")

    calls = run(funcs + f'''
NOW={NOW}
TMPD=$PWD
STATE=$PWD/state
: > "$TMPD/kern"
''' + section)

    assert len(calls) == 2 and all("--after-cursor=before" in c for c in calls)
    assert "system@rotated.journal" not in calls[0] and "system@rotated.journal" in calls[1]
    kern = (tmp_path / "kern").read_text(encoding="utf-8").splitlines()
    assert kern[0] == "N\t1" and kern[-1] == "C\tafter"


def test_failed_unit_log_with_a_time_ahead_of_the_clock_reads_every_file(tmp_path, journal):
    response, run = journal
    d = _jdir(tmp_path)
    old = _archived(d, NOW - 10 * 86400, NOW - 9 * 86400, seq=1)
    response("tail", 0, "worker: failed\n")

    calls = run(_units() + f'''
LOG_DIR=$PWD/ulog
install -d -m 0700 "$LOG_DIR"
failed_log worker.service one {NOW + 7200} 555
''')

    assert old in calls[0]
