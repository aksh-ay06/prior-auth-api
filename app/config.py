from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL, make_url


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://prior_auth:prior_auth@localhost:55432/prior_auth"

    # Alternative to DATABASE_URL for managed databases (e.g. AWS RDS), where the host comes
    # from infrastructure and the credentials from a secret store as separate values. When
    # DB_HOST is set these win over DATABASE_URL, and the password needs no URL-escaping.
    db_host: str | None = None
    db_port: int = 5432
    db_name: str = "prior_auth"
    db_username: str | None = None
    db_password: SecretStr | None = None
    # libpq sslmode, e.g. "require" or "verify-full" for RDS (which enforces TLS by default).
    db_sslmode: str | None = None

    # --- Failure budgets ------------------------------------------------------------------
    # Every wait on the database is bounded, so a slow or locked database produces a fast,
    # retryable 503 instead of requests piling up until the whole service stalls.
    db_connect_timeout_s: int = 3
    db_statement_timeout_ms: int = 5_000
    db_lock_timeout_ms: int = 2_000  # e.g. a reviewer deciding while an admin reassigns
    db_idle_in_transaction_timeout_ms: int = 15_000  # frees locks held by a stuck request
    # Pool sized below the server's worker threads (40 by default), so excess requests wait
    # pool_timeout and then fail fast rather than queueing without limit.
    db_pool_size: int = 10
    db_max_overflow: int = 10
    db_pool_timeout_s: int = 5

    # Bodies larger than this are rejected before they're read (413).
    max_request_body_bytes: int = 1_000_000

    # Stand-in for the identity service: tokens are HS256 JWTs signed with this secret.
    # In production we'd verify the identity service's tokens against its public keys instead.
    jwt_secret: str = "dev-only-secret-change-me-0123456789abcdef"
    jwt_algorithm: str = "HS256"

    # Exposes GET /dev/tokens so reviewers of this project can get tokens for the seed users.
    # Must be false anywhere real.
    enable_dev_tokens: bool = False

    @property
    def sqlalchemy_url(self) -> URL:
        """The database URL to connect with, built from DB_* parts when DB_HOST is set."""
        if self.db_host:
            url = URL.create(
                "postgresql+psycopg",
                username=self.db_username,
                password=self.db_password.get_secret_value() if self.db_password else None,
                host=self.db_host,
                port=self.db_port,
                database=self.db_name,
            )
        else:
            url = make_url(self.database_url)
        if self.db_sslmode:
            url = url.update_query_dict({"sslmode": self.db_sslmode})
        return url


@lru_cache
def get_settings() -> Settings:
    return Settings()
