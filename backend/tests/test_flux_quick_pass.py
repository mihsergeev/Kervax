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

KUBECTL = """#!%s
# kubectl --kubeconfig <f> get <what> ..., по режиму из $FAKE/mode
import json, os, sys, time
fake, what, args = os.environ["FAKE"], sys.argv[4], sys.argv[5:]
read = lambda name: open(os.path.join(fake, name), encoding="utf-8").read()
mode, types = read("mode"), read("types").split()
with open(os.path.join(fake, "asked"), "a") as f:
    f.write(" ".join(sys.argv[4:]) + "\\n")


def fail(text, out=""):
    sys.stdout.write(out)
    sys.stderr.write(text + "\\n")
    sys.exit(1)


if mode == "down":
    fail("The connection to the server was refused - did you specify the right host or port?")
if mode == "hang":
    time.sleep(30)
if what == "--raw":
    if mode == "cold" or (mode == "old-api" and args[0] == "/readyz"):
        fail("Error from server (NotFound): the server could not find the requested resource" if mode == "old-api"
             else "Error from server (InternalError): an error on the server has prevented the request")
    print("ok")
elif what == "crd":
    if mode == "forbidden":
        fail('Error from server (Forbidden): customresourcedefinitions.apiextensions.k8s.io "x" is forbidden: User "u"')
    if mode != "cold":  # --ignore-not-found: 404 еще не поднявшегося сервера от "такого нет" не отличить
        for t in args:
            if t in types:
                print("customresourcedefinition.apiextensions.k8s.io/" + t)
elif ".toolkit.fluxcd.io" in what or what.startswith("gitrepositories"):
    kinds = []
    for t in what.split(","):
        known = [x for x in types if x == t or x.split(".")[0] == t]
        if not known or mode in ("cold", "notype"):
            fail("error: the server doesn't have a resource type \\"%%s\\"" %% t.split(".")[0])
        kinds += known
    body = read("flux.json")
    if mode == "partial":
        fail("Error from server: conversion webhook failed", body)
    if mode == "garbage":
        body = '{"items": [{"kind": "Kustom'
    elif mode == "scalar":
        body = '{"kind": "Status"}'
    else:
        plural = lambda k: (k[:-1] + "ies" if k.endswith("y") else k + "s").lower()
        body = json.dumps({"items": [i for i in json.loads(body)["items"]
                                     if plural(i["kind"]) in [k.split(".")[0] for k in kinds]]})
    sys.stdout.write(body)
elif what == "secrets":
    if mode == "no-secrets":
        fail("Error from server (ServiceUnavailable): etcd is away")
    sys.stdout.write('{"items":[]}' if mode == "cold" else read("secrets.json"))
elif mode == "cold" and "." in what:
    fail("error: the server doesn't have a resource type \\"%%s\\"" %% what)
else:
    print('{"items":[]}')
""" % sys.executable
TYPES = ["gitrepositories.source.toolkit.fluxcd.io", "ocirepositories.source.toolkit.fluxcd.io",
         "helmrepositories.source.toolkit.fluxcd.io", "kustomizations.kustomize.toolkit.fluxcd.io",
         "helmreleases.helm.toolkit.fluxcd.io"]
IMAGE_TYPES = ["imagerepositories.image.toolkit.fluxcd.io", "imageupdateautomations.image.toolkit.fluxcd.io"]


def _obj(i, ready=True, message="Applied revision"):
    return {"kind": "Kustomization", "metadata": {"namespace": "apps", "name": f"service-{i:04d}"},
            "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False",
                                       "reason": "ReconciliationSucceeded" if ready else "BuildFailed",
                                       "message": message}]}}


class Node:
    def __init__(self, tmp):
        self.t = tmp
        for d in ("bin", "var/report.d", "fake", "run"):
            (tmp / d).mkdir(parents=True)
        (tmp / "bin/kubectl").write_text(KUBECTL, encoding="utf-8")
        (tmp / "bin/kubectl").chmod(0o755)
        (tmp / "admin.conf").write_text("")
        (tmp / "uptime").write_text("900000.00 1.00\n")
        body = re.search(r"<<'HELPER_EOF'\n(.*?)\nHELPER_EOF\n", SRC, re.S).group(1)
        for a, b in (("/var/lib/kervax", f"{tmp}/var"), ("/run/kervax-kube-expiry", f"{tmp}/run/kube-expiry"),
                     ("/etc/kubernetes/admin.conf", f"{tmp}/admin.conf"), ("/proc/uptime", f"{tmp}/uptime"),
                     ("/var/lib/k0s/pki/admin.conf", f"{tmp}/k0s-admin.conf")):
            assert a in SRC or "k0s" in a
            body = body.replace(a, b)
        (tmp / "helper").write_text(body + "\n", encoding="utf-8")
        self.out, self.block = tmp / "var/kube-expiry.json", tmp / "var/report.d/kube-flux.json"
        self.cluster([_obj(1)])
        self.types(TYPES + IMAGE_TYPES)
        (tmp / "fake/secrets.json").write_text('{"items":[]}')

    def types(self, names):
        (self.t / "fake/types").write_text(" ".join(names))

    def tune(self, a, b):
        text = (self.t / "helper").read_text(encoding="utf-8")
        assert a in text
        (self.t / "helper").write_text(text.replace(a, b), encoding="utf-8")

    def worker(self):
        """Узел k0s без управления кластером: k0s kubectl есть, доступа нет."""
        (self.t / "admin.conf").unlink()
        (self.t / "bin/k0s").write_text(f'#!/bin/sh\n[ "$1" = status ] && exit 0\nshift\n'
                                        f'exec {self.t}/bin/kubectl --kubeconfig none "$@"\n')
        (self.t / "bin/k0s").chmod(0o755)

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
    for types in (TYPES, []):
        node.seed(3000)
        node.cluster([])
        node.types(types)
        assert node.run(*args).returncode == 0
        assert node.doc()["flux"] == [] and node.doc()["flux_ts"] > time.time() - 60


@linux
@pytest.mark.parametrize("mode", ["down", "partial", "garbage", "scalar", "notype", "cold"])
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


TOKEN = {"kind": "flux-token", "where": "flux-system/git", "expires": 1900000000, "note": "GitRepository main"}


@linux
@pytest.mark.parametrize("args", [(), ("--flux-only",)])
def test_flux_without_the_image_controllers_is_watched(node, args):
    # kubectl отказывает во всем списке, если нет хотя бы одного типа: это не "Flux нет"
    node.types(TYPES)
    node.cluster([_obj(1), _obj(2, ready=False)])
    assert node.run(*args).returncode == 0
    assert [(f["where"], f["ready"]) for f in node.doc()["flux"]] == [
        ("apps/service-0001", True), ("apps/service-0002", False)]


@linux
@pytest.mark.parametrize("args", [(), ("--flux-only",)])
def test_without_the_right_to_read_crds_types_are_asked_one_by_one(node, args):
    node.types(TYPES)
    node.cluster([_obj(1), _obj(2, ready=False)], "forbidden")
    assert node.run(*args).returncode == 0
    assert [f["ready"] for f in node.doc()["flux"]] == [True, False]


@linux
@pytest.mark.parametrize("mode", ["down", "cold", "no-secrets"])
def test_full_pass_keeps_the_dates_from_secrets_when_the_read_fails(node, mode):
    node.seed(3000, items=[*ITEMS, TOKEN])
    node.cluster(mode=mode)
    r = node.run()
    # срок файла на диске собран заново (файла нет), из секретов - прежние
    assert [i["kind"] for i in node.doc()["items"]] == ["secret-cert", "flux-token"]
    assert node.doc()["items"] == [ITEMS[0], TOKEN]
    assert r.returncode == 75 and "certificates in secrets" in r.stderr and "tokens" in r.stderr
    # быстрый проход: сроки не его дело, и о них он молчит
    assert "certificates" not in node.quick().stderr


@linux
def test_unreadable_sources_keep_the_tokens_only(node):
    node.seed(3000, items=[*ITEMS, TOKEN])
    node.cluster(mode="partial")
    r = node.run()
    # секреты прочитаны, и сертификата среди них больше нет
    assert node.doc()["items"] == [TOKEN]
    assert r.returncode == 75 and "certificates in secrets" not in r.stderr


@linux
@pytest.mark.parametrize("mode", ["ok", "old-api"])
def test_secrets_that_are_really_gone_do_not_stay(node, mode):
    node.seed(3000, items=[*ITEMS, TOKEN])
    node.cluster([], mode)
    r = node.run()
    assert (r.returncode, r.stderr) == (0, "")
    assert node.doc()["items"] == [] and node.doc()["flux"] == []


@linux
@pytest.mark.parametrize("args", [(), ("--flux-only",)])
def test_control_plane_that_never_read_flux_says_why(node, args):
    node.cluster(mode="down")
    r = node.run(*args)
    assert r.returncode == 75 and "never was" in r.stderr and "refused" in r.stderr
    assert not node.block.exists()
    # Flux там не видели: сколько бы API ни молчал, юнит не упавший
    node.seed(5 * 3600, flux=[])
    r = node.run(*args)
    assert r.returncode == 75 and "refused" in r.stderr


@linux
def test_timeout_is_named_as_the_reason(node):
    node.tune("\nTO=15 ", "\nTO=2 ")
    node.seed(600)
    node.cluster(mode="hang")
    r = node.quick()
    assert r.returncode == 75 and "no answer from kubectl in 2 seconds" in r.stderr


@linux
def test_busy_lock_is_reported(node):
    node.tune("flock -w 60 9", "flock -w 1 9")
    lock = node.t / "run/kube-expiry.lock"
    holder = subprocess.Popen(["flock", str(lock), "sleep", "20"])
    try:
        for _ in range(50):
            if subprocess.run(["flock", "-n", str(lock), "true"]).returncode:
                break
            time.sleep(0.1)
        r = node.quick()
    finally:
        subprocess.run(["pkill", "-P", str(holder.pid)])
        holder.wait()
    assert r.returncode == 75 and "skipped" in r.stderr


@linux
def test_leftovers_of_a_killed_pass_are_removed(node):
    node.tune("\nTO=15 ", "\nTO=5 ")
    node.cluster(mode="hang")
    env = {"PATH": f"{node.t}/bin:/usr/bin:/bin", "FAKE": str(node.t / "fake"), "TMPDIR": str(node.t / "run")}
    p = subprocess.Popen(["bash", str(node.t / "helper"), "--flux-only"], env=env, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if (node.t / "fake/asked").exists():
            break
        time.sleep(0.1)
    p.kill()
    p.wait()
    assert len(os.listdir(node.t / "run")) == 2, "lock и каталог убитого прохода"
    time.sleep(6)  # дочерний kubectl еще держит lock
    (node.t / "var/kube-expiry.json.tmp.1").write_text("")
    node.cluster(mode="ok")
    assert node.quick().returncode == 0
    assert os.listdir(node.t / "run") == ["kube-expiry.lock"]
    assert sorted(os.listdir(node.t / "var")) == ["kube-expiry.json", "report.d"]


@linux
@pytest.mark.parametrize("args", [(), ("--flux-only",)])
def test_node_that_never_had_flux_stays_quiet(node, args):
    # воркер: kubectl есть, а доступа к кластеру нет никогда - не сбой, о котором надо говорить.
    # Пустое состояние со временем писали после каждого сбоя helper'ы до 0.7
    node.worker()
    node.cluster(mode="down")
    node.seed(600, flux=[], items=[])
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
