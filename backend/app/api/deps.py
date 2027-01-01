"""Shared by the endpoints: who is calling."""

from typing import Annotated, Any

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import read_token
from app.database.repositories import one
from app.database.session import new_session

bearer = HTTPBearer(auto_error=False, description="The access_token from POST /auth/token")


def current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> dict[str, Any]:
    if credentials is None:
        raise AppError("UNAUTHENTICATED", "Log in first.")
    user_id = read_token(credentials.credentials, get_settings().jwt_secret)
    with new_session() as s:
        user = one(s, "SELECT id, email, role FROM users WHERE id = :id AND is_active", id=user_id)
    if user is None:
        raise AppError("UNAUTHENTICATED", "Log in again.")
    return dict(user)


CurrentUser = Annotated[dict[str, Any], Depends(current_user)]
