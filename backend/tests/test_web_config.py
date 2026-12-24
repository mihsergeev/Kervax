"""Конфиг веб-сервера не проходит проверку: сайты упадут при следующем reload."""
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

from app import collector, web_config
from app.models import Server

NOW = datetime(2026, 10, 12, 12, 0, tzinfo=timezone.utc)
T = int(NOW.timestamp())


def _rep(*items, ts=T):
    return {"extras": {"web-config": {"v": 1, "ts": ts, "items": list(items)}}}


def _srv(rep):
    return Server(id=1, name="n1", token_hash="x", enabled=True, backup_not_required=True, last_seen=NOW,
                  offline_after_seconds=120, alert_sustain_seconds=900, last_report=rep,
                  alert_state={}, alert_mutes=[], cpu_alert_percent=0, mem_alert_percent=0,
                  disk_warn_percent=0, disk_alert_percent=0, disk_crit_percent=0, temp_alert_c=0,
                  conntrack_alert_percent=0, disk_temp_alert_c=0, db_conn_alert_percent=0,
                  web_5xx_alert_percent=0, kube_expiry_warn_days=[])


BAD = {"server": "nginx", "where": "host", "ok": False,
       "err": '[emerg] unknown directive "proxy_pas" in /etc/nginx/conf.d/shop.conf:12'}
BAD_C = {"server": "caddy", "where": "front", "ok": False, "err": "Error: adapting config: unrecognized directive: revers"}


def test_problems():
    assert web_config.problems(_rep({"server": "nginx", "where": "host", "ok": True, "err": ""}), NOW) == []
    assert web_config.problems(_rep(BAD, BAD_C), NOW) == [
        (1, 'конфиг nginx на хосте не проходит проверку: [emerg] unknown directive "proxy_pas" in '
            '/etc/nginx/conf.d/shop.conf:12. Следующий reload или перезапуск уронит сайты', "nginx:host"),
        (1, "конфиг Caddy в контейнере front не проходит проверку: Error: adapting config: unrecognized "
            "directive: revers. Следующий reload или перезапуск уронит сайты", "caddy:front")]
    assert web_config.problems(_rep(BAD, ts=T - 7200), NOW) == []  # helper давно молчит - не судим
    # nginx в контейнере пишет ошибку строкой лога: время и pid срезаем
    logline = {"server": "nginx", "where": "test-nginx", "ok": False, "err": '2026/10/12 20:00:37 [emerg] 56427#56427: '
               'host not found in upstream "app-fpm" in /etc/nginx/conf.d/site.conf:34'}
    assert web_config.problems(_rep(logline), NOW)[0][1] == (
        'конфиг nginx в контейнере test-nginx не проходит проверку: [emerg] host not found in upstream "app-fpm" '
        'in /etc/nginx/conf.d/site.conf:34. Следующий reload или перезапуск уронит сайты')


def test_alert_and_home():
    s = _srv(_rep(BAD, BAD_C))
    lvl, ctx = collector._server_conditions(s, NOW)["web_config"]
    assert lvl == 1 and ctx["sig"] == ["nginx:host", "caddy:front"]
    rows = [(p["level"], p.get("section")) for p in collector.server_problems(s, NOW) if p["kind"] == "web_config"]
    assert rows == [(1, "services"), (1, "services")]
    assert web_config.view(s.last_report, NOW)[0] == {"server": "nginx", "where": "host", "ok": False, "err": BAD["err"]}
    assert collector._server_conditions(_srv(_rep()), NOW)["web_config"][0] == 0
    assert collector._recovery_detail("web_config", {}, {}) == "конфиги веб-серверов снова проходят проверку"


def test_helper_checks_configs():
    src = (Path(__file__).resolve().parents[2] / "agent" / "webserver-setup.sh").read_text(encoding="utf-8")
    assert "KERVAX_SETUP_VERSION=0.41" in src and "check_configs()" in src and "report.d/web-config.json" in src
    assert "nginx -t" in src and "caddy validate" in src and "\r" not in src


def test_helper_tests_like_running_server():
    """0.29: проверка повторяет работающий сервер. Entrypoint образа вычислял {$VAR} (хеш пароля
    для basic_auth) и делал exec caddy run, а docker exec получал только Config.Env - рабочий
    Caddyfile "не проходил проверку". Окружение берется из /proc/<pid>/environ и уходит в docker
    exec только именами (-e NAME), значения не попадают в argv; путь конфига - из cmdline процесса"""
    src = (Path(__file__).resolve().parents[2] / "agent" / "webserver-setup.sh").read_text(encoding="utf-8")
    body = src[src.index("cfg_run() {"):src.index("\ncheck_configs\n")]
    assert '/proc/$CFG_PID/environ' in body and '/proc/$CFG_PID/cmdline' in body
    assert "--env-file /dev/fd/9" in body and 'export "${CFG_ENVS[@]}"' not in body
    assert '"${CFG_ENVS[@]}" "$c"' not in body and "docker exec -e \"$kv\"" not in body
    # ни одного жесткого пути конфига: только то, с чем сервер запущен
    assert "/etc/caddy/Caddyfile" not in body and "/etc/haproxy/haproxy.cfg" not in body
    # caddy docker-proxy и прочие без run - не проверяем; служебные переменные haproxy и systemd не берем
    assert '[ "${CFG_ARGV[1]:-}" = run ] || return 1' in body
    assert "NOTIFY_SOCKET" in body and "HAPROXY_.*" in body


@pytest.mark.skipif(not sys.platform.startswith("linux") or os.geteuid() != 0 or not shutil.which("setpriv"),
                    reason="нужны Linux, root и setpriv")
def test_a_users_process_is_tested_as_that_user():
    """0.41: имя процесса и командную строку задает тот, кто его запустил. Проверка запускала программу
    из этой строки от root; теперь - от пользователя процесса, с его окружением и без повышения прав"""
    src = (Path(__file__).resolve().parents[2] / "agent" / "webserver-setup.sh").read_text(encoding="utf-8")
    body = src[src.index("cfg_run() {"):src.index("\ncheck_configs() {")]
    na = re.search(r"^CFG_NA=.*$", src, re.M).group(0)
    cesc = re.search(r"^cesc\(\) \{.*\}$", src, re.M).group(0)
    # каталог pytest закрыт для других пользователей
    with tempfile.TemporaryDirectory(dir="/tmp") as d:
        os.chmod(d, 0o755)
        out = Path(d, "out")
        out.mkdir()
        os.chown(out, 65534, 65534)
        # bash, а не sleep: в Ubuntu 26.04 coreutils - одна программа, под чужим именем она не работает
        shutil.copy(shutil.which("bash"), f"{d}/caddy")
        prog = Path(d, "prog")
        prog.write_text(f'#!/bin/sh\n{{ id -u; id -G; pwd; echo "$*"; echo "$SITE|$HOME|$LD_X"; }} > {d}/out/ran\nexit 0\n')
        prog.chmod(0o755)
        p = subprocess.Popen(["setpriv", "--reuid", "65534", "--regid", "65534", "--clear-groups", "bash", "-c",
                              f"cd {out} && exec -a {prog} {d}/caddy -c 'read -r x'"], stdin=subprocess.PIPE,
                             env={**os.environ, "SITE": "a b", "HOME": "/nonexistent", "LD_X": "x"})
        try:
            time.sleep(1)
            try:
                os.readlink(f"/proc/{p.pid}/ns/pid")
            except PermissionError:
                pytest.skip("контейнер без права смотреть чужие процессы")
            code = "\n".join(["set -u", 'CFG=""', "dx_ok() { :; }", na, cesc, body,
                              # командная строка подставного процесса не похожа на caddy run: подставляем ее, остальное настоящее
                              'eval "$(declare -f cfg_find | sed "1s/cfg_find/real_find/")"',
                              'cfg_find() { real_find "$@" || return 1; echo "uid=$CFG_UID pid=$CFG_PID"; '
                              f'CFG_ARGV=({prog} run --config "x y"); }}', 'cfg_test caddy ""', 'echo "$CFG"'])
            r = subprocess.run(["bash", "-s"], input=code, capture_output=True, text=True, timeout=60)
            # setpriv из busybox не знает --reuid: его жалоба - не "конфиг сломан", вердикта нет
            old = Path(d, "old")
            old.mkdir()
            (old / "setpriv").write_text('#!/bin/sh\necho "setpriv: unrecognized option: reuid" >&2\nexit 1\n')
            (old / "setpriv").chmod(0o755)
            r2 = subprocess.run(["bash", "-s"], input=code, capture_output=True, text=True, timeout=60,
                                env={**os.environ, "PATH": f"{old}:{os.environ['PATH']}"})
        finally:
            p.kill()
            p.wait()
            p.stdin.close()
        assert f"uid=65534 pid={p.pid}" in r.stdout and '"ok":true' in r.stdout, r.stdout + r.stderr
        assert f"uid=65534 pid={p.pid}" in r2.stdout and '"ok"' not in r2.stdout, r2.stdout + r2.stderr
        assert (out / "ran").read_text().splitlines() == [
            "65534", "65534", str(out), "validate --config x y", "a b|/nonexistent|"]


def test_case_inside_substitution_opens_its_patterns():
    """bash 4.2 (CentOS 7) принимает ")" шаблона case за конец $( ), если case там не первое слово: helper не
    разбирается целиком"""
    bad = re.compile(r"\$\((?!\s*case\b)[^#]*\bcase\b.*?\bin\s+[^(\s][^()]*\)")
    done = re.compile(r"\$\((?![^()]*\bcase\b)[^()]*\)")  # закрытая подстановка без case внутри: дальше уже не она
    assert bad.search(done.sub("", 'out=$({ case "$1" in a|b) "$@" ;; esac; })'))
    assert bad.search(done.sub("", 'out=$(x=$(id); case "$x" in a|b) y ;; esac)'))
    assert not bad.search(done.sub("", 'err=$(cmd 2>&1) || { case "$err" in *no*) false ;; esac; }'))
    for f in (Path(__file__).resolve().parents[2] / "agent").glob("*.sh"):
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
            assert line.lstrip().startswith("#") or not bad.search(done.sub("", line)), f"{f.name}:{n}: {line.strip()[:120]}"


def test_installers_swap_helpers_in_with_mv():
    """Helper, который запускает таймер, пишется рядом и подменяется mv: перезапись на месте
    (cat >) роняла запуск, шедший в этот момент, - bash дочитывал новый текст с середины строки"""
    import re
    agent = Path(__file__).resolve().parents[2] / "agent"
    for f in sorted(agent.glob("*-setup.sh")):
        src = f.read_text(encoding="utf-8")
        assert not re.search(r'cat > "\$(HELPER|RATE|FIXER|RUN_DUMPS)" <<', src), f.name
    for name in ("dbstat-setup.sh", "webserver-setup.sh", "kubeexpiry-setup.sh"):
        src = (agent / name).read_text(encoding="utf-8")
        assert '"$HELPER" || true' not in src and "systemctl start --no-block" in src, name
    assert '"$RATE" || true' not in (agent / "webserver-setup.sh").read_text(encoding="utf-8")
