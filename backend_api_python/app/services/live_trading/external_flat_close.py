"""Record strategy close trades when exchange flat-closes a local leg.

Native TP/SL (algo) / liquidation / manual exchange closes often never create a
``pending_orders`` row, so the private-stream projector cannot attribute them.
Position sync already purges the ghost L3 row; this module also writes the
matching ``close_*`` trade so win-rate / trade history stay honest.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from app.services.live_trading.okx import OkxClient
from app.services.live_trading.exchange_close_history import resolve_exchange_external_close
from app.services.live_trading.fill_accounting import lock_strategy_fills
from app.services.live_trading.records import (
    _fetch_position,
    apply_fill_to_local_position,
    has_recorded_exchange_fill,
    normalize_strategy_symbol,
    record_trade,
)
from app.services.live_trading.symbols import to_okx_swap_inst_id
from app.utils.db import get_db_connection, get_db_transaction
from app.utils.logger import get_logger
from app.utils.strategy_runtime_logs import append_strategy_log
from app.utils.trade_close_reason import (
    EXCHANGE_ADL,
    EXCHANGE_FLAT_RECONCILE,
    EXCHANGE_LIQUIDATION,
    EXCHANGE_NATIVE_CLOSE,
)

logger = get_logger(__name__)

_EPS = 1e-12


def _active_strategy_run_id(strategy_id: int) -> int:
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT id FROM strategy_runs
                WHERE strategy_id = %s
                  AND runtime_status IN ('running', 'recovering', 'paused', 'needs_review')
                ORDER BY id DESC LIMIT 1
                """,
                (int(strategy_id),),
            )
            row = cur.fetchone() or {}
            cur.close()
        return int(row.get("id") or 0)
    except Exception:
        return 0


def trade_side_net_qty(
    strategy_id: int,
    symbol: str,
    side: str,
    strategy_run_id: Optional[int] = None,
) -> float:
    """Net base qty still open on the trade ledger for one side."""
    sid = int(strategy_id or 0)
    sym = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    side_l = str(side or "").strip().lower()
    if sid <= 0 or not sym or side_l not in ("long", "short"):
        return 0.0
    open_types = ("open_long", "add_long") if side_l == "long" else ("open_short", "add_short")
    close_types = ("close_long", "reduce_long") if side_l == "long" else ("close_short", "reduce_short")
    run_id = (
        int(_active_strategy_run_id(sid) or 0)
        if strategy_run_id is None
        else int(strategy_run_id or 0)
    )
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT type, amount
            FROM qd_strategy_trades t
            WHERE strategy_id = %s
              AND UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) = UPPER(%s)
              AND type = ANY(%s)
              AND (%s <= 0 OR strategy_run_id = %s)
              AND NOT EXISTS (
                  SELECT 1 FROM qd_external_position_adjustments a
                  WHERE a.strategy_id = t.strategy_id AND a.symbol = UPPER(COALESCE(NULLIF(t.symbol_canonical, ''), t.symbol))
                    AND a.side = split_part(t.type, '_', 2) AND a.through_trade_id >= t.id
              )
            ORDER BY id ASC
            """,
            (sid, sym, list(open_types) + list(close_types), run_id, run_id),
        )
        rows = cur.fetchall() or []
        cur.close()
    net = 0.0
    for row in rows:
        t = str(row.get("type") or "").strip().lower()
        try:
            qty = float(row.get("amount") or 0.0)
        except Exception:
            qty = 0.0
        if t in open_types:
            net += qty
        elif t in close_types:
            net -= qty
    return net if net > _EPS else 0.0


def _last_open_trade(
    strategy_id: int,
    symbol: str,
    side: str,
    strategy_run_id: int = 0,
) -> Dict[str, Any]:
    sid = int(strategy_id or 0)
    sym = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    side_l = str(side or "").strip().lower()
    open_types = ("open_long", "add_long") if side_l == "long" else ("open_short", "add_short")
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, price, amount, created_at, credential_id, inst_id, market_type,
                   strategy_run_id
            FROM qd_strategy_trades
            WHERE strategy_id = %s
              AND UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) = UPPER(%s)
              AND type = ANY(%s)
              AND (%s <= 0 OR strategy_run_id = %s)
            ORDER BY id DESC
            LIMIT 1
            """,
            (sid, sym, list(open_types), int(strategy_run_id or 0), int(strategy_run_id or 0)),
        )
        row = cur.fetchone() or {}
        cur.close()
    return dict(row) if isinstance(row, dict) else {}


def _already_recorded_fill(
    strategy_id: int,
    exchange_fill_id: str,
    credential_id: Optional[int] = None,
    market_type: str = "",
    symbol: str = "",
    inst_id: str = "",
) -> bool:
    return has_recorded_exchange_fill(
        strategy_id=int(strategy_id),
        exchange_fill_id=str(exchange_fill_id or ""),
        credential_id=credential_id,
        market_type=str(market_type or ""),
        symbol=str(symbol or ""),
        inst_id=str(inst_id or ""),
    )


def _leg_owner_count(
    *,
    strategy_id: int,
    credential_id: int,
    market_type: str,
    symbol: str,
    side: str,
) -> int:
    """Return active local owners for an account leg, including the current strategy."""
    if int(credential_id or 0) <= 0:
        return 1
    sym = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT COUNT(DISTINCT strategy_id) AS owner_count
            FROM qd_strategy_positions
            WHERE credential_id = %s
              AND market_type = %s
              AND UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) = UPPER(%s)
              AND side = %s
              AND COALESCE(size, 0) > 0
            """,
            (
                int(credential_id),
                str(market_type or "swap").strip().lower(),
                sym,
                str(side or "").strip().lower(),
            ),
        )
        row = cur.fetchone() or {}
        cur.close()
    count = int(row.get("owner_count") or 0)
    return max(1, count) if int(strategy_id or 0) > 0 else count


def _pending_close_orders(
    *, credential_id: int, market_type: str, symbol: str, side: str,
) -> list[Dict[str, Any]]:
    """Read account-scoped close identities, including already completed orders."""
    market = str(market_type or "swap").strip().lower()
    markets = ["crypto", "spot"] if market in {"crypto", "spot"} else [market]
    close_types = ["close_long", "reduce_long"] if side == "long" else ["close_short", "reduce_short"]
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT status, exchange_order_id, client_order_id FROM pending_orders
            WHERE credential_id = %s
              AND LOWER(market_type) = ANY(%s)
              AND regexp_replace(UPPER(symbol), '[-/_]', '', 'g') = %s
              AND signal_type = ANY(%s)
              AND execution_mode = 'live'
            """,
            (int(credential_id), markets, normalize_strategy_symbol(symbol).replace("/", ""), close_types),
        )
        rows = cur.fetchall() or []
        cur.close()
    return rows


def _has_managed_close(orders: list[Dict[str, Any]], components: list[Dict[str, Any]]) -> bool:
    """Never use account history to race the pending-order fill writer."""
    for order in orders:
        if order.get("status") in {"processing", "sent", "syncing"}:
            return True
        order_id = str(order.get("exchange_order_id") or "")
        client_id = str(order.get("client_order_id") or "")
        for component in components:
            if order_id and order_id == component.get("exchange_order_id"):
                return True
            # A client ID is evidence only when the venue ID does not contradict
            # it. Never reconstruct ownership by parsing a numeric local ID.
            if (
                client_id and client_id == component.get("client_order_id")
                and (not order_id or order_id == component.get("exchange_order_id"))
            ):
                return True
    return False


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return float(default)


def _parse_okx_ms(value: Any) -> Optional[datetime]:
    try:
        ms = int(float(value))
    except Exception:
        return None
    if ms <= 0:
        return None
    return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)


def resolve_okx_external_close(
    client: Any,
    *,
    symbol: str,
    side: str,
    entry_price: float,
    opened_after: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Best-effort close snapshot from OKX positions-history / fills-history."""
    if not isinstance(client, OkxClient):
        return None
    sym = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    side_l = str(side or "").strip().lower()
    if not sym or side_l not in ("long", "short"):
        return None
    inst_id = to_okx_swap_inst_id(sym)
    entry = _as_float(entry_price)
    opened_ts = None
    if isinstance(opened_after, datetime):
        opened_ts = opened_after if opened_after.tzinfo else opened_after.replace(tzinfo=timezone.utc)

    # Prefer positions-history: one row per fully closed cycle with open/close px.
    try:
        hist = client._signed_request(
            "GET",
            "/api/v5/account/positions-history",
            params={"instType": "SWAP", "instId": inst_id, "limit": "30"},
        )
        rows = (hist or {}).get("data") if isinstance(hist, dict) else []
    except Exception as exc:
        logger.debug("OKX positions-history lookup failed %s: %s", inst_id, exc)
        rows = []

    best: Optional[Dict[str, Any]] = None
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        pos_side = str(row.get("posSide") or "").strip().lower()
        direction = str(row.get("direction") or "").strip().lower()
        row_side = pos_side if pos_side in ("long", "short") else direction
        if row_side and row_side != side_l:
            continue
        open_px = _as_float(row.get("openAvgPx"))
        close_px = _as_float(row.get("closeAvgPx"))
        if close_px <= 0:
            continue
        if entry > 0 and open_px > 0:
            # Match the cycle that started at our local entry.
            if abs(open_px - entry) / max(entry, 1.0) > 0.0005 and abs(open_px - entry) > 1.0:
                continue
        closed_at = _parse_okx_ms(row.get("uTime") or row.get("cTime"))
        if opened_ts and closed_at and closed_at < opened_ts:
            continue
        close_type = str(row.get("type") or "").strip()
        reason = EXCHANGE_NATIVE_CLOSE
        # OKX type: 1/2 ordinary close, 3/4 liquidation, 5/6 partial/full ADL.
        if close_type in {"3", "4"}:
            reason = EXCHANGE_LIQUIDATION
        elif close_type in {"5", "6"}:
            reason = EXCHANGE_ADL
        candidate = {
            "price": close_px,
            "fee": 0.0,
            "fee_ccy": "USDT",
            "exchange_fill_id": "",
            "closed_at": closed_at,
            "close_reason": reason,
            "source": "positions_history",
        }
        if best is None:
            best = candidate
            continue
        prev_closed = best.get("closed_at")
        if closed_at and (not prev_closed or closed_at > prev_closed):
            best = candidate

    try:
        fills = client._signed_request(
            "GET",
            "/api/v5/trade/fills-history",
            params={"instType": "SWAP", "instId": inst_id, "limit": "50"},
        )
        fill_rows = (fills or {}).get("data") if isinstance(fills, dict) else []
    except Exception:
        fill_rows = []

    close_side = "sell" if side_l == "long" else "buy"

    # Enrich fee / fill id from recent fills when positions-history matched.
    if best is not None:
        target_px = _as_float(best.get("price"))
        for fill in fill_rows or []:
            if not isinstance(fill, dict):
                continue
            if str(fill.get("side") or "").strip().lower() != close_side:
                continue
            pos_side = str(fill.get("posSide") or "").strip().lower()
            if pos_side and pos_side not in ("net", side_l):
                continue
            fill_px = _as_float(fill.get("fillPx"))
            if target_px > 0 and fill_px > 0 and abs(fill_px - target_px) / target_px > 0.0005:
                continue
            fill_ts = _parse_okx_ms(fill.get("ts"))
            if opened_ts and fill_ts and fill_ts < opened_ts:
                continue
            fee = abs(_as_float(fill.get("fee")))
            best["fee"] = fee
            best["fee_ccy"] = str(fill.get("feeCcy") or "USDT")
            best["exchange_fill_id"] = str(fill.get("tradeId") or fill.get("fillId") or "")
            if fill_ts:
                best["closed_at"] = fill_ts
            break
        return best

    # Race fallback: positions-history can lag a just-closed fill by a few seconds.
    # Prefer the newest reduce-side fill after our open instead of inventing entry==close.
    fill_best: Optional[Dict[str, Any]] = None
    for fill in fill_rows or []:
        if not isinstance(fill, dict):
            continue
        if str(fill.get("side") or "").strip().lower() != close_side:
            continue
        pos_side = str(fill.get("posSide") or "").strip().lower()
        if pos_side and pos_side not in ("net", side_l):
            continue
        fill_px = _as_float(fill.get("fillPx"))
        if fill_px <= 0:
            continue
        fill_ts = _parse_okx_ms(fill.get("ts"))
        if opened_ts and fill_ts and fill_ts < opened_ts:
            continue
        candidate = {
            "price": fill_px,
            "fee": abs(_as_float(fill.get("fee"))),
            "fee_ccy": str(fill.get("feeCcy") or "USDT"),
            "exchange_fill_id": str(fill.get("tradeId") or fill.get("fillId") or ""),
            "closed_at": fill_ts,
            "close_reason": EXCHANGE_NATIVE_CLOSE,
            "source": "fills_history",
        }
        if fill_best is None:
            fill_best = candidate
            continue
        prev_closed = fill_best.get("closed_at")
        if fill_ts and (not prev_closed or fill_ts > prev_closed):
            fill_best = candidate
    return fill_best


def _gross_close_profit(*, side: str, entry_price: float, close_price: float, amount: float) -> float:
    entry = _as_float(entry_price)
    close = _as_float(close_price)
    qty = _as_float(amount)
    if entry <= 0 or close <= 0 or qty <= 0:
        return 0.0
    if str(side).strip().lower() == "long":
        return (close - entry) * qty
    return (entry - close) * qty


def record_external_flat_close(
    *,
    strategy_id: int,
    symbol: str,
    side: str,
    amount: float,
    entry_price: float,
    close_price: float,
    commission: float = 0.0,
    commission_ccy: str = "USDT",
    close_reason: str = EXCHANGE_NATIVE_CLOSE,
    fill_source: str = "position_sync",
    exchange_fill_id: str = "",
    exchange_order_id: str = "",
    credential_id: int = 0,
    inst_id: str = "",
    market_type: str = "swap",
    strategy_run_id: int = 0,
    created_at: Optional[datetime] = None,
    clear_local_position: bool = True,
) -> int:
    """Persist one external close trade; optionally clear the local L3 leg."""
    sid = int(strategy_id or 0)
    sym = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    side_l = str(side or "").strip().lower()
    qty = _as_float(amount)
    px = _as_float(close_price)
    if sid <= 0 or not sym or side_l not in ("long", "short") or qty <= _EPS or px <= 0:
        return 0

    trade_type = "close_long" if side_l == "long" else "close_short"
    reason = str(close_reason or EXCHANGE_FLAT_RECONCILE).strip() or EXCHANGE_FLAT_RECONCILE
    entry = _as_float(entry_price)
    profit = _gross_close_profit(side=side_l, entry_price=entry, close_price=px, amount=qty)
    fee = abs(_as_float(commission))
    cred = int(credential_id or 0)
    mt = str(market_type or "swap")
    iid = str(inst_id or "")

    with get_db_transaction():
        lock_strategy_fills(sid)
        if exchange_fill_id and _already_recorded_fill(sid, exchange_fill_id, cred, mt, sym, iid):
            return 0

        trade_id = record_trade(
            strategy_id=sid,
            symbol=sym,
            trade_type=trade_type,
            price=px,
            amount=qty,
            commission=fee,
            commission_ccy=str(commission_ccy or "USDT"),
            commission_quote=fee if str(commission_ccy or "USDT").upper() in (
                ("HKD",) if sym.endswith(".HK") else ("", "USDT", "USD")
            ) else None,
            profit=profit,
            close_reason=reason,
            matched_entry_price=entry if entry > 0 else None,
            fill_source=str(fill_source or "position_sync"),
            exchange_fill_id=str(exchange_fill_id or ""),
            exchange_order_id=str(exchange_order_id or ""),
            credential_id=cred,
            inst_id=iid,
            market_type=mt,
            strategy_run_id=int(strategy_run_id or 0),
            fee_status="actual" if fee > 0 else "pending",
            fee_source="rest" if fee > 0 else "",
            created_at=created_at,
        )
        if trade_id > 0 and clear_local_position:
            local = _fetch_position(sid, sym, side_l)
            local_size = _as_float(local.get("size"))
            if local_size > _EPS:
                apply_fill_to_local_position(
                    strategy_id=sid,
                    symbol=sym,
                    signal_type=trade_type,
                    filled=min(local_size, qty),
                    avg_price=px,
                    strategy_run_id=int(strategy_run_id or 0),
                )
    if trade_id > 0:
        try:
            append_strategy_log(
                sid,
                "trade",
                (
                    f"Trade reconciled: {trade_type} {sym} filled={qty:.8f} @ {px:.8f}, "
                    f"profit={profit:.4f}, reason={reason} (source={fill_source})"
                ),
            )
        except Exception:
            pass
    return int(trade_id or 0)


def reconcile_external_flat_closes(
    *,
    strategy_id: int,
    symbol: str,
    side: str,
    client: Any = None,
    fallback_price: float = 0.0,
    credential_id: int = 0,
    inst_id: str = "",
    market_type: str = "swap",
    clear_local_position: bool = True,
) -> int:
    """
    If the trade ledger still shows open qty for a leg that is flat on the
    exchange, write the missing close and optionally clear local size.
    """
    sid = int(strategy_id or 0)
    sym = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    side_l = str(side or "").strip().lower()
    try:
        local = _fetch_position(sid, sym, side_l)
    except Exception:
        local = {}
    run_id = int(local.get("strategy_run_id") or _active_strategy_run_id(sid) or 0)
    residual = trade_side_net_qty(sid, sym, side_l, strategy_run_id=run_id)
    if residual <= _EPS:
        local_size = _as_float(local.get("size"))
        if local_size <= _EPS:
            return 0
        residual = local_size
        entry = _as_float(local.get("entry_price"))
        cred = int(local.get("credential_id") or credential_id or 0)
        iid = str(local.get("inst_id") or inst_id or "")
        mt = str(local.get("market_type") or market_type or "swap")
        legacy_open = _last_open_trade(sid, sym, side_l, strategy_run_id=0)
        if entry <= 0:
            entry = _as_float(legacy_open.get("price"))
        opened_after = legacy_open.get("created_at")
        if isinstance(opened_after, datetime) and opened_after.tzinfo is None:
            opened_after = opened_after.replace(tzinfo=timezone.utc)
    else:
        last_open = _last_open_trade(sid, sym, side_l, strategy_run_id=run_id)
        run_id = int(last_open.get("strategy_run_id") or run_id or 0)
        entry = _as_float(last_open.get("price"))
        if entry <= 0:
            local = _fetch_position(sid, sym, side_l)
            entry = _as_float(local.get("entry_price"))
        cred = int(last_open.get("credential_id") or credential_id or 0)
        iid = str(last_open.get("inst_id") or inst_id or "")
        mt = str(last_open.get("market_type") or market_type or "swap")
        opened_after = last_open.get("created_at")
        if isinstance(opened_after, datetime) and opened_after.tzinfo is None:
            opened_after = opened_after.replace(tzinfo=timezone.utc)

    if _leg_owner_count(
        strategy_id=sid,
        credential_id=cred,
        market_type=mt,
        symbol=sym,
        side=side_l,
    ) > 1:
        logger.warning(
            "[ExternalFlatClose] strategy=%s %s %s has multiple local owners; deferring account-level attribution",
            sid,
            sym,
            side_l,
        )
        return 0

    if cred <= 0:
        return 0
    order_scope = dict(credential_id=cred, market_type=mt, symbol=sym, side=side_l)
    managed_orders = _pending_close_orders(**order_scope)
    if _has_managed_close(managed_orders, []):
        return 0

    snapshot = resolve_exchange_external_close(
        client,
        symbol=sym,
        side=side_l,
        target_qty=residual,
        opened_after=opened_after if isinstance(opened_after, datetime) else None,
        market_type=mt,
        is_recorded=lambda fill_id: _already_recorded_fill(sid, fill_id, cred, mt, sym, iid),
        is_managed_order=lambda component: _has_managed_close(managed_orders, [component]),
    ) or {}
    components = snapshot.get("components") if isinstance(snapshot, dict) else None
    if not isinstance(components, list) or not components:
        logger.warning(
            "[ExternalFlatClose] strategy=%s %s %s residual=%.8f but no exact close-fill set is available; deferring",
            sid,
            sym,
            side_l,
            residual,
        )
        return 0

    # Fetch venue history before taking the same transaction lock as REST/WS
    # writers. Validate the whole batch before posting any component.
    with get_db_transaction():
        lock_strategy_fills(sid)
        if _has_managed_close(_pending_close_orders(**order_scope), components):
            return 0
        if any(_already_recorded_fill(sid, str(row.get("exchange_fill_id") or ""), cred, mt, sym, iid) for row in components):
            return 0
        last_trade_id = 0
        for component in components:
            trade_id = record_external_flat_close(
                strategy_id=sid,
                symbol=sym,
                side=side_l,
                amount=_as_float(component.get("amount")),
                entry_price=entry,
                close_price=_as_float(component.get("price")),
                commission=_as_float(component.get("fee")),
                commission_ccy=str(component.get("fee_ccy") or "USDT"),
                close_reason=str(component.get("close_reason") or EXCHANGE_NATIVE_CLOSE),
                fill_source="position_sync",
                exchange_fill_id=str(component.get("exchange_fill_id") or ""),
                exchange_order_id=str(component.get("exchange_order_id") or ""),
                credential_id=cred,
                inst_id=iid,
                market_type=mt,
                strategy_run_id=run_id,
                created_at=(
                    component.get("closed_at")
                    if isinstance(component.get("closed_at"), datetime)
                    else None
                ),
                clear_local_position=clear_local_position,
            )
            if trade_id:
                last_trade_id = int(trade_id)
    return last_trade_id


def forced_close_reason(
    strategy_id: int,
    *,
    trade_id: int = 0,
    symbol: str = "",
    side: str = "",
    strategy_run_id: int = 0,
) -> str:
    """Return a liquidation/ADL reason for a reconciled external close."""
    sid = int(strategy_id or 0)
    if sid <= 0:
        return ""
    params: list[Any] = [sid]
    filters = ["strategy_id = %s", "close_reason = ANY(%s)"]
    params.append([EXCHANGE_LIQUIDATION, EXCHANGE_ADL])
    if int(trade_id or 0) > 0:
        filters.append("id = %s")
        params.append(int(trade_id))
    else:
        run_id = int(strategy_run_id or 0)
        if run_id > 0:
            filters.append("strategy_run_id = %s")
            params.append(run_id)
        sym = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
        if sym:
            filters.append("UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) = UPPER(%s)")
            params.append(sym)
        side_l = str(side or "").strip().lower()
        if side_l in ("long", "short"):
            filters.append("type = %s")
            params.append("close_long" if side_l == "long" else "close_short")
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"SELECT close_reason FROM qd_strategy_trades WHERE {' AND '.join(filters)} ORDER BY id DESC LIMIT 1",
                tuple(params),
            )
            row = cur.fetchone() or {}
            cur.close()
        return str(row.get("close_reason") or "")
    except Exception:
        return ""
