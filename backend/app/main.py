"""The web API. Start it with:  python -m app.main   then open http://127.0.0.1:8000/docs"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from http import HTTPStatus
from typing import Any
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from redis import Redis
from starlette.exceptions import HTTPException

from app.api import auth, tasks
from app.core.config import get_settings
from app.core.errors import AppError
from app.database.repositories import one
from app.database.session import new_session

log = logging.getLogger(__name__)

STATUS = {
    "BAD_REQUEST": 400,
    "UNAUTHENTICATED": 401,
    "NOT_FOUND": 404,
    "RESULT_NOT_READY": 409,
    "TASK_FINISHED": 409,
    "IDEMPOTENCY_CONFLICT": 409,
    "VALIDATION_ERROR": 422,
    "RATE_LIMITED": 429,
}


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    if len(get_settings().jwt_secret) < 32:
        raise RuntimeError("Set JWT_SECRET in .env to at least 32 random characters.")
    yield


app = FastAPI(title="Agent Orchestration System API", version="1.0.0", lifespan=lifespan)
app.include_router(auth.router, prefix="/api/v1")
app.include_router(tasks.router, prefix="/api/v1")


def problem(status: int, code: str, detail: str, **extra: Any) -> JSONResponse:
    body = {
        "type": "about:blank",
        "title": HTTPStatus(status).phrase,
        "status": status,
        "code": code,
        "detail": detail,
        "request_id": f"req_{uuid4().hex[:12]}",
        **extra,
    }
    headers = {"Retry-After": "60"} if status == 429 else None
    return JSONResponse(body, status, headers, media_type="application/problem+json")


@app.exception_handler(AppError)
def app_error(_: Request, error: AppError) -> JSONResponse:
    return problem(STATUS.get(error.code, 500), error.code, error.message)


@app.exception_handler(RequestValidationError)
def invalid_request(_: Request, error: RequestValidationError) -> JSONResponse:
    # leave out the submitted values, which may include a password
    fields = [{"loc": e["loc"], "msg": e["msg"]} for e in error.errors()]
    return problem(
        422, "VALIDATION_ERROR", "Some fields are not valid.", errors=jsonable_encoder(fields)
    )


@app.exception_handler(HTTPException)
def http_error(_: Request, error: HTTPException) -> JSONResponse:
    code = HTTPStatus(error.status_code).name
    return problem(error.status_code, code, str(error.detail))


@app.exception_handler(Exception)
def unexpected(_: Request, error: Exception) -> JSONResponse:
    response = problem(500, "INTERNAL_ERROR", "Something went wrong. See the API's log.")
    log.error("Unexpected error", exc_info=error)
    return response


@app.get("/health/live", tags=["health"])
def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready", tags=["health"])
def ready() -> JSONResponse:
    checks = {}
    try:
        with new_session() as s:
            one(s, "SELECT 1")
        checks["postgres"] = "ok"
    except Exception:
        checks["postgres"] = "down"
    try:
        with Redis.from_url(get_settings().redis_url, socket_connect_timeout=2) as redis:
            redis.ping()
        checks["redis"] = "ok"
    except Exception:
        checks["redis"] = "down"
    return JSONResponse(checks, 200 if set(checks.values()) == {"ok"} else 503)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=8000)  # this PC only
