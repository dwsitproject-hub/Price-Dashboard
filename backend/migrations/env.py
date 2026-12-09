"""Alembic environment. Migrations are SQL-first (see versions/); no autogenerate."""
from alembic import context
from sqlalchemy import create_engine, pool, text

from app.core.config import get_settings

settings = get_settings()
url = settings.migration_database_url or settings.database_url


def run_migrations_offline() -> None:
    context.configure(url=url, literal_binds=True, version_table_schema="public")
    with context.begin_transaction():
        context.run_migrations()


MIGRATION_LOCK_KEY = 42_003  # pipeline 42001, intel jobs 42002, worker leader 42000


def run_migrations_online() -> None:
    engine = create_engine(url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        # Two backends released at the same moment (two zones) wait for each other here; the second one then
        # finds the schema at head and does nothing.
        connection.execute(text("SELECT pg_advisory_lock(:k)"), {"k": MIGRATION_LOCK_KEY})
        connection.commit()
        try:
            context.configure(connection=connection, version_table_schema="public")
            with context.begin_transaction():
                context.run_migrations()
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": MIGRATION_LOCK_KEY})
            connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
