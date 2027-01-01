"""Cleans text before it is saved to the records tables."""

import re
from functools import lru_cache
from typing import Any

from sqlalchemy import make_url

from app.core.config import get_settings

SECRET_SHAPES = re.compile(
    r"sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16}"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/-]{20,}=*"
)


@lru_cache
def _known_secrets() -> tuple[str, ...]:
    settings = get_settings()
    values = (settings.jwt_secret, make_url(settings.database_url).password)
    return tuple(v for v in values if v and len(v) >= 8)


def clean(value: Any, *, redact: bool = True) -> Any:
    """Remove NUL characters, which PostgreSQL refuses, and optionally anything secret-looking."""
    if isinstance(value, str):
        value = value.replace("\x00", "")
        if redact:
            for secret in _known_secrets():
                value = value.replace(secret, "[REDACTED]")
            value = SECRET_SHAPES.sub("[REDACTED]", value)
        return value
    if isinstance(value, dict):
        return {clean(k, redact=redact): clean(v, redact=redact) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v, redact=redact) for v in value]
    return value
