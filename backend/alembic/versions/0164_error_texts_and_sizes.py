"""Сохраненные тексты ошибок - через маску, отчеты и состояния - в пределы длины.

Ошибка докера у контейнера (в ней бывает его команда с паролем), причина пода, сообщение Flux и ошибки
helper'ов теперь маскируются на приеме. Старое лежит в последнем отчете, в текстах заглушенных бед
(alert_state["mute_live"]) и в уже написанных сообщениях: очередь доставки, история алертов, правка в Telegram.
В хронологии (server_events) таких текстов нет, историю алертов она берет оттуда же.
Отчет, который приняли до пределов длины (app/report_shape.py), обрезается как на приеме, а раздутое им
состояние - до размера, с которым панель работает: иначе она читала бы его каждый тик, пока нода не ответит.
Сначала только чтение и разбор, запись - в конце разом: строки заперты секунды. Повтор ничего не меняет;
downgrade ничего не делает (вернуть секреты нельзя и не нужно)."""

import json
import logging

import sqlalchemy as sa
from alembic import op

from app.collector import docker_state_slim, state_fit
from app.report_data import INGEST_KEY, finite
from app.report_shape import mark, shorten
from app.secret_masks import SUSPECT, clean_helper_report, mask_message
from app.unobserved import HELD_MAX, keep

revision = "0164"
down_revision = "0163"
branch_labels = None
depends_on = None

log = logging.getLogger("alembic.runtime.migration")
BATCH = 1000


def _report(rep: dict) -> dict:
    if cut := mark(rep, shorten(rep)):
        was = rep.get(INGEST_KEY)
        rep[INGEST_KEY] = keep([*(map(str, was) if isinstance(was, list) else []), *cut])
    clean_helper_report(rep)
    return rep


def _state(state: dict) -> dict:
    if isinstance(state.get("docker"), dict):
        state["docker"] = dict(list(docker_state_slim(state["docker"]).items())[:HELD_MAX])
    for e in state["mute_live"].values() if isinstance(state.get("mute_live"), dict) else ():
        if isinstance(e, dict) and e.get("w"):
            e["w"] = mask_message(e["w"])
    return state_fit(None, state)


def _timeline(state: dict) -> dict | None:
    snap = state.get("snap")
    if isinstance(snap, dict) and any(isinstance(snap.get(k), dict) and len(snap[k]) > HELD_MAX for k in ("c", "p")):
        return None  # точка отсчета заново: что в таком снимке настоящее, уже не узнать
    return state


def _message(m) -> None:
    if isinstance(m, dict) and m.get("section") != "sites" and m.get("kind") != "access_change":
        for k in ("text", "full", "line"):
            if m.get(k):
                m[k] = mask_message(m[k], markup=True)


def _payload(p: dict) -> dict:
    _message(p.get("message"))
    return p


def _target(t: dict) -> dict:
    _message(t.get("policy_message"))
    return t


def _json(bind, table: str, column: str, fix, where: str = "", key: str = "id", batch: int = BATCH) -> list[tuple]:
    """[(ключ, новый json)] изменившихся строк. Читаем частями по ключу и текстом."""
    t = sa.table(table, sa.column(key), sa.column(column))
    raw, out, last = sa.cast(t.c[column], sa.Text), [], None
    while True:
        q = sa.select(t.c[key], raw).where(t.c[column].is_not(None)).order_by(t.c[key]).limit(batch)
        if last is not None:
            q = q.where(t.c[key] > last)
        if where and bind.dialect.name == "postgresql":
            q = q.where(raw.op("~*")(where))
        rows = bind.execute(q).all()
        for rid, text in rows:
            last = rid
            try:
                old = json.loads(text)
                new = fix(json.loads(text)) if isinstance(old, dict) else old
                if new != old:
                    out.append((rid, None if new is None else json.dumps(finite(new), allow_nan=False)))
            except Exception as exc:  # noqa: BLE001 - одна кривая строка не должна останавливать обновление
                log.warning("%s.%s, строка %s: не разобрать (%s), осталась как была", table, column, rid, type(exc).__name__)
        if len(rows) < batch:
            return out


def _texts(bind, table: str, markup: bool) -> list[tuple]:
    t = sa.table(table, *(sa.column(c) for c in ("id", "text", "kind", "section" if table == "alert_events" else "ref")))
    out, last = [], 0
    while True:
        q = sa.select(t.c.id, t.c.text).where(t.c.id > last, t.c.kind != "access_change").order_by(t.c.id).limit(BATCH)
        q = q.where(t.c.section != "sites") if table == "alert_events" else q.where(t.c.ref.not_like("chk:%"))
        if bind.dialect.name == "postgresql":
            q = q.where(t.c.text.op("~*")(SUSPECT))
        rows = bind.execute(q).all()
        for rid, text in rows:
            last = rid
            if (new := mask_message(text, markup=markup)) != text:
                out.append((rid, new))
        if len(rows) < BATCH:
            return out


def upgrade() -> None:
    bind = op.get_bind()
    pg = bind.dialect.name == "postgresql"
    if pg:
        # сборщик держит строки серверов в своих транзакциях: ждать его дольше - не выкатка, а зависание
        bind.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    js = "CAST(:v AS JSON)" if pg else ":v"
    todo = [
        ("notification_events", "payload", js, "id", _json(bind, "notification_events", "payload", _payload, SUSPECT)),
        ("notification_deliveries", "target", js, "id",
         _json(bind, "notification_deliveries", "target", _target, "policy_message.*(" + SUSPECT + ")")),
        ("alert_events", "text", ":v", "id", _texts(bind, "alert_events", False)),
        ("tg_alerts", "text", ":v", "id", _texts(bind, "tg_alerts", True)),
        ("timeline_state", "state", js, "server_id", _json(bind, "timeline_state", "state", _timeline, key="server_id", batch=1)),
        ("servers", "last_report", js, "id", _json(bind, "servers", "last_report", _report, batch=1)),
        ("servers", "alert_state", js, "id", _json(bind, "servers", "alert_state", _state, batch=1)),
    ]
    for table, column, val, key, rows in todo:
        if rows:
            log.info("%s.%s: исправлено строк %s", table, column, len(rows))
            q = sa.text(f"UPDATE {table} SET {column} = {val} WHERE {key} = :i")  # noqa: S608 - имена выше, постоянные
            for i in range(0, len(rows), BATCH):
                bind.execute(q, [{"i": rid, "v": v} for rid, v in rows[i:i + BATCH]])


def downgrade() -> None:
    pass
