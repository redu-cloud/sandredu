"""Alembic environment for sandredu. Driven by sandredu-manage db sync (no alembic.ini needed)."""

from alembic import context

from sandredu.db import models

config = context.config
target_metadata = models.Base.metadata


def run_migrations_online() -> None:
    connectable = config.attributes["connection"]
    context.configure(connection=connectable, target_metadata=target_metadata, render_as_batch=True)
    with context.begin_transaction():
        context.run_migrations()


run_migrations_online()
