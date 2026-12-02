# monitor-notify-skeleton

A reusable base repository for applications whose core loop is:

> fetch data from a source → evaluate each item against criteria → notify Discord when the evaluation says yes.

Fork the repo, write two files (`adapter.py` and `evaluator.py`), and
you get a working monitor-and-notify service with the infrastructure
already solved: browser identity, WAF recovery, database coordination,
multi-container scaling via leases, health reporting, log aggregation,
and Discord command scaffolding.

Built by extracting the reusable parts of a production Pokémon TCG
availability monitor that ran continuously for months, recovering from
PerimeterX blocks and coordinating two containers on separate egress
IPs.

---

## Two modes

**Watchlist mode** tracks a specific list of items and notifies on
state changes. A product whose price drops below a threshold, a story
whose score crosses a number, a listing whose status flips from
out-of-stock to in-stock.

**Stream mode** watches a source for new items matching a criterion. A
subreddit whose new posts mention a keyword, an RSS feed with matching
titles, a "recently added" list on a commerce site.

Both modes run through the same polling loop. The mode is decided
entirely by the implementation's adapter (what `fetch` returns) and
evaluator (what to compare). The framework never branches on mode.

The two reference implementations under `implementations/` demonstrate
each: `_template_watchlist` monitors specific Hacker News stories for
score crossings, and `_template_stream` monitors the HN new-stories
feed for keyword matches. Both are ~200 lines of implementation code
against a full framework.

---

## Three deployment shapes

Selected by `SERVICE_ROLE`:

| Role | Runs | Database | Use case |
|---|---|---|---|
| `combined` | Discord + poller in one process | SQLite | Local development, single-host, small deployments |
| `discord` | Discord only | Postgres | The one container that talks to Discord |
| `monitor` | Poller only | Postgres | One or more per source, coordinate via lease |

A `discord` + N `monitor` deployment is the production shape. The
monitor containers coordinate on which one is polling a source at any
given moment via a database lease, and hand off when a source goes
blocked. This is what makes it possible to run two containers on the
same source from different egress IPs, so an IP-level block on one does
not stop monitoring.

A `docker-compose.yml` at the repo root brings up the full shape
locally: Postgres, one Discord container, and two monitor containers
phase-shifted twelve minutes apart.

---

## Quick start

```bash
git clone <this repo> my-monitor
cd my-monitor
cp .env.example .env
# Edit .env: set DISCORD_TOKEN, leave IMPLEMENTATION=_template_watchlist
docker compose up
```

Then in Discord:

```
/search python          # opens a paginated search view
/watch 12345            # watch HN story 12345 directly
/show_watchlist         # list active watches
/health                 # brief inline summary of every container
/report                 # attaches logs.txt and health.txt
```

The monitor containers' logs show lease acquisition and release as
they take turns. The Discord container's log shows the alert consumer
claiming and delivering notifications.

---

## Building a new implementation

A new implementation is a package under `implementations/<name>/` that
exports four functions:

```python
# implementations/<name>/__init__.py

def build_sources() -> list[SourceProfile]:
    """Declare the sources this implementation talks to."""

def build_adapters(session_manager) -> dict[str, BaseAdapter]:
    """Construct one adapter per source. Return {source_key: adapter}."""

def build_evaluators() -> dict[str, BaseEvaluator]:
    """Construct one evaluator per source. Return {source_key: evaluator}."""

def build_discovery_modules(*, database, adapters) -> list[BaseDiscovery]:
    """Optional. Return the Discord command modules for this implementation.
    Omit this function entirely if the implementation has no /search UI."""
```

Everything else is provided. Copy either reference template as a
starting point:

```bash
cp -r implementations/_template_watchlist implementations/my_monitor
# Rewrite adapter.py, evaluator.py, discovery.py, config.py
IMPLEMENTATION=my_monitor docker compose up
```

The two files that carry almost all the logic are `adapter.py` (what
to fetch) and `evaluator.py` (whether to notify). Their interfaces are
documented in:

- [`docs/writing_an_adapter.md`](docs/writing_an_adapter.md)
- [`docs/writing_an_evaluator.md`](docs/writing_an_evaluator.md)

For the full runtime picture — polling cycle, lease protocol,
notification pipeline, health aggregation — see
[`docs/architecture.md`](docs/architecture.md).

---

## Repository layout

```
monitor_notify/                  framework (never edited per implementation)
  core/
    interfaces/                  BaseAdapter, BaseEvaluator, BaseNotifier, BaseDiscovery
    browser/                     shared Playwright session manager, http compat, diagnostics
    persistence/                 repository interface, Postgres + SQLite backends, migrations
    polling/                     polling engine, lease manager, loop runner
    notifications/               payload shape, Discord notifier, delivery consumer
    discord_bot/                 client factory, events, core commands
    discovery/                   watchlist and stream command modules
    observability/               health endpoint, sampler, aggregator, log analysis, reporting
    subscriptions/               optional premium/Stripe module
    config.py                    framework env vars, validated at import
    models.py                    Item, Observation, Watch, Notification, Lease
    runtime.py                   process-wide singletons

implementations/                 one folder per application
  _template_watchlist/           reference: watch specific HN stories for score crossings
  _template_stream/              reference: monitor HN new-stories feed for keywords

services/                        per-role Dockerfiles and railway.toml
  discord/
  monitor/

docs/
  architecture.md                full runtime picture
  writing_an_adapter.md          adapter interface and patterns
  writing_an_evaluator.md        evaluator interface and patterns

main.py                          role dispatcher
docker-compose.yml               local four-container topology
.env.example                     env var reference
```

---

## What's in the framework

**Shared browser identity.** One persistent Playwright context per
container, shared across all sources. Per-source behaviour (WAF block
statuses, probe URLs, session cookie requirements, sensor refresh
interval) is declared in a `SourceProfile`; the manager reads
everything from the profile and has no source-specific knowledge.

**Staged WAF recovery.** Cooldown, probes, soft recovery, profile
reset. Automatic on any source whose profile declares hard block
statuses. Every Playwright await is bounded so a crashed renderer
cannot stall the browser loop.

**Thread-based watchdog.** Monitors the browser loop's heartbeat
independently of the loop and kills the process after two consecutive
stall episodes so the container manager restarts it. This eliminates
the "silent death" failure mode where a wedged loop blocks every
caller without a log line.

**Multi-container coordination.** Per-source database lease with TTL
and heartbeat. Two monitor containers on the same source take turns;
on a source block, the holder releases and the peer picks up. Startup
stagger avoids deploy-time races.

**Notification queue with crash-safe claiming.** The polling engine
writes notifications; the Discord container claims and delivers them.
The claim has a timeout so a crashed consumer does not strand its
rows. Double delivery is preferred to missed delivery.

**Health observability.** Every container exposes `/health` for
Railway's rollout gate and `/report/health` for cross-container
aggregation. The `/report` Discord command merges the fleet's health
into a single duty-cycle report; non-polling containers are excluded
from the aggregate so the metric is meaningful.

**Optional premium/Stripe.** A complete subscriptions module behind
`ENABLE_SUBSCRIPTIONS`. When disabled, the Stripe SDK is never
imported.

---

## Running the framework

**Locally with the templates:**

```bash
docker compose up
```

**Against a real deployment target (Railway):**

Two services, one per role:

```
Service "discord":
  rootDirectory:   .
  dockerfilePath:  services/discord/Dockerfile
  healthcheckPath: /health
  env:             SERVICE_ROLE=discord, IMPLEMENTATION=<name>,
                   DATABASE_URL=${{ Postgres.DATABASE_URL }},
                   DISCORD_TOKEN=..., MONITOR_PEER_URLS=...

Service "monitor-a":
  rootDirectory:   .
  dockerfilePath:  services/monitor/Dockerfile
  healthcheckPath: /health
  env:             SERVICE_ROLE=monitor, IMPLEMENTATION=<name>,
                   DATABASE_URL=${{ Postgres.DATABASE_URL }},
                   LEASE_STARTUP_DELAY_SECONDS=0

Service "monitor-b":
  ... same as monitor-a, LEASE_STARTUP_DELAY_SECONDS=720
```

Railway's private network connects the services; the `MONITOR_PEER_URLS`
env var on the Discord service points at the monitor services' internal
URLs.

---

## Environment variables

See `.env.example` for the full list. The essential ones:

| Variable | Purpose |
|---|---|
| `SERVICE_ROLE` | `combined`, `discord`, or `monitor` |
| `IMPLEMENTATION` | The package name under `implementations/` |
| `DISCORD_TOKEN` | Required for `combined` and `discord` |
| `DATABASE_BACKEND` | `sqlite` or `postgres`; defaults by role |
| `DATABASE_URL` | Required for Postgres |
| `MONITOR_PEER_URLS` | Comma-separated monitor URLs for health aggregation |
| `POLL_INTERVAL_SECONDS` | Polling cycle interval |
| `LOG_LEVEL` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `ENABLE_SUBSCRIPTIONS` | `1` to enable the Stripe module |

Every variable is documented and defaults are safe. The framework
validates its configuration at import time and refuses to start with a
combination that cannot work (missing `DATABASE_URL` on Postgres,
missing `DISCORD_TOKEN` on Discord roles, missing Stripe keys when
subscriptions are enabled).

---

## Testing the framework

The two reference templates are runnable end to end and exercise the
whole framework. `docker compose up` and then:

```
/search python
```

opens the search view; the HN Algolia results are paginated with a
Watch button on each row. Clicking Watch opens the score-threshold
modal, saves the watch, and reloads the view with the button now saying
Unwatch.

```
/create python            # in the stream template
```

creates a stream watch that will notify on any new HN story whose title
contains "python". The monitor containers poll the new-stories feed at
their configured interval.

```
/health                   # every container's current state
/report                   # logs.txt and health.txt as attachments
```

The health report shows the fleet aggregate. With two monitors and the
lease doing its job, `at least one healthy` should be near 100%.

---

## Design notes

**API-first, never HTML-parse.** All adapters talk to source APIs.
HTML parsing is a last resort.

**Shared browser, per-source profiles.** One browser identity per
container. Per-source tuning lives in the profile, not in the manager.
Adding a source means declaring a profile, not editing the framework.

**Fail gracefully.** Adapters return empty iterables on failure;
individual source errors never crash the round. Recovery attempts are
rate-limited and backed off.

**Bound every await on a shared resource.** Every Playwright call in
the renderer path has a timeout. A wedged call surfaces as an error
rather than a silent hang.

**Structured diagnostics.** Log ring buffer for the current run,
append-only JSONL for long-horizon analysis, health samples for
duty-cycle reporting. No database writes for any of it.

**Two backends, one interface.** Postgres for the split architecture,
SQLite for combined. The repository interface hides the difference.

---

## License

MIT. See `LICENSE`.