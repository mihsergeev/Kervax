"""Значения из отчета ноды, которые панель подставляет в команды для копирования: имя с переводом
строки в конце, ключ вместо имени или адрес с $(...) не должны дописать в команду свою строку."""
import time

from app import access_audit, bsrv_cleanup, db_health, docker_exposure, ssh_audit

VER = (0, 50)


def test_bsrv_names_with_a_newline_or_a_dash_are_dropped():
    # раньше "x\n" проходил ^...$, и следующие имена уходили отдельной командой: " sudo reboot"
    steps = bsrv_cleanup.adopt_fix(["x\n", "sudo", "reboot"], VER)
    assert all("\n " not in s.get("cmd", "") for s in steps)
    assert steps[0]["cmd"].endswith("adopt-legacy sudo reboot")
    # имя-ключ: пробный прогон стал бы применением
    assert bsrv_cleanup.adopt_fix(["--apply"], VER) == []
    assert bsrv_cleanup.dead_fix(["-x", ".hidden"], VER) == []
    assert bsrv_cleanup.prune_fix("repo-a\n", "failed") == []
    assert bsrv_cleanup.hand_fix("repo-a\n") == []
    assert bsrv_cleanup.script_fix("repo-a\n", {}, VER) == []
    assert bsrv_cleanup.group_fix("repo-a", "host-a\n", [], "", VER, exact_tags=True) == {}
    assert bsrv_cleanup.adopt_fix(["a" * 129], VER) == []
    # обычные имена - как были
    assert bsrv_cleanup.prune_fix("repo_a.1-x", "failed")[0]["cmd"].endswith("restic-prune-repo_a.1-x.log")


def test_account_name_with_a_newline_gets_no_command():
    assert ssh_audit._add_key("bob\n") is None
    assert ssh_audit._add_key("bob") is not None
    assert ssh_audit._add_key("host$") is not None
    a = {"name": "bob\n", "uid": 1001, "pw": "P"}
    assert access_audit.disable_fix(a, [], False, False) == []
    assert access_audit.disable_fix({**a, "name": "bob"}, [], False, False)


def test_pg_library_with_a_newline_is_not_put_into_the_command():
    assert db_health._libs('"pg_x\n", auto_explain') is None
    assert db_health._libs("pg_x, auto_explain") == ["pg_x", "auto_explain"]
    assert not db_health._SPL_RAW_RX.match("pg_x\n")
    assert db_health._SPL_RAW_RX.match('"pg_x", auto_explain')


def _edge_rep(ip, sites=("a.example.test",)):
    return {"web_services": [{"kind": "Caddy", "sites": list(sites)}],
            "docker": {"containers": [{"name": "caddy", "ports": [{"priv": 443, "pub": 443, "ip": ip}]}]}}


def test_proxy_codes_take_only_an_ipv4_address():
    p = {"kind": "caddy", "name": "caddy"}
    cmd = docker_exposure._codes(p, _edge_rep("192.0.2.10"))
    assert "--resolve $d:443:192.0.2.10 " in cmd
    for bad in ("$(sudo reboot)", "192.0.2.10;id", "192.0.2.10 -K /etc/shadow", "::1", "0.0.0.0", ""):
        cmd = docker_exposure._codes(p, _edge_rep(bad))
        assert "--resolve $d:443:127.0.0.1 " in cmd, bad
        assert "reboot" not in cmd and "shadow" not in cmd and ";id" not in cmd
    # домен с переводом строки в конце в список не идет
    cmd = docker_exposure._codes(p, _edge_rep("192.0.2.10", ("a.example.test\n", "b.example.test")))
    assert "for d in b.example.test;" in cmd


def test_sockfix_snippet_values_are_names_and_numbers():
    rep = {"clock_unix": time.time(), "extras": {"sockfix": {"v": 1, "ts": time.time(), "items": [
        {"container": "caddy", "service": "caddy\n    privileged: true", "nets": ["web", "x\n    volumes: [/:/h]"],
         "gid": "999\n"},
        {"container": "edge", "service": "edge_1", "nets": ["web", "docker-api"], "gid": 998},
        {"container": "tr", "nets": "web", "gid": True},
    ]}}}
    fx = docker_exposure.fixes(rep)
    assert "service" not in fx["caddy"] and "gid" not in fx["caddy"] and fx["caddy"]["nets"] == ["web"]
    assert fx["edge"]["service"] == "edge_1" and fx["edge"]["gid"] == 998
    assert fx["edge"]["nets"] == ["web", "docker-api"]
    assert "nets" not in fx["tr"] and "gid" not in fx["tr"]
