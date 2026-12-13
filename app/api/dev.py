"""Development-only stand-in for the identity service. Mounted only when
ENABLE_DEV_TOKENS=true; never enable it in a real environment."""

from fastapi import APIRouter
from sqlalchemy import select

from app.auth import issue_token
from app.db import DbSession
from app.models import User

router = APIRouter(prefix="/dev", tags=["Development only"])


@router.get("/tokens", summary="Bearer tokens for every seeded user (dev only)")
def tokens(session: DbSession) -> list[dict]:
    with session.begin():
        users = session.scalars(select(User).order_by(User.role, User.display_name)).all()
    return [
        {
            "user_id": str(user.id),
            "role": user.role,
            "display_name": user.display_name,
            "token": issue_token(user.id, user.role),
        }
        for user in users
    ]
