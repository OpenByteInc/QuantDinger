"""Validate equity execution prices independently of cache/receipt clocks."""

from datetime import datetime, timezone
from math import isfinite
import os

import pandas as pd

from app.data_sources.quote_time import observation_time
from app.observability.market import report
from app.services.market_schedule import CALENDAR_BY_MARKET, equity_order_session_error


DEFAULT_EQUITY_QUOTE_MAX_AGE_MINUTES = 16
EQUITY_TICK_BUFFER_SECONDS = 5


def parse_equity_quote_max_age_minutes(value):
    """Validate the shared settings and worker configuration contract."""
    minutes = float(value)
    if not isfinite(minutes) or not minutes.is_integer() or not 1 <= minutes <= 60:
        raise ValueError("settings.invalidEquityQuoteMaxAge")
    return int(minutes)


def equity_quote_max_age_seconds():
    try:
        minutes = parse_equity_quote_max_age_minutes(
            os.getenv("EQUITY_QUOTE_MAX_AGE_MINUTES", str(DEFAULT_EQUITY_QUOTE_MAX_AGE_MINUTES))
        )
    except (ValueError, TypeError):
        minutes = DEFAULT_EQUITY_QUOTE_MAX_AGE_MINUTES
    return minutes * 60.0


def execution_price_age_limit(key, fallback, execution_mode="live"):
    """Keep receipt expiry from overriding the configured equity quote window."""
    if execution_mode == "live" and str(key).split(":", 1)[0] in CALENDAR_BY_MARKET:
        return equity_quote_max_age_seconds()
    return fallback


def quote_lead(quote, now, key=""):
    """Bound the wait for a Forthright timestamp. Never use it before it matures."""
    if not quote or quote.get("stale") or (quote.get("quote_source") or quote.get("source")) != "forthright":
        return 0.0
    stamp = observation_time(quote)
    ahead = stamp - now
    equity = str(key).startswith(("HKStock:", "USStock:"))
    window = 2 if equity else 1
    if equity and ahead > window:
        # Only buffer additional measured skew on native whole-second ticks.
        # Receipt time bounds the wait, never the timestamp used for execution.
        received_ms = quote.get("received_at_ms")
        if (stamp.is_integer() and isinstance(received_ms, int)
                and (stamp - EQUITY_TICK_BUFFER_SECONDS) * 1000 <= received_ms <= now * 1000):
            window = EQUITY_TICK_BUFFER_SECONDS
    return ahead if 0 < ahead <= window else 0.0


def batch_quote_delay(quotes, now):
    """Wait once in the background scan, without blocking the position risk loop."""
    delay = 0.0
    for key, quote in quotes.items():
        if not quote or quote.get("stale"):
            continue
        if str(key).startswith("USStock:") and quote.get("quote_source") == "yahoo:chart":
            stamp = observation_time(quote)
            if stamp.is_integer() and 0 < stamp - now <= EQUITY_TICK_BUFFER_SECONDS:
                delay = max(delay, stamp - now)
        else:
            delay = max(delay, quote_lead(quote, now, key))
    return delay


def align_position_quotes(prices, quotes, previous, now, *, max_age):
    """Keep a mature tick and a bounded buffer of early ticks without blocking the risk loop."""
    current = {}
    for key, price in prices.items():
        quote = quotes.get(key) or {}
        if ((quote.get("quote_source") or quote.get("source")) != "forthright"
                or quote.get("stale") or quote.get("last") != price):
            continue
        history = previous.get(key, ())
        if history and isinstance(history[0], (float, int)):
            history = [tuple(history)]
        stamp = observation_time(quote)
        if not stamp or (stamp > now and (stamp - now > max_age or not quote_lead(quote, now, key))):
            continue
        # A second early tick must not evict the last mature one. Preserve source timestamps.
        valid = {observation_time(q): (p, q) for p, q in history
                 if q.get("session") == quote.get("session") and now - observation_time(q) <= max_age}
        valid[stamp] = (price, quote)
        mature = max((t for t in valid if t <= now), default=None)
        if mature is not None and stamp > now:
            prices[key], quotes[key] = valid[mature]
        keep = sorted((t for t in valid if t > now), reverse=True)[:EQUITY_TICK_BUFFER_SECONDS]
        if mature is not None:
            keep.append(mature)
        current[key] = [valid[t] for t in keep]
    previous.clear()
    previous.update(current)


def daily_signal_wait_reason(candidates, prices, seen_at, *, clock, max_age, quotes, now, execution_mode="live", skip_unavailable=False):
    """Describe the exact missing execution quotes without weakening freshness."""
    missing = sorted(str(member["key"]) for member in candidates if (
        str(member["key"]) not in prices
        or clock - seen_at.get(str(member["key"]), 0.0)
        > execution_price_age_limit(member["key"], max_age, execution_mode)
    ))
    if not missing:
        return ""
    details = []
    for key in missing[:10]:
        quote = quotes.get(key) or {}
        observed = observation_time(quote)
        delta = pd.Timestamp(now).timestamp() - observed
        age = f"{int(delta)}s" if observed else "unknown"
        if observed and delta < 0:
            age = f"ahead_by_{-delta:.3f}s"
        details.append(f"{key}[source={quote.get('quote_source') or quote.get('source') or 'unknown'},age={age}]")
    action = "skipping unavailable quotes" if skip_unavailable and len(missing) < len(candidates) else "waiting for fresh quotes"
    return f"Daily signal {action}: {len(missing)}/{len(candidates)}; " + ", ".join(details)


def execution_quote_details(quote, reference_price, now):
    """Log only numeric observations matching the price used for this order."""
    if not isinstance(quote, dict):
        return []
    try:
        if float(quote.get("last") or 0) != reference_price:
            return []
        observed = observation_time(quote)
        if not observed or not isfinite(observed) or observed > now:
            return []
    except (TypeError, ValueError, OverflowError):
        return []
    details = [f"ref_price={reference_price:.12g}", f"quote_age_s={now - observed:.1f}"]
    for field in ("bid", "ask"):
        try:
            price = float(quote.get(field) or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(price) and price > 0:
            details.append(f"{field}={price:.12g}")
    return details


def filter_execution_prices(prices, equity_quotes, *, now, execution_mode):
    if execution_mode != "live":
        return prices
    current = pd.Timestamp(now)
    max_age = equity_quote_max_age_seconds()
    accepted = {}
    for key, price in prices.items():
        market = str(key).split(":", 1)[0]
        if market not in CALENDAR_BY_MARKET:
            accepted[key] = price
            continue
        quote = equity_quotes.get(key) or {}
        if quote.get("stale"):
            report(quote.get("quote_source") or market, "execution_check", "stale")
            continue
        observed = observation_time(quote)
        try:
            quoted_price = float(quote.get("last") or 0)
        except (ValueError, TypeError):
            continue
        if not observed or not isfinite(price) or price <= 0:
            continue
        if quoted_price != price:
            continue
        if not 0 <= current.timestamp() - observed <= max_age:
            report(quote.get("quote_source") or market, "execution_check", "stale")
            continue
        if equity_order_session_error(
            market, now=current.floor("us").to_pydatetime(),
            queued_at=datetime.fromtimestamp(observed, tz=timezone.utc),
        ):
            continue
        accepted[key] = price
    return accepted
