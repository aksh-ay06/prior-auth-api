"""Integration tests run against a real PostgreSQL database (constraints and triggers are
part of what's under test). Set TEST_DATABASE_URL; the database is created if missing."""

import os
from datetime import UTC, datetime

import pytest

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+psycopg://prior_auth:prior_auth@localhost:55432/prior_auth_test",
)
os.environ["DATABASE_URL"] = TEST_DATABASE_URL  # must happen before the app is imported
os.environ["DB_LOCK_TIMEOUT_MS"] = "500"  # keeps lock-contention tests fast

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, make_url, text  # noqa: E402

from app.auth import issue_token  # noqa: E402
from app.clock import FixedClock, get_clock  # noqa: E402
from app.db import SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Role  # noqa: E402
from app.seed import seed  # noqa: E402

# 08:00 UTC on 2026-06-15 is 04:00 on the 15th in Maine but 22:00 on the 14th in Hawaii.
NOW = datetime(2026, 6, 15, 8, 0, tzinfo=UTC)


def _ensure_database() -> None:
    url = make_url(TEST_DATABASE_URL)
    admin_engine = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin_engine.connect() as conn:
        exists = conn.scalar(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": url.database})
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin_engine.dispose()


@pytest.fixture(scope="session", autouse=True)
def database():
    _ensure_database()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", TEST_DATABASE_URL)
    command.downgrade(cfg, "base")
    command.upgrade(cfg, "head")
    yield
    engine.dispose()


@pytest.fixture(autouse=True)
def clean_data(database):
    with engine.begin() as conn:
        tables = conn.scalars(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
            )
        ).all()
        conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
    with SessionLocal() as session:
        seed(session)


@pytest.fixture
def clock():
    return FixedClock(NOW)


@pytest.fixture
def client(clock):
    app.dependency_overrides[get_clock] = lambda: clock
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


def auth(user_id, role: Role) -> dict:
    return {"Authorization": f"Bearer {issue_token(user_id, role)}"}
