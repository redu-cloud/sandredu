"""template_builds: templates built from container images (docs/oci-templates.md, item 2 of 22 Nov 2026): the request,
its status and log, and what it made. A new table: nothing existing changes.

Revision ID: 0016_template_builds
Revises: 0015_sandbox_usage_list_idx
Create Date: 2026-11-22
"""
import sqlalchemy as sa
from alembic import op

revision = "0016_template_builds"
down_revision = "0015_sandbox_usage_list_idx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the table already exists.
    if sa.inspect(op.get_bind()).has_table("template_builds"):
        return
    op.create_table(
        "template_builds",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("image", sa.String(512), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("digest", sa.String(80), nullable=True),
        sa.Column("params", sa.JSON(), nullable=True),
        sa.Column("conductor", sa.String(255), nullable=True),
        sa.Column("template_id", sa.String(36), nullable=True),
        sa.Column("rootfs_image_id", sa.String(36), nullable=True),
        sa.Column("error", sa.String(255), nullable=True),
        sa.Column("log", sa.Text(), nullable=True),
        sa.Column("sizes", sa.JSON(), nullable=True),
        sa.Column("cancel", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_template_builds_project_id", "template_builds", ["project_id"])


def downgrade() -> None:
    op.drop_table("template_builds")
