"""Вкладка "Чистка" сервера бэкапов (app/bsrv_cleanup.py): у каждого пункта готовые шаги под этот
сервер и эти репозитории, две причины про один репозиторий - одна строка."""
import hashlib
import json
import re
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import bsrv_cleanup, collector

DAY = 86400
POL = {"keep_daily": 7, "keep_weekly": 4, "keep_monthly": 6}
MISSING = ["web-old-1", "web-old-2", "db-old-1"]
HELPER = Path(__file__).resolve().parents[2] / "agent" / "backupserver-setup.sh"


def _server(now: datetime, helper="0.34", where="", archive=None, missing=None, mutes=None):
    ts = int(now.timestamp())
    repos = [
        # чистил старый скрипт, а его сняли с cron: снапшоты копятся с лета
        dict(POL, name="repo-a", snapshots=126, oldest_snapshot=ts - 261 * DAY, last_activity=ts - 14 * 3600),
        # замороженный проект на том же скрипте, в архиве
        dict(POL, name="proj-a", snapshots=14, oldest_snapshot=ts - 260 * DAY, last_activity=ts - 110 * DAY),
        # своя чистка идет, но держится группа прежнего хоста
        dict(POL, name="repo-b", snapshots=28, oldest_snapshot=ts - 870 * DAY, last_activity=ts - 6 * 3600,
             rotation_ts=ts - 5 * 3600, rotation_ok=1, rotation_removed=1),
        # своя чистка не открывает репозиторий
        dict(POL, name="repo-c", snapshots=10, oldest_snapshot=ts - 20 * DAY, last_activity=ts - 6 * 3600,
             rotation_ts=ts - 5 * 3600, rotation_ok=0, rotation_removed=-1),
    ]
    obs = {
        "repo-a": {"cleaner": "legacy", "removed_ts": 0, "seen_since": ts - 6 * DAY - 3600},
        "proj-a": {"cleaner": "legacy", "removed_ts": 0, "seen_since": ts - 6 * DAY},
        "repo-b": {"cleaner": "script", "removed_ts": ts - 5 * 3600, "seen_since": ts - 60 * DAY,
                   "groups": {"ts": ts - 5 * 3600, "exact_tags": True, "groups": [
                       {"host": "repo-b", "tags": [], "paths": ["/"], "n": 14, "first": ts - 140 * DAY,
                        "last": ts - 6 * 3600},
                       {"host": "repo-b-old", "tags": [], "paths": ["/"], "n": 14, "first": ts - 870 * DAY,
                        "last": ts - 735 * DAY}]}},
        "repo-c": {"cleaner": "script", "removed_ts": 0, "seen_since": ts - 60 * DAY,
                   "prune_err": "Fatal: wrong password or no key found"},
    }
    legacy = {"script": "/etc/systemd-rest.conf", "repos": 5, "where": where, "schedule": "30 16 * * *" if where else "",
              "log": "", "log_ts": 0, "missing": MISSING if missing is None else missing}
    return SimpleNamespace(
        name="backup-a",
        last_report={
            "clock_unix": ts,
            "setup_versions": {"backupserver-setup": helper},
            "backup_server": {"present": True, "repos": repos},
            "extras": {"backup-server": {"v": 1, "ts": ts - 60, "legacy": legacy, "repos": obs}},
        },
        alert_state={},
        backup_repo_mutes=mutes or [],
        backup_repo_archive={"proj-a": {"note": "проект заморожен"}} if archive is None else archive,
    )


def _ids(steps):
    return [x["id"] for x in steps]


def test_one_line_per_repo_with_both_reasons():
    """Старье пережило политику и удалений нет - одна беда одного репозитория: одна строка с обеими
    причинами (раньше в "Чистке" и на главной шли две)."""
    now = datetime.now(timezone.utc)
    s = _server(now)
    why = collector.rotation_reasons(s, now)
    assert why["repo-a"] == ["старейшему снапшоту 261 дн. при политике до 231",
                             "126 снапшотов при политике 17, удалений нет 6 дн"], why
    items = collector.backup_rotation_items(s, now)
    assert len([x for x in items if x.startswith("repo-a ")]) == 1, items
    assert ("repo-a (старейшему снапшоту 261 дн. при политике до 231, 126 снапшотов при политике 17, "
            "удалений нет 6 дн)") in items
    assert collector.merge_rotation(["x (a)", "x (b)", "y (c)", "x (a)"]) == ["x (a, b)", "y (c)"]


def test_legacy_not_scheduled_lists_live_repos_and_moves_them():
    """Старый скрипт не запущен: в плашке только живые репозитории (архив отдельно числом), шаги -
    пробный перенос, перенос, проверка, первая чистка, откат."""
    now = datetime.now(timezone.utc)
    v = bsrv_cleanup.view(_server(now), now)
    leg = v["legacy"]
    assert [r["name"] for r in leg["repos"]] == ["repo-a"] and leg["archived"] == 1 and not leg["scheduled"]
    assert len(leg["repos"][0]["why"]) == 2 and leg["repos"][0]["snaps"] == 126
    fx = leg["fix"]
    # старый скрипт не запускался: перенос оставляет чистку выключенной (helper 0.34), включить -
    # отдельный шаг prune-on
    assert _ids(fx) == ["adopt_dry", "adopt_apply_off", "adopt_check", "adopt_on", "adopt_run", "adopt_undo"]
    assert fx[0]["cmd"] == "sudo /lib65/kervax/kervax-backupserver-helper adopt-legacy repo-a"
    assert fx[1]["cmd"].endswith("adopt-legacy --apply repo-a")
    assert "/etc/cron.d/kervax-prune-repo-a" in fx[2]["cmd"]
    assert fx[3]["cmd"] == "sudo /lib65/kervax/kervax-backupserver-helper prune-on repo-a"
    assert "restic-prune-repo-a.sh" in fx[4]["cmd"]
    assert fx[5].get("undo") and "kervax-bak-" in fx[5]["cmd"] and "/app/rest-server/system/envs/repo-a.env" in fx[5]["cmd"]
    # helper до 0.34 при переносе включил бы чистку сам: сначала обновить его
    assert bsrv_cleanup.view(_server(now, helper="0.33"), now)["legacy"]["fix"] == [{"id": "helper_update", "arg": "0.34"}]
    # запущенный старый скрипт: перенос как раньше, без шага включения
    fx = bsrv_cleanup.view(_server(now, where="crontab root", helper="0.33"), now)["legacy"]["fix"]
    assert _ids(fx) == ["adopt_dry", "adopt_apply", "adopt_check", "adopt_run", "adopt_undo"]
    # в "Чистке" тот же репозиторий: старый скрипт не запускается, шаги те же
    rot = {x["repo"]: x for x in v["rotation"]}
    assert rot["repo-a"]["cause"] == "legacy_off" and _ids(rot["repo-a"]["fix"])[0] == "adopt_dry"
    assert "proj-a" not in rot


def test_legacy_all_archived_is_not_a_problem():
    """На старом скрипте остались только репозитории из архива: плашки нет."""
    now = datetime.now(timezone.utc)
    arch = {"proj-a": {}, "repo-a": {}}
    assert bsrv_cleanup.view(_server(now, archive=arch), now)["legacy"] is None


def test_dead_blocks_are_a_list_with_steps():
    """Блоки на удаленные репозитории - список имен и команда, которая закомментирует именно их, с
    копией файла и откатом. Имя, которое нельзя подставить в команду, пропускаем."""
    now = datetime.now(timezone.utc)
    v = bsrv_cleanup.view(_server(now, missing=MISSING + ["bad;name"]), now)
    d = v["dead"]
    assert d["repos"] == MISSING and not d["scheduled"]
    assert _ids(d["fix"]) == ["dead_dry", "dead_apply", "dead_check", "dead_undo"]
    assert d["fix"][0]["cmd"].endswith("adopt-legacy web-old-1 web-old-2 db-old-1")
    assert "--apply web-old-1 web-old-2 db-old-1" in d["fix"][1]["cmd"]
    assert d["fix"][2]["arg"] == "3" and "sh -n /etc/systemd-rest.conf" in d["fix"][2]["cmd"]
    assert d["fix"][3]["undo"] and "bad;name" not in str(v)
    # скрипт в cron: блоки шумят каждый день
    assert bsrv_cleanup.view(_server(now, where="crontab root"), now)["dead"]["scheduled"]


def test_scheduled_legacy_repo_is_its_own_cause():
    now = datetime.now(timezone.utc)
    v = bsrv_cleanup.view(_server(now, where="crontab root"), now)
    assert v["legacy"]["scheduled"]
    assert {x["repo"]: x["cause"] for x in v["rotation"]}["repo-a"] == "legacy"


def test_old_group_steps_forget_and_merge():
    now = datetime.now(timezone.utc)
    s = _server(now, helper="0.42")
    v = bsrv_cleanup.view(s, now)
    rot = {x["repo"]: x for x in v["rotation"]}
    assert rot["repo-b"]["cause"] == "old_group" and rot["repo-b"]["hosts"] == ["repo-b-old"]
    key = '["repo-b-old",[]]'
    g = v["groups"]["repo-b"][key]
    assert _ids(g["forget"]) == ["group_dry", "group_apply", "group_check", "group_keep"]
    selector = hashlib.sha256(b"[]").hexdigest()
    dry = f"sudo /lib65/kervax/kervax-backupserver-helper forget-group repo-b repo-b-old --group {selector}"
    assert g["forget"][0]["cmd"] == g["forget"][2]["cmd"] == dry
    assert "cmd" not in g["forget"][1] and g["forget"][3]["alt"]
    assert "merge" not in g

    cache = s.last_report["extras"]["backup-server"]["repos"]["repo-b"]["groups"]
    grp = cache["groups"]
    grp[0]["first"] = grp[1]["last"] + 3600
    g = bsrv_cleanup.view(s, now)["groups"]["repo-b"][key]
    assert _ids(g["merge"]) == ["merge_dry", "merge_apply", "merge_check"]
    merge = f"sudo /lib65/kervax/kervax-backupserver-helper merge-group repo-b repo-b-old repo-b --group {selector}"
    assert g["merge"][0]["cmd"] == g["merge"][2]["cmd"] == merge
    assert g["merge"][1]["cmd"] == f"{merge} --apply" and g["merge"][1]["arg"] == "repo-b"

    cache.pop("exact_tags")
    g = bsrv_cleanup.view(s, now)["groups"]["repo-b"][key]
    assert g["forget"] == g["merge"] == [{"id": "group_refresh"}]
    s.last_report["setup_versions"]["backupserver-setup"] = "0.41"
    g = bsrv_cleanup.view(s, now)["groups"]["repo-b"][key]
    assert g["forget"] == g["merge"] == [{"id": "helper_update", "arg": "0.42"}]


def test_groups_keep_distinct_tag_lists_for_the_same_host(tmp_path):
    now = datetime.now(timezone.utc)
    s = _server(now, helper="0.42")
    cache = s.last_report["extras"]["backup-server"]["repos"]["repo-b"]["groups"]
    grp = cache["groups"]
    grp[0]["first"] = grp[1]["last"] + 3600
    grp[0]["tags"] = grp[1]["tags"] = ["a,b"]
    grp.append(dict(grp[1], tags=["a", "b"]))
    result = bsrv_cleanup.view(s, now)
    rotation = {x["repo"]: x for x in result["rotation"]}
    assert rotation["repo-b"]["hosts"] == ["repo-b-old"]
    view = result["groups"]["repo-b"]
    assert set(view) == {'["repo-b-old",["a,b"]]', '["repo-b-old",["a","b"]]'}
    for key, fix in view.items():
        assert "merge" not in fix
        tag_list = json.dumps(json.loads(key)[1], separators=(",", ":")).encode()
        assert fix["forget"][0]["cmd"].endswith(f"--group {hashlib.sha256(tag_list).hexdigest()}")

    source = HELPER.read_text(encoding="utf-8")
    groups_py = source.split("GROUPS_PY='\n", 1)[1].split("\n'\n", 1)[0]
    snapshots = [
        {"hostname": "repo-b-old", "tags": tags, "time": now.isoformat()}
        for tags in (["a,b"], ["a", "b"], ["b", "a"])
    ]
    cache_path = tmp_path / "groups.json"
    subprocess.run([sys.executable, "-c", groups_py, str(cache_path)],
                   input=json.dumps(snapshots), text=True, check=True)
    written = json.loads(cache_path.read_text(encoding="utf-8"))
    assert written["exact_tags"] is True
    assert {tuple(group["tags"]): group["n"] for group in written["groups"]} == {("a,b",): 1, ("a", "b"): 2}


def test_helper_rejects_changed_forget_plan_and_only_passes_the_selected_ids(tmp_path):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash is required")
    source = HELPER.read_text(encoding="utf-8")
    name_check = source.split("\nvalid_name() {", 1)[1].split("\n}\n", 1)[0]
    cleanup = source.split("\nrequire_exact_groups() {", 1)[1].split("\n# The answer goes", 1)[0]
    harness = r'''
set -uo pipefail
ENV_DIR="$1"
PRUNE_DIR="$1"
GROUPS_DIR="$1"
SNAP_SEEN_DIR="$1"
RESTIC_BIN=fake_restic
python_exe="$2"
shift 2
python3() { "$python_exe" "$@" | tr -d '\r'; }
fake_restic() {
  case "$1" in
    snapshots) cat "$GROUPS_DIR/snapshots.json" ;;
    forget)
      [ "${2:-}" = --help ] && return 0
      printf '%s\n' "$@" > "$GROUPS_DIR/operation"
      ;;
    rewrite)
      if [ "${2:-}" = --help ]; then echo --new-host; return 0; fi
      printf '%s\n' "$@" > "$GROUPS_DIR/operation"
      ;;
    *) return 2 ;;
  esac
}
'''
    harness += "\nvalid_name() {" + name_check + "\n}\n"
    harness += "\nrequire_exact_groups() {" + cleanup + "\n\"cmd_$1\" \"${@:2}\"\n"
    script = tmp_path / "helper-test.sh"
    script.write_bytes(harness.encode("utf-8"))
    cache = tmp_path / "repo.json"
    (tmp_path / "repo.env").touch()
    snapshots = tmp_path / "snapshots.json"
    operation = tmp_path / "operation"
    now = int(datetime.now(timezone.utc).timestamp())
    old = {"hostname": "source", "tags": ["a"], "time": "2020-01-01T00:00:00Z", "id": "1" * 64}
    other = dict(old, tags=["a", "b"], id="2" * 64)
    newest = dict(old, hostname="target", time="2020-02-01T00:00:00Z", id="3" * 64)

    def run(action, *args):
        return subprocess.run([bash, "--noprofile", "--norc", script.as_posix(), tmp_path.as_posix(),
                               Path(sys.executable).as_posix(), action, "repo", "source", *args],
                              capture_output=True, text=True, timeout=20)

    selector = hashlib.sha256(b'["a"]').hexdigest()
    selection = ("--group", selector)
    snapshots.write_text(json.dumps([old, other, newest]), encoding="utf-8")
    cache.write_text(json.dumps({"ts": now}), encoding="utf-8")
    blocked = run("forget_group", *selection)
    assert blocked.returncode != 0 and "cache is missing or outdated" in blocked.stderr
    assert not operation.exists()
    cache.write_text(json.dumps({"ts": now, "exact_tags": True}), encoding="utf-8")
    dry = run("forget_group", *selection)
    assert dry.returncode == 0 and 'with tags ["a"] in repo: 1 snapshots' in dry.stdout, dry
    plan = re.search(r"--apply ([0-9a-f]{64})", dry.stdout)[1]
    assert not operation.exists()

    cache.write_text(json.dumps({"ts": now - 4 * DAY, "exact_tags": True}), encoding="utf-8")
    stale = run("forget_group", *selection, "--apply", plan)
    assert stale.returncode != 0 and "cache is missing or outdated" in stale.stderr
    assert not operation.exists()
    cache.write_text(json.dumps({"ts": now, "exact_tags": True}), encoding="utf-8")

    merge = run("merge_group", "target", *selection, "--apply")
    assert merge.returncode != 0 and "multiple tag groups" in merge.stderr
    snapshots.write_text(json.dumps([old, other, newest, dict(old, id="4" * 64)]), encoding="utf-8")
    changed = run("forget_group", *selection, "--apply", plan)
    assert changed.returncode != 0 and "snapshot list changed" in changed.stderr
    assert not operation.exists()

    snapshots.write_text(json.dumps([old, other, newest]), encoding="utf-8")
    applied = run("forget_group", *selection, "--apply", plan)
    assert applied.returncode == 0, applied
    assert operation.read_text(encoding="utf-8").splitlines() == ["forget", old["id"]]
    assert not cache.exists()

    cache.write_text(json.dumps({"ts": now, "exact_tags": True}), encoding="utf-8")
    snapshots.write_text(json.dumps([old, newest]), encoding="utf-8")
    merged = run("merge_group", "target", *selection, "--apply")
    assert merged.returncode == 0, merged
    assert operation.read_text(encoding="utf-8").splitlines() == ["rewrite", "--new-host", "target", "--forget", old["id"]]


def test_old_helper_gets_update_step():
    now = datetime.now(timezone.utc)
    v = bsrv_cleanup.view(_server(now, helper="0.24"), now)
    assert v["legacy"]["fix"] == [{"id": "helper_update", "arg": "0.25"}]
    assert v["dead"]["fix"] == [{"id": "helper_update", "arg": "0.25"}]


def test_prune_problem_steps_by_kind():
    now = datetime.now(timezone.utc)
    v = bsrv_cleanup.view(_server(now), now)
    pr = {x["repo"]: x for x in v["prune"]}
    assert pr["repo-c"]["kind"] == "access" and _ids(pr["repo-c"]["fix"]) == ["prune_log", "prune_env", "prune_run"]
    assert "sudoedit /app/rest-server/system/envs/repo-c.env" == pr["repo-c"]["fix"][1]["cmd"]
    assert _ids(bsrv_cleanup.prune_fix("repo-c", "failed")) == ["prune_log", "prune_run"]
    assert _ids(bsrv_cleanup.prune_fix("repo-c", "skipped")) == ["prune_policy", "prune_run"]
    assert _ids(bsrv_cleanup.prune_fix("repo-c", "idle")) == ["prune_cron", "prune_run"]
    # заглушенный репозиторий - не пункт, как в алерте
    v = bsrv_cleanup.view(_server(now, mutes=["repo-c"]), now)
    assert not v["prune"]


def _broken(now, **flags):
    """repo-b с целой чисткой вчера, а скрипт с тех пор обнулил полный диск (helper 0.49)"""
    s = _server(now, helper="0.49")
    s.last_report["extras"]["backup-server"]["repos"]["repo-b"].update({"prune_broken": 1} | flags)
    return s


def test_a_damaged_prune_script_is_a_problem_at_once():
    """Пустой скрипт выходит с 0 и ничего не пишет: последний итог (успех 5 часов назад) от целого, и три
    дня панель показывала исправную чистку."""
    now = datetime.now(timezone.utc)
    s = _broken(now)
    assert collector.prune_problems(s.last_report["backup_server"], collector.bsrv_extra(s.last_report), now)["repo-b"] == (
        "broken", "скрипт чистки испорчен, когда на диске кончалось место: снапшоты не удаляются")
    pr = {x["repo"]: x for x in bsrv_cleanup.view(s, now)["prune"]}
    # сначала regen-prune (политика из целой копии), вписать ее руками - если копии не нашлось
    fix = pr["repo-b"]["fix"]
    assert pr["repo-b"]["kind"] == "broken" and _ids(fix) == ["prune_regen", "prune_keep", "prune_run"]
    regen = "sudo /lib65/kervax/kervax-backupserver-helper regen-prune"
    assert fix[0]["cmd"] == regen
    assert fix[1]["cmd"] == f"sudoedit /app/rest-server/system/scripts/restic-prune-repo-b.sh\n{regen}"
    # другая беда того же репозитория вторым пунктом не идет
    s = _broken(now)
    s.last_report["extras"]["backup-server"]["repos"]["repo-c"]["prune_broken"] = 1
    pr = [(x["repo"], x["kind"]) for x in bsrv_cleanup.view(s, now)["prune"]]
    assert pr == [("repo-b", "broken"), ("repo-c", "broken")]


def test_a_damaged_prune_script_nobody_needs_is_not_a_problem():
    """Чистка выключена, репозиторий в архиве или заглушен; helper без prune_broken - как раньше; нули,
    которые вписал владелец в целый скрипт (helper отдает 0), - пропущенная чистка, а не поломка."""
    now = datetime.now(timezone.utc)

    def problems(s, muted=(), arch=None):
        return collector.prune_problems(s.last_report["backup_server"], collector.bsrv_extra(s.last_report), now,
                                        set(muted), arch)

    assert "repo-b" in problems(_broken(now))
    assert "repo-b" not in problems(_broken(now, prune_off=1))
    assert "repo-b" not in problems(_broken(now), arch={"repo-b": {}})
    assert "repo-b" not in problems(_broken(now), muted=["repo-b"])
    assert "repo-b" not in problems(_server(now))
    zeros = "SAFETY: every keep-* is 0 -> forget/prune SKIPPED (protection against wiping everything)"
    assert problems(_broken(now, prune_broken=0, prune_err=zeros))["repo-b"][0] == "skipped"
    assert "repo-b" not in problems(_broken(now, prune_broken=0))


def test_steps_of_a_damaged_prune_script_have_words():
    """Шаг без текста в BsrvCleanup.tsx карточка показывает его id, без ключа в словаре - по-русски"""
    front = Path(__file__).resolve().parents[2] / "frontend" / "src"
    tsx, i18n = ((front / f).read_text(encoding="utf-8") for f in ("BsrvCleanup.tsx", "i18n.tsx"))
    for step in [i for kind in ("broken", "unsure", "cron_cut") for i in _ids(bsrv_cleanup.prune_fix("repo-b", kind))]:
        text = re.search(rf"case '{step}': return t\('(.+)'\)\n", tsx)
        assert text and f"  '{text[1]}':\n" in i18n, step


@pytest.mark.parametrize("code,kind,word", [(2, "unsure", "политика хранения точно не известна"),
                                            (3, "cron_cut", "файл cron испорчен")])
def test_a_cleanup_that_waits_for_the_owner_is_a_problem_not_his_decision(code, kind, word):
    """Helper отдает prune_off=1 (чистка не идет), но выключил ее не владелец: в списке выключенных ее нет,
    вторым пунктом (ротация) тоже"""
    now = datetime.now(timezone.utc)
    s = _broken(now, prune_broken=code, prune_off=1, prune_off_why="the cron.d file was cut short")
    v = bsrv_cleanup.view(s, now)
    pr = {x["repo"]: x for x in v["prune"]}
    assert pr["repo-b"]["kind"] == kind and word in pr["repo-b"]["why"]
    assert "repo-b" not in [x["repo"] for x in v["off"]]
    fix = pr["repo-b"]["fix"]
    assert _ids(fix) == [f"prune_{kind}", "prune_preview", "off_on", "prune_leave"]
    assert fix[2]["cmd"].endswith("helper prune-on repo-b") and fix[3]["cmd"].endswith("helper prune-off repo-b")
    ext = collector.bsrv_extra(s.last_report)
    bs = s.last_report["backup_server"]
    assert "repo-b" not in collector.prune_problems(bs, ext, now, set(), {"repo-b": {}})
    assert "repo-b" not in collector.prune_problems(bs, ext, now, {"repo-b"})
    assert not [x for x in collector.rotation_stale_repos(bs, now, ext) if "repo-b" in str(x)]


async def test_damaged_prune_scripts_are_one_alert(client, auth_headers, monkeypatch):
    """Полный диск портит скрипты всех репозиториев разом: в "Что сломано" (bsrv_prune) они сразу, в
    Telegram - одно сообщение backup_prune на сервер, без второго о репозитории, о чистке которого уже сказано."""
    from app import config
    from app.models import Server

    r = await client.post("/api/servers", json={"name": "backup-a"}, headers=auth_headers)
    sid = r.json()["server"]["id"]
    factory = client._transport.app.state.session_factory  # noqa: SLF001
    sent = []

    async def send(_cfg, text, parse_mode=None):
        sent.append(text)
        return []

    monkeypatch.setattr("app.alerts.send_alert", send)
    settings = config.get_settings().model_copy(update={"alert_webhook": "http://hook"})
    names = [f"repo-{i:02}" for i in range(40)]
    start = datetime.now(timezone.utc)

    async def step(minutes, broken, idle=()):
        at = start + timedelta(minutes=minutes)
        ts = int(at.timestamp())
        async with factory() as s:
            srv = await s.get(Server, sid)
            srv.created_at = start - timedelta(days=30)  # о только что добавленном первый день молчат
            srv.last_seen = at
            srv.last_report = {
                "cpu_percent": 5, "clock_unix": ts, "setup_versions": {"backupserver-setup": "0.49"},
                "backup_server": {"present": True, "running": True, "repos": [
                    {"name": n, "valid": True, "snapshots": 5, "last_activity": ts - 3600, "rotation_ok": 1,
                     "rotation_removed": 1, "rotation_ts": ts - (4 * DAY if n in idle else 3600)} for n in names]},
                "extras": {"backup-server": {"v": 1, "ts": ts - 30, "repos": {
                    n: {"cleaner": "script", "prune_broken": int(n in broken)} for n in names}}}}
            await s.commit()
        before = len(sent)
        await collector.evaluate_servers(factory, settings, at)
        return [x for x in sent[before:] if getattr(x, "kind", "") == "backup_prune"]

    from app.alerts import full_text

    got = await step(0, (), idle=names[:1])
    assert len(got) == 1 and "repo-00" in got[0] and "не запускается 4 дн" in full_text(got[0])
    got = await step(10, names)
    assert len(got) == 1, got
    text = full_text(got[0])
    assert "скрипт чистки испорчен" in text and "repo-00" not in text and "и еще 33" in text, text
    srv = [x for x in (await client.get("/api/servers", headers=auth_headers)).json() if x["id"] == sid][0]
    assert sorted(srv["bsrv_prune"]) == names
    assert await step(20, names) == [] and await step(30, names[:5]) == []
    got = await step(40, ())
    assert len(got) == 1 and "снова работает" in full_text(got[0]), got


def test_script_cause_steps_use_its_policy():
    """Своя чистка идет, а старье не уходит и старой группы нет: лог, forget --dry-run с политикой
    репозитория без блокировки, запуск."""
    fx = bsrv_cleanup.script_fix("repo-d", dict(POL, keep_last=3))
    assert _ids(fx) == ["script_log", "script_dry", "script_run"]
    assert "--dry-run --no-lock --group-by host,tags --keep-last 3 --keep-daily 7 --keep-weekly 4 --keep-monthly 6" in fx[1]["cmd"]
    assert ". /app/rest-server/system/envs/repo-d.env" in fx[1]["cmd"]
    fx = bsrv_cleanup.script_fix("repo-d", {}, (0, 44))
    assert fx[1] == {"id": "prune_preview", "cmd": f"{bsrv_cleanup.HELPER} prune-preview repo-d"}


def test_repository_card_preview_for_healthy_managed_repositories():
    now = datetime.now(timezone.utc)
    s = _server(now, helper="0.44")
    reports = s.last_report["backup_server"]["repos"]
    obs = s.last_report["extras"]["backup-server"]["repos"]
    ts = int(now.timestamp())
    repos = {
        "healthy": ("script", True),
        "legacy": ("legacy", True),
        "no-policy": ("", True),
        "unknown": (None, True),
        "invalid": ("script", False),
        "archived": ("script", True),
        "-invalid-name": ("script", True),
    }
    for name, (cleaner, valid) in repos.items():
        reports.append(dict(POL, name=name, valid=valid, snapshots=2, oldest_snapshot=ts - DAY, last_activity=ts,
                            rotation_ts=ts - 3600, rotation_ok=1, rotation_removed=1))
        if cleaner is not None:
            obs[name] = {"cleaner": cleaner, "removed_ts": ts - 3600}
    s.backup_repo_archive["archived"] = {"note": "в архиве"}
    view = bsrv_cleanup.view(s, now)
    assert not any(row["repo"] == "healthy" for row in view["rotation"] + view["prune"] + view["off"])
    assert view["previews"] == {"healthy": {"id": "prune_preview", "cmd": f"{bsrv_cleanup.HELPER} prune-preview healthy"}}
    s.last_report["setup_versions"]["backupserver-setup"] = "0.43"
    assert bsrv_cleanup.view(s, now)["previews"] == {}


def test_prune_preview_dry_run_and_old_restic_fallback(tmp_path):
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("bash is required")
    source = HELPER.read_text(encoding="utf-8")
    name_check = source.split("\nvalid_name() {", 1)[1].split("\n}\n", 1)[0]
    version_check = source[source.index("\nrestic_ver()"):source.index("\n# every restic the server runs")]
    preview = source[source.index("\ncmd_prune_preview()"):source.index("\ncmd_regen_prune()")]
    harness = tmp_path / "preview-test.sh"
    harness.write_bytes(('set -euo pipefail\nPRUNE_DIR="$1"\nENV_DIR="$1"\n'
                         'python_exe="$2"\npython3() { "$python_exe" "$@"; }\nshift 2\n'
                         f"valid_name() {{{name_check}\n}}\n{version_check}\n{preview}\n"
                         'cmd_prune_preview "$@"\n').encode())
    # Bash itself is an executable on Windows too. Each restic subcommand loads a fixture script.
    fake = Path(bash).as_posix()
    (tmp_path / "version").write_bytes(b'echo "restic $FAKE_VERSION"\n')
    (tmp_path / "forget").write_bytes(b"""set -euo pipefail
test "$RESTIC_PASSWORD" = fixture-password
printf '%s\n' forget "$@" > "$FAKE_ARGS"
cat "$FAKE_OUTPUT"
exit "$FAKE_EXIT"
""")
    prune_script = tmp_path / "restic-prune-repo.sh"
    prune_script.write_bytes(f'BIN={fake}\nKEEP=(--keep-last 0 --keep-daily=2)\nexit 55\n'.encode())
    args, output = tmp_path / "args", tmp_path / "output"
    (tmp_path / "repo.env").write_bytes(f'RESTIC_PASSWORD=fixture-password\nFAKE_ARGS={args.as_posix()}\n'
                                       f'FAKE_OUTPUT={output.as_posix()}\n'.encode())

    def run(version, *, status=0, repo="repo", extra=()):
        with (tmp_path / "repo.env").open("ab") as env:
            env.write(f"FAKE_VERSION={version}\nFAKE_EXIT={status}\n".encode())
        return subprocess.run([bash, "--noprofile", "--norc", harness.as_posix(), tmp_path.as_posix(),
                               Path(sys.executable).as_posix(), repo, *extra],
                              cwd=tmp_path, capture_output=True, text=True, timeout=20)

    summary = {"message_type": "summary", "bytes": {"remove_total": 8192, "repack": 1024}}
    output.write_text(json.dumps([{"remove": [{"short_id": "abcdabcd"}]}]) + "\n" + json.dumps(summary), encoding="utf-8")
    got = run("0.20.0")
    assert got.returncode == 0, got.stderr
    assert "remove 1 snapshot" in got.stdout and "abcdabcd" in got.stdout
    assert "Estimated space to reclaim: 8,192 bytes" in got.stdout and "Data to repack: 1,024 bytes" in got.stdout
    expected = ["forget", "--dry-run", "--no-lock", "--prune", "--group-by", "host,tags"]
    assert args.read_text(encoding="utf-8").splitlines() == expected + ["--json", "--keep-daily", "2"]
    got = run("0.20.0", status=12)
    assert got.returncode == 12 and not got.stdout

    output.write_text('[{"remove": null}]\n', encoding="utf-8")
    got = run("0.20.0")
    assert got.returncode == 0 and "remove 0 snapshot" in got.stdout and "when this policy removes" in got.stdout
    output.write_text('[{"remove": [{"short_id": "abcdabcd"}]}]\n', encoding="utf-8")
    got = run("0.20.0")
    assert got.returncode != 0 and not got.stdout
    output.write_text('{"message_type":"unexpected"}\n', encoding="utf-8")
    got = run("0.20.0")
    assert got.returncode != 0 and not got.stdout
    output.write_text("", encoding="utf-8")
    got = run("0.20.0")
    assert got.returncode == 0 and "remove 0 snapshot" in got.stdout

    output.write_text("native preview\n", encoding="utf-8")
    got = run("0.19.1")
    assert got.returncode == 0 and got.stdout == "native preview\n"
    assert args.read_text(encoding="utf-8").splitlines() == expected + ["--keep-daily", "2"]

    args.unlink()
    assert run("0.20.0", extra=("--apply",)).returncode == 2
    assert run("0.20.0", repo="../repo").returncode == 2
    prune_script.write_bytes(f'BIN={fake}\nKEEP=(--keep-last 0)\n'.encode())
    got = run("0.20.0")
    assert got.returncode == 0 and "every retention count is zero" in got.stdout and not args.exists()


def test_not_a_backup_server():
    now = datetime.now(timezone.utc)
    s = SimpleNamespace(last_report={"backup_server": {"present": False}}, alert_state={}, backup_repo_mutes=[],
                        backup_repo_archive={})
    assert bsrv_cleanup.view(s, now) is None


def _off(now: datetime):
    """repo-e и repo-f: чистку выключили руками (helper 0.34). В repo-e бэкапы идут, repo-f заморожен,
    снапшоты старше политики. repo-g: чистка идет, хотя в crontab ее строка закомментирована руками."""
    ts = int(now.timestamp())
    s = _server(now)
    s.last_report["backup_server"]["repos"] += [
        dict(POL, name="repo-e", snapshots=60, oldest_snapshot=ts - 300 * DAY, last_activity=ts - 5 * 3600,
             rotation_ts=ts - 20 * DAY, rotation_ok=1, rotation_removed=0),
        dict(POL, name="repo-f", snapshots=13, oldest_snapshot=ts - 240 * DAY, last_activity=ts - 104 * DAY,
             rotation_ts=ts - 9 * DAY, rotation_ok=1, rotation_removed=0),
        dict(POL, name="repo-g", snapshots=12, oldest_snapshot=ts - 90 * DAY, last_activity=ts - 6 * 3600,
             rotation_ts=ts - 5 * 3600, rotation_ok=1, rotation_removed=1),
    ]
    obs = s.last_report["extras"]["backup-server"]["repos"]
    obs["repo-e"] = {"cleaner": "script", "removed_ts": 0, "seen_since": ts - 60 * DAY, "prune_off": 1,
                     "prune_off_ts": ts - 20 * DAY, "prune_off_why": "turned off by hand 2026-01-01 with prune-off"}
    obs["repo-f"] = {"cleaner": "script", "removed_ts": 0, "seen_since": ts - 60 * DAY, "prune_off": 1,
                     "prune_off_ts": ts - 9 * DAY, "prune_off_why": "its cron line was commented out by hand"}
    obs["repo-g"] = {"cleaner": "script", "removed_ts": ts - 5 * 3600, "seen_since": ts - 60 * DAY,
                     "prune_off": 0, "prune_hand_off": 1}
    return s


def test_cleanup_turned_off_by_hand_is_not_an_alert():
    """Чистку выключили руками: это решение, а не встающая ротация. Ни в backup_rotation, ни в
    "чистка не работает" (не запускается N дней) такой репозиторий не идет."""
    now = datetime.now(timezone.utc)
    s = _off(now)
    rep, ext = s.last_report, collector.bsrv_extra(s.last_report)
    assert collector.prune_off(ext, "repo-e") and not collector.prune_off(ext, "repo-g")
    assert not collector.prune_off({}, "repo-e")
    why = collector.rotation_reasons(s, now)
    assert "repo-e" not in why and "repo-f" not in why
    pr = collector.prune_problems(rep["backup_server"], ext, now)
    assert "repo-e" not in pr and "repo-f" not in pr
    # без отметки helper'а тот же repo-e - встающая ротация и чистка, которая не запускается
    del rep["extras"]["backup-server"]["repos"]["repo-e"]["prune_off"]
    assert "repo-e" in collector.rotation_reasons(s, now)
    assert collector.prune_problems(rep["backup_server"], collector.bsrv_extra(rep), now)["repo-e"][0] == "idle"


def test_cleanup_off_rows_and_steps():
    """Во вкладке: выключенная с идущими бэкапами - пункт с шагами включить (пробный forget, prune-on,
    проверка, откат prune-off); замороженная - спокойная строка; чистка, которую helper включил сам
    вопреки crontab, - вопрос выключить или оставить."""
    now = datetime.now(timezone.utc)
    v = bsrv_cleanup.view(_off(now), now)
    off = {x["repo"]: x for x in v["off"]}
    assert set(off) == {"repo-e", "repo-f"}
    assert off["repo-e"]["live"] and not off["repo-f"]["live"]
    assert off["repo-f"]["why"] == "its cron line was commented out by hand" and off["repo-f"]["snaps"] == 13
    fx = off["repo-e"]["fix"]
    assert _ids(fx) == ["off_dry", "off_on", "off_check", "off_undo"]
    assert "forget --dry-run --no-lock" in fx[0]["cmd"] and "repo-e.env" in fx[0]["cmd"]
    assert fx[1]["cmd"] == "sudo /lib65/kervax/kervax-backupserver-helper prune-on repo-e"
    assert fx[3]["undo"] and fx[3]["cmd"].endswith("prune-off repo-e")
    assert [x["repo"] for x in v["hand"]] == ["repo-g"]
    hx = v["hand"][0]["fix"]
    assert _ids(hx) == ["hand_look", "hand_off", "hand_keep"] and hx[2]["alt"]
    assert hx[1]["cmd"].endswith("prune-off repo-g") and hx[2]["cmd"].endswith("prune-on repo-g")
    assert "restic-prune-repo-g.sh" in hx[0]["cmd"]
    # в архиве выключенная - тоже спокойная строка
    s = _off(now)
    s.last_report["setup_versions"]["backupserver-setup"] = "0.44"
    upgraded = {x["repo"]: x for x in bsrv_cleanup.view(s, now)["off"]}
    assert upgraded["repo-e"]["fix"][0] == {"id": "prune_preview", "cmd": f"{bsrv_cleanup.HELPER} prune-preview repo-e"}
    s.backup_repo_archive["repo-e"] = {"note": "заморожен"}
    assert not {x["repo"]: x for x in bsrv_cleanup.view(s, now)["off"]}["repo-e"]["live"]


def test_helper_turns_cleanup_off_and_keeps_it_off():
    """helper 0.34: prune-off / prune-on, regen-prune и adopt-legacy сохраняют выключенное состояние."""
    src = HELPER.read_text(encoding="utf-8")
    assert "KERVAX_SETUP_VERSION=0.49" in src and "\r" not in src
    assert 'prune-off)        shift; with_storage prune_locked cmd_prune_switch off "$@" ;;' in src
    assert 'prune-on)         shift; with_storage prune_locked cmd_prune_switch on "$@" ;;' in src
    regen = src[src.index("cmd_regen_prune() {"):]
    regen = regen[:regen.index("\n}\n")]
    assert 'write_prune_script "$name" "$kl" "$kd" "$kw" "$km" "$state" "$why"' in regen and "state=keep" in regen
    # новая выдача - чистка включена, повторная у существующего репозитория - как было
    prov = src[src.index("cmd_provision_client() {"):]
    assert 'pstate=keep' in prov[:prov.index("\n}\n")]
    adopt = src[src.index("cmd_adopt_legacy() {"):]
    adopt = adopt[:adopt.index("\n}\n")]
    assert "legacy_schedule" in adopt and "pstate=off" in adopt
    stats = src[src.index("cmd_stats() {"):]
    stats = stats[:stats.index("\n}\n")]
    for k in ('prune_off', 'prune_off_ts', 'prune_off_why', 'prune_hand_off'):
        assert f'\\"{k}\\":' in stats, k


@pytest.mark.parametrize("scenario", ["bsrv_prune_off.sh", "bsrv_snap_guard.sh", "bsrv_full_disk.sh"])
def test_helper_scenario_in_a_shell(scenario):
    """Сценарии tests/sh: настоящий helper в отдельном каталоге с поддельными crontab, restic и docker
    (выключенная чистка; снимки, даты которых не сходятся; полный диск). Нужен Linux и root (helper меняет владельца файлов), иначе пропуск;
    на Windows его гоняют в WSL: wsl -u root -- bash tests/sh/bsrv_prune_off.sh <корень репо>."""
    import os
    if sys.platform != "linux" or os.geteuid() != 0 or not shutil.which("python3"):
        pytest.skip("нужен Linux, root и python3")
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run(["bash", str(Path(__file__).parent / "sh" / scenario), str(root)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and r.stdout.strip().endswith("PASS"), r.stdout + r.stderr


def test_panel_offers_the_rest_server_the_helper_installs():
    """RESTSRV_TARGET фронта - образ из helper'а, а кнопка обновления ждет helper с этим образом."""
    src = HELPER.read_text(encoding="utf-8")
    page = (HELPER.parents[1] / "frontend" / "src" / "BackupsPage.tsx").read_text(encoding="utf-8")
    image = re.search(r'^REST_IMAGE="restic/rest-server:([\d.]+)"$', src, re.M).group(1)
    assert f"const RESTSRV_TARGET = '{image}'" in page
    have = re.search(r"^KERVAX_SETUP_VERSION=([\d.]+)", src, re.M).group(1)
    need = re.search(r"const RESTSRV_UPDATE_HELPER = '([\d.]+)'", page).group(1)
    assert [int(x) for x in need.split(".")] <= [int(x) for x in have.split(".")]


def test_bsrv_sec_scenario_in_a_shell():
    """Сценарий tests/sh/bsrv_sec.sh (helper 0.36): имена, repopass и hpass проверяются до htpasswd и
    env очистки, hpass не в argv, состояние недельной проверки не подложить и не выполнить, метрики
    очистки не идут по симлинку, ответы спула не уводятся. Нужен Linux и root, иначе пропуск;
    на Windows его гоняют в WSL: wsl -u root -- bash tests/sh/bsrv_sec.sh <корень репо>."""
    import os
    if sys.platform != "linux" or os.geteuid() != 0 or not shutil.which("python3"):
        pytest.skip("нужен Linux, root и python3")
    root = Path(__file__).resolve().parents[2]
    r = subprocess.run(["bash", str(Path(__file__).parent / "sh" / "bsrv_sec.sh"), str(root)],
                       capture_output=True, text=True, timeout=300)
    assert r.returncode == 0 and r.stdout.strip().endswith("PASS"), r.stdout + r.stderr
