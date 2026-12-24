"""Root-helper'ы, второй круг аудита (12.2026): утечки, ошибки разбора и границы доверия.

Куски скриптов гоняются в bash по-настоящему, все пути подменены на каталог теста, данные
синтетические. Ничего не запускается от root и не трогает систему."""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not BASH or "system32" in BASH.lower(), reason="нужны Linux, bash и GNU coreutils")


def _src(name):
    return (AGENT / name).read_text(encoding="utf-8")


def _heredoc(src, tag):
    m = re.search(r"<<'%s'\n(.*?)\n%s\n" % (tag, tag), src, re.S)
    return m.group(1) if m else ""


def _bash(code, env=None, timeout=60, **kw):
    return subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL, **kw)


# ---- webserver: web-sites и web-rate ----

@pytest.mark.skipif(not shutil.which("gawk"), reason="нужен gawk")
def test_webserver_log_map_awk_has_no_unknown_regexp_escape(tmp_path):
    # 0.37: /\$http_x_forwarded_for\"?$/ - gawk на каждом прогоне web-sites писал в журнал
    # "regexp escape sequence `\"' is not a known regexp operator"
    helper = _heredoc(_src("webserver-setup.sh"), "HELPER_EOF")
    a, b = helper.index("extract_logs() {"), helper.index("# Один лог - одна строка")
    shim = tmp_path / "bin"
    shim.mkdir()
    (shim / "awk").symlink_to(shutil.which("gawk"))
    conf = ("http {\n  log_format prox '$remote_addr [$time_local] \"$request\" $status \"$http_x_forwarded_for\"';\n"
            "  server {\n    server_name c.example;\n    access_log /var/log/nginx/c.log prox;\n  }\n}\n")
    r = _bash(helper[a:b] + f"\ncat <<'C_EOF' | extract_logs /e.log\n{conf}C_EOF\n",
              {"PATH": f"{shim}:{os.environ['PATH']}"})
    assert "escape sequence" not in r.stderr and r.stderr == "", r.stderr
    assert r.stdout.split("\n")[0].split("\t")[-1] == "1", r.stdout       # XFF последним полем узнан


def _sites_head(tmp):
    """Начало helper-а web-sites до первой функции, пути - в каталог теста."""
    helper = _heredoc(_src("webserver-setup.sh"), "HELPER_EOF")
    head = helper[:helper.index("# server_name from nginx -T")]
    return head.replace("/var/lib/kervax", str(tmp))


def test_webserver_sites_leaves_no_tmp_files_when_stopped(tmp_path):
    # 0.37 копил пустые web-logs.tsv.tmp.PID: web-rate запускал пересборку карты фоновым потомком
    # своего oneshot-юнита, systemd по завершении юнита гасил его на полпути, и tmp оставались
    (tmp_path / "report.d").mkdir()
    old = [tmp_path / "web-logs.tsv.tmp.111", tmp_path / "web-sites.json.tmp.222",
           tmp_path / "report.d" / "web-certs.json.tmp.333"]
    keep = [tmp_path / "web-logs.tsv.tmp.444", tmp_path / "web-logs.tsv", tmp_path / "other.tmp.555"]
    for f in old + keep:
        f.write_text("")
    hour_ago = time.time() - 7200
    for f in old + [tmp_path / "other.tmp.555"]:
        os.utime(f, (hour_ago, hour_ago))
    code = _sites_head(tmp_path) + ': > "$LOGTMP"; : > "$TMP"; echo ready; sleep 30 & wait\n'
    p = subprocess.Popen([BASH, "-c", code], stdout=subprocess.PIPE, text=True)
    assert p.stdout.readline().strip() == "ready"
    mine = sorted(x.name for x in tmp_path.glob("*.tmp.*") if x.name.endswith(f".{p.pid}"))
    assert len(mine) == 2, mine
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=20) == 143
    left = sorted(str(x.relative_to(tmp_path)) for x in tmp_path.rglob("*") if x.is_file())
    assert left == ["other.tmp.555", "web-logs.tsv", "web-logs.tsv.tmp.444"], left


def test_webserver_rate_rebuilds_the_map_in_a_unit_of_its_own():
    rate = _heredoc(_src("webserver-setup.sh"), "RATE_EOF")
    assert "kervax-web-sites >/dev/null 2>&1 &" not in rate
    assert "systemctl start --no-block kervax-web-sites.service" in rate
    assert re.search(r"^trap 'rm -f \"\$TMP\" \"\$NEW\".*' EXIT$", rate, re.M), "у web-rate нет уборки tmp"


# ---- dbstat: omnibus GitLab в контейнере ----

def _defs(text, *names):
    out = []
    for name in names:
        m = re.search(r"^%s\(\) \{.*?^\}$" % re.escape(name), text, re.S | re.M)
        if m:
            out.append(m.group(0))
    return "\n".join(out)


def _var(text, name):
    """NAME='...' многострочной переменной helper-а (до первой строки, которая кончается кавычкой)."""
    return re.search(r"^%s='.*?'$" % name, text, re.S | re.M).group(0)


PID = "4242"
UNIX = ("Num       RefCount Protocol Flags    Type St Inode Path\n"
        "0000000000000000: 00000002 00000000 00010000 0001 01 5551 /var/opt/gitlab/postgresql/.s.PGSQL.5432\n"
        "0000000000000000: 00000002 00000000 00010000 0001 01 5552 /var/opt/gitlab/redis/redis.socket\n"
        "0000000000000000: 00000003 00000000 00000000 0001 03 5553 /var/opt/gitlab/postgresql/.s.PGSQL.5432\n"
        "0000000000000000: 00000002 00000000 00010000 0001 01 5554 /run/other/.s.PGSQL.5433\n"
        "0000000000000000: 00000002 00000000 00010000 0001 01 5555 /tmp/x'y/.s.PGSQL.5432\n")


def _dbstat_target(tmp, inodes):
    fake = tmp / "proc"
    (fake / PID / "fd").mkdir(parents=True)
    (fake / PID / "net").mkdir()
    (fake / PID / "net/unix").write_text(UNIX)
    for i, ino in enumerate(inodes):
        (fake / PID / "fd" / str(i + 3)).symlink_to(f"socket:[{ino}]")
    body = _heredoc(_src("dbstat-setup.sh"), "HELPER_EOF")
    code = "\n".join([_defs(body, "sq", "unix_of", "pod_target"), _var(body, "PG_POD"), _var(body, "RD_POD")])
    return code.replace("/proc/", f"{fake}/") + "\n"


@pytest.mark.parametrize("inodes,pg,rd", [
    ([5552], "", "export KERVAX_RDSOCK='/var/opt/gitlab/redis/redis.socket'"),
    ([5551, 5553], "export PGHOST='/var/opt/gitlab/postgresql' PGPORT=5432", "export KERVAX_RDSOCK='/var/opt/gitlab/postgresql/.s.PGSQL.5432'"),
    ([5553], "", ""),                 # подключенный сокет клиента, не слушающий
    ([5555], "", ""),                 # путь с кавычкой - не берем
    ([], "", "")])
def test_dbstat_finds_the_socket_the_server_in_a_pod_listens_on(tmp_path, inodes, pg, rd):
    # 0.25: psql шел в /tmp/.s.PGSQL.5432, redis-cli в 127.0.0.1:6379, а omnibus GitLab держит сокеты в
    # /var/opt/gitlab - why=conn на каждом прогоне
    code = _dbstat_target(tmp_path, inodes)
    r = _bash(code + f'pod_target {PID} "$PG_POD"; echo "|"; pod_target {PID} "$RD_POD"\n')
    got = [x.strip() for x in r.stdout.split("|")]
    assert got == [pg, rd], r.stdout + r.stderr


def test_dbstat_pod_clients_use_the_socket_and_the_omnibus_role(tmp_path):
    body = _heredoc(_src("dbstat-setup.sh"), "HELPER_EOF")
    stub = tmp_path / "bin"
    stub.mkdir()
    for name, text in {"psql": 'echo "psql $* host=$PGHOST:$PGPORT"\n', "redis-cli": 'echo "redis-cli $*"\n',
                       "id": 'echo gitlab-psql\n'}.items():
        (stub / name).write_text("#!/bin/sh\n" + text)
        (stub / name).chmod(0o755)
    omni = tmp_path / "opt-gitlab-embedded"
    omni.mkdir()
    pg = re.search(r"^PG_POD='(.*?)'$", body, re.S | re.M).group(1).replace("/opt/gitlab/embedded", str(omni))
    rd = re.search(r"^RD_POD='(.*?)'$", body, re.S | re.M).group(1)
    env = {"PATH": f"{stub}:/usr/bin:/bin", "PGHOST": "/var/opt/gitlab/postgresql", "PGPORT": "5432",
           "KERVAX_RDSOCK": "/var/opt/gitlab/redis/redis.socket"}
    r = subprocess.run(["sh", "-c", pg, "sh", "select 1", ""], env=env, capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "psql -X -d postgres -U gitlab-psql -Atqc select 1 host=/var/opt/gitlab/postgresql:5432", r
    r = subprocess.run(["sh", "-c", rd, "sh", "info", "server"], env=env, capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "redis-cli -s /var/opt/gitlab/redis/redis.socket info server", r
    # не omnibus: роль по имени пользователя ОС не пробуем (лишний FATAL в журнале базы)
    omni.rmdir()
    r = subprocess.run(["sh", "-c", pg, "sh", "select 1", ""], env=env, capture_output=True, text=True, timeout=30)
    assert "-U postgres" in r.stdout and "gitlab-psql" not in r.stdout, r
    del env["KERVAX_RDSOCK"]
    r = subprocess.run(["sh", "-c", rd, "sh", "info", "server"], env=env, capture_output=True, text=True, timeout=30)
    assert r.stdout.strip() == "redis-cli info server", r


# ---- backup: дамп контейнера у лимита памяти ----

M = 1 << 20
CG = "kvx.slice/docker-c.scope"


def _cgroup(tmp, used, limit=256, frozen="0"):
    """Синтетические /proc/PID/cgroup и /sys/fs/cgroup контейнера (v2), docker inspect -> PID."""
    fake = tmp / "proc"
    (fake / PID).mkdir(parents=True, exist_ok=True)
    (fake / PID / "cgroup").write_text(f"0::/{CG}\n")
    sysfs = tmp / "sys/fs/cgroup"
    (sysfs / CG).mkdir(parents=True, exist_ok=True)
    (sysfs / "cgroup.controllers").write_text("cpu memory pids\n")
    for name, v in {"cgroup.procs": "", "memory.max": str(limit * M), "memory.current": str(used * M),
                    "cgroup.freeze": frozen}.items():
        (sysfs / CG / name).write_text(v)
    stub = tmp / "stub"
    stub.mkdir(exist_ok=True)
    (stub / "docker").write_text('#!/bin/sh\ncase "$*" in inspect*) echo ' + PID + ' ;; esac\n')
    (stub / "docker").chmod(0o755)
    return {"PATH": f"{stub}:{os.environ['PATH']}"}


def _fake_paths(code, tmp):
    return code.replace("/proc/", f"{tmp / 'proc'}/").replace("/sys/fs/cgroup", f"{tmp}/sys/fs/cgroup")


def _backup_fns(tmp):
    src = _src("backup-setup.sh")
    mark = re.search(r"^DUMP_MEM_MARK=.*$", src, re.M).group(0)
    eng = "\n".join(re.findall(r"^DUMP_(?:MEM_ENGINES|GEN_ANY)=.*$", src, re.M))
    return (f"DUMPS_D={tmp / 'dumps.d'}\n{mark}\n{eng}\n"
            + _defs(src, "cg_of", "dx_why", "dump_mem_guard", "dumps_mem_maybe") + "\n")


@pytest.mark.parametrize("case", ["plenty", "tight", "frozen"])
def test_backup_dump_of_a_container_at_its_memory_limit_fails_with_the_reason(tmp_path, case):
    # 0.58: pg_dumpall/mysqldump/redis-cli --rdb шли docker exec в контейнер у самого лимита памяти,
    # и OOM мог убить базу; теперь дамп не запускается, и это ошибка с причиной, а не тихий успех
    env = _cgroup(tmp_path, used={"tight": 250}.get(case, 100), frozen="1" if case == "frozen" else "0")
    (tmp_path / "dumps.d").mkdir()
    err = tmp_path / "dumps.d" / "pg@db1.error"
    err.write_text("1700000000\tmemory\n")          # прошлый пропуск: снимается, когда место есть
    r = _bash(_backup_fns(tmp_path) + "dump_mem_guard pg@db1\n")
    assert r.returncode == 0 and r.stdout.startswith("# kervax-dump-mem-guard: 1\n"), r.stderr
    script = "set -uo pipefail\nCONT=db1\ntrap 'echo TRAP' EXIT\n" + _fake_paths(r.stdout, tmp_path) + "echo DUMPED\n"
    r = _bash(script, env)
    if case == "plenty":
        assert r.returncode == 0 and "DUMPED" in r.stdout and not err.exists(), (r.stdout, r.stderr)
    else:
        assert r.returncode == 1 and "DUMPED" not in r.stdout and "TRAP" not in r.stdout, (r.stdout, r.stderr)
        ts, why = err.read_text().strip().split("\t")
        assert ts.isdigit() and why == {"tight": "memory", "frozen": "frozen"}[case]
        assert "pg@db1 NOT taken" in r.stderr, r.stderr


def test_backup_dump_error_of_another_kind_is_not_cleared_by_the_guard(tmp_path):
    env = _cgroup(tmp_path, used=100)
    (tmp_path / "dumps.d").mkdir()
    err = tmp_path / "dumps.d" / "mongo@db1.error"
    err.write_text("1700000000\n")                   # mongo/qdrant: дамп упал сам
    r = _bash(_backup_fns(tmp_path) + "dump_mem_guard mongo@db1\n")
    r = _bash("CONT=db1\n" + _fake_paths(r.stdout, tmp_path) + "echo DUMPED\n", env)
    assert "DUMPED" in r.stdout and err.read_text() == "1700000000\n", r.stderr


def test_backup_refresh_adds_the_guard_to_an_older_container_dump_script(tmp_path):
    d = tmp_path / "dumps.d"
    d.mkdir()
    old = ("#!/usr/bin/env bash\n# generated by kervax - dump of redis before the file backup\nset -uo pipefail\n"
           "OUT=/backup/redis/db1\nCONT=db1\nKT=''\nTS=$(date +%Y%m%d-%H%M%S)\necho dump\n")
    for name in ("redis@db1.sh", "neo4j@g1.sh", "pg.sh"):
        (d / name).write_text(old)
        (d / name).chmod(0o700)
    me = str(os.getuid())
    code = _backup_fns(tmp_path).replace('[ "${st%% *}" = 0 ]', f'[ "${{st%% *}}" = {me} ]')
    code = code.replace("chown root:root", "true")
    r = _bash(code + "dumps_mem_maybe; dumps_mem_maybe\n")
    assert r.returncode == 0, r.stderr
    new = (d / "redis@db1.sh").read_text()
    assert new.count("# kervax-dump-mem-guard: 1") == 1, new          # второй refresh не добавляет еще раз
    assert new.index("kervax-dump-mem-guard") < new.index("\nTS=") and "MEMERR=" in new
    assert (d / "neo4j@g1.sh").read_text() == old and (d / "pg.sh").read_text() == old
    assert oct((d / "redis@db1.sh").stat().st_mode & 0o777) == "0o700"
    assert not list(d.glob(".*")), list(d.glob(".*"))


@pytest.mark.parametrize("text,ts,why", [("1700000000\tmemory\n", "1700000000", "memory"),
                                         ("1700000000\n", "1700000000", ""), ("x\tfrozen", "0", "frozen"),
                                         ("1700000000\tother", "1700000000", ""), ("", "0", "")])
def test_backup_get_config_reads_the_reason_of_a_dump_error(tmp_path, text, ts, why):
    src = _src("backup-setup.sh")
    m = re.search(r'^    error_ts="\$\(head -c 64 .*?\n(?:    .*\n){3}', src, re.M)
    (tmp_path / "s.error").write_text(text)
    r = _bash(f"DUMPS_D={tmp_path}; slot=s\n" + m.group(0) + 'echo "$error_ts|$error_why"\n')
    assert r.stdout.strip() == f"{ts}|{why}", r.stdout + r.stderr


def test_gitlab_and_rest_server_skip_docker_exec_into_a_container_at_its_limit():
    gl = _src("gitlab-setup.sh")
    body = gl[gl.index("HELPER_EOF"):]
    first = body.index('docker exec "$cid"')
    assert body.index('dx=$(dx_why "$cid")') < first and "run=0" in body[body.index('dx=$(dx_why "$cid")'):first]
    assert '"${dx:+,\\"dx\\":\\"$dx\\"}"' in body
    bs = _src("backupserver-setup.sh")
    assert len(re.findall(r"docker exec .*rest-server --version", bs)) == 1, "rest-server --version only through rest_ver"
    rv = _defs(bs, "rest_ver")
    assert rv.index('dx_why "$1"') < rv.index("docker exec")


def test_gitlab_row_names_why_the_container_was_not_asked(tmp_path):
    env = _cgroup(tmp_path, used=250)
    gl = _heredoc(_src("gitlab-setup.sh"), "HELPER_EOF")
    code = _fake_paths(_defs(gl, "cg_of", "dx_why"), tmp_path)
    r = _bash(code + '\ncid=c1; run=1; name=gl\n'
              'if [ $run = 1 ] && dx=$(dx_why "$cid"); then run=0; else dx=""; fi; echo "$run $dx"\n', env)
    assert r.stdout.strip() == "0 memory", r.stdout + r.stderr


# ---- webfiles: git на чужом репозитории, имя контейнера, имена файлов ----

GIT = shutil.which("git")


def _webfiles():
    return _heredoc(_src("webfiles-setup.sh"), "HELPER_EOF")


def _git_env(tmp):
    return {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid", "HOME": str(tmp), "GIT_CONFIG_NOSYSTEM": "1"}


def _site_repo(tmp):
    top = tmp / "site"
    top.mkdir()
    (top / "index.php").write_text("<?php\n")
    for cmd in (["init", "-q"], ["add", "index.php"], ["commit", "-q", "-m", "init"]):
        subprocess.run([GIT, *cmd], cwd=top, env={**os.environ, **_git_env(tmp)}, check=True, capture_output=True)
    (tmp / "list").write_text("index.php\n")
    return top


def _git_check_run(tmp, top, ctr, old_git=False, more_path=None):
    """git_check helper-а на репозитории в каталоге теста. setpriv и git - обертки, которые пишут в журнал,
    с чем их позвали (от root тест не идет, сменить uid по-настоящему нельзя). old_git: git до 2.44,
    который GIT_NO_LAZY_FETCH не знает (обертка его снимает)."""
    body = _webfiles()
    gs = re.search(r"^GIT_SAFE=\(.*?\)$", body, re.S | re.M)
    bin_ = tmp / "bin"
    bin_.mkdir()
    log = tmp / "log"
    (bin_ / "setpriv").write_text(f'#!/bin/sh\necho "SETPRIV $*" >> {log}\n'
                                  'while [ $# -gt 0 ]; do case "$1" in --*) shift ;; *) break ;; esac; done\nexec "$@"\n')
    (bin_ / "git").write_text(f'#!/bin/sh\n{{ echo "ARGS $*"; echo "LAZY ${{GIT_NO_LAZY_FETCH:-}}"; '
                              f'echo "ALLOW ${{GIT_ALLOW_PROTOCOL-unset}}"; }} >> {log}\n'
                              + ("unset GIT_NO_LAZY_FETCH\n" if old_git else "") + f'exec {GIT} "$@"\n')
    for f in ("setpriv", "git"):
        (bin_ / f).chmod(0o755)
    (tmp / "work").mkdir()
    code = "\n".join([f"TAB=$'\\t'; work={tmp / 'work'}; declare -A GST=()",
                      gs.group(0) if gs else "", "PINS=''", _defs(body, "unpin", "git_check"),
                      f'git_check {top}/.git "" {top} {top} {tmp / "list"} {ctr}',
                      'for k in "${!GST[@]}"; do echo "GST $k=${GST[$k]}"; done'])
    path = f"{bin_}:{more_path}:{os.environ['PATH']}" if more_path else f"{bin_}:{os.environ['PATH']}"
    r = _bash(code, {"PATH": path})
    return r, (log.read_text() if log.exists() else "")


@pytest.mark.skipif(not GIT, reason="нужен git")
def test_webfiles_git_on_a_checkout_of_a_container_runs_as_nobody(tmp_path):
    # 0.10: репозиторий за bind mount контейнера пишет root контейнера, а git читал его config от root узла
    top = _site_repo(tmp_path)
    r, log = _git_check_run(tmp_path, top, "c")
    assert "SETPRIV --reuid=65534 --regid=65534 --clear-groups" in log, log + r.stderr
    assert f"--reuid={os.getuid()} " not in log, log
    assert "GST index.php=same" in r.stdout, r.stdout + r.stderr + log
    args = [x for x in log.splitlines() if x.startswith("ARGS ")]
    assert args and all("protocol.ext.allow=never" in a and "protocol.file.allow=never" in a
                        and "core.hooksPath=/dev/null" in a for a in args), log
    assert all(x == "LAZY 1" for x in log.splitlines() if x.startswith("LAZY")), log


@pytest.mark.skipif(not GIT, reason="нужен git")
def test_webfiles_git_does_not_fetch_a_missing_object_by_a_transport_the_repository_turned_on(tmp_path):
    # 0.10: protocol.allow=never в командной строке, а config репозитория включал protocol.ext.allow=always,
    # и promisor-remote ext::<команда> на недостающем объекте запускал команду (на узле - от root)
    top = _site_repo(tmp_path)
    marker = tmp_path / "ran"
    env = {**os.environ, **_git_env(tmp_path)}
    for k, v in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                 ("remote.origin.promisor", "true"), ("remote.origin.url", f"ext::sh -c touch% {marker}"),
                 ("protocol.ext.allow", "always")):
        subprocess.run([GIT, "config", k, v], cwd=top, env=env, check=True)
    tree = subprocess.run([GIT, "rev-parse", "HEAD^{tree}"], cwd=top, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()
    (top / ".git/objects" / tree[:2] / tree[2:]).unlink()
    r, log = _git_check_run(tmp_path, top, "")
    assert "ARGS" in log, log + r.stderr                       # git звали - проверка не пропущена целиком
    assert not marker.exists(), log + r.stderr


@pytest.mark.skipif(not GIT, reason="нужен git")
def test_webfiles_old_git_does_not_run_a_transport_the_repository_allows_by_name(tmp_path):
    # 0.11 до правки: git без GIT_NO_LAZY_FETCH (ubuntu 18.04 - 2.17) докачивал недостающий объект через
    # git-remote-<имя> из PATH, если config репозитория разрешал protocol.<имя>.allow=always, - имени нет
    # в списке выключенных. Пустой GIT_ALLOW_PROTOCOL не разрешает ни одного
    top = _site_repo(tmp_path)
    marker = tmp_path / "ran"
    env = {**os.environ, **_git_env(tmp_path)}
    for k, v in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                 ("remote.origin.promisor", "true"), ("remote.origin.url", "kvxtest::anything"),
                 ("protocol.kvxtest.allow", "always")):
        subprocess.run([GIT, "config", k, v], cwd=top, env=env, check=True)
    tree = subprocess.run([GIT, "rev-parse", "HEAD^{tree}"], cwd=top, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()
    (top / ".git/objects" / tree[:2] / tree[2:]).unlink()
    rb = tmp_path / "remote-bin"
    rb.mkdir()
    (rb / "git-remote-kvxtest").write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    (rb / "git-remote-kvxtest").chmod(0o755)
    r, log = _git_check_run(tmp_path, top, "", old_git=True, more_path=rb)
    assert "ARGS" in log, log + r.stderr
    assert not marker.exists(), log + r.stderr
    assert {x for x in log.splitlines() if x.startswith("ALLOW")} == {"ALLOW "}, log


@pytest.mark.skipif(not GIT, reason="нужен git")
def test_webfiles_git_check_gives_no_verdict_for_a_symlink_in_place_of_a_file(tmp_path):
    # 0.11 до правки: файл сайта читался cat от root как есть - симлинк вел к файлу узла (и давал same),
    # fifo держал прогон, размер не ограничен. Теперь только обычный файл после открытия, 32 МБ, 10 с
    top = _site_repo(tmp_path)
    (tmp_path / "elsewhere.php").write_text("<?php\n")
    (top / "index.php").unlink()
    (top / "index.php").symlink_to(tmp_path / "elsewhere.php")
    r, log = _git_check_run(tmp_path, top, "")
    assert "GST index.php" not in r.stdout, r.stdout + r.stderr
    body = _defs(_webfiles(), "git_check")
    assert "[ -f /dev/fd/3 ]" in body and '[ "$s" -le 33554432 ]' in body and "timeout 10 bash -c" in body


def test_webfiles_container_name_comes_from_its_uts_namespace_not_a_file_root_reads(tmp_path):
    # 0.10: /etc/hostname контейнера - симлинк на файл узла, root шел по нему, 120 байт уходили в панель
    proc = tmp_path / "proc" / PID
    (proc / "ns").mkdir(parents=True)
    (proc / "ns/mnt").symlink_to("mnt:[4026532000]")
    pod = "1234abcd_1111_2222_3333_444455556666"
    (proc / "cgroup").write_text(f"0::/kubepods.slice/kubepods-burstable.slice/kubepods-burstable-pod{pod}.slice/"
                                 f"cri-containerd-{'a' * 64}.scope\n")
    (proc / "root/etc").mkdir(parents=True)
    (tmp_path / "host-file").write_text("NODE-ONLY-CONTENT\n")
    (proc / "root/etc/hostname").symlink_to(tmp_path / "host-file")
    (tmp_path / "pods" / f"tech1_backend-7fc48994cb-7kqmt_{pod.replace('_', '-')}").mkdir(parents=True)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "nsenter").write_text('#!/bin/sh\n[ "$1 $2 $3 $4 $5 $6" = "-t 4242 -u -- uname -n" ] && echo backend-7fc48994cb-7kqmt\n')
    (bin_ / "nsenter").chmod(0o755)
    body = _webfiles()
    code = (_defs(body, "pod_ns", "where_of").replace("/proc/", f"{tmp_path}/proc/")
            .replace("/var/log/pods", f"{tmp_path}/pods"))
    r = _bash(f"host_ns='mnt:[4026531840]'; declare -A DNAME=()\n{code}\nwhere_of {PID}\n",
              {"PATH": f"{bin_}:{os.environ['PATH']}"})
    assert r.stdout.strip() == "tech1/backend-7fc48994cb-7kqmt", r.stdout + r.stderr
    assert "NODE-ONLY" not in r.stdout


def test_webfiles_names_with_a_tab_or_a_newline_are_not_listed(tmp_path):
    root = tmp_path / "root"
    (root / "x\ty").mkdir(parents=True)
    for name in ("ok.php", "a\tb.php", "c\nd.php", "x\ty/in.php"):
        (root / name).write_text("<?php\n")
    body = _webfiles()
    r = _bash(f"TAB=$'\\t'; MAXFILES=1000\n{_defs(body, 'listing')}\nlisting {root}\n")
    assert [x.split("\t")[0] for x in r.stdout.splitlines()] == ["ok.php"], r.stdout
    assert re.fullmatch(r"ok\.php\t\d+\t6", r.stdout.strip()), r.stdout
    assert "not listed" in r.stderr, r.stderr


def test_webfiles_jlist_writes_only_numbers_as_numbers(tmp_path):
    # 0.10: "kind TAB path TAB mtime TAB size": имя с TAB сдвигало колонки, слово шло в JSON без кавычек,
    # и агент отбрасывал весь блок
    (tmp_path / "l").write_text("new\tx.php\tabc\t12\nnew\ty.php\t1700000000\t7\t1700000001\nnew\tz\"\\.php\t5\t\n")
    r = _bash(f"MAXLIST=15\n{_defs(_webfiles(), 'jlist')}\njlist new {tmp_path / 'l'}\n")
    assert json.loads("[" + r.stdout + "]") == [["x.php", 0, 12], ["y.php", 1700000000, 7, 1700000001],
                                                ['z"\\.php', 5, 0]], r.stdout + r.stderr


# ---- diskusage: строки du с именем каталога, в котором перевод строки ----

def _du_run(tmp, fresh):
    body = _heredoc(_src("diskusage-setup.sh"), "HELPER_EOF")
    a = body.index('FSJ=""')
    b = body.index("\nEOF_HOT2\n") + len("\nEOF_HOT2\n")
    esc = re.search(r"^esc\(\) .*$", body, re.M).group(0)
    g = 1 << 30
    pre = (f"TAB=$'\\t'; CACHE={tmp}/c; now=1700000000; MAX_INODES=3000000; DU_TIMEOUT=30; HOT_PCT=75\n"
           f"{esc}\nis_hot() {{ :; }}\nfresh() {{ {'true' if fresh else 'false'}; }}\n"
           f"ALL=\"/srv${{TAB}}{20 * g}${{TAB}}{16 * g}${{TAB}}{4 * g}${{TAB}}80${{TAB}}10${{TAB}}10${{TAB}}100\"\n")
    r = _bash(pre + body[a:b] + 'echo "[$FSJ]"\n', {"PATH": f"{tmp}/bin:{os.environ['PATH']}"})
    assert r.stdout.startswith("[{"), r.stdout + r.stderr
    return json.loads(r.stdout)[0]["top"]


def test_diskusage_top_takes_only_a_number_as_the_size(tmp_path):
    # 0.7: каталог "x<перевод строки>9,"a":1}<TAB>/y" давал строку du без числа в начале, она уходила
    # в JSON размером как есть, и отчет узла ломался у любого, кто может создать каталог на диске
    g = 1 << 30
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "du").write_text("#!/bin/sh\n"
                             f"printf '%s\\t/srv/a\\n' {3 * g}\n"
                             f"printf '%s\\t/srv/x\\n9,\"a\":1}}\\t/srv/y\\n' {2 * g}\n"
                             f"printf '%s\\t/srv\\n' {9 * g}\n")
    (bin_ / "df").write_text("#!/bin/sh\necho 'Filesystem Inodes IUsed'\necho '/dev/x 100 10 90 10% /srv'\n")
    for f in ("du", "df"):
        (bin_ / f).chmod(0o755)
    (tmp_path / "c").mkdir()
    top = _du_run(tmp_path, False)
    assert [(t["path"], t["bytes"]) for t in top] == [("/srv/a", 3 * g), ("/srv/x", 2 * g)], top
    # кэш прошлого прогона со строкой без числа тоже не ломает JSON
    for f in (tmp_path / "c").iterdir():
        f.write_text("ok\t1700000000\t10\n5\t/srv/b\n9,\"a\":1}\t/srv/y\n")
    assert [t["path"] for t in _du_run(tmp_path, True)] == ["/srv/b"]


# ---- vpn: имена клиентов Xray и файлы контейнера за bind mount ----

def _vpn_py():
    src = _src("vpn-setup.sh")
    body = src.split("<<'PY'\n", 1)[1].split("\nPY\nthen", 1)[0]
    ns: dict = {}
    exec(compile(body.rstrip()[: -len("main()")], "vpn-setup", "exec"), ns)
    return ns


def test_vpn_xray_user_without_a_name_is_not_named_by_its_credential():
    # 0.1: имя "по умолчанию" - первые 8 символов id/пароля, а с email = UUID (Amnezia) весь UUID:
    # это и есть ключ входа VLESS/VMess, пароль trojan/shadowsocks
    h = _vpn_py()
    uuid = "6f1c3a52-9d0e-4b7a-8c21-5e9f0a1b2c3d"
    conf = {"inbounds": [
        {"protocol": "vless", "port": 443, "settings": {"clients": [{"id": uuid, "email": uuid}, {"id": uuid[::-1]}]}},
        {"protocol": "trojan", "port": 8443, "settings": {"clients": [{"password": "trojan-user-a"},
                                                                       {"password": "x", "email": "alice"}]}}]}
    h["cread"] = lambda ct, path, timeout=10: json.dumps(conf) if path == "/etc/xray/config.json" else None
    sv = h["xray_ct"]({"name": "xray", "kind": "xray", "cmd": [], "mounts": [], "pid": 7})[0]
    names = [c["name"] for c in sv["clients"]]
    assert sorted(names) == ["alice", "user 1", "user 2", "user 3"], names
    text = json.dumps(sv)
    for secret in (uuid[:8], uuid[::-1][:8], "trojan-u"):
        assert secret not in text, text


def _vpn_ct(h, view):
    """"Контейнер" - сам процесс теста: его корень - корень теста, путь в контейнере - путь здесь.
    HOST_NS - чужой, иначе ct_open примет процесс за процесс узла"""
    h["HOST_NS"] = "mnt:[not-this-one]"
    return {"name": "amnezia-awg", "pid": os.getpid(),
            "mounts": [{"Destination": str(view), "Source": "/srv/kervax-test/unused"}]}


def test_vpn_file_behind_a_bind_mount_is_read_only_inside_it_and_only_a_regular_file(tmp_path):
    # 0.1: root шел по симлинку, который контейнер положил в свой каталог, к файлу узла, а на fifo висел.
    # 0.3: файл открывается как его видит контейнер, от корня его процесса, по компоненту с O_NOFOLLOW:
    # любой симлинк (и внутри, и наружу) и не обычный файл - docker exec cat
    h = _vpn_py()
    src = tmp_path / "mnt"
    (src / "awg").mkdir(parents=True)
    (src / "awg/ok").write_text("inside")
    (tmp_path / "node-file").write_text("NODE-ONLY")
    (src / "awg/clientsTable").symlink_to(tmp_path / "node-file")
    (src / "awg/inner").symlink_to("ok")
    os.mkfifo(src / "awg/fifo")
    ct = _vpn_ct(h, src)
    calls = []
    h["dexec"] = lambda name, *a, timeout=15: calls.append(a) or "from-exec"
    assert h["cread"](ct, f"{src}/awg/ok") == "inside"
    assert h["cread"](ct, f"{src}/awg/clientsTable") == "from-exec"
    assert h["cread"](ct, f"{src}/awg/inner") == "from-exec"
    got = []
    t = threading.Thread(target=lambda: got.append(h["cread"](ct, f"{src}/awg/fifo")), daemon=True)
    t.start()
    t.join(10)
    if t.is_alive():                                    # разбудить зависший open, чтобы тест не висел
        os.close(os.open(src / "awg/fifo", os.O_WRONLY | os.O_NONBLOCK))
    assert got == ["from-exec"]                         # не висит на fifo
    (tmp_path / "other").write_text("not on a mount")
    assert h["cread"](ct, f"{tmp_path}/other") == "from-exec"
    assert h["cread"](ct, f"{src}/awg/../../node-file") == "from-exec"
    assert [a[1] for a in calls] == [f"{src}/awg/clientsTable", f"{src}/awg/inner", f"{src}/awg/fifo",
                                     f"{tmp_path}/other", f"{src}/awg/../../node-file"]


# ---- cron: crontab контейнера ----

def _cron_file(tmp, args, where):
    body = _heredoc(_src("cron-setup.sh"), "HELPER_EOF")
    (tmp / "t").mkdir(exist_ok=True)
    code = f"set -euo pipefail\nTMPD={tmp}/t; : > $TMPD/rows; W='{where}'\n{_defs(body, 'cron_file')}\ncron_file {args}\ncat $TMPD/rows\n"
    return _bash(code)


def test_cron_file_name_with_a_backslash_sequence_stays_one_field(tmp_path):
    # 0.7: awk -v превращал "\n" в имени файла crontab (имя пользователя) в перевод строки - своя строка
    # отчета, которую подделывает контейнер
    tab = tmp_path / "crontab"
    tab.write_text("*/5 * * * * /usr/local/bin/job\n")
    user = "a\\nM\\t1\\tcron\\thost"
    r = _cron_file(tmp_path, f"4242 '/var/spool/cron/crontabs/{user}' 0 '{user}' {tab}", "container web")
    rows = r.stdout.splitlines()
    assert len(rows) == 1 and rows[0].split("\t") == ["T", "4242", f"/var/spool/cron/crontabs/{user}", user,
                                                      "*/5 * * * *", "", "/usr/local/bin/job"], r.stdout + r.stderr


def test_cron_file_of_a_container_does_not_follow_a_symlink(tmp_path):
    # 0.7: root шел по симлинку из crontab контейнера к файлу узла (абсолютный - от корня узла)
    (tmp_path / "node-crontab").write_text("0 3 * * * root /node/only/secret-job\n")
    link = tmp_path / "root"
    link.symlink_to(tmp_path / "node-crontab")
    r = _cron_file(tmp_path, f"4242 /etc/cron.d/x 1 '' {link}", "container web")
    assert r.stdout == "" and r.returncode == 0, r.stdout + r.stderr
    # симлинк самого узла - его файл, читается как раньше
    r = _cron_file(tmp_path, f"1 /etc/cron.d/x 1 '' {link}", "host")
    assert "/node/only/secret-job" in r.stdout, r.stdout + r.stderr


# ---- lock-файлы, kubeexpiry, sockfix, logerr ----

@pytest.mark.parametrize("name,lock", [("cron-setup.sh", "/run/kervax-cron.lock"),
                                       ("gitlab-setup.sh", "/run/kervax-gitlab.lock"),
                                       ("logerr-setup.sh", "/run/kervax-logerr.lock"),
                                       ("sockfix-setup.sh", "/run/kervax-sockfix.lock"),
                                       ("kubeexpiry-setup.sh", "/run/kervax-kube-expiry.lock")])
def test_lock_file_is_root_only(tmp_path, name, lock):
    # lock 0644: любой пользователь узла открывал его на чтение, держал flock, и прогоны вставали
    body = _heredoc(_src(name), "HELPER_EOF")
    assert "/var/lock/" not in body
    i = body.index(f"exec 9>{lock}")
    head = body[:i]
    assert head.rstrip().endswith("umask 077;") or head.rstrip().endswith("umask 077"), body[i - 120:i + 80]
    rest = body[i:i + 200]
    assert f"chmod 0600 {lock}" in rest and rest.index(f"chmod 0600 {lock}") < rest.index("flock")
    # и по-настоящему: файл после этих строк 0600, даже если был 0644
    line = [x for x in body[body.rindex("\n", 0, i) + 1:].splitlines()[:4] if "flock" not in x and "if " not in x]
    lf = tmp_path / "x.lock"
    lf.write_text("")
    lf.chmod(0o644)
    code = "\n".join(line).replace(lock, str(lf))
    r = _bash("umask 022\n" + code + "\nstat -c %a " + str(lf) + "; umask\n")
    assert r.stdout.split() == ["600", "0022"], r.stdout + r.stderr


def test_kubeexpiry_temp_files_in_a_dir_of_their_own_and_python_36():
    body = _heredoc(_src("kubeexpiry-setup.sh"), "HELPER_EOF")
    # "$ROWS.err" рядом с файлом mktemp в /tmp: имя угадывается, симлинк туда успевали положить
    assert "ROWS=$(mktemp)" not in body and "RDIR=$(mktemp -d /run/kervax-" in body and "ROWS=$RDIR/rows" in body
    assert "trap 'rm -rf \"$RDIR\" \"$TMP\" \"$BLOCK.tmp.$$\" \"$DATES.tmp.$$\"' EXIT" in body
    # subprocess.run(capture_output=) - Python 3.7+, в CentOS 7 python3 - 3.6
    assert "capture_output" not in body


def test_sockfix_diff_masks_a_url_password_and_a_password_flag():
    src = _src("sockfix-setup.sh")
    m = re.search(r"^SECRET = .*?(?=^def run\()", src, re.S | re.M).group(0)
    ns: dict = {"re": re}
    exec(m, ns)
    mask = ns["mask"]
    assert mask("+      - DATABASE_URL=postgres://app:fakepass@db:5432/app") == \
        "+      - DATABASE_URL=postgres://app:***@db:5432/app"
    assert mask("+    command: redis-server --requirepass fakepass --port 6379") == \
        "+    command: redis-server --requirepass *** --port 6379"
    assert mask('+    command: ["app", "--db-password=fakepass"]') == '+    command: ["app", "--db-password=***"]'
    assert mask("     image: caddy:2") == "     image: caddy:2"
    assert mask("+      - ACME_TOKEN=abc") == "+      - ACME_TOKEN=***"
    # ревью: пустой пользователь, @ в пароле, exec-форма, кавычки, -a, --auth=
    cases = {
        "+      - CACHE=redis://:fakepass@cache:6379/0": "+      - CACHE=redis://:***@cache:6379/0",
        "+      - DSN=postgres://app:fa@kepass@db/app": "+      - DSN=postgres://app:***@db/app",
        '+    command: ["redis-server", "--requirepass", "fakepass"]': '+    command: ["redis-server", "--requirepass", "***"]',
        '+    command: ["redis-server","--requirepass","fakepass"]': '+    command: ["redis-server","--requirepass","***"]',
        '+    command: app --password "fake pass" --x 1': "+    command: app --password *** --x 1",
        "+    command: app --password 'fake pass'": "+    command: app --password ***",
        "+    healthcheck: redis-cli -a fakepass ping": "+    healthcheck: redis-cli -a *** ping",
        "+    command: proxy --auth=fakepass": "+    command: proxy --auth=***",
        "+    command: ls -al /data": "+    command: ls -al /data",
        "     - http://cache:6379/x@y": "     - http://cache:6379/x@y",
        # ревью: -a - только у redis-cli, @ - только в userinfo URL со схемой, не дайджест образа
        "+    command: cp -a /src /dst": "+    command: cp -a /src /dst",
        '+    entrypoint: ["cp", "-a", "/src", "/dst"]': '+    entrypoint: ["cp", "-a", "/src", "/dst"]',
        '+    test: ["CMD", "redis-cli", "-a", "fakepass", "ping"]': '+    test: ["CMD", "redis-cli", "-a", "***", "ping"]',
        "+    healthcheck: redis-cli -h cache -a fakepass ping": "+    healthcheck: redis-cli -h cache -a *** ping",
        "+    healthcheck: valkey-cli -a fakepass ping": "+    healthcheck: valkey-cli -a *** ping",
        '+    test: ["CMD", "keydb-cli", "-a", "fakepass", "ping"]': '+    test: ["CMD", "keydb-cli", "-a", "***", "ping"]',
        "+    command: valkey-cli-dump -a x": "+    command: valkey-cli-dump -a x",
        "+    image: docker://nginx:fakepass@sha256:" + "0123abcd" * 8: "+    image: docker://nginx:fakepass@sha256:" + "0123abcd" * 8,
        "+      - SRC=docker://app:fakepass@registry.local/x": "+      - SRC=docker://app:***@registry.local/x",
        "+    command: run x://a:b@c": "+    command: run x://a:***@c",
    }
    for line, want in cases.items():
        assert mask(line) == want, (line, mask(line))


def test_dbstat_stopped_by_sigterm_leaves_no_scratch_directory(tmp_path):
    # без trap на TERM bash умирал от сигнала, EXIT не срабатывал и /tmp/kervax-dbstat.* с файлами
    # err, .rc, .dx и sh оставался после каждой остановки юнита
    body = _heredoc(_src("dbstat-setup.sh"), "HELPER_EOF")
    head = body[body.index("PDIR=$(mktemp -d /tmp/kervax-dbstat.XXXXXX)"):body.index('POD_ADD=""')]
    head = head.replace("/tmp/kervax-dbstat.XXXXXX", f"{tmp_path}/kervax-dbstat.XXXXXX")
    code = "set -u\n" + head + 'echo x > "$DXSH"; echo "$PDIR"\nsleep 20 > /dev/null & wait $!\n'
    p = subprocess.Popen([BASH, "-c", code], stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True)
    pdir = p.stdout.readline().strip()
    assert pdir.startswith(str(tmp_path)) and os.path.isdir(pdir), pdir
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 143
    assert not os.path.exists(pdir), os.listdir(pdir)


def test_logerr_does_not_read_a_log_path_with_an_apostrophe(tmp_path):
    body = _heredoc(_src("logerr-setup.sh"), "HELPER_EOF")
    line = re.search(r"^awk -F'\\t' '\$1 !~ .*$", body, re.M)
    assert line, "the filter of log paths"
    (tmp_path / "src").write_text("/var/log/pods/a_b_c/web/0.log\tpod a/b\tweb\n"
                                  "/var/log/pods/x'$(id)'_b_c/web/0.log\tpod x/b\tweb\n")
    r = _bash(f"TMPD={tmp_path}\n{line.group(0)}\ncat $TMPD/src\n")
    assert r.stdout == "/var/log/pods/a_b_c/web/0.log\tpod a/b\tweb\n", r.stdout + r.stderr


# ---- Python 3.6 (CentOS 7), changes, kube ----

PY37 = [(r"capture_output\s*=", "subprocess.run(capture_output=) - 3.7"), (r"\.isascii\(\)", "str.isascii() - 3.7"),
        (r"\(\s*\w+\s*:=\s", "walrus := - 3.8"), (r"\basyncio\.run\(", "asyncio.run() - 3.7")]


@pytest.mark.parametrize("name", sorted(p.name for p in AGENT.glob("*-setup.sh")
                                        if p.name not in ("backupserver-setup.sh", "relay-setup.sh")))
def test_python_of_node_helpers_runs_on_python_36(name):
    # helper'ы узлов идут и на CentOS 7 (python3 = 3.6): kubeexpiry не читал сертификаты Flux,
    # docker-origin падал на прокси с таймаутом, снапшот Qdrant не компилировался. backupserver и relay
    # ставятся на свои серверы, не на узлы
    src = _src(name)
    bad = [why for rx, why in PY37 if re.search(rx, src)]
    assert not bad, (name, bad)


@pytest.mark.parametrize("name", sorted(p.name for p in AGENT.glob("*.sh") if "\nKERVAX_SETUP_VERSION=" in _src(p.name)))
def test_version_marker_is_the_version_of_the_helper(name):
    # docker-origin-setup 0.2 wrote its marker as a literal 0.1: the panel kept the node outdated
    # and the helpers playbook reinstalled the helper on every run. A marker written as a literal
    # must say the version of the script
    src = _src(name)
    want = re.search(r"^KERVAX_SETUP_VERSION=([0-9][0-9.]*)\b", src, re.M).group(1)
    marker = re.escape(f"/var/lib/kervax/versions/{name[:-3]}.ver")
    for m in re.finditer(marker + r"""['"]?\s*\)?\s*,\s*b?['"]([0-9][0-9.]*)""", src):
        assert m.group(1) == want, (name, m.group(1), want)
    for m in re.finditer(r"""(?:echo|printf\s+'%s\\n')\s+['"]?([0-9][0-9.]*)['"]?\s*>\s*['"]?""" + marker, src):
        assert m.group(1) == want, (name, m.group(1), want)


def test_docker_origin_marker_takes_the_version_from_the_script(tmp_path):
    src = _src("docker-origin-setup.sh")
    assert "/usr/bin/python3 - \"$payload\" \"$KERVAX_SETUP_VERSION\" <<'PYTHON_INSTALL'" in src
    assert "docker-origin-setup.ver'),(sys.argv[2]+'\\n').encode()" in src


def test_changes_reads_a_bounded_authorized_keys_with_a_timeout():
    src = _src("changes-setup.sh")
    assert 'done < <(timeout 10 ssh-keygen -lf "$f" 2>/dev/null)' in src
    i = src.index('done < <(timeout 10 ssh-keygen -lf "$f"')
    loop = src[src.rindex('[ -f "$f" ] || continue', 0, i):i]
    assert '-le 1048576 ] || continue' in loop


def test_kube_setup_goes_on_when_nothing_listens_on_6443(tmp_path):
    src = _src("kube-setup.sh")
    line = re.search(r"^PORT=\$\(ss .*$", src, re.M).group(0)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "ss").write_text("#!/bin/sh\necho 'State Recv-Q Send-Q Local Address:Port'\necho 'LISTEN 0 128 0.0.0.0:22'\n")
    (bin_ / "ss").chmod(0o755)
    r = _bash(f"set -euo pipefail\n{line}\necho \"port=$PORT\"\n", {"PATH": f"{bin_}:{os.environ['PATH']}"})
    assert r.stdout.strip() == "port=6443" and r.returncode == 0, r.stdout + r.stderr


def _in_root(tmp, path):
    body = _heredoc(_src("cron-setup.sh"), "HELPER_EOF")
    code = _defs(body, "in_root").replace("/proc/", f"{tmp}/proc/")
    return _bash(f"set -euo pipefail\n{code}\nin_root {PID} {path}\n").stdout


def test_cron_path_in_a_container_resolves_every_symlink_inside_its_root(tmp_path):
    # 0.8 до правки: проверялся только последний компонент. /var/spool -> абсолютный каталог узла:
    # ядро шло по нему от корня узла, и crontab узла попадали в отчет под именем контейнера
    node = tmp_path / "node-spool"
    (node / "cron/crontabs").mkdir(parents=True)
    (node / "cron/crontabs/root").write_text("0 3 * * * /node/only/job\n")
    root = tmp_path / "proc" / PID / "root"
    (root / "var").mkdir(parents=True)
    (root / "var/spool").symlink_to(node)                        # абсолютный, ведет за корень контейнера
    got = _in_root(tmp_path, "/var/spool/cron/crontabs")
    assert got == f"{root}{node}/cron/crontabs", got             # тот же путь, но внутри корня контейнера
    assert not os.path.exists(got)
    # относительный и абсолютный симлинки внутри корня, "..", петля
    (root / "srv/spool/cron/crontabs").mkdir(parents=True)
    (root / "etc").mkdir()
    (root / "etc/crontabs").symlink_to("/srv/spool/cron/crontabs")
    (root / "var/spool").unlink()
    (root / "var/spool").symlink_to("../srv/spool")
    assert _in_root(tmp_path, "/var/spool/cron/crontabs") == f"{root}/srv/spool/cron/crontabs"
    assert _in_root(tmp_path, "/etc/crontabs") == f"{root}/srv/spool/cron/crontabs"
    assert _in_root(tmp_path, "/../../etc/crontabs") == f"{root}/srv/spool/cron/crontabs"
    (root / "loop").symlink_to("/loop")
    assert _in_root(tmp_path, "/loop/x") == "/nonexistent/kervax-cron"


def test_vpn_file_of_a_container_is_not_read_through_the_mount_source(tmp_path):
    # ревью: Source bind mount - путь узла, рядом с которым контейнер может писать (compose ./:/app и
    # ./data:/data). Подмененный симлинком, он сам (realpath якоря) вел к файлу узла: 0.2 читала NODE-ONLY.
    # Каталог пути, подмененный симлинком между проверкой и open, тоже не проходит: O_NOFOLLOW на каждом
    h = _vpn_py()
    (tmp_path / "node/awg").mkdir(parents=True)
    (tmp_path / "node/awg/ok").write_text("NODE-ONLY")
    view = tmp_path / "view"                                   # то, что видит контейнер
    (view / "awg").mkdir(parents=True)
    (view / "awg/ok").write_text("inside")
    (view / "awg2").symlink_to(tmp_path / "node/awg")         # каталог подменен симлинком наружу
    (tmp_path / "src").symlink_to(tmp_path / "node")           # Source подменен симлинком на узел
    ct = _vpn_ct(h, view)
    ct["mounts"][0]["Source"] = str(tmp_path / "src")
    h["dexec"] = lambda name, *a, timeout=15: "from-exec"
    assert h["cread"](ct, f"{view}/awg/ok") == "inside"
    assert h["cread"](ct, f"{view}/awg2/ok") == "from-exec"
    # pid достался процессу узла (контейнер ушел): ничего не открывается
    h["HOST_NS"] = os.readlink("/proc/self/ns/mnt")
    assert h["cread"](ct, f"{view}/awg/ok") == "from-exec"


def _xui_db(path, email, wal=False):
    import sqlite3
    c = sqlite3.connect(str(path))
    if wal:
        c.execute("pragma journal_mode=wal")
    c.execute("create table inbounds (id, protocol, port, enable, settings)")
    c.execute("create table client_traffics (email, up, down, last_online)")
    c.execute("insert into inbounds values (1, 'vless', 443, 1, ?)", (json.dumps({"clients": [{"email": email}]}),))
    c.commit()
    return c


def test_vpn_sqlite_base_of_a_container_is_read_from_a_private_copy_of_the_opened_file(tmp_path, monkeypatch):
    # ревью: sqlite открывал базу по пути заново - между проверкой пути и connect каталог подменяли.
    # Теперь база (и -wal) копируется из открытых и проверенных fd в приватный каталог
    import tempfile
    h = _vpn_py()
    scratch = tmp_path / "tmp"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    (tmp_path / "node").mkdir()
    _xui_db(tmp_path / "node/x-ui.db", "node-only@example.test").close()
    view = tmp_path / "view"
    view.mkdir()
    live = _xui_db(view / "x-ui.db", "alice@example.test", wal=True)   # открыта: строки еще в -wal
    assert (view / "x-ui.db-wal").stat().st_size > 0
    (tmp_path / "src").symlink_to(tmp_path / "node")
    ct = _vpn_ct(h, view)
    ct["mounts"][0]["Source"] = str(tmp_path / "src")
    d, db = h["ct_db"](ct, f"{view}/x-ui.db")
    try:
        assert d and os.path.dirname(db) == d and d.startswith(str(scratch)) and (os.stat(d).st_mode & 0o777) == 0o700
        sv = h["xui"]("x-ui", db, 7, ro=False)[0]
    finally:
        h["rm_db"](d)
    live.close()
    assert [c["name"] for c in sv["clients"]] == ["alice@example.test"], sv
    assert list(scratch.iterdir()) == []
    # симлинк вместо базы - копии нет, и строк нет
    (view / "y.db").symlink_to(tmp_path / "node/x-ui.db")
    assert h["ct_db"](ct, f"{view}/y.db") == (None, None)
    assert list(scratch.iterdir()) == []
