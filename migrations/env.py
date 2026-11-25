from alembic import context
from sqlalchemy import create_engine

from app.config import get_settings

config = context.config


def run_migrations_online() -> None:
    # An explicit URL in the Alembic config (used by the test suite) wins over settings.
    url = config.get_main_option("sqlalchemy.url") or get_settings().database_url
    engine = create_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


run_migrations_online()
