"""Установщик агента и quickstart не берут непроверенное.

Было: install.sh принимал http:// панели, и бинарь, helper'ы (bash от root) и токен шли открытым
текстом; первый бинарь не сверялся с подписанным манифестом панели и качался прямо в каталог kervax,
где агент мог подложить под временное имя симлинк. quickstart брал скрипты из main, а образы latest:
любой коммит в main сразу исполнялся от root на новых установках в обход выпуска, и версии скриптов
и образов расходились. .env с секретами создавался 0644 и до chmod был читаем всем.
Стало: http только с --insecure-http (команда панели на http сама его несет), по https редиректы
только на https, sha256 бинаря по манифесту в собственном каталоге root, quickstart ставит старший
стабильный тег, не откатывается сам и пишет KERVAX_VERSION, .env сразу 0600."""
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app import config

ROOT = Path(__file__).resolve().parents[2]
AGENT = ROOT / "agent"
INSTALLERS = ("install.sh", "install-ru.sh")
QUICKSTARTS = ("quickstart.sh", "quickstart-ru.sh")
TOKEN = "fake-token-example"
PROTO = "--proto =https --proto-redir =https"

posix = pytest.mark.skipif(os.name == "nt" or shutil.which("sh") is None, reason="нужен POSIX sh")


def _stub(d: Path, name: str, body: str) -> None:
    (d / name).write_bytes(("#!/bin/sh\n" + body).encode())
    (d / name).chmod(0o755)


def _src(name: str) -> str:
    return (AGENT / name).read_text(encoding="utf-8")


def _pcurl(s: str) -> str:
    """Определение pcurl вместе с ограничением протоколов."""
    return s[s.index('PROTO="--proto'):s.index("\n}\n", s.index("pcurl() {")) + 3]


# --- http:// панели ---


def _gate(name: str) -> str:
    s = _src(name)
    start = s.index('URL=""; TOKEN=""')
    loop = s[start:s.index("\ndone\n", start) + 6]
    gate = s[s.index('case "$URL" in\n  [Hh][Tt][Tt][Pp][Ss]://*)'):s.index('case "$PROXY" in')]
    return "set -eu\n" + loop + gate + 'echo "passed $URL"\n'


@posix
@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("args,ok", [
    (["http://panel.example.test", "tok"], False),
    (["http://panel.example.test:8080", "tok", "main"], False),
    (["HTTP://panel.example.test", "tok"], False),   # регистр схемы не обходит проверку
    (["--insecure-http", "http://panel.example.test", "tok"], True),
    (["http://panel.example.test", "tok", "main", "--insecure-http"], True),
    (["--insecure-http", "Http://panel.example.test", "tok"], True),
    (["https://panel.example.test", "tok"], True),
    (["HTTPS://panel.example.test", "tok"], True),
    (["panel.example.test", "tok"], False),          # curl сам подставил бы http://
    (["ftp://panel.example.test", "tok"], False),
])
def test_installer_refuses_plain_http_without_the_flag(name, args, ok):
    r = subprocess.run(["sh", "-c", _gate(name), "sh", *args], capture_output=True, text=True,
                       encoding="utf-8", timeout=30)
    assert ("passed" in r.stdout) is ok, r.stderr
    assert (r.returncode == 0) is ok
    if not ok:
        assert "https://" in r.stderr and "--insecure-http" in r.stderr
    else:
        # схема дальше всегда в нижнем регистре: от нее зависят порт GRE и --proto
        assert "passed https://panel.example.test" in r.stdout or "passed http://panel.example.test" in r.stdout
        if "--insecure-http" in args:
            assert "--insecure-http" in r.stderr  # предупреждение остается и с флагом


def test_http_gate_is_before_the_first_request_to_the_panel():
    for name in INSTALLERS:
        s = _src(name)
        gate = s.index('case "$URL" in\n  [Hh][Tt][Tt][Pp][Ss]://*)')
        # до проверки CA, скачивания агента и GRE-подмены адреса; после --uninstall (ему URL не нужен)
        assert s.index('if [ "$UNINSTALL" = 1 ]; then') < gate < s.index('PROTO="--proto') < s.index("pcurl() {"), name
        assert gate < s.index('curl() { command curl --resolve'), name
        assert "--insecure-http) INSECURE_HTTP=1 ;;" in s and "[--insecure-http]" in s, name


@pytest.fixture
def http_panel(tmp_path, monkeypatch):
    monkeypatch.setenv("KERVAX_DATA_DIR", (tmp_path / "data").as_posix())
    (tmp_path / "data").mkdir()

    def use(url: str):
        monkeypatch.setenv("KERVAX_PANEL_URL", url)
        config.get_settings.cache_clear()
    yield use
    config.get_settings.cache_clear()


def test_panel_command_carries_the_flag_only_for_an_http_panel(http_panel, tmp_path):
    from app.api.servers import _install_cmd
    http_panel("https://panel.example.test")
    cmd = _install_cmd(TOKEN)
    assert "--insecure-http" not in cmd and f" -m 120 {PROTO} " in cmd
    http_panel("http://panel.example.test:8080")
    cmd = _install_cmd(TOKEN)
    assert cmd.endswith("' - --insecure-http http://panel.example.test:8080") and "--proto" not in cmd
    http_panel("HTTP://panel.example.test")
    assert " --insecure-http HTTP://panel.example.test" in _install_cmd(TOKEN)
    # с корнем CA установщик получает "--ca-file <файл>" первым, флаг и адрес идут за ним ("$@")
    http_panel("http://panel.example.test:8080")
    (tmp_path / "data" / "panel-ca.crt").write_text(
        "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n", encoding="ascii")
    cmd = _install_cmd(TOKEN)
    assert cmd.endswith("' - --insecure-http http://panel.example.test:8080")
    assert ' --cacert "$c"' in cmd and '{ sh "$f" --ca-file "$c" "$@"; exit; }' in cmd


@posix
@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("panel", ["http://panel.example.test", "HTTP://panel.example.test", "https://panel.example.test"])
def test_panel_command_passes_the_installer_gate(name, panel, http_panel, tmp_path):
    # команда из окна целиком: скачивает установщик (здесь - его проверку адреса) и запускает его
    from app.api.servers import _install_cmd
    http_panel(panel)
    b = tmp_path / "bin"
    b.mkdir()
    gate = tmp_path / "gate.sh"
    gate.write_text(_gate(name), encoding="utf-8")
    _stub(b, "curl", f'echo "$*" >> "{(tmp_path / "log").as_posix()}"\n'
                     'out=""; prev=""\nfor a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done\n'
                     f'cp "{gate.as_posix()}" "$out"\n')
    env = dict(os.environ, PATH=f"{b.as_posix()}{os.pathsep}{os.environ['PATH']}")
    r = subprocess.run(["sh", "-c", _install_cmd(TOKEN) + " main"], capture_output=True, text=True,
                       encoding="utf-8", timeout=60, env=env)
    assert r.returncode == 0 and "passed" in r.stdout, r.stderr
    assert (PROTO in (tmp_path / "log").read_text()) is panel.startswith("https")


def test_install_window_warns_about_an_http_panel():
    page = (ROOT / "frontend/src/ServersPage.tsx").read_text(encoding="utf-8")
    i18n = (ROOT / "frontend/src/i18n.tsx").read_text(encoding="utf-8")
    assert "enroll.install_cmd.includes(' --insecure-http ')" in page
    msg = page.split("enroll.install_cmd.includes(' --insecure-http ')", 1)[1].split("{t('", 1)[1].split("')}", 1)[0]
    assert "http" in msg and "--insecure-http" in msg and f"'{msg}':" in i18n


# --- редиректы только на https ---


@posix
@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("insecure,proxy", [("0", ""), ("0", "http://u:fakepass@proxy.example.test:3128"), ("1", "")])
def test_requests_to_the_panel_keep_to_https(name, insecure, proxy, tmp_path):
    b = tmp_path / "bin"
    b.mkdir()
    _stub(b, "curl", f'echo "$*" >> "{(tmp_path / "log").as_posix()}"\n')
    script = f'set -eu\nINSECURE_HTTP={insecure}; PROXY="{proxy}"\n' + _pcurl(_src(name)) + 'pcurl -fsS https://panel.example.test/x\n'
    env = dict(os.environ, PATH=f"{b.as_posix()}{os.pathsep}{os.environ['PATH']}")
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=30, env=env)
    assert r.returncode == 0, r.stderr
    log = (tmp_path / "log").read_text()
    assert (PROTO in log) is (insecure == "0")
    assert (f"--proxy {proxy}" in log) is bool(proxy)


@pytest.mark.skipif(shutil.which("curl") is None or os.name == "nt", reason="нужен curl")
def test_real_curl_takes_the_protocol_limits():
    # опции знакомы curl и уживаются с --resolve, --proxy, -C - и повторами: отказ - только по протоколу
    base = ["curl", "-sS", *PROTO.split(), "--connect-timeout", "3", "-m", "5"]
    r = subprocess.run([*base, "http://127.0.0.1:9/"], capture_output=True, timeout=30)
    assert r.returncode == 1, r.stderr                         # CURLE_UNSUPPORTED_PROTOCOL
    for extra in (["--resolve", "panel.example.test:9:127.0.0.1"], ["--proxy", "http://127.0.0.1:9"],
                  ["-C", "-", "-o", os.devnull, "--retry", "1", "--retry-delay", "1"]):
        r = subprocess.run([*base, *extra, "https://panel.example.test:9/"], capture_output=True, timeout=30)
        assert r.returncode in (6, 7, 28), (extra, r.returncode, r.stderr)  # дошли до сети, не до разбора опций


# --- первый бинарь против подписанного манифеста ---


BINARY = b"\x7fELF synthetic agent binary for the test suite\n" * 64


def _manifest(arches: dict[str, bytes], pretty: bool = False) -> str:
    man = {"version": "2.73", "released_at": "2026-11-01T00:00:00+00:00", "min_agent": "1.0",
           "artifacts": {a: {"sha256": hashlib.sha256(b).hexdigest(), "size": len(b)} for a, b in arches.items()}}
    # release.py пишет компактно и с сортировкой ключей; разметка с пробелами тоже должна читаться
    return json.dumps(man, sort_keys=True, indent=2) if pretty else json.dumps(man, sort_keys=True, separators=(",", ":"))


def _verify(name: str, tmp_path: Path, code: str, body: str, binary: bytes = BINARY, arch: str = "amd64"):
    s = _src(name)
    fn = s[s.index("verify_agent() {"):s.index("\n}\n", s.index("verify_agent() {")) + 3]
    b = tmp_path / "bin"
    b.mkdir(exist_ok=True)
    (tmp_path / "body").write_text(body, encoding="utf-8")
    _stub(b, "curl", 'echo "$*" >> "$LOG"\nout=""; prev=""\n'
                     'for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done\n'
                     '[ -n "$out" ] && cat "$BODY" > "$out"\n'
                     '[ "$CODE" = 000 ] && { printf 000; exit 7; }\nprintf "%s" "$CODE"\n')
    agent = tmp_path / "agent.new"
    agent.write_bytes(binary)
    script = (f'set -eu\nURL=https://panel.example.test; PROXY=""; INSECURE_HTTP=0; ARCH={arch}\n' + _pcurl(s) + fn
              + f'if verify_agent "{agent.as_posix()}"; then echo VERIFIED; else echo REFUSED; exit 1; fi\n')
    env = dict(os.environ, PATH=f"{b.as_posix()}{os.pathsep}{os.environ['PATH']}", LOG=(tmp_path / "log").as_posix(),
               BODY=(tmp_path / "body").as_posix(), CODE=code)
    return subprocess.run(["sh", "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=30, env=env)


@posix
@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("case,code,body,arch,ok", [
    ("match", "200", _manifest({"amd64": BINARY, "arm64": b"other"}), "amd64", True),
    ("match-arm64", "200", _manifest({"amd64": b"other", "arm64": BINARY}), "arm64", True),
    ("pretty", "200", _manifest({"amd64": BINARY, "arm64": b"other"}, pretty=True), "amd64", True),
    ("mismatch", "200", _manifest({"amd64": BINARY + b"swapped", "arm64": BINARY}), "amd64", False),
    ("no-arch", "200", _manifest({"arm64": BINARY}), "amd64", False),
    ("not-json", "200", "<html>proxy error</html>", "amd64", False),
    ("no-release", "404", '{"detail":"no manifest"}', "amd64", True),
    ("broken-release", "503", '{"detail":"release is broken"}', "amd64", False),
    ("unreachable", "000", "", "amd64", False),
])
def test_first_binary_is_checked_against_the_signed_manifest(name, tmp_path, case, code, body, arch, ok):
    r = _verify(name, tmp_path, code, body, arch=arch)
    assert ("VERIFIED" in r.stdout) is ok, (case, r.stdout, r.stderr)
    assert (r.returncode == 0) is ok
    log = (tmp_path / "log").read_text()
    assert "https://panel.example.test/api/agent/manifest" in log and PROTO in log
    if case == "no-release":
        assert r.stderr.strip()                       # без манифеста - предупреждение, не тишина
    if case == "mismatch":
        assert hashlib.sha256(BINARY).hexdigest() in r.stderr
    if case == "broken-release":
        assert "release is broken" in r.stderr         # почему панель не отдала манифест


def test_binary_is_verified_before_it_replaces_the_agent():
    for name in INSTALLERS:
        s = _src(name)
        call = s.index('verify_agent "$NEW" || exit 1')
        assert s.index('fetch "${URL%/}/api/agent/download/$ARCH" "$NEW"') < call, name
        assert call < s.index('mv -fT "$NEW" "$BIN"') < s.index('systemctl restart "$UNIT"'), name


# --- агент не подсовывает root'у симлинк в своем каталоге ---


def _download(name: str, tmp_path: Path, plant: str):
    """Шаг скачивания install.sh целиком, /opt/kervax-agent - во временном каталоге. Заглушка curl
    играет и панель, и агента, который в это время подкладывает ссылки в свой BIN_DIR."""
    s = _src(name)
    opt = tmp_path / "opt" / "kervax-agent"
    step = s[s.index("BIN_DIR=/opt/kervax-agent/bin"):s.index('chown -R kervax "$BIN_DIR"\n')]
    step = step.replace("/opt/kervax-agent", opt.as_posix())
    outside = tmp_path / "outside"
    outside.mkdir()
    for f in ("shadow", "shadow-gz", "target"):
        (outside / f).write_bytes(b"root-only secret\n")
        (outside / f).chmod(0o600)
    b = tmp_path / "bin"
    b.mkdir()
    (tmp_path / "agent.gz").write_bytes(gzip.compress(BINARY))
    _stub(b, "curl", 'echo "$*" >> "$LOG"\nout=""; prev=""\n'
                     'for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done\n'
                     'case "$*" in\n'
                     '  *-fsI*)\n'
                     '    case "$PLANT" in *new*) ln -sfn "$OUT/shadow" "$BINDIR/kervax-agent.new"\n'
                     '                            ln -sfn "$OUT/shadow-gz" "$BINDIR/kervax-agent.new.gz" ;; esac\n'
                     '    case "$PLANT" in *bin*) ln -sfn "$OUT/target" "$BINDIR/kervax-agent" ;; esac\n'
                     '    case "$PLANT" in *dir*) mkdir -p "$BINDIR/kervax-agent" ;; esac ;;\n'
                     '  *download-gz*) case "$PLANT" in *kill*) kill -TERM "$PPID"; exit 22 ;; esac\n'
                     '    cat "$GZ" > "$out" ;;\n'
                     '  *manifest*) printf 404 ;;\n'
                     '  *) exit 22 ;;\n'
                     'esac\n')
    # уборка временных файлов и ловушки - из начала установщика, как в нем самом
    last = "trap 'kx_cleanup; exit 143' TERM\n"
    cleanup = s[s.index("CA_TMP=; CA_ERR=;"):s.index(last) + len(last)]
    script = ('set -eu\nURL=https://panel.example.test; PROXY=""; INSECURE_HTTP=0; ARCH=amd64\n'
              'chown() { :; }\n' + cleanup + _pcurl(s) + step + 'echo INSTALLED\n')
    env = dict(os.environ, PATH=f"{b.as_posix()}{os.pathsep}{os.environ['PATH']}", LOG=(tmp_path / "log").as_posix(),
               PLANT=plant, OUT=outside.as_posix(), BINDIR=(opt / "bin").as_posix(), GZ=(tmp_path / "agent.gz").as_posix())
    r = subprocess.run(["sh", "-c", script], capture_output=True, text=True, encoding="utf-8", timeout=60, env=env)
    for f in ("shadow", "shadow-gz", "target"):
        assert (outside / f).read_bytes() == b"root-only secret\n", (f, r.stderr)
        assert oct((outside / f).stat().st_mode & 0o777) == "0o600", f
    return r, opt


@posix
@pytest.mark.skipif(shutil.which("gzip") is None, reason="нужен gzip")
@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("plant", ["", "new", "new+bin"])
def test_planted_symlinks_do_not_redirect_the_download(name, plant, tmp_path):
    r, opt = _download(name, tmp_path, plant)
    assert r.returncode == 0 and "INSTALLED" in r.stdout, r.stderr
    agent = opt / "bin" / "kervax-agent"
    # на месте бинаря - сам бинарь, а не ссылка (подложенная заменена записью каталога)
    assert not agent.is_symlink() and agent.read_bytes() == BINARY
    assert oct(agent.stat().st_mode & 0o777) == "0o755"
    assert not list(opt.glob(".install.*"))  # временный каталог root убран


@posix
@pytest.mark.skipif(shutil.which("gzip") is None, reason="нужен gzip")
@pytest.mark.parametrize("name", INSTALLERS)
def test_a_directory_in_place_of_the_binary_stops_the_install(name, tmp_path):
    r, opt = _download(name, tmp_path, "dir")
    assert r.returncode != 0 and "INSTALLED" not in r.stdout
    assert not any((opt / "bin" / "kervax-agent").iterdir())
    assert not list(opt.glob(".install.*"))


@posix
@pytest.mark.skipif(shutil.which("gzip") is None, reason="нужен gzip")
@pytest.mark.parametrize("name", INSTALLERS)
def test_temporary_directory_does_not_outlive_the_install(name, tmp_path):
    # dash не выполняет trap EXIT при смерти от сигнала: каталог убирает ловушка TERM
    r, opt = _download(name, tmp_path, "kill")
    assert r.returncode != 0 and "INSTALLED" not in r.stdout
    assert not list(opt.glob(".install.*")), r.stderr
    # остаток давно убитой установки убирается следующей, идущая рядом (свежая) не трогается
    stale, fresh = opt / ".install.stale0", opt / ".install.fresh0"
    stale.mkdir()
    fresh.mkdir()
    os.utime(stale, (0, 0))
    shutil.rmtree(tmp_path / "bin")
    shutil.rmtree(tmp_path / "outside")
    r, opt = _download(name, tmp_path, "")
    assert r.returncode == 0, r.stderr
    assert not stale.exists() and fresh.exists()
    assert [p.name for p in opt.glob(".install.*")] == [fresh.name]


# --- quickstart: тег выпуска, без отката, KERVAX_VERSION, .env 0600 ---


# старший стабильный - v1.10.0; бэкпорт v1.8.156 выпущен позже, но latest его не делает
TAGS = ["v1.8.155", "v1.9.9", "v1.10.0", "v1.10.1-rc1", "v2.0.0-rc1", "v01.2.3", "vx/refs/tags/v9.9.9", "v1.8.156"]


def _quickstart(name: str, tmp_path: Path, args: list[str], tags=TAGS, ancestor: bool = True, missing: str = "",
                env_extra: dict | None = None, where: Path | None = None):
    """quickstart целиком на заглушках: docker, git, curl и прочее только пишут, что их вызвали."""
    b = tmp_path / "bin"
    log = tmp_path / "log"
    if not b.exists():
        b.mkdir()
        tpl = tmp_path / "tpl"
        (tpl / ".git").mkdir(parents=True)
        (tpl / "ops").mkdir()
        shutil.copy(ROOT / ".env.example", tpl / ".env.example")
        # режим как в клоне git: копия дерева с другим режимом (0777 с файловой системы Windows)
        # давала бы .env 0700 и ложное падение проверки режима ниже
        (tpl / ".env.example").chmod(0o644)
        (tpl / "ops" / "agent-proxy-peers-setup.sh").write_text("exit 0\n")
        real_cp = shutil.which("cp")
        _stub(b, "id", 'echo 0\n')
        _stub(b, "ss", '[ -z "$PORT_CT" ] || echo "LISTEN 0 4096 0.0.0.0:80 0.0.0.0:*"\n')
        _stub(b, "sleep", 'exit 0\n')
        _stub(b, "openssl", 'echo synthetic00secret00\n')
        # режим .env В МОМЕНТ создания копией, до любых chmod
        _stub(b, "cp", f'"{real_cp}" "$@" || exit $?\nfor last; do :; done\n'
                       'case "$last" in *.env.first) stat -c %a "$last" >> "$MODES" ;; esac\n')
        # строка лога: аргументы, KERVAX_DEPS_EPOCH из окружения и каталог, где вызван docker
        _stub(b, "docker", 'echo "docker $*${KERVAX_DEPS_EPOCH:+ [epoch=$KERVAX_DEPS_EPOCH]} @$PWD" >> "$LOG"\n'
                           'case "$1" in\n'
                           '  --version) echo "Docker version 0.0.0-test" ;;\n'
                           # сети $NO_NET нет
                           '  network) [ -z "$NO_NET" ] || [ "$3" != "$NO_NET" ] || exit 1\n'
                           '    case "$*" in *EnableIPv6*) echo "${NET_IPV6:-true}" ;; *Gateway*) case "$*" in *" web "*) echo "192.0.2.9 " ;;\n'
                           '    *) echo "192.0.2.1 " ;; esac ;; esac ;;\n'
                           # запущенный caddy и каталог compose, из которого он поднят ($CADDY_WD)
                           # каталоги, из которых подняты контейнеры проекта ($PROJECT_DIRS)
                           # проект compose этого caddy ($CADDY_PROJECT); остановленный ($NO_CADDY) виден только с -a
                           '  ps) case "$*" in *service=caddy*) case "$NO_CADDY$2" in 1--filter) exit 0 ;; esac\n'
                           '        [ -z "$CADDY_PROJECT" ] || echo "$CADDY_PROJECT"; exit 0 ;; esac\n'
                           '    case "$*" in *service=scheduler*) [ -z "$OLD_SCHEDULER" ] || echo old-scheduler; exit 0 ;;\n'
                           '      "ps -a "*compose.project=*) printf "%s" "$PROJECT_DIRS"; exit 0 ;; esac\n'
                           # docker ps называет образ caddy голым id, как после пересборки с тем же именем
                           '    [ -z "$PORT_CT" ] || case "$*" in *.Ports*) echo "$PORT_CT 0.0.0.0:80->80/tcp"; exit 0 ;; esac\n'
                           '    [ -n "$NO_CADDY" ] || case "$*" in "ps -q") echo caddy-id ;; *) echo "caddy-ct 0c712a09a06e $CADDY_WD" ;; esac ;;\n'
                           # контейнер базы ($DB_ID, или поднятый отдельно при $DB_START); сбой ps
                           # при $DB_PS_FAIL; up, который падает в каталоге $UP_FAIL
                           # метка config-hash запущенной db ($DB_HASH_RUN) и образ базы на диске ($DB_IMG_LOCAL)
                           # окружение и сети чужого caddy ($CADDY_ENV, $CADDY_NETS), проект compose и команда
                           # оставшегося планировщика ($OLD_SCHEDULER)
                           # каталоги данных ($MOUNTS) и метки ($LABELS) всех контейнеров, адреса портов caddy ($HOST_IPS),
                           # образ контейнера backend ($RUN_IMG)
                           '  inspect) case "$*" in *.Mounts*) printf "%s\\n" "$MOUNTS"; exit 0 ;; *"range \\$k"*) printf "%s\\n" "$LABELS"; exit 0 ;;\n'
                           '    *HostIp*) echo "$HOST_IPS"; exit 0 ;; "inspect -f {{.Config.Image}} backend-id") echo "$RUN_IMG"; exit 0 ;; esac\n'
                           '    case "$*" in *config-hash*) [ -z "$DB_HASH_RUN" ] || echo "$DB_HASH_RUN" ;;\n'
                           # образ, порты и команда этого caddy ($CADDY_IMG, $CADDY_HOLDS, $CADDY_ARGS),
                           # перед ним в списке - сосед $NEAR в сети appnet
                           '    *Config.Image*caddy-id*) [ -z "$NEAR" ] || printf "%s\\n" "$NEAR"; printf "%s\\n" "caddy-ct ${CADDY_IMG:-lucaslorentz/caddy-docker-proxy:test}|$CADDY_WD|${CADDY_HOLDS-80 443 }|${CADDY_ARGS:-\\"/bin/caddy\\" [\\"docker-proxy\\"]}" ;;\n'
                           '    *Config.Env*) [ -z "$CADDY_ENV" ] || echo "$CADDY_ENV" ;;\n'
                           '    *NetworkSettings*" near-1") echo appnet ;;\n'
                           '    *NetworkSettings*) echo "$CADDY_NETS" ;;\n'
                           '    *compose.project*) echo kervax ;;\n'
                           '    *Config.Cmd*) echo "$OLD_SCHEDULER" ;; esac ;;\n'
                           # неделя последней сборки caddy ($CADDY_WEEK), без нее - текущая
                           '  image) case "$*" in *deps-epoch*) echo "${CADDY_WEEK-$(date -u +%G-%V)}" ;;\n'
                           '    *) [ -z "$DB_IMG_LOCAL" ] || echo sha256:fixture ;; esac ;;\n'
                           # хеш определения db в файлах ($DB_HASH), pull, который падает при $PULL_FAIL
                           # метки панели, какими их видит compose: переменная окружения важнее .env
                           '  compose) echo "${KERVAX_VERSION-}${COMPOSE_PROJECT_NAME-}" >> "$LOG.env"\n'
                           '    case "$*" in *" config --format json"*)\n'
                           '      ips=${KERVAX_ALLOW_IPS-$(sed -n "s/^KERVAX_ALLOW_IPS=//p" .env)}\n'
                           '      dom=$(sed -n "s/^KERVAX_DOMAIN=//p" .env)\n'
                           '      printf \'        "caddy": "%s",\\n        "caddy.handle_1.@denied.not.remote_ip": "::1/128  %s",\\n\' \\\n'
                           '        "$dom" "${LABEL_IPS-$ips}"; exit 0 ;; esac\n'
                           '    case "$*" in *" config --hash db"*) [ -z "$DB_HASH" ] || echo "db $DB_HASH" ;;\n'
                           '    *" config --services"*) [ -z "$SERVICES_FAIL" ] || exit 1\n'
                           '      printf "db\\nbackend\\nfrontend\\n"\n'
                           '      case "$*" in *compose.scale.yml*) echo scheduler ;; esac ;;\n'
                           '    *" config --images db"*) echo postgres:fixture ;;\n'
                           '    *" pull"*) [ -z "$PULL_FAIL" ] || exit 1 ;;\n'
                           '    *" ps -aq backend"*) [ -z "$RUN_IMG" ] || echo backend-id ;;\n'
                           '    *" ps -q db"*) [ -z "$DB_PS_FAIL" ] || exit 1\n'
                           '      if [ -n "$DB_ID" ]; then echo "$DB_ID"; elif [ -f "$LOG.dbup" ]; then echo db-started; fi ;;\n'
                           '    *" up -d --no-deps db"*) [ -z "$DB_START" ] || : > "$LOG.dbup" ;;\n'
                           '    *" up -d"*) [ -n "$UP_FAIL" ] && [ "$PWD" = "$UP_FAIL" ] && exit 1 ;; esac ;;\n'
                           # дамп выходит только с паролем в окружении; номер миграции базы - $DB_REV,
                           # размер базы - $DB_SIZE; база не отвечает при $PG_NOT_READY
                           # caddy validate: отказ с причиной $CADDY_WHY (кроме пробного сайта), $NO_VALIDATE - не умеет
                           '  exec) case "$*" in *"caddy validate"*) f=$(cat); echo "asked: $f" >> "$LOG"\n'
                           '      [ -z "$NO_VALIDATE" ] || echo "Error: open -: no such file or directory"\n'
                           '      case "$f" in "kervax.example.com {"*) ;; *) [ -z "$CADDY_WHY" ] || printf "%s\\n" "$CADDY_WHY" ;; esac ;; esac\n'
                           '    case "$*" in *pg_dump*) [ -z "$DUMP_FAIL" ] || exit 1\n'
                           '      [ -n "$PGPASSWORD" ] && printf "PGDMP synthetic dump" ;;\n'
                           '    *pg_isready*) [ -z "$PG_NOT_READY" ] || exit 1 ;;\n'
                           '    *pg_database_size*) echo "${DB_SIZE:-8192}" ;;\n'
                           '    *psql*) [ -z "$DB_REV" ] || echo "$DB_REV" ;; esac ;;\n'
                           '  logs) [ -z "$CADDY_LOG" ] || printf "%s\\n" "$CADDY_LOG" ;;\n'
                           # образ в реестре есть, если его нет в $MISSING (имя:версия через пробел)
                           # и не отвечает первые $REG_DOWN раз; $REG_REFUSED - отказ в доступе
                           '  manifest) n=$(cat "$LOG.reg" 2>/dev/null || echo 0); echo $((n + 1)) > "$LOG.reg"\n'
                           '    [ -z "$REG_REFUSED" ] || { echo "$REG_REFUSED" >&2; exit 1; }\n'
                           '    [ "$n" -ge "${REG_DOWN:-0}" ] || { echo "dial tcp: i/o timeout" >&2; exit 1; }\n'
                           '    case " $MISSING " in *" ${3##*/} "*) echo "manifest unknown" >&2; exit 1 ;; esac ;;\n'
                           'esac\nexit 0\n')
        _stub(b, "curl", 'echo "curl $*" >> "$LOG"\n'
                         'case "$*" in *api/health*|*api/agent/install.sh*) printf "${HTTPS_CODE:-200}" ;;\n'
                         '*) exit 7 ;; esac\n')
        _stub(b, "git", 'echo "git $*" >> "$LOG"\n'
                        'case "$1 $3" in\n'
                        '  ls-remote*) cat "$TAGS" ;;\n'
                        f'  clone*) for last; do :; done; mkdir -p "${{last%/*}}" && "{real_cp}" -R "$TPL" "$last" ;;\n'
                        '  "-C merge-base") exit "$ANCESTOR" ;;\n'
                        '  "-C rev-parse") echo abc1234 ;;\n'
                        'esac\nexit 0\n')
    (tmp_path / "tags").write_text("".join(f"{i:040x}\trefs/tags/{t}\n" for i, t in enumerate(tags)))
    for f in (log, tmp_path / "log.dbup", tmp_path / "log.reg", tmp_path / "log.env"):
        if f.exists():
            f.unlink()
    d = tmp_path / "opt" / "kervax"
    env = dict(os.environ, PATH=f"{b.as_posix()}{os.pathsep}{os.environ['PATH']}", LOG=log.as_posix(),
               MODES=(tmp_path / "modes").as_posix(), TAGS=(tmp_path / "tags").as_posix(),
               TPL=(tmp_path / "tpl").as_posix(), ANCESTOR="0" if ancestor else "1", MISSING=missing) | (env_extra or {})
    # скрипт смотрит и в /opt/kervax: на машине с настоящей панелью он нашел бы ее
    script = tmp_path / name
    script.write_text((ROOT / "ops" / name).read_text(encoding="utf-8").replace("/opt/kervax", f"{tmp_path}/default/kervax"),
                      encoding="utf-8", newline="\n")
    r = subprocess.run(["sh", "-c", 'umask 022; exec sh "$0" "$@"', script.as_posix(),
                        "--domain", "panel.example.test", "--dir", (where or d).as_posix(), *args],
                       capture_output=True, text=True, encoding="utf-8", timeout=60, env=env, stdin=subprocess.DEVNULL)
    return r, d, (log.read_text() if log.exists() else "")


def _env_lines(d: Path, key: str) -> list[str]:
    return [x for x in (d / ".env").read_text().splitlines() if x.startswith(key + "=")]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_installs_the_highest_stable_tag(name, tmp_path):
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "git ls-remote --tags --refs https://github.com/mihsergeev/Kervax.git refs/tags/v*" in log
    # v1.10.0 > v1.9.9 по числам; бэкпорт v1.8.156, пре-релизы, ведущие нули и чужие пути тегов не в счет.
    # "Последний релиз" GitHub не спрашивается: им становится и бэкпорт
    assert "git clone -q --branch v1.10.0 https://github.com/mihsergeev/Kervax.git" in log
    assert "api.github.com" not in log
    # оба образа выпуска уже в реестре, владелец в нижнем регистре, как публикует release.yml
    assert "docker manifest inspect ghcr.io/mihsergeev/kervax-backend:1.10.0" in log
    assert "docker manifest inspect ghcr.io/mihsergeev/kervax-frontend:1.10.0" in log
    assert log.index("manifest inspect") < log.index("git clone")
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"]
    assert _env_lines(d, "COMPOSE_FILE") == ["COMPOSE_FILE=compose.yml:compose.ghcr.yml:compose.caddy.yml"]
    assert "up -d --pull always" in log
    # секреты не бывают читаемы всем: файл создан сразу 0600 и таким остался
    assert (tmp_path / "modes").read_text().split() == ["600"]
    assert oct((d / ".env").stat().st_mode & 0o777) == "0o600"


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_rerun_upgrades_to_the_new_tag(name, tmp_path):
    r, d, log = _quickstart(name, tmp_path, [], tags=["v1.9.9", "v1.8.156"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "git clone -q --branch v1.9.9 " in log
    # повторный запуск - обновление: тот же каталог переходит на новый тег, строка не дублируется
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"git -C {d.as_posix()} fetch -q origin refs/tags/v1.10.0:refs/tags/v1.10.0" in log
    assert "merge-base" not in log  # выпуск известен по KERVAX_VERSION: сравнивается номер
    assert f"git -C {d.as_posix()} checkout -q --detach refs/tags/v1.10.0" in log
    assert "pull" not in log.replace("--pull always", "") and "clone" not in log
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"]
    assert (tmp_path / "modes").read_text().split() == ["600"]  # .env не пересоздавался
    # тот же выпуск еще раз - не откат
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0 and "checkout -q --detach refs/tags/v1.10.0" in log, r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_go_behind_a_checkout_ahead_of_the_tag(name, tmp_path):
    # установка из main (старый quickstart, --build): HEAD впереди последнего тега, в базе - его миграции
    r, d, _ = _quickstart(name, tmp_path, ["--build"])
    assert r.returncode == 0, r.stdout + r.stderr
    (d / ".env").write_text((d / ".env").read_text().replace("KERVAX_VERSION=1.10.0\n", ""))
    r, d, log = _quickstart(name, tmp_path, ["--build"], ancestor=False)
    assert r.returncode == 1 and "--allow-downgrade" in r.stderr
    # правда о том, чего ждать: выпуска с этим коммитом, иначе - бэкап той версии
    assert "abc1234" in r.stderr and "v1.10.0" in r.stderr and "main" in r.stderr
    assert "checkout" not in log and " up -d" not in log
    r, d, log = _quickstart(name, tmp_path, ["--build", "--allow-downgrade"], ancestor=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--allow-downgrade" in r.stdout and "checkout -q --detach refs/tags/v1.10.0" in log


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_pins_an_old_main_install_on_released_images(name, tmp_path):
    # старый quickstart из main на образах latest: база - от старшего выпуска, файлы впереди тега
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    (d / ".env").write_text((d / ".env").read_text().replace("KERVAX_VERSION=1.10.0\n", ""))
    r, d, log = _quickstart(name, tmp_path, [], ancestor=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "v1.10.0" in r.stdout and "checkout -q --detach refs/tags/v1.10.0" in log
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"]
    # явно ниже старшего выпуска - уже возможный откат схемы
    (d / ".env").write_text((d / ".env").read_text().replace("KERVAX_VERSION=1.10.0\n", ""))
    r, d, log = _quickstart(name, tmp_path, ["--version", "1.9.9"], ancestor=False)
    assert r.returncode == 1 and "v1.10.0" in r.stderr and "--allow-downgrade" in r.stderr
    assert "checkout" not in log


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_upgrades_from_a_backport_release(name, tmp_path):
    # v1.8.156 из бэкпорт-ветки не предок v1.10.0, но это обновление, а не откат
    r, d, _ = _quickstart(name, tmp_path, ["--version", "1.8.156"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, [], ancestor=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "checkout -q --detach refs/tags/v1.10.0" in log
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("missing", ["kervax-backend:1.10.0 kervax-frontend:1.10.0", "kervax-frontend:1.10.0"])
def test_quickstart_skips_a_release_without_images(name, missing, tmp_path):
    # тег уже есть, а Release workflow еще идет или упал: берется предыдущий выпуск
    r, d, log = _quickstart(name, tmp_path, [], missing=missing)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "v1.10.0" in r.stdout and "git clone -q --branch v1.9.9 " in log
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.9.9"]
    # и в самом конце, рядом с адресом панели, сказано, что это не самый новый выпуск
    end = r.stdout[r.stdout.index("https://panel.example.test"):]
    assert "v1.9.9" in end and "v1.10.0" in end


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_take_a_silent_registry_for_a_missing_release(name, tmp_path):
    # один сбой ghcr.io ставил прежний выпуск: две неудачи - еще не ответ об образе
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"REG_DOWN": "2"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"] and "v1.9.9" not in r.stdout
    env = (d / ".env").read_bytes()
    for args in ([], ["--version", "1.10.1"]):
        r, d, log = _quickstart(name, tmp_path, args, env_extra={"REG_DOWN": "99"})
        assert r.returncode == 1 and "ghcr.io" in r.stderr and "i/o timeout" in r.stderr, args
        assert log.count("manifest inspect") == 3 and "checkout" not in log and " up -d" not in log
        assert (d / ".env").read_bytes() == env
    # отказ в доступе (старый docker login, закрытый реестр) - не молчание: своя причина и без повторов
    for said in ("denied: denied", "unauthorized: authentication required"):
        r, d, log = _quickstart(name, tmp_path, [], env_extra={"REG_REFUSED": said})
        assert r.returncode == 1 and said in r.stderr and "docker logout ghcr.io" in r.stderr, r.stderr
        assert log.count("manifest inspect") == 1 and "checkout" not in log and " up -d" not in log
        assert (d / ".env").read_bytes() == env


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_pass_the_shells_version_to_compose(name, tmp_path):
    # compose берет переменную оболочки вместо строки .env: файлы нового выпуска, а образы старого
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={"KERVAX_VERSION": "1.8.150", "COMPOSE_PROJECT_NAME": "other"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert set((tmp_path / "log.env").read_text().split()) == set()
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("key,value", [("COMPOSE_PROJECT_NAME", "mypanel"),
                                       ("COMPOSE_FILE", "compose.yml:compose.ghcr.yml:compose.caddy.yml:my-database.yml")])
def test_quickstart_stops_when_the_environment_names_another_panel(name, key, value, tmp_path):
    # проект или набор файлов только в окружении: по одному .env поднялась бы вторая панель или база на другом месте
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    env = (d / ".env").read_bytes()
    r, d, log = _quickstart(name, tmp_path, [], env_extra={key: value})
    assert r.returncode == 1 and f"{key}={value}" in r.stderr and f"unset {key}" in r.stderr, r.stdout + r.stderr
    assert " up -d" not in log and "checkout" not in log and (d / ".env").read_bytes() == env
    # то же значение в .env - спора нет
    lines = [x for x in env.decode().splitlines() if not x.startswith(key + "=")]
    (d / ".env").write_text("\n".join([*lines, f"{key}={value}"]) + "\n")
    r, d, log = _quickstart(name, tmp_path, [], env_extra={key: value})
    assert r.returncode == 0 and " up -d" in log, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_says_that_docker_was_not_installed(name, tmp_path):
    # curl | sh: пустой скрипт недоступного get.docker.com - успех для sh, и дальше шла чужая причина (compose)
    s = (ROOT / "ops" / name).read_text(encoding="utf-8")
    block = s[s.index("if command -v docker >/dev/null 2>&1; then"):s.index("docker compose version >/dev/null")]
    b = tmp_path / "bin"
    b.mkdir()
    _stub(b, "curl", "exit 7\n")
    os.symlink(shutil.which("sh"), b / "sh")
    r = subprocess.run([shutil.which("sh"), "-c", 'say() { :; }\ndie() { echo "$*" >&2; exit 1; }\nset -eu\n' + block],
                       env={"PATH": b.as_posix()}, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert r.returncode == 1 and "get.docker.com" in r.stderr, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_changes_nothing_when_no_release_has_images(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    env = (d / ".env").read_bytes()
    new = ["v1.10.0", "v1.10.1", "v1.10.2", "v1.10.3", "v1.10.4", "v1.10.5"]
    gone = " ".join(f"kervax-backend:{t[1:]}" for t in new)
    r, d, log = _quickstart(name, tmp_path, [], tags=["v1.9.9", *new], missing=gone)
    assert r.returncode == 1 and "5" in r.stderr and "--build" in r.stderr
    # смотрятся только 5 старших, и до каталога и .env дело не доходит
    assert log.count("manifest inspect") == 5 and "kervax-backend:1.10.1" in log
    assert ":1.10.0" not in log and ":1.9.9" not in log
    assert "fetch" not in log and "checkout" not in log and " up -d" not in log
    assert (d / ".env").read_bytes() == env


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_refuses_an_explicit_release_without_images(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    env = (d / ".env").read_bytes()
    r, d, log = _quickstart(name, tmp_path, ["--version", "1.10.0"], missing="kervax-backend:1.10.0")
    assert r.returncode == 1 and "v1.10.0" in r.stderr and "--build" in r.stderr
    assert "fetch" not in log and "checkout" not in log and (d / ".env").read_bytes() == env
    # сборка из исходников образы реестра не ждет: старший тег, без проверки реестра
    r, d, log = _quickstart(name, tmp_path, ["--build"], missing="kervax-backend:1.10.0")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "manifest inspect" not in log and "checkout -q --detach refs/tags/v1.10.0" in log


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_go_below_the_installed_version(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    # ниже установленной по номеру: отказ, даже если история бы позволила (проверки независимы)
    for version in ("1.9.9", "v1.8.156"):
        r, d, log = _quickstart(name, tmp_path, ["--version", version])
        assert r.returncode == 1 and "1.10.0" in r.stderr and "--allow-downgrade" in r.stderr, version
        assert "checkout" not in log and " up -d" not in log
        assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"]
    r, d, log = _quickstart(name, tmp_path, ["--version", "1.9.9", "--allow-downgrade"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "checkout -q --detach refs/tags/v1.9.9" in log
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.9.9"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_takes_an_explicit_version(name, tmp_path):
    r, d, log = _quickstart(name, tmp_path, ["--version", "1.8.150"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "ls-remote" not in log and "git clone -q --branch v1.8.150 " in log
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.8.150"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("args,tags", [
    (["--version", "main"], TAGS),
    (["--version", "1.8.150;id"], TAGS),
    (["--version", "1.2.3\nx|y;id"], TAGS),    # вторая строка не проскакивает мимо построчного grep
    (["--version", "1.2.3\n"], TAGS),
    ([], ["v2.0.0-rc1", "latest"]),            # стабильного тега нет
])
def test_quickstart_stops_without_a_release(name, tmp_path, args, tags):
    r, d, log = _quickstart(name, tmp_path, args, tags=tags)
    assert r.returncode == 1 and "vX.Y.Z" in r.stderr
    assert "git clone" not in log and " up -d" not in log and not d.exists()


@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_documents_the_release_pinning(name):
    s = (ROOT / "ops" / name).read_text(encoding="utf-8")
    head = s[:s.index("\nset -eu\n")]
    assert "--version <vX.Y.Z>" in head and "--allow-downgrade" in head and "KERVAX_VERSION" in head
    assert "git pull" not in s and "(umask 077 && cp .env.example .env.first)" in s


def test_quickstart_commands_take_the_released_script():
    # Команда установки берет скрипт из вложения последнего выпуска, а не из main: иначе любой
    # коммит в main сразу исполнялся бы от root на новых установках в обход релизного гейта
    root = Path(__file__).resolve().parents[2]
    raw = re.compile(r"raw\.githubusercontent\.com/[^/]+/[^/]+/[^/]+/ops/quickstart")
    asset = re.compile(r"github\.com/mihsergeev/Kervax/releases/latest/download/quickstart(-ru)?\.sh")
    for name in ("README.md", "README.ru.md", "docs/install.md", "docs/install.ru.md",
                 "ops/quickstart.sh", "ops/quickstart-ru.sh", "landing/site/index.html", "landing/site/en/index.html"):
        text = (root / name).read_text(encoding="utf-8")
        assert not raw.search(text), name
        assert asset.search(text), name


# --- повторный quickstart: режим сборки, caddy, дамп базы перед обновлением ---


EPOCH = re.compile(r"up -d --build \[epoch=\d{4}-\d{2}\] @")


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_rerun_keeps_building_from_source(name, tmp_path):
    # Было: повторный запуск без --build уводил панель на образы GHCR, а в них нет ее
    # KERVAX_AGENT_PUBKEY - самообновление агентов молча выключалось
    r, d, log = _quickstart(name, tmp_path, ["--build"])
    assert r.returncode == 0, r.stdout + r.stderr
    # номер недели, как у ops/deploy.sh: слой пакетов ОС пересобирается раз в неделю
    assert EPOCH.search(log), log
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "COMPOSE_FILE") == ["COMPOSE_FILE=compose.yml:compose.caddy.yml"]
    assert EPOCH.search(log) and "--pull always" not in log and "manifest inspect" not in log, log
    assert "--no-build" in r.stdout
    # --no-build переводит на образы выпуска, и дальше панель на них и остается
    r, d, log = _quickstart(name, tmp_path, ["--no-build"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "COMPOSE_FILE") == ["COMPOSE_FILE=compose.yml:compose.ghcr.yml:compose.caddy.yml"]
    assert "up -d --pull always" in log and "--build" not in log
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0 and "up -d --pull always" in log and "--build" not in log, r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_rerun_builds_an_old_install_with_its_own_agent_key(name, tmp_path):
    # установка старше COMPOSE_FILE: о сборке говорит ключ агента, он работает только в своем образе
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    env = [x for x in (d / ".env").read_text().splitlines()
           if not x.startswith(("COMPOSE_FILE=", "KERVAX_AGENT_PUBKEY="))]
    (d / ".env").write_text("\n".join(env + ["KERVAX_AGENT_PUBKEY=c3ludGhldGljLWtleQ=="]) + "\n")
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert EPOCH.search(log) and _env_lines(d, "COMPOSE_FILE") == ["COMPOSE_FILE=compose.yml:compose.caddy.yml"]


def _caddy_template(name: str) -> str:
    s = (ROOT / "ops" / name).read_text(encoding="utf-8")
    start = s.index("    cat <<'YML'\n") + len("    cat <<'YML'\n")
    return s[start:s.index("\nYML\n}\n", start) + 1]


# compose-файл caddy, который писал quickstart 1.4.x: образ caddy-docker-proxy с Docker Hub
OLD_CADDY = r"""services:
  caddy:
    image: lucaslorentz/caddy-docker-proxy:2.10-alpine
    restart: unless-stopped
    ports: ["0.0.0.0:80:80", "0.0.0.0:443:443"]
    environment:
      CADDY_INGRESS_NETWORKS: caddy
      DOCKER_HOST: tcp://docker-api:2375
    volumes:
      - ./data:/data
    networks: [caddy, docker-api]
    depends_on: [docker-api]
  docker-api:
    image: wollomatic/socket-proxy:1.13.1
    restart: unless-stopped
    user: "65534:988"
    read_only: true
    mem_limit: 64M
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    networks: [docker-api]
    command:
      - -loglevel=warn
      - -listenip=0.0.0.0
      - -allowfrom=caddy
      - -shutdowngracetime=5
      - -watchdoginterval=600
      - -stoponwatchdog
      - -allowHEAD=/_ping
      - -allowGET=/(v[0-9]+\.[0-9]+/)?(_ping|version|info|events|containers/json|networks(/[a-zA-Z0-9][a-zA-Z0-9_.-]*)?)
networks:
  caddy:
    external: true
  docker-api:
    internal: true
"""


def _caddy_up(c: Path, build: str = "") -> str:
    """Строка лога: caddy поднят из $c с номером текущей недели."""
    week = datetime.now(timezone.utc).strftime("%G-%V")
    return f"docker compose up -d {build + ' ' if build else ''}[epoch={week}] @{c.as_posix()}"


def _caddy_rebuilt(c: Path, log: str) -> bool:
    """caddy в $c собран из нового файла и поднят без повторной сборки."""
    return "docker compose -f compose.yml.new build" in log and _caddy_up(c, "--no-build") in log


def _caddy_dir(tmp_path: Path, text: str) -> Path:
    c = tmp_path / "srv-caddy"
    c.mkdir(exist_ok=True)
    (c / "compose.yml").write_text(text)
    return c


def test_both_quickstarts_write_the_same_caddy_file():
    # файл один на сервер: английский скрипт должен узнать файл русского и наоборот
    assert _caddy_template("quickstart.sh") == _caddy_template("quickstart-ru.sh")
    assert "image: local/kervax-caddy-docker-proxy:" in _caddy_template("quickstart.sh")


@pytest.mark.parametrize("doc", ["docs/install.md", "docs/install.ru.md"])
def test_the_guide_gives_the_caddy_file_of_quickstart(doc):
    # Было: в инструкции caddy, открытый в интернет, получал сокет docker, а файл отставал от скрипта
    text = (ROOT / doc).read_text(encoding="utf-8")
    text = text[text.index("```yaml\nservices:\n  caddy:") + len("```yaml\n"):]
    want = _caddy_template("quickstart.sh").replace("__PORTS__", '["80:80", "443:443"]').replace("__DGID__", "988")
    assert text[:text.index("```")] == want[want.index("services:"):]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_rerun_updates_its_own_caddy(name, tmp_path):
    # Было: запущенный caddy пропускался, и установка навсегда оставалась на caddy первого запуска
    c = _caddy_dir(tmp_path, OLD_CADDY)
    extra = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix()}
    r, d, log = _quickstart(name, tmp_path, [], env_extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    new = (c / "compose.yml").read_text()
    assert "lucaslorentz/caddy-docker-proxy:2.10" not in new and "image: local/kervax-caddy-docker-proxy:" in new
    # сеть caddy с IPv6 (заглушка): порты без привязки к IPv4, плейсхолдеры подставлены
    assert 'ports: ["80:80", "443:443"]' in new and "__" not in new
    assert _caddy_rebuilt(c, log)
    assert not (c / "compose.yml.prev").exists()
    # свой файл узнается и в следующий раз, а без изменений caddy не пересобирается
    r, d, log = _quickstart(name, tmp_path, [], env_extra=extra)
    assert r.returncode == 0 and _caddy_up(c, "--no-build") in log and "compose.yml.new build" not in log, r.stdout + r.stderr
    assert (c / "compose.yml").read_text() == new and not (c / "compose.yml.new").exists()


# Файлы caddy, какими их записали выпуски: fixtures/caddy/<первый выпуск с этим текстом>-<начало sha256>.yml, последний -
# нынешний шаблон. Готовые файлы, а не замена строк в шаблоне: так не видно строку, которую сменили и забыли
CADDY_FILES = sorted((ROOT / "backend/tests/fixtures/caddy").glob("*.yml"), key=lambda p: tuple(map(int, p.name.split("-")[0].split("."))))


def test_every_caddy_file_of_quickstart_is_kept_as_it_was_written():
    """Сменилась строка шаблона - рядом с прежними файлами появляется новый, прежние остаются: по ним видно, что caddy
    установленных панелей скрипт все еще считает своим."""
    for f in CADDY_FILES:
        assert f.stem.split("-")[1] == hashlib.sha256(f.read_bytes()).hexdigest()[:8], f"{f.name}: файл выпуска не правят, а добавляют новый"
    assert len(CADDY_FILES) >= 11
    now = _caddy_template("quickstart.sh").replace("__PORTS__", '["80:80", "443:443"]').replace("__DGID__", "988")
    assert CADDY_FILES[-1].read_text(encoding="utf-8") == now, (
        "шаблон caddy изменился: добавьте его файлом fixtures/caddy/<выпуск>-<sha256>.yml, а прежние строки - в OLD функции caddy_ours")


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_knows_the_caddy_file_of_every_release(name, tmp_path):
    """Было: у шаблона сменился digest golang, а прежней строки в OLD нет - caddy выпусков 1.8.211-1.8.224 стал чужим."""
    s = (ROOT / "ops" / name).read_text(encoding="utf-8")
    ours = s[s.index("caddy_template() {"):s.index("\n}\n", s.index("caddy_ours() {")) + 3]
    c = _caddy_dir(tmp_path, "")
    lost = []
    for f in CADDY_FILES:
        for ports in ('["80:80", "443:443"]', '["0.0.0.0:80:80", "0.0.0.0:443:443"]'):
            (c / "compose.yml").write_text(f.read_text(encoding="utf-8").replace('["80:80", "443:443"]', ports).replace(":988", ":104"))
            r = subprocess.run(["sh", "-c", ours + "caddy_ours"], env={**os.environ, "CADDY_DIR": c.as_posix()}, timeout=60)
            lost += [f.name] if r.returncode else []
    assert not lost


@posix
@pytest.mark.parametrize("running", [True, False], ids=["running", "stopped"])
@pytest.mark.parametrize("prev", [p for p in CADDY_FILES[:-1] if p.name.startswith("1.8.")], ids=lambda p: p.stem)
def test_quickstart_rerun_updates_caddy_of_a_previous_release(prev, running, tmp_path):
    c = _caddy_dir(tmp_path, prev.read_text(encoding="utf-8"))
    extra = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix()} | ({} if running else {"NO_CADDY": "1"})
    r, d, log = _quickstart("quickstart.sh", tmp_path, [], env_extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "WARNING: caddy-docker-proxy" not in r.stdout
    assert _caddy_rebuilt(c, log)
    now = (c / "compose.yml").read_text(encoding="utf-8")
    assert "__" not in now and all(line in now for line in _caddy_template("quickstart.sh").splitlines() if "__" not in line)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("state", ["running", "stopped", "up fails"])
def test_quickstart_keeps_caddy_in_its_compose_project(name, state, tmp_path):
    """Было: COMPOSE_PROJECT_NAME первой установки действовало и на caddy. Скрипт переменную теперь снимает, и up в проекте
    'caddy' создал бы вторую пару контейнеров на занятых портах."""
    c = _caddy_dir(tmp_path, OLD_CADDY)
    extra = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix(), "CADDY_PROJECT": "mypanel"}
    extra |= {"stopped": {"NO_CADDY": "1"}, "up fails": {"UP_FAIL": c.as_posix()}}.get(state, {})
    r, d, log = _quickstart(name, tmp_path, [], env_extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = [line for line in log.splitlines() if line.startswith("docker compose") and line.endswith(f"@{c.as_posix()}")]
    assert len(calls) == (3 if state == "up fails" else 2), calls
    assert all(line.startswith("docker compose -p mypanel ") for line in calls), calls


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("case", ["own line", "other directory", "no compose label"])
def test_quickstart_leaves_someone_elses_caddy_alone(name, case, tmp_path):
    text = OLD_CADDY + ("  whoami:\n    image: traefik/whoami\n" if case == "own line" else "")
    c = _caddy_dir(tmp_path, text)
    wd = {"own line": c.as_posix(), "other directory": "/srv/proxy", "no compose label": ""}[case]
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": wd})
    assert r.returncode == 0, r.stdout + r.stderr
    assert (c / "compose.yml").read_text() == text
    assert f"@{c.as_posix()}" not in log
    assert ("WARNING: caddy-docker-proxy" in r.stdout) or ("ВНИМАНИЕ: caddy-docker-proxy" in r.stdout)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_keeps_the_running_caddy_when_its_update_fails(name, tmp_path):
    c = _caddy_dir(tmp_path, OLD_CADDY)
    r, d, log = _quickstart(name, tmp_path, [], env_extra={
        "KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix(), "UP_FAIL": c.as_posix()})
    # панель ставится, caddy остается на прежнем файле
    assert r.returncode == 0, r.stdout + r.stderr
    assert (c / "compose.yml").read_text() == OLD_CADDY and not (c / "compose.yml.prev").exists()
    assert "up -d --pull always" in log
    assert "caddy" in r.stdout and ("WARNING" in r.stdout or "ВНИМАНИЕ" in r.stdout)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_first_caddy_is_recognized_later(name, tmp_path):
    c = tmp_path / "srv-caddy"
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"KERVAX_CADDY_DIR": c.as_posix(), "NO_CADDY": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    first = (c / "compose.yml").read_text()
    prev = c / "compose.yml.prev"    # остался от оборванного обновления caddy
    prev.write_text("old")
    assert _caddy_rebuilt(c, log) and "__PORTS__" not in first
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix()})
    assert r.returncode == 0 and _caddy_up(c, "--no-build") in log and "compose.yml.new build" not in log, r.stdout + r.stderr
    assert (c / "compose.yml").read_text() == first and not prev.exists()
    prev.write_text("old")
    # caddy остановлен: свой неизмененный файл поднимается без сборки
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"KERVAX_CADDY_DIR": c.as_posix(), "NO_CADDY": "1"})
    assert r.returncode == 0 and _caddy_up(c, "--no-build") in log and "compose.yml.new build" not in log, r.stderr
    assert not prev.exists()


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("own", [True, False])
def test_quickstart_with_caddy_stopped_rewrites_only_its_own_file(name, own, tmp_path):
    # Было: без запущенного caddy файл в $CADDY_DIR перезаписывался, даже чужой
    text = OLD_CADDY + ("" if own else "  whoami:\n    image: traefik/whoami\n")
    c = _caddy_dir(tmp_path, text)
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"KERVAX_CADDY_DIR": c.as_posix(), "NO_CADDY": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    if own:
        assert "image: local/kervax-caddy-docker-proxy:" in (c / "compose.yml").read_text()
        assert _caddy_rebuilt(c, log)
    else:
        assert (c / "compose.yml").read_text() == text and f"@{c.as_posix()}" not in log
        assert ("WARNING: caddy-docker-proxy" in r.stdout) or ("ВНИМАНИЕ: caddy-docker-proxy" in r.stdout)
    assert not (c / "compose.yml.new").exists()


def _migrations(d: Path, revs: list[str]) -> None:
    v = d / "backend" / "alembic" / "versions"
    v.mkdir(parents=True, exist_ok=True)
    prev = "None"
    for rev in revs:
        (v / f"{rev}_step.py").write_text(f'"""step"""\nrevision = "{rev}"\ndown_revision = {prev}\n')
        prev = f'"{rev}"'


def _dumps(d: Path) -> list[str]:
    return sorted(p.name for p in (d / "pre-upgrade").glob("pre-upgrade-*.dump"))


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_dumps_the_database_before_an_upgrade(name, tmp_path):
    db = {"DB_ID": "db-ct-fixture"}
    r, d, log = _quickstart(name, tmp_path, [], tags=["v1.9.9"], env_extra=db)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "pg_dump" not in log  # первая установка: сохранять нечего
    # запуск, оборванный посреди дампа, оставил свой временный файл
    (d / "pre-upgrade").mkdir()
    (d / "pre-upgrade" / ".pre-upgrade.killedrun0").write_text("PGDMP half")
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**db, "DB_REV": "0001"})
    assert r.returncode == 0, r.stdout + r.stderr
    # не в data/, куда пишет контейнер панели: свой каталог 0700
    dump = d / "pre-upgrade" / "pre-upgrade-1.9.9.dump"
    assert dump.read_bytes() == b"PGDMP synthetic dump"
    assert oct(dump.stat().st_mode & 0o777) == "0o600"
    assert oct(dump.parent.stat().st_mode & 0o777) == "0o700" and not list((d / "data").glob("*pre-upgrade*"))
    assert "< pre-upgrade/pre-upgrade-1.9.9.dump" in r.stdout
    # до старта новых образов, пароль только через окружение (заглушка без него дамп не отдает)
    assert "docker exec -e PGPASSWORD db-ct-fixture pg_dump -U kervax -d kervax -Fc" in log
    assert log.index("pg_dump") < log.index("up -d --pull always") and "synthetic00secret00" not in log
    # как вернуться: восстановление и тот же скрипт на прежний выпуск
    assert "pg_restore" in r.stdout and "dropdb" in r.stdout and "--version v1.9.9 --allow-downgrade" in r.stdout
    assert not list((d / "pre-upgrade").glob(".pre-upgrade.*"))
    # тот же выпуск и база на последней миграции файлов - дамп не нужен
    _migrations(d, ["0001", "0002"])
    os.utime(dump, (1, 1))
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**db, "DB_REV": "0002"})
    assert r.returncode == 0 and "pg_dump" not in log, r.stdout + r.stderr
    # тот же выпуск, а миграция впереди (прошлый старт не удался) - дамп с номером миграции
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**db, "DB_REV": "0001"})
    assert r.returncode == 0 and "pg_dump" in log, r.stdout + r.stderr
    assert _dumps(d) == ["pre-upgrade-1.9.9.dump", "pre-upgrade-schema-0001.dump"]
    os.utime(d / "pre-upgrade" / "pre-upgrade-schema-0001.dump", (2, 2))
    # чужое в каталоге не удаляется: ссылка (и то, куда она ведет) и имя с переводом строки
    target = tmp_path / "elsewhere.dump"
    target.write_text("keep")
    (d / "pre-upgrade" / "pre-upgrade-link.dump").symlink_to(target)
    odd = d / "pre-upgrade" / "pre-upgrade-x\npre-upgrade-schema-0001.dump"
    odd.write_text("keep")
    for f in (odd, d / "pre-upgrade" / "pre-upgrade-link.dump"):
        os.utime(f, (0, 0), follow_symlinks=False)
    # третий дамп вытесняет самый старый: хранятся два
    r, d, log = _quickstart(name, tmp_path, ["--version", "1.10.1"], env_extra={**db, "DB_REV": "0002"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert _dumps(d) == sorted(["pre-upgrade-schema-0001.dump", "pre-upgrade-1.10.0.dump",
                                "pre-upgrade-link.dump", odd.name])
    assert target.read_text() == "keep" and odd.read_text() == "keep"


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_stops_when_the_dump_before_an_upgrade_fails(name, tmp_path):
    db = {"DB_ID": "db-ct-fixture", "DB_REV": "0001"}
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    env = (d / ".env").read_bytes()
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**db, "DUMP_FAIL": "1"})
    # ничего не запущено, .env не тронут: повтор снимет тот же дамп
    assert r.returncode == 1 and "--no-dump" in r.stderr
    assert " up -d" not in log and (d / ".env").read_bytes() == env
    assert not list((d / "pre-upgrade").glob("pre-upgrade-*")) and not list((d / "pre-upgrade").glob(".pre-upgrade.*"))
    # файлы уже на новом теге, контейнеры прежние - так и сказано
    assert "v1.10.0" in r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra=db)
    assert r.returncode == 0 and _dumps(d) == ["pre-upgrade-1.9.9.dump"], r.stdout + r.stderr
    # --no-dump - без дампа
    r, d, log = _quickstart(name, tmp_path, ["--version", "1.10.1", "--no-dump"], env_extra=db)
    assert r.returncode == 0 and "pg_dump" not in log, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_refuses_the_dump_without_room_for_it(name, tmp_path):
    db = {"DB_ID": "db-ct-fixture", "DB_REV": "0001"}
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    env = (d / ".env").read_bytes()
    # база больше, чем свободно на файловой системе каталога дампов (размер берется у postgres)
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**db, "DB_SIZE": str(2 ** 62)})
    assert r.returncode == 1 and "--no-dump" in r.stderr and "v1.10.0" in r.stderr
    assert "pg_database_size" in log and "pg_dump" not in log and " up -d" not in log
    assert (d / ".env").read_bytes() == env and not _dumps(d)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_starts_a_stopped_database_for_the_dump(name, tmp_path):
    # Было: остановленная база - и обновление шло без дампа молча
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"DB_START": "1", "DB_REV": "0001"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert "up -d --no-deps db" in log and "docker exec db-started pg_isready" in log
    assert log.index("pg_isready") < log.index("pg_dump") < log.index("up -d --pull always")
    assert _dumps(d) == ["pre-upgrade-1.9.9.dump"]
    assert "no dump before the upgrade" not in r.stdout and "дампа перед обновлением нет" not in r.stdout


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("case", ["no container", "not ready"])
def test_quickstart_warns_loudly_when_the_database_does_not_start(name, case, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    extra = {"no container": {}, "not ready": {"DB_START": "1", "PG_NOT_READY": "1"}}[case]
    r, d, log = _quickstart(name, tmp_path, [], env_extra=extra)
    # обновление идет, но без дампа - и это видно и по ходу, и в итоге
    assert r.returncode == 0, r.stdout + r.stderr
    assert "up -d --no-deps db" in log and "pg_dump" not in log and "up -d --pull always" in log
    said = "no dump before the upgrade" if name == "quickstart.sh" else "дампа перед обновлением нет"
    assert r.stdout.count(said) >= 2 and said in r.stdout[r.stdout.rindex("admin"):]
    if case == "not ready":
        assert log.count("pg_isready") == 60


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_stops_when_compose_cannot_say_whether_the_database_runs(name, tmp_path):
    # Было: ошибка docker compose ps уходила в /dev/null и выглядела как "база не запущена"
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"DB_PS_FAIL": "1", "DB_START": "1"})
    assert r.returncode == 1 and "--no-dump" in r.stderr
    assert " up -d" not in log and not _dumps(d)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("scale,fail,stops", [(True, "", "backend scheduler"), (False, "", "backend"), (False, "1", "backend")],
                         ids=["scale", "usual", "no-list"])
def test_quickstart_way_back_stops_everything_that_writes_to_the_database(name, scale, fail, stops, tmp_path):
    # Было: в режиме масштабирования планировщик оставался запущенным и писал в базу во время
    # dropdb и pg_restore. А имя сервиса, которого нет, compose stop не принимает
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    if scale:
        _set_env(d, "COMPOSE_FILE", "compose.yml:compose.ghcr.yml:compose.scale.yml:compose.ghcr-scale.yml:compose.caddy.yml")
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={"DB_ID": "db-ct-fixture", "DB_REV": "0001", "SERVICES_FAIL": fail})
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"    cd {d.as_posix()} && docker compose stop {stops}\n" in r.stdout


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_dump_through_a_link(name, tmp_path):
    db = {"DB_ID": "db-ct-fixture", "DB_REV": "0001"}
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (d / "pre-upgrade").symlink_to(elsewhere)
    r, d, log = _quickstart(name, tmp_path, [], env_extra=db)
    assert r.returncode == 1 and "pg_dump" not in log and " up -d" not in log
    assert not list(elsewhere.iterdir())


# --- повторный quickstart с измененным определением db ---
# Было: `up -d --pull always` пересоздавал db (новый образ, stop_grace_period, command), не
# останавливая backend и планировщик: Postgres перезапускался под отправкой алерта. Стало, как в
# ops/deploy-remote.sh: образы на месте до остановки, затем стоп backend/scheduler, затем up.
CHANGED_DB = {"DB_ID": "db-ct-fixture", "DB_REV": "0001", "DB_HASH": "new-db-hash", "DB_HASH_RUN": "old-db-hash"}


def _at(log: str, needle: str) -> int:
    return next(i for i, x in enumerate(log.splitlines()) if needle in x)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("build", [False, True])
def test_quickstart_stops_the_services_before_a_changed_db_is_recreated(name, build, tmp_path):
    args = ["--build"] if build else []
    r, d, _ = _quickstart(name, tmp_path, args, tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, args, env_extra=CHANGED_DB)
    assert r.returncode == 0, r.stdout + r.stderr
    stop, up = _at(log, " stop backend"), _at(log, " up -d")
    assert log.splitlines()[stop].split(" stop ", 1)[1].split()[0::2] == ["backend", "@" + d.as_posix()]
    if build:
        # сборка и образ базы - пока панель работает; up без --build: все уже собрано
        assert _at(log, " build") < _at(log, " pull db") < stop < up
        assert "--build" not in log.splitlines()[up] and "[epoch=" in log.splitlines()[up]
    else:
        assert _at(log, " pull") < stop < up and "--pull missing" in log.splitlines()[up]
    said = "database definition changed" if name == "quickstart.sh" else "Определение базы изменилось"
    assert said in r.stdout


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_pull_the_local_db_image_again(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, ["--build"], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, ["--build"], env_extra={**CHANGED_DB, "DB_IMG_LOCAL": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert " pull" not in log and _at(log, " build") < _at(log, " stop backend") < _at(log, " up -d")


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("build", [False, True])
def test_quickstart_leaves_the_panel_running_when_the_images_are_not_pulled(name, build, tmp_path):
    args = ["--build"] if build else []
    r, d, _ = _quickstart(name, tmp_path, args, tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, args, env_extra={**CHANGED_DB, "PULL_FAIL": "1"})
    assert r.returncode == 1 and " pull" in log
    assert " stop " not in log and " up -d" not in log.replace("up -d --no-deps db", "")
    said = "running panel was not stopped" if name == "quickstart.sh" else "работающая панель не остановлена"
    assert said in r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("db", [
    {"DB_ID": "db-ct-fixture", "DB_HASH": "db-hash", "DB_HASH_RUN": "db-hash"},   # то же определение
    {"DB_ID": "db-ct-fixture", "DB_HASH_RUN": "db-hash"},                         # compose без config --hash
    {"DB_HASH": "new-db-hash", "DB_HASH_RUN": "old-db-hash"},                     # db не запущена
], ids=["same", "no-hash", "no-db"])
def test_quickstart_keeps_the_usual_start_when_db_is_unchanged(name, db, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, ["--no-dump"], env_extra=db)
    assert r.returncode == 0, r.stdout + r.stderr
    assert " stop " not in log and "up -d --pull always" in log
    assert " pull" not in log.replace("--pull always", "")


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("build", [False, True])
def test_quickstart_says_the_services_stay_stopped_when_the_start_fails(name, build, tmp_path):
    # Было: после остановки backend упавший up заканчивался "startup failed", и что backend лежит,
    # видно не было
    args = ["--build"] if build else []
    r, d, _ = _quickstart(name, tmp_path, args, tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, args, env_extra={**CHANGED_DB, "UP_FAIL": d.as_posix()})
    assert r.returncode == 1 and _at(log, " stop backend") < _at(log, " up -d")
    said = ("backend, stopped for the database recreation, stay stopped" if name == "quickstart.sh"
            else "backend, остановленные для пересоздания базы, остаются остановленными")
    again = "run this script again" if name == "quickstart.sh" else "запустите этот скрипт снова"
    assert said in r.stderr and again in r.stderr and "logs db" in r.stderr, r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_claim_a_stop_it_did_not_make(name, tmp_path):
    # compose не выдал список сервисов: останавливать нечего, и сказано именно это
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**CHANGED_DB, "SERVICES_FAIL": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert " stop " not in log and "--pull missing" in log
    said = "nothing was stopped" if name == "quickstart.sh" else "ничего не остановлено"
    assert said in r.stdout and "stopping the services" not in r.stdout and "останавливаю сервисы" not in r.stdout


def _start_code(name: str) -> str:
    """Код запуска (шаг 7 до ожидания ответа) без комментариев и текстов сообщений."""
    s = (ROOT / "ops" / name).read_text(encoding="utf-8")
    s = s[s.index("db_changed() {"):s.index('\nsh "$DIR/ops/agent-proxy-peers-setup.sh"', s.index("db_changed() {"))]
    s = "\n".join(x for x in s.splitlines() if not x.lstrip().startswith("#"))
    s = re.sub(r'(die|say|echo) "[^"]*"', r'\1 MSG', s)
    return re.sub(r"[ \t]+", " ", s)


def test_both_quickstarts_start_the_panel_the_same_way():
    assert _start_code("quickstart.sh") == _start_code("quickstart-ru.sh")
    assert "stop_db_clients" in _start_code("quickstart.sh")


# --- обновление стоящей панели: режим, список адресов, чужой каталог, сеть caddy, .env ---


def _set_env(d: Path, key: str, value: str) -> None:
    rows = [x for x in (d / ".env").read_text().splitlines() if not x.startswith(key + "=")]
    (d / ".env").write_text("\n".join([*rows, f"{key}={value}"]) + "\n")


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("before,args,after", [
    # Было: набор писался заново, и режим масштабирования и свои файлы пропадали при обновлении
    ("compose.yml:compose.scale.yml:compose.ghcr.yml:compose.ghcr-scale.yml:compose.caddy.yml", [],
     "compose.yml:compose.ghcr.yml:compose.scale.yml:compose.ghcr-scale.yml:compose.caddy.yml"),
    ("compose.yml:compose.ghcr.yml:compose.caddy.yml:/etc/kervax/mine.yml", [],
     "compose.yml:compose.ghcr.yml:compose.caddy.yml:/etc/kervax/mine.yml"),
    ("compose.yml:compose.ghcr.yml:mine.yml:compose.caddy.yml:compose.localca.yml", [],
     "compose.yml:compose.ghcr.yml:mine.yml:compose.caddy.yml:compose.localca.yml"),
    ('"compose.yml:compose.scale.yml:compose.caddy.yml"', [], "compose.yml:compose.scale.yml:compose.caddy.yml"),
    ("compose.yml:compose.scale.yml:compose.caddy.yml", ["--no-build"],
     "compose.yml:compose.ghcr.yml:compose.scale.yml:compose.ghcr-scale.yml:compose.caddy.yml"),
    ("compose.yml:compose.ghcr.yml:compose.scale.yml:compose.ghcr-scale.yml:compose.caddy.yml:mine.yml", ["--build"],
     "compose.yml:compose.scale.yml:compose.caddy.yml:mine.yml"),
])
def test_quickstart_upgrade_keeps_the_overlays_of_the_panel(name, before, args, after, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    assert r.returncode == 0, r.stdout + r.stderr
    _set_env(d, "COMPOSE_FILE", before)
    r, d, log = _quickstart(name, tmp_path, args)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "COMPOSE_FILE") == ["COMPOSE_FILE=" + after]
    up = next(x for x in log.splitlines() if " up -d" in x and "compose.yml" in x)
    assert "-f " + " -f ".join(after.split(":")) + " up -d" in re.sub(" +", " ", up)
    # и во второй раз набор тот же
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0 and _env_lines(d, "COMPOSE_FILE") == ["COMPOSE_FILE=" + after], r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("value", ["compose.yml:my file.yml", "compose.yml:$X.yml", "compose.yml:a;id>proof"])
def test_quickstart_stops_on_overlays_it_cannot_pass_on(name, value, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    _set_env(d, "COMPOSE_FILE", value)
    before = (d / ".env").read_bytes()
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 1 and "COMPOSE_FILE" in r.stderr and " up -d" not in log.replace("--build", "")
    assert (d / ".env").read_bytes() == before and not list(tmp_path.rglob("proof"))


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_removes_a_scheduler_left_from_scale_mode(name, tmp_path):
    # Было: контейнер, которого нет в файлах, жил на старом коде и держал блокировку планировщика
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    ours = {"DB_ID": "db-ct-fixture", "OLD_SCHEDULER": '["python","-m","app.scheduler_run"]'}
    r, d, log = _quickstart(name, tmp_path, [], env_extra=ours)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _at(log, " up -d --pull always") < _at(log, "docker stop -t 60 old-scheduler") < _at(log, "docker rm old-scheduler")
    assert "compose.scale.yml" in r.stdout and "remove-orphans" not in log
    # чужой контейнер с таким именем сервиса остается
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**ours, "OLD_SCHEDULER": '["cron","-f"]'})
    assert r.returncode == 0 and "docker rm" not in log and "docker stop" not in log, r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_allow_ips_replaces_the_list_of_an_installed_panel(name, tmp_path):
    # Было: --allow-ips у стоящей панели молча не действовал, а в итоге печаталось, что действует
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", "203.0.113.10"])
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, ["--allow-ips", "198.51.100.0/24"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_ALLOW_IPS") == ["KERVAX_ALLOW_IPS=198.51.100.0/24"]
    assert "203.0.113.10" in r.stdout    # прежнее значение видно, его можно вернуть
    # без ключа действует и называется список из .env
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_ALLOW_IPS") == ["KERVAX_ALLOW_IPS=198.51.100.0/24"]
    opened = "open to the whole internet" if name == "quickstart.sh" else "открыта всему интернету"
    assert "198.51.100.0/24" in r.stdout and opened not in r.stdout
    # проверка https идет по пути агентов: его список адресов не закрывает
    assert "/api/agent/install.sh" in log and "/api/health" not in log.replace("localhost:8000/api/health", "")
    _set_env(d, "KERVAX_ALLOW_IPS", "")
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0 and opened in r.stdout, r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_allow_ips_is_not_written_when_the_dump_fails(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    before = (d / ".env").read_bytes()
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", "203.0.113.10"],
                          env_extra={"DB_ID": "db-ct-fixture", "DB_REV": "0001", "DUMP_FAIL": "1"})
    assert r.returncode == 1 and (d / ".env").read_bytes() == before


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("ssh,ips,warned", [
    ("203.0.113.10", "198.51.100.7", True), ("203.0.113.10", "203.0.113.0/28", False),
    ("203.0.113.10", "203.0.113.10", False), ("203.0.113.10", "203.0.113.64/26 2001:db8::/32", True),
    ("::ffff:203.0.113.10", "203.0.113.10/32", False), ("2001:db8::5", "203.0.113.10", True),
    ("2001:db8::5", "2001:db8::/32", False), ("203.0.113.10", "0.0.0.0/0", False), ("", "198.51.100.7", False),
])
def test_quickstart_warns_when_the_list_leaves_out_who_runs_it(name, ssh, ips, warned, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", ips],
                          env_extra={"SSH_CONNECTION": f"{ssh} 50000 192.0.2.10 22" if ssh else ""})
    assert r.returncode == 0, r.stdout + r.stderr
    said = "you are connected from" if name == "quickstart.sh" else "вы подключены с"
    assert (said in r.stdout) == warned, r.stdout
    if warned:
        assert f'--allow-ips "{ips} {ssh}"' in r.stdout


BAD_IPS = ["192.0.2.0/99", "192.0.2", "192.0.2.256", "192.0.2.4.5", "10.0.0.04", "192.0.2.4/08", "192.0.2.4/", "192.0.2.4/24/24", "/24",
           "203.0.113.10,198.51.100.7", "203.0.113.10,", ",", "192.0.2.4/33", "2001:db8::1/129", "1::2::3", ":::1", "12345::1",
           "1:2:3:4:5:6:7", "1:2:3:4:5:6:7::8", "::ffff:192.0.2.256", "::ffff:192.0.2", "2001:db8::/064", "1:", "office"]
GOOD_IPS = ["203.0.113.10", "0.0.0.0/0 ::/0", "198.51.100.0/24", "203.0.113.10/32", "::1", "2001:DB8::a/128", "1:2:3:4:5:6:7::",
            "::2:3:4:5:6:7:8", "1:2:3:4:5:6:7:8", "::ffff:203.0.113.10", "::ffff:203.0.113.10/120", "1:2:3:4:5:6:192.0.2.4"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_refuses_a_wrong_address_before_any_change(name, tmp_path):
    # Было: проверялся только набор символов. 192.0.2.0/99 попадал в .env, и caddy отвергал весь конфиг:
    # не открывались ни панель, ни (после его перезапуска) соседние сайты, а код выхода был 0
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", "203.0.113.10"])
    assert r.returncode == 0, r.stdout + r.stderr
    before = (d / ".env").read_bytes()
    for bad in [*BAD_IPS, "private_ranges", "203.0.113.10\n198.51.100.7", "$(id)"]:
        for ips in (bad, f"198.51.100.7 {bad}"):
            r, d, log = _quickstart(name, tmp_path, ["--allow-ips", ips])
            assert r.returncode == 1 and bad in r.stderr, (ips, r.stdout, r.stderr)
            assert "docker" not in log and "git" not in log and (d / ".env").read_bytes() == before, ips


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_refuses_a_wrong_list_of_env_and_repairs_it(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    for bad in BAD_IPS:
        for line in (bad, f'"203.0.113.10 {bad}"', f"{bad}   # office"):
            _set_env(d, "KERVAX_ALLOW_IPS", line)
            before = (d / ".env").read_bytes()
            r, d, log = _quickstart(name, tmp_path, [])
            assert r.returncode == 1 and f"{bad} \n" in r.stderr and "--allow-ips" in r.stderr, (line, r.stderr)
            assert "git clone" not in log and " up " not in log and "pull" not in log, line
            assert (d / ".env").read_bytes() == before, line
    for ips, want in (("  198.51.100.7   198.51.100.0/24 ", "198.51.100.7 198.51.100.0/24"), ("", ""), (" ", "")):
        _set_env(d, "KERVAX_ALLOW_IPS", "192.0.2.0/99")
        r, d, log = _quickstart(name, tmp_path, ["--allow-ips", ips])
        assert r.returncode == 0 and " up -d" in log, r.stdout + r.stderr
        assert _env_lines(d, "KERVAX_ALLOW_IPS") == ["KERVAX_ALLOW_IPS=" + want]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_takes_every_list_caddy_takes(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    for ips in GOOD_IPS:
        r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", ips])
        assert r.returncode == 0 and _env_lines(d, "KERVAX_ALLOW_IPS") == ["KERVAX_ALLOW_IPS=" + ips], (ips, r.stderr)
    # в .env руками можно и то, чего ключ не берет, но понимает caddy или подставит compose
    for line in ("private_ranges 203.0.113.10", "${OFFICE_IPS} 203.0.113.10", "fe80::1%eth0", "'203.0.113.10' # office", ""):
        _set_env(d, "KERVAX_ALLOW_IPS", line)
        r, d, _ = _quickstart(name, tmp_path, [])
        assert r.returncode == 0 and _env_lines(d, "KERVAX_ALLOW_IPS") == ["KERVAX_ALLOW_IPS=" + line], (line, r.stderr)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("answer", [
    '{"level":"info","ts":1.5,"msg":"using config from stdin"}\nError: %s',
    '{"level":"info","ts":1.5,"msg":"using config from stdin"}\n{"level":"error","ts":1.5,"msg":"%s"}',    # caddy 2.11.9
])
def test_quickstart_asks_caddy_about_the_labels_before_the_start(name, answer, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", "203.0.113.10"])
    why = {"CADDY_WHY": answer % "adapting config using caddyfile: parsing key: port 99999 is out of range"}
    before = (d / ".env").read_bytes()
    r, d, log = _quickstart(name, tmp_path, ["--allow-ips", "198.51.100.7"], env_extra=why)
    assert r.returncode == 1 and "port 99999 is out of range" in r.stderr, r.stdout + r.stderr
    assert "asked: panel.example.test {" in log and "::1/128  198.51.100.7" in log, log
    assert " up " not in log and " pull" not in log and (d / ".env").read_bytes() == before
    # ошибка по ходу проверки, которую caddy все же принял, и caddy, которого так спросить нельзя, ничего не останавливают
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"CADDY_WHY": why["CADDY_WHY"] + "\nValid configuration"})
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**why, "NO_VALIDATE": "1"})
    assert r.returncode == 0 and " up -d" in log, r.stdout + r.stderr


CADDY_OK = '{"level":"info","msg":"Successfully configured","server":"localhost"}'
CADDY_BAD = ('{"level":"error","msg":"Failed to send configuration to","server":"localhost","error":"loading new config: '
             "module name 'remote_ip': provision http.matchers.remote_ip: parsing CIDR expression '192.0.2.0/99': prefix length out of range\"}")
CADDY_THROWN = ('{"level":"info","msg":"Process Caddyfile","logs":"[ERROR]  Removing invalid block: parsing key: port 99999 '
                'is out of range\\nDOMAIN {\\n\\treverse_proxy 192.0.2.5:8080\\n}\\n\\n"}')


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("log_lines,code,rc,said", [
    ([CADDY_OK, CADDY_BAD], "000", 1, "192.0.2.0/99': prefix length out of range"),
    ([CADDY_BAD, CADDY_OK], "000", 0, ""),            # уже исправлено, сертификат еще выпускается
    ([CADDY_OK], "000", 0, ""),
    ([], "000", 0, ""),
    ([CADDY_OK, CADDY_BAD], "200", 0, "192.0.2.0/99': prefix length out of range"),    # панель открылась: предупреждение
    ([CADDY_THROWN.replace("DOMAIN", "panel.example.test"), CADDY_OK], "000", 1, "port 99999 is out of range\n"),
    ([CADDY_THROWN.replace("DOMAIN", "other.example.test"), CADDY_OK], "000", 0, ""),
])
def test_quickstart_fails_when_caddy_refused_the_configuration(name, log_lines, code, rc, said, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={"CADDY_LOG": "\n".join(log_lines), "HTTPS_CODE": code})
    assert r.returncode == rc, r.stdout + r.stderr
    assert said in r.stdout and ("refused" in r.stdout or "отверг" in r.stdout) == bool(said), r.stdout
    waits = "takes up to a minute" if name == "quickstart.sh" else "до минуты"
    assert (waits in r.stdout) == (code == "000" and rc == 0), r.stdout
    assert _env_lines(d, "KERVAX_ADMIN_PASSWORD")[0].split("=", 1)[1] in r.stdout    # пароль первой установки не теряется


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_stops_without_the_docker_network_of_env(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    _set_env(d, "KERVAX_CADDY_NETWORK", "wbe")
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"NO_NET": "wbe"})
    assert r.returncode == 1 and "wbe" in r.stderr and "git" not in log.replace("git ls-remote", ""), r.stderr
    assert " up " not in log


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_change_the_domain_of_an_installed_panel(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    r, d, log = _quickstart(name, tmp_path, ["--domain", "other.example.test"])
    assert r.returncode == 1 and "panel.example.test" in r.stderr and " up -d" not in log
    assert _env_lines(d, "KERVAX_DOMAIN") == ["KERVAX_DOMAIN=panel.example.test"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_stops_when_the_project_runs_from_another_directory(name, tmp_path):
    # Было: --dir /srv/kervax забирал контейнеры работающей /opt/kervax и поднимал пустую панель
    old = tmp_path / "old" / "kervax"
    old.mkdir(parents=True)
    (old / ".env").write_text("X=1\n")
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"PROJECT_DIRS": f"{old.as_posix()}\n"})
    assert r.returncode == 1 and old.as_posix() in r.stderr and "docker compose down" in r.stderr
    assert not d.exists() and " up -d" not in log and "network create" not in log and "clone" not in log
    # свои контейнеры - обычное обновление, в том числе через ссылку на каталог
    r, d, log = _quickstart(name, tmp_path, [], tags=["v1.9.9"], env_extra={"PROJECT_DIRS": f"{d.as_posix()}\n"})
    assert r.returncode == 0, r.stdout + r.stderr
    link = tmp_path / "link"
    link.symlink_to(d.parent)
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"PROJECT_DIRS": f"{link.as_posix()}/kervax\n"})
    assert r.returncode == 0, r.stdout + r.stderr
    # каталог перенесли сюда целиком: старого больше нет, контейнеры - этой панели
    (old / ".env").unlink()
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"PROJECT_DIRS": f"{old.as_posix()}\n"})
    assert r.returncode == 0, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("env,nets,want", [
    ("CADDY_INGRESS_NETWORKS=web", "web docker-api", "web"),
    ("CADDY_INGRESS_NETWORKS=web,caddy", "web caddy", "caddy"),
    ("", "web ", "web"),
    ("", "caddy web ", "caddy"),
    ("", "web other ", None),
    ("", "host ", None),
])
def test_quickstart_joins_the_network_of_someone_elses_caddy(name, env, nets, want, tmp_path):
    # Было: панель всегда входила в сеть caddy, а caddy из другой сети ее не видел
    extra = {"CADDY_WD": "/srv/proxy", "CADDY_ENV": env, "CADDY_NETS": nets}
    r, d, _ = _quickstart(name, tmp_path, [], env_extra=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_CADDY_NETWORK") == ["KERVAX_CADDY_NETWORK=" + (want or "caddy")]
    gw = "192.0.2.9" if want == "web" else "192.0.2.1"
    assert _env_lines(d, "KERVAX_PROXY_GATEWAY") == ["KERVAX_PROXY_GATEWAY=" + gw]
    said = "could not tell which docker network" if name == "quickstart.sh" else "не удалось понять, в какой сети"
    assert (said in r.stdout) == (want is None)
    # своя сеть в .env важнее догадки
    _set_env(d, "KERVAX_CADDY_NETWORK", "web")
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={**extra, "CADDY_ENV": "CADDY_INGRESS_NETWORKS=third"})
    assert r.returncode == 0 and _env_lines(d, "KERVAX_CADDY_NETWORK") == ["KERVAX_CADDY_NETWORK=web"], r.stderr
    assert _env_lines(d, "KERVAX_PROXY_GATEWAY") == ["KERVAX_PROXY_GATEWAY=192.0.2.9"]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("args", [[], ["--allow-ips", "203.0.113.10"]])
def test_quickstart_does_not_call_an_unreachable_panel_ready(name, args, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, args, env_extra={"HTTPS_CODE": "503"})
    assert r.returncode == 0, r.stdout + r.stderr
    ready = "The panel is ready" if name == "quickstart.sh" else "Панель готова"
    assert ready not in r.stdout and "503" in r.stdout
    # подсказка - команда, которая работает: сервиса caddy в файлах панели нет
    assert "docker logs caddy-ct --tail=50" in r.stdout and "logs caddy --tail" not in r.stdout


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_needs_amd64_before_it_downloads_anything(name, tmp_path):
    _quickstart(name, tmp_path, ["--no-such-flag"])    # только ради заглушек в bin/
    _stub(tmp_path / "bin", "uname", "echo aarch64\n")
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 1 and "amd64" in r.stderr and "aarch64" in r.stderr
    assert log == "" and not d.exists()
    # сборка из исходников не запрещена, и собранная так панель обновляется
    for args in (["--build"], []):
        r, d, log = _quickstart(name, tmp_path, args)
        assert r.returncode == 0, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("at", ["KERVAX_JWT_SECRET", "KERVAX_ALLOW_IPS"])
def test_quickstart_cut_short_leaves_no_half_written_env(name, at, tmp_path):
    # Было: .env заполнялся на месте; обрыв оставлял пустые секреты, и повтор принимал файл за готовый
    _quickstart(name, tmp_path, ["--no-such-flag"])    # только ради заглушек в bin/
    b = tmp_path / "bin"
    awk = shutil.which("awk")
    _stub(b, "awk", f'[ "$K" != "{at}" ] || {{ printf "KERVAX_"; exit 2; }}\nexec "{awk}" "$@"\n')
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 1 and at in r.stderr and not (d / ".env").exists() and " up -d --pull" not in log
    (b / "awk").unlink()
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [p.name for p in d.glob(".env.*") if p.name != ".env.example"]
    assert "" not in [_env_lines(d, k)[0].split("=", 1)[1]
                      for k in ("KERVAX_JWT_SECRET", "KERVAX_ADMIN_PASSWORD", "KERVAX_DB_PASSWORD")]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("key", ["COMPOSE_FILE", "KERVAX_VERSION"])
def test_quickstart_keeps_env_whole_when_it_cannot_be_rewritten(name, key, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    before = (d / ".env").read_text().splitlines()
    awk = shutil.which("awk")
    # полный диск: записана часть файла, а awk этого не заметил
    _stub(tmp_path / "bin", "awk", f'[ "$K" != "{key}" ] || {{ echo cut; exit 0; }}\nexec "{awk}" "$@"\n')
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 1 and key in r.stderr and " up -d --pull" not in log
    after = (d / ".env").read_text().splitlines()
    assert [x for x in after if not x.startswith("COMPOSE_FILE=")] == [x for x in before if not x.startswith("COMPOSE_FILE=")]
    assert not (d / ".env.new").exists()


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("key", ["KERVAX_JWT_SECRET", "KERVAX_ADMIN_PASSWORD", "KERVAX_DB_PASSWORD"])
@pytest.mark.parametrize("value", ["", '""'])
def test_quickstart_stops_on_an_env_with_an_empty_secret(name, key, value, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    _set_env(d, key, value)
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 1 and key in r.stderr and " up -d" not in log and "checkout" not in log


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("mode,after", [(0o644, "0o640"), (0o640, "0o640"), (0o600, "0o600")])
def test_quickstart_closes_an_env_everyone_can_read(name, mode, after, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    (d / ".env").chmod(mode)
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0 and oct((d / ".env").stat().st_mode & 0o777) == after, r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_rebuilds_its_caddy_once_a_week(name, tmp_path):
    # Было: слой apk upgrade брался из кэша, и caddy не получал исправлений Alpine до смены файла
    c = _caddy_dir(tmp_path, OLD_CADDY)
    extra = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix()}
    r, d, log = _quickstart(name, tmp_path, [], env_extra=extra)
    assert r.returncode == 0 and _caddy_rebuilt(c, log), r.stderr
    text = (c / "compose.yml").read_text()
    r, d, log = _quickstart(name, tmp_path, [], env_extra=extra)
    assert r.returncode == 0 and _caddy_up(c, "--no-build") in log and "compose.yml.new build" not in log, r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**extra, "CADDY_WEEK": "2026-01"})
    assert r.returncode == 0 and _caddy_rebuilt(c, log), r.stderr
    assert (c / "compose.yml").read_text() == text and not list(c.glob("compose.yml.*"))


# --- quickstart: чужая база, домен, шлюз, панель без caddy (ревью 24.12.2026) ---


def _pg(ct: str, project: str, wd: Path | str, src: Path | str, pid: int = 0, dst: str = "/var/lib/postgresql", env: str = "PGDATA=/x"):
    return f'/{ct}|{pid}|{project}|{wd}|{src}|{dst}|["PATH=/bin","{env}"]'


def _stopped_before_changes(r, d: Path, log: str, before: bytes) -> None:
    assert r.returncode == 1 and not re.search(r"docker compose .*\b(up|pull|build|stop)\b", log), r.stdout + r.stderr
    assert "docker network create" not in log and "git" not in log and (d / ".env").read_bytes() == before


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_start_a_second_database_on_the_same_files(name, tmp_path):
    # Было: каталог переименовали без down или указали через symlink - имя проекта другое, контейнеры не
    # находятся, и на том же каталоге поднимался второй PostgreSQL. Данные терялись, код выхода 0
    r, d, _ = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr
    pg = d / "data" / "postgres"
    pg.mkdir(parents=True)
    before = (d / ".env").read_bytes()
    # symlink: контейнер (и остановленный: его поднимет перезагрузка) запущен из настоящего каталога
    link = tmp_path / "mypanel"
    link.symlink_to(d)
    mounts = _pg("kervax-db-1", "kervax", d, pg)
    r, _, log = _quickstart(name, tmp_path, [], env_extra={"MOUNTS": mounts}, where=link)
    _stopped_before_changes(r, d, log, before)
    assert "kervax-db-1" in r.stderr and f"--dir {d}" in r.stderr and " down" not in r.stderr
    # тот же путь, но проект назван иначе (docker compose -p): совет --dir ходил бы по кругу
    r, _, log = _quickstart(name, tmp_path, [], env_extra={"MOUNTS": _pg("panel-db-1", "panel", d, pg)})
    _stopped_before_changes(r, d, log, before)
    assert "COMPOSE_PROJECT_NAME=panel" in r.stderr and "--dir" not in r.stderr
    # mv: прежнего пути уже нет, работающий контейнер видит каталог через /proc/PID/root
    moved = tmp_path / "opt" / "renamed"
    d.rename(moved)
    mounts = _pg("kervax-db-1", "kervax", d, pg, pid=os.getpid(), dst=str(moved / "data" / "postgres"))
    r, _, log = _quickstart(name, tmp_path, [], env_extra={"MOUNTS": mounts}, where=moved)
    _stopped_before_changes(r, moved, log, before)
    assert "docker compose -p kervax down" in r.stderr and "kervax-db-1" in r.stderr
    # не мешают: свой контейнер, база другого каталога, бэкап того же каталога (не PostgreSQL)
    other = tmp_path / "other"
    other.mkdir()
    fine = [_pg("renamed-db-1", "renamed", moved, moved / "data" / "postgres"), _pg("x-db-1", "x", other, other),
            _pg("backup", "backup", other, moved / "data" / "postgres", env="CRON=1")]
    r, _, log = _quickstart(name, tmp_path, [], env_extra={"MOUNTS": "\n".join(fine)}, where=moved)
    assert r.returncode == 0 and " up -d" in log, r.stdout + r.stderr


def _site(ct: str, project: str, domain: str, panel: bool, running: str = "true", key: str = "caddy"):
    head = f"/{ct}|{running}|{project}|/srv/{project}|"
    return "\n".join([f"{head}{key}|{domain}", *([f"{head}caddy.handle_1.@denied.not.remote_ip|::1/128"] if panel else [])])


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_share_a_domain_with_another_project(name, tmp_path):
    # Было: вторая панель брала домен первой, caddy делил запросы, и каждый второй вход получал 401
    mine = "panel.example.test"
    for site in (_site("kervax-frontend-1", "kervax1", mine, True), _site("web", "shop", f"a.example.test, https://{mine}:443", False),
                 _site("web", "shop", mine.upper(), False, key="caddy_1"), _site("web", "", mine, False)):
        r, d, log = _quickstart(name, tmp_path, [], env_extra={"LABELS": site})
        assert r.returncode == 1 and "--domain" in r.stderr and mine in r.stderr, (site, r.stdout + r.stderr)
        assert not d.exists() and " up " not in log and "git clone" not in log
    # другое имя, другой порт, остановленный чужой сайт и свой проект не мешают
    fine = "\n".join([_site("a", "a", f"x.{mine}", True), _site("b", "b", f"{mine}:8443", False), _site("c", "c", mine, False, "false"),
                      _site("kervax-frontend-1", "kervax", mine, True), _site("e", "e", f"http://{mine}", False)])
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"LABELS": fine})
    assert r.returncode == 0, r.stdout + r.stderr
    # стоящей панели мешает другой Kervax (и остановленный), но не свой контейнер с путем на том же сайте
    before = (d / ".env").read_bytes()
    for running in ("true", "false"):
        r, d, log = _quickstart(name, tmp_path, [], env_extra={"LABELS": _site("old-frontend-1", "old", mine, True, running)})
        _stopped_before_changes(r, d, log, before)
        assert "docker compose -p old down" in r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"LABELS": _site("grafana", "mon", mine, False)})
    assert r.returncode == 0, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_keeps_local_ca_for_one_panel_of_a_caddy(name, tmp_path):
    # Было: вторая панель с --local-ca забирала default_sni, и первая отдавала по IP чужой сертификат
    def sni(project: str, running: str = "true") -> str:
        return _site("one-frontend-1", project, "192.0.2.10", True, running) + (
            f"\n/one-frontend-1|{running}|{project}|/srv/{project}|caddy_99.default_sni|192.0.2.10")
    for running in ("true", "false"):
        r, d, log = _quickstart(name, tmp_path, ["--local-ca"], env_extra={"LABELS": sni("one", running)})
        assert r.returncode == 1 and "one-frontend-1" in r.stderr and "default_sni" in r.stderr, r.stdout + r.stderr
        assert "docker compose -p one down" in r.stderr
        assert not d.exists() and " up " not in log and "network create" not in log and "git clone" not in log
    # панели с публичным доменом чужой default_sni не мешает, свой - никому
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={"LABELS": sni("one")})
    assert r.returncode == 0 and "default_sni" not in r.stdout, r.stdout + r.stderr
    before = (d / ".env").read_bytes()
    r, d, log = _quickstart(name, tmp_path, ["--local-ca"], env_extra={"LABELS": sni("one")})
    _stopped_before_changes(r, d, log, before)
    r, d, _ = _quickstart(name, tmp_path, ["--local-ca"], env_extra={"LABELS": sni("kervax")})
    assert r.returncode == 0 and "default_sni" not in r.stdout, r.stdout + r.stderr
    # обе уже стоят с --local-ca: обновление идет, но о соседе сказано
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"LABELS": sni("one")})
    assert r.returncode == 0 and " up -d" in log and "default_sni" in r.stdout and "one-frontend-1" in r.stdout, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_hint_for_a_second_panel_names_a_domain(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [])
    other = tmp_path / "srv" / "kervax"
    r, _, _ = _quickstart(name, tmp_path, [], env_extra={"PROJECT_DIRS": f"{d.as_posix()}\n"}, where=other)
    assert r.returncode == 1 and f"--dir {other}2 --domain " in r.stderr and "--local-ca" in r.stderr, r.stderr
    # контейнер проекта без метки каталога (docker ps печатает пустую строку) не дает пустых путей в подсказке
    r, _, _ = _quickstart(name, tmp_path, [], env_extra={"PROJECT_DIRS": f"\n{d.as_posix()}\n"}, where=other)
    assert r.returncode == 1 and f"--dir {d}" in r.stderr and "mv  " not in r.stderr, r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("ipv6,ips,open_", [("false", "0.0.0.0 :: 0.0.0.0 :: ", True), ("false", "0.0.0.0 0.0.0.0 ", False), ("true", "0.0.0.0 :: ", False)])
def test_quickstart_keeps_a_shared_gateway_out_of_the_allow_list(name, ipv6, ips, open_, tmp_path):
    # Было: в сети чужого caddy без IPv6 все IPv6-клиенты приходят со шлюза, а quickstart сам вписывал его в список
    env = {"NET_IPV6": ipv6, "HOST_IPS": ips, "CADDY_WD": "/srv/proxy"}
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", "203.0.113.10"], env_extra=env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_PROXY_GATEWAY") == ["KERVAX_PROXY_GATEWAY=" + ("" if open_ else "192.0.2.1")]
    assert _env_lines(d, "KERVAX_SHARED_GATEWAY") == (["KERVAX_SHARED_GATEWAY=192.0.2.1"] if open_ else [])
    summary = r.stdout[r.stdout.index("═══"):]
    assert ("IPv6" in summary) == open_, summary
    # после пересоздания сети с IPv6 все возвращается
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={**env, "NET_IPV6": "true"})
    assert _env_lines(d, "KERVAX_PROXY_GATEWAY") == ["KERVAX_PROXY_GATEWAY=192.0.2.1"]
    assert _env_lines(d, "KERVAX_SHARED_GATEWAY") == (["KERVAX_SHARED_GATEWAY="] if open_ else [])


def test_backend_is_told_the_gateway_that_is_out_of_the_list():
    # бэкенд должен знать такой шлюз и вне списка caddy: иначе он принял бы его за адрес клиента
    s = (ROOT / "compose.caddy.yml").read_text(encoding="utf-8")
    assert "KERVAX_PROXY_GATEWAY: ${KERVAX_SHARED_GATEWAY:-${KERVAX_PROXY_GATEWAY:-}}\n" in s
    assert "KERVAX_SHARED_GATEWAY" not in next(x for x in s.splitlines() if "@denied.not.remote_ip:" in x)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_does_not_put_caddy_before_a_panel_without_it(name, tmp_path):
    # Было: панель за своим прокси получала compose.caddy.yml: caddy занимал 80/443, а ее порт пропадал
    r, d, _ = _quickstart(name, tmp_path, [])
    for files, bind in (("compose.yml:compose.ghcr.yml", "0.0.0.0:8080"), ('"compose.yml:compose.ghcr.yml"  # own nginx', "127.0.0.1:8080"),
                        ("", "0.0.0.0:8080"), ("", "8080")):
        _set_env(d, "COMPOSE_FILE", files)
        _set_env(d, "KERVAX_BIND", bind)
        before = (d / ".env").read_bytes()
        r, d, log = _quickstart(name, tmp_path, [], env_extra={"PORT_CT": "my-nginx", "NO_CADDY": "1"})
        _stopped_before_changes(r, d, log, before)
        assert "compose.caddy.yml" in r.stderr and bind in r.stderr and "docs/install" in r.stderr
    # установка старше COMPOSE_FILE: строки нет, порт прежний - обновляется
    (d / ".env").write_text("".join(x + "\n" for x in (d / ".env").read_text().splitlines() if not x.startswith("COMPOSE_FILE=")))
    _set_env(d, "KERVAX_BIND", "127.0.0.1:8080")
    r, d, log = _quickstart(name, tmp_path, [])
    assert r.returncode == 0, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("note", [" # note", "  # note", "\t#note", "   "])
def test_quickstart_reads_compose_file_with_a_note(name, note, tmp_path):
    # Было: два пробела перед # - остановка, когда файлы уже на новом теге
    want = "compose.yml:compose.ghcr.yml:compose.caddy.yml:mine.yml"
    r, d, _ = _quickstart(name, tmp_path, [])
    for value in (f'"{want}"{note}', f"{want}{note}"):
        _set_env(d, "COMPOSE_FILE", value)
        r, d, log = _quickstart(name, tmp_path, [])
        assert r.returncode == 0 and _env_lines(d, "COMPOSE_FILE") == ["COMPOSE_FILE=" + want], r.stdout + r.stderr
    # а негодное значение останавливает до смены файлов
    _set_env(d, "COMPOSE_FILE", "compose.yml:compose.caddy.yml:$(id)")
    before = (d / ".env").read_bytes()
    r, d, log = _quickstart(name, tmp_path, [])
    _stopped_before_changes(r, d, log, before)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_names_the_container_that_holds_the_port(name, tmp_path):
    # Было: чужой контейнер на 80 проверку проходил, а от нашего caddy оставались незапущенные контейнеры
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"PORT_CT": "my-nginx", "NO_CADDY": "1"})
    assert r.returncode == 1 and "my-nginx" in r.stderr and not d.exists()
    assert "network create" not in log and "docker compose" not in log
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"PORT_CT": "caddy-ct"})
    assert r.returncode == 0, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("here,args,holds,caddy", [
    (False, '"/bin/caddy" ["docker-proxy"]', "80 443 ", True),
    (False, '"/sbin/tini" ["--","caddy","docker-proxy","--log"]', "80 443 ", True),
    (False, '"sh" ["-c","exec caddy docker-proxy\\n"]', "80 443 ", True),
    (True, '"/start.sh" []', "80 443 ", True),
    (True, '"/socket-proxy" ["-allowfrom=caddy-docker-proxy"]', "", False),    # посредник к сокету docker из того же каталога
    (True, '"/start.sh" []', "8080 ", False),
    (False, '"/start.sh" []', "80 443 ", False),
])
def test_quickstart_knows_a_caddy_of_your_own_build(name, here, args, holds, caddy, tmp_path):
    # Было: caddy узнавался только по caddy-docker-proxy в имени образа, и панель за своей сборкой не обновлялась
    text = "services:\n  caddy:\n    image: local/caddy-cloudflare:1\n"
    c = _caddy_dir(tmp_path, text)
    env = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix() if here else "/srv/proxy", "PORT_CT": "caddy-ct",
           "CADDY_IMG": "local/caddy-cloudflare:1", "CADDY_ARGS": args, "CADDY_HOLDS": holds}
    r, d, log = _quickstart(name, tmp_path, [], env_extra=env)
    assert (c / "compose.yml").read_text() == text and f"@{c.as_posix()}" not in log
    if not caddy:
        assert r.returncode == 1 and "caddy-ct" in r.stderr and not d.exists(), r.stdout + r.stderr
        return
    assert r.returncode == 0 and "up -d --pull always" in log, r.stdout + r.stderr
    assert ("WARNING: caddy-docker-proxy" in r.stdout) or ("ВНИМАНИЕ: caddy-docker-proxy" in r.stdout)
    assert "asked: panel.example.test {" in log and "docker logs --tail 5000 caddy-ct" in log    # и дальше это caddy


WAITS = ('near-1 app:1|/srv/app||"sh" ["-c","until nc -z docker-proxy 2375; do sleep 1; done; exec app"]')


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("own", [True, False])
def test_quickstart_does_not_take_a_neighbour_for_caddy(name, own, tmp_path):
    # Было: первым совпадал сосед, который ждет хост docker-proxy, и в .env попадала его сеть: панель отвечала 503
    c = _caddy_dir(tmp_path, OLD_CADDY if own else "services: {}\n")
    env = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix() if own else "/srv/proxy", "PORT_CT": "caddy-ct",
           "CADDY_NETS": "caddy ", "NEAR": WAITS}
    for img in ("", "local/caddy-cloudflare:1"):
        r, d, log = _quickstart(name, tmp_path, [], env_extra={**env, "CADDY_IMG": img})
        assert r.returncode == 0, r.stdout + r.stderr
        assert _env_lines(d, "KERVAX_CADDY_NETWORK") == ["KERVAX_CADDY_NETWORK=caddy"] and "appnet" not in r.stdout
        assert "docker logs --tail 5000 caddy-ct" in log and "near-1" not in log
    # образ caddy-docker-proxy важнее команды, даже если такая команда стоит в списке раньше
    r, d, log = _quickstart(name, tmp_path, [], env_extra={
        **env, "NEAR": 'near-1 local/tool:1|/srv/app||"caddy" ["docker-proxy"]'})
    assert r.returncode == 0 and "near-1" not in log, r.stdout + r.stderr


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
@pytest.mark.parametrize("img,args,caddy", [
    ("traefik:v3", '"/entrypoint.sh" ["traefik"]', False),
    ("caddy:2.11-alpine", '"caddy" ["run","--config","/etc/caddy/Caddyfile"]', True),
    ("local/web:1", '"/usr/bin/caddy" ["run"]', True),
])
def test_quickstart_does_not_take_any_proxy_of_the_caddy_directory(name, img, args, caddy, tmp_path):
    # Было: traefik из /srv/caddy на 80/443 принимался за caddy только по каталогу
    c = _caddy_dir(tmp_path, "services: {}\n")
    r, d, log = _quickstart(name, tmp_path, [], env_extra={
        "KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix(), "PORT_CT": "caddy-ct", "CADDY_IMG": img, "CADDY_ARGS": args})
    assert (r.returncode == 0) == caddy, r.stdout + r.stderr
    if not caddy:
        assert "caddy-ct" in r.stderr and not d.exists() and "network create" not in log


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_never_changes_the_network_of_env(name, tmp_path):
    # Было: при caddy этого скрипта сеть из .env менялась на caddy, а compose.override.yml мог велеть ему искать в web
    c = _caddy_dir(tmp_path, OLD_CADDY)
    own = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix()}
    web, home = {"CADDY_ENV": "CADDY_INGRESS_NETWORKS=web"}, {"CADDY_ENV": "CADDY_INGRESS_NETWORKS=caddy"}
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={**own, **home})
    assert r.returncode == 0 and "KERVAX_CADDY_NETWORK" not in r.stdout, r.stdout + r.stderr
    _set_env(d, "KERVAX_CADDY_NETWORK", "web")
    _set_env(d, "KERVAX_PROXY_GATEWAY", "192.0.2.9")
    before = (d / ".env").read_bytes()
    foreign = {"CADDY_WD": "/srv/proxy"}
    for caddy, said in (({**own, **web}, 0), ({**own, **home}, 1), ({**own, "CADDY_NETS": "host "}, 0), ({**foreign, **home}, 1),
                        ({**foreign, "CADDY_NETS": "caddy web "}, 0), ({**foreign, "CADDY_NETS": "host "}, 0)):
        r, d, _ = _quickstart(name, tmp_path, [], env_extra=caddy)
        assert r.returncode == 0 and (d / ".env").read_bytes() == before, r.stdout + r.stderr
        assert r.stdout.count("KERVAX_CADDY_NETWORK=web") == said, (caddy, r.stdout)
        assert not said or f"{d}/.env" in r.stdout and re.search("(looks in|ищет в): caddy\\.", r.stdout), r.stdout
    # и caddy, вписанный при первой установке, тоже остается
    _set_env(d, "KERVAX_CADDY_NETWORK", "caddy")
    _set_env(d, "KERVAX_PROXY_GATEWAY", "192.0.2.1")
    before = (d / ".env").read_bytes()
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={**foreign, **web})
    assert r.returncode == 0 and (d / ".env").read_bytes() == before, r.stdout + r.stderr
    assert r.stdout.count("KERVAX_CADDY_NETWORK=caddy") == 1, r.stdout


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_first_run_takes_the_network_of_a_running_caddy(name, tmp_path):
    c = tmp_path / "srv-caddy"
    env = {"KERVAX_CADDY_DIR": c.as_posix(), "KERVAX_CADDY_NETWORK": "web"}
    # caddy ставил бы сам скрипт, а он ищет только в сети caddy: панель отвечала бы 503
    r, d, log = _quickstart(name, tmp_path, [], env_extra={**env, "NO_CADDY": "1"})
    assert r.returncode == 1 and "KERVAX_CADDY_NETWORK=web" in r.stderr, r.stdout + r.stderr
    assert not d.exists() and not c.exists() and "network create" not in log and " up " not in log
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={**env, "CADDY_WD": "/srv/proxy", "CADDY_ENV": "CADDY_INGRESS_NETWORKS=web"})
    assert r.returncode == 0 and "KERVAX_CADDY_NETWORK=web" not in r.stdout, r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_CADDY_NETWORK") == ["KERVAX_CADDY_NETWORK=web"]
    assert _env_lines(d, "KERVAX_PROXY_GATEWAY") == ["KERVAX_PROXY_GATEWAY=192.0.2.9"]
    # стоящую панель без запущенного caddy это не останавливает
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={**env, "NO_CADDY": "1"})
    assert r.returncode == 0 and _env_lines(d, "KERVAX_CADDY_NETWORK") == ["KERVAX_CADDY_NETWORK=web"], r.stdout + r.stderr


def _path_without(tmp_path: Path, *tools: str) -> str:
    """PATH, в котором заглушки и все программы машины, кроме названных."""
    only = tmp_path / "only"
    only.mkdir()
    for d in ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin"):
        for x in Path(d).glob("*"):
            if x.name not in tools and not os.path.lexists(only / x.name):
                (only / x.name).symlink_to(x)
    for x in tools:
        (tmp_path / "bin" / x).unlink(missing_ok=True)
    return f"{tmp_path / 'bin'}:{only}"


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_says_why_it_stops_without_a_program(name, tmp_path):
    # Было: порт занят, docker еще не стоит - подстановка с кодом 127 обрывала скрипт под set -e без единого слова
    _quickstart(name, tmp_path, ["--help"])
    path = _path_without(tmp_path, "docker", "git", "apt-get")
    r, d, log = _quickstart(name, tmp_path, [], env_extra={"PATH": path, "PORT_CT": "x"})
    assert r.returncode == 1 and re.search("(port|порт) 80 (is taken|занят)", r.stderr), (r.returncode, r.stdout, r.stderr)
    assert "curl" not in log and not d.exists()
    # то же с git там, где его нельзя поставить через apt-get
    shutil.rmtree(tmp_path / "bin")
    shutil.rmtree(tmp_path / "tpl")
    _quickstart(name, tmp_path, ["--help"])
    (tmp_path / "bin" / "git").unlink()
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={"PATH": path})
    assert r.returncode == 1 and "git" in r.stderr and not d.exists(), (r.returncode, r.stdout, r.stderr)


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_keeps_env_a_link(name, tmp_path):
    r, d, _ = _quickstart(name, tmp_path, [], tags=["v1.9.9"])
    real = tmp_path / "secrets.env"
    (d / ".env").rename(real)
    real.chmod(0o640)
    (d / ".env").symlink_to(real)
    r, d, _ = _quickstart(name, tmp_path, ["--allow-ips", "203.0.113.10"])
    assert r.returncode == 0 and (d / ".env").is_symlink(), r.stdout + r.stderr
    assert _env_lines(d, "KERVAX_VERSION") == ["KERVAX_VERSION=1.10.0"] and real.stat().st_mode & 0o777 == 0o640
    assert not [x for x in tmp_path.glob("secrets.env.*")]


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_names_the_dump_after_the_release_that_ran(name, tmp_path):
    # Было: после обрыва в .env уже новый выпуск, и дамп старых данных назывался им же, как и команда отката
    r, d, _ = _quickstart(name, tmp_path, [])
    old = {"DB_ID": "db-ct-fixture", "DB_REV": "0001", "RUN_IMG": "ghcr.io/mihsergeev/kervax-backend:1.9.9"}
    r, d, _ = _quickstart(name, tmp_path, [], env_extra=old)
    assert r.returncode == 0 and [x.name for x in (d / "pre-upgrade").iterdir()] == ["pre-upgrade-1.9.9.dump"], r.stdout + r.stderr
    assert "--version v1.9.9 --allow-downgrade" in r.stdout and "v1.10.0 --allow" not in r.stdout


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_finishes_a_caddy_update_that_was_cut_short(name, tmp_path):
    # Было: kill между сборкой и пересозданием - образ уже этой недели, и caddy оставался на прежнем до следующей
    c = tmp_path / "caddy"
    env = {"KERVAX_CADDY_DIR": c.as_posix(), "CADDY_WD": c.as_posix()}
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={**env, "NO_CADDY": "1"})
    assert r.returncode == 0, r.stdout + r.stderr
    r, d, log = _quickstart(name, tmp_path, [], env_extra=env)
    assert r.returncode == 0 and _caddy_up(c, "--no-build") in log and " build" not in log, log
    # сборка идет из нового файла, пока прежний на месте
    (c / "compose.yml").write_text((c / "compose.yml").read_text().replace("socket-proxy:1.14.0@sha256:"
                                   "fead157c4de4092461267092be49c993c2e6dd296a54c89ed04b8c870016b045", "socket-proxy:1.13.1"))
    r, d, log = _quickstart(name, tmp_path, [], env_extra=env)
    assert r.returncode == 0 and "docker compose -f compose.yml.new build" in log, log
    assert log.index("compose.yml.new build") < log.index(_caddy_up(c, "--no-build"))
    assert not list(c.glob("compose.yml.*"))


@posix
@pytest.mark.parametrize("name", QUICKSTARTS)
def test_quickstart_rate_limit_advice_works(name, tmp_path):
    # Было: совет --domain other.X, а с ним повторный запуск останавливается
    r, d, _ = _quickstart(name, tmp_path, [], env_extra={"CADDY_LOG": '{"msg":"rateLimited"}'})
    assert "KERVAX_DOMAIN" in r.stdout and "KERVAX_PANEL_URL" in r.stdout and "--domain other" not in r.stdout, r.stdout


def _code(name: str) -> list[str]:
    """Код quickstart без комментариев и текстов сообщений."""
    s = (ROOT / "ops" / name).read_text(encoding="utf-8")
    s = "\n".join(x for x in s[s.index("\nset -eu\n"):].splitlines() if not x.lstrip().startswith("#"))
    s = re.sub(r"[ \t]+# .*", "", s)
    s = re.sub(r"""(die|say|echo|dump_warn|BACK=|stay=|IPS_HELP=) ?"(?:[^"\\]|\\.|(?<=C )"\$DIR")*\"""", r"\1 MSG", s)
    s = re.sub(r"""printf '(?:[^']|'"'"')*'""", "printf MSG", s)
    s = re.sub(r"<[^<>]*caddy[^<>]*>", "<caddy>", s)
    return re.sub(r"[ \t]+", " ", s).splitlines()


def test_both_quickstarts_have_the_same_logic():
    assert _code("quickstart.sh") == _code("quickstart-ru.sh")
