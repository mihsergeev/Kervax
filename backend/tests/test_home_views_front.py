"""Главная в трех видах (командный центр, карта парка, инбокс разбора): чистая логика видов из
frontend/src/homeView.ts. Вид хранится на владельца и переживает недоступное хранилище, карта красит
объект худшей проблемой (Docker, Kubernetes и бэкапы - свой сервер), массовые действия инбокса
предлагают только то, что умеет бэкенд для выбранных строк, клавиши молчат в полях ввода и под модалкой.

Тест собирает frontend/tests/homeViews.check.ts (rolldown из node_modules фронта)."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

FRONT = Path(__file__).resolve().parents[2] / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"


@pytest.fixture(scope="module")
def result(tmp_path_factory):
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    out = tmp_path_factory.mktemp("home") / "check.mjs"
    subprocess.run(
        [node, str(CLI), "tests/homeViews.check.ts", "--format", "esm", "--platform", "node", "-o", str(out)],
        cwd=FRONT, check=True, capture_output=True,
    )
    run = subprocess.run([node, str(out)], cwd=FRONT, check=True, capture_output=True, text=True)
    return json.loads(run.stdout)


def test_view_is_parsed_and_kept_per_owner(result):
    v = result["view"]
    assert v["parse"] == ["map", "inbox", "command", "command", "command"]
    assert v["saved"] is True and v["savedOther"] is True
    assert v["keys"] == ["kervax_home_view:admin", "kervax_home_view:viewer"]
    assert v["read"] == ["inbox", "map", "command"]


def test_view_survives_denied_storage(result):
    v = result["view"]
    assert v["denied"] == ["command", False]


def test_tile_filter_toggles_and_counts(result):
    f = result["filter"]
    assert f["toggle"] == ["docker", None, "sites"]
    assert f["area"] == ["off-1", "grp"]
    assert f["none"] == 5
    assert f["counts"] == {"crit": 2, "warn": 3}
    # пока данные не пришли или источник недоступен, ноль не показываем
    assert f["shown"] == ["—", 0, 3]


def test_tile_bar_shows_every_nonzero_share(result):
    assert result["filter"]["bar"] == [
        {"crit": 0, "warn": 0},
        {"crit": 4, "warn": 4},
        {"crit": 27.3, "warn": 72.7},
        {"crit": 66.7, "warn": 33.3},
        {"crit": 50, "warn": 50},
    ]


def test_map_paints_object_by_worst_issue(result):
    m = result["map"]
    assert m["tiles"] == [
        ["site:5", "crit", "site-5", 1, 0],
        ["srv:1", "crit", "off-1,grp", 1, 1],
        ["srv:2", "warn", "dock-2", 0, 1],
        ["srv:3", "warn", "grp,bk-3", 0, 2],
        ["srv:4", "known", "", 0, 0],
        ["site:6", "ok", "", 0, 0],
        ["srv:5", "ok", "", 0, 0],
    ]
    # клик по плитке: только проблемы этого объекта; снятый фильтр - все
    assert m["object"] == ["grp", "bk-3"]
    assert m["all"] == 5


def test_inbox_views_and_order(result):
    i = result["inbox"]
    assert i["views"] == {
        "all": 5, "critical": ["off-1", "site-5"], "warnings": ["dock-2", "grp", "bk-3"], "area": ["dock-2"], "block": 0,
    }
    assert i["order"] == ["off-1", "site-5", "dock-2", "grp", "bk-3"]
    assert i["move"] == [0, 4, 3, 0]
    assert i["prune"] == ["grp", "off-1"]


def test_inbox_cursor_follows_or_reports_gone(result):
    f = result["inbox"]["follow"]
    assert f["same"] == {"index": 2, "moved": False, "gone": False}
    # одиночная стала группой: курсор на группе с пометкой
    assert f["moved"] == {"index": 3, "moved": True, "gone": False}
    # пропала сама: снимок; убрал пользователь - просто следующая на том же месте
    assert f["gone"] == {"index": 4, "moved": False, "gone": True}
    assert f["expected"] == {"index": 2, "moved": False, "gone": False}
    assert f["empty"] == {"index": 0, "moved": False, "gone": True}
    assert f["emptyExpected"] == {"index": 0, "moved": False, "gone": False}
    assert f["start"] == {"index": 0, "moved": False, "gone": False}


def test_bulk_plan_offers_only_applicable_actions(result):
    p = result["inbox"]["plan"]
    assert p["recheck"] == ["server:1:home:sw-eol", "server:1:mem", "server:3:home:sw-eol"]
    # перезапуски контейнеров снуз не понимают: на время - без них, насовсем - с ними
    assert p["snooze"] == ["1|mem", "3|disk@1", "3|mem"]
    assert p["forever"] == ["1|mem", "2|docker_restarts", "3|disk@1", "3|mem"]
    assert p["untilNew"] == ["1|home:os@", "3|home:os@"]
    assert p["rows"] == {"recheck": 3, "snooze": 2, "forever": 3, "untilNew": 1}
    assert p["siteOnlyMute"] == {"recheck": 1, "snooze": 0, "forever": 0, "untilNew": 0}


def test_mutes_of_one_server_run_in_sequence(result):
    assert result["inbox"]["byServer"] == [["3|disk@1", "3|mem"], ["1|mem"]]


def test_inbox_keys(result):
    k = result["inbox"]["keys"]
    # стрелки без фокуса в списке не перехватываются: страница прокручивается как обычно
    assert k["plain"] == ["down", "up", None, None, "toggle", "open", "recheck", "mute", "known", None, None]
    for name in ("textInput", "search", "textarea", "select", "editable", "modal", "ctrl", "meta", "enterButton"):
        assert k[name] is None, name
    assert k["checkbox"] == "toggle"
    assert k["enterRow"] == "open"
    assert k["jOnButton"] == "down"
    assert result["inbox"]["textEntry"] == [False, True, False]


def test_inbox_arrows_only_in_list_and_checkbox_keys(result):
    i = result["inbox"]
    assert i["arrows"]["inList"] == ["down", "up"]
    assert i["arrows"]["header"] == [None, None]
    assert i["enterCheckbox"] is None
    assert i["xCheckbox"] == "toggle"
    assert i["altJ"] is None and i["ctrlJ"] is None


def test_snapshot_follows_live_row(result):
    s = result["snapshot"]
    assert s == {"same": True, "title": False, "age": False, "ids": False, "none": False}


def test_map_respects_section_rights(result):
    r = result["rights"]
    # srv:1, srv:2, srv:3 есть в строках, srv:4 - известная проблема, srv:5 учетке не виден
    assert r["limited"] == ["srv:1", "srv:2", "srv:3", "srv:4"]
    assert r["all"] == 2
    # у srv:3 первая строка - группа ПО в "Серверах"
    assert r["area"] == ["docker", "servers", None]


def test_sites_of_silent_server_fold_into_its_row(result):
    f = result["fold"]
    # сворачиваются, только если красная строка есть у каждого молчащего родителя: 14 ждет и srv 3, у
    # которого строки нет, 15 - родитель не молчит, 16 - строки нет, 17 - без родителей
    assert f["folded"] == [11, 12, 13]
    # сайт двух молчащих серверов виден в строке каждого
    assert f["byServer"] == [[1, ["shop.example.com", "blog.example.com", "api.example.net"]], [2, ["api.example.net"]]]
    assert f["none"] == 0
