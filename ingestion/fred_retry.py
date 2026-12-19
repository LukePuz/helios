"""One retry after a FRED 5xx, installed from outside ingestion/macro.py.

FRED answered 500/502/503/504 8-15 times a day from 11-30 to 12-11. On
12-10 a VIXCLS 500 left the regime's volatility input Neutral all session
(limitations audit 2026-12-11 19:20 #2).

ingestion.macro is hashed whole into brief_template_full_sha (a verdict
provenance stamp; agents/analyst._BRIEF_MODULES), so its source stays as it
is, as with source_health.instrument(). install() replaces the module's
`requests` name with a proxy whose get() retries a FRED request once,
after _RETRY_DELAY_S, when the answer is a 5xx. Every other call and
attribute passes straight through. Timeouts are not retried (one has
already waited 10 s). get_macro_snapshot is wrapped to give each snapshot
at most _SNAPSHOT_RETRIES retries, so a full FRED outage adds seconds, not
minutes, to a brief.

Installed in each Celery worker's parent before the pool forks
(tasks._instrument_source_health). Never raises.
"""
from __future__ import annotations

import functools
import logging
import threading
import time

log = logging.getLogger(__name__)

_RETRY_STATUSES = (500, 502, 503, 504)
_RETRY_DELAY_S = 1.5
_SNAPSHOT_RETRIES = 4
_budget = threading.local()


def _take_retry() -> bool:
    left = getattr(_budget, "left", None)
    if left is None:          # a call outside a snapshot: one retry
        return True
    if left <= 0:
        return False
    _budget.left = left - 1
    return True


class _RetryingRequests:
    """Stands in for the requests module inside ingestion.macro."""
    _fred_retry_proxy = True

    def __init__(self, real, base_url: str):
        self._real = real
        self._base = base_url

    def __getattr__(self, name):
        return getattr(self._real, name)

    def get(self, url, *args, **kwargs):
        resp = self._real.get(url, *args, **kwargs)
        try:
            status = getattr(resp, "status_code", None)
            if url == self._base and status in _RETRY_STATUSES and _take_retry():
                series = (kwargs.get("params") or {}).get("series_id", "?")
                log.info(f"FRED {series}: HTTP {status}, retrying once")
                time.sleep(_RETRY_DELAY_S)
                return self._real.get(url, *args, **kwargs)
        except Exception as e:
            # The retry itself failed (timeout, connection): the first
            # answer stands, and macro reports it as before.
            log.debug(f"FRED retry not used: {type(e).__name__}")
        return resp


def _budgeted(fn):
    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        _budget.left = _SNAPSHOT_RETRIES
        try:
            return fn(*args, **kwargs)
        finally:
            _budget.left = None
    wrapped._fred_retry_wrapped = True
    return wrapped


def install() -> bool:
    """Install the proxy and the snapshot budget once. True when both are
    in place. Never raises."""
    try:
        from ingestion import macro
        if not getattr(macro.requests, "_fred_retry_proxy", False):
            macro.requests = _RetryingRequests(macro.requests, macro.FRED_BASE)
        if not getattr(macro.get_macro_snapshot, "_fred_retry_wrapped", False):
            macro.get_macro_snapshot = _budgeted(macro.get_macro_snapshot)
        return True
    except Exception as e:
        log.warning(f"FRED retry not installed: {type(e).__name__}")
        return False
