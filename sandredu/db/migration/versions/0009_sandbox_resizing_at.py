"""sandboxes.resizing_at: when an API worker took a resize of the sandbox (elastic sandboxes, docs/elastic.md); NULL
while none runs. One resize at a time per sandbox across API workers (UPDATE ... WHERE resizing_at IS NULL), and one
an API worker left behind (it stopped during the call) is taken over once it is old.

Revision ID: 0009_sandbox_resizing_at
Revises: 0008_sandbox_volumes
Create Date: 2026-11-14
"""
import sqlalchemy as sa
from alembic import op

revision = "0009_sandbox_resizing_at"
down_revision = "0008_sandbox_volumes"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the column already exists.
    if "resizing_at" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sandboxes")}:
        op.add_column("sandboxes", sa.Column("resizing_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("sandboxes") as b:
        b.drop_column("resizing_at")
