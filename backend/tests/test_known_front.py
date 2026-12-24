"""Главная и карточка с тем, что лежало при подключении сервера (app/onboard.py): известное - серым с именами,
новое того же вида - среди поломок. Сборка frontend/tests/knownItems.check.ts."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

FRONT = Path(__file__).resolve().parents[2] / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


def test_known_items_are_grey_and_new_ones_are_not(tmp_path):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/knownItems.check.ts", "--format", "esm", "--platform", "node",
         "--banner", "globalThis.localStorage={getItem(){return null},setItem(){},removeItem(){}};",
         "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    got = json.loads(subprocess.run([node, str(out)], check=True, capture_output=True, text=True,
                                    encoding="utf-8").stdout)
    mark = "было при подключении сервера, отмечено автоматически"
    assert got == {
        "docker": ["srv-a: не работает контейнер db"],
        "broken": ["переполнены очереди: mail (700)"],
        "known": [["переполнены очереди: jobs (500)", "", mark], ["не работает контейнер app", "docker", mark]],
        "since": True,
        "card": ["не работает контейнер app", "переполнены очереди: jobs (500)"],
    }
