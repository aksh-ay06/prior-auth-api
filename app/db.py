from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy import URL, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings


def build_engine(database_url: str | URL) -> Engine:
    """Every wait on the database has an upper bound (see Settings for the reasoning)."""
    settings = get_settings()
    server_timeouts = " ".join(
        [
            f"-c statement_timeout={settings.db_statement_timeout_ms}",
            f"-c lock_timeout={settings.db_lock_timeout_ms}",
            f"-c idle_in_transaction_session_timeout={settings.db_idle_in_transaction_timeout_ms}",
        ]
    )
    return create_engine(
        database_url,
        pool_pre_ping=True,  # drop connections the database closed (restart, failover)
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
        connect_args={"connect_timeout": settings.db_connect_timeout_s, "options": server_timeouts},
        # Bound values are request data (clinical notes, member numbers, denial reasons): keep
        # them out of exception messages, and so out of every traceback that gets logged.
        hide_parameters=True,
    )


engine = build_engine(get_settings().sqlalchemy_url)

# For scripts and tests, which manage their own transactions.
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

# For HTTP requests. autobegin=False: the session refuses to touch the database until the code
# using it opens a transaction with `with session.begin():`. So every endpoint states where
# its transaction starts and where it commits, and nothing commits that it didn't put there.
RequestSession = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False, autobegin=False)


def get_session() -> Iterator[Session]:
    """One session per HTTP request, shared by the endpoint and every service it uses.

    This never commits. Endpoints open their own transaction(s):

        with session.begin():  # commits when the block exits, rolls back if it raises
            ...

    and build their response inside the block, so the response only goes out after the commit
    succeeded. Closing the session here rolls back anything left uncommitted."""
    session = RequestSession()
    try:
        yield session
    finally:
        session.close()


# scope="function" closes the session (returning its connection to the pool) as soon as the
# endpoint returns, rather than after the response has been sent.
# Every dependency must use this same alias so they share one session per request.
DbSession = Annotated[Session, Depends(get_session, scope="function")]
