"""Coalesce held-position and equity quote notices without changing executable prices."""

import re
from datetime import timedelta

from app.data_sources.quote_time import observation_time
from app.services.market_schedule import is_equity_market_open
from app.services.strategy_runtime.live_portfolio import pricing_members
from app.services.strategy_runtime.price_freshness import (
    EQUITY_TICK_BUFFER_SECONDS, equity_quote_max_age_seconds, quote_lead,
)


def quote_summary(keys, prices, quotes):
    selected = set(keys)
    available = selected.intersection(prices)
    fallback = sum(bool((quotes.get(k) or {}).get("fallback_from")) for k in available)
    return f"priced={len(available)}/{len(selected)}, fallback={fallback}"


class EquityQuoteNotices:
    reminder_seconds = 300.0
    recovery_seconds = 60.0

    def __init__(self):
        self.warning_at = None
        self.recovered_since = None
        self.tick_deadlines = {}
        self.batch_deadline = None
        self.backup_active = False
        self.primary_since = None

    def _source_notice(self, required, quotes, clock):
        backups = sorted(k for k in required if (quotes.get(k) or {}).get("fallback_from"))
        if backups:
            self.primary_since = None
            if not self.backup_active:
                self.backup_active = True
                details = []
                for key in backups[:5]:
                    q = quotes[key]
                    source = str(q.get("quote_source") or q.get("source") or "secondary")
                    if not re.fullmatch(r"[A-Za-z0-9:._-]{1,48}", source):
                        source = "secondary"
                    details.append(f"{key}[{q['fallback_from']}->{source},reason={q.get('fallback_reason')}]")
                return "info", f"Live quote fallback active: {len(backups)}/{len(required)}; " + ", ".join(details)
        elif self.backup_active:
            if self.primary_since is None:
                self.primary_since = clock
            if clock - self.primary_since >= self.recovery_seconds:
                self.backup_active = False
                self.primary_since = None
                return "info", "Primary live quote source restored"
        return None

    def update(self, *, candidates, positions, prices, quotes, daily, market_closed, clock, now, max_age=None):
        held = set()
        for key, position in positions.items():
            if abs(float(position.get("amount") or 0)) <= 1e-12:
                continue
            symbol, separator, side = str(key).rpartition("::")
            held.add(symbol if separator and side in {"long", "short"} else str(key))
        # Daily entry readiness has its own full-universe check and diagnostics.
        required = held or (set() if daily else {str(item["key"]) for item in pricing_members(candidates, positions)})
        if market_closed or not required:
            self.backup_active = False
            self.primary_since = None
            self.warning_at = self.recovered_since = None
            self.tick_deadlines.clear()
            self.batch_deadline = None
            return True, None
        missing = sorted(required - prices.keys())
        # A different holding can be early on the next poll. Keep each original
        # deadline and cap the entire episode even if the missing set rotates.
        if not missing:
            self.batch_deadline = None
        elif self.batch_deadline is None:
            self.batch_deadline = clock + EQUITY_TICK_BUFFER_SECONDS
        self.tick_deadlines = {
            key: self.tick_deadlines.get(key, clock + lead)
            for key in missing if (lead := quote_lead(quotes.get(key), now.timestamp(), key))
        }
        if missing:
            self.primary_since = None
            self.recovered_since = None
            if clock < self.batch_deadline and all(clock < self.tick_deadlines.get(k, clock) for k in missing):
                return False, None
            if (self.warning_at is None and all(key.startswith("USStock:") for key in missing)
                    and is_equity_market_open("USStock", now)
                    and not is_equity_market_open("USStock", now - timedelta(seconds=60))):
                # Await the first regular print without treating a prior close as current.
                return False, None
            if self.warning_at is None or clock - self.warning_at >= self.reminder_seconds:
                self.warning_at = clock
                details = []
                for key in missing[:5]:
                    quote = quotes.get(key) or {}
                    observed = observation_time(quote)
                    age = str(int(now.timestamp() - observed)) + "s" if observed else "unknown"
                    if observed > now.timestamp():
                        age = f"ahead_by_{observed - now.timestamp():.3f}s"
                    reason = ""
                    if observed and 0 <= now.timestamp() - observed <= (max_age or equity_quote_max_age_seconds()):
                        reason = ",provider_stale" if quote.get("stale") else ",not_executable"
                    details.append(f"{key}[source={quote.get('quote_source') or quote.get('source') or 'unknown'},age={age}{reason}]")
                impact = []
                if held:
                    impact.append("portfolio_risk=waiting_for_quotes")
                if daily:
                    impact.append("daily_signals=per_symbol")
                summary = (f"scope={'positions' if held else 'execution'}, unavailable={len(missing)}/{len(required)}, "
                           f"max_age={int(max_age if max_age is not None else equity_quote_max_age_seconds())}s")
                return False, ("warning", "; ".join([
                    "Live price is stale", summary, *impact, ", ".join(details),
                ]))
            return False, None
        if self.warning_at is not None:
            if self.recovered_since is None:
                self.recovered_since = clock
            if clock - self.recovered_since >= self.recovery_seconds:
                self.warning_at = self.recovered_since = None
                return True, ("info", "Live price feed recovered")
        return True, self._source_notice(required, quotes, clock)
