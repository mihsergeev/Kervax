"""Запросы панели из одной пачки helper выполняет по номеру команды: по имени файла 100 шла раньше 99,
а 10000 раньше 9999, и на ноде оставалась старая настройка."""
import re
import shutil
import subprocess
from pathlib import Path

import pytest

AGENT = Path(__file__).resolve().parents[2] / "agent"
SCRIPTS = sorted(f.name for f in AGENT.glob("*-setup.sh") if "process_spool() {" in f.read_text(encoding="utf-8"))


def test_every_spool_is_covered():
    assert len(SCRIPTS) == 7, SCRIPTS


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("sort") is None, reason="нужен bash")
@pytest.mark.parametrize("name", SCRIPTS)
def test_requests_run_by_command_number(name, tmp_path):
    src = (AGENT / name).read_text(encoding="utf-8")
    spool = src.split("process_spool() {\n", 1)[1].split("\n}\n", 1)[0]
    loops = re.findall(r'^  for req in .*\n    \[ -e "\$req" \].*$', spool, re.M)
    assert len(loops) == 1, f"{name}: {loops}"
    d = tmp_path / "x-req"  # дефис в пути каталога порядок не сбивает
    d.mkdir()
    for f in ("100-1800000000000000005.req", "99-1800000000000000009.req", "99-1800000000000000001.req", "10000-1.req",
              "9999-2.req", "odd.req", "with space.req", "98-1.tmp"):
        (d / f).touch()
    code = f'set -euo pipefail\nREQ_DIR="{d.as_posix()}"\nt() {{\n  local req\n{loops[0]}\n    echo "${{req##*/}}"; rm -f "$req"\n  done\n}}\nt\n'
    r = subprocess.run(["bash", "-s"], input=code.encode(), capture_output=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout.decode().splitlines() == [
        "99-1800000000000000001.req", "99-1800000000000000009.req", "100-1800000000000000005.req", "9999-2.req",
        "10000-1.req", "odd.req", "with space.req"]  # имя не по форме не теряется: его уберет сам helper
    assert [f.name for f in d.iterdir()] == ["98-1.tmp"]
