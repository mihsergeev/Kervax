"""kubeexpiry-setup 0.7: состояние Flux больше 128 КБ и сбои чтения.

Настоящий helper с поддельным kubectl. До 0.7 быстрый проход передавал список Flux переменной
окружения: Linux не дает одной строке быть больше 128 КБ, запуск python3 падал, "|| exit 0" это
скрывал, и состояние обновлял только часовой проход. Сбой API в обоих проходах записывал пустой
список поверх последнего состояния.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime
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
if what == "--raw" and mode.endswith("unready"):
    fail('Error from server (Forbidden): forbidden: User "u" cannot get path "/readyz"')
if what == "--raw":
    if mode == "cold" or (mode == "old-api" and args[0] == "/readyz"):
        fail("Error from server (NotFound): the server could not find the requested resource" if mode == "old-api"
             else "Error from server (InternalError): an error on the server has prevented the request")
    print("ok")
elif what == "crd":
    if mode.startswith("forbidden"):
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
    if mode == "slow-secrets":
        time.sleep(6)
    sys.stdout.write('{"items":[]}' if mode == "cold" else read("secrets.json"))
elif mode == "cold" and "." in what:
    fail("error: the server doesn't have a resource type \\"%%s\\"" %% what)
else:
    print('{"items":[]}')
""" % sys.executable
# curl к форжу: что ответить на токен - в $FAKE/forge {токен: [код, срок]}, узлы slow* молчат
CURL = """#!%s
import json, os, sys, time
args, token = sys.argv[1:], sys.stdin.read().strip().split(" ")[-1]
url = next(a for a in args if a.startswith("https://"))
with open(os.path.join(os.environ["FAKE"], "curled"), "a") as f:
    f.write(url + "\\n")
if "://slow" in url:
    time.sleep(6)
    sys.exit(28)
code, date = json.load(open(os.path.join(os.environ["FAKE"], "forge"))).get(token, [0, None])
if not code:
    sys.stderr.write("curl: (7) Failed to connect\\n")
    sys.exit(7)
if "/user" in url:
    out = "HTTP/2 %%s\\r\\n" %% code
    if date:
        out += "github-authentication-token-expiration: %%s\\r\\n" %% date
else:
    out = json.dumps({"expires_at": date} if code == 200 else {"message": "%%s Unauthorized" %% code})
sys.stdout.write(out + ("\\n%%s" %% code if "-w" in args else ""))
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
        (tmp / "bin/curl").write_text(CURL, encoding="utf-8")
        (tmp / "bin/curl").chmod(0o755)

    def forge(self, tokens, answers):
        """tokens: {секрет: (узел, токен)}, answers: {токен: (код, срок)}."""
        self.cluster([{"kind": "GitRepository", "metadata": {"namespace": "flux-system", "name": f"src-{n}"},
                       "spec": {"url": f"https://{host}/team/app.git", "secretRef": {"name": n}},
                       "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
                      for n, (host, _) in tokens.items()])
        (self.t / "fake/secrets.json").write_text(json.dumps({"items": [
            {"type": "Opaque", "metadata": {"namespace": "flux-system", "name": n},
             "data": {"password": base64.b64encode(t.encode()).decode()}} for n, (_, t) in tokens.items()]}))
        (self.t / "fake/forge").write_text(json.dumps(answers))

    def dates(self):
        return json.loads((self.t / "var/report.d/kube-dates.json").read_text())

    def later(self, seconds):
        """Метки "такой же ответ уже был" стали старше на seconds."""
        for f in (self.t / "run").glob("kube-expiry.seen-*"):
            first, rest = f.read_text().split("\n", 1)
            f.write_text(f"{int(first) - seconds}\n{rest}")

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

    def env(self):
        # как из systemd: без локали
        return {"PATH": f"{self.t}/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
                "FAKE": str(self.t / "fake")}

    def run(self, *args):
        return subprocess.run(["bash", str(self.t / "helper"), *args], env=self.env(), capture_output=True,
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
    ts = node.seed(3 * 3600 - 60)  # не ровно порог сроков из секретов: возраст растет, пока идет проход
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
    node.seed(5 * 3600, flux=[], items=[])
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
    import fcntl  # на Windows его нет

    node.tune("flock -w 60 9", "flock -w 1 9")
    with open(node.t / "run/kube-expiry.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = node.quick()
    assert r.returncode == 75 and "skipped" in r.stderr
    assert node.quick().returncode == 0  # lock свободен


@linux
def test_leftovers_of_a_killed_pass_are_removed(node):
    node.tune("\nTO=15 ", "\nTO=5 ")
    node.cluster(mode="hang")
    env = {**node.env(), "TMPDIR": str(node.t / "run")}
    with open(node.t / "stderr", "w") as err:
        p = subprocess.Popen(["bash", str(node.t / "helper"), "--flux-only"], env=env, stderr=err)
    try:
        end = time.monotonic() + 60
        while not (node.t / "fake/asked").exists():
            said = (node.t / "stderr").read_text()
            assert p.poll() is None, f"проход завершился с кодом {p.returncode}, не дойдя до kubectl: {said}"
            assert time.monotonic() < end, f"проход за минуту не дошел до kubectl: {said}"
            time.sleep(0.05)
    finally:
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


GITLAB, GITHUB = "glpat" + "-" + "a" * 20, "ghp" + "_" + "b" * 36
SOON, LATER = "2027-01-05", "2027-12-31"


def _day(text):
    return int(datetime.fromisoformat(text + "T00:00:00+00:00").timestamp())


def _tokens(node):
    return [(i["where"], i["expires"], i["note"]) for i in node.doc()["items"] if i["kind"] == "flux-token"]


@linux
@pytest.mark.parametrize("token,date", [(GITLAB, SOON), (GITHUB, SOON + " 00:00:00 UTC")], ids=["gitlab", "github"])
def test_token_date_survives_a_forge_that_does_not_answer(node, token, date):
    src = {"git": ("git.example.com", token)}
    node.forge(src, {token: (200, date)})
    assert node.run().returncode == 0
    known = [("flux-system/git", _day(SOON), "GitRepository src-git")]
    assert _tokens(node) == known
    for answers in ({}, {token: (502, None)}):  # не соединились; ответил прокси
        node.forge(src, answers)
        r = node.run()
        assert _tokens(node) == known, r.stderr
        assert r.returncode == 75 and "flux-system/git was not checked" in r.stderr
    # ответ есть, срока в нем нет: пункт уходит
    node.forge(src, {token: (200, None)})
    r = node.run()
    assert (r.returncode, r.stderr, _tokens(node)) == (0, "", [])
    # про этот токен ничего не известно: молчащий форж - не новость
    node.forge(src, {})
    assert node.run().returncode == 0 and _tokens(node) == []


@linux
@pytest.mark.parametrize("token", [GITLAB, GITHUB], ids=["gitlab", "github"])
def test_refused_token_does_not_look_like_a_recovery(node, token):
    src = {"git": ("git.example.com", token)}
    node.forge(src, {token: (200, SOON)})
    node.run()
    node.forge(src, {token: (401, None)})
    for _ in range(2):
        r = node.run()
        assert r.returncode == 0 and "is not accepted" in r.stderr  # ответ окончательный, это не сбой
        assert _tokens(node) == [("flux-system/git", _day(SOON), "GitRepository src-git, HTTP 401")]
    # токен заменили: срок уже его, старого нет
    new = token[:-1] + "c"
    node.forge({"git": ("git.example.com", new)}, {new: (200, LATER)})
    assert node.run().returncode == 0
    assert _tokens(node) == [("flux-system/git", _day(LATER), "GitRepository src-git")]


@linux
def test_date_from_a_helper_without_hashes_is_kept_too(node):
    node.seed(3000, items=[TOKEN])
    node.forge({"git": ("git.example.com", GITLAB)}, {GITLAB: (401, None)})
    node.run()
    assert _tokens(node) == [("flux-system/git", TOKEN["expires"], "GitRepository src-git, HTTP 401")]


@linux
def test_date_of_a_replaced_token_is_not_kept(node):
    src = {"git": ("git.example.com", GITLAB)}
    node.forge(src, {GITLAB: (200, SOON)})
    node.run()
    new = GITLAB[:-1] + "c"
    node.forge({"git": ("git.example.com", new)}, {})
    r = node.run()
    # срока старого токена нет, но и "все в порядке" панель сказать не должна
    assert _tokens(node) == [] and node.dates()["lost"] == ["flux-token"]
    assert r.returncode == 75 and "new token of flux-system/git" in r.stderr
    node.quick()
    assert node.dates()["lost"] == ["flux-token"]
    node.forge({"git": ("git.example.com", new)}, {new: (200, None)})
    assert node.run().returncode == 0
    assert not (node.t / "var/report.d/kube-dates.json").exists()


@linux
def test_token_hash_stays_on_the_node(node):
    src = {"git": ("git.example.com", GITLAB)}
    node.forge(src, {GITLAB: (200, SOON)})
    r1 = node.run()
    node.forge(src, {GITLAB: (401, None)})
    r2 = node.run()
    f = node.t / "var/kubeexpiry-tokens.json"
    assert f.stat().st_mode & 0o777 == 0o600 and GITLAB not in f.read_text()
    kept = json.loads(f.read_text())
    fp = kept["tokens"]["flux-system/git"]["fp"]
    assert len(fp) == 16 and fp != hashlib.sha256(GITLAB.encode()).hexdigest()[:16]
    seen = r1.stderr + r2.stderr + r1.stdout + r2.stdout + node.out.read_text()
    seen += "".join(x.read_text() for x in (node.t / "var/report.d").iterdir())
    assert fp not in seen and kept["salt"] not in seen and GITLAB not in seen


@linux
def test_silent_forges_do_not_take_the_time_of_the_others(node):
    tokens = {f"dead{i}": (f"slow{i}.example.com", GITLAB[:-1] + str(i)) for i in range(4)}
    tokens |= {"dead9": ("slow0.example.com", GITLAB[:-1] + "9"), "zlive": ("git.example.com", GITLAB)}
    node.forge(tokens, {GITLAB: (200, SOON)})
    began = time.time()
    node.run()
    assert [t[0] for t in _tokens(node)] == ["flux-system/zlive"]
    assert time.time() - began < 25
    # второй токен того же молчащего узла его уже не ждет
    assert (node.t / "fake/curled").read_text().count("slow0") == 1


@linux
def test_dates_from_unreadable_secrets_have_a_limit(node):
    node.cluster(mode="no-secrets")
    node.seed(2 * 3600, items=[*ITEMS, TOKEN])
    assert node.run().returncode == 75 and len(node.doc()["items"]) == 2
    ts = node.seed(4 * 3600, items=[*ITEMS, TOKEN])
    for _ in range(2):  # время в файле уже новое, а возраст чтения считается от настоящего
        r = node.run()
        assert r.returncode == 1 and "kept: 2" in r.stderr, r.stderr
        d = node.dates()
        assert abs(d.pop("ts") - time.time()) < 60
        assert d == {"v": 1, "since": ts, "lost": []}
        node.quick()
    (node.t / "uptime").write_text("400.00 1.00\n")
    assert node.run().returncode == 75  # узел был выключен
    (node.t / "uptime").write_text("900000.00 1.00\n")
    # трое суток: сертификат мог смениться, его срок больше не называем
    ts = node.seed(4 * 86400, items=[*ITEMS, TOKEN])
    for _ in range(2):
        assert node.run().returncode == 1
        assert node.doc()["items"] == []
        d = node.dates()
        assert abs(d.pop("ts") - time.time()) < 60
        assert d == {"v": 1, "since": ts, "lost": ["secret-cert", "flux-token"]}
    node.cluster(mode="ok")
    assert node.run().returncode == 0 and not (node.t / "var/report.d/kube-dates.json").exists()


@linux
def test_big_list_of_secrets(node):
    # секреты релизов Helm - почти весь объем, сроков в них нет; остальным дается больше 15 секунд
    node.tune("\nTO=15 ", "\nTO=5 ")
    node.cluster(mode="slow-secrets")
    r = node.run()
    assert (r.returncode, r.stderr) == (0, "")
    asked = [x for x in (node.t / "fake/asked").read_text().splitlines() if x.startswith("secrets")]
    assert asked and all("--field-selector type!=helm.sh/release.v1" in x for x in asked)


@linux
def test_empty_answer_without_the_right_to_ask_readiness_needs_two_passes(node):
    node.seed(600, items=[*ITEMS, TOKEN])
    node.cluster([], "unready")
    for args in ((), ("--flux-only",), ()):  # подряд, но слишком рано
        r = node.run(*args)
        assert r.returncode == 75 and "/readyz" in r.stderr and "not ready" not in r.stderr
        assert len(node.doc()["flux"]) == 1 and len(node.doc()["items"]) == 2
    # между двумя пустыми ответами был другой: считаем заново
    node.later(300)
    node.cluster([_obj(1)], "unready")
    assert node.quick().returncode == 0
    node.cluster([], "unready")
    assert node.quick().returncode == 75
    node.later(300)
    r = node.run()
    assert (r.returncode, r.stderr) == (0, "") and node.doc()["flux"] == [] == node.doc()["items"]


@linux
def test_missing_types_without_any_rights_are_confirmed_once(node):
    node.seed(600)
    node.types(TYPES)
    node.cluster([_obj(1), _obj(2, ready=False)], "forbidden-unready")
    assert node.quick().returncode == 75 and node.doc()["flux"][0]["where"] == "apps/old"
    node.later(300)
    for _ in range(3):  # и дальше не чередуется
        assert node.quick().returncode == 0 and len(node.doc()["flux"]) == 2


@linux
def test_not_ready_names_the_reason(node):
    node.seed(600)
    node.cluster(mode="cold")
    r = node.quick()
    assert "not ready: kubectl: Error from server (InternalError)" in r.stderr


@linux
def test_worker_that_was_a_control_plane_gives_the_dates_up_once(node):
    node.worker()
    node.cluster(mode="down")
    node.seed(4 * 86400, flux=[], items=[*ITEMS, TOKEN])
    node.run()
    first = node.dates()
    assert first["lost"] == ["secret-cert", "flux-token"] and node.doc()["lost"] == []
    # дальше блок не обновляется: через сутки панель перестает ему верить
    f = node.t / "var/report.d/kube-dates.json"
    os.utime(f, (time.time() - 3600,) * 2)
    r = node.run()
    assert (r.returncode, r.stderr) == (0, "") and node.dates() == first
    os.utime(f, (time.time() - 3 * 86400,) * 2)
    assert node.run().returncode == 0 and not f.exists()


@linux
@pytest.mark.parametrize("body", ['{"salt": "ab", "tokens": []}', '{"salt": "ab"}', '{"tokens": "x"}'])
def test_damaged_file_of_known_tokens_does_not_lose_the_date(node, body):
    node.seed(3000, items=[TOKEN])
    (node.t / "var/kubeexpiry-tokens.json").write_text(body)
    node.forge({"git": ("git.example.com", GITLAB)}, {})
    r = node.run()
    assert _tokens(node) == [("flux-system/git", TOKEN["expires"], "GitRepository src-git")]
    assert r.returncode == 75 and "was not checked" in r.stderr


def _tls(node, days):
    """TLS-секрет apps/old в кластере; его отпечаток, как его пишет helper."""
    pem = node.t / f"c{days}.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", str(days), "-subj", "/CN=x",
                    "-keyout", "/dev/null", "-out", str(pem)], check=True, capture_output=True)
    (node.t / "fake/secrets.json").write_text(json.dumps({"items": [
        {"type": "kubernetes.io/tls", "metadata": {"namespace": "apps", "name": "old"},
         "data": {"tls.crt": base64.b64encode(pem.read_bytes()).decode()}}]}))


def _use(node):
    return [i.get("ingress") for i in node.doc()["items"] if i["kind"] == "secret-cert"]


@linux
@pytest.mark.skipif(not shutil.which("openssl"), reason="нужен openssl")
def test_unused_secret_stays_unused_while_usage_is_unknown(node):
    # Gateway API и Traefik в кластере нет: нет такого типа
    kubectl = node.t / "bin/kubectl"
    kubectl.write_text(kubectl.read_text(encoding="utf-8").replace(
        'elif mode == "cold" and "." in what:', 'elif "." in what:'), encoding="utf-8")
    _tls(node, 1)
    node.run()
    assert _use(node) == [False]
    node.cluster(mode="unready")  # /readyz запрещен: "нет типа" ждет второго прохода
    r = node.run()
    assert r.returncode == 0 and _use(node) == [False]
    _tls(node, 2)  # другой сертификат: о нем ничего не известно
    node.run()
    assert _use(node) == [None]
    node.later(300)
    node.run()
    assert _use(node) == [False]
    # трое суток без ответа: прежнему ответу больше не верим
    (node.t / "run/kube-expiry.seen-use").unlink()
    doc = node.doc()
    assert abs(doc["read"]["use"] - time.time()) < 60
    doc["read"]["use"] -= 4 * 86400
    node.out.write_text(json.dumps(doc))
    node.run()
    assert _use(node) == [None]
