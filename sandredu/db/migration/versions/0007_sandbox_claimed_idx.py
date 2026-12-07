"""sandboxes (claimed_at): warm planning counts each template's creates of the last [seam] warm_window_s (proposal
P21 and the remote seam), and rows of deleted sandboxes stay for [conductor] purge_deleted_after_days (30), so
without the index each count would read the whole table.

Revision ID: 0007_sandbox_claimed_idx
Revises: 0006_sandbox_post_claim_at
Create Date: 2026-11-08
"""
import sqlalchemy as sa
from alembic import op

revision = "0007_sandbox_claimed_idx"
down_revision = "0006_sandbox_post_claim_at"
branch_labels = None
depends_on = None

NAME = "sandboxes_claimed_idx"


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the index already exists.
    if NAME not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("sandboxes")}:
        op.create_index(NAME, "sandboxes", ["claimed_at"])


def downgrade() -> None:
    op.drop_index(NAME, table_name="sandboxes")
