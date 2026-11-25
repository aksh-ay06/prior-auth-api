from collections.abc import Iterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

engine = create_engine(get_settings().database_url, pool_pre_ping=True)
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
