"""Окно установки агента не предлагает не-админу локацию, прокси которой ему не дадут.

install_via (app/api/relay.py) отвечает 403 не-админу, если адрес прокси локации не совпадает со
своей маской (mask_target): логин и пароль в адресе, секретный параметр. Не-админ получает адреса
уже замаскированными (app/api/locations.py), и интерфейс узнает такие локации по маске
(frontend/src/installProxy.ts locationNeedsAdmin). Тест сверяет его ответ с правилом бэкенда на
одних и тех же адресах."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from app.secret_masks import mask_target

FRONT = Path(__file__).resolve().parents[2] / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"

PROXIES = [
    "http://proxy.example.test:3128",
    "socks5://203.0.113.7:1080",
    "http://user:secret@proxy.example.test:3128",
    "https://user@proxy.example.test:8443",
    "socks5://u:p@203.0.113.7:1080",
    "user:secret@proxy.example.test:3128",
    "http://proxy.example.test:3128/?token=abc",
    "http://proxy.example.test:3128/?region=eu&password=abc",
    "http://proxy.example.test:3128/?region=eu",
    "http://[::1",
]


@pytest.fixture(scope="module")
def answers(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    tmp = tmp_path_factory.mktemp("loc-admin")
    out = tmp / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/locationAdmin.check.ts", "--format", "esm", "--platform", "node", "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    data = tmp / "urls.json"
    data.write_text(json.dumps([mask_target(p) for p in PROXIES]), encoding="utf-8")
    run = subprocess.run([node, str(out), str(data)], cwd=FRONT, check=True, capture_output=True, text=True)
    return json.loads(run.stdout)


def test_front_matches_backend_rule(answers):
    # то же условие, что в install_via: proxy != mask_target(proxy) -> 403 не-админу
    expected = [p.strip() != mask_target(p.strip()) for p in PROXIES]
    assert expected == [False, False, True, True, True, True, True, True, False, True]
    assert answers == expected


def test_install_path_disables_admin_only_locations():
    text = (FRONT / "src" / "InstallPath.tsx").read_text(encoding="utf-8")
    assert "const locDenied = (l: Location) => !isAdmin && locationNeedsAdmin(l.url)" in text
    assert "disabled={locDenied(l)}" in text
    # единственная локация не выбирается сама, если ее не дадут
    assert "locs.length === 1 && (isAdmin || !locationNeedsAdmin(locs[0].url))" in text
