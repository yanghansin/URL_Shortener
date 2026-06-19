# Gateway Specification

The Gateway is a thin edge proxy. This document covers only what is **new at the edge** — routing, request-ID injection, rate limiting, and proxy/error semantics. The upstream data contracts are defined in `contracts/openapi/writer.yaml` and `contracts/openapi/reader.yaml`; they are not duplicated here.

---

## Routing table

| Method | Path pattern | Backend | Notes |
|--------|-------------|---------|-------|
| `POST` | `/urls` | Writer `http://writer:8002` | |
| `GET` | `/{short_code}` | Reader `http://reader:8003` | Single-segment paths only |
| `GET` | `/health` | Gateway — own check, never proxied | Defined before `/{short_code}`; "health" is a reserved code so no redirect is shadowed |
| any | `/urls` with wrong method | — | **405** Method Not Allowed |
| any | `/health` with wrong method | — | **405** Method Not Allowed |
| `POST/PUT/DELETE/…` | `/{short_code}` | — | **405** Method Not Allowed |
| any | multi-segment path (`/a/b`, etc.) | — | **404** Not Found |

The routing decision is made on the incoming request; the Gateway never inspects backend responses to decide where to send next.

---

## Request-ID injection

The Gateway is the **origin of the trace**. For every inbound request:

1. Read `X-Request-Id` if the client supplied it (e.g., forwarded by an upstream load balancer).
2. If absent, generate a UUID4.
3. **Forward** the ID to every downstream service via `X-Request-Id`.
4. **Echo** the ID back to the client on every response via `X-Request-Id`.

This makes a single client request traceable across all service logs end-to-end.

---

## Rate limiting

Rate limits are checked at the Gateway before any proxying. Because limits are stored in the shared Redis instance, all Gateway replicas enforce a single cluster-wide counter per client.

### Algorithm: fixed window

```
key    = ratelimit:{scope}:{client_ip}:{floor(unix_time / window_s)}
count  = INCR key
if count == 1: EXPIRE key window_s          # start the window on first hit
if count > limit: → 429
```

The fixed-window boundary effect (a burst is possible at the window transition) is acceptable for this system. Token-bucket is the correct upgrade path for a stricter burst profile, but is out of scope for now.

### Per-scope limits

| Scope | Path | Default limit | Window | Rationale |
|-------|------|--------------|--------|-----------|
| `write` | `POST /urls` | **20 req** | 60 s | Each write synchronously touches the Counter and the database; a burst can exhaust both. |
| `read` | `GET /{short_code}` | **200 req** | 60 s | Caps code-scanning against the DB; the cache makes legitimate traffic far cheaper than the limit. |

Both limits are configurable via environment variables (`RATE_LIMIT_WRITE`, `RATE_LIMIT_READ`) so they can be tuned per deployment without a code change.

### Redis failure behavior

If Redis is unreachable, the rate-limit check **fails open**: the request is served normally and a `rate_limit_redis_unavailable` warning is logged. The limiter is a protective layer; it must not become a SPOF at the edge when availability is the #1 NFR. The Reader already degrades gracefully on the same Redis outage.

### 429 response

```
HTTP/1.1 429 Too Many Requests
Retry-After: <integer seconds until next window boundary>
X-Request-Id: <id>
Content-Type: application/json

{"error": "rate_limited", "detail": "too many requests; retry after N seconds"}
```

`Retry-After` is the number of whole seconds until the current window expires:

```
Retry-After = window_s - (unix_time % window_s)
```

---

## Proxy and error semantics

### Redirect passthrough

The Gateway **must not follow** the Reader's `302 Found`. It forwards the `302` status and `Location` header verbatim. Following the redirect would deliver the final destination to the client directly, bypassing the Reader on every subsequent visit (which would break expiration, revocation, and future analytics).

### Per-backend timeouts

| Backend | Connect timeout | Read timeout | Rationale |
|---------|----------------|-------------|-----------|
| Writer | 2 s | 10 s | Two synchronous downstream hops (Counter + DB insert); generous read timeout. |
| Reader | 2 s | 3 s | Cache hit should resolve in ~10 ms; 3 s is ample for a cold DB miss; fail fast. |

### Error mapping

| Condition | Gateway returns | Notes |
|-----------|----------------|-------|
| Backend 4xx or 5xx | **Pass through unchanged** | A Reader `404` stays `404`; a Writer `409` stays `409`. The Gateway is transparent to client-visible errors. |
| Backend connection refused | **502** Bad Gateway | Backend is unreachable at the network level. |
| Backend read timeout | **502** Bad Gateway | Backend accepted the connection but did not respond in time. |
| Reader `302` | **Forward verbatim** | Never followed (see Redirect passthrough). |

**502 vs 503:** the Gateway returns `502` for backend-reachability failures. `503` is reserved for cases where the Gateway process itself cannot handle the request (e.g., overloaded). Redis unavailability is **not** a `503` condition — rate limiting fails open, so the Gateway continues to serve. The client-visible distinction: `502` = "a backend failed"; `503` = "the edge itself cannot handle the request right now."

---

## Gateway health

`GET /health` is the Gateway's own endpoint, not proxied to any backend.

### What it checks

The Gateway has **no hard external dependency** once rate-limiting fails open.

| Dependency | Status when unreachable |
|-----------|------------------------|
| Redis | Degraded (rate limiting unenforced, warning logged) — process still serves |
| Writer / Reader | Not checked — surfaced as `502` on proxied requests |

Backend health (`/health` on Writer, Reader) is **not** checked here. Each backend exposes its own health endpoint; a backend's degraded state is surfaced through `502` responses to proxied requests, not through the Gateway's health.

### Responses

```
200 {"status": "ok"}   — always; Redis unreachable is logged as a warning, not an error
```

`X-Request-Id` is present on all responses.

---

## Environment variables

| Variable | Default | Purpose |
|----------|---------|---------|
| `WRITER_URL` | `http://writer:8002` | Writer upstream |
| `READER_URL` | `http://reader:8003` | Reader upstream |
| `REDIS_URL` | — (required) | Rate-limit state store |
| `RATE_LIMIT_WRITE` | `20` | Max POST /urls per IP per 60 s |
| `RATE_LIMIT_READ` | `200` | Max GET /{code} per IP per 60 s |
| `RATE_LIMIT_WINDOW` | `60` | Window duration in seconds (shared by both scopes) |
| `WRITER_TIMEOUT` | `10` | Writer read timeout in seconds |
| `READER_TIMEOUT` | `3` | Reader read timeout in seconds |
