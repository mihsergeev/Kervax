"""Mark servers enrolled by the ansible token."""
from alembic import op
import sqlalchemy as sa

revision = "0154"
down_revision = "0153"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Servers that already exist were enrolled by whoever: the ansible token does not resume them.
    op.add_column("servers", sa.Column("ansible_enrolled", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column("servers", "ansible_enrolled")
