"""snapshot_copies: the copies of user snapshots on other hosts than the one each was taken on
(docs/snapshots-any-host.md). snapshots.host stays the host a snapshot was taken on. And sandboxes_warm_host_idx: a warm
claim takes a VM of the host it chose by its CPU and locks no other host's (docs/placement.md, "Where a sandbox gets its
CPU"); sandboxes_warm_net_idx stays for the others and for the code from before.

Revision ID: 0018_snapshot_copies
Revises: 0017_sandbox_warm_networks
Create Date: 2026-12-28
"""
import sqlalchemy as sa
from alembic import op

revision = "0018_snapshot_copies"
down_revision = "0017_sandbox_warm_networks"
branch_labels = None
depends_on = None


INDEX = "sandboxes_warm_host_idx"


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database both already exist.
    insp = sa.inspect(op.get_bind())
    if INDEX not in {i["name"] for i in insp.get_indexes("sandboxes")}:
        op.create_index(INDEX, "sandboxes", ["status", "template_id", "vcpus", "memory_mb", "warm_project_id", "host"])
    if insp.has_table("snapshot_copies"):
        return
    op.create_table(
        "snapshot_copies",
        sa.Column("snapshot_id", sa.String(36), primary_key=True),
        sa.Column("host", sa.String(255), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("fault", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_snapshot_copies_host", "snapshot_copies", ["host"])


def downgrade() -> None:
    op.drop_table("snapshot_copies")
    if INDEX in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("sandboxes")}:
        op.drop_index(INDEX, table_name="sandboxes")
