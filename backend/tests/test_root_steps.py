"""Шаги "как исправить" под root (docker_risk, software) не верят отчету: его пишет агент без root, и
взломанный агент не должен через команду, которую скопирует админ, получить root. Негодное значение -
шаг без команды, чужой каталог, владелец или симлинк на ноде - скрипт останавливается до записи."""
import os
import re

import pytest

from app import compose_cmd, docker_risk, software
from tests import test_software as ts
from tests.root_sh import body, need_sh, run
from tests.test_docker_risk import _c, _rep, _srv
from tests.test_docker_risk_fix import _blocks, _cm, _cmd, _ids

SOCK = "/var/run/docker.sock"
# что подставляют вместо значения: подстановка shell (имя шло в echo "..."), конец строки с концом
# heredoc, команда e в sed, выход из кавычек, bidi
EVIL = ["$(touch PWNED)", "`touch PWNED`", "x\nKERVAX\ntouch PWNED\n", "x\ntouch PWNED", "x\rtouch PWNED",
        "web/e touch PWNED\n#", "web/e touch PWNED #", "x'; touch PWNED; '", 'x"; touch PWNED; "', "x|;e touch PWNED #",
        "\u202ePWNED", "PWNED/../x", "-ePWNED"]


def _all(steps) -> str:
    return "\n".join(s.get("cmd", "") for s in steps)


PATHS = ("dir", "files", "sock")


def _inert(steps, field) -> bool:
    """Вредное значение в команды не попало. Путь с пробелом или $ в имени бывает и честным: он стоит
    только внутри '...', для shell это текст, а скрипт сверит его с меткой."""
    for cmd in (s.get("cmd", "") for s in steps):
        if field in PATHS:
            cmd = re.sub(r"'[^'\n]*'", "", cmd)
            if "touch PWNED" in cmd or cmd.count("KERVAX") > 1:  # открывающий KERVAX - в кавычках
                return False
        elif "PWNED" in cmd:
            return False
    return True


def _risk(**bad) -> dict:
    """Контейнер с ключами от хоста, одно поле - вредное (caps видны только без privileged)."""
    cp = _cm("web", d="/srv/x", files="/srv/x/docker-compose.yml", project="x")
    cp.update({k: v for k, v in bad.items() if k in cp})
    return _c(bad.get("name", "bad-1"), "shop/web:1", priv="caps" not in bad, binds=[bad.get("sock", SOCK), "/etc"], ro=[],
              caps=bad.get("caps", ["SYS_ADMIN"]), compose=cp)


@pytest.mark.parametrize("evil", EVIL)
@pytest.mark.parametrize("field", ["name", "service", "project", "dir", "files", "sock", "caps"])
def test_docker_risk_gives_no_command_for_a_hostile_value(field, evil):
    val = {"dir": f"/srv/{evil}", "files": f"/srv/x/{evil}.yml", "sock": f"/srv/{evil}/docker.sock",
           "caps": [evil]}.get(field, evil)
    rep = _rep(_risk(**{field: val}), _c("good-1", "shop/web:1", priv=True, compose=_cm("web", d="/srv/y")))
    bad, good = sorted(_blocks(rep), key=lambda b: b["names"] == ["good-1"])
    assert _inert(bad["steps"], field)
    good_ids = ["bak", "priv_off", "up", "undo"]
    assert _ids(good) == good_ids and all("cmd" in s for s in good["steps"])  # соседу значение не мешает
    if field in PATHS and _ids(bad)[0] != "unsafe":
        return
    # карточка на месте: что менять - словами, где искать - docker inspect, если имя годится
    assert _ids(bad) == ["unsafe", "hand_caps" if field == "caps" else "hand_priv", "hand_sock", "hand_host", "hand_up", "alt_sock"]
    assert ("cmd" in bad["steps"][0]) is (field != "name")
    assert not bad["args"].get("dir") and "PWNED" not in bad["args"].get("caps", "")


def test_docker_risk_caps_only_names_reach_grep():
    [b] = _blocks(_rep(_c("a-1", "shop/web:1", caps=["SYS_ADMIN", "X|.*", "a\nid"], compose=_cm("web", d="/srv/x"))))
    assert b["args"]["caps"] == "SYS_ADMIN"
    assert body(_cmd(b, "caps_edit")) == ['grep -nE -- SYS_ADMIN "$f1" || true']
    [b] = _blocks(_rep(_c("a-1", "shop/web:1", caps=["$(id)"], compose=_cm("web", d="/srv/x"))))
    assert _ids(b) == ["unsafe", "hand_caps", "hand_up"]


def _fix(monkeypatch, c, key="grafana-13.1", rep=None):
    ts._tbl(monkeypatch)
    rep = _rep(c, _c("good", "nginx:1.27-alpine", compose=ts._compose(d="/srv/y", svc="web")))
    [b] = software.fix(ts._item(rep, key), rep, ts.NOW)
    return b


@pytest.mark.parametrize("evil", EVIL)
@pytest.mark.parametrize("field", ["name", "service", "project", "dir", "files", "image", "bind"])
def test_software_gives_no_command_for_a_hostile_value(monkeypatch, field, evil):
    if field == "image" and ("/" in evil or compose_cmd.IMAGE_REF.fullmatch("x" + evil)):
        pytest.skip("другой образ или обычный тег")
    cp = ts._compose(d="/srv/x", svc="web", proj="x")
    if field in cp:
        cp[field] = {"dir": f"/srv/{evil}", "files": f"/srv/x/{evil}.yml"}.get(field, evil)
    b = _fix(monkeypatch, _c(evil if field == "name" else "mon", "grafana/grafana:13.1.0" + (evil if field == "image" else ""),
                             binds=[f"/srv/{evil}"] if field == "bind" else [], compose=cp))
    assert _inert(b["steps"], field)
    if field in PATHS and _ids(b)[0] != "unsafe":
        return
    if field == "bind":  # тома скрипт узнает на ноде, из отчета в команду они не идут
        assert "c_data" in _ids(b) and "unsafe" not in _ids(b)
    else:
        assert _ids(b) == ["unsafe"] and ("cmd" in b["steps"][0]) is (field != "name")


@pytest.mark.parametrize("image,ver,key,ids", [
    ("postgres:12", None, "postgresql-12", ["path_postgresql", "unsafe"]),
    ("registry.example.com/shop/web:1", {"NGINX_VERSION": "1.27.4"}, "nginx-1.27", ["c_ci", "unsafe"]),
    ("sha256:0123abcd", {"NGINX_VERSION": "1.27.4"}, "nginx-1.27", ["c_dangling", "unsafe"]),
    ("shop-web", {"NGINX_VERSION": "1.27.4"}, "nginx-1.27", ["unsafe"]),
    ("nginx:latest", {"NGINX_VERSION": "1.27.4"}, "nginx-1.27", ["unsafe"]),
])
def test_software_keeps_the_card_in_every_mode(monkeypatch, image, ver, key, ids):
    ts._tbl(monkeypatch)
    for cp in ({}, None, ts._compose()):
        c = _c("$(touch PWNED)", image, **({"ver": ver} if ver else {}), **({} if cp is None else {"compose": cp}))
        [b] = software.fix(ts._item(_rep(c), key), _rep(c), ts.NOW)
        assert _ids(b) == ids and "cmd" not in _all(b["steps"]) and not _all(b["steps"]).strip()


def test_host_package_version_from_the_report(monkeypatch):
    ts._tbl(monkeypatch)
    rep = {"os": "Ubuntu 22.04.5 LTS"}
    for full in ("1.27.4-1~jammy\nid", "1.27.4$(id)", "1.27.4 evil"):
        host = [{"p": "nginx", "v": "1.27.4", "pkg": "nginx", "full": full}, {"p": "nodejs", "v": "18.20.4", "pkg": "nodejs", "full": full}]
        for key in ("nginx-1.27", "nodejs-18"):
            [b] = software.fix(ts._item(rep, key, host), rep, ts.NOW)
            assert "id\n" not in _all(b["steps"]) and "(id)" not in _all(b["steps"]) and "evil" not in _all(b["steps"])


def test_no_predictable_files_in_tmp(monkeypatch):
    ts._tbl(monkeypatch)
    rep = {"os": "Ubuntu 22.04.5 LTS"}
    host = [{"p": "php", "v": "7.4.33", "pkg": "php7.4-fpm", "full": "7.4.33-1+deb.sury.org+1"}]
    [b] = software.fix(ts._item(rep, "php-7.4", host), rep, ts.NOW)
    assert "/tmp" not in _all(b["steps"])


def test_a_hostile_value_does_not_break_the_server_card():
    for bad in ({"compose": {"service": ["x"], "dir": 5, "files": {}, "project": None}}, {"compose": {"dir": "/srv/x"}},
                {"name": "\ud800"}, {"name": ""}):
        c = _c("a-1", "shop/web:1", priv=True, binds=[SOCK]) | bad
        [x] = docker_risk.view(_srv(_rep(c)), fix=True)
        assert x["fix"]["steps"]


# --- прогон скриптов в sh ---------------------------------------------------------------------

YML = b"services:\n  web:\n    image: grafana/grafana:13.1.0\n    privileged: true\n  db:\n    privileged: true\n"
STOP_L, STOP_O = compose_cmd.STOP_LABELS, compose_cmd.STOP_OWNER


def _project(root):
    need_sh()
    (root / "stack").mkdir()
    y = root / "stack" / "docker-compose.yml"
    y.write_bytes(YML)
    return y


def _risk_block(*names):
    [b] = _blocks(_rep(*[_c(n, "shop/web:1", priv=True, compose=_cm("web" if i == 0 else "db", d="/app/stack"))
                         for i, n in enumerate(names)]))
    return b


def test_full_cycle_in_sh(tmp_path):
    y = _project(tmp_path)
    b = _risk_block("a-1", "a-2")
    env = {"L_SERVICE2": "db"}
    run(tmp_path, _cmd(b, "bak"), **env)
    assert (y.parent / "docker-compose.yml.bak-kervax-host-web+db").read_bytes() == YML
    assert run(tmp_path, _cmd(b, "priv_off"), **env)[-1] == "файл изменен"
    assert y.read_bytes() == YML.replace(b"privileged: true", b"privileged: false")
    assert run(tmp_path, _cmd(b, "up"), PRIV="false", **env)[-2:] == ["a-1: privileged снят", "a-2: privileged снят"]
    run(tmp_path, _cmd(b, "undo"), **env)
    assert y.read_bytes() == YML
    log = (tmp_path / "log").read_text(encoding="utf-8")
    calls = [x.split("docker-compose.yml ")[-1] for x in log.split("\n") if x.startswith("compose ")]
    assert calls[:2] == ["config -q", "up -d web db"] and calls[-1] == "up -d web db"
    assert len(list(y.parent.glob("docker-compose.yml.before-undo-*"))) == 1  # правка не потеряна


@pytest.mark.parametrize("env,why", [
    ({"L_DIR": "/srv/other"}, STOP_L), ({"L_PROJECT": "other"}, STOP_L), ({"L_FILES": "/app/stack/other.yml"}, STOP_L),
    ({"L_SERVICE": "other"}, STOP_L), ({"L_SERVICE2": "other"}, STOP_L), ({"L_DIR": "", "L_FILES": ""}, STOP_L),
    ({"GONE": "a-1"}, compose_cmd.STOP_NONE), ({"GONE": "a-1", "PS": "0a1 0b2"}, compose_cmd.STOP_NONE),
    ({"L_ENV": "/app/stack/a.env,/app/stack/b.env"}, compose_cmd.STOP_ENV),
    ({"L_ENV": "/app/stack/none.env"}, compose_cmd.STOP_FILES),
    ({"OWN_PATH": "*/stack", "OWNED": "999 990 drwxr-xr-x kervax kervax"}, STOP_O),
    ({"OWN_PATH": "*/docker-compose.yml", "OWNED": "999 990 -rw-r--r-- kervax kervax"}, STOP_O),
    ({"OWN_PATH": "*/stack", "OWNED": "0 0 drwxrwxrwx root root"}, STOP_O),      # открыт всем
    ({"OWN_PATH": "*/stack", "OWNED": "0 0 drwxrwxrwt root root"}, STOP_O),      # и со sticky
    ({"OWN_PATH": "*/stack", "OWNED": "1000 33 drwxrwxr-x bob www"}, STOP_O),    # чужая группа
    ({"OWN_PATH": "*/stack", "OWNED": "1000 990 drwxrwxr-x bob bob"}, STOP_O),   # в личной группе bob - kervax
    ({"OWN_PATH": "*/docker-compose.yml", "OWNED": "1000 1000 -rw-r--r-- bob bob"}, STOP_O),  # не владелец каталога
    ({"OWN_PATH": "*/stack*", "OWNED": "1000 33 drwxrwxr-x UNKNOWN UNKNOWN"}, STOP_O),
    ({"OWN_PATH": "*/stack", "OWNED": "0 0 drwxrwxr-x root root", "ACL": "1"}, STOP_O),  # setfacl u:kervax:rwx
    ({"OWN_PATH": "/", "OWNED": "0 0 drwxrwxrwx root root"}, STOP_O),            # родитель, а не сам каталог
    ({"OWN_PATH": "/", "OWNED": "999 990 drwxr-xr-x kervax kervax"}, STOP_O),
])
def test_script_stops_before_any_change(tmp_path, env, why):
    y = _project(tmp_path)
    b = _risk_block("a-1", "a-2")
    (y.parent / "docker-compose.yml.bak-kervax-host-web+db").write_bytes(b"old\n")
    for sid in ("bak", "priv_off", "up", "undo"):
        out = run(tmp_path, _cmd(b, sid), **({"L_SERVICE2": "db"} | env))
        assert why in out, sid
        assert y.read_bytes() == YML and (y.parent / "docker-compose.yml.bak-kervax-host-web+db").read_bytes() == b"old\n"
    assert "up -d" not in (tmp_path / "log").read_text(encoding="utf-8")


@pytest.mark.parametrize("owned", ["1000 1000 drwxrwxr-x bob bob", "5005 5005 drwxrwxr-x UNKNOWN UNKNOWN",
                                   "5005 6006 drwxr-xr-x UNKNOWN UNKNOWN"])
def test_project_of_a_user_passes(tmp_path, owned):
    """Каталог и файлы одного владельца, в том числе без имени (UNKNOWN): сверка по uid."""
    y = _project(tmp_path)
    run(tmp_path, _cmd(_risk_block("a-1"), "bak"), OWN_PATH="*/stack*", OWNED=owned)
    assert (y.parent / "docker-compose.yml.bak-kervax-host-web").read_bytes() == YML


def _link(at, to, is_dir=False):
    try:
        os.symlink(to, at, target_is_directory=is_dir)
    except OSError:
        pytest.skip("нет прав на симлинки")


def test_symlink_in_place_of_the_backup_is_replaced(tmp_path):
    y = _project(tmp_path)
    (tmp_path / "target").write_bytes(b"secret\n")
    _link(y.parent / "docker-compose.yml.bak-kervax-host-web", tmp_path / "target")
    run(tmp_path, _cmd(_risk_block("a-1"), "bak"))
    assert (tmp_path / "target").read_bytes() == b"secret\n"
    assert (y.parent / "docker-compose.yml.bak-kervax-host-web").read_bytes() == YML


def test_symlinked_project_dir(tmp_path):
    """Каталог-симлинк на честное место: шаги идут, а после up в метках уже настоящий путь - откат тоже.
    Симлинк на каталог kervax - стоп."""
    need_sh()
    real = tmp_path / "real"
    real.mkdir()
    (real / "docker-compose.yml").write_bytes(YML)
    _link(tmp_path / "stack", real, True)
    b = _risk_block("a-1")
    run(tmp_path, _cmd(b, "bak"))
    assert run(tmp_path, _cmd(b, "priv_off"))[-1] == "файл изменен"
    undo = _cmd(b, "undo")
    assert run(tmp_path, undo, L_DIR="/app/stack/../real")[-1] == STOP_L  # просто другая строка не подходит
    # вместо /app/stack в метках - настоящий путь
    after = 'L_DIR=$(readlink -f /app/stack) L_FILES=$(readlink -f /app/stack)/docker-compose.yml; export L_DIR L_FILES\n'
    run(tmp_path, after + undo)
    assert (real / "docker-compose.yml").read_bytes() == YML
    assert STOP_O in run(tmp_path, _cmd(b, "bak"), OWN_PATH="*/real", OWNED="999 990 drwxr-xr-x kervax kervax")


def test_old_agent_script_takes_labels_on_the_node(monkeypatch, tmp_path):
    y = _project(tmp_path)
    ts._tbl(monkeypatch)
    rep = _rep(_c("mon", "grafana/grafana:13.1.0"))
    [b] = software.fix(ts._item(rep, "grafana-13.1"), rep, ts.NOW)
    cmd = ts._cmd(b)
    assert _ids(b) == ["hint_grafana", "c_find", "c_data", "c_bak", "img_set", "c_up", "c_undo_data", "c_rm"]
    for files in ("/app/stack/docker-compose.yml", "docker-compose.yml"):  # compose v1 пишет имя без пути
        y.write_bytes(YML)
        (y.parent / "docker-compose.yml.bak-kervax-upd-web").unlink(missing_ok=True)
        run(tmp_path, cmd["c_bak"], L_FILES=files)
        assert (y.parent / "docker-compose.yml.bak-kervax-upd-web").read_bytes() == YML
        assert run(tmp_path, cmd["img_set"], L_FILES=files)[-1] == "образ заменен"
        assert b"grafana/grafana:13.2\n" in y.read_bytes()
    assert run(tmp_path, cmd["c_up"], IMG="grafana/grafana:13.2")[-1] == "контейнер на новом образе"
    assert 'compose -p stack --project-directory ' in (tmp_path / "log").read_text(encoding="utf-8")
    y.write_bytes(YML)
    # не из compose, каталог kervax - стоп, файл цел. Файлов несколько - своя фраза, а не "метки не совпали"
    assert compose_cmd.STOP_MANY in run(tmp_path, cmd["img_set"], L_FILES="/app/stack/docker-compose.yml,/app/stack/b.yml")
    assert STOP_L in run(tmp_path, cmd["img_set"], L_DIR="", L_FILES="", L_SERVICE="", L_PROJECT="")
    assert STOP_O in run(tmp_path, cmd["img_set"], OWN_PATH="*/stack", OWNED="999 990 drwxr-xr-x kervax kervax")
    assert y.read_bytes() == YML
