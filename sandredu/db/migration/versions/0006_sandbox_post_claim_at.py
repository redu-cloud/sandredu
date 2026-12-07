"""sandboxes.post_claim_at: when a conductor took a warm claim's post-claim work (move the Placement allocation to
the owner, send create.end, tell the seam). Taken with UPDATE ... WHERE post_claim_at IS NULL, so the API's cast and
the reconciler's late run never both send create.end; the earlier mark in the `decision` JSON was read, then written
after the work, and two runs could both pass the read. Rows whose `decision` holds that mark get it here.

Revision ID: 0006_sandbox_post_claim_at
Revises: 0005_sandbox_deleted_idx
Create Date: 2026-11-07
"""
import datetime
import json

import sqlalchemy as sa
from alembic import op

revision = "0006_sandbox_post_claim_at"
down_revision = "0005_sandbox_deleted_idx"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    # 0001 creates tables from the current models, so on a fresh database the column already exists.
    if "post_claim_at" not in {c["name"] for c in sa.inspect(bind).get_columns("sandboxes")}:
        op.add_column("sandboxes", sa.Column("post_claim_at", sa.DateTime(), nullable=True))
    t = sa.table("sandboxes", sa.column("id", sa.String), sa.column("status", sa.String),
                 sa.column("decision", sa.Text), sa.column("post_claim_at", sa.DateTime))
    rows = bind.execute(sa.select(t.c.id, t.c.decision).where(t.c.status != "deleted",
                                                              t.c.post_claim_at.is_(None))).fetchall()
    for sid, decision in rows:
        try:
            d = json.loads(decision) if isinstance(decision, str) else (decision or {})
            at = datetime.datetime.fromisoformat(d["post_claim_at"]) if isinstance(d, dict) and \
                d.get("post_claim_at") else None
        except (ValueError, TypeError):
            at = None
        if at is not None:
            bind.execute(t.update().where(t.c.id == sid).values(post_claim_at=at))


def downgrade() -> None:
    with op.batch_alter_table("sandboxes") as b:
        b.drop_column("post_claim_at")
