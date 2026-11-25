from alembic import context
from sqlalchemy import create_engine, text

from app.config import get_settings

config = context.config

# Any constant shared by everything that may run migrations. Holding this lock makes
# concurrent `alembic upgrade` runs (e.g. several replicas starting at once) take turns
# instead of racing to apply the same DDL.
MIGRATION_LOCK_ID = 7_242_001


def run_migrations_online() -> None:
    # An explicit URL in the Alembic config (used by the test suite) wins over settings.
    url = config.get_main_option("sqlalchemy.url") or get_settings().sqlalchemy_url
    engine = create_engine(url)
    with engine.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(:id)"), {"id": MIGRATION_LOCK_ID})
        try:
            context.configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
        finally:
            connection.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": MIGRATION_LOCK_ID})
            connection.commit()
    engine.dispose()


run_migrations_online()
