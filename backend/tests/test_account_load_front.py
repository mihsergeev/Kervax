"""Отказ запроса своей учетки (/me): вход заканчивает только 401. 403, 502 на обновлении панели и обрыв
сети показывали форму входа. Логика - frontend/tests/accountLoad.check.ts (rolldown из node_modules фронта)."""

import json
import shutil
import subprocess

import pytest

from tests.test_ui_forms_front import CLI, FRONT, src


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path_factory.mktemp("account") / "check.mjs"
    subprocess.run([node, str(CLI), "tests/accountLoad.check.ts", "--format", "esm", "--platform", "node",
                    "--banner", "globalThis.localStorage={getItem(){return null},setItem(){},removeItem(){}};",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out)], cwd=FRONT, check=True, capture_output=True, text=True, encoding="utf-8")
    return json.loads(run.stdout)


@pytest.mark.parametrize("case", ["e403", "e502", "net", "timeout"])
def test_any_other_refusal_keeps_the_sign_in(result, case):
    r = result[case]
    assert (r["seen"], r["token"]) == (["down"], "a") and r["text"]


def test_only_401_signs_out(result):
    for case in ("e401", "openOut"):
        assert (result[case]["seen"], result[case]["token"]) == (["login"], None)
    assert (result["then401"]["seen"], result["then401"]["token"]) == (["down", "login"], None)


def test_page_comes_back_and_an_open_one_stays(result):
    assert result["start"] == "loading"
    assert (result["back"]["seen"], result["back"]["text"]) == (["down", "down", "page"], "")
    assert result["open"]["seen"] == ["page"] * 4


def test_other_account_ends_with_a_return_to_own(result):
    assert (result["self"]["self"], result["self"]["token"]) == (1, "a")
    assert (result["selfDown"]["self"], result["selfDown"]["seen"]) == (0, ["down"])


def test_late_answer_after_sign_out_changes_nothing(result):
    assert result["late"] == [[], []]


def test_sign_out_says_when_the_panel_did_not_revoke_it(result):
    """Выход без ответа панели закрывает вход только здесь: форма входа об этом говорит"""
    assert result["out"] == {"ok": [True], "e401": [True], "e502": [False], "net": [False], "timeout": [False], "stale": []}


def test_waiting_page_asks_again_and_lets_sign_out():
    app = src("App.tsx")
    wait = app[app.index("accountView(authed, down) === 'down' ? ("):]
    wait = wait[:wait.index("</div>")]
    assert "onClick={loadMe}" in wait and "onClick={logoutFromMenu}" in wait
