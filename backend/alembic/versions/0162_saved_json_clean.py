"""Уже сохраненные отчеты серверов - через ту же чистку, что новые на приеме (app/report_data.py).

NUL, половина суррогатной пары (helper обрезал строку посреди эмодзи) и число вне float в колонке json
лежат молча, пока SQL не достанет из нее поле: тогда падает запрос по всем серверам сразу. У сервера,
который больше не шлет отчеты, такое значение осталось бы навсегда. Кроме отчета - состояние алертов
(туда попадают имена и тексты с ноды) и сообщения очереди доставки, их поля тоже читает SQL.
В отчете заодно выбрасываются поля не того вида, от которых падала страница (app/report_shape.py), и
называются в той же отметке, что на приеме: карточка их покажет, а сборщик не примет за "все в норме".
Повтор ничего не меняет; downgrade ничего не делает (возвращать нечего)."""

import sqlalchemy as sa
from alembic import op

from app.report_data import INGEST_KEY, clean_saved
from app.report_shape import clean, mark
from app.unobserved import keep

revision = "0162"
down_revision = "0160"
branch_labels = None
depends_on = None

# в очереди доставки строк много: берем только те, где такое значение вообще может быть. Чисел вне
# float в сообщениях нет, а поиск по ним втрое дольше
_SUSPECT = r"\\u(0000|[dD][89a-fA-F])"


def _shape(rep: dict, nulled: list[tuple] = ()) -> None:
    if bad := [*mark(rep, nulled), *clean(rep)]:
        was = rep.get(INGEST_KEY)
        rep[INGEST_KEY] = keep([*(map(str, was) if isinstance(was, list) else []), *bad])


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # сборщик держит строки серверов в своих транзакциях: ждать его дольше - не выкатка, а зависание
        bind.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
    clean_saved(bind, "servers", "last_report", fix=_shape)
    clean_saved(bind, "servers", "alert_state")
    clean_saved(bind, "notification_events", "payload", _SUSPECT)


def downgrade() -> None:
    pass
