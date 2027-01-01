"""User accounts. There is no sign-up page: you create the account from the terminal."""

from typing import Any

from sqlalchemy.exc import IntegrityError

from app.core.errors import AppError
from app.core.security import hash_password, password_matches
from app.database.repositories import one
from app.database.session import new_session

MIN_PASSWORD = 10


def create_user(email: str, password: str, role: str = "user") -> dict[str, Any]:
    email = email.strip()
    if "@" not in email or len(email) > 254:
        raise AppError("BAD_REQUEST", "That does not look like an email address.")
    if len(password) < MIN_PASSWORD:
        raise AppError("BAD_REQUEST", f"Use at least {MIN_PASSWORD} characters.")
    try:
        with new_session() as s, s.begin():
            return dict(
                one(
                    s,
                    "INSERT INTO users (email, password_hash, role) VALUES (:email, :hash, :role) "
                    "RETURNING id, email, role",
                    email=email,
                    hash=hash_password(password),
                    role=role,
                )
            )
    except IntegrityError as error:
        raise AppError("BAD_REQUEST", "That email already has an account.") from error


def log_in(email: str, password: str) -> dict[str, Any]:
    with new_session() as s:
        user = one(
            s,
            "SELECT id, password_hash FROM users WHERE lower(email) = lower(:email) AND is_active",
            email=email.strip().replace("\x00", ""),
        )
    if not password_matches(password, user["password_hash"] if user else None):
        raise AppError("UNAUTHENTICATED", "Wrong email or password.")
    return dict(user)
