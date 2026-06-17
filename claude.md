# CLAUDE.md

> Project instructions for Claude Code. Read this fully before scaffolding anything.

## What we're building

A **Bit.ly-style URL shortening service**, implemented as a set of **independently
runnable services that communicate over the network**. This is a learning project:
the *primary objective is to explore and make visible how components talk to each
other* — what each call's protocol, latency, failure mode, and coordination look like.

**Do not collapse services into a single process.** Each component runs as its own
container and communicates over the network, so the boundaries are real and observable.

This architecture follows a fixed design (below). Match it exactly — do not add
components (no message queue, no separate analytics service) unless I ask.

---

## Functional requirements

1. Submit a long URL → receive a short URL.
   - Optionally specify a **custom alias** (e.g. `short.ly/my-custom-alias`). Must be unique.
   - Optionally specify an **expiration date**.
2. Access the original URL by visiting the short URL (HTTP **302** redirect).

## Non-functional requirements (design intent — these drive the implementation)

1. **Uniqueness:** every short code maps to exactly one long URL; no two URLs share a code.
2. **Low-latency redirects:** redirect must resolve in **< 100 ms** → cache-first lookup.
3. **High availability:** target **99.99%**. **Availability is prioritized over consistency**
   (AP system). Prefer serving a slightly stale/degraded result over failing.
4. **Scale:** support **1B shortened URLs** and **100M DAU**. Read-heavy; assume reads
   dominate writes by a large margin. All services must be horizontally scalable and stateless.

---

## Architecture (THIS is the design — build to match)

```
                          ┌─────────────────┐
                          │ Global Counter  │   atomic, monotonic count
                          └────────▲────────┘   (source of unique codes)
                                   │ get latest count (sync)
                                   │
   ┌────────┐      ┌─────────────┐ │   ┌──────────────────────────┐
   │ Client │◄────►│ API Gateway │◄┼──►│ Write Service            │──┐
   └────────┘      │ route to    │ │   │  - get count → base62    │  │ write
                   │ correct svc │ │   │  - generate short code   │  │
                   │             │ │   │  - save mapping to DB     │  ▼
                   │             │ │   └──────────────────────────┘ ┌──────────┐
                   │             │ │   ┌──────────────────────────┐ │ Database │
                   │             │◄┴──►│ Read Service             │►│  (urls)  │
                   └─────────────┘     │  - look up original url  │ └──────────┘
                                       │  - 302 redirect          │  ▲ read
                                       └───────┬──────────────────┘  │ (on miss)
                                               │ cache-aside          │
                                               ▼                      │
                                       ┌───────────────┐              │
                                       │ Cache (Redis) │──────────────┘
                                       │ short_code →  │
                                       │ original_url  │
                                       └───────────────┘
```

### Components

| # | Component | Responsibility | Talks to | How |
|---|-----------|----------------|----------|-----|
| 1 | **API Gateway** | Single entry point; route writes vs reads; rate limiting; inject `X-Request-Id` | Write Service, Read Service | HTTP/REST (sync) |
| 2 | **Write Service** | Validate URL; obtain a unique code; persist mapping; handle custom alias + expiration | Global Counter, Database, (warm Cache) | Counter: sync request/reply; DB: driver |
| 3 | **Global Counter** | Hand out unique, monotonically increasing counts (the basis for short codes) | served by Write Service | sync request/reply |
| 4 | **Read Service** | Resolve short code → original URL (cache-first, DB on miss); return 302; enforce expiration | Cache, Database | cache-aside (sync) |
| 5 | **Database** | Source of truth for URL mappings | Write Service, Read Service | SQL |
| 6 | **Cache (Redis)** | Hot `short_code → original_url` lookups for fast redirects | Read Service | Redis protocol |

### Database schema — `urls`

| Column | Notes |
|--------|-------|
| `short_code` | PK. The base62 code, **or** the user's custom alias. Unique constraint. |
| `original_url` | The long URL. |
| `creation_time` | Timestamp. |
| `expiration_time` | Nullable. If set and passed, treat the code as not found. |
| `created_by` | Owner / requester identifier (nullable for now). |

---

## How short codes are generated (the key mechanism — get this right)

- **Default path:** Write Service asks the **Global Counter** for the next count, then
  **base62-encodes** that integer into the short code. Because each count is unique, each
  code is unique (satisfies the uniqueness requirement without DB collision checks).
- **Custom alias path:** bypass the counter. Insert with the alias as `short_code`,
  relying on the DB unique constraint; on conflict return **409 Conflict**. Do not consume
  a counter value for custom aliases.
- **Code length:** 1B URLs needs ≥ 6 base62 chars (62^6 ≈ 56.8B). Expect codes of ~6–7
  chars as the counter grows; this is fine.

### The Global Counter is the most interesting communication problem — make it explicit

A single shared counter is a point of contention and a potential SPOF, which is in tension
with the 99.99% availability goal. Implement it in two stages and keep both visible:

1. **Naive (start here):** counter does one atomic increment per request, returns the value.
   Simple; every write blocks on a round-trip to the counter.
2. **Range allocation (the real design):** each Write Service instance requests a *block*
   of counts (e.g. `INCRBY 1000`) and allocates locally from that block, only re-contacting
   the counter when its block is exhausted. This decouples write availability from counter
   availability and slashes the round-trips. Comment on the trade-off (gaps in the sequence
   if an instance dies with an unused block — acceptable, since uniqueness still holds).

---

## Read path rules (the < 100 ms requirement)

- **Cache-aside:** Read Service checks Redis first. On hit → 302 immediately. On miss →
  read DB, then backfill Redis, then 302.
- **Expiration:** after resolving (cache or DB), check `expiration_time`. If expired,
  return **410 Gone** (or 404) and do not redirect. Set Redis TTL to align with expiry so
  expired entries fall out of cache.
- **Missing codes:** consider negative-caching unknown codes briefly to protect the DB.
- **Availability > consistency:** a redirect served from a slightly stale cache is acceptable.
  Never fail a redirect because the DB is briefly slow if the cache can answer.

---

## Tech stack (DEFAULTS — edit this section if you prefer otherwise)

- **Language/runtime:** Python 3.12
- **Service framework:** FastAPI + Uvicorn
- **Internal sync calls:** REST/JSON over `httpx`
- **Global Counter:** its own small service backed by an atomic store (Redis `INCR`/`INCRBY`)
- **Cache:** Redis
- **Datastore:** PostgreSQL (asyncpg / SQLAlchemy)
- **Orchestration:** Docker Compose (one container per service + redis + postgres)
- **Observability:** `structlog` JSON logs + an `X-Request-Id` propagated on every hop

If the user asks for a different stack (Go, Node/TS, Java), adapt all of the above but keep
the component boundaries, the Global Counter mechanism, and the communication patterns identical.

---

## Repo structure

```
bitly-clone/
├── CLAUDE.md
├── docker-compose.yml
├── .env.example
├── contracts/              # source of truth for interfaces (define FIRST)
│   └── openapi/            # REST schemas per service
├── gateway/
├── services/
│   ├── counter/           # Global Counter
│   ├── writer/            # Write Service
│   └── reader/            # Read Service
├── shared/                # request-id middleware, logging config, base62 utils
└── infra/                 # postgres init.sql, redis config
```

---

## How to work (workflow rules for Claude Code)

1. **Contract first.** Before implementing a component, define its REST interface in
   `contracts/`. Show me the contract and let me confirm before writing handler logic.
2. **One component at a time.** Build and verify in this order, confirming each works before
   moving on: infra (Postgres + Redis) → Global Counter → Write Service → Read Service → Gateway.
3. **Network boundaries are real.** Components address each other by service name over the
   network (Docker Compose DNS), never by importing each other's code.
4. **Propagate the request ID.** Every inbound request reads or generates `X-Request-Id`,
   logs it, and forwards it on every downstream call, so one request is traceable end-to-end.
5. **Cache-aside for reads; counter for writes.** Don't add collision-retry loops on the
   default write path — uniqueness comes from the counter. Custom aliases use the DB constraint.
6. **Keep it runnable.** After each component, `docker compose up` must still work and I
   should be able to exercise it with `curl`. Provide the exact curl commands.
7. **Explain the communication.** When you finish a component, briefly note *what it talks to,
   how (sync/async, protocol), and what happens when the thing it calls is slow or down.*

## Definition of done (per component)

- Contract committed in `contracts/`.
- Service runs in its own container and is reachable via the Gateway.
- Structured logs include the request ID; a single request is traceable across hops.
- Failure behavior is explicit (cache miss, counter unreachable, expired/missing code).
- A short README snippet + curl example showing how to call it.

## Out of scope (for now)

- **Analytics** (click tracking, stats). It was in the original premise but is intentionally
  not in this design. If added later, do it via an async event stream off the Read Service so
  it never touches the < 100 ms redirect path — but do not build it unless I ask.
- User accounts / auth beyond a `created_by` field. Custom domains.

## Things to ASK me before assuming

- Whether to switch any stack default above.
- Whether to implement the Global Counter as naive single-increment or range allocation
  (default: start naive, then refactor to range allocation).
- Whether to add any optional feature (analytics, accounts) currently marked out of scope.
- Before adding any new external dependency, broker, or component not shown in the architecture.