"""snapshots: user snapshots of sandboxes (decision D14, 2026-11-18): memory and disks kept on the host they were
taken on, from which new sandboxes start (POST /v1/sandboxes with `snapshot`), and forks.

Revision ID: 0010_snapshots
Revises: 0009_sandbox_resizing_at
Create Date: 2026-11-18
"""
import sqlalchemy as sa
from alembic import op

revision = "0010_snapshots"
down_revision = "0009_sandbox_resizing_at"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the table already exists.
    if sa.inspect(op.get_bind()).has_table("snapshots"):
        return
    op.create_table(
        "snapshots",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("name", sa.String(255), nullable=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=True),
        sa.Column("sandbox_id", sa.String(36), nullable=False),
        sa.Column("template_id", sa.String(36), nullable=False),
        sa.Column("engine", sa.String(32), nullable=False),
        sa.Column("host", sa.String(255), nullable=False),
        sa.Column("host_fingerprint", sa.String(255), nullable=True),
        sa.Column("vcpus", sa.Integer(), nullable=False),
        sa.Column("memory_mb", sa.Integer(), nullable=False),
        sa.Column("disk_gb", sa.Integer(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("fault", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_snapshots_project_id", "snapshots", ["project_id"])
    op.create_index("ix_snapshots_sandbox_id", "snapshots", ["sandbox_id"])
    op.create_index("ix_snapshots_host", "snapshots", ["host"])
    op.create_index("ix_snapshots_status", "snapshots", ["status"])


def downgrade() -> None:
    op.drop_table("snapshots")
