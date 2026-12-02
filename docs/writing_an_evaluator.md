# Writing an evaluator

An evaluator decides, for one observation, whether the framework should
queue a notification. It is the second of the two files an
implementation writes; the first is the adapter.

The framework ships two reference evaluators, one per mode:
`implementations/_template_watchlist/evaluator.py` (state transition on
a score) and `implementations/_template_stream/evaluator.py` (keyword
match). Read those alongside this document.

---

## 1. The interface

Subclass `monitor_notify.core.interfaces.evaluator.BaseEvaluator`.

```python
class BaseEvaluator(ABC):
    source_key: str = ""

    @abstractmethod
    def evaluate(
        self,
        watch: Watch,
        previous: Optional[Observation],
        current: Observation,
    ) -> EvaluationResult: ...
```

You implement `evaluate`. It runs in a worker thread; it is synchronous.

`EvaluationResult` has three fields:

```python
@dataclass
class EvaluationResult:
    notify: bool
    reason: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)
```

`reason`, when set, becomes the notification's description text. `extra`
is passed through to a custom notifier if one is used; the default
Discord notifier ignores it.

---

## 2. `previous` and `current`

The framework calls `evaluate` for every observation the adapter
returned, in order. `previous` starts as the watch's `last_observation`
from the database, and is updated after each call to be the observation
just evaluated.

**Watchlist mode.** The adapter returns one observation per cycle. So
`previous` is the previous cycle's state, and `current` is this
cycle's. On the very first cycle after a watch is created,
`previous` is None.

**Stream mode.** The adapter returns many new items per cycle. For the
first item, `previous` is the watch's last persisted observation (often
None). For subsequent items, `previous` is the previous item in the
batch. In practice, stream evaluators only look at `current`.

---

## 3. Watchlist evaluators: transition on change

The canonical shape:

```python
class PriceDropEvaluator(BaseEvaluator):
    source_key = "my_source"

    def evaluate(self, watch, previous, current):
        threshold = float(watch.watch_config.get("max_price", 100.0))
        current_price = current.item.data.get("price")
        if current_price is None:
            return EvaluationResult(notify=False)

        previous_price = (
            previous.item.data.get("price") if previous else None
        )

        # Fire only on the transition. If the price was already below
        # threshold, no notification this cycle.
        if current_price <= threshold and (
            previous_price is None or previous_price > threshold
        ):
            return EvaluationResult(
                notify=True,
                reason=(
                    f"Price dropped to ${current_price:.2f} "
                    f"(threshold ${threshold:.2f})"
                ),
            )
        return EvaluationResult(notify=False)
```

The essential property: check the *transition*, not the *state*. If the
condition is already true, do nothing. Every cycle where the price is
below threshold and the previous cycle was also below threshold would
otherwise fire a duplicate notification.

For conditions that are not numeric thresholds — "the status flipped
from out_of_stock to in_stock", "the title changed", "the score crossed
an integer boundary" — the same transition pattern applies: compute a
boolean for both `previous` and `current`, and notify when the boolean
changes from False to True.

### 3.1 Handling the first observation

When `previous is None`, the evaluator is seeing this watch for the
first time (or the first time since a long failure). The framework
does not suppress the first observation; the adapter does, if it
needs to. For a watchlist adapter that fetches the item's current
state, the first observation is the baseline, and notifying on it
usually is not what you want.

Two options:

- **Notify on the first observation.** If the watch was created
  specifically to be alerted the first time the condition is true,
  this is correct.
- **Suppress the first observation.** If the watch was created to
  monitor a transition, treat the first observation as the baseline.

Both are legitimate. If you suppress, do it in the adapter by returning
an empty iterable on the first cycle, or in the evaluator by returning
`EvaluationResult(notify=False)` when `previous is None`.

### 3.2 Config-driven thresholds

`watch.watch_config` is what the discovery module asked the user for at
watch creation. For a price threshold, the modal collected a number.
For a status filter, the modal collected a set of acceptable statuses.
Always read the config with a sensible default:

```python
threshold = float(watch.watch_config.get("max_price", 100.0))
```

The default matters for two cases: a watch created via `/watch` (no
modal), and a watch whose config was written by an older version of the
modal. Always handling a missing key gracefully means the evaluator
does not crash on an old row.

---

## 4. Stream evaluators: match on criterion

The canonical shape:

```python
class KeywordMatchEvaluator(BaseEvaluator):
    source_key = "my_source"

    def evaluate(self, watch, previous, current):
        keywords = [
            str(k).strip().lower()
            for k in watch.watch_config.get("keywords", [])
            if str(k).strip()
        ]
        title = (current.item.title or "").lower()
        matched = [kw for kw in keywords if kw in title]
        if not matched:
            return EvaluationResult(notify=False)
        return EvaluationResult(
            notify=True,
            reason=f"Matched: {', '.join(matched)}",
        )
```

Every item the adapter returned is new. `previous` is irrelevant.
`current` carries the item's fields.

### 4.1 Non-trivial criteria

A keyword match is the easy case. Anything computable from the
observation works the same way. Two examples:

**Numeric threshold on a stream.** A listing feed whose items have
prices. Match when `current.item.data["price"] <= threshold`.

**Set membership.** An RSS feed whose items have categories. Match when
the item's category is in the watch's `acceptable_categories`.

### 4.2 LLM-backed evaluation

The framework does not ship an LLM client. An evaluator that calls an
LLM is an implementation pattern: the evaluator is synchronous, so it
either uses a synchronous client (the `openai` package, `anthropic`
package, or a `requests` call against the API), or it runs its own
event loop internally.

Two rules of thumb:

- **Cache aggressively.** Same post evaluated twice (because the
  framework re-evaluates it, or because two watches match it) should
  not cost two calls. Use a small in-memory dict keyed by the item's
  `external_id`, with a bound.
- **Return quickly.** A slow evaluator holds up the whole source's
  round. Set an explicit timeout on the LLM call. If it times out,
  return `EvaluationResult(notify=False)` and let the next cycle
  retry; do not propagate an exception, or the round reports an error.

A simple example for a "job posting" criterion:

```python
class JobPostingEvaluator(BaseEvaluator):
    source_key = "reddit"

    def __init__(self, client, timeout_seconds=5.0):
        self._client = client
        self._timeout = timeout_seconds
        self._cache: dict[str, bool] = {}

    def evaluate(self, watch, previous, current):
        key = current.item.external_id
        if key in self._cache:
            is_job = self._cache[key]
        else:
            try:
                result = self._client.classify(
                    current.item.data.get("body", ""),
                    timeout=self._timeout,
                )
                is_job = bool(result)
            except Exception:
                # Transient failure: no decision this cycle.
                return EvaluationResult(notify=False)
            self._cache[key] = is_job
            if len(self._cache) > 10_000:
                # Simple bounded eviction; not ideal but sufficient.
                self._cache.clear()
        if not is_job:
            return EvaluationResult(notify=False)
        return EvaluationResult(
            notify=True,
            reason="Classified as a job posting.",
        )
```

The construction of `self._client` happens in the implementation's
`build_evaluators()`; the framework only sees the `BaseEvaluator`
interface.

---

## 5. Statelessness

Evaluators should be stateless. Anything that needs to survive across
cycles belongs in `watch.internal_state` (adapter-managed) or
`watch.watch_config` (user-configured), not on the evaluator instance.

The one exception is a cache, as in the LLM example above. A cache is
safe because losing it is harmless — the next call just misses. Any
state whose loss would change behaviour is not safe on the evaluator.

If two watches at the same source could produce the same observation,
the framework calls `evaluate` once per watch, not once per
observation. So the cache in the LLM example saves calls across
watches, which is where the value is.

---

## 6. Errors

Raise `EvaluatorError` when the evaluation cannot be made and you want
the framework to log it as a known error rather than an unexpected
exception:

```python
from monitor_notify.core.exceptions import EvaluatorError

def evaluate(self, watch, previous, current):
    if not isinstance(current.item.data, dict):
        raise EvaluatorError(
            f"Observation {current.item.external_id} has no data"
        )
    ...
```

Any other exception is caught by the engine and logged with a
traceback. Both cases skip the watch for that cycle; the watch is
retried on the next round. The difference is the log line: an
`EvaluatorError` produces a warning, an unhandled exception produces an
error.

For transient failures that should not be logged loudly, return
`EvaluationResult(notify=False)`.

---

## 7. What the evaluator cannot do

- **It cannot change what the adapter returned.** By the time the
  evaluator runs, the observation is final.
- **It cannot trigger a session reset.** If the source needs a reset,
  the adapter raises `SourceBlockedError` and the framework handles
  it.
- **It cannot decide which channel receives the notification.** The
  channel comes from the watch's `notify_channel_id`, set at creation
  time by the discovery module.
- **It cannot modify the payload shape.** The notifier's
  `build_payload` owns that; the evaluator only supplies `reason` and
  `extra`.

If you need to do something in one of those areas, the right extension
point is the adapter, the notifier, or the discovery module — not the
evaluator.

---

## 8. A full example

See `implementations/_template_watchlist/evaluator.py` for a
score-threshold transition, and
`implementations/_template_stream/evaluator.py` for a keyword match.

Both are about 30 lines and demonstrate the whole pattern for their
mode. Copy the appropriate one as your starting point.