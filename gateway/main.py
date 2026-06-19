"""API Gateway — single entry point; routes, rate-limits, and proxies."""

import os
import time
from contextlib import asynccontextmanager

import httpx
import redis.asyncio as aioredis
import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response

from shared.logging import configure_logging
from shared.request_id import REQUEST_ID_HEADER, RequestIdMiddleware

configure_logging()
log = structlog.get_logger()

WRITER_URL = os.environ.get("WRITER_URL", "http://writer:8002").rstrip("/")
READER_URL = os.environ.get("READER_URL", "http://reader:8003").rstrip("/")

RATE_LIMIT_WRITE  = int(os.getenv("RATE_LIMIT_WRITE", "20"))
RATE_LIMIT_READ   = int(os.getenv("RATE_LIMIT_READ", "200"))
RATE_LIMIT_WINDOW = int(os.getenv("RATE_LIMIT_WINDOW", "60"))
WRITER_TIMEOUT    = float(os.getenv("WRITER_TIMEOUT", "10"))
READER_TIMEOUT    = float(os.getenv("READER_TIMEOUT", "3"))

# Headers stripped from the inbound client request before forwarding downstream.
_REQ_STRIP = frozenset({
    "host", "connection", "keep-alive", "proxy-authenticate",
    "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
})

# Headers stripped from backend responses before forwarding to the client.
# content-encoding: httpx transparently decodes compressed bodies, so the body
#   arriving here is already plain text — forwarding the header would cause the
#   client to double-decode.
# content-length: FastAPI recalculates this from the actual body bytes.
# x-request-id: RequestIdMiddleware re-adds the correct gateway-originated value.
_RESP_STRIP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade",
    "content-encoding", "content-length", "x-request-id",
})

_redis: aioredis.Redis
_writer: httpx.AsyncClient
_reader: httpx.AsyncClient


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _redis, _writer, _reader
    _redis = aioredis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    _writer = httpx.AsyncClient(
        base_url=WRITER_URL,
        timeout=httpx.Timeout(connect=2.0, read=WRITER_TIMEOUT, write=5.0, pool=5.0),
        follow_redirects=False,
    )
    _reader = httpx.AsyncClient(
        base_url=READER_URL,
        timeout=httpx.Timeout(connect=2.0, read=READER_TIMEOUT, write=5.0, pool=5.0),
        follow_redirects=False,
    )
    log.info("gateway_started", writer=WRITER_URL, reader=READER_URL,
             rate_write=RATE_LIMIT_WRITE, rate_read=RATE_LIMIT_READ,
             window=RATE_LIMIT_WINDOW)
    yield
    await _redis.aclose()
    await _writer.aclose()
    await _reader.aclose()


app = FastAPI(title="API Gateway", lifespan=lifespan)
app.add_middleware(RequestIdMiddleware)
# CORSMiddleware is added AFTER RequestIdMiddleware so it becomes the outermost layer
# (Starlette applies middleware LIFO — last added = outermost = first to see the request).
# Wide-open for local dev. MUST be scoped to real origins before any deployment.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["X-Request-Id"],
    allow_credentials=False,  # Cannot combine allow_origins="*" with allow_credentials=True
)


@app.exception_handler(HTTPException)
async def _http_exc_handler(_request: Request, exc: HTTPException) -> JSONResponse:
    if exc.status_code == 404:
        return JSONResponse(status_code=404, content={"error": "not_found", "detail": "not found"})
    if exc.status_code == 405:
        return JSONResponse(status_code=405, content={"error": "method_not_allowed", "detail": "method not allowed"})
    return JSONResponse(status_code=exc.status_code, content={"error": "error", "detail": str(exc.detail)})


# ---------------------------------------------------------------------------
# Rate limiting — fixed window in Redis; fails OPEN on Redis errors.
# ---------------------------------------------------------------------------

async def _rate_limit(scope: str, client_ip: str, limit: int) -> tuple[bool, int]:
    """
    Returns (allowed, retry_after_seconds).
    Fails open when Redis is unreachable — the limiter must not become a SPOF
    at the edge when availability is the #1 NFR.
    """
    now = int(time.time())
    window_idx = now // RATE_LIMIT_WINDOW
    key = f"ratelimit:{scope}:{client_ip}:{window_idx}"
    retry_after = RATE_LIMIT_WINDOW - (now % RATE_LIMIT_WINDOW)
    try:
        count = await _redis.incr(key)
        if count == 1:
            await _redis.expire(key, RATE_LIMIT_WINDOW)
        return (count <= limit), retry_after
    except Exception as exc:
        log.warning("rate_limit_redis_unavailable", scope=scope, error=str(exc))
        return True, 0  # fail open


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# ---------------------------------------------------------------------------
# Proxy helper
# ---------------------------------------------------------------------------

async def _proxy(client: httpx.AsyncClient, method: str, path: str, request: Request) -> Response:
    # Inject the trace ID already bound to the structlog context by the middleware.
    headers = {k: v for k, v in request.headers.items() if k.lower() not in _REQ_STRIP}
    if rid := structlog.contextvars.get_contextvars().get("request_id"):
        headers[REQUEST_ID_HEADER] = rid

    body = await request.body()
    try:
        br = await client.request(method, path, headers=headers, content=body)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        log.error("backend_unreachable", path=path, error=str(exc))
        return JSONResponse(
            status_code=502,
            content={"error": "bad_gateway", "detail": "backend is unreachable"},
        )
    except httpx.ReadTimeout as exc:
        log.error("backend_timeout", path=path, error=str(exc))
        return JSONResponse(
            status_code=502,
            content={"error": "bad_gateway", "detail": "backend timed out"},
        )

    resp_headers = {k: v for k, v in br.headers.items() if k.lower() not in _RESP_STRIP}
    return Response(
        content=br.content,
        status_code=br.status_code,
        headers=resp_headers,
        media_type=br.headers.get("content-type"),
    )


# ---------------------------------------------------------------------------
# Routes — /health BEFORE /{short_code} so the literal path takes precedence.
# ---------------------------------------------------------------------------

@app.get("/health")
async def health() -> dict:
    # The Gateway has no hard external dependency once rate-limiting fails open.
    # Redis down = degraded-but-serving; /health returns 200 with a logged warning.
    try:
        await _redis.ping()
    except Exception as exc:
        log.warning("health_redis_degraded", error=str(exc))
    return {"status": "ok"}


@app.post("/urls")
async def create_url(request: Request) -> Response:
    ip = _client_ip(request)
    allowed, retry_after = await _rate_limit("write", ip, RATE_LIMIT_WRITE)
    if not allowed:
        log.warning("rate_limited", scope="write", client_ip=ip)
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(retry_after)},
            content={"error": "rate_limited", "detail": f"too many requests; retry after {retry_after} seconds"},
        )
    log.info("proxying", method="POST", path="/urls", backend="writer")
    return await _proxy(_writer, "POST", "/urls", request)


@app.get("/{short_code}")
async def resolve(short_code: str, request: Request) -> Response:
    ip = _client_ip(request)
    allowed, retry_after = await _rate_limit("read", ip, RATE_LIMIT_READ)
    if not allowed:
        log.warning("rate_limited", scope="read", client_ip=ip)
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(retry_after)},
            content={"error": "rate_limited", "detail": f"too many requests; retry after {retry_after} seconds"},
        )
    log.info("proxying", method="GET", path=f"/{short_code}", backend="reader")
    return await _proxy(_reader, "GET", f"/{short_code}", request)
