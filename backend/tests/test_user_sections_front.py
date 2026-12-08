"""Окно "Пользователи": раздел, которого панель не знает (сохранен до проверки имен), в черновик
учетки не попадает. Его нельзя снять в окне, а бэкенд отвечает 422 - иначе учетку не сохранить."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONT = ROOT / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


def test_users_window_drops_unknown_sections_from_the_draft():
    src = (FRONT / "src" / "UsersModal.tsx").read_text(encoding="utf-8")
    assert "sections: knownSections(u.sections)," in src


def test_known_sections(tmp_path):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/userSections.check.ts", "--format", "esm", "--platform", "node", "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    got = json.loads(subprocess.run([node, str(out)], check=True, capture_output=True, text=True,
                                    encoding="utf-8").stdout)
    assert got == {"none": [], "empty": [], "known": ["servers", "kuber"], "mixed": ["sites"], "unknown_only": []}
