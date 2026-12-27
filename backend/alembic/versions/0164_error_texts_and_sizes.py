"""Сохраненные тексты ошибок - через маску, отчеты и состояния - в пределы длины.

Ошибка докера у контейнера (в ней бывает его команда с паролем), причина пода, сообщение Flux и ошибки
helper'ов теперь маскируются на приеме. Старое лежит в последнем отчете, в текстах заглушенных бед
(alert_state["mute_live"]) и в уже написанных сообщениях: очередь доставки, история алертов, правка в Telegram.
В хронологии (server_events) таких текстов нет, историю алертов она берет оттуда же.
Отчет, который приняли до пределов длины (app/report_shape.py), обрезается как на приеме, а раздутое им
состояние - до размера, с которым панель работает: иначе она читала бы его каждый тик, пока нода не ответит.
Сначала только чтение и разбор, запись - в конце разом: строки заперты секунды. В режиме scale старый планировщик
в это время работает: каждую строку перед записью перечитываем под замком. Повтор ничего не меняет;
downgrade ничего не делает (вернуть секреты нельзя и не нужно). Здесь же идет то, что описано в 0163."""

import hashlib
import importlib.util
import json
import logging
from pathlib import Path

import sqlalchemy as sa
from alembic import op

from app.collector import docker_state_slim, state_fit
from app.report_data import INGEST_KEY, finite
from app.report_shape import mark, shorten
from app.secret_masks import clean_helper_report, mask_message, may_hide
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


def _timeline(state: dict) -> dict:
    snap = state.get("snap")
    if isinstance(snap, dict) and any(isinstance(snap.get(k), dict) and len(snap[k]) > HELD_MAX for k in ("c", "p")):
        return {}  # точка отсчета заново: что в таком снимке настоящее, уже не узнать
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


class _Column:
    """Колонка с текстом или json: что в ней исправить (fix: текст -> новый текст или None)."""

    def __init__(self, table: str, column: str, fix, key: str = "id", where=None, batch: int = BATCH, js: bool = True) -> None:
        self.table, self.column, self.fix, self.key, self.batch, self.js = table, column, fix, key, batch, js
        names = dict.fromkeys((key, column, *(where or {})))
        self.t = sa.table(table, *(sa.column(c) for c in names))
        self.k, col = self.t.c[key], self.t.c[column]
        self.raw = sa.cast(col, sa.Text) if js else col
        self.where = [col.is_not(None), *(rule(self.t.c[c]) for c, rule in (where or {}).items())]
        self.last = None
        self.todo: dict[int, tuple[str, str]] = {}  # ключ -> (отпечаток прочитанного, новое значение)

    def scan(self, bind) -> int:
        """Прочитать строки после последней прочитанной, частями по ключу. Ничего не запирает. Сколько прочитано."""
        n = 0
        while True:
            q = sa.select(self.k, self.raw).where(*self.where).order_by(self.k).limit(self.batch)
            rows = bind.execute(q if self.last is None else q.where(self.k > self.last)).all()
            for rid, text in rows:
                self.last = rid
                if (new := self._fixed(rid, text)) is not None:
                    self.todo[rid] = _print(text), new
            n += len(rows)
            if len(rows) < self.batch:
                return n

    def tail(self, bind, free: bool = False) -> None:
        """Записать, а потом дочитывать дописанное за это время, пока новых строк не останется: запись ждет чужой замок,
        и вместе с ним отпускают и новые строки. Проходов немного: последний читает единицы строк."""
        for _ in range(20):
            n = self.scan(bind)
            if not n and not self.todo:
                return
            self.write(bind, free)

    def again(self) -> None:
        """Последние строки прочитать еще раз: номер строка получает раньше, чем становится видна."""
        self.last = None if self.last is None else self.last - 1000

    def write(self, bind, free: bool = False) -> None:
        """Записать. Пока шло чтение, строку мог поменять работающий планировщик: читаем ее еще раз под замком, и
        если она уже другая, исправляем нынешнюю, а не возвращаем прежнюю. free - занятые строки не ждать."""
        val = "CAST(:v AS JSON)" if self.js and bind.dialect.name == "postgresql" else ":v"
        q = sa.text(f"UPDATE {self.table} SET {self.column} = {val} WHERE {self.key} = :i")  # noqa: S608 - имена ниже, постоянные
        ids, n = sorted(self.todo), 0
        for i in range(0, len(ids), self.batch):
            now = bind.execute(sa.select(self.k, self.raw).where(self.k.in_(ids[i:i + self.batch]), *self.where)
                               .order_by(self.k).with_for_update(skip_locked=free, key_share=True)).all()  # новые доставки на событие ссылаются
            out = []
            for rid, text in now:
                was, new = self.todo[rid]
                if _print(text) != was:
                    new = self._fixed(rid, text)
                if new is not None:
                    out.append({"i": rid, "v": new})
            if out:
                bind.execute(q, out)
                n += len(out)
        if n:
            log.info("%s.%s: исправлено строк %s", self.table, self.column, n)
        self.todo = {}

    def _fixed(self, rid, text: str) -> str | None:
        if not self.js:
            new = self.fix(text)
            return new if new != text else None
        try:
            old = json.loads(text)
            new = self.fix(json.loads(text), text) if isinstance(old, dict) else old
            return json.dumps(finite(new), allow_nan=False) if new != old else None
        except Exception as exc:  # noqa: BLE001 - одна кривая строка не должна останавливать обновление
            log.warning("%s.%s, строка %s: не разобрать (%s), осталась как была", self.table, self.column, rid, type(exc).__name__)
            return None


def _print(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).digest()


def _patience(bind) -> None:
    """Сколько ждать чужой замок. Сборщик держит строки серверов в своих транзакциях, и обычных 10 секунд здесь мало:
    ошибка отбросила бы минуты чтения, а под нагрузкой и следующая попытка могла бы кончиться тем же. Дольше минуты -
    уже зависание: backend упадет, docker запустит его снова, и обновление пойдет с начала."""
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("SET LOCAL lock_timeout = '60s'"))


def _saved_keys():
    spec = importlib.util.spec_from_file_location("saved_0163", Path(__file__).with_name("0163_mask_mysql_dsn.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _if(check, fix):
    return lambda v, text: fix(v) if check(text) else v


def upgrade() -> None:
    bind = op.get_bind()
    _patience(bind)
    texts = {"kind": lambda c: c != "access_change"}
    # порядок записи - как запирает панель: доставка, сообщение (чистка очереди), сервер, хронология, запись с кнопками.
    # История алертов только дописывается, и строк в ней больше всего: она первой, пока серверы еще свободны
    cols = [
        _Column("alert_events", "text", mask_message, js=False, where={**texts, "section": lambda c: c != "sites"}),
        _Column("notification_deliveries", "target", _if(lambda x: "policy_message" in x and may_hide(x), _target)),
        _Column("notification_events", "payload", _if(may_hide, _payload)),
        _Column("servers", "last_report", lambda v, _: _report(v), batch=1),
        _Column("servers", "alert_state", lambda v, _: _state(v), batch=1),
        _Column("timeline_state", "state", lambda v, _: _timeline(v), key="server_id", batch=1),
        _Column("tg_alerts", "text", lambda x: mask_message(x, markup=True), js=False,
                where={**texts, "ref": lambda c: c.not_like("chk:%")}),
    ]
    for c in cols:
        c.scan(bind)
    grow = [c for c in cols if c.table not in ("servers", "timeline_state")]  # сюда строки дописывают
    for c in cols:
        if c in grow:
            c.tail(bind)
        else:
            if c.column == "last_report":  # до первой записи в серверы: дальше их пишут в три прохода
                _saved_keys().lock(bind)
            c.scan(bind)
            if c.table == "timeline_state" and c.todo and bind.dialect.name == "postgresql":
                # хронология пишет строки в любом порядке: построчно мы могли бы ждать друг друга
                bind.execute(sa.text("LOCK TABLE timeline_state IN SHARE ROW EXCLUSIVE MODE"))
            c.write(bind)
        if c.column == "alert_state":  # отчеты и состояния уже в пределах длины: проход по ним короткий
            _saved_keys().rewrite()
            _patience(bind)  # 0161 и 0159 ставят свои 10 секунд
    # Серверы заперты, новых сообщений почти не будет: дописанное за время ожидания. Занятых строк не ждем - их
    # владелец сам может ждать сервер
    for c in grow:
        c.again()
        c.tail(bind, free=True)


def downgrade() -> None:
    pass
