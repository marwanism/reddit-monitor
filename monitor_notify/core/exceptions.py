"""Framework-level exceptions.

Implementations raise these to signal specific conditions to the poller.
The poller uses them to decide retry, backoff, and lease-release behaviour.
"""
from __future__ import annotations


class MonitorNotifyError(Exception):
    """Base class for all framework exceptions."""


class ConfigError(MonitorNotifyError):
    """Raised at startup when configuration is invalid or incomplete."""


class AdapterError(MonitorNotifyError):
    """Raised by an adapter when a fetch fails for a reason that will
    not be fixed by retrying immediately (parse errors, unexpected
    response shape)."""


class SourceBlockedError(AdapterError):
    """Raised by an adapter when the source has actively blocked the
    request (WAF challenge, rate limit, authentication failure).

    The poller responds by releasing the lease for this source group so
    a peer container on a different egress IP can take over. The
    adapter is expected to have already called
    ``session_manager.request_resync(...)`` if the block was session-
    level."""


class SourceUnavailableError(AdapterError):
    """Raised by an adapter when the source is temporarily unreachable
    (timeout, DNS, 5xx). The poller retries on the next cycle; no
    lease release."""


class EvaluatorError(MonitorNotifyError):
    """Raised by an evaluator when it cannot produce a decision.
    The observation is dropped for this cycle and retried on the next."""


class NotifierError(MonitorNotifyError):
    """Raised by a notifier when delivery fails. The notification is
    released back to the queue for retry."""