"""Durable backend-local first-install RDV allocation."""
from alembic import op
import sqlalchemy as sa
revision = "20261118_0045"
down_revision = "20261029_0044"
branch_labels = None
depends_on = None

def upgrade():
    op.create_table("hook_installations",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("worker_id", sa.String(36), sa.ForeignKey("workers.id"), nullable=True),
        sa.Column("proof_hash", sa.String(64), nullable=False),
        sa.Column("application_id", sa.String(36), nullable=False),
        sa.Column("rdv", sa.String(8), nullable=False),
        sa.Column("self_wxid", sa.String(64), nullable=True),
        sa.Column("client_instance_id", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("self_wxid"), sa.UniqueConstraint("application_id"), sa.UniqueConstraint("rdv"))

    op.create_table("hook_rdv_resets",
        sa.Column("worker_id", sa.String(36), sa.ForeignKey("workers.id"), primary_key=True),
        sa.Column("token_hash", sa.String(128), nullable=False),
        sa.Column("client_instance_id", sa.String(128), nullable=False),
        sa.Column("old_self_wxid", sa.String(64), nullable=True),
        sa.Column("application_id", sa.String(36), nullable=False, unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False))

def downgrade():
    if op.get_bind().execute(sa.text("SELECT 1 FROM hook_installations LIMIT 1")).first():
        raise RuntimeError("Preserve installation allocations for code rollback; do not drop RDV records")
    if op.get_bind().execute(sa.text("SELECT 1 FROM hook_rdv_resets LIMIT 1")).first():
        raise RuntimeError("Preserve pending reset preparation records")
    op.drop_table("hook_rdv_resets")
    op.drop_table("hook_installations")
