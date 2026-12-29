"""Single-use allocation mailbox. The trading loop never waits for inference."""
from __future__ import annotations

import json
import math
import threading
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

from app.services.ai_investment import INTERVALS, number
from app.services.ai_manager import (
    ADAPTIVE, alert_baselines, failed_watch, history_features, review_event, scheduled_review, universe,
)
from app.utils.db_postgres import get_pg_transaction, run_after_commit
from app.utils.strategy_runtime_logs import append_strategy_log

ACTIVE = """
    EXISTS (SELECT 1 FROM strategy_runs r JOIN qd_strategies_trading s ON s.id=r.strategy_id
            WHERE r.id=c.run_id AND r.strategy_id=c.strategy_id AND r.user_id=s.user_id
            AND r.runtime_epoch=s.desired_runtime_epoch AND s.status='running'
            AND r.runtime_status='running')
"""


def observation(cfg, prices, positions, equity):
    if not math.isfinite(equity) or equity <= 0:
        return None
    keys = cfg["instruments"]
    if any(not prices.get(k) or not math.isfinite(prices[k]) or prices[k] <= 0 for k in keys):
        return None
    sizes, weights, costs = {}, {}, {}
    for p in positions:
        k, size = p["symbol"], float(p["size"])
        if not size:
            continue
        if p["side"] != "long" or k not in keys or k in sizes or not math.isfinite(size) or size < 0:
            return None
        sizes[k] = size
        weights[k] = 100 * size * prices[k] / equity
        costs[k] = float(p["entry_price"])
    return dict(equity=equity, prices={k: prices[k] for k in keys}, sizes=sizes, weights=weights, entry=costs)


def _review_tolerance(old, key):
    """Bound the five-minute review drift using recent daily volatility, in percent."""
    vol = (old.get("features", {}).get(key) or {}).get("vol")
    if not isinstance(vol, (int, float)) or not math.isfinite(vol) or vol < 0:
        return 0.005
    return min(3., max(.5, 3 * vol * math.sqrt(5 / 390))) / 100


def _hk_lot_target(old, state, key, pct, shares, cap, cash_pct):
    """Freeze the signed lot count at decision time, then value it at the fresh quote."""
    if type(shares) not in (int, float) or not math.isfinite(shares) or shares < 1 or int(shares) != shares:
        return None, "lotUnavailable"
    lot = Decimal(int(shares))
    owned = Decimal(str(old["sizes"].get(key, 0)))
    reference = Decimal(str(old["prices"][key]))
    amount = Decimal(str(old["equity"])) * Decimal(str(pct)) / 100
    delta = amount - owned * reference
    # Ignore arithmetic noise at an exact board-lot boundary, never round up a budget.
    count = int((abs(delta) + Decimal("0.00000001")) // (lot * reference))
    if not count:
        return None, "below_board_lot"
    target = owned + (lot * count if delta > 0 else -lot * count)
    if target <= 0:
        return None, "direction_changed"
    price = Decimal(str(state["prices"][key]))
    equity = Decimal(str(state["equity"]))
    weight = float(100 * target * price / equity)
    if delta > 0:
        if weight > cap and cap < 100:
            return None, "position_cap"
        if float(100 * (target - owned) * price / equity) > cash_pct + 1e-10:
            return None, "insufficient_cash"
    return dict(pct=weight, target_shares=float(target), owned_shares=float(owned), lot_shares=int(lot)), None


def orders(row, state, cfg, skipped=None):
    old = row["observation"]
    if old["sizes"] != state["sizes"]:
        if skipped is not None and cfg.get("frequency") == ADAPTIVE:
            skipped.extend((item["symbol"], "direction_changed") for item in row["decision"]["targets"])
        return []
    plan = row["decision"]["targets"]
    manager = cfg.get("frequency") == ADAPTIVE
    if len({t["symbol"] for t in plan}) != len(plan):
        return []
    skipped = [] if skipped is None else skipped
    audit = row["decision"].get("audit") or {}
    conflicts = {c["symbol"] for c in audit.get("conflicts", [])}
    allocations = dict(state["weights"])
    cash_pct = 100 - sum(allocations.values())
    proposed = dict(old["weights"])
    output = []
    for index, item in enumerate(plan):
        key = item["symbol"]
        if key not in old["prices"]:
            return []
        value = number(item["pct"], 0, cfg["cap"])
        proposed[key] = value
        intended = value - old["weights"].get(key, 0)
        remaining = value - allocations.get(key, 0)
        reason = None
        if manager:
            if intended > 0 and key not in old["eligible"]:
                return []
            if intended > 0 and key not in state["eligible"]:
                reason = "removed_from_pool"
        elif key not in cfg["instruments"]:
            raise ValueError
        current, reference = state["prices"].get(key), old["prices"][key]
        if (key in state.get("close_only", ()) or key in old.get("close_only", ())
                or not all(p and math.isfinite(p) and p > 0 for p in (current, reference))):
            reason = "no_live_quote"
        elif intended * remaining <= 0 or abs(remaining) <= 0.0001:
            reason = "direction_changed"
        elif abs(current / reference - 1) > (_review_tolerance(old, key) if manager else 0.02):
            reason = "review_price_changed"
        target = dict(pct=value)
        if not reason and manager and cfg.get("market") == "HKStock" and value and "lot_shares" in item:
            target, reason = _hk_lot_target(old, state, key, value, item["lot_shares"], cfg["cap"], cash_pct)
        if not reason and manager and intended > 0 and key in conflicts and audit.get("kind") not in ("signal", "paper"):
            reason = "identityConflict"
        if not reason and manager and target["pct"] > 0:
            equity = state.get("equity") or 0
            notional = equity * abs(target["pct"] - allocations.get(key, 0)) / 100
            fee = cfg.get("fee_buffer", 0)
            if notional < cfg.get("min_trade", 0) or (fee and notional <= fee):
                reason = "tradeFloor"
            elif intended > 0 and fee:
                if notional + fee > equity * cash_pct / 100 + 1e-8:
                    reason = "feeReserve"
                else:
                    cash_pct -= fee * 100 / equity
        if reason:
            if not manager:
                return []
            skipped.append((key, reason))
            continue
        cash_pct -= max(0, target["pct"] - allocations.get(key, 0))
        allocations[key] = target["pct"]
        output.append(dict(symbol=key, **target, ref=f"ai-{row['cycle_id']}-{index}"))
    if sum(proposed.values()) > 100.0001:
        return []
    # Intents settle independently. A submitted reduction cannot fund another leg.
    gross = sum(allocations.values())
    if manager:
        gross = sum(max(pct, state["weights"].get(key, 0)) for key, pct in allocations.items())
    if gross > 100.0001:
        if not manager:
            return []
        # Reassess the basket against actual positions after settlement.
        for t in output:
            if t["pct"] > state["weights"].get(t["symbol"], 0):
                skipped.append((t["symbol"], "insufficient_cash"))
        return [t for t in output if t["pct"] < state["weights"].get(t["symbol"], 0)]
    return output


def arm_drawdown(cur, sid, row, state, targets):
    """Lock the portfolio threshold in the same transaction that consumes the first increase."""
    if not any(t["pct"] > state["weights"].get(t["symbol"], 0) for t in targets):
        return
    limit = number(row["decision"].get("drawdown_pct"), 0.1, 99)
    cur.execute("""UPDATE qd_strategies_trading
                   SET trading_config=jsonb_set(trading_config, '{ai_investment,manager_drawdown}', %s::jsonb)
                   WHERE id=%s AND status='running'
                   AND trading_config->'ai_investment'->>'frequency'='adaptive'
                   AND trading_config->'ai_investment'->'drawdown'='0'::jsonb
                   AND trading_config->'ai_investment'->'manager_drawdown' IS NULL
                   RETURNING id""", (json.dumps(limit), sid))
    if not cur.fetchone():
        raise ValueError("drawdown_not_armed")
    state["armed_drawdown"] = limit


def previous_review(row):
    if not row:
        return {}
    decision = row.get("decision") or {}
    plan = {k: decision[k] for k in ("outlook", "targets", "watch", "price_levels", "deferred") if k in decision}
    if not plan:
        return row["observation"].get("previous", {})
    if row["state"] == "discarded":
        plan["status"] = "discarded_before_order"
    elif row["state"] == "consumed":
        plan["status"] = "adopted_plan_only"
    return plan


_DAILY_READS = {market: threading.BoundedSemaphore(6) for market in ("HKStock", "USStock")}


def manager_frame(load, market, symbol, timeframe, *args, **kwargs):
    """Queue concurrent pool warmups before the public reader's admission deadline starts."""
    slots = _DAILY_READS.get(market)
    if slots is None or timeframe != "1d":
        return load(market, symbol, timeframe, *args, **kwargs)
    with slots:
        return load(market, symbol, timeframe, *args, **kwargs)


class InvestmentMailbox:
    @classmethod
    def bind(cls, sid, run_id, config, code):
        from app.services.ai_investment import source

        if not run_id or source(config) != code.strip():
            raise RuntimeError("strategyV2.runtimeConfigInvalid")
        return cls(sid, run_id, config)

    def __init__(self, sid, run_id, config):
        self.sid, self.run_id, self.cfg = sid, run_id, config
        self.next_poll = 0
        self._waiting = None
        self._wait_until = 0
        self._ready = threading.Event()
        self.manager = config.get("frequency") == ADAPTIVE
        self.batch_equities = self.manager and config.get("market") in ("USStock", "HKStock")
        self.frames = None
        self.features = {}
        self.watch = set()
        self.refresh_universe = False
        self.scanned = False
        self.peak = 0.
        self.trade_account = None
        self.trade_block = ""
        self.verified_at = None
        self.headlines = None
        self.headline_request = None
        self.headline_baseline = None
        self.next_headlines = 0
        self.waiting_research = None
        self.completed_research = None

    def _queued(self, cur, cycle):
        if cur.rowcount == 1:
            run_after_commit(self._request, cycle)

    def _request(self, cycle):
        from app.services.ai_investment_wakeup import enqueue

        self._wait_for(cycle)
        enqueue(self.sid, cycle)

    def _wait_for(self, cycle, age=0):
        self._waiting = cycle
        self._wait_until = time.monotonic() + 300 - float(age)

    def awaiting_result(self):
        return self._waiting is not None and not self._ready.is_set() and time.monotonic() < self._wait_until

    def flag_ready(self, cycle):
        if not cycle or self._waiting != cycle or self._ready.is_set():
            return False
        self._ready.set()
        return True

    def _trade_gate(self):
        from app.services.openapi_brokers.forthright_authorization import authorization_block_reason

        if not self.trade_account:
            return ""
        uid, credential = self.trade_account
        try:
            observation = {}
            reason = authorization_block_reason(user_id=uid, credential_id=credential, observation=observation)
            if observation.get("verified_at"):
                verified_at = datetime.fromisoformat(observation["verified_at"])
                self.verified_at = verified_at if verified_at.tzinfo else None
            return reason
        except Exception:
            return "brokerAccounts.accountUnavailable"

    def rejected(self, ref, symbol, reason):
        from app.services.ai_investment_feedback import rejection

        rejection(self.sid, self.run_id, ref, str(symbol), reason)

    def _quote_keys(self):
        with get_pg_transaction() as db:
            cur = db.cursor()
            cur.execute("""SELECT state, requested_at, EXTRACT(EPOCH FROM NOW()-requested_at) AS age,
                                  decision->'review_minutes' AS review_minutes, decision->'targets' AS targets,
                                  decision->'test_due_seconds' AS test_due_seconds,
                                  decision->'watch' AS watch, decision->'price_levels' AS price_levels,
                                  CASE WHEN state='failed' THEN observation->'previous' END AS prior,
                                  decision->'invalid_streak' AS invalid_streak,
                                  decision->'failure_streak' AS failure_streak, decision->>'failure' AS failure
                           FROM qd_ai_investment_cycles WHERE strategy_id=%s AND run_id=%s""",
                        (self.sid, self.run_id))
            row = cur.fetchone()
        # None requests a batch of all warmed candidates for a scheduled equity review.
        if row and row.get("failure"):
            row = dict(row, decision={"failure": row["failure"], "failure_streak": row["failure_streak"]})
        if self.batch_equities and (scheduled_review(row) or self.refresh_universe or self._reauthorized(row)):
            return None
        if row and "watch" in row:
            alarms = row
            if row["state"] == "failed":
                alarms = failed_watch(row, row.get("prior") or {}) or {}
            self.watch = set(alarms.get("watch") or {}) | set(alarms.get("price_levels") or {})
        if row and row["state"] == "ready" and row["age"] < 300:
            return self.watch | {r["symbol"] for r in row["targets"]}
        return self.watch

    def _observe(self, prices, positions, equity, frames, uid, candidates):
        # The daily feed can replace or append bars without replacing the frames mapping.
        signature = tuple(
            (key, id(frame), len(frame), str(frame.index[-1]), str(frame["close"].iat[-1]),
             str(frame["volume"].iat[-1]) if "volume" in frame else "")
            for key, frame in frames.items() if frame is not None and len(frame) and "close" in frame
        )
        if self.frames is not frames or getattr(self, "_bars", None) != signature:
            self.features = history_features(frames)
            self.frames, self._bars = frames, signature
        pool = universe(self.cfg, uid)
        allowed = pool & {m["key"] for m in candidates if m["market"] == self.cfg["market"]}
        allowed &= self.features.keys()
        held = {p["symbol"] for p in positions if p["size"]}
        if not held <= prices.keys() or any(not k.startswith(self.cfg["market"] + ":") for k in held):
            return None
        current = {k: prices[k] for k in allowed | held if k in prices and math.isfinite(prices[k]) and prices[k] > 0}
        if not held <= current.keys():
            return None
        missing = (allowed & self.features.keys()) - current.keys()
        current.update({k: self.features[k]["close"] for k in missing})
        if not current:
            return None
        state = observation({"instruments": sorted(current)}, current, positions, equity)
        if state:
            state.update(peak_equity=max(self.peak, equity), pool_members=sorted(pool),
                         eligible=sorted(allowed), close_only=sorted(missing),
                         features={k: self.features[k] for k in current if k in self.features})
        return state

    def _can_review(self, tick):
        from app.services.market_schedule import equity_daily_execution_session, equity_order_session_error

        if (not tick.execution_session_open or tick.equity_stop_reason or tick.protected or tick.pending_count
                or not tick.positions_prices_fresh or (not tick.active_prices and (
                    not self.batch_equities or tick.equity_positions))
                or equity_order_session_error(self.cfg["market"], now=tick.risk_timestamp)):
            return False
        return (not self.manager or self.cfg["market"] != "USStock" or
                equity_daily_execution_session("USStock", now=tick.risk_timestamp, opening_delay_minutes=30) is not None)

    def poll_tick(self, tick, lane, candidates, scan_quotes, equity_quotes, mode, frames=None, uid=None,
                  *, latest_tick=None):
        from app.services.strategy_runtime.price_freshness import filter_execution_prices

        prices = tick.active_prices
        expedited = self._ready.is_set()
        if (tick.price_clock < self.next_poll and not expedited) or not self._can_review(tick):
            return [], prices
        if expedited:
            self._waiting = None
            self._ready.clear()
            self.next_poll = tick.price_clock
        if self.trade_account:
            blocked = yield from lane.run(self._trade_gate)
            if blocked != self.trade_block:
                self.trade_block = blocked
                append_strategy_log(self.sid, "warning" if blocked else "info",
                                    blocked or "AI trading authorization restored")
            if blocked:
                self.next_poll = tick.price_clock + 30
                return [], prices
        self.scanned = True
        missing = [item for item in candidates if item["key"] not in prices]
        if self.manager and missing:
            try:
                keys = yield from lane.run(self._quote_keys)
            except Exception as exc:
                self.next_poll = tick.price_clock + 60
                append_strategy_log(self.sid, "warning", f"AI quotes unavailable ({type(exc).__name__})")
                return [], prices
            if keys is None:
                keys = frames or {}
            else:
                self.scanned = False
                if not prices and not keys and frames:
                    keys = {next(iter(frames))}
            missing = [m for m in missing if m["key"] in keys]
        additional, observations = {}, {}
        if missing and (self.manager or mode == "live"):
            additional, observations = yield from lane.run(scan_quotes, missing)
        if lane.invalidated:
            return [], prices
        # A slow scan can yield to several risk ticks. Never pair new quote metadata
        # with the pre-scan marks or compute weights against the pre-scan equity.
        if latest_tick is not None:
            current = latest_tick()
            if current is not tick:
                if not self._can_review(current):
                    return [], current.active_prices
                tick, prices = current, current.active_prices
        if additional or observations or (latest_tick is not None and self.batch_equities):
            equity_quotes.update({k: v for k, v in observations.items() if k not in prices})
            prices = filter_execution_prices(
                {**additional, **prices}, equity_quotes, now=datetime.now(timezone.utc), execution_mode=mode,
            )
        if not prices:
            self.next_poll = tick.price_clock + 30
            return [], prices
        targets = yield from lane.run(self.poll, tick.price_clock, prices, tick.equity_positions,
                                      tick.current_equity, frames, uid, candidates, expedited)
        return targets, prices

    def poll(self, clock, prices, positions, equity, frames=None, uid=None, candidates=None, expedited=False):
        if clock < self.next_poll:
            return []
        self.next_poll = clock + (30 if self.manager else 10)
        try:
            state = (self._observe(prices, positions, equity, frames, uid, candidates) if self.manager
                     else observation(self.cfg, prices, positions, equity))
            if not state:
                return []
            # A completed plan cannot use new headlines. Keep optional I/O on periodic polls.
            if not expedited and (self.batch_equities or (self.manager and self.cfg["market"] == "Crypto")):
                self._check_headlines(clock, state)
            targets = self._exchange(state)
            # Only publish a committed limit to the independent risk loop.
            if "armed_drawdown" in state:
                limit = state["armed_drawdown"]
                self.cfg["manager_drawdown"] = limit
                if equity * 100 <= state["peak_equity"] * (100 - limit):
                    return []
            return targets
        except Exception as exc:
            self.next_poll = clock + 60
            append_strategy_log(self.sid, "warning", f"AI allocation unavailable ({type(exc).__name__})")
            return []

    def _check_headlines(self, clock, state):
        keys = set(state["weights"]) | self.watch
        if not keys and not self.waiting_research:
            return
        try:
            if self.headline_request:
                from app.utils.cache import CacheManager

                cache = CacheManager()
                if self.waiting_research:
                    update = cache.get(f"investment:research:{self.sid}:{self.run_id}:{self.headline_request}")
                    if update and update.get("cycle") == self.waiting_research["cycle"]:
                        self.completed_research = update
                items = cache.get(f"investment:headlines:{self.sid}:{self.run_id}:{self.headline_request}")
                if items is not None:
                    self.headline_request = None
                    self.headlines = items
                    if self.headline_baseline is None:
                        self.headline_baseline = items
            if clock >= self.next_headlines:
                from app.tasks.ai_investment import refresh_headlines

                self.next_headlines = clock + 300
                request_id = uuid.uuid4().hex
                args = (self.sid, self.run_id, request_id, self.cfg["market"], sorted(keys))
                refresh_headlines.apply_async(
                    args=args + (self.waiting_research,) if self.waiting_research else args,
                    queue="maintenance", expires=180, retry=False,
                )
                self.headline_request = request_id
        except Exception:
            self.next_headlines = clock + 300
            self.headline_request = None
        if self.headlines is not None:
            state["headlines"] = [item for item in self.headlines if item[0] in keys]

    def _research_updates(self, previous, state):
        """Only pending, explicitly requested evidence may wake the originating review."""
        self.waiting_research = None
        if not previous or previous["state"] != "consumed" or not self.batch_equities:
            return
        cycle = previous["cycle_id"]
        plan = previous.get("decision") or {}
        active = set(state.get("weights", {})) | self.watch
        pending = [[s, t] for s, t, status, until in plan.get("research_limits", [])
                   if status == "pending" and s in active and not t.startswith("source/") and until > time.time()]
        if not pending:
            return
        self.waiting_research = {"cycle": cycle, "topics": pending[:12]}
        update = self.completed_research
        if update and update.get("cycle") == cycle:
            ready = [item for item in pending if item in update.get("topics", [])]
            if ready:
                state["research_ready"] = ready

    def _discard(self, cur, row, reason):
        from app.services.ai_investment_usage import record_review

        cur.execute("""UPDATE qd_ai_investment_cycles SET state='discarded'
                       WHERE strategy_id=%s AND run_id=%s AND cycle_id=%s""",
                    (self.sid, self.run_id, row["cycle_id"]))
        record_review(self.sid, row["cycle_id"], dict(row, run_id=self.run_id), row["decision"], "discarded", cur=cur)
        append_strategy_log(self.sid, "info", f"AI allocation discarded: {reason}")

    def _reauthorized(self, row):
        if not self.verified_at or not row or not row.get("requested_at"):
            return False
        return (row["requested_at"] < self.verified_at and
                (row["state"] == "ready" or (row.get("decision") or {}).get("failure") == "authorization_required"))

    def _exchange(self, state):
        with get_pg_transaction() as db:
            cur = db.cursor()
            cur.execute("""SELECT 1 FROM pending_orders WHERE strategy_id=%s AND status IN
                           ('pending','processing','sent','syncing','reconciling','submitted','partial',
                            'partially_filled','unknown') LIMIT 1""",
                        (self.sid,))
            if cur.fetchone():
                return []
            if self.manager:
                cur.execute(f"""SELECT *, EXTRACT(EPOCH FROM NOW()-requested_at) AS age
                                FROM qd_ai_investment_cycles c WHERE strategy_id=%s AND run_id=%s
                                AND {ACTIVE} FOR UPDATE""", (self.sid, self.run_id))
                previous = cur.fetchone()
                if previous and previous["state"] in ("queued", "thinking"):
                    self._wait_for(previous["cycle_id"], previous["age"])
                else:
                    self._waiting = None
                memo = (previous or {}).get("decision") or {}
                alarms = memo
                if previous and previous["state"] == "failed":
                    alarms = failed_watch(memo, previous["observation"].get("previous", {})) or {}
                self.watch = set(alarms.get("watch", {})) | set(alarms.get("price_levels", {}))
                restored = self._reauthorized(previous)
                if previous and previous["state"] == "ready" and (restored or previous["age"] >= 300):
                    self._discard(cur, previous, "authorization changed" if restored else "expired")
                    previous["state"] = "discarded"
                if not previous or previous["state"] != "ready":
                    self._research_updates(previous, state)
                    if previous and previous["state"] in ("consumed", "failed") and previous["age"] >= 300:
                        old = previous["observation"].get("headlines", self.headline_baseline)
                        if old is not None and state.get("headlines") and previous["age"] >= 900:
                            state["news_event"] = [item for item in state["headlines"]
                                                   if item not in old][:5]
                        rejected = previous["observation"].get("rejection_streak", 0)
                        if (previous["state"] == "consumed" and memo.get("targets")
                                and previous["age"] >= 900 * 2 ** min(4, rejected)):
                            from app.services.ai_investment_feedback import needs_reassessment

                            state["execution_event"] = needs_reassessment(
                                cur, self.sid, self.run_id, previous["cycle_id"])
                    trigger = "retry" if restored else review_event(previous, state)
                    if not trigger:
                        self.refresh_universe = False
                        return []
                    if self.batch_equities and not self.scanned:
                        self.refresh_universe = True
                        self.next_poll -= 25
                        return []
                    self.refresh_universe = False
                    state["trigger"] = trigger
                    if trigger == "order_update":
                        state["rejection_streak"] = min(4, rejected + 1)
                    state["failure_streak"] = 0 if restored else int(memo.get("failure_streak", 0))
                    state["invalid_streak"] = 0 if restored else int(memo.get("invalid_streak", 0))
                    if "headlines" not in state and previous:
                        baseline = previous["observation"].get("headlines")
                        if baseline is not None:
                            state["headlines"] = baseline
                    state["previous"] = previous_review(previous)
                    if previous:
                        state["research_limits"] = memo.get("research_limits",
                                                             previous["observation"].get("research_limits", []))
                    state["alert_prices"] = alert_baselines(previous)
                    cycle = uuid.uuid4().hex
                    cur.execute("""INSERT INTO qd_ai_investment_cycles AS c
                                (strategy_id,run_id,cycle_id,state,observation) VALUES (%s,%s,%s,'queued',%s)
                                ON CONFLICT(strategy_id) DO UPDATE SET run_id=EXCLUDED.run_id,cycle_id=EXCLUDED.cycle_id,
                                state='queued',requested_at=NOW(),observation=EXCLUDED.observation,decision=NULL
                                WHERE c.run_id<EXCLUDED.run_id OR
                                (c.run_id=EXCLUDED.run_id AND c.cycle_id=%s)""",
                                (self.sid, self.run_id, cycle, json.dumps(state, allow_nan=False),
                                 (previous or {}).get("cycle_id")))
                    self._queued(cur, cycle)
                    return []
            cur.execute(f"""UPDATE qd_ai_investment_cycles c SET state='consumed'
                        WHERE strategy_id=%s AND run_id=%s AND state='ready' AND {ACTIVE}
                        AND requested_at>=NOW()-INTERVAL '5 minutes' RETURNING *""", (self.sid, self.run_id))
            row = cur.fetchone()
            if row:
                self._waiting = None
                self._ready.clear()
                skipped = []
                result = orders(row, state, self.cfg, skipped)
                if skipped:
                    append_strategy_log(self.sid, "info", "AI targets deferred: " + ", ".join(
                        f"{symbol}={reason}" for symbol, reason in skipped))
                if skipped and self.manager:
                    from app.services.ai_investment_feedback import record_deferred

                    record_deferred(cur, self.sid, self.run_id, row["cycle_id"], skipped)
                    decision = dict(row["decision"], deferred=[*row["decision"].get("deferred", []), *skipped])
                    if result:
                        decision["targets"] = [dict(symbol=t["symbol"], pct=t["pct"]) for t in result]
                    cur.execute("""UPDATE qd_ai_investment_cycles SET decision=%s::jsonb
                                   WHERE strategy_id=%s AND run_id=%s AND cycle_id=%s""",
                                (json.dumps(decision), self.sid, self.run_id, row["cycle_id"]))
                    row = dict(row, decision=decision)
                if not result and row["decision"]["targets"]:
                    self._discard(cur, row, "portfolio or prices changed")
                elif self.manager:
                    from app.services.ai_investment_memory import remember

                    if not self.cfg["drawdown"] and not self.cfg.get("manager_drawdown"):
                        arm_drawdown(cur, self.sid, row, state, result)
                    remember(cur, row)
                return result
            if self.manager:
                return []
            cycle = uuid.uuid4().hex
            cur.execute("""INSERT INTO qd_ai_investment_cycles AS c
                        (strategy_id,run_id,cycle_id,state,observation) VALUES (%s,%s,%s,'queued',%s)
                        ON CONFLICT(strategy_id) DO UPDATE SET run_id=EXCLUDED.run_id,cycle_id=EXCLUDED.cycle_id,
                        state='queued',requested_at=NOW(),observation=EXCLUDED.observation,decision=NULL
                        WHERE c.run_id<EXCLUDED.run_id OR
                        (c.run_id=EXCLUDED.run_id AND c.requested_at<=NOW()-%s*INTERVAL '1 second')""",
                        (self.sid, self.run_id, cycle, json.dumps(state, allow_nan=False),
                         INTERVALS[self.cfg["frequency"]]))
            self._queued(cur, cycle)
            return []
