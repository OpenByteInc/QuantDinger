"""Recover only the risk state belonging to a still-open strategy ledger row."""

from __future__ import annotations

import json
import math
from collections import defaultdict
from copy import deepcopy
from time import monotonic

from app.services.strategy_runtime.order_intents import OrderIntentService
from app.utils.db import get_db_connection
from app.utils.logger import get_logger

logger = get_logger(__name__)
_FIELDS = ("specs", "states", "exitTargets", "exitReasons", "exitOrders")
_LEGACY_RULE_KEYS = {
    "stop_loss_price", "stopLossPrice", "take_profit_price", "takeProfitPrice",
    "stop_loss_pct", "take_profit_pct", "trailing_stop_pct", "trailing_stop_points", "time_limit_seconds",
}


def previous_protection(strategy_id, run_id):
    # The immediately preceding generation is a boundary. Never search past a
    # newer empty checkpoint for a matching symbol in an arbitrary old run.
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT prior.id, prior.credential_id,
                   COALESCE(s.state_json->'protection', s.state_json) AS protection
            FROM strategy_runs active
            JOIN LATERAL (
                SELECT * FROM strategy_runs r
                WHERE r.strategy_id = active.strategy_id AND r.id < active.id
                ORDER BY r.id DESC LIMIT 1
            ) prior ON prior.user_id = active.user_id
                  AND prior.credential_id = active.credential_id
                  AND prior.exchange_id = active.exchange_id
                  AND prior.market_type = active.market_type
            JOIN strategy_runtime_state s ON s.strategy_run_id = prior.id
                AND s.strategy_id = active.strategy_id
                AND s.state_key IN ('strategy_v2_session', 'protection')
            WHERE active.strategy_id = %s AND active.id = %s
            ORDER BY (s.state_key = 'strategy_v2_session') DESC LIMIT 1
            """,
            (strategy_id, run_id),
        )
        result = cur.fetchone() or {}
        cur.close()
    return result


def _explicitly_unprotected(raw):
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return False
    return (isinstance(payload, dict) and payload.get("protection") == {}
            and not _LEGACY_RULE_KEYS.intersection(payload))


def _entries_without_rules(strategy_id, run_id, mode, ledger_ids):
    """Confirm an explicit opt-out on the opening fill and every subsequent addition."""
    if not run_id or not ledger_ids or mode not in ("live", "signal"):
        return set()
    if mode == "live":
        prefix = "qd_strategy"
        account = """AND active.credential_id = p.credential_id
                     AND t.credential_id = p.credential_id AND o.credential_id = p.credential_id"""
    else:
        prefix = "qd_strategy_virtual"
        account = ""
    # A missing order is unknown, not an opt-out. Keep unmatched fills in the
    # result and never substitute a previous position's order on the same side.
    placeholders = ", ".join(["%s"] * len(ledger_ids))
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT p.id AS ledger_id, t.type, o.payload_json
            FROM {prefix}_positions p
            JOIN strategy_runs active ON active.id = %s AND active.strategy_id = p.strategy_id
                AND active.user_id = p.user_id
            JOIN {prefix}_trades t ON t.strategy_id = p.strategy_id AND t.user_id = p.user_id
                AND t.market_type = p.market_type AND t.symbol_canonical = p.symbol_canonical
                AND t.type IN ('open_' || p.side, 'add_' || p.side, 'close_' || p.side)
                AND t.id >= (
                    SELECT MAX(first_fill.id) FROM {prefix}_trades first_fill
                    WHERE first_fill.strategy_id = p.strategy_id AND first_fill.user_id = p.user_id
                      AND first_fill.market_type = p.market_type
                      AND first_fill.symbol_canonical = p.symbol_canonical
                      AND first_fill.type = 'open_' || p.side
                )
            LEFT JOIN pending_orders o ON o.id = t.pending_order_id AND o.strategy_id = p.strategy_id
                AND o.user_id = p.user_id AND o.strategy_run_id = p.strategy_run_id
                AND o.strategy_run_id = t.strategy_run_id AND o.execution_mode = %s
                AND o.market_type = p.market_type AND o.signal_type = t.type {account}
            WHERE p.strategy_id = %s AND p.id IN ({placeholders})
              AND p.strategy_run_id > 0 AND p.size > 0 AND p.symbol_canonical <> ''
            """,
            (run_id, mode, strategy_id, *ledger_ids),
        )
        rows = cur.fetchall() or []
        cur.close()
    confirmed = set()
    uncertain = set()
    for row in rows:
        if row["type"].startswith("close_") or not _explicitly_unprotected(row["payload_json"]):
            uncertain.add(row["ledger_id"])
        elif row["type"].startswith("open_"):
            confirmed.add(row["ledger_id"])
    return confirmed - uncertain


def _matches(prior, key, row, identity):
    old = prior.get("protection") or {}
    state = (old.get("states") or {}).get(key) or {}
    if not state or state.get("side") != row["side"] or state.get("symbol") != key:
        return False
    # Signal positions have no credential column. The run pair must still
    # share its credential, and a virtual ledger can never match a live ID.
    if identity.startswith("live:") and int(prior.get("credential_id") or 0) != row.get("ledger_credential", 0):
        return False
    if "ledgerIds" in old:
        return old["ledgerIds"].get(key) == identity
    # Legacy snapshots had no row ID. Require the ledger's owning run, side
    # and cost, never just a matching ticker.
    return (
        row.get("ledger_run") == prior["id"]
        and math.isclose(float(state.get("entry_price") or 0), row["avg_cost"], abs_tol=1e-8)
    )


def _remove_leg(snapshot, key):
    for name in _FIELDS:
        snapshot.get(name, {}).pop(key, None)
    snapshot["exitPending"] = [item for item in snapshot.get("exitPending", []) if item != key]


def _copy_leg(snapshot, prior, key):
    old = prior["protection"]
    _remove_leg(snapshot, key)
    for name in _FIELDS:
        if key in old.get(name, {}):
            snapshot.setdefault(name, {})[key] = deepcopy(old[name][key])
    if key in old.get("exitPending", []):
        snapshot["exitPending"].append(key)
        order = snapshot.get("exitOrders", {}).get(key)
        if order:
            order.setdefault("sourceRun", prior["id"])


class ProtectionContinuity:
    def __init__(self, strategy_id, run_id, mode, restored):
        self.strategy_id = strategy_id
        self.run_id = run_id
        self.mode = mode
        self.prior = None
        saved = (restored or {}).get("protection") or {}
        self.ledger = dict(saved.get("ledgerIds") or {})
        self.unresolved = dict(saved.get("unresolvedLedgerIds") or {})
        self.last_seen = None
        self.entry_retry_at = None
        self.pending = {}
        self.last_critical = None

    def prepare(self, session, positions, *, managed_risk=None):
        identities = {
            key: f"{self.mode}:{row['ledger_id']}"
            for key, row in positions.items()
            if row.get("ledger_id") and abs(row.get("amount", 0)) > 1e-12
        }
        retry = self.entry_retry_at is not None and monotonic() >= self.entry_retry_at
        if identities == self.last_seen and not retry:
            return []
        if not identities:
            self.last_seen = {}
            self.entry_retry_at = None
            self.ledger = {}
            self.unresolved = {}
            return []
        protection = session.session_snapshot().get("protection") or {}
        missing = []
        unresolved = {}
        changed = False
        for key, identity in identities.items():
            if key in self.ledger and self.ledger[key] != identity:
                _remove_leg(protection, key)
                changed = True
            if key in protection.get("states", {}) or key in protection.get("specs", {}):
                continue
            # A completed partial exit can leave an open, deliberately disarmed
            # remainder. A change to another leg must not revive its old rules.
            if self.ledger.get(key) == identity:
                if self.unresolved.get(key) == identity:
                    unresolved[key] = identity
                    if self.last_seen is None:
                        missing.append(key)
                continue
            if self.prior is None:
                try:
                    self.prior = previous_protection(self.strategy_id, self.run_id) if self.run_id else {}
                except Exception:
                    logger.warning("Protection recovery lookup failed for strategy %s", self.strategy_id, exc_info=True)
                    if changed:
                        session.restore_protection_snapshot(protection)
                    # Leave last_seen unchanged so the next tick retries the lookup.
                    return [
                        symbol for symbol, leg in identities.items()
                        if symbol not in protection.get("states", {}) and symbol not in protection.get("specs", {})
                        and (self.ledger.get(symbol) != leg or self.unresolved.get(symbol) == leg)
                    ]
            if _matches(self.prior, key, positions[key], identity):
                _copy_leg(protection, self.prior, key)
                changed = True
            else:
                unresolved[key] = identity
                if self.last_seen is None or self.last_seen.get(key) != identity:
                    missing.append(key)
        if changed:
            session.restore_protection_snapshot(protection)
        # Managed portfolios have independent per-position risk settings. Their
        # recovery must run even when the order itself carried no rules.
        if (missing or retry) and managed_risk is None:
            self._check_entries(positions, unresolved)
            missing = [key for key in missing if key in unresolved]
        self.unresolved = unresolved
        self.ledger = self.last_seen = identities
        self._track_orders(protection)
        return missing

    def _check_entries(self, positions, unresolved):
        ids = {key: positions[key]["ledger_id"] for key in unresolved}
        try:
            optional = _entries_without_rules(self.strategy_id, self.run_id, self.mode, list(ids.values()))
        except Exception:
            logger.warning("Entry protection lookup failed for strategy %s", self.strategy_id, exc_info=True)
            self.entry_retry_at = monotonic() + 30
            return
        self.entry_retry_at = None
        for key, ledger_id in ids.items():
            if ledger_id in optional:
                unresolved.pop(key)

    def _track_orders(self, protection):
        self.pending = defaultdict(list)
        for key in protection.get("exitPending", []):
            order = protection.get("exitOrders", {}).get(key) or {}
            source = int(order.get("sourceRun") or 0)
            if 0 < source < self.run_id and order.get("client_order_id"):
                self.pending[source].append(order["client_order_id"])

    def unresolved_count(self, managed_risk):
        if managed_risk and not (managed_risk.cfg.get("stop") or managed_risk.cfg.get("take")):
            return 0
        return len(self.unresolved)

    def reconcile(self, session):
        for source, refs in self.pending.items():
            service = OrderIntentService(strategy_id=self.strategy_id, strategy_run_id=source)
            statuses = service.statuses_by_client_order_ids(refs)
            if statuses:
                session.context.update_order_statuses(statuses)

    def checkpoint(self, snapshot, store, interval):
        protection = snapshot.get("protection")
        if protection is None:
            return store.save(snapshot, min_interval_seconds=interval)
        self._track_orders(protection)
        protection["ledgerIds"] = self.ledger
        self.unresolved = {
            key: identity for key, identity in self.unresolved.items()
            if key not in protection.get("states", {}) and key not in protection.get("specs", {})
        }
        if self.unresolved:
            protection["unresolvedLedgerIds"] = dict(self.unresolved)
        else:
            protection.pop("unresolvedLedgerIds", None)
        limits = {
            key: (
                state.get("opened_at"), state.get("entry_price"), state.get("disabled_reasons"),
                state.get("highest_price" if state.get("side") == "long" else "lowest_price")
                if state.get("trailing_active") else None,
            )
            for key, state in protection.get("states", {}).items()
        }
        strategy_state = snapshot.get("strategyState") or {}
        # The second purchase or level often has the same protection as
        # the first. Persist its reference even if no risk limit changed.
        robot_progress = tuple(strategy_state.get(key) for key in (
            "dca_cycle_no", "dca_pending_ref", "dca_exit_ref", "dca_order_count",
            "cycle_no", "level_refs", "level_statuses", "final_sweep_ref", "exit_ref",
            "halted_after_stop", "equity_exit_pending",
        ))
        critical = (self.ledger, self.unresolved, protection.get("specs"), limits, protection.get("exitPending"),
                    protection.get("exitOrders"), protection.get("exitTargets"), protection.get("exitReasons"),
                    robot_progress)
        # A restart must not loosen a ratcheted stop or forget a partial exit.
        immediate = critical != self.last_critical
        if store.save(snapshot, min_interval_seconds=0 if immediate else interval):
            self.last_critical = deepcopy(critical)
            return True
        return False
