from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://prior_auth:prior_auth@localhost:55432/prior_auth"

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


@lru_cache
def get_settings() -> Settings:
    return Settings()
