"""Главная и карточка в каждом режиме алертов: пометки ставит бэкенд (alert_mode.mark), Docker и бэкапы
фронт считает сам. Сборка frontend/tests/alertMode.check.ts."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app import alert_mode
from app.models import Server

ROOT = Path(__file__).resolve().parents[2]
FRONT = ROOT / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


def test_home_and_card_follow_the_mode(tmp_path):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")

    def problems(mode):
        ps = [{"kind": k, "level": lvl, "text": k, "sec": "", "mute": k}
              for k, lvl in (("disk", 3), ("disk", 1), ("mem", 2), ("kube_restarts", 2))]
        alert_mode.mark(Server(alert_mode=mode), ps)
        return ps

    data = tmp_path / "problems.json"
    data.write_text(json.dumps({m: problems(m) for m in alert_mode.MODES}), encoding="utf-8")
    out = tmp_path / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/alertMode.check.ts", "--format", "esm", "--platform", "node",
         "--banner", "globalThis.localStorage={getItem(){return null},setItem(){},removeItem(){}};",
         "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    got = json.loads(subprocess.run([node, str(out), str(data)], check=True, capture_output=True, text=True,
                                    encoding="utf-8").stdout)
    assert got["prod"] == {
        "home": ["disk3", "disk1", "mem2", "kube_restarts2"], "grey": [],
        "docker": ["d-down-1", "d-sock-1"], "backup": ["b-fail-1"], "card": "ok", "left": 1}
    assert got["dev"] == {
        "home": ["disk3", "disk1", "mem2"], "grey": [["kube_restarts2", "dev"]],
        "docker": ["d-sock-1"], "backup": ["b-fail-1"], "card": "ok", "left": 1}
    assert got["critical"] == {
        "home": ["disk3"], "grey": [["disk1", "critical"], ["mem2", "critical"], ["kube_restarts2", "critical"]],
        "docker": [], "backup": [], "card": "только аварии: бэкап упал", "left": 0}
