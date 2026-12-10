"""Store each salesperson's new-lead assignment mode."""

from alembic import op
import sqlalchemy as sa

revision = "20261201_0047"
down_revision = "20261201_0046"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "sales",
        sa.Column("work_mode", sa.String(16), nullable=False, server_default="daily"),
    )


def downgrade():
    op.drop_column("sales", "work_mode")
