"""hosts.data_url: the agent's direct data path URL (P14).

Revision ID: 0002_host_data_url
Revises: 0001_initial
Create Date: 2026-11-07
"""
import sqlalchemy as sa
from alembic import op

revision = "0002_host_data_url"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the column already exists.
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("hosts")}
    if "data_url" not in cols:
        op.add_column("hosts", sa.Column("data_url", sa.String(255), nullable=True))
