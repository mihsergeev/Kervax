"""Окно Ansible: токен с правом заводить серверы только в выбранные группы (enroll_groups).

Строку "Права" собирает frontend/src/ansibleRights.ts, ее проверяет frontend/tests/ansibleRights.check.ts
(rolldown из node_modules фронта, язык en); разводку по окну - чтение исходников."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

FRONT = Path(__file__).resolve().parents[2] / "frontend"
SRC = FRONT / "src"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


@pytest.fixture(scope="module")
def rights(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path_factory.mktemp("ansible-rights") / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/ansibleRights.check.ts", "--format", "esm", "--platform", "node",
         "--banner", "globalThis.localStorage={getItem(k){return k==='kervax_lang'?'en':null},setItem(){},removeItem(){}};",
         "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    run = subprocess.run([node, str(out)], cwd=FRONT, check=True, capture_output=True, text=True, encoding="utf-8")
    return json.loads(run.stdout)


def test_rights_line_shows_the_groups(rights):
    assert rights["ru"] == {
        "read": "только список нод",
        "any": "список нод и заведение серверов в любую группу",
        "anyEmpty": "список нод и заведение серверов в любую группу",
        "groups": "список нод и заведение серверов только в группы: lab, prod",
    }
    assert rights["en"] == {
        "read": "node list only",
        "any": "node list and adding servers to any group",
        "anyEmpty": "node list and adding servers to any group",
        "groups": "node list and adding servers only to the groups: lab, prod",
    }


def test_window_picks_groups_only_for_an_enroll_token():
    src = (SRC / "AnsibleModal.tsx").read_text(encoding="utf-8")
    # группы выбираются из существующих групп серверов и только при включенной галке
    assert "listAccessGroups()" in src and ".then((g) => setAllGroups(g.servers))" in src
    pick = src[src.index("{enroll && ("):src.index("<div className=\"ans-acts\">")]
    assert "<PickList" in pick and "all={allGroups.map((g) => ({ key: g, label: g }))}" in pick
    assert "value={enrollGroups}" in pick
    # уходят вместе с правом, после выпуска выбор сбрасывается
    assert "issueAnsibleToken(enroll, enrollGroups)" in src and "setEnrollGroups([])" in src
    assert "{ansibleRights(acc, t)}" in src
    api = (SRC / "api.ts").read_text(encoding="utf-8")
    assert "JSON.stringify({ enroll, enroll_groups: enroll ? enrollGroups : [] })" in api
    i18n = (SRC / "i18n.tsx").read_text(encoding="utf-8")
    for s in ("Группы, куда токен заводит серверы", "не отмечено — в любую группу"):
        assert f"'{s}':" in i18n
