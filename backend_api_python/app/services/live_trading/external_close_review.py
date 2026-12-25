"""Review a stopped strategy's missing close against fresh account and execution evidence."""

import math
from datetime import datetime, timezone
from decimal import Decimal

from app.services.live_trading.account_positions import list_strategy_allocations_for_account, account_position_market_type
from app.services.live_trading.account_snapshot import fetch_account_snapshot
from app.services.live_trading.exchange_close_history import resolve_exchange_external_close
from app.services.live_trading.external_flat_close import (
    _has_managed_close, _last_open_trade, record_external_flat_close, trade_side_net_qty,
)
from app.services.live_trading.factory import create_client
from app.services.live_trading.fill_accounting import lock_strategy_fills
from app.services.live_trading.position_ownership import canonical_symbol, repair_position_ownership
from app.services.live_trading.records import _fetch_position
from app.services.live_trading.spot_sizing import get_spot_base_holding
from app.services.live_trading.spot_wallet_snapshot import WALLET_DISPLAY_EPSILON
from app.utils.db import get_db_connection, get_db_transaction
from app.utils.db_postgres import run_after_commit
from app.utils.logger import get_logger


logger = get_logger(__name__)
BROKERS = {"alpaca", "ibkr", "forthright", "tiger", "webull"}


class ReviewBlocked(Exception):
    """Expected refusal. Must escape the write transaction."""

    def __init__(self, reason: str = "evidence"):
        super().__init__(reason)
        codes = ("stop", "snapshot", "orders", "balance", "shared", "changed", "evidence")
        self.public_reason = next((code for code in codes if code == reason), "evidence")


def _require(condition, reason="evidence"):
    if not condition:
        raise ReviewBlocked(reason)


def _account_check(context, rows, sid, symbol, side):
    strategy = context["strategy"]
    _require(strategy.get("execution_mode") == "live" and strategy.get("status") in ("stopped", "paused"), "stop")
    venue = context["exchange"]["exchange_id"].lower()
    orders = context.get("open_orders")
    _require(context.get("snapshot_venue") == venue and isinstance(orders, list), "snapshot")
    _require(len(orders) < (100 if venue in ("webull", "tiger") else 500), "orders")
    for order in orders:
        _require(isinstance(order, dict) and order.get("symbol"), "snapshot")
        _require(canonical_symbol(order["symbol"]) != symbol, "orders")
    legs = [r for r in rows if canonical_symbol(r["symbol"]) == symbol]
    _require(legs and all(r["account_qty"] == 0 or r["side"] == side for r in legs), "balance")
    owned = [a for r in legs for a in r["allocations"]]
    _require(len(owned) == 1 and owned[0]["strategy_id"] == sid
             and any(r["side"] == side and r["strategy_qty"] > 0 for r in legs), "shared")
    balance = sum(r["account_qty"] for r in legs)
    _require(0 <= balance < owned[0]["quantity"], "balance")
    return owned[0]["quantity"], balance


def _ledger_check(sid, scope, symbol, side, quantity, *, lock=False):
    cred = scope["credential_id"]
    with get_db_connection() as db:
        cur = db.cursor()
        if lock:
            cur.execute("SELECT pg_advisory_xact_lock(249, %s)", (cred,))
            lock_strategy_fills(sid)
        cur.execute("""
            SELECT status, COALESCE(NULLIF(exchange_config::jsonb->>'credential_id', ''),
                                    exchange_config::jsonb->>'credentials_id') AS credential
            FROM qd_strategies_trading WHERE id = %s AND user_id = %s AND execution_mode = 'live'
            """ + (" FOR UPDATE" if lock else ""), (sid, scope["user_id"]))
        strategy = cur.fetchone() or {}
        _require(strategy.get("status") in ("stopped", "paused") and str(strategy.get("credential")) == str(cred), "stop")
        cur.execute("""
            SELECT 1 FROM qd_strategy_runtime_leases WHERE strategy_id = %s AND lease_expires_at >= NOW()
            UNION ALL SELECT 1 FROM qd_strategy_commands WHERE strategy_id = %s AND status IN ('pending','processing')
            UNION ALL SELECT 1 FROM qd_grid_resting_orders WHERE strategy_id = %s
                AND (status NOT IN ('filled','cancelled','canceled','failed','rejected','expired')
                     OR filled_quantity > processed_fill_qty)
            LIMIT 1
        """, (sid, sid, sid))
        _require(not cur.fetchone(), "orders")
        cur.execute("""
            SELECT status, exchange_order_id, client_order_id, symbol, strategy_id
            FROM pending_orders WHERE (strategy_id = %s OR credential_id = %s) AND execution_mode = 'live'
              AND (status IN ('pending','processing','sent','syncing','reconciling')
                   OR ((strategy_id = %s OR UPPER(symbol) = %s)
                       AND (exchange_order_id <> '' OR client_order_id <> '')))
        """, (sid, cred, sid, symbol))
        orders = [row for row in cur.fetchall() if row["strategy_id"] == sid or canonical_symbol(row["symbol"]) == symbol]
        _require(not any(r["status"] in {"pending", "processing", "sent", "syncing", "reconciling"}
                         for r in orders), "orders")
        if lock:
            cur.execute("SELECT id FROM qd_strategy_positions WHERE strategy_id = %s AND symbol = %s AND side = %s FOR UPDATE",
                        (sid, symbol, side))
            _require(cur.fetchone(), "changed")
        cur.close()

    owners = list_strategy_allocations_for_account(**scope, allowed_symbols={symbol})
    _require(len(owners) == 1 and owners[0]["strategy_id"] == sid and owners[0]["side"] == side, "shared")
    leg = _fetch_position(sid, symbol, side)
    _require(leg and int(leg["credential_id"]) == cred and int(leg["user_id"]) == scope["user_id"]
             and float(leg["size"]) == quantity and math.isfinite(quantity)
             and account_position_market_type(leg["market_type"], scope["exchange_id"]) == scope["market_type"],
             "changed")
    run = int(leg.get("strategy_run_id") or 0)
    opening = _last_open_trade(sid, symbol, side, run)
    if opening:
        _require(int(opening.get("credential_id") or 0) in (0, cred)
                 and int(opening.get("strategy_run_id") or 0) == run, "changed")
    return leg, opening, orders


def _used_ids(credential_id, symbol):
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""
            SELECT exchange_fill_id, exchange_order_id FROM qd_strategy_trades
            WHERE credential_id = %s AND UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) = %s
        """, (credential_id, symbol))
        identities = {value for row in cur.fetchall() for value in (row["exchange_fill_id"], row["exchange_order_id"]) if value}
        cur.close()
    return identities


def _exact_fills(leg, components):
    if not components:
        return False
    ids = [row["exchange_fill_id"] for row in components]
    _require(len(set(ids)) == len(ids) and all(ids))
    now = datetime.now(timezone.utc)
    _require(all(row["closed_at"] <= now and row["price"] > 0 and row["amount"] > 0
                 and all(math.isfinite(row[key]) for key in ("amount", "price", "fee")) for row in components))
    total = sum(Decimal(str(row["amount"])) for row in components)
    return total == Decimal(str(leg["size"]))


def _post_fills(scope, leg, components):
    sid, symbol, side = leg["strategy_id"], leg["symbol"], leg["side"]
    for fill in components:
        trade_id = record_external_flat_close(
            strategy_id=sid, symbol=symbol, side=side, amount=fill["amount"], entry_price=float(leg["entry_price"]),
            close_price=fill["price"], commission=fill["fee"], commission_ccy=fill["fee_ccy"],
            close_reason=fill["close_reason"], fill_source="external_close_review",
            exchange_fill_id=fill["exchange_fill_id"], exchange_order_id=fill["exchange_order_id"],
            credential_id=scope["credential_id"], inst_id=leg.get("inst_id") or "", market_type=leg["market_type"],
            strategy_run_id=leg["strategy_run_id"], created_at=fill["closed_at"],
        )
        _require(trade_id, "changed")
    _require(not _fetch_position(sid, symbol, side), "changed")


def _release_inventory(scope, leg, remaining):
    # A wallet transfer or conversion is evidence of quantity only. Never invent a fill or P&L.
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("""
            INSERT INTO qd_external_position_adjustments
                (position_id, user_id, strategy_id, strategy_run_id, credential_id, exchange_id,
                 market_type, symbol, side, quantity, entry_price, remaining_qty, through_trade_id)
            SELECT p.id, p.user_id, p.strategy_id, p.strategy_run_id, p.credential_id, %s,
                   p.market_type, p.symbol, p.side, p.size, p.entry_price, %s,
                   COALESCE((SELECT MAX(id) FROM qd_strategy_trades WHERE strategy_id = p.strategy_id), 0)
              FROM qd_strategy_positions p
             WHERE p.id = %s AND p.user_id = %s AND p.strategy_id = %s AND p.credential_id = %s
        """, (scope["exchange_id"], remaining, leg["id"], scope["user_id"], leg["strategy_id"], scope["credential_id"]))
        _require(cur.rowcount == 1, "changed")
        cur.execute("DELETE FROM qd_strategy_positions WHERE id = %s AND user_id = %s AND strategy_id = %s",
                    (leg["id"], scope["user_id"], leg["strategy_id"]))
        _require(cur.rowcount == 1, "changed")
        cur.close()


def _check_htx_orders(client, symbol, market):
    from app.services.live_trading.symbols import to_htx_contract_code, to_htx_spot_symbol

    if market == "spot":
        reply = client._spot_private_request("GET", "/v1/order/openOrders", params={
            "account-id": client._get_spot_account_id(), "symbol": to_htx_spot_symbol(symbol),
        })
        orders = reply.get("data")
    else:
        path = "swap_openorders" if client.margin_mode == "isolated" else "swap_cross_openorders"
        reply = client._swap_private_request_raw("POST", "/linear-swap-api/v1/" + path,
                                                 json_body={"contract_code": to_htx_contract_code(symbol)})
        orders = (reply.get("data") or {}).get("orders")
    _require(reply.get("status") == "ok" and orders == [], "orders")


def _verify_inventory(client, scope, symbol, balance):
    venue, market = scope["exchange_id"], scope["market_type"]
    if venue == "htx":
        _check_htx_orders(client, symbol, market)
    if market == "spot" and venue not in BROKERS:
        from app.services.pending_orders.order_quantities import spot_exit_below_minimum

        holding = get_spot_base_holding(client, symbol=symbol, strict=True, require_available=True)
        total = holding["total"]
        _require(total == holding["available"] and
                 (total == balance or (balance == 0 and 0 < total <= WALLET_DISPLAY_EPSILON)), "balance")
        _require(total == 0 or spot_exit_below_minimum(
            client, exchange_id=venue, symbol=symbol, quantity=total), "balance")
        return total
    else:
        _require(balance == 0, "balance")
        snapshot = fetch_account_snapshot(user_id=scope["user_id"], credential_id=scope["credential_id"])
        _require(snapshot.get("exchange_id") == venue and not any(
            snapshot.get(k) for k in ("partial", "warnings", "error")), "snapshot")
        positions = snapshot.get(market + "_positions")
        _require(isinstance(positions, list) and all(
            row.get("symbol") and canonical_symbol(row["symbol"]) != symbol for row in positions), "balance")
        orders = snapshot.get("open_orders")
        _require(isinstance(orders, list) and len(orders) < (100 if venue in ("webull", "tiger") else 500)
                 and all(row.get("symbol") and canonical_symbol(row["symbol"]) != symbol for row in orders), "orders")
        return balance


def review_external_close(*, strategy_id, user_id, rows, context, symbol, side):
    sid = int(strategy_id)
    quantity, balance = _account_check(context, rows, sid, symbol, side)
    scope = dict(user_id=user_id, credential_id=context["credential_id"], market_type=context["market_type"],
                 exchange_id=context["snapshot_venue"])
    leg, opening, orders = _ledger_check(sid, scope, symbol, side, quantity)
    venue = scope["exchange_id"]
    client = create_client(context["exchange"], market_type=scope["market_type"], user_id=user_id)
    fills = []
    run = int(leg.get("strategy_run_id") or 0)
    if (not balance and isinstance(opening.get("created_at"), datetime) and float(leg["entry_price"]) > 0
            and math.isclose(trade_side_net_qty(sid, symbol, side, run), quantity, rel_tol=1e-12)):
        used = _used_ids(scope["credential_id"], symbol)
        evidence = resolve_exchange_external_close(
            client, symbol=symbol, side=side, target_qty=quantity, opened_after=opening["created_at"],
            market_type=scope["market_type"], review_venue=venue, is_recorded=used.__contains__,
            is_managed_order=lambda row: _has_managed_close(orders, [row]),
        )
        fills = (evidence or {}).get("components") or []
    balance = _verify_inventory(client, scope, symbol, balance)
    with get_db_transaction():
        current, latest, orders = _ledger_check(sid, scope, symbol, side, quantity, lock=True)
        _require(all(current[key] == leg[key] for key in ("id", "strategy_run_id", "entry_price", "inst_id"))
                 and opening == latest, "changed")
        if not balance and _exact_fills(leg, fills):
            used = _used_ids(scope["credential_id"], symbol)
            _require(not _has_managed_close(orders, fills) and not any(
                r["exchange_fill_id"] in used or r["exchange_order_id"] in used for r in fills), "changed")
            _post_fills(scope, current, fills)
            status = "reconciled"
        else:
            _release_inventory(scope, current, balance)
            status = "adjusted"
        repair_position_ownership(**scope, symbol=symbol, side=side, account_qty=balance, strategy_qty=0, action="recheck")
        run_after_commit(logger.info, "External position reconciliation strategy=%s symbol=%s side=%s "
                         "qty=%s remaining=%s result=%s", sid, symbol, side, quantity, balance, status)
    return {"status": status}
