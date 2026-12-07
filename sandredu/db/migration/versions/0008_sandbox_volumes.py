"""sandboxes.volumes: the Cinder volumes a sandbox has attached (docs/volumes.md), at create and since (attach and
detach on a running sandbox). The first part kept the create's volumes in the `decision` JSON, which the post-claim
work and others write back whole after reading it, so an attach recorded there meanwhile could be lost. Rows whose
`decision` holds `volumes_attached` get them here.

Revision ID: 0008_sandbox_volumes
Revises: 0007_sandbox_claimed_idx
Create Date: 2026-11-13
"""
import json

import sqlalchemy as sa
from alembic import op

revision = "0008_sandbox_volumes"
down_revision = "0007_sandbox_claimed_idx"
branch_labels = None
depends_on = None

KEYS = ("volume_id", "mount_path", "guest_device", "formatted")


def upgrade() -> None:
    bind = op.get_bind()
    # 0001 creates tables from the current models, so on a fresh database the column already exists.
    if "volumes" not in {c["name"] for c in sa.inspect(bind).get_columns("sandboxes")}:
        op.add_column("sandboxes", sa.Column("volumes", sa.JSON(), nullable=True))
    t = sa.table("sandboxes", sa.column("id", sa.String), sa.column("status", sa.String),
                 sa.column("decision", sa.Text), sa.column("volumes", sa.Text))
    rows = bind.execute(sa.select(t.c.id, t.c.decision).where(t.c.status != "deleted",
                                                              t.c.volumes.is_(None))).fetchall()
    for sid, decision in rows:
        try:
            d = json.loads(decision) if isinstance(decision, str) else (decision or {})
        except (ValueError, TypeError):
            continue
        vols = d.get("volumes_attached") if isinstance(d, dict) else None
        if vols:
            bind.execute(t.update().where(t.c.id == sid).values(
                volumes=json.dumps([{**{k: v.get(k) for k in KEYS}, "status": "attached"} for v in vols])))


def downgrade() -> None:
    with op.batch_alter_table("sandboxes") as b:
        b.drop_column("volumes")
