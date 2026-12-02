# Writing an adapter

An adapter is the framework's only knowledge of a source. It is where
you write the code that knows how to talk to a specific website or API.

The framework ships two reference adapters, both against Hacker News:
`implementations/_template_watchlist/adapter.py` (single-item lookup)
and `implementations/_template_stream/adapter.py` (feed with a cursor).
Read those alongside this document.

---

## 1. The interface

Subclass `monitor_notify.core.interfaces.adapter.BaseAdapter`.

```python
class BaseAdapter(ABC):
    source_key: str = ""

    def __init__(self, session_manager): ...

    @abstractmethod
    def fetch(self, watch: Watch) -> Iterable[Observation]: ...

    def fetch_many(
        self, watches: list[Watch],
    ) -> dict[int, Iterable[Observation]]:
        return {w.id: self.fetch(w) for w in watches if w.id is not None}

    def search(self, query: str) -> Optional[List[SearchResult]]:
        return None

    def supports_search(self) -> bool:
        return False
```

You implement `fetch` (required), and override `fetch_many` and `search`
when the source supports them.

---

## 2. `fetch` — the required method

`fetch(watch)` returns an iterable of `Observation` objects, or an empty
iterable if nothing was found. It runs in a worker thread; it is
synchronous.

### 2.1 Watchlist mode

The watch has `external_id` set. Look up that item, return a list with
one `Observation`:

```python
def fetch(self, watch: Watch) -> Iterable[Observation]:
    if not watch.external_id:
        return []
    payload = self._get_json(f"{ITEM_URL}/{watch.external_id}")
    if payload is None:
        return []
    return [Observation(
        item=Item(
            external_id=watch.external_id,
            title=payload.get("name"),
            url=payload.get("url"),
            image_url=payload.get("image"),
            data={"price": payload["price"], "stock": payload["stock"]},
        ),
        observed_at=int(time.time() * 1000),
    )]
```

If the item has disappeared from the source, return an empty iterable.
The framework will not update `last_observation`, so the watch keeps its
last known state. Do not fabricate an observation for a missing item.

### 2.2 Stream mode

The watch has `query` set. Return only items you have not seen before,
and update the cursor in `watch.internal_state` in place:

```python
def fetch(self, watch: Watch) -> Iterable[Observation]:
    seen_ids = list(watch.internal_state.get("seen_ids") or [])
    seen_set = set(seen_ids)

    entries = self._fetch_recent_entries(watch.query)
    new_entries = [e for e in entries if e["id"] not in seen_set]

    observations = [self._to_observation(e) for e in new_entries]
    merged = list(dict.fromkeys(seen_ids + [e["id"] for e in new_entries]))
    watch.internal_state["seen_ids"] = merged[-MAX_SEEN_IDS:]
    return observations
```

The framework persists `internal_state` after the round, so a restart
resumes from the cursor.

### 2.3 Choosing what goes in `item.data`

`data` is the dict your evaluator will read. It should hold only what is
useful for the evaluation and for the notification. Two rules:

- Keep it JSON-serialisable. No datetimes, no custom objects. Use Unix
  milliseconds for timestamps.
- Prefer scalar values. The Discord notifier renders `data` as embed
  fields; nested dicts and long strings make ugly embeds.

### 2.4 Error handling

Three exception types carry meaning to the framework:

- `SourceBlockedError` — the source actively refused the request
  (WAF challenge, rate limit, auth failure). The polling engine
  releases the source's lease so a peer on a different IP can take over.
- `SourceUnavailableError` — the source is temporarily unreachable
  (timeout, DNS, 5xx). No lease release; the next round retries.
- `AdapterError` — anything else where the response was not usable
  (unexpected shape, missing fields). No lease release; the next round
  retries.

Any other exception propagates up as an error for the round; the
watch is skipped. Do not swallow exceptions; the framework's logging
depends on them.

---

## 3. `fetch_many` — batching

If the source supports looking up multiple items in one request — a
batched API, a GraphQL multi-node query, a search endpoint that accepts
a list of IDs — override `fetch_many`:

```python
def fetch_many(self, watches):
    ids = [w.external_id for w in watches if w.external_id]
    products_by_id = self._batched_lookup(ids)  # one request
    return {
        w.id: ([self._to_observation(products_by_id[w.external_id])]
               if w.external_id in products_by_id else [])
        for w in watches
        if w.id is not None
    }
```

The default calls `fetch` once per watch. That is fine when the source
is already request-per-item; it is expensive when the source has a
batch endpoint. If in doubt, start with the default and measure.

---

## 4. `search` — for the discovery UI

If your source supports browsing or search and you want to offer a
`/search` command, implement `search(query)` and return `True` from
`supports_search()`:

```python
def supports_search(self) -> bool:
    return True

def search(self, query: str) -> Optional[List[SearchResult]]:
    query = query.strip()
    if not query:
        return []
    payload = self._get_json(f"{SEARCH_URL}?q={urlencode(query)}")
    return [
        SearchResult(
            external_id=str(hit["id"]),
            title=hit.get("name") or str(hit["id"]),
            url=hit.get("url"),
            image_url=hit.get("image"),
            data={"price": hit.get("price")},
        )
        for hit in payload.get("results", [])
    ]
```

`SearchResult` is defined in `core/interfaces/discovery.py`. It carries
the same fields as `Item` except for `observed_at`. The discovery UI
uses `external_id` to determine whether a result is already watched.

Return `None` if search failed. Return an empty list if the query
returned nothing. The framework treats these differently in the UI.

---

## 5. The session manager

The adapter receives a `BrowserSessionManager` at construction. Use it
to make requests. It handles cookie persistence, TLS fingerprinting,
and WAF recovery so you don't have to.

### 5.1 When to use which method

**Plain HTTPS, no session required** — use `urllib` (the standard
library). HN's public API, a public RSS feed, a static JSON file. There
is no reason to route external network calls through a browser session.

**Plain HTTPS, session required** — use the `CompatSession` facade
shipped by the framework. It has a requests-like interface and
preserves cookies across calls:

```python
from monitor_notify.core.browser.http_compat import CompatSession

class MyAdapter(BaseAdapter):
    def __init__(self, session_manager):
        super().__init__(session_manager)
        self.session = CompatSession(session_manager)

    def _get(self, url, **kwargs):
        response = self.session.get(url, timeout=10, **kwargs)
        response.raise_for_status()
        return response.json()
```

**Endpoint requires a real browser context** — some sources check for a
`document.cookie`-derived token, a fingerprint header, or a
page-origin `fetch` signature. Use `session_manager.fetch_from_page()`:

```python
def _fetch_via_page(self, url, method="GET", body=None):
    result = self.session_manager.fetch_from_page(
        self.source_key, url, method=method, body=body,
    )
    if result is None or not result.get("ok"):
        raise SourceUnavailableError(f"fetch_from_page failed for {url}")
    return json.loads(result["text"])
```

`fetch_from_page` runs an actual `fetch()` inside a real page loaded
from the source. It is slower and heavier than `CompatSession` but
survives checks that plain HTTPS does not.

### 5.2 Getting cookies

Some adapters need to read a specific cookie to build a request. Use
`session_manager.get_cookie_value(domain_substring, name)`. It returns
None if the cookie is missing, and triggers a session bootstrap if
needed.

### 5.3 Requesting a session reset

If you detect a WAF block and want to force a session repair, call
`session_manager.request_resync(self.source_key, force=True,
clear_state=True)`. The session manager will clear the source's cookies
and origin storage and reload a real page. The framework's WAF pipeline
handles the common cases; call this only if your adapter has
source-specific knowledge that the pipeline does not.

---

## 6. The `SourceProfile`

An adapter declares its source through a `SourceProfile` in the
implementation's `build_sources()`:

```python
from monitor_notify.core.browser.session_manager import SourceProfile

def build_sources():
    return [SourceProfile(
        key="my_source",
        start_url="https://my-source.example.com/",
        display_name="My Source",
        # Optional per-source tuning:
        required_session_cookies=("session",),
        sensor_refresh_interval_seconds=90.0,
        waf_block_statuses=frozenset({401, 403, 429, 435}),
        hard_block_statuses=frozenset({435}),
        probe_url_patterns=(re.compile(r"my-source\.example\.com/api/"),),
        serialize_requests=True,
    )]
```

The defaults are for a plain source with no WAF. Add fields only when
the source needs them. See `core/browser/session_manager.py` for the
full field list and what each one controls.

---

## 7. Best practices

**Keep the adapter synchronous.** The framework runs it in a thread
pool. Async inside an adapter is possible but adds complexity; only do
it if the source has an async client that is meaningfully faster.

**Do not store state on the adapter instance.** The adapter is shared
across threads. Per-watch state belongs in `watch.internal_state`.

**Log at DEBUG for routine events, INFO for milestones, WARNING for
failures.** The log ring buffer is bounded; a chatty adapter reduces
how much history is available for `/report`.

**Return quickly.** A fetch that takes more than a few seconds holds up
its source's lease and delays the round. Set explicit timeouts on every
network call.

**Test with the live harness before wiring into the full framework.**
The two templates are complete and can be run with
`docker compose up` in the repository root.

---

## 8. A full example

See `implementations/_template_watchlist/adapter.py` for a complete,
working adapter against the Hacker News Firebase API. It demonstrates:

- A synchronous HTTP client using `urllib`.
- `fetch` in watchlist mode (single item lookup).
- `search` using the Algolia HN API.
- Returning `SearchResult` objects for the discovery UI.
- No session manager use (HN has no session requirements).

For a stream-mode example, see
`implementations/_template_stream/adapter.py`. It demonstrates the
cursor pattern in `watch.internal_state` and the first-run
initialisation (record the current top of the feed as seen, so
pre-existing items do not notify).