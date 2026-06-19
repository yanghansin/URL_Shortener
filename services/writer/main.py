"""Write Service — creates shortened URL mappings."""

import asyncio
import os
import re
import traceback
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlparse

import asyncpg
import httpx
import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from shared.base62 import encode as b62encode
from shared.logging import configure_logging
from shared.request_id import REQUEST_ID_HEADER, RequestIdMiddleware

configure_logging()
log = structlog.get_logger()

COUNTER_URL = os.environ["COUNTER_URL"].rstrip("/")
SHORT_BASE_URL = os.environ["SHORT_BASE_URL"].rstrip("/")
ALIAS_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
MAX_COLLISION_RETRIES = 3

# Short codes that are reserved because the Read Service exposes them as
# operational paths at the root.  Must be rejected as custom aliases AND
# skipped by the auto-code path.
RESERVED = frozenset({"health"})

# Asyncpg / OS errors that indicate a transient infrastructure failure.
# Only these become 503.  Anything else propagates to the 500 handler so
# unexpected bugs are not silently relabelled as "retry later".
_DB_TRANSIENT = (
    asyncpg.PostgresConnectionError,  # dropped/refused connections
    asyncio.TimeoutError,              # pool acquire or query timeout
    OSError,                           # OS-level network failures (includes ConnectionRefusedError)
)

_pool: asyncpg.Pool
_http: httpx.AsyncClient


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool, _http
    # asyncpg expects postgresql:// not the SQLAlchemy postgresql+asyncpg:// form.
    raw_dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    _pool = await asyncpg.create_pool(raw_dsn, min_size=2, max_size=10)
    _http = httpx.AsyncClient(timeout=httpx.Timeout(5.0))
    log.info("writer_started", counter=COUNTER_URL, base_url=SHORT_BASE_URL)
    yield
    await _pool.close()
    await _http.aclose()


app = FastAPI(title="Write Service", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)


@app.exception_handler(Exception)
async def _unhandled_error(_request: Request, exc: Exception) -> JSONResponse:
    # Catches anything that is NOT a known transient error.  Logs the full
    # traceback so genuine bugs are visible, rather than swallowed as 503.
    log.error(
        "unhandled_error",
        error=str(exc),
        traceback=traceback.format_exc(),
    )
    return JSONResponse(
        status_code=500,
        content={"error": "internal_error", "detail": "an unexpected error occurred"},
    )


# ---------------------------------------------------------------------------
# Schemas — all user-supplied fields kept as str so we control error messages.
# ---------------------------------------------------------------------------


class CreateUrlRequest(BaseModel):
    url: str
    custom_alias: str | None = None
    expiration_time: str | None = None


class CreateUrlResponse(BaseModel):
    short_code: str
    short_url: str
    original_url: str
    expiration_time: datetime | None
    created_at: datetime


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _validate_url(url: str) -> str | None:
    """Return an error message, or None if the URL is acceptable."""
    try:
        p = urlparse(url)
    except Exception:
        return "url is not a valid URL"
    if not p.scheme:
        return "url is not a valid URL"
    if p.scheme not in ("http", "https"):
        return "url must use http or https scheme"
    if not p.netloc:
        return "url is not a valid URL"
    return None


def _parse_expiration(raw: str) -> datetime:
    """Parse ISO 8601 / RFC 3339 string. Raises ValueError on bad input."""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except (ValueError, AttributeError):
        raise ValueError("expiration_time is not a valid ISO 8601 timestamp")


async def _get_next_count() -> int | None:
    """Request a single count from the Counter service. Returns None on failure."""
    # Forward the current request's trace ID so Counter logs are traceable
    # to the same originating client request end-to-end.
    headers = {}
    if rid := structlog.contextvars.get_contextvars().get("request_id"):
        headers[REQUEST_ID_HEADER] = rid
    try:
        resp = await _http.post(
            f"{COUNTER_URL}/allocate", json={"size": 1}, headers=headers
        )
        resp.raise_for_status()
        return resp.json()["start"]
    except Exception as exc:
        log.error("counter_unreachable", error=str(exc))
        return None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.post("/urls", status_code=201, response_model=CreateUrlResponse)
async def create_url(req: CreateUrlRequest):
    # --- URL validation ---
    url_err = _validate_url(req.url)
    if url_err:
        return JSONResponse(
            status_code=400,
            content={"error": "invalid_request", "detail": url_err},
        )

    # --- custom_alias validation ---
    if req.custom_alias is not None:
        if not ALIAS_RE.match(req.custom_alias):
            return JSONResponse(
                status_code=400,
                content={
                    "error": "invalid_request",
                    "detail": "custom_alias may only contain letters, digits, hyphens, and underscores (1–64 characters)",
                },
            )
        if req.custom_alias in RESERVED:
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_request", "detail": "alias is reserved"},
            )

    # --- expiration_time parsing and future check ---
    expiration: datetime | None = None
    if req.expiration_time is not None:
        try:
            expiration = _parse_expiration(req.expiration_time)
        except ValueError as exc:
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_request", "detail": str(exc)},
            )
        if expiration <= datetime.now(timezone.utc):
            return JSONResponse(
                status_code=400,
                content={"error": "invalid_request", "detail": "expiration_time must be in the future"},
            )

    created_at = datetime.now(timezone.utc)

    # -----------------------------------------------------------------------
    # Custom alias path — Counter is never called; DB constraint enforces uniqueness.
    # -----------------------------------------------------------------------
    # Note: depends_on: service_healthy guarantees Postgres is healthy at startup
    # only, not at request time.  Runtime failures reach _DB_TRANSIENT -> 503;
    # anything else propagates to the 500 handler.
    if req.custom_alias is not None:
        short_code = req.custom_alias
        try:
            async with _pool.acquire() as conn:
                await conn.execute(
                    "INSERT INTO urls (short_code, original_url, creation_time, expiration_time, created_by)"
                    " VALUES ($1, $2, $3, $4, NULL)",
                    short_code, req.url, created_at, expiration,
                )
        except asyncpg.UniqueViolationError:
            return JSONResponse(
                status_code=409,
                content={
                    "error": "conflict",
                    "detail": f"custom_alias '{short_code}' is already taken",
                },
            )
        except _DB_TRANSIENT as exc:
            log.error("db_error", path="alias", error=str(exc))
            return JSONResponse(
                status_code=503,
                content={
                    "error": "service_unavailable",
                    "detail": "database is unreachable; retry the request",
                },
            )
        log.info("url_created", path="alias", short_code=short_code)

    # -----------------------------------------------------------------------
    # Auto-code path — get a count from the Counter, base62-encode it, insert.
    # On unique-constraint violation OR a RESERVED code, fetch the next count
    # and retry, up to MAX_COLLISION_RETRIES.
    # -----------------------------------------------------------------------
    else:
        short_code = None
        for attempt in range(1, MAX_COLLISION_RETRIES + 1):
            count = await _get_next_count()
            if count is None:
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "service_unavailable",
                        "detail": "code generation service is unreachable; retry the request",
                    },
                )

            candidate = b62encode(count)

            # Skip reserved codes — treat them the same as a DB collision.
            if candidate in RESERVED:
                log.warning("reserved_code_skipped", attempt=attempt, candidate=candidate)
                if attempt == MAX_COLLISION_RETRIES:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "service_unavailable",
                            "detail": "could not mint a unique code after retries; try again",
                        },
                    )
                continue

            try:
                async with _pool.acquire() as conn:
                    await conn.execute(
                        "INSERT INTO urls (short_code, original_url, creation_time, expiration_time, created_by)"
                        " VALUES ($1, $2, $3, $4, NULL)",
                        candidate, req.url, created_at, expiration,
                    )
                short_code = candidate
                log.info("url_created", path="auto", short_code=short_code, attempt=attempt)
                break
            except asyncpg.UniqueViolationError:
                # A custom alias already occupies this encoded counter value.
                # Fetch the next counter value and retry — do not reuse the
                # current count, since that code is legitimately taken.
                log.warning(
                    "short_code_collision",
                    attempt=attempt,
                    candidate=candidate,
                    count=count,
                )
                if attempt == MAX_COLLISION_RETRIES:
                    return JSONResponse(
                        status_code=503,
                        content={
                            "error": "service_unavailable",
                            "detail": "could not mint a unique code after retries; try again",
                        },
                    )
            except _DB_TRANSIENT as exc:
                log.error("db_error", path="auto", attempt=attempt, error=str(exc))
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": "service_unavailable",
                        "detail": "database is unreachable; retry the request",
                    },
                )

    return CreateUrlResponse(
        short_code=short_code,
        short_url=f"{SHORT_BASE_URL}/{short_code}",
        original_url=req.url,
        expiration_time=expiration,
        created_at=created_at,
    )


@app.get("/health")
async def health():
    # Postgres is the hard dependency. Counter availability is NOT checked:
    # custom-alias writes still succeed when the Counter is down.
    try:
        async with _pool.acquire() as conn:
            await conn.execute("SELECT 1")
        return {"status": "ok"}
    except Exception as exc:
        log.error("health_db_failed", error=str(exc))
        return JSONResponse(
            status_code=503,
            content={"status": "degraded", "detail": "database is unreachable"},
        )


# ---------------------------------------------------------------------------
# Test endpoint — verifies the 500 handler is wired (remove before production)
# ---------------------------------------------------------------------------

@app.get("/debug/test-error")
async def test_error():
    raise RuntimeError("forced error to verify 500 handler")
