"""leases: one conductor runs each periodic task (warm planning, reconcile) when several run.

Revision ID: 0003_leases
Revises: 0002_host_data_url
Create Date: 2026-11-07
"""
import sqlalchemy as sa
from alembic import op

revision = "0003_leases"
down_revision = "0002_host_data_url"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the table already exists.
    if "leases" not in sa.inspect(op.get_bind()).get_table_names():
        op.create_table(
            "leases",
            sa.Column("name", sa.String(64), primary_key=True),
            sa.Column("holder", sa.String(255), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
        )


def downgrade() -> None:
    op.drop_table("leases")
