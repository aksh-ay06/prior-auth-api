"""Development-only stand-in for the identity service. Mounted only when
ENABLE_DEV_TOKENS=true; never enable it in a real environment."""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import issue_token
from app.db import get_session
from app.models import User

router = APIRouter(prefix="/dev", tags=["Development only"])


@router.get("/tokens", summary="Bearer tokens for every seeded user (dev only)")
def tokens(session: Session = Depends(get_session)) -> list[dict]:
    users = session.scalars(select(User).order_by(User.role, User.display_name))
    return [
        {
            "user_id": str(u.id),
            "role": u.role,
            "display_name": u.display_name,
            "token": issue_token(u.id, u.role),
        }
        for u in users
    ]
