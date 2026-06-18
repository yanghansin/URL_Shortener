"""Read Service — resolves short codes to original URLs and redirects."""

import asyncio
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import asyncpg
import redis.asyncio as aioredis
import structlog
from fastapi import FastAPI
from fastapi.responses import JSONResponse, RedirectResponse

from shared.logging import configure_logging
from shared.request_id import RequestIdMiddleware

configure_logging()
log = structlog.get_logger()

DEFAULT_CACHE_TTL = int(os.getenv("DEFAULT_CACHE_TTL", "86400"))

# Transient infrastructure errors that justify a 503.  Anything else is an
# unexpected bug and propagates as a 500.
_DB_TRANSIENT = (
    asyncpg.PostgresConnectionError,
    asyncio.TimeoutError,
    OSError,
)

_pool: asyncpg.Pool
_redis: aioredis.Redis


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool, _redis
    raw_dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    _pool = await asyncpg.create_pool(raw_dsn, min_size=2, max_size=10)
    _redis = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    log.info("reader_started", cache_ttl=DEFAULT_CACHE_TTL)
    yield
    await _pool.close()
    await _redis.aclose()


app = FastAPI(title="Read Service", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)


# /health is declared BEFORE /{short_code} so the literal path takes precedence.
@app.get("/health")
async def health():
    # Postgres is the hard dependency: cache misses cannot resolve without it.
    # Redis being unreachable is degraded-but-serving — cache hits still work —
    # so /health stays 200 when Redis is down.  Degradation is logged.
    try:
        async with _pool.acquire() as conn:
            await conn.execute("SELECT 1")
    except Exception as exc:
        log.error("health_db_failed", error=str(exc))
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "detail": "database is unreachable"},
        )

    try:
        await _redis.ping()
    except Exception as exc:
        log.warning("health_redis_degraded", error=str(exc))
        # Intentionally still return 200: cache hits continue to serve.

    return {"status": "ok"}


@app.get("/{short_code}")
async def resolve(short_code: str):
    # ------------------------------------------------------------------
    # 1. Cache check — Redis first.
    #    If Redis is unreachable, log a warning and fall through to
    #    Postgres.  Degraded latency, not an outage.
    # ------------------------------------------------------------------
    try:
        original_url = await _redis.get(short_code)
        if original_url:
            log.info("cache_hit", short_code=short_code)
            return RedirectResponse(url=original_url, status_code=302)
    except Exception as exc:
        log.warning("redis_unavailable", short_code=short_code, error=str(exc))

    # ------------------------------------------------------------------
    # 2. Postgres lookup on cache miss.
    # ------------------------------------------------------------------
    try:
        async with _pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT original_url, expiration_time FROM urls WHERE short_code = $1",
                short_code,
            )
    except _DB_TRANSIENT as exc:
        log.error("db_error", short_code=short_code, error=str(exc))
        return JSONResponse(
            status_code=503,
            content={
                "error": "service_unavailable",
                "detail": "database is unreachable; retry the request",
            },
        )

    if row is None:
        return JSONResponse(
            status_code=404,
            content={"error": "not_found", "detail": f"short code '{short_code}' not found"},
        )

    exp: datetime | None = row["expiration_time"]
    if exp is not None:
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        if exp <= datetime.now(timezone.utc):
            return JSONResponse(
                status_code=410,
                content={"error": "gone", "detail": f"short code '{short_code}' has expired"},
            )

    original_url = row["original_url"]

    # ------------------------------------------------------------------
    # 3. Backfill cache — best-effort.  A Redis failure here does not
    #    fail the redirect; it's logged as a warning.
    #    TTL = min(DEFAULT_CACHE_TTL, seconds_until_expiry)
    # ------------------------------------------------------------------
    try:
        if exp is not None:
            ttl = max(1, int((exp - datetime.now(timezone.utc)).total_seconds()))
            ttl = min(ttl, DEFAULT_CACHE_TTL)
        else:
            ttl = DEFAULT_CACHE_TTL
        await _redis.set(short_code, original_url, ex=ttl)
        log.info("cache_miss", short_code=short_code, ttl=ttl)
    except Exception as exc:
        log.warning("cache_backfill_failed", short_code=short_code, error=str(exc))

    return RedirectResponse(url=original_url, status_code=302)
