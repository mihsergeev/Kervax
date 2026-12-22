"""Шаги под root (compose_cmd.root_script) в тестах: тело скрипта и прогон целиком в настоящем sh.
sudo, docker, stat, id, getent, sshd, runuser и usermod - заглушки в PATH: метки контейнера и владельца путей задает тест."""
import shutil
import subprocess
from pathlib import Path

import pytest

_STUBS = {
    "sudo": 'exec "$@"\n',
    # имя контейнера - последний аргумент: метка service у каждого своя
    "docker": """echo "$*" >> "$LOG"
for n; do :; done
case "$*" in
  *compose.project.working_dir*) echo "$L_DIR" ;;
  *compose.project.config_files*) echo "$L_FILES" ;;
  *compose.project*) echo "$L_PROJECT" ;;
  *compose.service*) case $n in *-2) echo "${L_SERVICE2-$L_SERVICE}" ;; *) echo "$L_SERVICE" ;; esac ;;
  *Config.Image*) echo "$IMG" ;;
  *Privileged*) echo "$PRIV" ;;
  *Mounts*) printf '%s\\n' $MOUNTS ;;
esac
""",
    # OWNED - "uid gid права владелец группа" для путей по шаблону OWN_PATH, остальное - root
    "stat": """for n; do :; done
o='0 0 drwxr-xr-x root root'
case $n in $OWN_PATH) o=$OWNED ;; esac
case "$2" in %u) echo "${o%% *}" ;; "%u %A") set -- $o; echo "$1 $3" ;; *) echo "$o" ;; esac
""",
    "id": 'for n; do :; done\ncase "$1 $n" in "-u kervax") echo 999 ;; -u*) echo "$ACC_UID" ;; *) echo "999 990" ;; esac\n',
    "getent": 'echo "$2:x:$ACC_UID:$ACC_UID::$L_DIR:/bin/sh"\n',
    "sshd": 'echo "port 22"; [ -z "$KEYS" ] || echo "authorizedkeysfile $KEYS"\n',
    # runuser -u ИМЯ -- команда: от чьего имени выполнено, видно в log
    "runuser": 'echo "runuser $2: $4" >> "$LOG"; shift 3; exec "$@"\n',
    "usermod": 'echo "usermod $*" >> "$LOG"; exit ${USERMOD:-0}\n',
}


def body(cmd: str) -> list[str]:
    """Строки скрипта root после всех проверок (после cd в проект; без проекта - весь скрипт)."""
    head, tail = "sudo sh -eu <<'KERVAX'\n{\n", "\n}\nKERVAX"
    assert cmd.startswith(head) and cmd.endswith(tail), cmd
    return cmd[len(head):-len(tail)].split('cd -- "$rd"\n')[-1].split("\n")


def need_sh() -> str:
    sh = shutil.which("sh")
    if not sh or not all(shutil.which(x) for x in ("md5sum", "grep", "sed", "readlink")):
        pytest.skip("нет sh или sed")
    return sh


def run(root: Path, cmd: str, d: str = "/app/stack", **env: str) -> list[str]:
    """Выполнить шаг; каталог проекта d в команде и метках - это root/stack. Возвращает строки вывода."""
    sh = need_sh()
    stubs = root / "bin"
    if not stubs.is_dir():
        stubs.mkdir()
        for name, text in _STUBS.items():
            (stubs / name).write_bytes(("#!/bin/sh\n" + text).encode())
            (stubs / name).chmod(0o755)
    (root / "stack").mkdir(exist_ok=True)
    vals = {"L_DIR": d, "L_PROJECT": "stack", "L_FILES": f"{d}/docker-compose.yml", "L_SERVICE": "web", "IMG": "",
            "PRIV": "", "MOUNTS": "", "OWN_PATH": "", "OWNED": "", "ACC_UID": "1000", "KEYS": "", **env}
    text = "".join(f"export {k}='{v}'\n" for k, v in vals.items()) + cmd + "\n"
    head = 'cd "$1"; R=$(pwd); export PATH="$R/bin:$PATH" LOG="$R/log" HOME="$R"\n'
    # каталог проекта в тексте шага - настоящий: posix-путь знает только сам sh
    (root / "step.in").write_bytes(text.encode())
    (root / "run.sh").write_bytes((head + f'sed "s#{d}#$R/stack#g" step.in > step.sh; sh step.sh 2>&1\n').encode())
    out = subprocess.run([sh, str(root / "run.sh"), str(root)], capture_output=True, timeout=60).stdout.decode()
    return out.strip().split("\n")
