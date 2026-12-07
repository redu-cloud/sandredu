"""hosts.warm_backoff: warm targets whose builds are paused after failures, as the planning conductor sees them
(issue #7: the state lived only in that conductor's memory).

Revision ID: 0004_host_warm_backoff
Revises: 0003_leases
Create Date: 2026-11-07
"""
import sqlalchemy as sa
from alembic import op

revision = "0004_host_warm_backoff"
down_revision = "0003_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the column already exists.
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("hosts")}
    if "warm_backoff" not in cols:
        op.add_column("hosts", sa.Column("warm_backoff", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("hosts", "warm_backoff")
