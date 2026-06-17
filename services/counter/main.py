"""Global Counter Service.

Hands out contiguous, monotonically increasing blocks of integers.
The Write Service base62-encodes those integers into short codes.
"""

import os
from contextlib import asynccontextmanager
from typing import Annotated

import redis.asyncio as aioredis
import structlog
from fastapi import Body, FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from shared.logging import configure_logging
from shared.request_id import RequestIdMiddleware

configure_logging()
log = structlog.get_logger()

COUNTER_KEY = "global:url_counter"
MAX_BLOCK_SIZE = 10_000

_redis: aioredis.Redis


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _redis
    url = os.environ["REDIS_URL"]
    _redis = aioredis.from_url(url, decode_responses=True)
    log.info("redis_connected", url=url)
    yield
    await _redis.aclose()
    log.info("redis_closed")


app = FastAPI(title="Global Counter Service", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(request, exc):
    return JSONResponse(
        status_code=400,
        content={
            "error": "invalid_request",
            "detail": f"size must be between 1 and {MAX_BLOCK_SIZE}",
        },
    )


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AllocateRequest(BaseModel):
    size: int = Field(default=1, ge=1, le=MAX_BLOCK_SIZE)


class AllocateResponse(BaseModel):
    start: int
    size: int


class HealthResponse(BaseModel):
    status: str
    detail: str | None = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post("/allocate", response_model=AllocateResponse)
async def allocate(
    req: Annotated[AllocateRequest | None, Body()] = None,
):
    if req is None:
        req = AllocateRequest()

    try:
        # Single atomic INCRBY — this is what makes concurrent callers safe.
        #
        # Redis executes INCRBY atomically: it advances the stored integer by
        # `size` and returns the new value V in one indivisible operation.
        # Because no two callers can receive the same V, the ranges they derive
        # from it — [V - size + 1, V] — are guaranteed non-overlapping without
        # any locks or retry loops on the caller side.
        v = await _redis.incrby(COUNTER_KEY, req.size)
    except Exception as exc:
        log.error("redis_incrby_failed", error=str(exc))
        return JSONResponse(
            status_code=503,
            content={
                "error": "counter_unavailable",
                "detail": "backing store is unreachable; retry the request",
            },
        )

    start = v - req.size + 1
    log.info("block_allocated", start=start, size=req.size, counter_value=v)
    return AllocateResponse(start=start, size=req.size)


@app.get("/health", response_model=HealthResponse)
async def health():
    try:
        await _redis.ping()
        return HealthResponse(status="ok")
    except Exception as exc:
        log.error("health_check_failed", error=str(exc))
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "detail": "backing store is unreachable"},
        )
