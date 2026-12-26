"""Ответы helper'ов на языке панели (frontend/src/helperText.ts).

Фраза берется из самого скрипта helper'а и подставляется, как это делает bash: разойдется текст
в скрипте и разбор во фронте - тест покажет, а не человек увидит английский посреди русского.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FRONT = ROOT / "frontend"
CLI = FRONT / "node_modules" / "rolldown" / "bin" / "cli.mjs"
CYR = re.compile("[а-яё]", re.I)
BACKUP = (ROOT / "agent" / "backup-setup.sh").read_text(encoding="utf-8")
SERVER = (ROOT / "agent" / "backupserver-setup.sh").read_text(encoding="utf-8")

_HOLDS = ("$out holds $have dumps, and it is not known how many of them are to be kept: with $keep the next run "
          "leaves $keep and removes the rest. Nothing was changed: $how. To agree to the removal, run on the node: ")
_RUN = ("sudo KV_DUMP_KEEP=$keep${KV_DUMP_DIR:+ KV_DUMP_DIR=$KV_DUMP_DIR} KV_DUMP_MINFREE=$minfree "
        "/lib65/kervax/kervax-backup-helper dump-setup $engine${container:+ $container}")
_CMD = {"${KV_DUMP_DIR:+ KV_DUMP_DIR=$KV_DUMP_DIR}": "", "${container:+ $container}": " app-db", "$minfree": "10",
        "$engine": "pg", "$keep": "3", "$out": "/backup/pg/app-db"}
# скрипт, фраза в нем, подстановки, что обязано быть в русском тексте
PHRASES = [
    (BACKUP, _HOLDS + _RUN, {**_CMD, "$have": "12", "$how": "keep more than 12 (30 at most), or move the older ones away"},
     ("дампов: 12", "При 3 ", "Укажите хранить больше 12",
      "sudo KV_DUMP_KEEP=3 KV_DUMP_MINFREE=10 /lib65/kervax/kervax-backup-helper dump-setup pg app-db")),
    (BACKUP, _HOLDS + _RUN, {**_CMD, "$have": "40", "$how": "move the older ones away"}, ("дампов: 40", "Перенесите старые")),
    (BACKUP, "another run of the helper is changing the same files for more than a minute, nothing was changed - try again",
     {}, ("Ничего не изменено",)),
    (BACKUP, "$out is a system directory - dumps go to /backup or to a directory of their own (/data/dumps, /mnt/backup)",
     {"$out": "/etc/pg"}, ("/etc/pg - системный каталог",)),
    (BACKUP, "$out cannot hold dumps: a part of the path belongs to another user or others may write to it, and root "
             "would follow whatever they put there", {"$out": "/srv/x"}, ("/srv/x не подходит",)),
    (BACKUP, "the dump script of $slot could not be written to $DUMPS_D", {"$slot": "pg@app-db", "$DUMPS_D": "/etc/dumps.d"},
     ("PostgreSQL (app-db)", "/etc/dumps.d")),
    (BACKUP, "PostgreSQL has no databases to dump", {}, ("нет баз",)),
    (BACKUP, "the path of the ClickHouse data has unusual characters", {}, ("необычные символы",)),
    (BACKUP, "k0s backup failed: ", {}, ("k0s backup завершился ошибкой: -",)),
    (BACKUP, "k3s etcd-snapshot failed: ", {}, ("k3s etcd-snapshot завершился ошибкой",)),
    (BACKUP, "the cluster snapshot is empty", {}, ("пустым",)),
    (BACKUP, "no k0s/k3s found - an etcd snapshot has to be taken with etcdctl manually", {}, ("etcdctl",)),
    (BACKUP, "no server token in $d/server: the snapshot could not be restored without it", {"$d": "/var/lib/k3s"}, ("токен",)),
    (BACKUP, "the state of k3s is not on this node ($d/server/db): an agent, or an external database, which needs a "
             "dump of its own", {"$d": "/var/lib/k3s"}, ("не на этой ноде",)),
    (BACKUP, "the SQLite copy of $1 failed: ${err:-${got:-the copy is empty}}",
     {"$1": "/data/g.db", "${err:-${got:-the copy is empty}}": "locked"}, ("/data/g.db: locked",)),
    (BACKUP, "INCLUDE_MODE or $other in $script was changed by hand, the helper does not know what it would overwrite - "
             "nothing changed", {"$other": "PATHS", "$script": "/opt/run.sh"}, ("/opt/run.sh", "изменен руками")),
    (BACKUP, "could not write the env", {}, ("настройки бэкапа",)),
    (BACKUP, "OK $slot dumps disabled; the files in $out were left in place: it is not a dump directory this helper lays out",
     {"$slot": "pg", "$out": "/srv/pg"}, ("PostgreSQL выключены", "/srv/pg оставлены")),
    (SERVER, "the image update failed, nothing was changed: ", {}, ("ничего не изменено: -",)),
    (SERVER, "the image update failed: TLS rest-server: $why (the HTTP one is updated, run the update again)",
     {"$why": "no answer"}, ("no answer. HTTP уже обновлен",)),
    (SERVER, "the image update failed: the HTTP rest-server is updated, it took too long to start to go on with the TLS one, "
             "run the update again", {}, ("до HTTPS очередь не дошла",)),
    (SERVER, "OK rest-server updated -> ${REST_IMAGE#*:} (was ${cur#*:}, now ${newver:-?}), $answer",
     {"${REST_IMAGE#*:}": "0.15.0", "${cur#*:}": "0.14.0", "${newver:-?}": "0.15.0",
      "$answer": "running, without an answer on 127.0.0.1:8000 as before the update"},
     ("до 0.15.0 (было 0.14.0)", "На 127.0.0.1:8000 не отвечает, как и до обновления")),
    (SERVER, "the prune scripts are being changed by another run for 5 minutes, nothing was changed - try again", {},
     ("Ничего не изменено",)),
    (SERVER, "repository provisioning is already running; retry later", {}, ("попробуйте позже",)),
    (SERVER, "prune scripts regenerated: $n${off:+, cleanup left off:$off}",
     {"$n": "4", "${off:+, cleanup left off:$off}": ", cleanup left off: web-1"}, ("пересобраны: 4.", "выключенной: web-1.")),
    (SERVER, "NOT regenerated, the new script could not be written:$failed (the previous one stays)", {"$failed": " db-1 db-2"},
     ("остался прежний: db-1 db-2.",)),
    (SERVER, "NOT cleaned until you confirm it, a full disk had cut the prune script or its cron file:$ask (look at KEEP= in ",
     {"$ask": " db-1 db-2"}, ("ждет вашего решения: db-1 db-2",)),
    (SERVER, "NOT regenerated, cut short by a full disk with no whole copy left, nothing is cleaned:$lost (put the line ",
     {"$lost": " db-4"}, ("целой копии нет", "db-4")),
    (SERVER, "$name: the prune script had been cut short by a full disk, written anew with the retention of $from: last $kl, ",
     {"$name": "db-5", "$from": "restic-prune-db-5.sh.bak-20260101-000000", "$kl": "3"}, ("db-5:", "bak-20260101-000000")),
    (SERVER, "NOT regenerated, the retention in them was changed by hand and would be lost:$left (restic-prune-<name>.sh in "
             "$PRUNE_DIR stays as it is)", {"$left": " db-3", "$PRUNE_DIR": "/opt/prune"}, ("изменен руками: db-3.",)),
]


def render(phrase: str, subs: dict[str, str]) -> str:
    for var in sorted(subs, key=len, reverse=True):
        phrase = phrase.replace(var, subs[var])
    assert "$" not in phrase, phrase
    return phrase


TEXTS = [render(p, subs) for _src, p, subs, _want in PHRASES]
_OK = "OK pg dumps enabled -> /backup/pg (before every backup, keeping 3, space threshold 10%)"
# как update-image складывает ответ о неудаче: почему, лог, чем кончился возврат прежнего образа
_UP, _TLS = "the image update failed: ", "TLS rest-server: "
_NO = "rest-server did not return HTTP 401 at http://127.0.0.1:8000/ in 60 s (last response: 000)"
FAILS = {
    f"{_UP}{_NO}; its log: listen refused. bye. The previous image is back and answers":
        "Обновление образа не удалось: rest-server не ответил на http://127.0.0.1:8000/ за 60 с, в логе: listen refused. bye. "
        "Прежний образ вернулся и отвечает",
    f"{_UP}rest-server is not running. The previous image is back and runs":
        "Обновление образа не удалось: rest-server не запущен. Прежний образ вернулся и работает",
    f"{_UP}port is taken . The previous image did not start again, the rest-server may be DOWN: no such image ":
        "Обновление образа не удалось: port is taken. Прежний образ не запустился, rest-server может НЕ РАБОТАТЬ: no such image",
    f"{_UP}{_TLS}kervax-rest-tls does not stay up, docker starts it again and again; its log: x. The previous image is "
    f"started again, but: {_NO.replace(': 000', ': 502')} (the HTTP one is updated, run the update again)":
        "Образ HTTPS rest-server не обновился: kervax-rest-tls не держится, docker перезапускает его раз за разом, в логе: x. "
        "Прежний образ запущен снова, но: rest-server не вернул HTTP 401 на http://127.0.0.1:8000/ за 60 с, последний ответ "
        "502. HTTP уже обновлен, запустите обновление еще раз.",
}
_FAIL_PARTS = ("The previous image did not start again, the rest-server may be DOWN: ", "The previous image is started again, but: ",
               "The previous image is back and runs", "The previous image is back and answers", "; its log: $log",
               "does not stay up, docker starts it again and again", "is not running",
               "did not return HTTP $want at $url in $((SECONDS - from)) s (last response: $PROBE_CODE)",
               "running, without an answer on 127.0.0.1:$port as before the update")
EXTRA = [
    # несколько строк ответа regen-prune
    "\n".join(("prune scripts regenerated: 2", *(t for t in TEXTS if t.startswith("NOT regenerated")))),
    _OK + " WARNING: /backup/pg holds 12 dumps, the next run leaves 3 - the first dump will be taken with the next scheduled backup",
]


def test_phrases_are_the_ones_of_the_helpers():
    for src, phrase, _subs, _want in PHRASES:
        assert phrase in src, phrase
    for part in _FAIL_PARTS:
        assert part in SERVER, part
    assert "WARNING: $out holds $have dumps, the next run leaves $keep" in BACKUP


def _run(tmp_path, lang: str) -> dict[str, list[str]]:
    node = shutil.which("node")
    if not node or not CLI.exists():
        pytest.skip("нет node или node_modules фронта (npm ci в frontend)")
    src, out = tmp_path / "texts.json", tmp_path / "check.mjs"
    texts = TEXTS + EXTRA + list(FAILS)
    src.write_text(json.dumps(texts), encoding="utf-8")
    subprocess.run(
        [node, str(CLI), "tests/helperText.check.ts", "--format", "esm", "--platform", "node",
         "--banner", "globalThis.localStorage={getItem(k){return k==='kervax_lang'?'en':null},setItem(){},removeItem(){}};",
         "-o", str(out)], cwd=FRONT, check=True, capture_output=True)
    run = subprocess.run([node, str(out), str(src), lang], cwd=FRONT, check=True, capture_output=True, text=True,
                         encoding="utf-8")
    return dict(zip(texts, json.loads(run.stdout)))


def test_helper_answers_in_russian(tmp_path):
    got = _run(tmp_path, "ru")
    for text, (_src, _p, _subs, want) in zip(TEXTS, PHRASES):
        plain, fail = got[text]
        assert fail == plain, text
        for part in want:
            assert part in plain, (part, plain)
    assert {t: got[t][0] for t in FAILS} == FAILS
    several, enabled = (got[t][0] for t in EXTRA)
    assert "пересобраны: 2." in several and "db-1 db-2" in several and "db-3" in several and "NOT" not in several
    assert "лежит дампов: 12, следующий запуск оставит 3" in enabled and "Первый дамп" in enabled


def test_helper_answers_in_english(tmp_path):
    left = {t: en for t, (en, _fail) in _run(tmp_path, "en").items() if CYR.search(en) or "{" in en}
    assert not left, "\n".join(left.values())
