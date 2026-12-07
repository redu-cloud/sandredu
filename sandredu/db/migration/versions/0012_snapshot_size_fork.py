"""snapshots.size_bytes as a 64-bit integer, and snapshots.fork and snapshots.updated_at (review of d3b45e6).

size_bytes was a 32-bit INTEGER: the memory file alone of a 2 GiB sandbox is past it, so the last update of every such
snapshot was refused (strict SQL mode) after its files were written, and the row stayed `creating` with its files on
the host. `fork` marks a fork's snapshot (taken and used at once, then deleted), which the project's limit does not
count; `updated_at` is when a row last changed, by which the conductor tells a snapshot left in creating or deleting by
a stopped API worker from one still under way.

Revision ID: 0012_snapshot_size_fork
Revises: 0011_sandbox_floating_ip
Create Date: 2026-11-18
"""
import sqlalchemy as sa
from alembic import op

revision = "0012_snapshot_size_fork"
down_revision = "0011_sandbox_floating_ip"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database all of this is there already.
    cols = {c["name"]: c for c in sa.inspect(op.get_bind()).get_columns("snapshots")}
    size_is_big = isinstance(cols["size_bytes"]["type"], sa.BigInteger)
    with op.batch_alter_table("snapshots") as b:
        if not size_is_big:
            b.alter_column("size_bytes", type_=sa.BigInteger(), existing_type=sa.Integer(), existing_nullable=True)
        if "fork" not in cols:
            b.add_column(sa.Column("fork", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "updated_at" not in cols:
            b.add_column(sa.Column("updated_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("snapshots") as b:
        b.drop_column("updated_at")
        b.drop_column("fork")
        b.alter_column("size_bytes", type_=sa.Integer(), existing_type=sa.BigInteger(), existing_nullable=True)
