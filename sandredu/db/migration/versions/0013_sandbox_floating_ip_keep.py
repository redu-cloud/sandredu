"""sandboxes.floating_ip_keep: a floating IP asked with keep_on_delete is detached when its sandbox goes and left in its
owner's project, not deleted (review of b574558: a name the owner gave the address outlived it when sandredu deleted
it, and the pool hands a deleted address to the next project; Nova leaves a server's floating IP allocated the same
way).

Revision ID: 0013_sandbox_floating_ip_keep
Revises: 0012_snapshot_size_fork
Create Date: 2026-11-18
"""
import sqlalchemy as sa
from alembic import op

revision = "0013_sandbox_floating_ip_keep"
down_revision = "0012_snapshot_size_fork"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the column already exists.
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sandboxes")}
    if "floating_ip_keep" not in have:
        op.add_column("sandboxes", sa.Column("floating_ip_keep", sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    with op.batch_alter_table("sandboxes") as b:
        b.drop_column("floating_ip_keep")
