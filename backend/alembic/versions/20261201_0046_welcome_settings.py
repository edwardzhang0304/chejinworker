"""Versioned welcome settings in each customer's backend."""
from alembic import op
import sqlalchemy as sa

revision = "20261201_0046"
down_revision = "20261118_0045"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "welcome_revisions",
        sa.Column("tenant_id", sa.String(128), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("mode", sa.String(8), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("welcome_revisions")
