"""Persist operator reply drafts and retryable assignment confirmations."""

from alembic import op
import sqlalchemy as sa

revision = "20261201_0048"
down_revision = "20261201_0047"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "reply_banks",
        sa.Column("tenant_id", sa.String(128), primary_key=True),
        sa.Column("published", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("document", sa.JSON(), nullable=False),
    )
    op.create_table(
        "lead_reassignment_batches",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("operator_id", sa.String(36), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("request", sa.JSON(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("lead_reassignment_batches")
    op.drop_table("reply_banks")
