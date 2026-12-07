"""sandboxes (status, deleted_at): purges find old deleted rows through the index. Sandboxes are short-lived (the
2025.1 soak deleted 2000 in its first 1258 s, about 5700 an hour), so deleted rows pile up fast, and without the
index each purge batch had to read deleted rows one by one to compare their deleted_at.

Revision ID: 0005_sandbox_deleted_idx
Revises: 0004_host_warm_backoff
Create Date: 2026-11-07
"""
import sqlalchemy as sa
from alembic import op

revision = "0005_sandbox_deleted_idx"
down_revision = "0004_host_warm_backoff"
branch_labels = None
depends_on = None

NAME = "sandboxes_deleted_idx"


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the index already exists.
    if NAME not in {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("sandboxes")}:
        op.create_index(NAME, "sandboxes", ["status", "deleted_at"])


def downgrade() -> None:
    op.drop_index(NAME, table_name="sandboxes")
