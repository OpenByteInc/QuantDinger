"""Owner and manager limits for managed portfolios. Never invokes a model or a research tool."""
from __future__ import annotations

import math
import time

from app.services.strategy_v2 import OrderIntent
from app.services.strategy_v2.instruments import parse_instrument
from app.services.strategy_v2.protection import ProtectionSpec
from app.utils.db_postgres import get_pg_connection

VALUATION_GRACE_SECONDS = 60


def pending_symbols(sid, market):
    with get_pg_connection() as db:
        cur = db.cursor()
        cur.execute("""SELECT DISTINCT symbol FROM pending_orders WHERE strategy_id=%s AND status IN
                       ('pending','processing','sent','syncing','reconciling','submitted',
                        'partial','partially_filled','unknown')""", (sid,))
        return {parse_instrument(r["symbol"], default_market=market).symbol for r in cur.fetchall()}


class ManagedRisk:
    """Persist a high-water mark and keep an exit armed until the ledger is flat."""

    def __init__(self, sid, cfg, capital, snapshot):
        self.sid, self.cfg, self.capital = sid, cfg, float(capital)
        previous = snapshot.get("managerRisk") or {}
        self.peak = max(self.capital, float(previous.get("peak") or 0),
                        float((snapshot.get("strategyState") or {}).get("peak") or 0))
        self.exit = previous.get("exit") or ""
        self.retry_at = 0.
        self.saved = None
        self.marks = {}

    def _drawdown_equity(self, stamp, equity, positions, quotes):
        """Value missing P&L only. Never populate the order path with a previous quote."""
        from app.data_sources.quote_time import observation_time
        from app.services.strategy_runtime.price_freshness import filter_execution_prices

        fresh, missing = {}, {}
        complete = True
        adjustment = 0.
        for leg in positions:
            if not leg["size"]:
                continue
            symbol, price = leg["symbol"], leg["current_price"]
            identity = (leg["side"], leg["size"], float(leg.get("entry_price") or 0))
            if price > 0:
                quote = quotes.get(symbol)
                if quote:
                    fresh[symbol] = (identity, price, dict(quote))
                continue
            previous = self.marks.get(symbol)
            if (not previous or previous[0] != identity or identity[0] != "long" or identity[2] <= 0
                    or not 0 <= stamp.timestamp() - observation_time(previous[2]) <= VALUATION_GRACE_SECONDS):
                complete = False
                continue
            fresh[symbol] = previous
            missing[symbol] = previous[1]
            adjustment += (previous[1] - identity[2]) * leg["size"]
        self.marks = fresh
        if not complete:
            return None
        if missing:
            valid = filter_execution_prices(missing, {k: fresh[k][2] for k in missing},
                                            now=stamp, execution_mode="live")
            if valid.keys() != missing.keys():
                return None
        return equity + adjustment

    def checkpoint(self, snapshot, store, continuity, interval):
        current = {"peak": self.peak, "exit": self.exit}
        snapshot["managerRisk"] = current
        if continuity.checkpoint(snapshot, store, 0 if current != self.saved else interval):
            self.saved = current

    def recover(self, session, positions, missing):
        if not missing or not (self.cfg["stop"] or self.cfg.get("take")):
            return []
        protection = session.session_snapshot().get("protection") or {}
        specs = protection.setdefault("specs", {})
        restored = set()
        for key in missing:
            leg = positions[key]
            if (leg.get("side", "long") != "long" or float(leg["amount"]) <= 0
                    or not float(leg.get("avg_cost") or 0) > 0 or not key.startswith(self.cfg["market"] + ":")
                    or key in specs or key in protection.get("states", {})
                    or key in protection.get("exitPending", [])):
                continue
            specs[key] = ProtectionSpec(stop_loss_pct=self.cfg["stop"] / 100,
                                        take_profit_pct=self.cfg.get("take", 0) / 100).metadata()
            restored.add(key)
        if restored:
            session.restore_protection_snapshot(protection)
        return [key for key in missing if key not in restored]

    def evaluate(self, session, stamp, equity, positions, *, quotes=None):
        if not self.exit and not math.isfinite(equity):
            return [], [], self.exit
        if not self.exit and quotes is not None:
            estimate = self._drawdown_equity(stamp, equity, positions, quotes)
            if any(p["size"] and not p["current_price"] for p in positions):
                limit = self.cfg["drawdown"] or self.cfg.get("manager_drawdown")
                if not (limit and estimate is not None and estimate * 100 <= self.peak * (100 - limit)):
                    return [], [], ""
                self.exit = "ai_max_drawdown"
        if not self.exit:
            self.peak = max(self.peak, equity)
            intents, logs, reason = session.evaluate_equity_risk(timestamp=stamp)
            limit = self.cfg["drawdown"] or self.cfg.get("manager_drawdown")
            if reason:
                self.exit = reason
            elif limit and equity * 100 <= self.peak * (100 - limit):
                self.exit = "ai_max_drawdown"
            elif self.cfg.get("profit") and equity * 100 >= self.capital * (100 + self.cfg["profit"]):
                self.exit = "strategy_equity_take_profit"
            if not self.exit:
                return intents, logs, reason
        if time.monotonic() < self.retry_at or not positions:
            return [], [], self.exit
        pending = pending_symbols(self.sid, self.cfg["market"])
        # The async gateway can reject a queued close after a transient outage.
        # Re-read the remaining owned size on every retry. Never add or flip.
        intents = [
            OrderIntent(p["symbol"], "target_quantity", 0., self.exit)
            for p in positions
            if p["size"] > 0 and p["side"] == "long" and p["current_price"] > 0
            and parse_instrument(p["symbol"]).symbol not in pending
        ]
        if intents:
            self.retry_at = time.monotonic() + 5
        return intents, [], self.exit

    def complete(self, positions):
        return not any(p["size"] for p in positions) and not pending_symbols(self.sid, self.cfg["market"])
