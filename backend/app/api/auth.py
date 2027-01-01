"""Log in, and see who you are."""

import threading
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import CurrentUser
from app.core.config import get_settings, load_yaml
from app.core.errors import AppError
from app.core.security import create_token
from app.services.user_service import log_in
from app.tools.registry import RateLimiter

router = APIRouter(tags=["auth"])
_limiters: dict[str, RateLimiter] = {}  # per address, for this one API process
_lock = threading.Lock()


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


@router.post("/auth/token")
def create_access_token(body: Login, request: Request) -> dict[str, Any]:
    policy = load_yaml("policy.yaml")["api"]
    address = request.client.host if request.client else "unknown"
    with _lock:
        limiter = _limiters.setdefault(address, RateLimiter(policy["logins_per_minute"]))
    if not limiter.allow():
        raise AppError("RATE_LIMITED", "Too many login attempts. Wait a minute.")
    user = log_in(body.email, body.password)
    minutes = policy["token_minutes"]
    token = create_token(user["id"], get_settings().jwt_secret, minutes)
    return {"access_token": token, "token_type": "bearer", "expires_in": minutes * 60}


@router.get("/me")
def me(user: CurrentUser) -> dict[str, Any]:
    return user
