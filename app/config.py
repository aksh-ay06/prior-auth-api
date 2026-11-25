from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration, read from environment variables."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://prior_auth:prior_auth@localhost:55432/prior_auth"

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
