"""Прошлый запуск пода (kube.pods[].last) в сохраненных отчетах - через маску секретов.

Агент до 2.83 слал сообщение завершения, строку лога и ответ пробы как есть: пароль в адресе базы из
строки "cannot connect to postgres://..." попадал в servers.last_report, а оттуда в
alert_state["restarts"] (поле last у пода и причина у каждого события). На приеме их теперь маскирует
secret_masks.clean_helper_report; здесь то же проходит уже сохраненное - у сервера, который перестал
слать отчеты, оно лежало бы вечно. Строки - пачками по BATCH, как в 0159. Повтор ничего не меняет;
downgrade ничего не делает (вернуть секреты нельзя и не нужно)."""

import copy

import sqlalchemy as sa
from alembic import op

from app.secret_masks import clean_helper_report, clean_pod_last

revision = "0161"
down_revision = "0160"
branch_labels = None
depends_on = None

BATCH = 100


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
        rows = bind.execute(sa.select(srv.c.id, srv.c.last_report, srv.c.alert_state)
                            .where(srv.c.id.in_(ids[i:i + BATCH])).order_by(srv.c.id)).all()
        for sid, rep, state in rows:
            vals = {}
            if isinstance(rep, dict):
                new = copy.deepcopy(rep)
                clean_helper_report(new)
                if new != rep:
                    vals["last_report"] = new
            if isinstance(state, dict) and isinstance(state.get("restarts"), dict):
                rs = _restarts(state["restarts"])
                if rs != state["restarts"]:
                    vals["alert_state"] = {**state, "restarts": rs}
            if vals:
                bind.execute(sa.update(srv).where(srv.c.id == sid).values(**vals))


def downgrade() -> None:
    pass
