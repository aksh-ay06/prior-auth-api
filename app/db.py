from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings

engine = create_engine(get_settings().database_url, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per HTTP request.

    Services own their transactions (they call commit), so a request that raises
    midway never leaves half-written state behind: the session is rolled back on close.
    """
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()
