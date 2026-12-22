"""kubeexpiry-setup 0.7: состояние Flux больше 128 КБ и сбои чтения.

Настоящий helper с поддельным kubectl. До 0.7 быстрый проход передавал список Flux переменной
окружения: Linux не дает одной строке быть больше 128 КБ, запуск python3 падал, "|| exit 0" это
скрывал, и состояние обновлял только часовой проход. Сбой API в обоих проходах записывал пустой
список поверх последнего состояния.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import collector

AGENT = Path(__file__).resolve().parents[2] / "agent"
SRC = (AGENT / "kubeexpiry-setup.sh").read_text(encoding="utf-8")
linux = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bash"), reason="нужен Linux с bash")

KUBECTL = """#!/usr/bin/env bash
# kubectl --kubeconfig <f> get <what> -A -o json
echo "$4" >> "$FAKE/asked"
case "$4" in
  gitrepositories,ocirepositories,helmrepositories,kustomizations,*)
    case "$(cat "$FAKE/mode")" in
      ok) cat "$FAKE/flux.json" ;;
      down) echo "The connection to the server was refused - did you specify the right host or port?" >&2; exit 1 ;;
      partial) cat "$FAKE/flux.json"; echo "Error from server: conversion webhook failed" >&2; exit 1 ;;
      notype) echo "error: the server doesn't have a resource type \\"gitrepositories\\"" >&2; exit 1 ;;
      garbage) echo '{"items": [{"kind": "Kustom' ;;
      scalar) echo '{"kind": "Status"}' ;;
    esac ;;
  *) [ "$(cat "$FAKE/mode")" = down ] && exit 1; echo '{"items":[]}' ;;
esac
"""


def _obj(i, ready=True, message="Applied revision"):
    return {"kind": "Kustomization", "metadata": {"namespace": "apps", "name": f"service-{i:04d}"},
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False",
                                       "reason": "ReconciliationSucceeded" if ready else "BuildFailed",
                                       "message": message}]}}


class Node:
    def __init__(self, tmp):
        self.t = tmp
        for d in ("bin", "var/report.d", "fake"):
            (tmp / d).mkdir(parents=True)
        (tmp / "bin/kubectl").write_text(KUBECTL, encoding="utf-8")
        (tmp / "bin/kubectl").chmod(0o755)
        (tmp / "admin.conf").write_text("")
        (tmp / "uptime").write_text("900000.00 1.00\n")
        body = re.search(r"<<'HELPER_EOF'\n(.*?)\nHELPER_EOF\n", SRC, re.S).group(1)
        for a, b in (("/var/lib/kervax", f"{tmp}/var"), ("/run/kervax-kube-expiry.lock", f"{tmp}/lock"),
                     ("/etc/kubernetes/admin.conf", f"{tmp}/admin.conf"), ("/proc/uptime", f"{tmp}/uptime")):
            body = body.replace(a, b)
        (tmp / "helper").write_text(body + "\n", encoding="utf-8")
        self.out, self.block = tmp / "var/kube-expiry.json", tmp / "var/report.d/kube-flux.json"
        self.cluster([_obj(1)])

    def cluster(self, items=None, mode="ok"):
        if items is not None:
            (self.t / "fake/flux.json").write_text(json.dumps({"items": items}, ensure_ascii=False), encoding="utf-8")
        (self.t / "fake/mode").write_text(mode)

    def run(self, *args):
        # как из systemd: без локали
        env = {"PATH": f"{self.t}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
               "FAKE": str(self.t / "fake")}
        return subprocess.run(["bash", str(self.t / "helper"), *args], env=env, capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)

    def quick(self):
        return self.run("--flux-only")

    def doc(self):
        return json.loads(self.out.read_text(encoding="utf-8"))

    def seed(self, age, flux=None, items=None):
        """Файл от прошлых проходов: age секунд назад."""
        ts = int(time.time()) - age
        flux = [{"kind": "Kustomization", "where": "apps/old", "ready": False, "reason": "BuildFailed",
                 "message": "bad"}] if flux is None else flux
        self.out.write_text(json.dumps({"ts": ts, "items": ITEMS if items is None else items,
                                        "flux": flux, "flux_ts": ts}))
        return ts


ITEMS = [{"kind": "secret-cert", "where": "apps/web-tls", "expires": 1900000000, "note": "tls.crt", "fp": "ab12"},
         {"kind": "cluster-cert", "where": "/etc/kubernetes/pki/apiserver.crt", "expires": 1800000000, "note": "apiserver"}]


@pytest.fixture
def node(tmp_path):
    return Node(tmp_path)


def _big():
    objs = [_obj(i, message="dependency 'apps/base' is not ready " + "x" * 170) for i in range(900)]
    objs[7] = _obj(7, ready=False, message="kustomize build failed")
    return objs


@linux
def test_quick_pass_takes_a_list_over_128_kb(node):
    old = node.seed(3000)
    node.cluster(_big())
    r = node.quick()
    doc = node.doc()
    assert len(json.dumps(doc["flux"])) > 128 * 1024 and len(doc["flux"]) == 900, r.stderr
    assert r.returncode == 0 and r.stderr == ""
    assert [f["where"] for f in doc["flux"] if not f["ready"]] == ["apps/service-0007"]
    assert doc["flux_ts"] > old + 2000
    # сроки быстрый проход не трогает: ни пункты, ни время их сбора; секреты не читает
    assert doc["items"] == ITEMS and doc["ts"] == old
    assert "secrets" not in (node.t / "fake/asked").read_text()


@linux
def test_full_pass_takes_a_list_over_128_kb(node):
    node.cluster(_big())
    r = node.run()
    assert r.returncode == 0, r.stderr
    assert len(node.doc()["flux"]) == 900 and node.doc()["items"] == []


@linux
@pytest.mark.parametrize("args", [(), ("--flux-only",)])
def test_ordinary_and_empty_lists(node, args):
    node.cluster([_obj(1), _obj(2, ready=False, message='секрет "git" не найден \\ “x”')])
    assert node.run(*args).returncode == 0
    doc = node.doc()
    assert [(f["where"], f["ready"]) for f in doc["flux"]] == [("apps/service-0001", True), ("apps/service-0002", False)]
    assert doc["flux"][1]["message"] == 'секрет "git" не найден \\ “x”'
    # время чтения состояния уходит в панель блоком отчета: из файла агент его не берет
    assert json.loads(node.block.read_text()) == {"v": 1, "ts": doc["flux_ts"]}
    assert (node.block.stat().st_mode & 0o777, node.out.stat().st_mode & 0o777) == (0o644, 0o644)
    # Flux есть, объектов не осталось; CRD удалили совсем: пустой список - ответ, а не сбой
    for mode in ("ok", "notype"):
        node.seed(3000)
        node.cluster([], mode)
        assert node.run(*args).returncode == 0
        assert node.doc()["flux"] == [] and node.doc()["flux_ts"] > time.time() - 60


@linux
@pytest.mark.parametrize("mode", ["down", "partial", "garbage", "scalar"])
def test_quick_pass_keeps_the_last_state_when_the_read_fails(node, mode):
    node.seed(600)
    before = node.out.read_bytes()
    node.cluster(mode=mode)
    r = node.quick()
    assert node.out.read_bytes() == before
    # 75 - временный сбой: юнит считает его успехом, причина остается в журнале
    assert r.returncode == 75 and "Flux" in r.stderr, r.stderr
    assert not node.block.exists()  # свежесть, которой нет, не заявляем


@linux
def test_long_read_failure_fails_the_unit_but_not_right_after_boot(node):
    node.seed(3 * 3600)
    node.cluster(mode="down")
    assert node.quick().returncode == 1
    # сервер только что поднялся: состояние старое потому, что он был выключен
    (node.t / "uptime").write_text("400.00 1.00\n")
    assert node.quick().returncode == 75
    # API ответил - все как обычно
    node.cluster(mode="ok")
    assert node.quick().returncode == 0 and node.doc()["flux_ts"] > time.time() - 60


@linux
def test_full_pass_keeps_the_last_flux_state_when_the_read_fails(node):
    ts = node.seed(3 * 3600)
    node.cluster(mode="down")
    r = node.run()
    doc = node.doc()
    assert [f["where"] for f in doc["flux"]] == ["apps/old"] and doc["flux_ts"] == ts
    assert doc["ts"] > ts + 3600  # остальное собрано заново
    # всегда временный: о долгом сбое говорит быстрый проход, часовой юнит висел бы упавшим час
    assert r.returncode == 75 and "Flux" in r.stderr
    assert json.loads(node.block.read_text())["ts"] == ts


@linux
@pytest.mark.parametrize("args", [(), ("--flux-only",)])
def test_node_that_never_had_flux_stays_quiet(node, args):
    # воркер: kubectl есть, а доступа к кластеру нет никогда - не сбой, о котором надо говорить
    node.cluster(mode="down")
    for _ in range(2):
        r = node.run(*args)
        assert (r.returncode, r.stderr) == (0, "") and node.doc()["flux"] == []
    assert not node.block.exists()


@linux
def test_broken_state_file_is_replaced(node):
    node.out.write_text('{"ts": 1, "items": [')
    assert node.quick().returncode == 0
    assert len(node.doc()["flux"]) == 1 and node.doc()["items"] == []


@linux
@pytest.mark.parametrize("args", [(), ("--flux-only",)])
def test_a_failure_of_the_helper_itself_is_not_hidden(node, args):
    shutil.rmtree(node.t / "var/report.d")
    (node.t / "var/report.d").write_text("")
    r = node.run(*args)
    assert r.returncode == 1 and r.stderr
    # скрипт без права на временный каталог или с упавшим python3 тоже не "успешен"
    (node.t / "bin/python3").write_text("#!/bin/sh\nexit 7\n")
    (node.t / "bin/python3").chmod(0o755)
    node.seed(60)
    assert node.quick().returncode != 0


@linux
def test_nothing_is_left_behind(node):
    node.cluster(_big())
    node.quick()
    node.cluster(mode="down")
    node.quick()
    assert sorted(os.listdir(node.t / "var")) == ["kube-expiry.json", "report.d"]
    assert os.listdir(node.t / "var/report.d") == ["kube-flux.json"]


def test_units_and_panel_agree_on_the_exit_codes():
    # 75 (временный сбой API) не роняет юнит, 1 роняет: он попадает в "Что сломано" без алерта
    assert SRC.count("\nSuccessExitStatus=75\n") == 2
    assert collector.own_helper_unit("kervax-kube-flux.service")
    assert collector.own_helper_unit("kervax-kube-expiry.service")
    assert '"$STATE_DIR/report.d"' in SRC and "FLUX_STATE=" not in SRC
