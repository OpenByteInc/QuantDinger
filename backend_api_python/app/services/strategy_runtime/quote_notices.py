"""Coalesce equity quote notices without changing executable prices."""

from app.data_sources.quote_time import observation_time
from app.services.strategy_runtime.live_portfolio import pricing_members
from app.services.strategy_runtime.price_freshness import equity_quote_max_age_seconds


class EquityQuoteNotices:
    reminder_seconds = 300.0
    recovery_seconds = 60.0

    def __init__(self):
        self.warning_at = None
        self.recovered_since = None

    def update(self, *, candidates, positions, prices, quotes, daily, market_closed, clock, now):
        held = set()
        for key, position in positions.items():
            if abs(float(position.get("amount") or 0)) <= 1e-12:
                continue
            symbol, separator, side = str(key).rpartition("::")
            held.add(symbol if separator and side in {"long", "short"} else str(key))
        # Daily entry readiness has its own full-universe check and diagnostics.
        required = held or (set() if daily else {str(item["key"]) for item in pricing_members(candidates, positions)})
        if market_closed or not required:
            self.warning_at = self.recovered_since = None
            return True, None
        missing = sorted(required - prices.keys())
        if missing:
            self.recovered_since = None
            if self.warning_at is None or clock - self.warning_at >= self.reminder_seconds:
                self.warning_at = clock
                details = []
                for key in missing[:5]:
                    quote = quotes.get(key) or {}
                    observed = observation_time(quote)
                    age = str(int(now.timestamp() - observed)) + "s" if observed else "unknown"
                    details.append(f"{key}[source={quote.get('quote_source') or quote.get('source') or 'unknown'},age={age}]")
                impact = []
                if held:
                    impact.append("portfolio_risk=waiting_for_quotes")
                if daily:
                    impact.append("daily_signals=per_symbol")
                summary = (f"scope={'positions' if held else 'execution'}, unavailable={len(missing)}/{len(required)}, "
                           f"max_age={int(equity_quote_max_age_seconds())}s")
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
        return True, None
