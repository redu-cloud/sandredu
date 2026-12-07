"""Initial schema: templates, hosts, sandboxes.

Revision ID: 0001_initial
Revises:
Create Date: 2026-11-07
"""
from alembic import op

from sandredu.db import models

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Baseline: the tables exactly as sandredu/db/models.py defines them at 0.1.0. Later revisions use op.* calls.
    models.Base.metadata.create_all(op.get_bind())
