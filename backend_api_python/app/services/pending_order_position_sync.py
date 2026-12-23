"""Exchange position reconciliation for the pending-order runtime."""

from __future__ import annotations

import math
import os
import time
from typing import Any, Dict, List, Optional

from app.services.exchange_execution import (
    load_strategy_configs,
    resolve_exchange_config,
    safe_exchange_config_for_log,
)
from app.services.live_trading.account_positions import (
    account_legs_from_exchange_maps,
    sync_account_positions,
)
from app.services.live_trading.base import is_file_descriptor_exhausted
from app.services.live_trading.binance import BinanceFuturesClient
from app.services.live_trading.bitget import BitgetMixClient
from app.services.live_trading.bybit import BybitClient
from app.services.live_trading.factory import create_client
from app.services.live_trading.gate import GateStockClient, GateUsdtFuturesClient
from app.services.live_trading.htx import HtxClient
from app.services.live_trading.leg_context import credential_id_from_exchange_config
from app.services.live_trading.okx import OkxClient
from app.services.live_trading.position_row_parse import require_position_rows
from app.services.live_trading.position_valuation import position_valuation
from app.services.live_trading.position_ownership import (
    refresh_account_ownership_from_snapshot,
)
from app.services.live_trading.records import (
    _delete_position,
    _fetch_position,
    lookup_exchange_side_qty,
    normalize_strategy_symbol,
    strategy_allowed_symbols,
)
from app.services.pending_orders.position_sync_cache import (
    exchange_sync_backoff_sec,
    get_position_sync_snapshot,
    is_exchange_rate_limit_error,
    is_exchange_sync_backoff,
    position_sync_cache_key,
    set_exchange_sync_backoff,
    set_position_sync_snapshot,
)
from app.services.pending_orders.live_order_support import bind_instrument_product_contract
from app.services.pending_orders.alpaca_sync_persistence import STOCK_BROKERS
from app.services.strategy_lifecycle import (
    auto_stop_live_strategy,
    is_fatal_exchange_error,
    should_skip_position_sync,
)
from app.services.strategy_runtime.exit_residuals import reconcile_spot_exit_residuals
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.utils.request_priority import request_priority

logger = get_logger(__name__)

IBKRClient = None
AlpacaClient = None
FutuClient = None
_POSITION_SYNC_FD_BACKOFF_UNTIL = 0.0


def _record_flat_leg_ownership_state(
    *,
    strategy_id: int,
    strategy_config: Dict[str, Any],
    symbol: str,
    side: str,
    strategy_qty: Optional[float] = None,
    broker_pending: bool = False,
) -> None:
    """Persist an account-shortfall block while an external flat close is unresolved."""
    row = _fetch_position(int(strategy_id), str(symbol), str(side))
    qty = float(row.get("size") or 0.0) if strategy_qty is None else float(strategy_qty or 0.0)
    credential_id = int(row.get("credential_id") or 0)
    if credential_id <= 0:
        return
    market_type = str(row.get("market_type") or "swap").strip().lower()
    exchange_config = (
        strategy_config.get("exchange_config")
        if isinstance(strategy_config.get("exchange_config"), dict)
        else {}
    )
    exchange_id = str(
        exchange_config.get("exchange_id")
        or exchange_config.get("exchangeId")
        or strategy_config.get("exchange_id")
        or ""
    ).strip().lower()
    from app.services.live_trading.position_ownership import (
        evaluate_and_record_ownership,
        ownership_log_message,
    )
    from app.utils.strategy_runtime_logs import append_strategy_log

    snapshot = evaluate_and_record_ownership(
        user_id=int(row.get("user_id") or strategy_config.get("user_id") or 1),
        credential_id=credential_id,
        exchange_id=exchange_id,
        market_type=market_type,
        symbol=str(symbol),
        side=str(side),
        account_qty=0.0,
        strategy_qty=max(0.0, qty),
        inst_id=str(row.get("inst_id") or ""),
    )
    if not snapshot.allowed and snapshot.should_log:
        message = ownership_log_message(snapshot)
        if broker_pending:
            message += " Broker order reconciliation pending."
        append_strategy_log(int(strategy_id), "warning" if broker_pending else "error", message)


def _local_strategy_position_legs(
    strategy_id: int,
    allowed_symbols: set[str],
) -> List[tuple[str, str]]:
    allowed = {
        normalize_strategy_symbol(str(symbol or "")).upper()
        for symbol in allowed_symbols
        if normalize_strategy_symbol(str(symbol or ""))
    }
    if not allowed:
        return []

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT symbol, side
            FROM qd_strategy_positions
            WHERE strategy_id = %s
              AND COALESCE(size, 0) > 0
              AND side IN ('long', 'short')
            """,
            (int(strategy_id),),
        )
        rows = cur.fetchall() or []
        cur.close()

    output: List[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for row in rows:
        symbol = normalize_strategy_symbol(str(row.get("symbol") or ""))
        side = str(row.get("side") or "").strip().lower()
        if not symbol or side not in ("long", "short"):
            continue
        if symbol.upper() not in allowed:
            continue
        key = (symbol, side)
        if key in seen:
            continue
        seen.add(key)
        output.append(key)
    return output


def _purge_flat_grace_sec() -> float:
    """Guard window after an open/add fill during which a flat exchange snapshot must not purge L3."""
    try:
        return max(0.0, float(os.getenv("POSITION_SYNC_PURGE_GRACE_SEC", "120")))
    except Exception:
        return 120.0


def _recent_open_fill_symbols(strategy_id: int, grace_sec: float) -> set[tuple[str, str]]:
    """Return (symbol, side) legs that had an open/add fill within the grace window."""
    if grace_sec <= 0:
        return set()
    sid = int(strategy_id or 0)
    if sid <= 0:
        return set()
    out: set[tuple[str, str]] = set()
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                """
                SELECT symbol, type
                FROM qd_strategy_trades
                WHERE strategy_id = %s
                  AND type IN ('open_long', 'open_short', 'add_long', 'add_short')
                  AND created_at >= NOW() - (%s * INTERVAL '1 second')
                """,
                (sid, grace_sec),
            )
            rows = cur.fetchall() or []
            cur.close()
    except Exception as exc:
        logger.warning("[PositionSync] recent open fill lookup failed sid=%s: %s", sid, exc)
        return out
    for row in rows:
        symbol = normalize_strategy_symbol(str(row.get("symbol") or ""))
        if not symbol:
            continue
        t = str(row.get("type") or "").strip().lower()
        side = "short" if "short" in t else "long" if "long" in t else ""
        if side:
            out.add((symbol.upper(), side))
    return out


def _unsettled_broker_symbols(strategy_id: int) -> set[str]:
    """A flat account snapshot can precede the corresponding strategy fill."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT DISTINCT symbol FROM pending_orders
            WHERE strategy_id = %s AND execution_mode = 'live'
              AND status IN ('processing', 'sent', 'syncing', 'reconciling')
            """,
            (strategy_id,),
        )
        rows = cur.fetchall() or []
        cur.close()
    return {normalize_strategy_symbol(row["symbol"]).upper() for row in rows if row.get("symbol")}


def _traded_symbols(strategy_id: int) -> set[str]:
    # Narrow the missing-close scan before doing side- and run-specific accounting.
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT DISTINCT UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) AS symbol
            FROM qd_strategy_trades WHERE strategy_id = %s
            AND type IN ('open_long', 'open_short', 'add_long', 'add_short')
            """,
            (strategy_id,),
        )
        rows = cur.fetchall() or []
        cur.close()
    return {row["symbol"] for row in rows}


def _purge_flat_strategy_positions_from_exchange(
    *,
    strategy_id: int,
    strategy_config: Dict[str, Any],
    exch_size: Dict[str, Dict[str, float]],
    client: Any = None,
    snapshot_from_cache: bool = False,
    exchange_id: str = "",
    eps: float = 1e-12,
) -> int:
    """
    Remove local L3 strategy legs only when a fresh exchange snapshot confirms
    that the corresponding exchange leg is flat.

    Before deleting a flat local leg, write a ``close_*`` trade when the strategy
    trade ledger still shows residual open size (native protection closes are
    otherwise invisible to the UI).

    A short grace window protects against a transient flat snapshot racing a
    just-executed open/add fill.
    """
    try:
        enabled = str(os.getenv("POSITION_SYNC_PURGE_FLAT_LEDGER", "true")).strip().lower()
    except Exception:
        enabled = "false"
    if enabled in {"0", "false", "no", "off"}:
        return 0

    sid = int(strategy_id or 0)
    if sid <= 0:
        return 0
    if snapshot_from_cache:
        # The snapshot cache TTL (POSITION_SYNC_CACHE_TTL_SEC / INTERVAL) can exceed the
        # purge grace window, so a cached snapshot may predate a live fill on the venue.
        logger.debug(
            "[PositionSync] Strategy %s skips flat-leg purge: snapshot served from cache.", sid
        )
        return 0
    allowed = strategy_allowed_symbols(strategy_config or {}, strategy_id=sid)
    if not allowed:
        return 0

    unsettled = _unsettled_broker_symbols(sid) if exchange_id in (*STOCK_BROKERS, "ibkr") else set()
    grace_sec = _purge_flat_grace_sec()
    recent_open = _recent_open_fill_symbols(sid, grace_sec)
    forced_stop_reason = ""

    def stop_after_forced_close(
        *,
        trade_id: int = 0,
        symbol: str,
        side: str,
        strategy_run_id: int = 0,
    ) -> None:
        nonlocal forced_stop_reason
        if forced_stop_reason:
            return
        from app.services.live_trading.external_flat_close import forced_close_reason

        close_reason = forced_close_reason(
            sid,
            trade_id=int(trade_id or 0),
            symbol=symbol,
            side=side,
            strategy_run_id=int(strategy_run_id or 0),
        )
        if not close_reason:
            return
        forced_stop_reason = close_reason
        from app.services.strategy_lifecycle import auto_stop_live_strategy

        auto_stop_live_strategy(
            sid,
            close_reason,
            source="position_sync_forced_close",
        )

    deleted = 0
    for symbol, side in _local_strategy_position_legs(sid, allowed):
        if lookup_exchange_side_qty(exch_size or {}, symbol, side) > eps:
            continue
        if unsettled and normalize_strategy_symbol(symbol).upper() in unsettled:
            # Keep the strict ownership block, but never book a second, external close.
            _record_flat_leg_ownership_state(
                strategy_id=sid, strategy_config=strategy_config, symbol=symbol, side=side, broker_pending=True,
            )
            logger.info("[PositionSync] Deferring flat check for pending broker fill strategy=%s symbol=%s", sid, symbol)
            continue
        if (symbol.upper(), side) in recent_open:
            logger.info(
                "[PositionSync] Strategy %s keeps leg %s %s: open fill within grace window (%.0fs)",
                sid,
                symbol,
                side,
                grace_sec,
            )
            continue
        from app.services.live_trading.external_flat_close import (
            reconcile_external_flat_closes,
            trade_side_net_qty,
        )

        try:
            local_position = _fetch_position(sid, symbol, side)
        except Exception:
            local_position = {}
        if trade_side_net_qty(
            sid,
            symbol,
            side,
            strategy_run_id=int(local_position.get("strategy_run_id") or 0),
        ) <= eps:
            # An earlier tick already recorded this close but did not drop the leg (for
            # example the delete raised). Re-reconciling would write a second close for the
            # same size and double-count the PnL, so only the stale leg is removed here.
            logger.warning(
                "[PositionSync] Strategy %s dropping already-reconciled leg %s %s.",
                sid,
                symbol,
                side,
            )
            try:
                _record_flat_leg_ownership_state(
                    strategy_id=sid,
                    strategy_config=strategy_config,
                    symbol=symbol,
                    side=side,
                    strategy_qty=0.0,
                )
            except Exception:
                pass
            _delete_position(sid, symbol, side)
            stop_after_forced_close(
                symbol=symbol,
                side=side,
                strategy_run_id=int(local_position.get("strategy_run_id") or 0),
            )
            deleted += 1
            continue

        trade_id = 0
        try:
            trade_id = reconcile_external_flat_closes(
                strategy_id=sid,
                symbol=symbol,
                side=side,
                client=client,
                clear_local_position=True,
            )
            if trade_id:
                logger.warning(
                    "[PositionSync] Strategy %s recorded external flat close trade_id=%s for %s %s",
                    sid,
                    trade_id,
                    symbol,
                    side,
                )
                stop_after_forced_close(
                    trade_id=trade_id,
                    symbol=symbol,
                    side=side,
                )
        except Exception as reconcile_err:
            logger.warning(
                "[PositionSync] Strategy %s failed external flat close reconcile for %s %s: %s",
                sid,
                symbol,
                side,
                reconcile_err,
            )
        if not trade_id:
            # Without a recorded close the venue may still hold the position (non-OKX
            # venues have no close snapshot yet), so purging would lose real inventory.
            logger.warning(
                "[PositionSync] Strategy %s keeps leg %s %s: exchange flat but no close trade "
                "could be attributed; refusing to purge an unattributed leg.",
                sid,
                symbol,
                side,
            )
            try:
                _record_flat_leg_ownership_state(
                    strategy_id=sid,
                    strategy_config=strategy_config,
                    symbol=symbol,
                    side=side,
                )
            except Exception as ownership_err:
                logger.warning(
                    "[PositionSync] Strategy %s failed to persist flat-leg ownership block for %s %s: %s",
                    sid,
                    symbol,
                    side,
                    ownership_err,
                )
            continue
        try:
            _record_flat_leg_ownership_state(
                strategy_id=sid,
                strategy_config=strategy_config,
                symbol=symbol,
                side=side,
                strategy_qty=0.0,
            )
        except Exception:
            pass
        _delete_position(sid, symbol, side)
        deleted += 1

    # Heal cases where L3 was already purged but trade ledger still shows open qty.
    try:
        from app.services.live_trading.external_flat_close import (
            reconcile_external_flat_closes,
            trade_side_net_qty,
        )

        traded = _traded_symbols(sid) if len(allowed) >= 32 else None
        for symbol in allowed:
            sym = normalize_strategy_symbol(str(symbol or ""))
            if not sym or sym.upper() in unsettled or (traded is not None and sym.upper() not in traded):
                continue
            for side in ("long", "short"):
                if (sym.upper(), side) in recent_open:
                    continue
                if lookup_exchange_side_qty(exch_size or {}, sym, side) > eps:
                    continue
                if trade_side_net_qty(sid, sym, side) <= eps:
                    continue
                trade_id = reconcile_external_flat_closes(
                    strategy_id=sid,
                    symbol=sym,
                    side=side,
                    client=client,
                    clear_local_position=False,
                )
                if trade_id:
                    logger.warning(
                        "[PositionSync] Strategy %s backfilled missing close trade_id=%s for %s %s",
                        sid,
                        trade_id,
                        sym,
                        side,
                    )
                    stop_after_forced_close(
                        trade_id=trade_id,
                        symbol=sym,
                        side=side,
                    )
    except Exception as heal_err:
        logger.warning(
            "[PositionSync] Strategy %s missing-close heal failed: %s",
            sid,
            heal_err,
        )
    return deleted



def _position_sync_fd_backoff_sec() -> float:
    try:
        return max(30.0, float(os.getenv("POSITION_SYNC_FD_BACKOFF_SEC", "90")))
    except Exception:
        return 90.0


def _is_position_sync_fd_backoff_active() -> bool:
    return time.time() < float(_POSITION_SYNC_FD_BACKOFF_UNTIL or 0.0)


def _activate_position_sync_fd_backoff(reason: str) -> None:
    global _POSITION_SYNC_FD_BACKOFF_UNTIL
    seconds = _position_sync_fd_backoff_sec()
    _POSITION_SYNC_FD_BACKOFF_UNTIL = time.time() + seconds
    logger.error(
        "[PositionSync] process file descriptors exhausted; pausing exchange position sync for %ss. error=%s",
        int(seconds),
        reason,
    )


class PendingOrderPositionSyncMixin:
    @request_priority()
    def _sync_positions_best_effort(self, target_strategy_id: Optional[int] = None) -> None:
        """
        Refresh the account-level exchange mirror, and drop L3 strategy legs that a fresh
        exchange snapshot confirms are flat - after recording the matching close trade.

        L1 account positions come from exchange snapshots. L3 strategy positions are
        produced only by strategy-owned fills, including fill-ledger strategies; a leg is
        only dropped when its close can be attributed to this strategy.
        """
        if _is_position_sync_fd_backoff_active():
            logger.debug("[PositionSync] skipped: file-descriptor backoff active")
            return

        # 1) Load local positions (filtered if target_strategy_id is provided).
        logger.debug(f"[PositionSync] Entering _sync_positions_best_effort for target={target_strategy_id}")
        with get_db_connection() as db:
            cur = db.cursor()
            if target_strategy_id:
                cur.execute(
                    "SELECT id, strategy_id, symbol, side, size, entry_price FROM qd_strategy_positions WHERE strategy_id = %s ORDER BY updated_at DESC",
                    (int(target_strategy_id),)
                )
            else:
                cur.execute("SELECT id, strategy_id, symbol, side, size, entry_price FROM qd_strategy_positions ORDER BY updated_at DESC")
            rows = cur.fetchall() or []
            cur.close()

        # Removed early return to allow syncing active strategies even if local DB is empty.
        # if not rows and not target_strategy_id:
        #    return

        # Group by strategy_id for efficient exchange queries.
        sid_to_rows: Dict[int, List[Dict[str, Any]]] = {}
        for r in rows:
            sid = int(r.get("strategy_id") or 0)
            if sid <= 0:
                continue
            sid_to_rows.setdefault(sid, []).append(r)

        # If targeted sync but no local rows found, we assume user might have opened position externally
        # but DB is empty. However, without knowing *which* symbol to check, we can't easily auto-discover
        # unless we fetch ALL positions from exchange for that strategy.
        # But `load_strategy_configs(sid)` gives us the exchange keys.
        # If target_strategy_id is set but sid_to_rows is empty, add it so the
        # logic below still enters and calls client.get_positions().
        if target_strategy_id and target_strategy_id not in sid_to_rows:
             sid_to_rows[target_strategy_id] = []

        # [Log Fix] Load all ACTIVE LIVE strategies to ensure we sync/log them even if local DB is empty.
        # Otherwise, if we have no local positions, we would silently skip the exchange check.
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                # Fetch all strategies configured for LIVE execution
                cur.execute("SELECT id FROM qd_strategies_trading WHERE status = 'running' AND execution_mode = 'live'")
                active_rows = cur.fetchall() or []
                cur.close()

            logger.debug(f"[PositionSync] Found {len(active_rows)} active live strategies in DB.")
            for _ar in active_rows:
                _sid = int(_ar.get("id") or 0)
                if _sid <= 0 or should_skip_position_sync(_sid):
                    continue
                if _sid not in sid_to_rows:
                    if target_strategy_id and target_strategy_id != _sid:
                        continue
                    sid_to_rows[_sid] = []
        except Exception as e:
            logger.error(f"Failed to load active strategies for sync: {e}", exc_info=True)

        # 2) Reconcile per strategy
        for sid, plist in sid_to_rows.items():
            if target_strategy_id and sid != target_strategy_id:
                continue
            if should_skip_position_sync(int(sid)):
                continue
            try:
                sc = load_strategy_configs(int(sid))
                strategy_status = str(sc.get("status") or "").strip().lower()
                if strategy_status != "running":
                    logger.debug(
                        "[PositionSync] Strategy %s skipped: status='%s'",
                        sid,
                        strategy_status,
                    )
                    continue
                exec_mode = (sc.get("execution_mode") or "").strip().lower()
                if exec_mode != "live":
                    logger.debug(f"[PositionSync] Strategy {sid} skipped: execution_mode='{exec_mode}'")
                    continue
                sync_user_id = int(sc.get("user_id") or 1)
                exchange_config = resolve_exchange_config(sc.get("exchange_config") or {}, user_id=sync_user_id)
                safe_cfg = safe_exchange_config_for_log(exchange_config)

                # Signal mode may not have an exchange configured.
                exchange_id = str(exchange_config.get("exchange_id") or "").strip().lower()
                if not exchange_id:
                    logger.debug(f"[PositionSync] Strategy {sid} skipped: exchange_id is empty (signal mode or no exchange config)")
                    continue

                market_type = (sc.get("market_type") or exchange_config.get("market_type") or "swap")
                market_type = str(market_type or "swap").strip().lower()
                if market_type in ("futures", "future", "perp", "perpetual"):
                    market_type = "swap"
                if exchange_id == "alpaca":
                    market_type = "spot"

                trading_config = (
                    sc.get("trading_config") if isinstance(sc.get("trading_config"), dict) else {}
                )
                instrument_products = trading_config.get("instrument_products") or []
                product = next(
                    (
                        item
                        for item in instrument_products
                        if isinstance(item, dict)
                        and str(item.get("product_type") or "crypto").strip().lower() != "crypto"
                        and str(item.get("exchange_id") or "").strip().lower() == exchange_id
                        and str(item.get("market_type") or "spot").strip().lower() == market_type
                    ),
                    None,
                )
                if product:
                    exchange_config = bind_instrument_product_contract(
                        exchange_config,
                        trading_config,
                        symbol=str(product.get("symbol") or ""),
                        exchange_id=exchange_id,
                        market_type=market_type,
                    )

                # Get strategy's trading symbol(s) to filter positions
                # Only sync positions for symbols that this strategy actually trades
                # Lazy import IBKR / Alpaca clients here so the elif chain
                # below can rely on isinstance() checks without paying the import
                # cost on systems that don't ship those broker libs.
                global IBKRClient
                if IBKRClient is None:
                    try:
                        from app.services.ibkr_trading import IBKRClient as _IBKRClient
                        IBKRClient = _IBKRClient
                    except ImportError:
                        pass

                global AlpacaClient
                if AlpacaClient is None:
                    try:
                        from app.services.alpaca_trading import AlpacaClient as _AlpacaClient
                        AlpacaClient = _AlpacaClient
                    except ImportError:
                        pass

                global FutuClient
                if FutuClient is None:
                    try:
                        from app.services.futu_trading import FutuClient as _FutuClient
                        FutuClient = _FutuClient
                    except ImportError:
                        pass

                cache_key = position_sync_cache_key(sync_user_id, exchange_id, market_type, exchange_config)
                cached_snap = get_position_sync_snapshot(cache_key)
                snapshot_started_at = 0.0
                exch_size: Dict[str, Dict[str, float]] = {}
                exch_entry_price: Dict[str, Dict[str, float]] = {}
                exch_inst_id: Dict[str, Dict[str, str]] = {}
                valuations = {}
                client = None

                if cached_snap is not None:
                    exch_size, exch_entry_price, exch_inst_id, valuations = cached_snap
                else:
                    snapshot_started_at = time.time()
                    if is_exchange_sync_backoff(cache_key):
                        logger.warning(
                            "[PositionSync] Strategy %s skipped: %s %s sync backoff active",
                            sid,
                            exchange_id,
                            market_type,
                        )
                        continue

                    # Try to create the client; skip strategies with invalid exchange config.
                    try:
                        client = create_client(
                            exchange_config,
                            market_type=market_type,
                            user_id=sync_user_id,
                            need_quote=str(exchange_id or "").strip().lower() != "futu",
                        )
                    except Exception as e:
                        msg = str(e)
                        if is_fatal_exchange_error(msg):
                            logger.error(
                                "[PositionSync] Strategy %s fatal client error; auto-stopping. error=%s",
                                sid,
                                msg,
                            )
                            auto_stop_live_strategy(int(sid), msg, source="position_sync_client")
                        else:
                            logger.debug(
                                f"[PositionSync] Strategy {sid} skipped: failed to create client (exchange_id={exchange_id}): {e}"
                            )
                        continue

                    if isinstance(client, BinanceFuturesClient) and market_type == "swap":
                        try:
                            all_pos = client.get_positions()
                        except Exception as e:
                            msg = str(e)
                            if is_file_descriptor_exhausted(e):
                                set_exchange_sync_backoff(cache_key, seconds=_position_sync_fd_backoff_sec())
                                _activate_position_sync_fd_backoff(msg)
                                return
                            if is_fatal_exchange_error(msg):
                                logger.error(f"[PositionSync] Strategy {sid} fatal auth error; auto-stopping. error={msg}")
                                auto_stop_live_strategy(int(sid), msg, source="position_sync_binance")
                                continue
                            if is_exchange_rate_limit_error(msg):
                                set_exchange_sync_backoff(cache_key)
                                logger.error(
                                    "[PositionSync] Binance rate limit for strategy=%s market=%s; backing off %ss. error=%s",
                                    sid,
                                    market_type,
                                    int(exchange_sync_backoff_sec()),
                                    msg,
                                )
                                continue
                            logger.error(f"[PositionSync] Strategy {sid} get_positions failed: {msg}", exc_info=True)
                            continue
                        if isinstance(all_pos, dict) and "raw" in all_pos:
                            all_pos = all_pos["raw"]

                        require_position_rows(all_pos, ("positionAmt",))
                        if isinstance(all_pos, list):
                            for p in all_pos:
                                sym = str(p.get("symbol") or "").strip().upper()
                                amt = float(p["positionAmt"])
                                ep = float(p.get("entryPrice") or 0.0)
                                if not sym or abs(amt) <= 0:
                                    continue
                                hb_sym = sym
                                if hb_sym.endswith("USDT") and len(hb_sym) > 4 and "/" not in hb_sym:
                                    hb_sym = f"{hb_sym[:-4]}/USDT"
                                side = "long" if amt > 0 else "short"
                                exch_size.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = abs(float(amt))
                                valuations[hb_sym, side] = position_valuation(p)
                                exch_entry_price.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = abs(float(ep))


                    elif isinstance(client, OkxClient) and market_type == "swap":
                        try:
                            resp = client.get_positions()
                        except Exception as e:
                            # Fatal auth/config errors should auto-stop the strategy to avoid endless spam.
                            # Typical OKX response: HTTP 401 {"msg":"Invalid OK-ACCESS-KEY","code":"50111"}
                            msg = str(e)
                            if is_file_descriptor_exhausted(e):
                                set_exchange_sync_backoff(cache_key, seconds=_position_sync_fd_backoff_sec())
                                _activate_position_sync_fd_backoff(msg)
                                return
                            if is_fatal_exchange_error(msg):
                                logger.error(f"[PositionSync] Strategy {sid} fatal auth error; auto-stopping. error={msg}")
                                auto_stop_live_strategy(int(sid), msg, source="position_sync_okx")
                                continue
                            # Non-fatal: keep syncing other strategies, but don't crash the worker loop.
                            logger.error(f"[PositionSync] Strategy {sid} get_positions failed: {msg}", exc_info=True)
                            continue
                        data = resp.get("data") if isinstance(resp, dict) else None
                        require_position_rows(data, ("pos",), ("instId",))
                        if isinstance(data, list):
                            for p in data:
                                inst_id = str(p.get("instId") or "")
                                pos_side = str(p.get("posSide") or "").lower()
                                try:
                                    pos = float(p.get("pos") or 0.0)
                                except Exception:
                                    pos = 0.0
                                if not inst_id or abs(pos) <= 0:
                                    continue
                                # instId: BTC-USDT-SWAP -> BTC/USDT
                                hb_sym = inst_id.replace("-SWAP", "").replace("-", "/")
                                if pos_side == "long":
                                    side = "long"
                                elif pos_side == "short":
                                    side = "short"
                                elif pos_side == "net":
                                    side = "long" if pos > 0 else "short"
                                else:
                                    side = "long" if pos > 0 else "short"
                                ct_val = float(p.get("ctVal") or 0)
                                if ct_val <= 0:
                                    inst = client.get_instrument(inst_type="SWAP", inst_id=inst_id) or {}
                                    ct_val = float(inst.get("ctVal") or 0)
                                if not math.isfinite(ct_val) or ct_val <= 0:
                                    raise ValueError("positionOwnership.snapshotUnavailable")
                                exch_size.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = abs(pos) * ct_val
                                valuations[hb_sym, side] = position_valuation(p)
                                exch_inst_id.setdefault(hb_sym, {"long": "", "short": ""})[side] = inst_id
                                entry_price = float(p.get("avgPx") or p.get("avgPxEp") or 0)
                                if entry_price > 0:
                                    exch_entry_price.setdefault(hb_sym, {})[side] = entry_price

                    elif isinstance(client, BitgetMixClient) and market_type == "swap":
                        product_type = str(exchange_config.get("product_type") or exchange_config.get("productType") or "USDT-FUTURES")
                        resp = client.get_positions(product_type=product_type)
                        data = resp.get("data") if isinstance(resp, dict) else None
                        require_position_rows(data, ("total",))
                        if isinstance(data, list):
                            for p in data:
                                sym = str(p.get("symbol") or "")
                                hold_side = str(p.get("posSide") or p.get("holdSide") or "").lower()
                                try:
                                    total = float(p.get("total") or 0.0)
                                except Exception:
                                    total = 0.0
                                if not sym or abs(total) <= 0:
                                    continue
                                hb_sym = sym.upper()
                                if hb_sym.endswith("USDT") and len(hb_sym) > 4 and "/" not in hb_sym:
                                    hb_sym = f"{hb_sym[:-4]}/USDT"
                                if hold_side not in ("long", "short"):
                                    raise ValueError("positionOwnership.snapshotUnavailable")
                                side = hold_side
                                exch_size.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = abs(float(total))
                                valuations[hb_sym, side] = position_valuation(p)
                                try:
                                    ep = float(p.get("avgPrice") or p.get("openPriceAvg") or p.get("averageOpenPrice") or 0.0)
                                    if ep > 0:
                                        exch_entry_price.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = ep
                                except Exception:
                                    pass

                    elif isinstance(client, BybitClient) and market_type == "swap":
                        # Bybit v5 requires symbol or settleCoin; use USDT for full linear book.
                        resp = client.get_positions(settle_coin="USDT")
                        result = resp.get("result") or {}
                        if result.get("nextPageCursor"):
                            raise ValueError("positionOwnership.snapshotUnavailable")
                        lst = result.get("list")
                        require_position_rows(lst, ("size",))
                        if isinstance(lst, list):
                            for p in lst:
                                if not isinstance(p, dict):
                                    continue
                                sym = str(p.get("symbol") or "").strip().upper()
                                side0 = str(p.get("side") or "").strip().lower()  # Buy/Sell
                                try:
                                    sz = float(p.get("size") or 0.0)
                                except Exception:
                                    sz = 0.0
                                if not sym or abs(sz) <= 0:
                                    continue
                                hb_sym = sym
                                if hb_sym.endswith("USDT") and len(hb_sym) > 4 and "/" not in hb_sym:
                                    hb_sym = f"{hb_sym[:-4]}/USDT"
                                side = "long" if side0 == "buy" else ("short" if side0 == "sell" else ("long" if sz > 0 else "short"))
                                exch_size.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = abs(float(sz))
                                valuations[hb_sym, side] = position_valuation(p)
                                try:
                                    ep = float(p.get("avgPrice") or p.get("entryPrice") or 0.0)
                                    if ep > 0:
                                        exch_entry_price.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = ep
                                except Exception:
                                    pass

                    elif isinstance(client, GateStockClient) and market_type == "spot":
                        resp = client.get_positions()
                        for p in client._rows(resp):
                            ticker = str(p.get("symbol") or "").strip().upper()
                            try:
                                quantity = float(p.get("volume") or 0.0)
                                entry_price = float(p.get("avg_cost_price") or p.get("diluted_cost_price") or 0.0)
                            except Exception:
                                quantity = 0.0
                                entry_price = 0.0
                            if not ticker or quantity <= 0:
                                continue
                            canonical = f"{ticker}/{str(p.get('quote_currency') or 'USD').upper()}"
                            exch_size.setdefault(canonical, {"long": 0.0, "short": 0.0})["long"] = quantity
                            valuations[canonical, "long"] = position_valuation(p)
                            exch_inst_id.setdefault(canonical, {"long": "", "short": ""})["long"] = ticker
                            if entry_price > 0:
                                exch_entry_price.setdefault(canonical, {"long": 0.0, "short": 0.0})["long"] = entry_price

                    elif isinstance(client, GateUsdtFuturesClient) and market_type == "swap":
                        resp = client.get_positions()
                        items = resp
                        require_position_rows(items, ("size",), ("contract",))
                        if isinstance(items, list):
                            for p in items:
                                if not isinstance(p, dict):
                                    continue
                                contract = str(p.get("contract") or "").strip()
                                try:
                                    sz_ct = float(p.get("size") or 0.0)  # contracts, signed
                                except Exception:
                                    sz_ct = 0.0
                                if not contract or abs(sz_ct) <= 0:
                                    continue
                                hb_sym = contract.replace("_", "/")
                                from app.services.live_trading.position_row_parse import (
                                    infer_position_side_from_row,
                                )
                                side = infer_position_side_from_row(p)
                                meta = client.get_contract(contract=contract) or {}
                                qm = float(meta.get("quanto_multiplier") or meta.get("quantoMultiplier") or meta.get("contract_size") or 0)
                                if not math.isfinite(qm) or qm <= 0:
                                    raise ValueError("positionOwnership.snapshotUnavailable")
                                exch_size.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = abs(sz_ct) * qm
                                valuations[hb_sym, side] = position_valuation(p)
                                exch_inst_id.setdefault(
                                    hb_sym, {"long": "", "short": ""}
                                )[side] = contract
                                try:
                                    ep = float(
                                        p.get("entry_price")
                                        or p.get("open_price")
                                        or 0.0
                                    )
                                    if ep > 0:
                                        exch_entry_price.setdefault(
                                            hb_sym, {"long": 0.0, "short": 0.0}
                                        )[side] = ep
                                except Exception:
                                    pass

                    elif isinstance(client, HtxClient) and market_type == "swap":
                        resp = client.get_positions()
                        items = resp.get("data") if isinstance(resp, dict) else None
                        require_position_rows(items, ("volume", "qty", "position_qty"), ("contract_code", "symbol"))
                        if isinstance(items, list):
                            for p in items:
                                if not isinstance(p, dict):
                                    continue
                                contract = str(
                                    p.get("contract_code") or p.get("symbol") or ""
                                ).strip()
                                try:
                                    contracts = abs(
                                        float(
                                            p.get("volume")
                                            or p.get("qty")
                                            or p.get("position_qty")
                                            or 0.0
                                        )
                                    )
                                except Exception:
                                    contracts = 0.0
                                if not contract or contracts <= 0:
                                    continue
                                from app.services.live_trading.position_row_parse import (
                                    infer_position_side_from_row,
                                )
                                side = infer_position_side_from_row(p)
                                hb_sym = contract.replace("-", "/")
                                meta = client.get_contract_info(symbol=hb_sym) or {}
                                contract_size = float(meta.get("contract_size") or meta.get("contractSize") or 0)
                                if not math.isfinite(contract_size) or contract_size <= 0:
                                    raise ValueError("positionOwnership.snapshotUnavailable")
                                exch_size.setdefault(hb_sym, {"long": 0.0, "short": 0.0})[side] = contracts * contract_size
                                valuations[hb_sym, side] = position_valuation(p)
                                exch_inst_id.setdefault(
                                    hb_sym, {"long": "", "short": ""}
                                )[side] = contract
                                try:
                                    ep = float(
                                        p.get("cost_open")
                                        or p.get("open_price")
                                        or p.get("avg_price")
                                        or 0.0
                                    )
                                    if ep > 0:
                                        exch_entry_price.setdefault(
                                            hb_sym, {"long": 0.0, "short": 0.0}
                                        )[side] = ep
                                except Exception:
                                    pass

                    elif IBKRClient is not None and isinstance(client, IBKRClient):
                        # IBKR US-stock positions. `quantity` is signed: >0 = long, <0 = short.
                        # Mirror both sides because IBKR stock positions are signed.
                        try:
                            positions = client.get_positions(raise_on_error=True)
                        except Exception as e:
                            msg = str(e)
                            if is_file_descriptor_exhausted(e):
                                set_exchange_sync_backoff(cache_key, seconds=_position_sync_fd_backoff_sec())
                                _activate_position_sync_fd_backoff(msg)
                                return
                            if is_fatal_exchange_error(msg):
                                logger.error(
                                    "[PositionSync] Strategy %s IBKR fatal error; auto-stopping. error=%s",
                                    sid,
                                    msg,
                                )
                                auto_stop_live_strategy(int(sid), msg, source="position_sync_ibkr")
                            else:
                                logger.error(f"[PositionSync] Strategy {sid} IBKR get_positions failed: {e}", exc_info=True)
                            continue
                        require_position_rows(positions, ("quantity",), ("symbol", "ib_symbol"))
                        if isinstance(positions, list):
                            for p in positions:
                                if not isinstance(p, dict):
                                    continue
                                sym = str(p.get("symbol") or p.get("ib_symbol") or "").strip()
                                try:
                                    qty = float(p.get("quantity") or 0.0)
                                except Exception:
                                    qty = 0.0
                                try:
                                    avg = float(p.get("avgCost") or 0.0)
                                except Exception:
                                    avg = 0.0
                                if not sym or abs(qty) <= 0:
                                    continue
                                side = "long" if qty > 0 else "short"
                                exch_size.setdefault(sym, {"long": 0.0, "short": 0.0})[side] = abs(qty)
                                valuations[sym, side] = position_valuation(p)
                                if avg > 0:
                                    exch_entry_price.setdefault(sym, {"long": 0.0, "short": 0.0})[side] = avg
                        # Continue to reconciliation logic below

                    elif AlpacaClient is not None and isinstance(client, AlpacaClient):
                        # Alpaca positions cover both US stocks and crypto. The client
                        # already returns a normalized `side` string ("long" / "short")
                        # plus `quantity` and `avgCost`. Crypto symbols come through as
                        # "BTC/USD" is the same format the strategy stores, so no extra
                        # normalization is needed here.
                        try:
                            positions = client.get_positions(raise_on_error=True)
                        except Exception as e:
                            if is_file_descriptor_exhausted(e):
                                set_exchange_sync_backoff(cache_key, seconds=_position_sync_fd_backoff_sec())
                                _activate_position_sync_fd_backoff(str(e))
                                return
                            logger.error(f"[PositionSync] Strategy {sid} Alpaca get_positions failed: {e}", exc_info=True)
                            continue
                        require_position_rows(positions, ("quantity", "qty"))
                        if isinstance(positions, list):
                            for p in positions:
                                if not isinstance(p, dict):
                                    continue
                                sym = str(p.get("symbol") or "").strip()
                                try:
                                    qty = float(p.get("quantity", p.get("qty")) or 0.0)
                                except Exception:
                                    qty = 0.0
                                try:
                                    avg = float(p.get("avgCost") or p.get("avg_entry_price") or 0.0)
                                except Exception:
                                    avg = 0.0
                                if not sym or abs(qty) <= 0:
                                    continue
                                side_str = str(p.get("side") or "").strip().lower()
                                if side_str not in ("long", "short"):
                                    side_str = "long" if qty > 0 else "short"
                                exch_size.setdefault(sym, {"long": 0.0, "short": 0.0})[side_str] = abs(qty)
                                valuations[sym, side_str] = position_valuation(p)
                                if avg > 0:
                                    exch_entry_price.setdefault(sym, {"long": 0.0, "short": 0.0})[side_str] = avg
                        # Continue to reconciliation logic below

                    elif FutuClient is not None and isinstance(client, FutuClient):
                        try:
                            positions = client.get_positions() or []
                        except Exception as e:
                            msg = str(e)
                            if is_file_descriptor_exhausted(e):
                                set_exchange_sync_backoff(cache_key, seconds=_position_sync_fd_backoff_sec())
                                _activate_position_sync_fd_backoff(msg)
                                return
                            if is_fatal_exchange_error(msg):
                                logger.error(
                                    "[PositionSync] Strategy %s Futu fatal error; auto-stopping. error=%s",
                                    sid,
                                    msg,
                                )
                                auto_stop_live_strategy(int(sid), msg, source="position_sync_futu")
                            else:
                                logger.error(
                                    f"[PositionSync] Strategy {sid} Futu get_positions failed: {e}",
                                    exc_info=True,
                                )
                            continue
                        finally:
                            disconnect = getattr(client, "disconnect", None)
                            if callable(disconnect):
                                try:
                                    disconnect()
                                except Exception:
                                    pass
                        if isinstance(positions, list):
                            for p in positions:
                                if not isinstance(p, dict):
                                    continue
                                sym = str(p.get("symbol") or p.get("futu_code") or "").strip()
                                try:
                                    qty = float(p.get("quantity") or p.get("qty") or 0.0)
                                except Exception:
                                    qty = 0.0
                                try:
                                    avg = float(p.get("avgCost") or p.get("avg_cost") or 0.0)
                                except Exception:
                                    avg = 0.0
                                if not sym or abs(qty) <= 0:
                                    continue
                                side_str = str(p.get("side") or "").strip().lower()
                                if side_str not in ("long", "short"):
                                    side_str = "long" if qty > 0 else "short"
                                exch_size.setdefault(sym, {"long": 0.0, "short": 0.0})[side_str] = abs(qty)
                                if avg > 0:
                                    exch_entry_price.setdefault(sym, {"long": 0.0, "short": 0.0})[side_str] = avg

                    elif exchange_id in {"tiger", "webull", "forthright"}:
                        from app.services.live_trading.broker_snapshot import broker_position_maps

                        if getattr(client, "is_futures", False):
                            raise ValueError("Automated futures position sync is unsupported")
                        exch_size, exch_entry_price, exch_inst_id = broker_position_maps(
                            client.get_positions(raise_on_error=True), valuations=valuations
                        )

                    elif market_type == "spot":
                        from app.services.live_trading.spot_wallet_snapshot import list_spot_wallet_positions

                        try:
                            spot_rows = require_position_rows(list_spot_wallet_positions(client), ("size",))
                        except Exception as e:
                            if is_file_descriptor_exhausted(e):
                                set_exchange_sync_backoff(cache_key, seconds=_position_sync_fd_backoff_sec())
                                _activate_position_sync_fd_backoff(str(e))
                                return
                            if is_fatal_exchange_error(str(e)):
                                logger.error(
                                    "[PositionSync] Strategy %s fatal spot wallet error; auto-stopping. error=%s",
                                    sid,
                                    e,
                                )
                                auto_stop_live_strategy(
                                    int(sid),
                                    str(e),
                                    source="position_sync_spot_wallet",
                                )
                                continue
                            logger.error(
                                f"[PositionSync] Strategy {sid} spot wallet sync failed: {e}",
                                exc_info=True,
                            )
                            continue
                        for row in spot_rows:
                            if not isinstance(row, dict):
                                continue
                            sym = normalize_strategy_symbol(str(row.get("symbol") or "")) or str(
                                row.get("symbol") or ""
                            ).strip()
                            side = str(row.get("side") or "long").strip().lower()
                            try:
                                sz = float(row.get("size") or 0.0)
                            except Exception:
                                sz = 0.0
                            if not sym or side not in ("long", "short") or sz <= 1e-12:
                                continue
                            exch_size.setdefault(sym, {"long": 0.0, "short": 0.0})[side] = sz
                            valuations[sym, side] = position_valuation(row)
                            ep = float(row.get("entry_price") or 0.0)
                            if ep > 0:
                                exch_entry_price.setdefault(sym, {"long": 0.0, "short": 0.0})[side] = ep
                            iid = str(row.get("inst_id") or "")
                            if iid:
                                exch_inst_id.setdefault(sym, {"long": "", "short": ""})[side] = iid

                    else:
                        logger.debug(f"position sync: skip unsupported market/client: sid={sid}, cfg={safe_cfg}, market_type={market_type}, client={type(client)}")
                        continue

                    if any(not math.isfinite(v) for mapping in (exch_size, exch_entry_price)
                           for sides in mapping.values() for v in sides.values()):
                        raise ValueError("positionOwnership.snapshotUnavailable")
                    set_position_sync_snapshot(cache_key, exch_size, exch_entry_price, exch_inst_id, valuations)

                try:
                    cred_id = credential_id_from_exchange_config(exchange_config)
                    from app.services.live_trading.account_positions import account_position_market_type
                    account_market = account_position_market_type(market_type, exchange_id)
                    legs = account_legs_from_exchange_maps(
                        exch_size, exch_entry_price, exch_inst_id, valuations, account_market
                    )
                    sync_account_positions(
                        user_id=int(sync_user_id),
                        credential_id=cred_id,
                        exchange_id=str(exchange_id or ""),
                        market_type=account_market,
                        legs=legs,
                    )
                    if snapshot_started_at > 0:
                        refresh_account_ownership_from_snapshot(
                            user_id=int(sync_user_id),
                            credential_id=cred_id,
                            exchange_id=str(exchange_id or ""),
                            market_type=account_market,
                            account_rows=[
                                {
                                    "symbol": leg.symbol,
                                    "side": leg.side,
                                    "size": leg.size,
                                    "entry_price": leg.entry_price,
                                    "mark_price": leg.mark_price,
                                    "unrealized_pnl": leg.unrealized_pnl,
                                    "inst_id": leg.inst_id,
                                }
                                for leg in legs
                            ],
                            snapshot_started_at=snapshot_started_at,
                        )
                except Exception as l1_err:
                    logger.warning(
                        "[PositionSync] L1 account sync failed strategy=%s exchange=%s market=%s: %s",
                        sid,
                        exchange_id,
                        market_type,
                        l1_err,
                    )

                if client is None:
                    try:
                        client = create_client(exchange_config, market_type=market_type, user_id=sync_user_id)
                    except Exception as client_err:
                        logger.debug(
                            "[PositionSync] Strategy %s could not create client for flat-close reconcile: %s",
                            sid,
                            client_err,
                        )
                        client = None

                if market_type == "spot":
                    try:
                        residual_changes = reconcile_spot_exit_residuals(
                            strategy_id=int(sid),
                            exchange_id=str(exchange_id or ""),
                            client=client,
                            snapshot_from_cache=cached_snap is not None,
                        )
                        if residual_changes:
                            logger.info(
                                "[PositionSync] Strategy %s updated %s spot exit-residual state(s).",
                                sid,
                                residual_changes,
                            )
                    except Exception as residual_err:
                        logger.warning(
                            "[PositionSync] Strategy %s failed exit-residual reconciliation: %s",
                            sid,
                            residual_err,
                        )

                try:
                    purged = _purge_flat_strategy_positions_from_exchange(
                        strategy_id=int(sid),
                        strategy_config=sc,
                        exchange_id=exchange_id,
                        exch_size=exch_size,
                        client=client,
                        snapshot_from_cache=cached_snap is not None,
                    )
                    if purged:
                        logger.warning(
                            "[PositionSync] Strategy %s purged %s local leg(s) that are flat on exchange.",
                            sid,
                            purged,
                        )
                except Exception as purge_err:
                    logger.warning(
                        "[PositionSync] Strategy %s failed to purge flat local legs: %s",
                        sid,
                        purge_err,
                    )

                # [DEBUG] Log all normalized exchange keys for inspection
                logger.debug(f"[PositionSync] Strategy {sid} Exchange Keys: {list(exch_size.keys())}")

                # [Log Optimization] Log current positions each sync cycle (see POSITION_SYNC_INTERVAL_SEC)
                pos_summary_parts = []
                for _sym, _sides in exch_size.items():
                    for _side_key, _qty in _sides.items():
                        if _qty > 0:
                            _ep = exch_entry_price.get(_sym, {}).get(_side_key, 0.0)
                            pos_summary_parts.append(f"{_sym} {_side_key} size={_qty} entry={_ep}")

                if pos_summary_parts:
                    logger.debug(f"[PositionSync] Strategy {sid} ({safe_cfg.get('exchange_id', 'unknown')}) positions: {'; '.join(pos_summary_parts)}")
                else:
                    logger.debug(f"[PositionSync] Strategy {sid} ({safe_cfg.get('exchange_id', 'unknown')}) has NO positions on exchange.")

                # Keep non-flat exchange truth in L1 only. Strategy positions
                # (L3) must be produced by that strategy's own fills; the only
                # L3 mutation here is removing legs that the fresh exchange
                # snapshot confirms are flat.
            except Exception as e:
                msg = str(e)
                if is_file_descriptor_exhausted(e):
                    _activate_position_sync_fd_backoff(msg)
                    return
                if is_fatal_exchange_error(msg):
                    logger.error(f"[PositionSync] Strategy {sid} fatal error; auto-stopping. error={msg}", exc_info=True)
                    auto_stop_live_strategy(int(sid), msg, source="position_sync")
                else:
                    logger.error(f"position sync: strategy_id={sid} failed: {e}", exc_info=True)
