"""Шаги под root (compose_cmd.Cmd.root) в тестах: тело скрипта и прогон целиком в настоящем sh.
sudo, docker, stat, id, getfacl, getent, sshd, ssh-keygen, runuser и usermod - заглушки в PATH: метки контейнера и владельца путей задает тест."""
import shutil
import subprocess
from pathlib import Path

import pytest

from app import compose_cmd

_STUBS = {
    "sudo": 'exec "$@"\n',
    # имя контейнера - последний аргумент: метка service у каждого своя. GONE - имен больше нет, PS - кого
    # docker ps найдет по меткам, NAMED - прежнее имя из меток. inspect без шаблона - только "есть ли такой"
    "docker": """echo "$*" >> "$LOG"
for n; do :; done
case "$1 $*" in
  *" --format "*_*) echo "0a1b $NAMED"; exit 0 ;;
  "ps "*) printf '%s\\n' $PS; exit 0 ;;
  "inspect "*" --type container $n") case " $GONE " in *" $n "*) exit 1 ;; esac; exit 0 ;;
  "image "*kervax-old) [ -n "$OLD" ] || exit 1; case "$*" in *LastTag*) echo "$OLD_TS" ;; *) echo "$OLD" ;; esac; exit 0 ;;
  "image "*) case " $NOIMG " in *" $n "*) exit 1 ;; esac; echo "$NEW"; exit 0 ;;
esac
case "$*" in
  *environment_file*) echo "$L_ENV" ;;
  *compose.project.working_dir*) echo "$L_DIR" ;;
  *compose.project.config_files*) echo "$L_FILES" ;;
  *compose.project*) echo "$L_PROJECT" ;;
  *compose.service*) case $n in *-2) echo "${L_SERVICE2-$L_SERVICE}" ;; *) echo "$L_SERVICE" ;; esac ;;
  *Config.Image*) echo "$IMG" ;;
  *State.Running*) echo "$RUNNING" ;;
  *Privileged*) echo "$PRIV" ;;
  *type=volume*) printf '%s\\n' "$MNT" ;;
  *"println .Destination}}{{end}}"*) printf '%s\\n' "$DESTS" ;;
  *Mounts*) printf '%s\\n' "$MOUNTS" ;;
  *{{.Image}}*) echo "$RUNS" ;;
  *" --version "*) ;;
  "run "*" -czf - /etc/hostname") [ -z "$NOTAR" ] || exit 127 ;;
  "run "*" -czf "*) case $TAR_FAIL in 1) exit 1 ;; cut) echo cut; exit 0 ;; esac; echo data | gzip ;;
  "run "*" -tzf "*) [ -z "$TAR_FAIL" ] || exit 1; gzip -t ;;
  "run "*" -xzpf "*) [ -z "$UNTAR_FAIL" ] || exit 1; gzip -dc >> "$LOG" ;;
  # как config у compose: файлы из -f, подстановки со значением по умолчанию раскрыты
  "compose "*" config") while [ $# -gt 0 ]; do [ "$1" != -f ] || sed 's/\${[A-Z]*:-\\([^}]*\\)}/\\1/' "$2"; shift; done ;;
  "compose "*" up "*) exit ${UP:-0} ;;
  "compose "*" pull "*) exit ${PULL:-0} ;;
esac
""",
    # OWNED - "uid gid права владелец группа" для путей по шаблону OWN_PATH, остальное - root
    "stat": """for n; do :; done
o='0 0 drwxr-xr-x root root'
case $n in $OWN_PATH) o=$OWNED ;; esac
case "$2" in %u) echo "${o%% *}" ;; "%u %A") set -- $o; echo "$1 $3" ;; *) echo "$o" ;; esac
""",
    "id": 'for n; do :; done\ncase "$1 $n" in "-u kervax") echo 999 ;; -u*) echo "$ACC_UID" ;; *) echo "999 990" ;; esac\n',
    "getfacl": '[ -z "$ACL" ] || echo user:kervax:rwx\n',
    # без имени - все учетки: PASSWD
    "getent": '[ -n "$2" ] || { printf "%s\\n" "$PASSWD"; exit 0; }\necho "$2:x:$ACC_UID:$ACC_UID::$L_DIR:/bin/sh"\n',
    # KEYS - общий AuthorizedKeysFile, KEYS_C - что sshd ответит для учетки (Match), NO_SSHD - молчит
    "sshd": """[ -z "$NO_SSHD" ] || exit 255
echo "port 22"
case "$*" in *" -C "*) k=${KEYS_C:-$KEYS} ;; *) k=$KEYS ;; esac
echo "authorizedkeysfile ${k:-.ssh/authorized_keys .ssh/authorized_keys2}"
""",
    # строка без ssh- не ключ; две склеенных читаются как одна
    "ssh-keygen": """for n; do :; done
grep -o '^ssh-[^ ]* [^ ]*' "$n" | while read -r _ k; do echo "256 SHA256:$k c (ED25519)"; done
""",
    # runuser -u ИМЯ -- команда: от чьего имени выполнено, видно в log
    "runuser": 'echo "runuser $2: $4" >> "$LOG"; shift 3; exec "$@"\n',
    "usermod": 'echo "usermod $*" >> "$LOG"; exit ${USERMOD:-0}\n',
}


def body(cmd: str) -> list[str]:
    """Строки скрипта root после всех проверок: сами действия."""
    head, tail = "sudo sh -eu <<'KERVAX'\n{\n", "\n}\nKERVAX"
    assert cmd.startswith(head) and cmd.endswith(tail), cmd
    return ("\n" + cmd[len(head):-len(tail)]).split(f"\n{compose_cmd.MARK}\n")[1].split("\n")


def back(bak: str, f: str = '"$f1"') -> list[str]:
    """Откат файла f из копии: сперва не менял ли его кто-то после правки."""
    return [compose_cmd.guard(f"ours {bak} {f}", compose_cmd.STOP_HAND, f"cmp -s {f} {f}{bak} || late {f} {f}{bak}"),
            compose_cmd.guard(f"undoable {f} {f}{bak}", compose_cmd.STOP_LATE, f"late {f} {f}{bak}"), f"restore {f} {f}{bak}"]


def back_image(bak: str, svc: str, image: str) -> list[str]:
    """То же для смены образа: файл уже с прежним - не трогаем, в конце compose должен быть на прежнем."""
    return [f"if uses {svc} {image} 2>/dev/null; then", 'echo "в compose уже прежний образ, файлы не тронуты"', "else",
            *("  " + x for x in back(bak)), "fi", compose_cmd.guard(f"uses {svc} {image}", compose_cmd.STOP_IMAGE)]


def dc(cmd: str) -> str:
    """Что скрипт зовет как dc."""
    return next(x for x in cmd.split("\n") if x.startswith("dc() {"))[7:-3]


def need_sh() -> str:
    sh = shutil.which("sh")
    if not sh or not all(shutil.which(x) for x in ("md5sum", "grep", "sed", "readlink", "awk", "find", "cmp")):
        pytest.skip("нет sh или sed")
    return sh


def run(root: Path, cmd: str, d: str = "/app/stack", real: tuple[str, ...] = (), **env: str) -> list[str]:
    """Выполнить шаг; каталог проекта d в команде и метках - это root/stack. Возвращает строки вывода.
    real - команды без заглушки."""
    sh = need_sh()
    stubs = root / "bin"
    if not stubs.is_dir():
        stubs.mkdir()
        for name, text in ((n, t) for n, t in _STUBS.items() if n not in real):
            (stubs / name).write_bytes(("#!/bin/sh\n" + text).encode())
            (stubs / name).chmod(0o755)
    (root / "stack").mkdir(exist_ok=True)
    vals = {"L_DIR": d, "L_PROJECT": "stack", "L_FILES": f"{d}/docker-compose.yml", "L_SERVICE": "web", "IMG": "",
            "PRIV": "", "MOUNTS": "", "MNT": "", "DESTS": "", "NOTAR": "", "GONE": "", "PS": "", "NAMED": "", "RUNNING": "true", "L_ENV": "", "ACL": "", "OLD": "", "OLD_TS": "", "NEW": "", "RUNS": "",
            "OWN_PATH": "", "OWNED": "", "ACC_UID": "1000", "KEYS": "", "KEYS_C": "", "NO_SSHD": "", "PASSWD": "", "NOIMG": "", **env}
    text = "".join(f"export {k}='{v}'\n" for k, v in vals.items()) + cmd + "\n"
    head = 'cd "$1"; R=$(pwd); export PATH="$R/bin:$PATH" LOG="$R/log" HOME="$R"\n'
    # каталог проекта в тексте шага - настоящий: posix-путь знает только сам sh
    (root / "step.in").write_bytes(text.encode())
    (root / "run.sh").write_bytes((head + f'sed "s#{d}#$R/stack#g" step.in > step.sh; sh step.sh 2>&1\n').encode())
    out = subprocess.run([sh, str(root / "run.sh"), str(root)], capture_output=True, timeout=60).stdout.decode(errors="replace")
    return out.strip().split("\n")
