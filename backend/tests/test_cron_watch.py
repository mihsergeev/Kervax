"""Кроны хоста и контейнеров (cron_watch, helper cron-setup): наслоение, зависание, мьют, "Что сломано",
алерт, раздел."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import collector, cron_watch as cw
from app.models import Server

NOW = datetime(2026, 10, 18, 12, 0, tzinfo=timezone.utc)
TS = int(NOW.timestamp())


def _job(cmd, ages=(), cpu=0, **kw):
    run = [{"pid": 100 + i, "age": a, "cpu": cpu, "procs": 2} for i, a in enumerate(sorted(ages, reverse=True))]
    return {"where": kw.pop("where", "host"), "kind": "cron", "user": "root", "sched": kw.pop("sched", "* * * * *"),
            "src": "/etc/cron.d/app", "cmd": cmd, "last": TS - 30, "runs": kw.pop("runs", 1440),
            "max": kw.pop("max", 0), "done": kw.pop("done", 0), "n": kw.pop("n", len(run)), "run": run, **kw}


def _rep(jobs=None, ts=TS, disc=0):
    return {"mem_total": 8 * 2**30, "mem_used": 2**30, "clock_unix": TS,
            "extras": {"cron": {"v": 1, "ts": ts, "journal": True, "disc24": disc,
                                "daemons": [{"where": "host", "kind": "cron", "mta": False, "jobs": len(jobs or [])}],
                                "jobs": jobs or [_job("/lib65/scripts/sync.sh")]}}}


def _srv(rep=None, mutes=None, state=None):
    return Server(id=1, name="app-a", token_hash="x", enabled=True, backup_not_required=True, last_seen=NOW,
                  offline_after_seconds=120, alert_sustain_seconds=900, last_report=rep or _rep(),
                  alert_state=state or {}, alert_mutes=mutes or [], cpu_alert_percent=0, mem_alert_percent=0,
                  disk_warn_percent=0, disk_alert_percent=0, disk_crit_percent=0, temp_alert_c=0,
                  conntrack_alert_percent=0, disk_temp_alert_c=0, db_conn_alert_percent=0,
                  web_5xx_alert_percent=0, kube_expiry_warn_days=[])


def test_overlap():
    # не идет - не о чем говорить; одна копия минуту - норма
    assert cw.trouble(_job("a")) is None
    assert cw.trouble(_job("a", [50])) is None
    # задача раз в минуту, которая иногда работает 70 секунд: вторая копия идет секунды - не наслоение
    assert cw.trouble(_job("a", [70, 10])) is None
    # вторая копия идет четверть часа - наслоение, предупреждение
    assert cw.trouble(_job("a", [1000, 940])) == (1, "наслаивается: идут 2 копии, самая старая 16 мин")
    # пять копий и больше - копятся, проблема
    assert cw.trouble(_job("a", [3600, 3540, 3480, 3420, 3360]))[0] == 2
    # всех копий больше, чем перечислено: судим по n
    assert cw.trouble(_job("a", [1000, 940], n=7)) == (2, "наслаивается: идут 7 копий, самая старая 16 мин")
    # после ушедшего алерта отбой с запасом: держится, пока вторая копия старше половины порога
    assert cw.trouble(_job("a", [600, 500])) is None
    assert cw.trouble(_job("a", [600, 500]), held=True)[0] == 1
    assert cw.trouble(_job("a", [600, 400]), held=True) is None


def test_hung():
    # обычная длительность известна: висит, когда в разы дольше (не меньше часа)
    j = _job("backup", [5 * 3600], max=3600, done=4, sched="0 3 * * *", runs=1)
    assert cw.usual(j) == (3 * 3600, 3600)
    assert cw.trouble(j) == (1, "висит 5 ч 0 мин, обычно до 1 ч 0 мин")
    assert cw.trouble(_job("backup", [2 * 3600], max=3600, done=4)) is None
    # короткая задача, законченных копий видели много: висит после часа
    j = _job("short", [3700], max=20, done=5)
    assert cw.usual(j) == (cw.HUNG_MIN, 1)
    assert cw.trouble(j) == (1, "висит 1 ч 1 мин, обычно меньше минуты")
    # истории нет - только совсем долгое
    assert cw.trouble(_job("new", [3 * 3600])) is None
    assert cw.trouble(_job("new", [7 * 3600]))[1] == "висит 7 ч 0 мин"
    # висит и крутит процессор (в среднем ядро и больше) - проблема, сколько съела - в тексте
    t = cw.trouble(_job("short", [7200], cpu=9000, max=20, done=5))
    assert t == (2, "висит 2 ч 0 мин, обычно меньше минуты, съела 2 ч 30 мин процессора")
    # и наслаивается, и висит - одной строкой
    t = cw.trouble(_job("short", [7200, 7140], max=20, done=5))
    assert t == (1, "наслаивается: идут 2 копии, самая старая 2 ч 0 мин, обычно меньше минуты")


def test_bogus_ps_age_is_not_a_hang():
    """ps из procps-ng 4.0.4 печатает etimes 4123168608 у процесса, который родился, пока ps читал
    /proc: минутный крон "висел 47721 сут", и та же цифра оседала в кэше как обычная длительность."""
    bogus = 4123168608
    rep = _rep([_job("/lib65/kervax/kervax-backup-helper refresh", [bogus], max=20, done=10)])
    rep["uptime_seconds"] = 576468
    assert cw.problems(_srv(rep), NOW) == []
    j = cw.jobs(rep)[0]
    assert j["run"][0]["age"] == 0
    # длительность из кэша helper'а 0.1: "обычно до 47721 сут" и предел в 130 лет - выбрасываем
    rep = _rep([_job("refresh", [3700], max=bogus, done=10)])
    rep["uptime_seconds"] = 576468
    j = cw.jobs(rep)[0]
    assert j["max"] == 0 and cw.usual(j) == (cw.HUNG_MIN, 1)
    assert cw.trouble(j) == (1, "висит 1 ч 1 мин, обычно меньше минуты")
    # без аптайма в отчете - только явный мусор, настоящая долгая копия остается
    rep = _rep([_job("long", [10 * 86400], max=3600, done=4)])
    assert cw.jobs(rep)[0]["run"][0]["age"] == 10 * 86400


def test_problems_text_mute_and_home():
    rep = _rep([_job("/lib65/scripts/sync.sh"), _job("php /app/yii cron/min5", [3600, 3540, 3480, 3420, 3360],
                                                   where="container app-cron-1", sched="*/5 * * * *")])
    s = _srv(rep)
    p = cw.problems(s, NOW)
    assert [x["key"] for x in p] == ["контейнер app-cron-1|php /app/yii cron/min5"]
    assert p[0]["text"] == ("крон контейнер app-cron-1 (*/5 * * * *) наслаивается: идут 5 копий, самая старая 1 ч 0 мин\n"
                            "↳ php /app/yii cron/min5")
    assert p[0]["since"] == datetime.fromtimestamp(TS - 3600, timezone.utc).isoformat()
    rows = [x for x in collector.server_problems(s, NOW) if x["kind"] == "cron_stuck"]
    assert [r["level"] for r in rows] == [2] and rows[0]["mute"] == "cron:контейнер app-cron-1|php /app/yii cron/min5"
    # заглушить одну задачу: насовсем и на время
    s.alert_mutes = ["cron:контейнер app-cron-1|php /app/yii cron/min5"]
    assert cw.problems(s, NOW) == []
    s.alert_mutes = []
    s.alert_snoozes = {"cron:контейнер app-cron-1|php /app/yii cron/min5": (NOW + timedelta(days=1)).isoformat()}
    assert cw.problems(s, NOW) == []
    v = cw.view(s, NOW)
    row = [j for j in v["jobs"] if j["n"]][0]
    assert row["mute"] == {"until": (NOW + timedelta(days=1)).isoformat()} and row["level"] == 2
    assert row["where"] == "контейнер app-cron-1" and row["runs"] == 1440 and row["usual"] == 0
    # срок снуза вышел - снова в беде
    s.alert_snoozes = {"cron:контейнер app-cron-1|php /app/yii cron/min5": (NOW - timedelta(minutes=1)).isoformat()}
    assert len(cw.problems(s, NOW)) == 1


def test_view_lost_output_and_daemons():
    rep = _rep([_job("docker exec -i app bash -c x 2>&1 >> /var/log/x.log", lost="err", order=1),
                _job("/lib65/scripts/a.sh", lost="both", max=90, done=2)], disc=28)
    v = cw.view(_srv(rep), NOW)
    assert v["disc24"] == 28 and v["journal"] is True
    assert v["daemons"] == [{"where": "на хосте", "kind": "cron", "mta": False, "jobs": 2}]
    a, b = v["jobs"]
    assert a["lost"] == "err" and a["order"] is True
    assert b["lost"] == "both" and "order" not in b and b["usual"] == 90


def test_stale_block_is_not_judged():
    s = _srv(_rep([_job("a", [1000, 940])], ts=TS - 3600))
    assert cw.problems(s, NOW) == [] and cw.view(s, NOW) is None


def test_held_comes_from_the_sent_alert():
    j = _job("a", [600, 500])
    s = _srv(_rep([j]), state={"cron_stuck_sig": ["на хосте|a"]})
    assert [x["level"] for x in cw.problems(s, NOW)] == [1]
    assert cw.problems(_srv(_rep([j])), NOW) == []


def test_snooze_accepts_a_cron_key():
    from app.schemas import AlertSnoozeIn
    k = "cron:на хосте|/usr/bin/docker exec -i app bash -c './yii cron/min5' 2>&1 >> /var/log/x.log"
    assert AlertSnoozeIn(kind=k, hours=24).kind == k


def test_own_unit_does_not_alert():
    assert collector.own_helper_unit("kervax-cron.service")


def test_alert_condition():
    rep = _rep([_job("a", [3600, 3540, 3480, 3420, 3360]), _job("b", [1000, 940])])
    lv, ctx = collector._server_conditions(_srv(rep), NOW)["cron_stuck"]
    assert lv == 2 and ctx["sig"] == ["на хосте|a", "на хосте|b"]
    assert ctx["detail"].startswith("крон на хосте (* * * * *) наслаивается: идут 5 копий")
    assert collector._server_conditions(_srv(_rep()), NOW)["cron_stuck"][0] == 0


def test_helper_script():
    src = (Path(__file__).resolve().parents[2] / "agent" / "cron-setup.sh").read_text(encoding="utf-8")
    assert "KERVAX_SETUP_VERSION=0.10" in src and "KERVAX_SETUP_ALWAYS=1" in src and "\r" not in src
    # 0.2: etimes дольше аптайма (procps-ng 4.0.4) - копия только что началась; мусор из кэша выбрасывается
    assert 'UP=$(cut -d. -f1 /proc/uptime' in src and "$3 + 0 > up + 5) ? 0 : $3" in src and "34560000" in src
    # обратный слэш в команде удваивается так, что mawk его не теряет: иначе отчет не JSON
    assert '_jn = split(s, _jp, "\\\\")' in src
    # пароли в командах маскируются: password=, mysql -p, user:pass@ в адресе, curl -u, Bearer
    # (0.9: одна маска для cron, logerr, queues, workers - test_helper_secret_mask.py)
    assert "function mask(" in src and '" -p" MV' in src and '"@"' in src and "mbear(s)" in src
    # журнал читается по курсору, после сбоя курсора - с прошлого чтения, не за сутки снова
    assert "--after-cursor" in src and "--show-cursor" in src and 'since=$cts' in src
    # имя контейнера: docker ps один раз в файл (where_of идет в $(...), переменная бы не дожила)
    assert '"$TMPD/dps"' in src and "DNAME" not in src
    # порядок перенаправлений: 2>&1 до >> file отдает stderr в cron
    assert "ordbug" in src and '\\"order\\":1' in src


# Пары задач, которые в виде same_mask одинаковы, а задачи разные (повторное ревью маски)
_TWINS = [
    ('curl -fsS "https://hc.example.test/ping?token=***&check=backup"',
     'curl -fsS "https://hc.example.test/ping?token=***&check=db"'),
    ("php run.php --dsn='mysql:host=db1;password=***;dbname=a'", "php run.php --dsn='mysql:host=db1;password=***;dbname=b'"),
    ("curl -H 'Cookie: ***' https://a.example.test/one", "curl -H 'Cookie: ***' https://a.example.test/two"),
    ('echo "a  b"', "echo 'a b'"),
]


@pytest.mark.parametrize("a,b", _TWINS)
def test_twin_jobs_never_share_a_mute(a, b):
    """Разные задачи узла: разные ключи в разделе, заглушка, снуз и "уже сообщали" одной не держат
    другую. Сохраненный ключ в виде same_mask (так их переписала миграция 0158), подходящий к обеим,
    не держит ни одну и остается на месте; подходящий к одной (вторую убрали) - держит ее."""
    from app.secret_masks import same_mask
    ages = [3600, 3540, 3480, 3420, 3360]
    rep = _rep([_job(a, ages), _job(b, ages)])
    s = _srv(rep)
    assert [j["key"] for j in cw.view(s, NOW)["jobs"]] == [f"на хосте|{a}", f"на хосте|{b}"]
    assert len(cw.problems(s, NOW)) == 2
    s = _srv(rep, mutes=[f"cron:на хосте|{a}"])
    assert [x["key"] for x in cw.problems(s, NOW)] == [f"на хосте|{b}"]
    rows = cw.view(s, NOW)["jobs"]
    assert rows[0]["mute"] == {"perm": True} and "mute" not in rows[1]
    s.alert_mutes, s.alert_snoozes = [], {f"cron:на хосте|{b}": "2027-01-01T00:00:00+00:00"}
    assert [x["key"] for x in cw.problems(s, NOW)] == [f"на хосте|{a}"]
    old = f"cron:на хосте|{same_mask(a)}"
    assert same_mask(a) == same_mask(b) and old not in (f"cron:на хосте|{a}", f"cron:на хосте|{b}")
    s = _srv(rep, mutes=[old])
    assert len(cw.problems(s, NOW)) == 2 and cw.mute_alias(s) == {}
    assert not any("mute" in r for r in cw.view(s, NOW)["jobs"]) and s.alert_mutes == [old]
    held = _srv(rep, state={"cron_stuck_sig": [same_mask(a)]})
    assert cw._held(held) == {same_mask(a)}
    one = _srv(_rep([_job(b, ages)]), mutes=[old])
    assert cw.problems(one, NOW) == [] and cw.view(one, NOW)["jobs"][0]["mute"] == {
        "perm": True, "key": old[len("cron:"):]}
    assert cw.mute_alias(one) == {old: f"cron:на хосте|{b}"}


def test_same_key_twice_in_a_report_gets_its_own_key():
    """Две строки отчета с одним ключом (старый helper склеивал по своей маске, а панель скрыла
    больше): у второй "#2", заглушка первой ее не держит."""
    cmd = "mysqldump -p*** app"
    ages = [3600, 3540, 3480, 3420, 3360]
    s = _srv(_rep([_job(cmd, ages), _job(cmd, ages)]), mutes=[f"cron:на хосте|{cmd}"])
    keys = [j["key"] for j in cw.view(s, NOW)["jobs"]]
    assert keys == [f"на хосте|{cmd}", f"на хосте|{cmd} #2"]
    assert [x["key"] for x in cw.problems(s, NOW)] == [f"на хосте|{cmd} #2"]


def test_legacy_mute_is_judged_by_the_job_it_holds():
    """Заглушка в виде same_mask (миграция 0158) держит задачу с другим точным ключом: mute_watch
    судит ее по беде этой задачи ("есть", текст задачи), а не считает тихой."""
    from app.secret_masks import same_mask
    a = 'echo "a  b"'
    old = "cron:на хосте|" + same_mask(a)
    s = _srv(_rep([_job(a, [3600, 3540, 3480, 3420, 3360])]), mutes=[old])
    live = collector.mute_life(s, NOW, {}, True)[0]
    assert live[old]["on"] == 1 and "наслаивается" in live[old]["w"]


@pytest.mark.parametrize("awk", ["mawk", "gawk", "busybox"])
def test_helper_keeps_commands_the_mask_makes_the_same_apart(awk, tmp_path):
    """cron-setup 0.10: две команды, которые маска делает одинаковыми (разные пароли), - две задачи,
    у второй " #2", и каждая считает свои копии и запуски по журналу; одна и та же строка дважды -
    одна задача."""
    import json
    import re
    import shutil
    import subprocess
    import sys
    if sys.platform != "linux" or not shutil.which(awk):
        pytest.skip(f"нужны Linux и {awk}")
    src = (Path(__file__).resolve().parents[2] / "agent" / "cron-setup.sh").read_text(encoding="utf-8")
    body = re.search(r"<<'HELPER_EOF'\n(.*?)\nHELPER_EOF\n", src, re.S).group(1)
    fn = re.search(r"\nAWKFN='\n(.*?)\n'\n", body, re.S).group(1)
    prog = re.search(r'''"\$AWKFN"'\n(.*?)\n  }' t=cache''', body, re.S).group(1) + "\n  }"
    (tmp_path / "prog.awk").write_text(fn + "\n" + prog + "\n", encoding="utf-8")
    pa, pb = "s3cr3t-" "example-a", "s3cr3t-" "example-b"
    rows = ["M\t10\tcron\thost\t0"] + [f"T\t10\t/etc/cron.d/app\troot\t* * * * *\tnone\tmysqldump -p{p} app > /dev/null"
                                       for p in (pa, pb, pa)]
    tree = [f"J\t10\t{100 + i}\t1000\t0\t1\tmysqldump -p{p} app > /dev/null" for i, p in enumerate((pa, pb, pb))]
    journal = [f"{TS - 60}.0 h CRON[1]: (root) CMD (mysqldump -p{pb} app > /dev/null)"]
    for name, lines in (("cache", []), ("rows", rows), ("tree", tree), ("j", journal)):
        (tmp_path / name).write_text("".join(x + "\n" for x in lines), encoding="utf-8")
    cmd = ([awk] if awk != "busybox" else ["busybox", "awk"]) + [
        "-F", "\t", "-v", "OFS=\t", "-v", f"now={TS}", "-v", "jran=0", "-v", "jreset=0", "-v", "jcap=0", "-v", "jfast=0",
        "-v", "jmax=0", "-v", "maxrun=5", "-v", f"nc={tmp_path / 'nc'}", "-v", f"jout={tmp_path / 'jobs'}",
        "-f", str(tmp_path / "prog.awk"), "t=cache", str(tmp_path / "cache"), "t=rows", str(tmp_path / "rows"),
        "t=tree", str(tmp_path / "tree"), "t=j", str(tmp_path / "j")]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"})
    assert r.returncode == 0, r.stderr
    # строка - поля сортировки, SUBSEP (\034), JSON задачи (splitlines() режет и по \034)
    jobs = [json.loads(x.split("\034", 1)[1]) for x in (tmp_path / "jobs").read_text().split("\n") if x]
    got = sorted((j["cmd"], j["n"], j["last"] == TS - 60) for j in jobs)
    assert got == [("mysqldump -p*** app > /dev/null", 1, False), ("mysqldump -p*** app > /dev/null #2", 2, True)], got
    assert pa not in str(jobs) and pb not in str(jobs)


def test_legacy_key_of_twin_commands_holds_neither():
    """Команды, которые маска сделала одинаковыми ("<команда>" и "<команда> #2"), старый ключ в виде
    same_mask держал обе: какую он значит, не узнать - не держит ни одну, а точный ключ - свою."""
    live = ["на хосте|mysqldump -p*** app", "на хосте|mysqldump -p*** app #2", "на хосте|bash -c './x'"]
    legacy = "на хосте|mysqldump -p***  app"
    got = cw.resolve([legacy, live[0], live[1], "на хосте|bash -c ./x"], live)
    assert got == {live[0]: live[0], live[1]: live[1], "на хосте|bash -c ./x": live[2]}


def test_key_of_1_8_217_with_a_secret_holds_the_job_of_the_new_helper():
    """Ключ, записанный маской 1.8.217 (echo | sudo -S, vault login, auth: открытым текстом), держит
    задачу, которую helper 0.10 прислал уже под маской: вид маски считается нынешней маской."""
    s3 = "s3cr3t-example"
    tok = "Opq7xT2v" "R9kLm4Wn"
    pairs = {f"echo {s3} | sudo -S apt-get -y upgrade": "echo *** | sudo -S apt-get -y upgrade",
             f"vault login {s3}": "vault login ***",
             f"printf %s\\n {s3} | sudo -S id": "printf *** | sudo -S id",
             f"/srv/app.sh auth: {tok}": "/srv/app.sh auth: ***",
             "echo Quoted5ecret pw | sudo -S id": "echo *** | sudo -S id",
             "sudo -u app -S id <<< Hunter" "2xA b": "sudo -u app -S id <<< ***",
             "app --auth-header authorization=*** username=u,response=a1b2c3d4" "e5f6 --url https://y.example.test/":
                 "app --auth-header authorization=Digest username=u,response=*** --url https://y.example.test/"}
    live = ["на хосте|" + c for c in pairs.values()]
    got = cw.resolve(["на хосте|" + k for k in pairs], live)
    assert got == {"на хосте|" + k: "на хосте|" + c for k, c in pairs.items()}
    assert all(x not in cw.same_key(k) for k in got for x in (s3, tok, "Quoted5ecret", "a1b2c3d4" "e5f6", "2xA b"))
