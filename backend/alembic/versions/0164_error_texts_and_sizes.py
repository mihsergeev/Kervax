"""Сохраненные тексты ошибок - через маску, отчеты и состояния - в пределы длины.

Ошибка докера у контейнера (в ней бывает его команда с паролем), причина пода, сообщение Flux и ошибки
helper'ов теперь маскируются на приеме. Старое лежит в последнем отчете, в текстах заглушенных бед
(alert_state["mute_live"]) и в уже написанных сообщениях: очередь доставки, история алертов, правка в Telegram.
В хронологии (server_events) таких текстов нет, историю алертов она берет оттуда же.
Ключи кронов (в них команда) в лентах и событиях очереди - в том же виде, в какой 0159 приводит их у сервера: иначе
открытый алерт счел бы свою же задачу новой. Адреса лент, получателей и occurrence - хеши, исправлять в них нечего.
Отчет, который приняли до пределов длины (app/report_shape.py), обрезается как на приеме, а раздутое им
состояние - до размера, с которым панель работает: иначе она читала бы его каждый тик, пока нода не ответит.
Сначала только чтение и разбор, запись - в конце разом: строки заперты секунды. В режиме scale старый планировщик
в это время работает: каждую строку перед записью перечитываем под замком. Повтор ничего не меняет;
downgrade ничего не делает (вернуть секреты нельзя и не нужно). Здесь же идет то, что описано в 0163."""

import hashlib
import importlib.util
import json
import logging
import re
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


_MEMBER = re.compile(r"(cron:)?(.*?)(\|level:-?[0-9]+)?", re.S)


def _stream(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


class _Keys:
    """Ключи кронов вне строки сервера - через 0159, по задачам из отчета того же сервера. Только кронов: у остальных
    видов в ключе имя (воркер send-token:send-token_00), а не команда. Маска сделала бы из него чужой ключ."""

    def __init__(self, bind) -> None:
        self.bind, self.m, self.convs = bind, _load("0159_report_texts_cron_keys"), {}
        srv = sa.table("servers", sa.column("id"), sa.column("last_report"))
        self.rep = sa.select(sa.cast(srv.c.last_report, sa.Text))
        self.id = srv.c.id
        # ленты кронов: {адрес: сервер}. Ленты удаленных серверов добавляет message - по их событиям
        self.streams = {_stream(f"server:{i}:cron_stuck"): i for (i,) in bind.execute(sa.select(srv.c.id))}

    def _conv(self, sid: int):
        if sid not in self.convs:
            try:
                rep = _report(json.loads(self.bind.execute(self.rep.where(self.id == sid)).scalar() or "{}"))
            except Exception:  # noqa: BLE001 - кривой отчет: ключ все равно пройдет маску
                rep = {}
            self.convs[sid] = self.m._resolver(self.m._live(rep))
        return self.convs[sid]

    def fix(self, keys: list, sids, only: str = "") -> list:
        """Тот же список, если скрывать нечего. Сошедшиеся ключи - один. only - чинить ключи с таким началом."""
        conv = self.m.several([lambda k, i=i: self._conv(i)(k) for i in sids])
        out = []
        for x in keys:
            head, key, level = _MEMBER.fullmatch(x).groups("") if isinstance(x, str) and x.startswith(only) else ("", None, "")
            out.append(x if key is None else head + conv(key) + level)
        return keys if out == keys else sorted(set(out), key=str)

    def members(self, members: list, _text, stream: str) -> list:
        if stream not in self.streams:
            return members
        return self.fix(members, [i for i in [self.streams[stream]] if i is not None])

    def message(self, m) -> None:
        if not isinstance(m, dict):
            return
        if m.get("section") != "sites" and m.get("kind") != "access_change":
            for k in ("text", "full", "line"):
                if m.get(k):
                    m[k] = mask_message(m[k], markup=True)
        sids = [x for x in self.m._servers(m.get("ref")) if x is not None]
        if isinstance(m.get("mutes"), list):
            m["mutes"] = self.fix(m["mutes"], sids, "cron:")
        notice = m.get("notice")
        if m.get("kind") == "cron_stuck" and isinstance(notice, dict):
            self.streams.setdefault(_stream(str(notice.get("stream"))), None)
            if isinstance(notice.get("members"), list):
                notice["members"] = self.fix(notice["members"], sids)

    def payload(self, p: dict) -> dict:
        self.message(p.get("message"))
        self.message(p.get("envelope"))
        return p

    def target(self, t: dict) -> dict:
        self.message(t.get("policy_message"))
        return t

    def lifted(self, text: str) -> str:
        """Журнал: "<ключ заглушки>: заглушка снята: ..." """
        key, sep, why = text.partition(": заглушка ")
        if sep and key.startswith("cron:"):
            text = self.fix([key], ())[0] + sep + why
        return mask_message(text)


class _Column:
    """Колонка с текстом или json: что в ней исправить (fix: текст -> новый текст или None). by - колонка, которую
    fix получает третьей: по ней он узнает, чья строка. В такой колонке список, в остальных словарь."""

    def __init__(self, table: str, column: str, fix, key: str = "id", where=None, batch: int = BATCH, js: bool = True,
                 by: str = "") -> None:
        self.table, self.column, self.fix, self.key, self.batch, self.js, self.by = table, column, fix, key, batch, js, by
        names = dict.fromkeys((key, column, by or key, *(where or {})))
        self.t = sa.table(table, *(sa.column(c) for c in names))
        self.k, col, self.whose = self.t.c[key], self.t.c[column], self.t.c[by or key].label("whose")
        self.raw = sa.cast(col, sa.Text) if js else col
        self.where = [col.is_not(None), *(rule(self.t.c[c]) for c, rule in (where or {}).items())]
        self.last = None
        self.todo: dict[int, tuple[str, str]] = {}  # ключ -> (отпечаток прочитанного, новое значение)

    def scan(self, bind) -> int:
        """Прочитать строки после последней прочитанной, частями по ключу. Ничего не запирает. Сколько прочитано."""
        n = 0
        while True:
            q = sa.select(self.k, self.raw, self.whose).where(*self.where).order_by(self.k).limit(self.batch)
            rows = bind.execute(q if self.last is None else q.where(self.k > self.last)).all()
            for rid, text, whose in rows:
                self.last = rid
                if (new := self._fixed(rid, text, whose)) is not None:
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
            now = bind.execute(sa.select(self.k, self.raw, self.whose).where(self.k.in_(ids[i:i + self.batch]), *self.where)
                               .order_by(self.k).with_for_update(skip_locked=free, key_share=True)).all()  # новые доставки на событие ссылаются
            out = []
            for rid, text, whose in now:
                was, new = self.todo[rid]
                if _print(text) != was:
                    new = self._fixed(rid, text, whose)
                if new is not None:
                    out.append({"i": rid, "v": new})
            if out:
                bind.execute(q, out)
                n += len(out)
        if n:
            log.info("%s.%s: исправлено строк %s", self.table, self.column, n)
        self.todo = {}

    def _fixed(self, rid, text: str, whose) -> str | None:
        if not self.js:
            new = self.fix(text)
            return new if new != text else None
        try:
            old = json.loads(text)
            new = old
            if isinstance(old, list if self.by else dict):
                new = self.fix(json.loads(text), text, *([whose] if self.by else []))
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


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"saved_{name[:4]}", Path(__file__).with_name(f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _if(check, fix):
    return lambda v, text, *whose: fix(v, *([text, *whose] if whose else [])) if check(text) else v


def upgrade() -> None:
    bind = op.get_bind()
    _patience(bind)
    texts = {"kind": lambda c: c != "access_change"}
    keys, saved = _Keys(bind), _load("0163_mask_mysql_dsn")
    # порядок записи - как запирает панель: лента, доставка, событие (чистка очереди), сервер, хронология, запись с
    # кнопками. Истории алертов и действий только дописываются, и строк в них больше всего: они первыми, пока
    # остальное свободно
    cols = [
        _Column("alert_events", "text", mask_message, js=False, where={**texts, "section": lambda c: c != "sites"}),
        _Column("audit_log", "detail", keys.lifted, js=False, where={"action": lambda c: c == "mute_lifted"}),
        _Column("notification_streams", "members", _if(may_hide, keys.members), key="key", by="key"),
        _Column("notification_deliveries", "target", _if(lambda x: "policy_message" in x and may_hide(x), keys.target)),
        _Column("notification_events", "payload", _if(may_hide, keys.payload)),
        _Column("notification_events", "members", _if(may_hide, keys.members), by="stream_key"),
        _Column("servers", "last_report", lambda v, _: _report(v), batch=1),
        _Column("servers", "alert_state", lambda v, _: _state(v), batch=1),
        _Column("timeline_state", "state", lambda v, _: _timeline(v), key="server_id", batch=1),
        _Column("tg_alerts", "text", lambda x: mask_message(x, markup=True), js=False,
                where={**texts, "ref": lambda c: c.not_like("chk:%")}),
    ]
    for c in cols:
        c.scan(bind)
    grow = [c for c in cols if c.table not in ("notification_streams", "servers", "timeline_state")]  # сюда строки дописывают
    for c in cols:
        if c in grow:
            c.tail(bind)
        else:
            if c.column == "last_report":  # до первой записи в серверы: дальше их пишут в три прохода
                saved.lock(bind)
            if c.table == "notification_streams":
                # новое в очередь попадает только через ленту: дальше ни лент, ни событий не прибавится. Построчно
                # нельзя: планировщик закрывает ленты в любом порядке
                if bind.dialect.name == "postgresql":
                    bind.execute(sa.text("LOCK TABLE notification_streams IN EXCLUSIVE MODE"))
                # и заново: какие ленты - кронов удаленных серверов, стало известно из событий
                c.last = None
            c.scan(bind)
            if c.table == "timeline_state" and c.todo and bind.dialect.name == "postgresql":
                # хронология пишет строки в любом порядке: построчно мы могли бы ждать друг друга
                bind.execute(sa.text("LOCK TABLE timeline_state IN SHARE ROW EXCLUSIVE MODE"))
            c.write(bind)
        if c.column == "alert_state":  # отчеты и состояния уже в пределах длины: проход по ним короткий
            saved.rewrite()
            _patience(bind)  # 0161 и 0159 ставят свои 10 секунд
    # Серверы заперты, новых сообщений почти не будет: дописанное за время ожидания. Занятых строк не ждем - их
    # владелец сам может ждать сервер
    for c in grow:
        c.again()
        c.tail(bind, free=True)


def downgrade() -> None:
    pass
