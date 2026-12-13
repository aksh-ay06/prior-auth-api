"""Caller identity.

The identity service issues each caller a token carrying their user ID (`sub`) and `role`.
Here that service is faked with HS256 JWTs (see app/api/dev.py). Everything downstream
depends only on `Principal`, so swapping in real token verification touches this file alone.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import DbSession
from app.errors import Forbidden, Unauthenticated
from app.models import Role, User


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    role: Role
    member_id: uuid.UUID | None = None
    practice_id: uuid.UUID | None = None
    clinician_id: uuid.UUID | None = None

    def require_practice_id(self) -> uuid.UUID:
        if self.practice_id is None:
            raise Forbidden("This user is not linked to a provider practice.")
        return self.practice_id


_bearer = HTTPBearer(auto_error=False, description="Token from the identity service.")


def issue_token(user_id: uuid.UUID, role: Role, ttl: timedelta = timedelta(hours=12)) -> str:
    """Only used by the fake identity service (dev tokens, tests)."""
    settings = get_settings()
    now = datetime.now(UTC)
    claims = {"sub": str(user_id), "role": role.value, "iat": now, "exp": now + ttl}
    return jwt.encode(claims, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> tuple[uuid.UUID, Role]:
    settings = get_settings()
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
            options={"require": ["sub", "role", "exp"]},
        )
        return uuid.UUID(claims["sub"]), Role(claims["role"])
    except (jwt.PyJWTError, ValueError, KeyError) as exc:
        raise Unauthenticated("The bearer token is missing, expired or invalid.") from exc


def load_principal(session: Session, token: str) -> Principal:
    user_id, role = decode_token(token)
    user = session.get(User, user_id)
    # The token's role must match our record; a stale or forged role claim is not trusted.
    if user is None or user.role != role:
        raise Unauthenticated("The bearer token does not match a known user.")
    return Principal(
        user_id=user.id,
        role=role,
        member_id=user.member_id,
        practice_id=user.practice_id,
        clinician_id=user.clinician_id,
    )


def get_principal(
    session: DbSession,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> Principal:
    if credentials is None:
        raise Unauthenticated("Send an `Authorization: Bearer <token>` header.")
    # Runs before the endpoint, in its own read-only transaction; the endpoint then opens its own.
    with session.begin():
        return load_principal(session, credentials.credentials)


def try_principal_from_request(http_request: Request, session: Session) -> Principal | None:
    """Best-effort identification for code that runs outside dependency injection."""
    scheme, _, token = http_request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        return load_principal(session, token)
    except Unauthenticated:
        return None


def require_role(role: Role):
    """Dependency factory: each audience's router declares the one role it serves."""

    def dependency(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.role != role:
            raise Forbidden(f"This endpoint is only available to the `{role.value}` role.")
        return principal

    return dependency
