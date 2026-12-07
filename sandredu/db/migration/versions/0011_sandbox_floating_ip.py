"""sandboxes.floating_ip_id and floating_ip_address: a floating IP sandredu made for a sandbox on a network of its
owner's, with the owner's token (decision D14, 2026-11-18), deleted with the sandbox; the id stays on a deleted row
until that delete succeeded, so the reconciler can try again.

Revision ID: 0011_sandbox_floating_ip
Revises: 0010_snapshots
Create Date: 2026-11-18
"""
import sqlalchemy as sa
from alembic import op

revision = "0011_sandbox_floating_ip"
down_revision = "0010_snapshots"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the columns already exist.
    have = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sandboxes")}
    if "floating_ip_id" not in have:
        op.add_column("sandboxes", sa.Column("floating_ip_id", sa.String(36), nullable=True))
    if "floating_ip_address" not in have:
        op.add_column("sandboxes", sa.Column("floating_ip_address", sa.String(64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sandboxes") as b:
        b.drop_column("floating_ip_address")
        b.drop_column("floating_ip_id")
