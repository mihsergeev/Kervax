"""Сохраненные отчеты серверов через маску секретов 1.8.218 и ключи кронов в точном виде.

servers.last_report: сервер, переставший слать отчеты, держал тексты helper'ов (команды кронов,
строки логов, ошибки задач и воркеров) в старой маске, а адрес репозитория бэкапа из отчетов до
1.8.7 - с логином и паролем. Здесь отчет проходит то же, что отчет на приеме:
secret_masks.clean_helper_report и backup_target.clean_report (fix разбора диска API и так строит
из шаблона, disk_fix.view).

Ключ задачи крона теперь - команда как в отчете, после маски (app/cron_watch.py), а не вид
same_mask, в который миграция 0158 переписала заглушки: в том виде разные задачи узла склеивались.
Сохраненный ключ (cron:<ключ> в alert_mutes и alert_snoozes, ключи задач в alert_state
cron_stuck_*, заглушки в mute_live и mute_over, known_issues["cron_stuck"]["sig"], tg_alerts.undo)
становится ключом задачи из отчета сервера, если она одна дает тот же вид
secret_masks.cron_key_form (как cron_watch.resolve; "<команда>" и "<команда> #2" для этого - одна
команда). Ключ 0158 записан маской 1.8.217: пароль echo | sudo -S, токен vault login, auth: и
прочее, что маска узнала позже, в нем открытым текстом. Поэтому ключ, который совпал с несколькими
задачами или ни с одной, записывается в виде cron_key_form (нынешняя маска поверх, как 0158
писала в виде same_mask): панель сопоставит его, когда задача станет одна. Два ключа сошлись в
один - одна заглушка: мьют один раз, снуз до более позднего срока. Строки - пачками по BATCH.
Повтор ничего не меняет; downgrade ничего не делает (вернуть старую маску нельзя и не нужно)."""

import copy
import functools
import re
from datetime import datetime, timezone

import sqlalchemy as sa
from alembic import op

from app.backup_target import clean_report
from app.queue_watch import where_text
from app.secret_masks import clean_helper_report, cron_key_form, same_mask

revision = "0159"
down_revision = "0158"
branch_labels = None
depends_on = None

PREFIX = "cron:"
KIND = "cron_stuck"
BATCH = 100


def _same(k: str) -> str:
    where, sep, cmd = k.partition("|")
    return where + sep + cron_key_form(cmd) if sep else k


def _live(rep) -> list[str]:
    """Ключи задач из блока cron отчета, как cron_watch.jobs (без проверки свежести блока)."""
    b = ((rep or {}).get("extras") or {}).get("cron") if isinstance(rep, dict) else None
    if not isinstance(b, dict) or b.get("v") != 1:
        return []
    out, seen = [], {}
    for j in b.get("jobs") or []:
        if not isinstance(j, dict) or not j.get("cmd"):
            continue
        key = f"{where_text(str(j.get('where') or ''))}|{j['cmd']}"
        seen[key] = seen.get(key, 0) + 1
        out.append(key if seen[key] == 1 else f"{key} #{seen[key]}")
    return out


def _resolver(live: list[str]):
    """Сохраненный ключ задачи -> ключ задачи из отчета (как cron_watch.resolve), иначе он же в виде
    cron_key_form (без секретов старой маски)."""
    exact = set(live)
    by: dict[str, set[str]] = {}
    for k in live:
        by.setdefault(_same(re.sub(r" #[0-9]+$", "", k)), set()).add(k)

    def conv(k):
        if not isinstance(k, str) or "|" not in k or k in exact:
            return k
        c = by.get(_same(k)) or set()
        return next(iter(c)) if len(c) == 1 else _same(k)
    return conv


@functools.lru_cache(maxsize=20000)
def _hides(k: str) -> bool:
    """Есть ли в ключе что скрыть (а не только лишние кавычки и пробелы)."""
    cmd = k.partition("|")[2]
    return cron_key_form(cmd) != same_mask(cmd)


def several(convs):
    """Ключ из записи о нескольких серверах или об удаленном: как у того сервера, где есть такая задача. Ключ, в
    котором скрывать нечего, остается как есть."""
    def conv(k):
        if not isinstance(k, str) or not _hides(k):
            return k
        same = _same(k)
        return next((x for c in convs if (x := c(k)) != same), same)
    return conv


def _key(conv, k):
    return PREFIX + conv(k[len(PREFIX):]) if isinstance(k, str) and k.startswith(PREFIX) else k


def _uniq(xs: list) -> list:
    out = []
    for x in xs:
        if x not in out:
            out.append(x)
    return out


def _ts(v):
    try:
        t = datetime.fromisoformat(str(v))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _snoozes(conv, d: dict) -> tuple[dict, dict]:
    """(снузы с новыми ключами, {новый ключ: старый ключ оставленного снуза})."""
    out: dict = {}
    src: dict = {}
    for k, v in d.items():
        nk = _key(conv, k)
        if nk in out:
            a, b = _ts(out[nk]), _ts(v)
            if a is not None and (b is None or b <= a):
                continue
        out[nk], src[nk] = v, k
    return out, src


def _merge(conv, d: dict, src: dict, fix=lambda _k, e: e) -> dict:
    """Ключи словаря через _key; совпали - запись оставленного снуза (или прежняя с тем же ключом),
    иначе первая."""
    new: dict = {}
    for k, e in d.items():
        nk = _key(conv, k)
        if nk not in new or src.get(nk) == k or k == nk:
            new[nk] = fix(k, e)
    return new


def _sig(conv, v):
    return _uniq([conv(x) for x in v]) if isinstance(v, list) else v


def _state(conv, st: dict, src: dict) -> dict:
    out = dict(st)
    for k, v in st.items():
        if not isinstance(k, str) or not k.startswith(KIND + "_"):
            continue
        if isinstance(v, list):
            out[k] = _sig(conv, v)
        elif isinstance(v, dict) and isinstance(v.get("sig"), list):
            out[k] = {**v, "sig": _sig(conv, v["sig"])}

    def over(k, e):
        if (k == KIND or (isinstance(k, str) and k.startswith(PREFIX))) and isinstance(e, dict) \
                and isinstance(e.get("sig"), list):
            return {**e, "sig": _sig(conv, e["sig"])}
        if isinstance(e, dict) and isinstance(e.get("sigs"), dict) and KIND in e["sigs"]:  # снуз всего сервера
            return {**e, "sigs": {**e["sigs"], KIND: _sig(conv, e["sigs"][KIND])}}
        return e

    if isinstance(st.get("mute_live"), dict):
        out["mute_live"] = _merge(conv, st["mute_live"], src)
    if isinstance(st.get("mute_over"), dict):
        out["mute_over"] = _merge(conv, st["mute_over"], src, over)
    return out


def _known(conv, ki: dict) -> dict:
    e = ki.get(KIND)
    if isinstance(e, dict) and isinstance(e.get("sig"), list):
        return {**ki, KIND: {**e, "sig": _sig(conv, e["sig"])}}
    return ki


def _undo(convs: dict, sids: list, u: dict) -> dict:
    """tg_alerts.undo: "keys" и "mute.keys" - по серверу алерта (у общего о нескольких - по ним всем), "prev" и
    "added" - по своему серверу."""
    gone = several([])  # сервер удален
    conv = convs[sids[0]] if len(sids) == 1 and sids[0] in convs else several([convs[x] for x in sids if x in convs])
    out = dict(u)
    if isinstance(u.get("keys"), list):
        out["keys"] = _uniq([_key(conv, k) for k in u["keys"]])
    m = u.get("mute")
    if isinstance(m, dict):
        m = dict(m)
        if isinstance(m.get("keys"), list):
            m["keys"] = _uniq([_key(conv, k) for k in m["keys"]])
        if isinstance(m.get("prev"), dict):
            m["prev"] = {s: _merge(convs.get(_int(s), gone), p, {}) if isinstance(p, dict) else p
                         for s, p in m["prev"].items()}
        if isinstance(m.get("added"), dict):
            m["added"] = {s: _uniq([_key(convs.get(_int(s), gone), k) for k in a]) if isinstance(a, list) else a
                          for s, a in m["added"].items()}
        out["mute"] = m
    return out


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _servers(ref) -> list:
    return [_int(x) for x in ref[len("srv:"):].split(",")] if isinstance(ref, str) and ref.startswith("srv:") else []


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # сборщик держит строки серверов в своих транзакциях: ждать его дольше - не выкатка, а зависание
        bind.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("last_report", sa.JSON),
                   sa.column("alert_mutes", sa.JSON), sa.column("alert_snoozes", sa.JSON),
                   sa.column("alert_state", sa.JSON), sa.column("known_issues", sa.JSON))
    ids = [r[0] for r in bind.execute(sa.select(srv.c.id).order_by(srv.c.id)).all()]
    convs: dict = {}
    for i in range(0, len(ids), BATCH):
        rows = bind.execute(sa.select(srv.c.id, srv.c.last_report, srv.c.alert_mutes, srv.c.alert_snoozes,
                                      srv.c.alert_state, srv.c.known_issues)
                            .where(srv.c.id.in_(ids[i:i + BATCH])).order_by(srv.c.id)).all()
        for sid, rep, mutes, snoozes, state, known in rows:
            vals = {}
            if isinstance(rep, dict):
                new = copy.deepcopy(rep)
                clean_helper_report(new)
                clean_report(new)
                if new != rep:
                    vals["last_report"] = rep = new
            conv = _resolver(_live(rep))
            convs[sid] = conv
            if isinstance(mutes, list):
                m = _uniq([_key(conv, x) for x in mutes])
                if m != mutes:
                    vals["alert_mutes"] = m
            src: dict = {}
            if isinstance(snoozes, dict):
                s, src = _snoozes(conv, snoozes)
                if s != snoozes:
                    vals["alert_snoozes"] = s
            if isinstance(state, dict):
                st = _state(conv, state, src)
                if st != state:
                    vals["alert_state"] = st
            if isinstance(known, dict):
                ki = _known(conv, known)
                if ki != known:
                    vals["known_issues"] = ki
            if vals:
                bind.execute(sa.update(srv).where(srv.c.id == sid).values(**vals))
    tg = sa.table("tg_alerts", sa.column("id", sa.Integer), sa.column("ref", sa.String), sa.column("undo", sa.JSON))
    tids = [r[0] for r in bind.execute(sa.select(tg.c.id).where(tg.c.undo.isnot(None)).order_by(tg.c.id)).all()]
    for i in range(0, len(tids), BATCH):
        for tid, ref, undo in bind.execute(sa.select(tg.c.id, tg.c.ref, tg.c.undo)
                                           .where(tg.c.id.in_(tids[i:i + BATCH])).order_by(tg.c.id)).all():
            if not isinstance(undo, dict):
                continue
            u = _undo(convs, _servers(ref), undo)
            if u != undo:
                bind.execute(sa.update(tg).where(tg.c.id == tid).values(undo=u))


def downgrade() -> None:
    pass
