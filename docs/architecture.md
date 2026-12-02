# Architecture

`monitor-notify-skeleton` is a reusable framework for applications whose
core loop is:

> fetch data from a source → evaluate each item against criteria → notify
> Discord when the evaluation says yes.

This document describes the runtime architecture: how the process is
laid out, what each component does, and how the parts fit together. It
assumes you have already read the README.

---

## 1. The two axes

Two independent choices describe any deployment.

### 1.1 Operation mode

**Watchlist mode** tracks a specific list of items and notifies on state
changes. A product page whose price drops, a story whose score crosses a
threshold, a listing whose status flips from out-of-stock to in-stock.

**Stream mode** watches a source for new items matching a criterion. A
subreddit whose new posts mention a keyword, an RSS feed with matching
titles, a "recently added" list on an e-commerce site.

Both modes run through the same polling loop. The framework never
branches on mode; the mode is decided by the implementation's adapter
(what `fetch` returns) and evaluator (what to compare). See section 5.

### 1.2 Deployment shape

**Combined:** one process, one SQLite file, no coordination. The
Discord client and the poller run in the same Python process. Best for
local development and small single-host deployments.

**Split:** one Discord container, N monitor containers, one Postgres.
The Discord container owns the bot and the alert consumer; the monitor
containers own the pollers. They coordinate through Postgres, using a
per-source lease so two containers on the same source take turns
rather than competing.

The `SERVICE_ROLE` environment variable selects the shape. `combined`
selects SQLite automatically; `discord` and `monitor` select Postgres.

---

## 2. Process topology

```
                    ┌──────────────────────┐
                    │      Postgres        │
                    │  sources, watches    │
                    │  notifications       │
                    │  leases              │
                    └──────────────────────┘
                              ▲
                              │ private network
                ┌─────────────┼─────────────────┐
                │             │                 │
      ┌─────────┴───────┐  ┌──┴──────────┐  ┌───┴─────────────┐
      │  Discord        │  │ Monitor A    │  │ Monitor B       │
      │  container      │  │              │  │                 │
      │  • bot + cmds   │  │  • poller    │  │  • poller       │
      │  • alert loop   │  │  • lease     │  │  • lease        │
      │  • browser      │  │  • browser   │  │  • browser      │
      │  • /health      │  │  • /health   │  │  • /health      │
      └─────────────────┘  └──────────────┘  └─────────────────┘
          one IP              egress IP A        egress IP B
```

The three containers share nothing except Postgres and the network. Each
has its own browser, its own log ring buffer, its own health sampler.
The Discord container polls nothing; the monitor containers talk to no
Discord API.

A combined deployment collapses this into one process holding the
Discord client, the poller, and the alert consumer, with SQLite
replacing Postgres.

---

## 3. Roles

`main.py` dispatches on `SERVICE_ROLE` to one of three startup flows.

### 3.1 `combined`

1. Builds the database (SQLite by default).
2. Loads the implementation, builds the session manager from its source
   profiles, builds adapters and evaluators.
3. Builds the Discord client, which also builds the notifier and the
   consumer.
4. Builds the polling engine with the same notifier.
5. Starts the polling loop on a daemon thread.
6. Runs the Discord client on the main thread.

Shutdown reverses the order: stop the poller, stop health, stop the
session manager, close the database.

### 3.2 `discord`

Same as `combined` except step 5 is skipped and the database is
Postgres. The Discord client runs, the alert consumer runs, `/report`,
`/health`, and any discovery commands are available, but nothing polls.
The browser exists for command-time lookups (`/search`, `/watch`).

### 3.3 `monitor`

1. Builds the database (Postgres).
2. Loads the implementation, builds the session manager, adapters,
   evaluators.
3. Builds one lease manager per source and starts the lease heartbeat.
4. Builds the polling engine with a `PayloadOnlyNotifier` (payload
   construction only, no Discord delivery).
5. Starts the polling loop.
6. Waits on a shutdown signal.

The monitor container has no Discord client and no discovery commands.
It writes notifications to the queue; the Discord container delivers
them.

---

## 4. The polling cycle

One `engine.poll_once()` call runs one full round.

```
1. Load active watches from the database.
2. Group by source_key.
3. For each source:
   a. Skip if the source has no adapter in this container.
   b. Skip if a lease exists and this container does not hold it.
   c. Call adapter.fetch_many(watches).
   d. For each watch:
      - Get observations for that watch.
      - For each observation:
        - evaluator.evaluate(watch, previous, current)
        - If notify: notifier.build_payload() -> queue.enqueue()
        - Track current as the new previous.
      - Persist latest observation and adapter internal state.
   e. If the source went blocked, release the lease.
4. Log a one-line summary.
```

Sources are processed in parallel up to `POLL_MAX_WORKERS`. Each source
is isolated: an exception while polling source A does not stop source
B. The round never fails as a whole; it reports a count of errors.

### 4.1 The role of `previous`

For every observation, the evaluator receives the watch's
`last_observation` as `previous` and the new observation as `current`.
The framework updates `previous` after each observation in the iterable,
so an adapter that returns multiple observations for one watch presents
them to the evaluator as a chain.

Watchlist adapters usually return exactly one observation per cycle,
so `previous` is the previous cycle's state and `current` is this
cycle's. Stream adapters return many, and `previous` is the previous
item in the batch; the first observation's `previous` is the watch's
last persisted observation.

### 4.2 Persistence after every round

Two values are persisted per watch after each successful round:

- `last_observation` — the last observation returned by the adapter.
  **Only the latest is kept.** No history table exists.
- `internal_state` — the adapter's opaque state. For a stream adapter,
  this holds the last-seen cursor. For a watchlist adapter, it is
  usually empty.

An implementation that needs history writes to its own table from its
evaluator.

---

## 5. Watchlist vs stream

Both modes use the same loop. The differences are entirely in the
adapter and evaluator.

### 5.1 Watchlist mode

- `watch.external_id` is set (e.g. `"B0BSHF7WHW"`).
- `adapter.fetch(watch)` looks up that specific item and returns one
  observation.
- `evaluator.evaluate()` compares `previous` and `current` for a
  transition: price crossed a threshold, stock flipped.
- The discovery module is `WatchlistDiscovery`, providing `/search`
  and `/watch`.

### 5.2 Stream mode

- `watch.query` is set (e.g. `"python"`, `"r/forhire"`).
- `adapter.fetch(watch)` returns new items since the cursor in
  `watch.internal_state`, and updates the cursor in place.
- `evaluator.evaluate()` sees `previous=None` for every new item and
  matches `current` against the watch's criteria.
- The discovery module is `StreamDiscovery`, providing `/create`,
  `/list`, and `/delete`.

### 5.3 Why one loop

The alternative would be separate engines per mode with separate
schedulers, retry logic, and queue writers. Keeping one loop means one
place to debug, one place to instrument, one place to test. A single
boolean would not have saved enough to justify the duplication.

The framework's discovery modules are split so the UI can be tailored
per mode, but the engine does not care which one an implementation
registers.

---

## 6. The lease

Two monitor containers on the same source must not poll
simultaneously. The lease serialises them.

### 6.1 Schema

One row per source in the `leases` table:

| Column | Meaning |
|---|---|
| `group_key` | The source key. Primary key. |
| `holder_id` | A per-process identifier. |
| `acquired_at` | When the current holder acquired it. |
| `renewed_at` | Last renewal. Used to detect an expired lease. |
| `released_at` | When the holder released it. NULL while held. |
| `reason` | Set on release. `waf_block`, `source_blocked`, `shutdown`, etc. |

### 6.2 Acquire / renew

One statement does both:

```sql
INSERT INTO leases (...) VALUES (...)
ON CONFLICT (group_key) DO UPDATE
SET holder_id = EXCLUDED.holder_id, ...
WHERE leases.holder_id = EXCLUDED.holder_id          -- renew
   OR leases.released_at IS NOT NULL                  -- take idle
   OR leases.renewed_at < EXCLUDED.renewed_at - ttl   -- take expired
RETURNING holder_id
```

`RETURNING` tells the caller whether it holds the lease after the call.
Two containers racing to acquire serialise on the row lock; only one
sees `RETURNING` and the other gets zero rows.

### 6.3 Heartbeat

A `LeaseHeartbeat` thread calls `try_acquire_or_renew` on every
managed lease every `LEASE_RENEW_INTERVAL_SECONDS` (default 30s). The
default TTL is 90s, so a missed renewal is harmless; the next
heartbeat catches up.

### 6.4 Startup stagger

Two containers started by the same deploy would race to acquire. The
`LEASE_STARTUP_DELAY_SECONDS` env var defers the first attempt: 0 for
container A, 720 (12 minutes) for container B. During the delay, the
container still exposes `/health` and its health sampler runs; it just
doesn't try to acquire.

### 6.5 Release on block

When a source goes cold — the session manager marks it blocked, or the
adapter raises `SourceBlockedError` — the polling engine calls
`lease.release(reason="source_blocked")`. The peer's heartbeat then
picks it up within one interval. A `LEASE_RELEASE_GRACE_SECONDS` (30s)
window prevents the releasing container from immediately reacquiring.

### 6.6 Why a lease and not just a "primary" flag

A primary flag makes one container special. If it crashes, the flag
either sticks (and nothing polls) or has to be cleared manually. A
lease with a TTL is self-healing: if the holder dies, the peer takes
over once the TTL elapses.

---

## 7. The notification pipeline

Three stages, one queue, one consumer per deployment.

### 7.1 Build

The polling engine's evaluator returns `EvaluationResult(notify=True)`.
The engine calls `notifier.build_payload(watch, observation, reason)`
which returns a JSON-serialisable dict — by convention a Discord-embed
shape. The payload shape is defined once, in
`notifications/payload.py`, so the monitor container that builds it and
the Discord container that delivers it cannot drift.

### 7.2 Queue

The engine writes the payload to the `notifications` table via
`NotificationRepository.enqueue()`. The row records the target channel,
the watch, and the payload.

### 7.3 Claim

The Discord container's consumer runs every
`ALERT_CONSUMER_INTERVAL_SECONDS` (default 2s). It calls
`NotificationRepository.claim_batch()`, which atomically selects up to
`ALERT_CONSUMER_BATCH_SIZE` undelivered rows, marks them claimed, and
returns them.

The claim is time-bounded: a row claimed more than
`ALERT_CLAIM_TIMEOUT_SECONDS` (default 60s) ago becomes claimable again
by another consumer. This makes the consumer safe under a rolling
redeploy and under a crash between claim and deliver.

### 7.4 Deliver

The consumer calls `notifier.deliver(notification)` for each claimed
row. The default `DiscordNotifier` renders the payload as an embed and
sends it to the recorded channel. On success, `mark_delivered`. On
failure, `release_claim` so the next iteration retries.

### 7.5 Delivery preference

The stated project-wide preference is **double delivery over missed
delivery**. If a crash occurs after Discord accepted the send but before
`mark_delivered` committed, the notification is delivered again on the
next cycle. The claim timeout bounds how often that can happen, but
does not eliminate it.

---

## 8. Health

Every container exposes two HTTP routes on `HEALTH_PORT` (default 8081):

- `GET /health` — 200 when the browser loop's heartbeat is fresh, 503
  when it is stale. Railway's per-service healthcheck points here.
- `GET /report/health` — the container's `HealthSample` list, its
  `SERVICE_ROLE`, and its container id, as JSON. Consumed by the
  Discord container's `/report` command over the private network.

### 8.1 HealthSample

A sample captures the browser snapshot at one moment: warm sources,
blocked sources, WAF probe state, browser generation, heartbeat age.
The sample's `state` property reduces this to one of:

- `healthy` — loop alive, no source blocked.
- `source-blocked` — loop alive, at least one source is currently
  blocked. This is not a container failure.
- `loop-stalled` — the browser loop's heartbeat has not advanced past
  the watchdog threshold.
- `unreachable` — the sampler could not read the snapshot.

The distinction between `healthy` and `source-blocked` matters:
`/health` reports 200 in both cases, because the container is fine. Only
the coverage metric in the aggregate cares about source-level blocks.

### 8.2 The aggregator

`build_fleet_health_report()` (in `observability/reporting.py`) fetches
`/report/health` from every URL in `MONITOR_PEER_URLS` in parallel,
merges the samples by timestamp, and produces:

- A per-container duty-cycle section (uptime, window statistics,
  recent events) for each container including the local one.
- A fleet aggregate section bucketed by sampler interval, computing
  `at least one healthy`, `all reporting healthy`, and `all reporting
  blocked`.

### 8.3 Role filtering

Non-polling containers are excluded from the fleet aggregate. A
`discord` container never talks to a source, so its health samples
always read `healthy`; including it would trivially satisfy "at least
one healthy" in every bucket and make the metric meaningless. The
aggregator filters on `SERVICE_ROLE` and only counts containers whose
role is `monitor` or `combined`. Non-polling containers still appear in
the per-container section for their own health.

---

## 9. Observability

Three independent streams, each with a distinct purpose:

**Log ring buffer** (`observability/log_buffer.py`) — installed on the
root logger by `logging_config._configure()`. Keeps the last 20,000
formatted log lines in memory. Consumed by `/report logs`.

**Source call audit** (`observability/call_audit.py`) — one JSONL file
per source per day, recording every outbound call the browser makes:
status, URL, headers (redacted), sizes, timing. Written at runtime;
read by operators or external tools when needed.

**Source diagnostics** (`browser/diagnostics.py`) — one JSONL file per
source per day, recording browser and WAF events: block detection,
recovery pipeline stages, page crashes, profile resets. Written at
runtime; used to debug recovery behaviour over long time windows.

None of these touch the database. They are append-only text streams
designed to survive a crash and be readable without a running process.

---

## 10. Persistence

Two backends, one repository interface. See
`monitor_notify/core/persistence/base.py` for the interface, and the two
implementations for the details.

The Postgres backend uses `SELECT ... FOR UPDATE SKIP LOCKED` for
notification claims and the acquire-or-renew CTE for leases. The SQLite
backend uses a single connection guarded by an RLock and has no lease
repository — combined mode has one writer.

The repository interface hides both differences. The polling engine and
the notification consumer never branch on backend.

---

## 11. Implementation package

An implementation under `implementations/<name>/` exposes three
required functions and one optional function:

```python
def build_sources() -> list[SourceProfile]: ...
def build_adapters(session_manager) -> dict[str, BaseAdapter]: ...
def build_evaluators() -> dict[str, BaseEvaluator]: ...
def build_discovery_modules(*, database, adapters) -> list[BaseDiscovery]: ...
```

The loader in `core/implementation.py` imports the package by name,
validates that the required functions exist and are callable, and hands
the results to `main.py`. There is no registration step beyond having
these functions at module level.

See `docs/writing_an_adapter.md` and `docs/writing_an_evaluator.md` for
what goes into the two files that carry almost all the implementation's
logic.

---

## 12. What the framework does not do

- It does not store observation history.
- It does not rate-limit per source. An implementation that talks to a
  rate-limited API enforces that in its adapter.
- It does not retry a failed fetch beyond the current round. A watch
  whose fetch fails is retried on the next cycle; no per-watch backoff
  exists.
- It does not authenticate to sources. An implementation that needs
  credentials reads them from its own config and uses the session
  manager to establish a session.
- It does not ship with a UI beyond the Discord commands.