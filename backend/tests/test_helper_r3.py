"""Root-helper'ы, третий круг (12.2026): lock-файлы, пути контейнера в webfiles, отложенные находки ревью.

Куски скриптов гоняются в bash по-настоящему, все пути подменены на каталог теста, данные
синтетические. Ничего не запускается от root и не трогает систему."""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"
BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or not BASH or "system32" in BASH.lower(), reason="нужны Linux, bash и GNU coreutils")
PID = "4242"


def _src(name):
    return (AGENT / name).read_text(encoding="utf-8")


def _heredoc(src, tag):
    m = re.search(r"<<'%s'\n(.*?)\n%s\n" % (tag, tag), src, re.S)
    return m.group(1) if m else ""


def _defs(text, *names):
    out = []
    for name in names:
        m = re.search(r"^%s\(\) \{.*?^\}$" % re.escape(name), text, re.S | re.M)
        if m:
            out.append(m.group(0))
    return "\n".join(out)


def _bash(code, env=None, timeout=60):
    return subprocess.run([BASH, "-c", code], capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL)


# ---- lock-файлы fpm, autoban, mirror: root only, 0600 ----

def _lock_lines(name):
    """Строки helper-а, которые открывают lock на fd 9."""
    body = _heredoc(_src(name), "HELPER_EOF")
    return body, [x for x in body.splitlines() if re.search(r"\bexec 9> ?\S", x) and not x.lstrip().startswith("#")]


@pytest.mark.parametrize("name,lock", [("fpm-setup.sh", "/run/kervax-fpm.lock"),
                                       ("autoban-setup.sh", '"$LOCK"'),
                                       ("mirror-setup.sh", '"$LOCK"')])
def test_lock_file_of_fpm_autoban_and_mirror_is_root_only(tmp_path, name, lock):
    # lock 0644: любой пользователь узла открывал его на чтение, держал flock, и прогоны вставали
    body, lines = _lock_lines(name)
    assert "/var/lock/" not in body
    assert len(lines) == 1, lines                    # одно место открытия, и оно же ставит права
    line = lines[0].strip()
    if line.startswith("lock_fd() {"):               # mirror: функция, ее зовут все команды
        line = line[len("lock_fd() {"):].rstrip("}").strip().rstrip(";")
        assert body.count("\n  lock_fd\n") == 5 and "exec 9> \"$LOCK\"" not in body.replace(lines[0], "")
    assert line in (f"umask 077; exec 9>{lock}; umask 022; chmod 0600 {lock}",
                    f"umask 077; exec 9> {lock}; umask 022; chmod 0600 {lock}"), line
    # и по-настоящему: файл после этой строки 0600, даже если был 0644, umask прежний
    lf = tmp_path / "x.lock"
    lf.write_text("")
    lf.chmod(0o644)
    r = _bash(f'LOCK="{lf}"\numask 022\n' + line.replace("/run/kervax-fpm.lock", str(lf))
              + f'\nstat -c %a "{lf}"; umask; [ -e /proc/self/fd/9 ] || [ -e /dev/fd/9 ] && echo fd9\n')
    assert r.stdout.split() == ["600", "0022", "fd9"], r.stdout + r.stderr


def test_mirror_setup_takes_its_lock_root_only_and_keeps_its_umask(tmp_path):
    src = _src("mirror-setup.sh")
    line = next(x for x in src.split("<<'VERIFY_EOF'", 1)[0].splitlines() if "/run/kervax-mirror.lock" in x
                and "exec 9>" in x)
    lf = tmp_path / "m.lock"
    lf.write_text("")
    lf.chmod(0o644)
    r = _bash("umask 027\n" + line.replace("/run/kervax-mirror.lock", str(lf)) + f'\nstat -c %a "{lf}"; umask\n')
    assert r.stdout.split() == ["600", "0027"], r.stdout + r.stderr
