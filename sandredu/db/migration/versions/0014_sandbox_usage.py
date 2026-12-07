"""sandbox_usage: what each claimed sandbox used since its claim (decision D14, item 3), kept in the database so that
GET /v1/sandboxes/{id}/usage and GET /v1/usage answer it after an agent restart, the VM's end, the sandbox's delete and
the purge of its row. Written by the conductor from the agents' usage ticks and their final readings.

Revision ID: 0014_sandbox_usage
Revises: 0013_sandbox_floating_ip_keep
Create Date: 2026-11-19
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import mysql

revision = "0014_sandbox_usage"
down_revision = "0013_sandbox_floating_ip_keep"
branch_labels = None
depends_on = None

# microseconds on MariaDB too (its DATETIME keeps whole seconds unless asked), as the model has it
_TIME = sa.DateTime().with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the table already exists.
    if sa.inspect(op.get_bind()).has_table("sandbox_usage"):
        return
    op.create_table(
        "sandbox_usage",
        sa.Column("sandbox_id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=True),
        sa.Column("host", sa.String(255), nullable=True),
        sa.Column("since", _TIME, nullable=True),
        sa.Column("at", _TIME, nullable=False),
        sa.Column("final", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("vcpus", sa.Integer(), nullable=True),
        sa.Column("memory_mb", sa.Integer(), nullable=True),
        sa.Column("cpu_seconds", sa.Double(), nullable=False),
        sa.Column("paused_seconds", sa.Double(), nullable=False),
        sa.Column("suspended_seconds", sa.Double(), nullable=False),
        sa.Column("wall_seconds", sa.Double(), nullable=False),
        sa.Column("final_by", sa.String(16), nullable=True),
        sa.Column("recorded_at", _TIME, nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_sandbox_usage_project_id", "sandbox_usage", ["project_id"])
    op.create_index("sandbox_usage_final_idx", "sandbox_usage", ["final", "recorded_at"])


def downgrade() -> None:
    op.drop_table("sandbox_usage")
