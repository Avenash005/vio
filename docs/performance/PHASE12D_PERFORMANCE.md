# Phase 12D — Performance Optimization

## Summary

This phase targeted two measured costs: synchronous SQLite calls were running
inside the application's async event loop, and every dashboard route was part of
the initial JavaScript bundle. SQLite work now runs on one dedicated thread and
event loop per CommandSpaceStore instance. Secondary dashboard pages are loaded
on navigation. SSE event bursts trigger one query invalidation pass per 50 ms
batch instead of five invalidation requests for every event.

No schema, migration, database content, or dependency changes were made.

## Baseline and method

Measurements were taken on the existing checkout before implementation and
repeated with the same synthetic workload afterward. Timing is local and
indicative, not a production load test.

Run the storage benchmark from the repository root:

    .\.venv\Scripts\python.exe backend\scripts\benchmark_storage.py

It creates a temporary database under the repository root, initializes the
existing migrations, inserts 400 sequential and 200 concurrent synthetic
messages, measures one bulk read and records how long a callback queued on the
application event loop waits while the sequential writes run. The temporary
directory is removed automatically. It uses no providers or external services.

Baseline storage run:

| Metric | Before |
| --- | ---: |
| Store initialization, including migrations/default records | 69.33 ms |
| Sequential message write p50 / p95 | 0.871 / 1.050 ms |
| Application-loop callback scheduling delay during 400 writes | 359.0 ms |
| 200 concurrent writes, elapsed | 185.83 ms |
| Read 600 messages | 4.44 ms |
| Messages read / ordering preserved | 600 / yes |

The original frontend build reported one 734.05 kB minified JavaScript chunk
(206.92 kB gzip). As all route modules were statically imported by App.tsx, that
entire chunk was required for the initial route.

Application startup was not benchmarked end to end. The app lifespan starts a
provider health monitor, so running the normal service solely for a timing
measurement risked contacting configured providers. The storage initialization
number above is measured directly and is not represented as full backend startup
time.

## SQLite execution and lifecycle

CommandSpaceStore now owns an SQLite worker thread with a persistent event loop.
The connection is created, migrated, used, and closed on that thread with
SQLite's default same-thread enforcement. Public async store methods are
dispatched to that loop; their existing asyncio.Lock, SQL statements,
transactions, row conversion, and migration logic remain in their original
order. Existing WAL, foreign-key, busy-timeout, permissions, persistence, and
schema behavior remain unchanged.

The API lifespan awaits CommandSpaceStore.aclose(). The synchronous close()
remains available for existing callers, and a finalizer closes the worker if a
store is abandoned. A cancelled caller stops waiting, but SQLite work already in
progress is allowed to finish its transaction; this avoids leaving a transaction
half-applied. Rejected calls after close raise RuntimeError.

The regression test installs a temporary SQLite trigger that blocks on a
threading event. It verifies that an application-loop callback runs while the
database thread is held, concurrent writes remain unique and complete, and a
cancelled caller does not interrupt a transaction already in progress. The test
also verifies the connection is confined to the worker thread. Persistence
across a separately opened connection remains covered by command-space tests.

## After measurements

Three post-change benchmark runs produced the following representative medians
(the 68–94 ms initialization range includes ordinary local timing variation):

| Metric | Before | After (median) | Change |
| --- | ---: | ---: | ---: |
| Store initialization | 69.33 ms | 68.42 ms | approximately unchanged |
| Sequential write p50 | 0.871 ms | 1.044 ms | 20% higher |
| Sequential write p95 | 1.050 ms | 1.458 ms | 39% higher |
| Event-loop callback delay during writes | 359.0 ms | below 0.001 ms at displayed precision | substantially lower |
| 200 concurrent writes | 185.83 ms | 198.24 ms | 6.7% higher |
| Read 600 messages | 4.44 ms | 3.65 ms | 18% lower |
| Messages read / ordering preserved | 600 / yes | 600 / yes | preserved |

The worker adds per-operation dispatch overhead and does not make SQLite itself
faster. The measured benefit is isolating database latency from the application
event loop. The synthetic 400-write sequence previously prevented the queued
application callback from running for about 359 ms; it now runs while the DB
thread is busy. This is an explicit latency tradeoff, not a claim of higher
write throughput.

## SSE and query invalidation

The dashboard has one useOrchestratorStream subscription in its persistent
layout. It retains the same credentialed EventSource, reconnect backoff, auth
status check, logout/expiry handling, and cleanup. Non-snapshot events now
schedule one invalidation pass after 50 ms; additional events in that window are
coalesced. The pass still invalidates the same orchestrator, agents, command,
tools, and models query prefixes, preserving existing stale-data behavior while
limiting repeated work during event bursts. Pending timers are cleared when the
stream hook unmounts. Existing polling remains as a fallback.

Frontend tests verify a 30-event burst causes five invalidations total (one per
query prefix), not 150, that the batch runs within the configured window,
snapshot events do not invalidate, and unmount clears pending work.

## Frontend bundle and initial route

The default Command Space route remains eager. Overview, Agents, Tasks, Models,
GitHub, Tools, and Settings are loaded with route-level dynamic imports behind a
loading boundary. Shared chart code is deferred to the routes that use it.
Existing dashboard routing tests passed.

| Bundle metric | Before | After |
| --- | ---: | ---: |
| Largest minified JS chunk | 734.05 kB | 395.81 kB |
| Total minified JS across chunks | 734.05 kB | 736.88 kB |
| Total JS gzip, summed from build output | 206.92 kB | 215.71 kB |
| Initial-route JavaScript | 734.05 kB | 269.65 kB |
| Initial-route JS gzip | 206.92 kB | 83.31 kB |

The initial-route bundle is the entry chunk referenced by dist/index.html;
route chunks are dynamically imported only when those routes render. Thus the
largest chunk and initial payload both decrease; this is not just an artificial
redistribution to remove a build warning. Total code is approximately unchanged
and gzip total grows slightly due to split-chunk overhead. CSS remains 20.53 kB
(4.54 kB gzip).

## Scheduler and resource review

The scheduler's default concurrency remains five slots (configuration permits
one through 32). Existing tests cover the five-slot limit, cancellation,
dependencies, retries, and slot cleanup; this phase does not raise limits or
change dispatch policy. FastAPI lifespan shutdown stops the provider monitor,
stops the scheduler, closes provider clients, and now asynchronously closes the
SQLite worker. SSE stream generators close their scheduler subscription in a
finally block, and the frontend closes its EventSource and timers on unmount.

No sustained production task queue, provider response, process RSS, or
multi-user SSE load was measured. Those require a representative deployment
workload.

## Verification

- Backend suite: 143 passed (the 141-test baseline plus two storage regression
  tests).
- Frontend suite: 13 passed (the 12-test baseline plus one SSE burst test).
- Production build: succeeded; no >500 kB chunk warning. Largest chunk is
  395.81 kB.
- Existing authentication, MCP network-security, scheduler, and persistence
  tests ran as part of the full backend suite.
- No live providers or external services were contacted.

Warnings remaining: Starlette reports that its current TestClient/httpx
integration is deprecated; React Router emits future-version warnings in
frontend tests. No dependencies were installed or upgraded.
