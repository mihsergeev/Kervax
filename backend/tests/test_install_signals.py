"""Прерванный сигналом install.sh не оставляет своих временных файлов и не бросает helper.

Было: команда установки убирала два своих файла при любом выходе, а сам install.sh при сигнале
посреди шага оставлял в /tmp ноды файл ошибок проверки CA (он создавался раньше ловушек), манифест
агента (ловушка убирала только каталог скачивания) и файл helper'а (ловушки снимались после
скачивания агента, а цикл helper'ов шел в подоболочке конвейера). helper идет под timeout, а GNU
timeout уходит в свою группу процессов: TERM группе (timeout роли ansible, Ctrl-C) до него не
доходил, и он дорабатывал до 180 с уже без установщика.
Стало: одна уборка на EXIT/HUP/INT/TERM/PIPE с кодом 128 + сигнал, цикл helper'ов в самой оболочке,
helper в фоне с wait: уборка передает ему TERM и ждет, пока он закончит."""
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from app import config

ROOT = Path(__file__).resolve().parents[2]
AGENT = ROOT / "agent"
INSTALLERS = ("install.sh", "install-ru.sh")
TOKEN = "fake-token-example"
PANEL = "https://panel.example.test"
# Оболочки, которые бывают на ноде как /bin/sh: dash (Debian, Ubuntu), bash (RHEL), ash из busybox
# (Alpine). Тест кладет sh -> эту оболочку первым в PATH
SHELLS = (["dash"], ["bash"], ["busybox"])
CODES = {"SIGHUP": 129, "SIGINT": 130, "SIGPIPE": 141, "SIGTERM": 143}
# переменные, в которые установщик кладет временные файлы, - их и убирает kx_cleanup
TRACKED = {"CA_TMP", "CA_ERR", "vman", "DL", "KX_HELPER"}

posix = pytest.mark.skipif(not hasattr(os, "killpg"), reason="нужны группы процессов POSIX")


def _code(name: str) -> str:
    s = (AGENT / name).read_text(encoding="utf-8")
    return "\n".join(line for line in s.splitlines() if not line.lstrip().startswith("#")) + "\n"


@pytest.mark.parametrize("name", INSTALLERS)
def test_every_temporary_file_is_under_the_cleanup(name):
    s = _code(name)
    assert "trap 'kx_rc=$?; kx_cleanup; exit $kx_rc' EXIT\n" in s
    for sig, rc in (("HUP", 129), ("INT", 130), ("PIPE", 141), ("TERM", 143)):
        assert f"trap 'kx_cleanup; exit {rc}' {sig}\n" in s, sig
    # ловушки стоят раньше первого временного файла и не снимаются до конца
    assert s.index("trap 'kx_cleanup; exit 143' TERM") < s.index("mktemp")
    assert "trap -" not in s and len(re.findall(r"^\s*trap ", s, re.M)) == 5
    # каждый mktemp пишет в переменную, которую убирает уборка
    assert set(re.findall(r"(\w+)=\$\(mktemp\b", s)) == TRACKED
    start = s.index("kx_cleanup() {")
    fn = s[start:s.index("\n}\n", start)]
    for v in TRACKED:
        assert f'${{{v}:+"${v}"}}' in fn, v
    # не $f: в ветке --uninstall им перебираются файлы, которые должны остаться (kervax-prune-*)
    assert '"$f"' not in fn
    # цикл helper'ов идет в самой оболочке: в подоболочке конвейера ловушек нет
    loop = s[s.index("install_applicable_setups() {"):]
    loop = loop[:loop.index("\n}\n")]
    assert "| while" not in loop and "done <<EOF\n$rows\nEOF" in loop
    # helper в фоне: wait прерывается сигналом, а команда на переднем плане - нет
    assert 'KX_HELPER_PID=$!\n    wait "$KX_HELPER_PID" || rc=$?\n    KX_HELPER_PID=\n' in s


def test_both_installers_clean_up_the_same_way():
    def part(name: str) -> list[str]:
        return [x for x in _code(name).splitlines()
                if re.search(r"kx_|KX_|trap |mktemp|CA_TMP=|CA_ERR=|vman=|DL=|<<EOF|^EOF|^\$rows", x)]
    assert part("install.sh") == part("install-ru.sh")


# --- установка целиком: панель, systemd и root - заглушки, пути /opt, /etc и /usr/local - в tmp ---

STOP = 'step() { : > "$STEPS/$1"; if [ "${STOP_AT:-}" = "$1" ]; then exec sleep 120; fi; }\n'

# Панель: отдает установщик, бинарь агента (без сжатой версии и без манифеста), каталог из трех
# helper'ов (gamma этой ноде не подходит) и сами helper'ы. Каждый шаг отмечается в $STEPS
FAKE_CURL = STOP + r"""out=""; prev=""; url=""
for a in "$@"; do
  [ "$prev" = "-o" ] && out="$a"
  case "$a" in https://*) url="$a" ;; esac
  prev="$a"
done
case "$url" in
  "") exit 0 ;;
  */api/agent/install.sh)
    if [ "$out" = /dev/null ]; then step ca-check; else cat "$INSTALLER" > "$out"; fi ;;
  */api/agent/download-gz/*) exit 22 ;;
  */api/agent/download/*) printf 'fake agent binary\n' > "$out"; step download ;;
  */api/agent/manifest) step manifest; printf 404 ;;
  */api/agent/setup/index)
    step index
    printf '%s' '[{"name":"alpha","always":true},{"name":"beta","when":"true"},{"name":"gamma","when":"false"}]' ;;
  */api/agent/setup/*.sh)
    n=${url##*/}; n=${n%.sh}
    printf '%s\n' "n=$n" "$HELPER" > "$out"
    step "fetch-$n" ;;
  *) exit 22 ;;
esac
"""
# helper записывает свой pid и ждет на месте самого себя (exec): тест видит, жив ли он
HELPER = ('echo "$$" > "$STEPS/pid-$n"; : > "$STEPS/run-$n"\n'
          'if [ "${STOP_AT:-}" = "run-$n" ]; then exec sleep 120; fi\n')

STUBS = {
    "curl": FAKE_CURL,
    "id": 'case "${1:-}" in -u) echo 0 ;; esac\n',
    "uname": "echo x86_64\n",
    "chown": ":\n",
    "systemctl": 'echo "$*" >> "$STEPS/systemctl"\n',
    "update-ca-certificates": ":\n",
    # файл корня во временном лежит, пока его копируют
    "cp": STOP + 'cat "$1" > "$2"; step ca-copy\n',
}


def _installer(name: str, root: Path) -> Path:
    """Установщик как есть, только /opt, /etc и /usr/local - внутри root, а docker не трогается."""
    s = (AGENT / name).read_text(encoding="utf-8")
    s = re.sub(r"(?<![\w.}])/(opt|etc|usr/local)/", lambda m: f"{root.as_posix()}/{m.group(1)}/", s)
    s = s.replace("command -v docker", "command -v kervax-test-no-docker")
    out = root / name
    out.write_text(s, encoding="utf-8")
    return out


def _node(tmp_path: Path, shell: list[str], name: str, timeout_ok: bool = True) -> tuple[dict, Path, Path]:
    if not shutil.which(shell[0]):
        pytest.skip(f"нет {shell[0]}")
    root = tmp_path / "root"
    for d in ("opt", "etc/systemd/system", "usr/local/share/ca-certificates", "usr/local/bin"):
        (root / d).mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # bash под именем sh работает в режиме POSIX, busybox по имени sh запускает свой ash
    (bin_dir / "sh").symlink_to(shutil.which(shell[0]))
    stubs = dict(STUBS)
    if not timeout_ok:
        stubs["timeout"] = "exit 1\n"  # старый busybox без timeout -k: helper идет просто под bash
    for n, body in stubs.items():
        (bin_dir / n).write_bytes(("#!/bin/sh\n" + body).encode())
        (bin_dir / n).chmod(0o755)
    tmp = tmp_path / "t"  # сюда кладет файлы mktemp: остатки видно без чужих файлов /tmp
    tmp.mkdir()
    (tmp_path / "steps").mkdir()
    ca = tmp_path / "panel-ca.pem"
    ca.write_text("-----BEGIN CERTIFICATE-----\nMIIBTestRootOnlyForTheTestSuite\n-----END CERTIFICATE-----\n",
                  encoding="ascii")
    ca.chmod(0o644)
    env = dict(os.environ, PATH=f"{bin_dir.as_posix()}{os.pathsep}{os.environ['PATH']}", TMPDIR=tmp.as_posix(),
               STEPS=(tmp_path / "steps").as_posix(), HELPER=HELPER, KERVAX_TOKEN=TOKEN, SUDO_UID=str(os.getuid()),
               INSTALLER=_installer(name, root).as_posix())
    env.pop("STOP_AT", None)
    return env, tmp, root


def _args(env: dict, tmp_path: Path) -> list[str]:
    return [(tmp_path / "bin" / "sh").as_posix(), env["INSTALLER"], "--ca-file",
            (tmp_path / "panel-ca.pem").as_posix(), PANEL]


def _left(tmp: Path, root: Path) -> list[str]:
    return [p.name for p in tmp.iterdir()] + [p.name for p in (root / "opt" / "kervax-agent").glob(".install.*")]


def _alive(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    return stat[stat.rindex(")") + 2] != "Z"


@posix
@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: "-".join(s))
@pytest.mark.parametrize("name", INSTALLERS)
def test_install_runs_through_and_leaves_nothing(tmp_path, shell, name):
    env, tmp, root = _node(tmp_path, shell, name)
    r = subprocess.run(_args(env, tmp_path), capture_output=True, text=True, encoding="utf-8", timeout=120, env=env)
    assert r.returncode == 0, r.stderr
    steps = tmp_path / "steps"
    # каталог читается до конца: подходящие helper'ы, и последний тоже, выполнены, неподходящий - нет
    assert (steps / "run-alpha").exists() and (steps / "run-beta").exists() and not (steps / "fetch-gamma").exists()
    assert f"token={TOKEN}" in (root / "etc" / "kervax-agent.conf").read_text()
    assert (root / "opt" / "kervax-agent" / "bin" / "kervax-agent").read_bytes() == b"fake agent binary\n"
    assert "restart kervax-agent" in (steps / "systemctl").read_text()
    assert _left(tmp, root) == []


# шаг -> сколько временных файлов в этот момент (в /tmp, каталог скачивания в /opt/kervax-agent)
STEP_FILES = {
    "ca-copy": (1, 0),      # копия корня из --ca-file
    "ca-check": (1, 0),     # ошибки проверки https к панели
    "download": (0, 1),     # бинарь агента
    "manifest": (1, 1),     # манифест и бинарь
    "index": (0, 0),        # каталог helper'ов
    "fetch-alpha": (1, 0),  # файл helper'а
    "run-alpha": (1, 0),    # helper выполняется
    "run-beta": (1, 0),     # последний из каталога
}


def _wait_step(tmp_path: Path, step: str, p: subprocess.Popen) -> None:
    deadline = time.monotonic() + 60
    while not (tmp_path / "steps" / step).exists() and p.poll() is None and time.monotonic() < deadline:
        time.sleep(0.05)
    assert (tmp_path / "steps" / step).exists(), (tmp_path / "stderr").read_text()
    time.sleep(0.2)  # шаг дошел до ожидания


def _interrupt(tmp_path: Path, env: dict, tmp: Path, root: Path, step: str, sig: str) -> None:
    """Запускает установщик, ждет шага и шлет сигнал всей группе, как timeout роли ansible, Ctrl-C
    или обрыв ssh. После этого не остается ни файлов, ни helper'а."""
    err = (tmp_path / "stderr").open("w")
    p = subprocess.Popen(_args(env, tmp_path), stdout=subprocess.DEVNULL, stderr=err, env=env | {"STOP_AT": step},
                         start_new_session=True,
                         # как в терминале: сигналы не игнорируются (раннер тестов мог отключить SIGINT)
                         preexec_fn=lambda: [signal.signal(s, signal.SIG_DFL) for s in (signal.SIGINT, signal.SIGHUP)])
    try:
        _wait_step(tmp_path, step, p)
        # шаг действительно держит свои временные файлы
        in_tmp, in_opt = STEP_FILES[step]
        assert len(list(tmp.iterdir())) == in_tmp and len(_left(tmp, root)) == in_tmp + in_opt, _left(tmp, root)
        os.killpg(p.pid, getattr(signal, sig))
        t0 = time.monotonic()
        rc = p.wait(timeout=60)
        took = time.monotonic() - t0
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
        err.close()
    log = (tmp_path / "stderr").read_text()
    left = _left(tmp, root)
    assert left == [], f"остались файлы {left}: {log}"
    steps = tmp_path / "steps"
    if step.startswith("run-"):
        assert not _alive(int((steps / f"pid-{step[4:]}").read_text())), "helper пережил установщик"
    if step == "run-alpha":
        assert not (steps / "fetch-beta").exists()  # остановился, а не пошел к следующему helper'у
    # прерванная установка не выглядит успешной: 128 + номер сигнала
    assert rc == CODES[sig], (rc, log)
    # helper под timeout в своей группе: без передачи сигнала установщик ждал бы его 120 с
    assert took < 15, (took, log)


@posix
@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: "-".join(s))
@pytest.mark.parametrize("name", INSTALLERS)
@pytest.mark.parametrize("sig", list(CODES))
@pytest.mark.parametrize("step", list(STEP_FILES))
def test_interrupted_install_leaves_nothing(tmp_path, shell, name, sig, step):
    env, tmp, root = _node(tmp_path, shell, name)
    _interrupt(tmp_path, env, tmp, root, step, sig)


@posix
@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: "-".join(s))
@pytest.mark.parametrize("sig", list(CODES))
def test_helper_without_timeout_is_stopped_too(tmp_path, shell, sig):
    """Без timeout -k (старый busybox) helper идет просто под bash в фоне: такой фоновый процесс
    игнорирует INT, и Ctrl-C до него не доходит. Уборка все равно передает ему TERM."""
    env, tmp, root = _node(tmp_path, shell, "install.sh", timeout_ok=False)
    _interrupt(tmp_path, env, tmp, root, "run-alpha", sig)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("KERVAX_DATA_DIR", (tmp_path / "data").as_posix())
    monkeypatch.setenv("KERVAX_PANEL_URL", PANEL)
    config.get_settings.cache_clear()
    (tmp_path / "data").mkdir()
    yield
    config.get_settings.cache_clear()


@posix
@pytest.mark.parametrize("shell", SHELLS, ids=lambda s: "-".join(s))
def test_role_timeout_stops_the_install_with_its_helper(settings, tmp_path, shell):
    """Как роль ansible: timeout -k 15 N sh -c '<команда install_cmd_env>' kervax-agent-install.
    N истекает, пока идет helper: timeout шлет TERM своей группе, и вся цепочка (команда, install.sh,
    helper в чужой группе) заканчивается сразу, до KILL, а в /tmp ничего не остается."""
    from app.api.servers import _install_cmd_env
    if not shutil.which("timeout"):
        pytest.skip("нет timeout")
    env, tmp, root = _node(tmp_path, shell, "install.sh")
    limit = 8
    t0 = time.monotonic()
    # вывод в файл, а не в пайп: брошенный helper держал бы пайп открытым, и run ждал бы его
    with (tmp_path / "stderr").open("w") as err:
        r = subprocess.run([shutil.which("timeout"), "-k", "15", str(limit), (tmp_path / "bin" / "sh").as_posix(), "-c",
                            _install_cmd_env(), "kervax-agent-install"],
                           stdout=subprocess.DEVNULL, stderr=err, timeout=120, env=env | {"STOP_AT": "run-alpha"},
                           preexec_fn=lambda: [signal.signal(s, signal.SIG_DFL) for s in (signal.SIGINT, signal.SIGHUP)])
    log = (tmp_path / "stderr").read_text()
    steps = tmp_path / "steps"
    assert (steps / "run-alpha").exists(), log
    # timeout возвращает код, как только умерла оболочка-обертка с меткой (dash и busybox не заменяют
    # ее командой через exec), а install.sh и команда в это время еще убирают свое. Ждем их, как в
    # test_install_retry.py; брошенный helper держал бы установщик в wait все свои 120 с
    pid = int((steps / "pid-alpha").read_text())
    deadline = time.monotonic() + 15
    while (_left(tmp, root) or _alive(pid)) and time.monotonic() < deadline:
        time.sleep(0.05)
    took = time.monotonic() - t0
    left = _left(tmp, root)
    assert left == [], f"остались файлы {left}: {log}"
    assert not _alive(pid), "helper пережил установку"
    assert not (steps / "fetch-beta").exists()
    # 124: остановил TERM, а не KILL через 15 с (тогда было бы 137 и брошенные файлы)
    assert r.returncode == 124, log
    assert took < limit + 10, took
