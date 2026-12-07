"""sandbox_usage (project_id, final, at) and (project_id, final, recorded_at): GET /v1/usage?since= reads a project's
open rows and its final rows read or written since a time, each part a range of one of these (db.usage_list_query).
With only the project_id index, every read went through all the project's final rows kept for
[conductor] purge_usage_after_days (90): about 180,000 for a project that makes 2,000 sandboxes a day, read once a
minute by redu (review of 971255b).

Both are plain secondary indexes on InnoDB: MariaDB builds them in place without locking the table (ALGORITHM=INPLACE,
LOCK=NONE are its defaults for ADD INDEX), and the table is new in 0014.

Revision ID: 0015_sandbox_usage_list_idx
Revises: 0014_sandbox_usage
Create Date: 2026-11-19
"""
import sqlalchemy as sa
from alembic import op

revision = "0015_sandbox_usage_list_idx"
down_revision = "0014_sandbox_usage"
branch_labels = None
depends_on = None

INDEXES = {"sandbox_usage_project_at_idx": ["project_id", "final", "at"],
           "sandbox_usage_project_recorded_idx": ["project_id", "final", "recorded_at"]}


def upgrade() -> None:
    # 0001 creates tables from the current models, so on a fresh database the indexes already exist.
    have = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("sandbox_usage")}
    for name, columns in INDEXES.items():
        if name not in have:
            op.create_index(name, "sandbox_usage", columns)


def downgrade() -> None:
    for name in INDEXES:
        op.drop_index(name, table_name="sandbox_usage")
