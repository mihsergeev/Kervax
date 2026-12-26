"""Сохраненные тексты - через маску, которая знает адрес базы у программ на Go (root:пароль@tcp(db:3306)/x)
и secretKey: одним словом.

Прием прячет их только в новых отчетах. Старое лежало бы дальше: в последнем отчете сервера, который
больше не шлет, в причинах перезапусков (alert_state["restarts"]) и в ключах заглушек кронов, где
команда записана как есть. Все эти места уже проходят 0161 и 0159, обе рассчитаны на повтор: здесь они
идут еще раз, с нынешней маской. Сперва 0161: она берет строку и с негодным числом. Повтор ничего не
меняет; downgrade ничего не делает (вернуть секреты нельзя и не нужно).

Проходят их из 0164, в самом конце: здесь строки серверов остались бы заперты на все время, пока 0164 читает
историю алертов (обновление - одна транзакция), а планировщик в режиме scale в это время работает."""

import importlib.util
from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "0163"
down_revision = "0162"
branch_labels = None
depends_on = None


def _again(name: str) -> None:
    spec = importlib.util.spec_from_file_location(f"again_{name[:4]}", Path(__file__).with_name(f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.upgrade()


def lock(bind) -> None:
    """Серверы и записи с кнопками - под замком, по возрастанию номера, как везде в панели: 0161 и 0159 читают строку и
    потом пишут ее целиком, и записанное между этим пропало бы."""
    for table, rule in (("servers", None), ("tg_alerts", "undo")):
        t = sa.table(table, sa.column("id"), sa.column("undo"))
        q = sa.select(t.c.id).order_by(t.c.id).with_for_update()
        bind.execute(q if rule is None else q.where(t.c.undo.is_not(None))).all()


def rewrite() -> None:
    lock(op.get_bind())
    _again("0161_pod_last_mask")
    _again("0159_report_texts_cron_keys")


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
