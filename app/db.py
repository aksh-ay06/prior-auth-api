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
    )


engine = build_engine(get_settings().sqlalchemy_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_session() -> Iterator[Session]:
    """Unit of work per HTTP request.

    Services only stage changes; the transaction is committed here once the endpoint returns
    successfully, and rolled back if it raised. A change and its audit event therefore always
    commit together, and services compose without each one committing on its own.
    """
    session = SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# scope="function" runs the commit right after the endpoint returns, before the response is
# sent, so a failed commit becomes an error response rather than a silently lost write.
# Every dependency must use this same alias so they share one session per request.
DbSession = Annotated[Session, Depends(get_session, scope="function")]
