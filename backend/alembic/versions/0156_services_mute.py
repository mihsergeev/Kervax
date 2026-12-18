"""Заглушка "сервисные алерты молчат" на сервер (app/alert_category.py): до какого момента, кто и
когда включил. Devops-алерты сервера при ней идут как обычно."""

import sqlalchemy as sa
from alembic import op

revision = "0156"
down_revision = "0155"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("servers", sa.Column("services_mute", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("servers", "services_mute")
