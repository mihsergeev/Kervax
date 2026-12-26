"""Тексты правил алертов в английской форме. Стандартный показан по-английски, но пока его не правили, в
базу возвращается русский: иначе правило становилось своим текстом и теряло ссылку на сервер и подробности.
Свой текст не переводится, даже похожий на стандартный. Логика - frontend/src/ruleText.ts."""

import json
import re
import shutil
import subprocess

import pytest

from app import settings_store
from app.models import AppSetting
from tests.test_backup_text_front import CLI, FRONT

CYR = re.compile("[а-яё]", re.I)
SERVER = {k: v[1] for k, v in settings_store.SERVER_ALERT_KINDS.items()}


def _form(tmp_path, data: dict, edits: dict) -> dict:
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    src, out = tmp_path / "rules.json", tmp_path / "check.mjs"
    src.write_text(json.dumps({"data": data, "edits": edits}, ensure_ascii=False), encoding="utf-8")
    subprocess.run([node, str(CLI), "tests/ruleText.check.ts", "--format", "esm", "--platform", "node",
                    "--banner", "globalThis.localStorage={getItem(){return null},setItem(){},removeItem(){}};",
                    "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src)], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return json.loads(run.stdout)


@pytest.mark.parametrize("part", ["server-rules", "site-rules"])
async def test_every_default_is_shown_in_english(client, auth_headers, tmp_path, part):
    data = (await client.get(f"/api/alerts/{part}", headers=auth_headers)).json()
    got = _form(tmp_path, data, {})
    dflt = {k["key"]: k["default_text"] for k in data["kinds"]}
    left = [f"{k}: {dflt[k]}" for k, v in got["en"]["view"].items() if CYR.search(v)]
    assert not left, "нет перевода в i18n.tsx:\n" + "\n".join(left)
    # подстановки на месте: показанный текст могут поправить и сохранить
    for k, v in got["en"]["view"].items():
        assert sorted(re.findall(r"\{\w+\}", v)) == sorted(re.findall(r"\{\w+\}", dflt[k])), k
    assert got["ru"]["view"] == dflt
    for lang in ("en", "ru"):
        assert (got[lang]["back"], got[lang]["put"]) == ([], {}), lang


async def test_saving_in_english_keeps_the_text(client, auth_headers, tmp_path):
    """disk и flux_down только выключили, reboot поправили, у queue и backup_failed свой текст, похожий на стандартный"""
    async def stored() -> dict:
        async with client._transport.app.state.session_factory() as s:  # noqa: SLF001
            return json.loads((await s.get(AppSetting, settings_store.SERVER_RULES_KEY)).value)

    url = "/api/alerts/server-rules"
    rules = (await client.get(url, headers=auth_headers)).json()["rules"]
    own = {"queue": SERVER["queue"] + "!", "backup_failed": "Последний бэкап завершился с ошибкой{why}"}
    r = await client.put(url, json={"rules": {k: {**rules[k], "text": v} for k, v in own.items()}}, headers=auth_headers)
    assert r.status_code == 200
    was = await stored()
    data = r.json()
    typed = "rebooted, удален nginx"
    got = _form(tmp_path, data, {"disk": None, "flux_down": None, "queue": None, "reboot": typed})["en"]
    assert {k: got["view"][k] for k in own} == own
    assert got["view"]["disk"] == "disk {value}% ≥ {threshold}%{cause}"
    assert set(got["put"]) == {"disk", "flux_down", "queue", "reboot"}
    r = await client.put(url, json={"rules": got["put"]}, headers=auth_headers)
    assert r.status_code == 200
    now = await stored()
    assert now["reboot"]["text"] == typed
    assert {k: v["text"] for k, v in now.items() if k != "reboot"} == {k: v["text"] for k, v in was.items() if k != "reboot"}
    assert now["disk"] == {**was["disk"], "enabled": False} and now["disk"]["text"] == SERVER["disk"]
