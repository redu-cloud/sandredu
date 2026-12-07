"""sandboxes.warm_project_id and warm_groups, and the warm claim's index over them: warm VMs already plugged into a
project's own network ([seam] warm_on_networks, docs/warm-networks.md section 11). Such a row keeps that network in
network_id, the project it was built for in warm_project_id (its owner stays null until a create of that project claims
it) and its port's security groups as db.groups_key gives them in warm_groups. Every other row has both null.

The index sandboxes_warm_idx (status, template_id, vcpus, memory_mb) becomes sandboxes_warm_net_idx with
warm_project_id, network_id and warm_groups after them: a claim on the sandbox network asks warm_project_id IS NULL,
one onto a project's network all seven, and both stay one index range read that stops at the first row it can lock
(the burst test of 7 Nov 2026, RUNLOG). The new index is made before the old one goes, so a claim never runs without
one.

Revision ID: 0017_sandbox_warm_networks
Revises: 0016_template_builds
Create Date: 2026-12-02
"""
import sqlalchemy as sa
from alembic import op

revision = "0017_sandbox_warm_networks"
down_revision = "0016_template_builds"
branch_labels = None
depends_on = None

OLD = "sandboxes_warm_idx"
NEW = "sandboxes_warm_net_idx"
NEW_COLUMNS = ["status", "template_id", "vcpus", "memory_mb", "warm_project_id", "network_id", "warm_groups"]


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the columns and the index already exist.
    insp = sa.inspect(op.get_bind())
    have = {c["name"] for c in insp.get_columns("sandboxes")}
    if "warm_project_id" not in have:
        op.add_column("sandboxes", sa.Column("warm_project_id", sa.String(64), nullable=True))
    if "warm_groups" not in have:
        op.add_column("sandboxes", sa.Column("warm_groups", sa.String(64), nullable=True))
    indexes = {i["name"] for i in insp.get_indexes("sandboxes")}
    if NEW not in indexes:
        op.create_index(NEW, "sandboxes", NEW_COLUMNS)
    if OLD in indexes:
        op.drop_index(OLD, table_name="sandboxes")


def downgrade() -> None:
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("sandboxes")}
    if OLD not in indexes:
        op.create_index(OLD, "sandboxes", ["status", "template_id", "vcpus", "memory_mb"])
    if NEW in indexes:
        op.drop_index(NEW, table_name="sandboxes")
    with op.batch_alter_table("sandboxes") as b:
        b.drop_column("warm_groups")
        b.drop_column("warm_project_id")
