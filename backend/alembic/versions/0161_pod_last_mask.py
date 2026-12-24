"""Прошлый запуск пода (kube.pods[].last) в сохраненных отчетах - через маску секретов.

Агент до 2.83 слал сообщение завершения, строку лога и ответ пробы как есть: пароль в адресе базы из
строки "cannot connect to postgres://..." попадал в servers.last_report, а оттуда в
alert_state["restarts"] (поле last у пода и причина у каждого события). На приеме их теперь маскирует
secret_masks.clean_helper_report; здесь то же проходит уже сохраненное - у сервера, который перестал
слать отчеты, оно лежало бы вечно. Строки - пачками по BATCH, как в 0159. Повтор ничего не меняет;
downgrade ничего не делает (вернуть секреты нельзя и не нужно).

Колонка json хранит текст как пришел, а он бывает негодным: число вне float (1e400 читается как
Infinity, и PostgreSQL не берет его обратно), число в тысячи цифр, которое Python не разбирает.
Поэтому строка читается текстом и разбирается здесь: такое число в отчете, который и так
переписывается, становится null, а строка, которую не разобрать, остается как есть - обновление
панели из-за одного отчета не встает."""

import copy
import json
import logging

import sqlalchemy as sa
from alembic import op

from app.report_data import finite
from app.secret_masks import clean_helper_report, clean_pod_last

log = logging.getLogger("alembic.0161")

revision = "0161"
down_revision = "0160"
branch_labels = None
depends_on = None

BATCH = 100


def _int(digits: str) -> int | float:
    """Целое в тысячи цифр Python не разбирает (предел 4300): как любое число вне float, бесконечность."""
    return int(digits) if len(digits) < 400 else float("inf")


def _cleaned(rep, state) -> dict:
    vals = {}
    if isinstance(rep, dict):
        new = copy.deepcopy(rep)
        clean_helper_report(new)
        if new != rep:
            vals["last_report"] = finite(new)
    if isinstance(state, dict) and isinstance(state.get("restarts"), dict):
        rs = _restarts(state["restarts"])
        if rs != state["restarts"]:
            vals["alert_state"] = finite({**state, "restarts": rs})
    return vals


def _restarts(rs: dict) -> dict:
    out = {}
    for k, cs in rs.items():
        if isinstance(cs, dict):
            cs = dict(cs)
            if "last" in cs:
                cs["last"] = clean_pod_last(cs["last"])
            if isinstance(cs.get("ev"), list):
                cs["ev"] = [[*e[:2], clean_pod_last(e[2])] if isinstance(e, list) and len(e) == 3 else e for e in cs["ev"]]
        out[k] = cs
    return out


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # сборщик держит строки серверов в своих транзакциях: ждать его дольше - не выкатка, а зависание
        bind.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    srv = sa.table("servers", sa.column("id", sa.Integer), sa.column("last_report", sa.JSON), sa.column("alert_state", sa.JSON))
    ids = [r[0] for r in bind.execute(sa.select(srv.c.id).order_by(srv.c.id)).all()]
    for i in range(0, len(ids), BATCH):
        rows = bind.execute(sa.select(srv.c.id, sa.cast(srv.c.last_report, sa.Text), sa.cast(srv.c.alert_state, sa.Text))
                            .where(srv.c.id.in_(ids[i:i + BATCH])).order_by(srv.c.id)).all()
        for sid, rep, state in rows:
            try:
                vals = _cleaned(*(json.loads(v, parse_int=_int) if v else None for v in (rep, state)))
            except Exception as exc:  # noqa: BLE001 - кривой отчет одной ноды не должен останавливать обновление
                log.warning("сервер %s: сохраненный отчет не разобрать (%s), остался как был", sid, type(exc).__name__)
                continue
            if vals:
                bind.execute(sa.update(srv).where(srv.c.id == sid).values(**vals))


def downgrade() -> None:
    pass
