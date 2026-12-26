"""Сохраненные тексты - через маску, которая знает адрес базы у программ на Go (root:пароль@tcp(db:3306)/x)
и secretKey: одним словом.

Прием прячет их только в новых отчетах. Старое лежало бы дальше: в последнем отчете сервера, который
больше не шлет, в причинах перезапусков (alert_state["restarts"]) и в ключах заглушек кронов, где
команда записана как есть. Все эти места уже проходят 0161 и 0159, обе рассчитаны на повтор: здесь они
идут еще раз, с нынешней маской. Сперва 0161: она берет строку и с негодным числом. Повтор ничего не
меняет; downgrade ничего не делает (вернуть секреты нельзя и не нужно)."""

import importlib.util
from pathlib import Path

revision = "0163"
down_revision = "0162"
branch_labels = None
depends_on = None


def _again(name: str) -> None:
    spec = importlib.util.spec_from_file_location(f"again_{name[:4]}", Path(__file__).with_name(f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.upgrade()


def upgrade() -> None:
    _again("0161_pod_last_mask")
    _again("0159_report_texts_cron_keys")


def downgrade() -> None:
    pass
