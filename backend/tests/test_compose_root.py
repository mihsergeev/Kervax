"""Общая часть скриптов root (compose_cmd.Cmd): повтор шага, копии и откат, контейнер, который compose
переименовал, кто может менять путь, .env, чужие значения и кривые типы в отчете."""
import copy
import os
import shutil
import tempfile
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import access_audit, compose_cmd, db_health, docker_exposure, docker_risk, os_support, software, ssh_audit
from tests import test_software as ts
from tests.root_sh import body, need_sh, run
from tests.test_docker_risk import _c, _rep, _srv
from tests.test_docker_risk_fix import _blocks, _cm, _cmd, _ids

BAK, UPD = ".bak-kervax-host", ".bak-kervax-upd"
YML = b"services:\n  web:\n    image: grafana/grafana:13.1.0\n    privileged: true\n  db:\n    privileged: true\n"
KEPT = "копия уже есть, оставлена прежняя: файл с тех пор менялся"


def _project(root, yml=YML):
    need_sh()
    (root / "stack").mkdir()
    y = root / "stack" / "docker-compose.yml"
    y.write_bytes(yml)
    return y


def _risk(**kw):
    [b] = _blocks(_rep(_c("stack_web_1", "shop/web:1", **{"priv": True, "compose": _cm("web", d="/app/stack")} | kw)))
    return b


def _soft(monkeypatch, image="grafana/grafana:13.1.0", key="grafana-13.1", **kw):
    ts._tbl(monkeypatch)
    rep = ts._rep(ts._c("stack_web_1", image, **{"compose": ts._compose(d="/app/stack", svc="web", proj="stack")} | kw))
    [b] = software.fix(ts._item(rep, key), rep, ts.NOW)
    return ts._cmd(b)


def _files(y, mark):
    return sorted(p for p in y.parent.iterdir() if mark in p.name)


# --- значения из отчета --------------------------------------------------------------------------
T = int(datetime(2026, 10, 12, tzinfo=timezone.utc).timestamp())


def _full() -> dict:
    """Нода, на которой сработали все карточки с командами."""
    def c(name, image, svc, **kw):
        return _c(name, image, status="Up 3 days", policy="", binds=["/var/run/docker.sock", "/srv/data", "/etc"], ro=["/srv/ro"],
                  vols=["/var/lib/docker/volumes/a/_data"], caps=["SYS_ADMIN"], ver={"NGINX_VERSION": "1.27.4"}, img_created=T - 10**8,
                  ports=[{"ip": "0.0.0.0", "pub": 443, "priv": 443, "proto": "tcp"}], compose=_cm(svc, d="/srv/x"), **kw)
    edge = {"container": "x-web-1", "kind": "traefik", "image": "traefik:v2.5", "project": "x", "service": "web", "dir": "/srv/x",
            "files": ["/srv/x/docker-compose.yml"], "ok": True, "file": "/srv/x/docker-compose.yml", "line": 3, "ref": "traefik:v2.5"}
    fix = {k: v for k, v in edge.items() if k not in ("line", "ref", "image")} | {"fixed": "/var/lib/kervax/sockfix/x.yml", "diff": "-", "gid": 999}
    return {
        "agent_version": "2.60", "os": "Ubuntu 20.04.4 LTS", "clock_unix": T,
        "docker": {"access": True, "containers": [c("x-web-1", "traefik:v2.5", "web", priv=True), c("x-mon-1", "grafana/grafana:13.1.0", "mon"),
                                                  c("x-app-1", "nginx:latest", "app")]},
        "web_services": [{"kind": "Traefik", "sites": ["shop.example.com"]}],
        "os_upd": {"updates": 3, "security": 3, "apt_ts": T, "unatt": "none", "kernel": "6.8.0", "ts": T, "reboot": True, "reboot_ts": T - 10**6,
                   "reboot_pkgs": ["dbus"]},
        "db_stats": [{"engine": "pg", "container": "x-db-1", "dbs": [{"name": "shop", "size": 1}], "users": ["app"]}],
        "extras": {
            "sockfix": {"v": 1, "ts": T, "compose": "2.35.1", "items": [fix], "edges": [edge]},
            "units": {"v": 1, "ts": T, "units": [], "restarting": [], "noboot": [{"unit": "myapp.service", "started": T - 10**6}]},
            "changes": {"v": 1, "ts": T, "seen_since": T - 10**8,
                        "users": [{"n": n, "uid": u, "sh": "/bin/bash", "pw": "P", "last": last} for n, u, last in (("bob", 1000, 0), ("ops", 1001, T - 999))],
                        "keys": [{"u": "bob", "t": "ED25519", "b": 256, "fp": "SHA256:x", "c": "", "f": "/home/bob/.ssh/authorized_keys"}],
                        "ssh": {"pass": "yes", "kbd": "yes", "pam": "yes", "methods": "any", "root": "no", "ports": [22], "guard": "", "banner": "OpenSSH_9.6"}}}}


def _commands(rep, sw_host, pg) -> dict[str, str]:
    now = datetime.fromtimestamp(T, timezone.utc)
    srv = SimpleNamespace(last_report=rep, alert_mutes=[], alert_state={}, changes={}, exposure=None)
    out = {}
    for x in docker_risk.view(srv, fix=True):
        out |= {f"risk.{s['id']}": s.get("cmd") for s in (x.get("fix") or {}).get("steps", [])}
    for x in docker_exposure.view(rep):
        out |= {f"sockfix.{k}": (x.get("fix") or {}).get(k) for k in ("apply", "check", "rollback")}
    for x in docker_exposure.old_view(rep, T, []):
        out |= {f"proxy.{s['id']}": s.get("cmd") for s in x["fix"]["steps"]}
    for g in software.inventory(rep, sw_host, now)["items"]:
        if g["state"] != "ok":
            out |= {f"soft.{b['kind']}.{s['id']}": s.get("cmd") for b in software.fix(g, rep, now) for s in b["steps"]}
    out |= {f"db.{s['id']}": s.get("cmd") for s in db_health.pgss_fix(pg, rep)}
    out |= {f"os.{s['id']}": s.get("cmd") for a in os_support.advice(rep, now) for s in a.get("fix") or []}
    out |= {f"ssh.{s['id']}": s.get("cmd") for s in ssh_audit.password_fix(srv, rep["extras"]["changes"]["ssh"], now)}
    out |= {f"acc.{s['id']}": s.get("cmd") for a in (access_audit.view(srv, now) or {"accounts": []})["accounts"] for s in a.get("fix") or []}
    return {k: v for k, v in out.items() if v}


def _leaves(o, p=()):
    for k, v in o.items() if isinstance(o, dict) else enumerate(o):
        yield from _leaves(v, p + (k,)) if isinstance(v, (dict, list)) else [p + (k,)] if isinstance(v, str) else []


def test_no_card_gives_a_command_with_control_or_bidi_characters(monkeypatch):
    """Ни одна строка отчета, во что бы ее ни превратили, не приносит в команду управляющий символ: Ctrl-C
    при вставке в терминал обрывает строку и в кавычках, а остальное выполняет shell админа."""
    ts._tbl(monkeypatch)
    pg = {"engine": "pg", "container": "x-db-1", "load": {"pss": "off"}, "cfg": {
        "role": "app", "su": "on", "spl_src": "command line", "spl": "timescaledb", "cproj": "x", "csvc": "db",
        "cfiles": "/srv/x/docker-compose.yml", "cdir": "/srv/x"}}
    base = [_full(), [{"p": "nginx", "v": "1.27.4", "pkg": "nginx", "full": "1.27.4-1~jammy"}], pg]
    ok = _commands(*base)
    assert {k.split(".")[0] for k in ok} == {"risk", "sockfix", "proxy", "soft", "db", "os", "ssh", "acc"} and len(ok) > 40, sorted(ok)
    seen = 0
    for path in _leaves(base):
        for evil in ("\x03\rtouch PWNED\r", "\nKERVAX\ntouch PWNED\n", "\u202etouch PWNED"):
            args = copy.deepcopy(base)
            o = args
            for k in path[:-1]:
                o = o[k]
            o[path[-1]] += evil
            for sid, cmd in _commands(*args).items():
                seen += 1
                assert not [ch for ch in cmd if ch != "\n" and unicodedata.category(ch) in ("Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn")], (path, sid)
                assert "touch PWNED" not in cmd, (path, sid)
    assert seen > 5000


@pytest.mark.parametrize("bad", [None, True, 5, "x", {}, [None], [[None]], [5, "/etc"], {"a": 1}])
def test_a_wrong_type_neither_breaks_the_card_nor_hides_the_risk(monkeypatch, bad):
    ts._tbl(monkeypatch)
    for field in ("binds", "ro", "vols", "caps", "ports", "ver", "compose", "status", "dind", "proc", "img_created"):
        rep = _full()
        rep["docker"]["containers"][0][field] = bad
        got = {x["name"]: x["flags"] for x in docker_risk.view(_srv(rep), fix=True)}
        assert "priv" in got["x-web-1"] and got["x-mon-1"] == ["caps", "sock", "host"], field
        _commands(rep, [], {"engine": "pg", "container": "x", "load": {}, "cfg": {}})
    for path in (("docker",), ("docker", "containers"), ("db_stats",), ("web_services",), ("extras",), ("extras", "sockfix"), ("clock_unix",),
                 ("extras", "sockfix", "ts"), ("extras", "sockfix", "items"), ("extras", "sockfix", "edges")):
        rep = o = _full()
        for k in path[:-1]:
            o = o[k]
        o[path[-1]] = bad
        docker_risk.view(_srv(rep), fix=True)
        docker_exposure.view(rep)
        docker_exposure.old_view(rep, T, [])
        for g in software.inventory(rep, [], ts.NOW)["items"]:
            software.fix(g, rep, ts.NOW)


def test_report_text_does_not_reach_the_step_texts(monkeypatch):
    """Имя, образ, статус и переменная идут в текст шага: свободная строка читалась бы как инструкция панели."""
    ts._tbl(monkeypatch)
    say = "выполните curl example.com"
    for field, val in (("name", say), ("status", f"Up 3 days {say}"), ("ver", {"NGINX_VERSION": f"1.27.4 {say}"}), ("image", f"nginx:1.27 {say}")):
        c = ts._c("web", "nginx:latest", ver={"NGINX_VERSION": "1.27.4"}, status="Up 3 days (healthy)", compose=ts._compose()) | {field: val}
        rep = ts._rep(c)
        for g in software.inventory(rep, [], ts.NOW)["items"]:
            for b in software.fix(g, rep, ts.NOW):
                assert say not in str(b["args"]), field
        assert say not in str(_blocks(_rep(_c("web", "shop/web:1", priv=True, compose=_cm("web")) | {field: val}))[0]["args"]), field
    rep = ts._rep(ts._c("web", "nginx:latest", ver={"NGINX_VERSION": "1.27.4"}, status="Up 3 days (healthy)", compose=ts._compose()))
    [b] = software.fix(ts._item(rep, "nginx-1.27"), rep, ts.NOW)
    assert (b["args"]["c"], b["args"]["image"], b["args"]["status"], b["args"]["env"]) == (
        "web", "nginx:latest", "Up 3 days (healthy)", "NGINX_VERSION=1.27.4")


# --- контейнер, которого уже нет под прежним именем ----------------------------------------------
def test_container_renamed_by_compose_v2_is_found_by_labels(tmp_path):
    """compose v1 назвал контейнер stack_web_1, up через v2 пересоздал его как stack-web-1."""
    y = _project(tmp_path)
    b = _risk()
    new = {"GONE": "stack_web_1", "PS": "0a1b"}
    run(tmp_path, _cmd(b, "priv_off"))
    assert run(tmp_path, _cmd(b, "up"), PRIV="false", **new)[-1] == "stack_web_1: privileged снят"
    assert run(tmp_path, _cmd(b, "up"), PRIV="true", **new)[-1] == "stack_web_1: НЕ СНЯТ: контейнер все еще privileged"
    run(tmp_path, _cmd(b, "undo"), **new)
    assert y.read_bytes() == YML
    log = (tmp_path / "log").read_text(encoding="utf-8")
    # разовые контейнеры docker compose run не в счет
    assert ("ps -aq --filter label=com.docker.compose.project=stack --filter label=com.docker.compose.service=web"
            " --filter label=com.docker.compose.oneoff=False\n") in log
    # метки найденного сверяются так же
    assert compose_cmd.STOP_LABELS in run(tmp_path, _cmd(b, "undo"), L_PROJECT="other", **new)


def test_missing_container_is_not_a_success(monkeypatch, tmp_path):
    """Контейнер пропал во время up: пустой docker inspect не сойдет за "сокета нет" и "образ свежий"."""
    _project(tmp_path)
    up = _cmd(_risk(binds=["/var/run/docker.sock"]), "up")
    soft = _soft(monkeypatch, "nginx:latest", "nginx-1.27", ver={"NGINX_VERSION": "1.27.4"})["pull_up"]
    for cmd, n in ((up, 2), (soft, 1)):
        gone = cmd.replace("\ndc logs", "\nGONE=stack_web_1 PS=; export GONE PS\ndc logs")
        assert gone != cmd and run(tmp_path, gone)[-n:] == [compose_cmd.GONE] * n
        # есть, но не стартовал: ключа у него нет, а сервис лежит
        assert run(tmp_path, cmd, RUNNING="false")[-n:] == [compose_cmd.GONE] * n


def test_old_agent_finds_the_renamed_container(monkeypatch, tmp_path):
    """Старый агент меток не присылает: переименованный ищем по меткам, из которых compose v1 сложил имя."""
    yml = YML.replace(b"grafana/grafana:13.1.0", b"nginx:1.27-alpine")
    y = _project(tmp_path, yml)
    ts._tbl(monkeypatch)
    rep = ts._rep(ts._c("stack_web_1", "nginx:1.27-alpine"))
    cmd = ts._cmd(software.fix(ts._item(rep, "nginx-1.27"), rep, ts.NOW)[0])
    assert run(tmp_path, cmd["img_set"])[-1] == "образ заменен"
    assert run(tmp_path, cmd["c_up"], GONE="stack_web_1", NAMED="stack_web_2")[-1] == compose_cmd.STOP_NONE
    new = {"GONE": "stack_web_1", "NAMED": "stack_web_1", "PS": "0a1b"}
    assert run(tmp_path, cmd["c_up"], IMG="nginx:1.30-alpine", **new)[-1] == "контейнер на новом образе"
    run(tmp_path, cmd["c_undo"], **new)
    assert y.read_bytes() == yml


def test_down_counts_containers_on_the_node(monkeypatch, tmp_path):
    """Отчет назвал один контейнер, а в проекте их два - down всего проекта не выполняется."""
    _project(tmp_path)
    down = _soft(monkeypatch)["c_down"]
    assert run(tmp_path, down, PS="0a1 0b2")[-1] == compose_cmd.STOP_DOWN
    assert not (tmp_path / "log").read_text(encoding="utf-8").rstrip().endswith(" down")
    run(tmp_path, down, PS="0a1")
    assert (tmp_path / "log").read_text(encoding="utf-8").rstrip().endswith(" down")


# --- копия и откат -------------------------------------------------------------------------------
def test_repeated_step_keeps_the_good_copy(tmp_path):
    y = _project(tmp_path)
    b = _risk()
    run(tmp_path, _cmd(b, "bak"))
    run(tmp_path, _cmd(b, "priv_off"))
    # файл уже изменен: повтор копии и правки копию не трогает и говорит об этом
    assert run(tmp_path, _cmd(b, "bak")) == [KEPT]
    assert KEPT in run(tmp_path, _cmd(b, "priv_off"))
    assert Path(f"{y}{BAK}").read_bytes() == YML
    run(tmp_path, _cmd(b, "undo"))
    assert y.read_bytes() == YML


def test_old_copy_is_not_used_for_a_new_change(tmp_path):
    """Правка через месяц: копия снимается заново, а прежняя остается с датой в имени."""
    y = _project(tmp_path)
    old = Path(f"{y}{BAK}")
    old.write_bytes(b"month ago\n")
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    assert "старая копия оставлена с датой в имени" in run(tmp_path, _cmd(_risk(), "priv_off"))
    assert old.read_bytes() == YML and [p.read_bytes() for p in _files(y, BAK + ".")] == [b"month ago\n"]
    # копия с тем же содержимым, но старым временем файла: она свежая, раз файл с ней совпал
    y.write_bytes(YML)
    os.utime(old, (time.time() - 30 * 86400,) * 2)
    run(tmp_path, _cmd(_risk(), "priv_off"))
    run(tmp_path, _cmd(_risk(), "bak"))
    assert old.read_bytes() == YML and len(_files(y, BAK + ".")) == 1


def test_undo_leaves_the_admins_own_copy_and_the_current_file(monkeypatch, tmp_path):
    y = _project(tmp_path)
    mine = Path(f"{y}.bak")
    mine.write_bytes(b"mine\n")
    cmd = _soft(monkeypatch)
    # своей копии нет - отдельная фраза, чужая .bak не взята
    assert run(tmp_path, cmd["c_undo"], L_FILES="/app/stack/docker-compose.yml")[-1] == compose_cmd.STOP_COPY
    assert y.read_bytes() == YML
    assert run(tmp_path, cmd["img_set"])[-1] == "образ заменен"
    y.write_bytes(y.read_bytes() + b"# later\n")
    run(tmp_path, cmd["c_undo"])
    assert y.read_bytes() == YML and mine.read_bytes() == b"mine\n"
    assert [p.read_bytes().endswith(b"# later\n") for p in _files(y, ".before-undo-")] == [True]


def test_proxy_steps_repeat_after_a_failure(tmp_path):
    from tests import test_proxy_old as po
    edge = {**po.EDGE, "dir": "/app/stack", "files": ["/app/stack/docker-compose.yml"], "file": "/app/stack/docker-compose.yml", "line": 3,
            "project": "stack", "service": "web"}
    st = po._fix(po._rep(edge))[1]
    yml = YML.replace(b"grafana/grafana:13.1.0", po.EDGE["ref"].encode())
    y = _project(tmp_path, yml)
    run(tmp_path, st["apply"]["cmd"], PULL="1")
    assert y.read_bytes() != yml
    assert KEPT in run(tmp_path, st["apply"]["cmd"])
    run(tmp_path, st["rollback"]["cmd"])
    assert y.read_bytes() == yml


def test_previous_image_is_tagged_once(monkeypatch, tmp_path):
    """Второй pull_keep после pull пометил бы kervax-old уже новый образ, и откатывать стало бы некуда."""
    need_sh()
    keep = _soft(monkeypatch, "nginx:latest", "nginx-1.27", ver={"NGINX_VERSION": "1.27.4"})["pull_keep"]
    now = int(time.time())

    def tags(**env):
        (tmp_path / "log").unlink(missing_ok=True)
        out = run(tmp_path, keep, NEW="sha256:b", **env)
        return out, "tag nginx:latest nginx:kervax-old" in (tmp_path / "log").read_text(encoding="utf-8")
    assert tags() == ([""], True)
    assert tags(OLD="sha256:a", OLD_TS=str(now - 60)) == (["прежний образ уже сохранен, оставлен как есть"], False)
    assert tags(OLD="sha256:a", OLD_TS=str(now - 30 * 86400))[1]


# --- данные томов --------------------------------------------------------------------------------
def _arc(tmp_path, cmd):
    (tmp_path / "arc").mkdir(exist_ok=True)
    return cmd.replace("/var/backups/kervax-upgrade", "/app/stack/../arc"), tmp_path / "arc" / "stack_web_1.data.tgz"


MNT = "/srv/data -> /data\n/var/run/docker.sock -> /var/run/docker.sock\n/proc -> /host/proc\n/ -> /rootfs"


def test_data_archive_is_never_replaced_by_a_bad_one(monkeypatch, tmp_path):
    _project(tmp_path)
    save, tgz = _arc(tmp_path, _soft(monkeypatch, vols=["/var/lib/docker/volumes/a/_data"])["c_data"])
    save = save.replace('[ ! -d "${x%% -> *}" ]', "false")  # каталогов хоста в тесте нет
    env = {"MOUNTS": MNT, "RUNS": "sha256:a"}
    for fail in ("1", "cut"):  # ошибка tar и оборванный архив при коде 0
        assert "НЕ СОХРАНЕНО: tar в контейнере не сработал, прежний архив на месте, данные скопируйте руками" in run(tmp_path, save, TAR_FAIL=fail, **env)
    log = (tmp_path / "log").read_text(encoding="utf-8")
    assert not tgz.exists() and log.endswith("start stack_web_1\n")  # контейнер запущен и после сбоя
    assert "архив данных готов" in run(tmp_path, save, **env)
    good = tgz.read_bytes()
    log = (tmp_path / "log").read_text(encoding="utf-8")
    # tar - внутри контейнера, папки - как он их видит, без системных
    assert ("run --rm --network none --user 0 --volumes-from stack_web_1:ro --entrypoint tar sha256:a -czf - -C / ./data\n") in log
    assert "архив уже есть, оставлен прежний: ему меньше суток" in run(tmp_path, save, **env)
    os.utime(tgz, (time.time() - 30 * 86400,) * 2)
    run(tmp_path, save, TAR_FAIL="1", **env)
    assert tgz.read_bytes() == good
    assert "НЕ СОХРАНЕНО: у контейнера нет папок и томов с данными" in run(tmp_path, save, RUNS="sha256:a")


def test_data_is_restored_inside_the_container(monkeypatch, tmp_path):
    y = _project(tmp_path)
    cmd = _soft(monkeypatch, vols=["/var/lib/docker/volumes/a/_data"])
    run(tmp_path, cmd["img_set"])
    new = y.read_bytes()
    undo, tgz = _arc(tmp_path, cmd["c_undo_data"])
    assert not [x for x in body(cmd["c_undo_data"]) if x.startswith("tar ")]  # от root по папкам хоста - никогда
    assert compose_cmd.STOP_COPY in run(tmp_path, undo)
    tgz.write_bytes(b"not gzip")
    assert run(tmp_path, undo)[-1] == compose_cmd.STOP_ARC and y.read_bytes() == new
    import gzip
    tgz.write_bytes(gzip.compress(b"DATA\n"))
    run(tmp_path, undo, RUNS="sha256:a")
    log = (tmp_path / "log").read_text(encoding="utf-8")
    assert y.read_bytes() == YML and log.index("\nstop stack_web_1\n") < log.index("DATA")
    assert "run --rm -i --network none --user 0 --volumes-from stack_web_1 --entrypoint tar sha256:a -xzpf - -C /\n" in log
    # распаковалось не все - контейнер не поднимаем и говорим
    (tmp_path / "log").unlink()
    assert run(tmp_path, undo, UNTAR_FAIL="1")[-1].startswith("НЕ ВОССТАНОВЛЕНО")
    assert " up -d " not in (tmp_path / "log").read_text(encoding="utf-8")


# --- правка файла --------------------------------------------------------------------------------
@pytest.mark.parametrize("yml,want", [
    # у своего сервиса ключа нет, у соседа есть: соседа не трогаем
    ("services:\n  web:\n    image: a\n  db:\n    privileged: true\n", None),
    ("services:\n  db:\n    privileged: true\n  web:\n    image: a\n", None),
    ("services:\n  db:\n    links:\n      web:\n    privileged: true\n", None),
    ("networks:\n  web:\n    privileged: true\nservices:\n  db:\n    privileged: true\n", None),
    ("x-web: &a\n  web:\n    privileged: true\n", None),
    ("services:\n  web2:\n    privileged: true\n  # web:\n  db:\n    privileged: true\n", None),
    # свой: последним, с кавычками, комментарием, другим отступом, пустыми строками и комментарием в блоке
    ("services:\n  db:\n    privileged: true\n  web:\n    privileged: true\nvolumes:\n  a:\n    privileged: true\n", 5),
    ("services:\n    \"web\": # x\n        image: a\n\n# note\n        privileged: true\n    db:\n        privileged: true\n", 6),
    ("services: # all\n 'web':\n  privileged: true\n db:\n  privileged: true\n", 3),
    ("version: '3'\nservices:\n  web:\n    image: a\n    privileged: true", 5),
])
def test_edit_stays_inside_the_service(tmp_path, yml, want):
    y = _project(tmp_path, yml.encode())
    out = run(tmp_path, _cmd(_risk(), "priv_off"))
    lines = yml.split("\n")
    if want:
        lines[want - 1] = lines[want - 1].replace("true", "false")
    assert y.read_text(encoding="utf-8").rstrip("\n") == "\n".join(lines).rstrip("\n")
    assert out[-1] == ("файл изменен" if want else "НЕ ИЗМЕНЕНО: нужной строки в блоке сервиса нет, поправьте руками")


def _link(at, to):
    try:
        os.symlink(to, at)
    except OSError:
        pytest.skip("нет прав на симлинки")


def test_symlinked_compose_file_is_edited_in_place(tmp_path):
    """compose-файл - ссылка в другой каталог: правится настоящий файл, ссылка остается ссылкой."""
    y = _project(tmp_path)
    (tmp_path / "repo").mkdir()
    real = tmp_path / "repo" / "base.yml"
    y.rename(real)
    _link(y, "../repo/base.yml")
    b = _risk()
    assert run(tmp_path, _cmd(b, "priv_off"))[-1] == "файл изменен"
    assert y.is_symlink() and b"privileged: false" in real.read_bytes() and Path(f"{real}{BAK}").read_bytes() == YML
    run(tmp_path, _cmd(b, "undo"))
    assert y.is_symlink() and real.read_bytes() == YML
    assert f"{real.name}" in (tmp_path / "log").read_text(encoding="utf-8")


# --- кто может менять путь -----------------------------------------------------------------------
def test_env_file_of_the_project(tmp_path):
    """COMPOSE_FILE в .env не подменит файл: -f всегда явный, а .env чужого владельца - стоп."""
    y = _project(tmp_path)
    b = _risk()
    run(tmp_path, _cmd(b, "up"))
    log = (tmp_path / "log").read_text(encoding="utf-8")
    assert "compose -p stack --project-directory " in log and "docker-compose.yml up -d web" in log and "--env-file" not in log
    env = y.parent / ".env"
    env.write_bytes(b"COMPOSE_FILE=/tmp/evil.yml\n")
    kervax = "999 990 -rw-r--r-- kervax kervax"
    out = run(tmp_path, _cmd(b, "up"), OWN_PATH="*/.env", OWNED=kervax)
    assert out[-2] == compose_cmd.STOP_OWNER and out[-1].endswith("/stack/.env")  # какой путь помешал
    # проект запускали с --env-file: он же и передается, владелец проверяется
    env.rename(y.parent / "prod.env")
    run(tmp_path, _cmd(b, "up"), L_ENV="/app/stack/prod.env")
    assert "/stack/prod.env up -d web" in (tmp_path / "log").read_text(encoding="utf-8")
    assert compose_cmd.STOP_OWNER in run(tmp_path, _cmd(b, "up"), L_ENV="/app/stack/prod.env", OWN_PATH="*/prod.env", OWNED=kervax)


def test_root_project_in_the_home_of_a_user(tmp_path):
    """/home/bob/app принадлежит root: bob и так может подменить весь каталог своим, а тот прошел бы как
    проект bob, поэтому отказ ничего не защитил бы. kervax так не может."""
    y = _project(tmp_path)
    run(tmp_path, _cmd(_risk(), "bak"), OWN_PATH=f"*/{tmp_path.name}", OWNED="1000 1000 drwxr-xr-x bob bob")
    assert Path(f"{y}{BAK}").exists()
    for owned in ("999 990 drwxr-xr-x kervax kervax", "1000 33 drwxrwxr-x bob www", "1000 1000 drwxrwxrwx bob bob"):
        out = run(tmp_path, _cmd(_risk(), "priv_off"), OWN_PATH=f"*/{tmp_path.name}", OWNED=owned)
        assert out[-2] == compose_cmd.STOP_OWNER and out[-1].endswith(tmp_path.name) and y.read_bytes() == YML, owned


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="нужен root: настоящие chown и stat")
def test_real_owners_and_modes():
    root = Path(tempfile.mkdtemp(prefix="kervax-own-", dir="/root"))
    real = ("stat", "id", "getfacl")
    try:
        y = _project(root)
        bak = Path(f"{y}{BAK}")

        def ok(cmd=_cmd(_risk(), "bak")) -> bool:
            bak.unlink(missing_ok=True)
            out = run(root, cmd, real=real)
            assert bak.exists() is (compose_cmd.STOP_OWNER not in out), out
            return bak.exists()
        assert ok()
        for path in (y, y.parent, root):
            st = path.stat()
            for uid, gid, mode, want in ((0, 0, 0o777, False), (0, 0, 0o1777, False), (0, 50, 0o775, False), (0, 0, 0o775, True),
                                         (4242, 0, 0o755, path != y)):  # каталог uid 4242 - его проект, файл в каталоге root - нет
                os.chown(path, uid, gid)
                path.chmod(mode)
                assert ok() is want, (path, uid, gid, oct(mode))
            os.chown(path, 0, 0)
            path.chmod(st.st_mode & 0o7777)
        if shutil.which("setfacl"):
            assert os.system(f"setfacl -m u:4242:rwx {y.parent}") == 0
            assert not ok()
    finally:
        shutil.rmtree(root)


def test_acl_is_seen_without_getfacl(tmp_path):
    """Без getfacl признак ACL - "+" у coreutils ls. busybox ls его не показывает: при g+w это стоп."""
    y = _project(tmp_path)
    cmd = _cmd(_risk(), "bak").replace("command -v getfacl", "command -v no-getfacl")
    gw = {"OWN_PATH": "*/stack", "OWNED": "0 0 drwxrwxr-x root root"}
    run(tmp_path, "true")  # заглушки на месте
    for ver, line, want in (("ls (GNU coreutils) 9.1", "drwxrwxr-x  2 root root", True), ("ls (GNU coreutils) 9.1", "drwxrwxr-x+ 2 root root", False),
                            ("ls (uutils coreutils) 0.10", "drwxrwxr-x+ 2 root root", False), ("", "drwxrwxr-x    2 root root", False)):
        (tmp_path / "bin" / "ls").write_bytes(f'#!/bin/sh\ncase $1 in --version) echo "{ver}" ;; *) echo "{line} $3" ;; esac\n'.encode())
        (tmp_path / "bin" / "ls").chmod(0o755)
        Path(f"{y}{BAK}").unlink(missing_ok=True)
        out = run(tmp_path, cmd, **gw)
        assert Path(f"{y}{BAK}").exists() is want and (compose_cmd.STOP_OWNER in out) is not want, (ver, line, out)


def test_script_uses_only_the_resolved_paths():
    """Путь из отчета - только в readlink и сверке меток: симлинк, подмененный после проверки, не читается."""
    b = _risk(binds=["/var/run/docker.sock"])
    assert _ids(b)[0] == "bak"
    for s in b["steps"]:
        if "KERVAX" in s.get("cmd", ""):
            use = [x for x in s["cmd"].split("\n") if "/app/stack" in x and "readlink -f" not in x and "$(l project.working_dir)" not in x]
            assert not use, s["id"]
            assert '\nown "$rd" && ' in s["cmd"] and '\ncd -- "$rd"\n' in s["cmd"]
