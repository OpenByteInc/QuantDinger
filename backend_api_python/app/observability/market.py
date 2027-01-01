"""Public data health: one outcome per read, without symbol or account labels."""
import logging
import re
from threading import Lock
from time import monotonic, perf_counter

from prometheus_client import Counter, Histogram

logger = logging.getLogger(__name__)
_summary_lock = Lock()
_summaries = {}

READS = Counter(
    "quantdinger_market_source_reads_total", "Market source outcomes.",
    ("provider", "operation", "outcome"),
)
DURATION = Histogram(
    "quantdinger_market_source_seconds", "Public market read duration.",
    ("provider", "operation"),
)
_PROVIDERS = frozenset({
    "binance", "okx", "bitget", "bybit", "gate", "htx", "alpaca", "forthright", "finnhub", "nasdaq", "yahoo",
    "usstock", "hkstock", "cnstock", "crypto", "forex", "futures", "moex", "yfinance",
})


def failure_reason(exc):
    failure = getattr(exc, "failure", None)
    code = getattr(failure, "code", "")
    text = f"{exc} {getattr(failure, 'technical_detail', '')}".lower()
    if "cooldown" in text or "budget" in text:
        return "cooldown"
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    if (status == 429 or code == "rate_limited"
            or re.search(r"\b429\b|rate[ _-]?limit|too many requests", text)):
        return "rate_limited"
    if isinstance(exc, TimeoutError) or "timeout" in text or "timed out" in text:
        return "timeout"
    if status in (401, 403) or re.search(r"\b40[13]\b|no access|don't have access", text):
        return "access_denied"
    if "fundamentaldataunavailable" in text or code == "no_market_data":
        return "empty"
    if code == "incomplete_market_data":
        return "partial"
    if isinstance(exc, NotImplementedError):
        return "unsupported"
    return "error"


def _log_issue(name, operation, outcome):
    # Worker containers do not necessarily share the API metrics directory.
    key = (name, operation, outcome)
    now = monotonic()
    with _summary_lock:
        next_at, suppressed = _summaries.get(key, (0, 0))
        if now < next_at:
            _summaries[key] = (next_at, suppressed + 1)
            return
        _summaries[key] = (now + 60, 0)
    logger.info(
        "Market source provider=%s operation=%s outcome=%s suppressed_since_last=%s",
        name, operation, outcome, suppressed,
    )


def report(provider, operation, outcome, seconds=None):
    try:
        name = str(provider or "").lower().partition(":")[0]
        if name not in _PROVIDERS:
            name = "other"
        READS.labels(name, operation, outcome).inc()
        if seconds is not None:
            DURATION.labels(name, operation).observe(seconds)
        if outcome not in {"ok", "unsupported"}:
            _log_issue(name, operation, outcome)
    except Exception:
        pass


def market_read(provider, operation, load, *, expected=None):
    start = perf_counter()
    try:
        value = load()
    except Exception as exc:
        try:
            report(provider, operation, failure_reason(exc), perf_counter() - start)
        except Exception:
            pass
        raise
    try:
        outcome = "ok" if value else "empty"
        if operation == "ticker" and isinstance(value, dict):
            if value.get("stale"):
                outcome = "stale"
            elif not (value.get("last") or value.get("close")):
                outcome = "empty"
            provider = value.get("quote_source") or provider
        if provider == "finnhub" and operation == "quote" and isinstance(value, dict) and not value.get("c"):
            outcome = "empty"
        if expected and value and len(value) < expected:
            outcome = "partial"
        report(provider, operation, outcome, perf_counter() - start)
    except Exception:
        pass
    return value
