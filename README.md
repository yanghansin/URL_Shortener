# URL Shortener — Distributed Systems Learning Project

A Bit.ly-style URL shortening service built as **independently runnable microservices that communicate over the network**. The primary goal is to make distributed systems concepts *visible and observable*: every inter-service call has a real network boundary, a protocol, a latency, and a failure mode.

---

## Architecture

```
                          ┌─────────────────┐
                          │ Global Counter  │   atomic, monotonic count
                          └────────▲────────┘   (source of unique codes)
                                   │ INCR/INCRBY (sync)
                                   │
   ┌────────┐      ┌─────────────┐ │   ┌──────────────────────────┐
   │ Client │◄────►│ API Gateway │◄┼──►│ Write Service            │──┐
   └────────┘      │ route/limit │ │   │  count → base62 encode   │  │ INSERT
                   │ X-Request-Id│ │   │  save mapping to DB      │  │
                   │             │ │   └──────────────────────────┘  ▼
                   │             │ │   ┌──────────────────────────┐ ┌──────────┐
                   │             │◄┴──►│ Read Service             │ │ Postgres │
                   └─────────────┘     │  cache-aside lookup      │ │  (urls)  │
                                       │  302 redirect            │ └──────────┘
                                       └───────┬──────────────────┘      ▲
                                               │ backfill on miss         │ SELECT
                                               ▼                          │
                                       ┌───────────────┐                  │
                                       │  Redis Cache  │──────────────────┘
                                       └───────────────┘
```

### Components

| Service | Port | Responsibility |
|---------|------|---------------|
| **API Gateway** | 8000 | Single entry point — routing, rate limiting, `X-Request-Id` origin, CORS |
| **Write Service** | 8002 | Validate URL, obtain unique code from Counter, persist mapping |
| **Global Counter** | 8001 | Hand out monotonically increasing counts (base for short codes) |
| **Read Service** | 8003 | Cache-aside lookup → `302` redirect; enforce expiration |
| **Postgres** | 5432 | Source of truth for URL mappings |
| **Redis** | 6379 | Hot-path cache (reads) + rate-limit state (gateway) |
| **Frontend** | 3000 | Static browser console — no build step, served by nginx |

### How short codes are generated

The Write Service calls the Global Counter for the next atomic count, then **base62-encodes** that integer into the short code. Because each count is globally unique, each code is unique — no collision-retry loops needed. Custom aliases bypass the counter entirely and rely on the database's unique constraint.

### Design goals

- **AP system** — availability over consistency. A slightly stale cache hit is always preferred over failing.
- **< 100 ms redirects** — cache-first read path; Postgres is only hit on a cache miss.
- **Horizontal scale** — all services are stateless; the counter uses `INCRBY` block allocation to decouple write throughput from counter round-trips.
- **End-to-end traceability** — every hop propagates `X-Request-Id` so a single request can be grepped across all container logs.

---

## Tech stack

| Concern | Choice |
|---------|--------|
| Language | Python 3.12 |
| Service framework | FastAPI + Uvicorn |
| Inter-service calls | `httpx` (async) |
| Database driver | `asyncpg` |
| Cache / Counter | `redis.asyncio` |
| Logging | `structlog` (JSON, with `request_id` on every line) |
| Orchestration | Docker Compose |
| Frontend | Plain HTML/CSS/JS, served by `nginx:alpine` |

---

## Setup

### Prerequisites

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (includes Docker Compose)
- No other local dependencies required — everything runs in containers

### 1. Clone and configure

```bash
git clone https://github.com/yanghansin/URL_Shortener.git
cd URL_Shortener
cp .env.example .env   # defaults work out of the box
```

The `.env` file controls all service URLs, ports, and tuning parameters. Key variables:

```
SHORT_BASE_URL=http://localhost:8000   # base for generated short URLs
RATE_LIMIT_WRITE=20                    # max POST /urls per IP per 60s
RATE_LIMIT_READ=200                    # max GET /{code} per IP per 60s
DEFAULT_CACHE_TTL=86400                # Redis TTL for cached redirects (seconds)
```

### 2. Start the system

```bash
docker compose up --build
```

Docker Compose brings services up in dependency order:

```
Postgres + Redis  →  Counter  →  Writer + Reader  →  Gateway  →  Frontend
```

Wait until all containers show `(healthy)`:

```bash
docker compose ps
```

Expected output (all services healthy):

```
NAME                     STATUS
system-design-counter    Up (healthy)
system-design-frontend   Up
system-design-gateway    Up (healthy)
system-design-postgres   Up (healthy)
system-design-reader     Up (healthy)
system-design-redis      Up (healthy)
system-design-writer     Up (healthy)
```

### 3. Open the browser console

Navigate to **http://localhost:3000** to use the visual console.

To call the API directly, the Gateway is at **http://localhost:8000**.

---

## Manual tests with curl

### Shorten a URL

```bash
curl -s -X POST http://localhost:8000/urls \
  -H "Content-Type: application/json" \
  -d '{"url": "https://en.wikipedia.org/wiki/Consistent_hashing"}' | python3 -m json.tool
```

```json
{
    "short_code": "GL",
    "short_url": "http://localhost:8000/GL",
    "original_url": "https://en.wikipedia.org/wiki/Consistent_hashing",
    "expiration_time": null,
    "created_at": "2026-06-18T23:52:56Z"
}
```

### Follow a redirect

```bash
curl -L http://localhost:8000/GL
# browser: navigate to http://localhost:8000/GL
```

### Custom alias

```bash
curl -s -X POST http://localhost:8000/urls \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/", "custom_alias": "my-link"}' | python3 -m json.tool
```

### With expiration

```bash
curl -s -X POST http://localhost:8000/urls \
  -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/", "expiration_time": "2027-01-01T00:00:00Z"}' | python3 -m json.tool
```

### Individual service health checks

```bash
curl http://localhost:8000/health   # Gateway
curl http://localhost:8001/health   # Counter
curl http://localhost:8002/health   # Writer
curl http://localhost:8003/health   # Reader
```

---

## End-to-end trace

Every request generates (or reads) an `X-Request-Id` header that is forwarded to every downstream service and echoed on the response. To trace a single request across all component logs:

```bash
# 1. Make a request and capture the trace ID
RESP=$(curl -si -X POST http://localhost:8000/urls \
  -H "Content-Type: application/json" \
  -d '{"url": "https://trace.example.com/"}')

TID=$(echo "$RESP" | grep -i "^x-request-id:" | awk '{print $2}' | tr -d '\r')
echo "Tracing: $TID"

# 2. Grep every hop
docker logs system-design-gateway-1  2>&1 | grep "$TID"
docker logs system-design-writer-1   2>&1 | grep "$TID"
docker logs system-design-counter-1  2>&1 | grep "$TID"
```

You will see the same UUID in all three log streams — Gateway (`proxying`), Writer (`url_created`), Counter (`block_allocated`).

---

## Failure scenarios

### Redis down — system degrades, does not fail

```bash
docker compose stop redis

# Reads still work — Reader falls back to Postgres
curl -si http://localhost:8000/GL   # still 302

# Gateway health still 200 — rate limiting fails open (logged as warning)
curl http://localhost:8000/health   # {"status": "ok"}

docker compose start redis
```

### Writer down — Gateway returns 502

```bash
docker compose stop writer
curl -si -X POST http://localhost:8000/urls -H "Content-Type: application/json" \
  -d '{"url": "https://example.com/"}' | head -1
# HTTP/1.1 502 Bad Gateway

docker compose start writer
```

### Rate limit — 429 with Retry-After

After exceeding `RATE_LIMIT_WRITE` (default 20) `POST /urls` requests within 60 seconds:

```bash
for i in $(seq 1 25); do
  STATUS=$(curl -so /dev/null -w "%{http_code}" -X POST http://localhost:8000/urls \
    -H "Content-Type: application/json" -d "{\"url\":\"https://test.com/$i\"}")
  echo "Request $i: $STATUS"
done
```

Request 21 returns `429 Too Many Requests` with a `Retry-After` header.

---

## Browser console

![URL Shortener Console](resource/frontend.png)

The console at **http://localhost:3000** provides:

- **Connection bar** — set the Gateway URL and check `/health`
- **Create Short URL** — POST with optional custom alias and expiration; shows the short code, Copy and Open buttons, and the `X-Request-Id` with echo confirmation
- **Resolve Short Code** — fetches with `redirect: 'manual'`; a cross-origin 302 appears as an *opaque redirect* (status 0, Location unreadable by JS — browser security). "Open in tab" follows it for real.
- **Rate Limit Tester** — fires N sequential `POST /urls` to trip the write limit; shows a status chip sequence and highlights where 429 begins with the `Retry-After` value
- **Request / Trace Log** — newest-first table of every request showing timestamp, method, path, HTTP status chip (color-coded by class), `X-Request-Id`, echo confirmation, and latency; each row has a copy button (⧉) to put the full UUID on the clipboard for grepping container logs

---

## Stopping the system

```bash
docker compose down          # stop containers, keep volumes
docker compose down -v       # stop and delete all data (full reset)
```
