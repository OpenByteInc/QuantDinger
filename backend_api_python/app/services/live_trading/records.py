"""
DB helpers for recording live trades and maintaining local position snapshots.

Important:
- This is a local DB snapshot, not the source of truth (exchange is).
- We keep it best-effort to support UI display and strategy state.

Live ownership:
- ``size`` / ``entry_price``: ``PendingOrderWorker.apply_fill`` + position sync.
- ``highest_price`` / ``lowest_price`` / ``current_price``: executor may patch
  existing rows only (``patch_position_markers``); never insert in live mode.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple, TYPE_CHECKING

from app.utils.db import get_db_connection
from app.utils.numeric_precision import to_decimal
from app.utils.pnl import calc_unrealized_pnl

if TYPE_CHECKING:
    from app.services.live_trading.leg_context import LegContext


def normalize_strategy_symbol(symbol: str) -> str:
    """
    Canonical symbol for qd_strategy_positions / qd_strategy_trades (e.g. BTC/USDT).

    Mixed formats (BTCUSDT vs BTC/USDT) previously broke position lookup, so closes
    had no local entry_price and profit stayed NULL.
    """
    s = str(symbol or "").strip().upper()
    # Equity ledger keys must retain share classes and unify HK broker aliases.
    if re.fullmatch(r"(?:HKSTOCK:)?(?:HK\.?)?\d{1,5}(?:\.HK)?", s):
        from app.services.openapi_brokers.symbols import equity_symbol
        return equity_symbol(s, "HKStock")
    if s.startswith(("USSTOCK:", "FUTURES:")):
        return s
    if re.fullmatch(r"[A-Z]{1,5}[-./][A-Z]{1,2}", s):
        return s
    s = s.replace("-", "")
    if not s:
        return ""
    if "/" in s:
        slash_at = s.find("/")
        settlement_at = s.find(":", slash_at + 1)
        venue_at = s.find("@", slash_at + 1)
        if settlement_at >= 0 and (venue_at < 0 or settlement_at < venue_at):
            return s[:settlement_at]
        return s
    for quote in ("USDT", "USDC", "USD", "BUSD", "EUR"):
        if s.endswith(quote) and len(s) > len(quote):
            return f"{s[: -len(quote)]}/{quote}"
    return s


def _position_symbol_candidates(symbol: str) -> List[str]:
    """Unique symbol strings to try when resolving a position row."""
    raw = str(symbol or "").strip()
    if not raw:
        return []
    norm = normalize_strategy_symbol(raw)
    is_share_class = bool(re.fullmatch(r"[A-Z]{1,5}[-./][A-Z]{1,2}", norm))
    compact = norm if is_share_class else norm.replace("/", "")
    raw_compact = raw.upper() if is_share_class else raw.upper().replace("/", "").replace("-", "")
    out: List[str] = []
    for x in (raw, raw.upper(), norm, compact, raw_compact):
        if x and x not in out:
            out.append(x)
    if re.fullmatch(r"\d{5}\.HK", norm):
        digits = norm[:-3]
        for alias in (digits, str(int(digits)), f"{int(digits)}.HK", f"HK.{digits}", f"HK{digits}",
                      f"HKStock:{digits}", f"HKSTOCK:{digits}"):
            if alias not in out:
                out.append(alias)
    return out


def fetch_position_size_for_side(strategy_id: int, symbol: str, side: str) -> float:
    """Return local DB position size for (strategy, symbol, side), trying symbol aliases."""
    row, _ = _fetch_position_fuzzy(strategy_id, symbol, side)
    if not row:
        return 0.0
    try:
        return max(0.0, float(row.get("size") or 0.0))
    except (TypeError, ValueError):
        return 0.0


def fetch_allocated_position_size(
    *,
    strategy_id: int,
    credential_id: int,
    market_type: str,
    symbol: str,
    side: str,
) -> float:
    """Return the aggregate L3 allocation for one account instrument leg."""
    sid = int(strategy_id or 0)
    cred = int(credential_id or 0)
    side_l = str(side or "").strip().lower()
    mt = str(market_type or "swap").strip().lower()
    if mt in ("futures", "future", "perp", "perpetual"):
        mt = "swap"
    if side_l not in ("long", "short"):
        return 0.0

    clauses = ["p.side = %s", "p.market_type = %s", "p.size > 0"]
    params: List[Any] = [side_l, mt]
    if cred > 0 and sid > 0:
        clauses.append(
            "(p.strategy_id = %s OR p.credential_id = %s "
            "OR (COALESCE(p.credential_id, 0) = 0 "
            "AND COALESCE(NULLIF(s.exchange_config::jsonb->>'credential_id', ''), "
            "s.exchange_config::jsonb->>'credentials_id') = %s))"
        )
        params.extend([sid, cred, str(cred)])
    elif cred > 0:
        clauses.append(
            "(p.credential_id = %s OR (COALESCE(p.credential_id, 0) = 0 "
            "AND COALESCE(NULLIF(s.exchange_config::jsonb->>'credential_id', ''), "
            "s.exchange_config::jsonb->>'credentials_id') = %s))"
        )
        params.extend([cred, str(cred)])
    elif sid > 0:
        clauses.append("p.strategy_id = %s")
        params.append(sid)
    else:
        return 0.0

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT p.strategy_id, p.symbol, p.symbol_canonical, p.size
            FROM qd_strategy_positions p
            JOIN qd_strategies_trading s ON s.id = p.strategy_id
            WHERE {' AND '.join(clauses)}
              AND s.execution_mode = 'live'
            """,
            params,
        )
        rows = cur.fetchall() or []
        cur.close()

    wanted = normalize_strategy_symbol(symbol)
    total = 0.0
    for raw in rows:
        row = dict(raw)
        row_symbol = normalize_strategy_symbol(
            str(row.get("symbol_canonical") or row.get("symbol") or "")
        )
        if row_symbol != wanted:
            continue
        try:
            total += max(0.0, float(row.get("size") or 0.0))
        except Exception:
            continue
    return total


def strategy_has_trades_for_symbol(strategy_id: int, symbol: str) -> bool:
    """True when this strategy has at least one trade row for the symbol (any alias)."""
    sid = int(strategy_id)
    if sid <= 0:
        return False
    cands = _position_symbol_candidates(symbol)
    if not cands:
        return False
    placeholders = ", ".join(["%s"] * len(cands))
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT 1 FROM qd_strategy_trades
            WHERE strategy_id = %s AND symbol IN ({placeholders})
            LIMIT 1
            """,
            (sid, *cands),
        )
        hit = cur.fetchone()
        cur.close()
    return bool(hit)


def _fetch_position_fuzzy(strategy_id: int, symbol: str, side: str) -> Tuple[Dict[str, Any], str]:
    """
    Find a non-empty position row; return (row, db_symbol_to_use).
    If none, db_symbol_to_use is the canonical form for new rows.
    """
    side_l = str(side or "").strip().lower()
    for sym in _position_symbol_candidates(symbol):
        row = _fetch_position(strategy_id, sym, side_l)
        if row and float(row.get("size") or 0.0) > 0:
            canon = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
            return row, canon
    canon = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    return {}, canon


def strategy_allowed_symbols(
    strategy_config: Dict[str, Any],
    *,
    strategy_id: int = 0,
) -> Set[str]:
    """
    Symbols a strategy is allowed to own in ``qd_strategy_positions``.

    Used by position sync to avoid pulling unrelated exchange positions while
    still covering the common case where the symbol lives only in
    ``trading_config['symbol']`` (grid/bot strategies).
    """
    allowed: Set[str] = set()
    trading_config = strategy_config.get("trading_config") or {}
    if not isinstance(trading_config, dict):
        trading_config = {}

    dynamic_universe = False
    for raw in (strategy_config.get("symbol"), trading_config.get("symbol")):
        text = str(raw or "").strip()
        if text.lower().startswith(("basket:", "universe:")):
            dynamic_universe = True
            continue
        norm = normalize_strategy_symbol(text)
        if norm:
            allowed.add(norm.upper())

    manifest = trading_config.get("strategy_manifest") or trading_config.get("strategyManifest") or {}
    if isinstance(manifest, dict):
        universe = manifest.get("universe") or {}
        if isinstance(universe, dict) and str(universe.get("reference") or "").strip():
            dynamic_universe = True
        instruments = universe.get("instruments") or [] if isinstance(universe, dict) else []
        for instrument in instruments:
            if not isinstance(instrument, dict):
                continue
            norm = normalize_strategy_symbol(str(instrument.get("symbol") or "").strip())
            if norm:
                allowed.add(norm.upper())

    # A reference-backed portfolio owns the concrete symbols created by its own
    # fills. They are not persisted in the static manifest, so include only this
    # strategy's ledger symbols when reconciling its exchange snapshot.
    sid = int(strategy_id or strategy_config.get("strategy_id") or strategy_config.get("id") or 0)
    if dynamic_universe and sid > 0:
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(
                    """
                    SELECT symbol FROM qd_strategy_positions WHERE strategy_id = %s
                    UNION
                    SELECT symbol FROM qd_strategy_trades WHERE strategy_id = %s
                    """,
                    (sid, sid),
                )
                rows = cur.fetchall() or []
                cur.close()
            for row in rows:
                norm = normalize_strategy_symbol(str(row.get("symbol") or "").strip())
                if norm:
                    allowed.add(norm.upper())
        except Exception:
            pass

    return allowed


def lookup_exchange_side_qty(
    exch_size: Dict[str, Dict[str, float]],
    symbol: str,
    side: str,
) -> float:
    """Resolve exchange size for a local row, tolerating BTC/USDT vs BTCUSDT keys."""
    side_l = str(side or "").strip().lower()
    if side_l not in ("long", "short"):
        return 0.0
    norm_index: Dict[str, Dict[str, float]] = {}
    for sym_key, sides in (exch_size or {}).items():
        norm = normalize_strategy_symbol(str(sym_key or "").strip()).upper()
        if not norm:
            continue
        bucket = norm_index.setdefault(norm, {"long": 0.0, "short": 0.0})
        for leg in ("long", "short"):
            try:
                bucket[leg] = max(float(bucket.get(leg) or 0.0), float((sides or {}).get(leg) or 0.0))
            except Exception:
                pass
    for sym in _position_symbol_candidates(symbol):
        norm = normalize_strategy_symbol(sym).upper()
        if norm in norm_index:
            try:
                return float(norm_index[norm].get(side_l) or 0.0)
            except Exception:
                return 0.0
    return 0.0


def lookup_exchange_entry_price(
    exch_entry_price: Dict[str, Dict[str, float]],
    symbol: str,
    side: str,
) -> float:
    side_l = str(side or "").strip().lower()
    if side_l not in ("long", "short"):
        return 0.0
    norm_index: Dict[str, Dict[str, float]] = {}
    for sym_key, sides in (exch_entry_price or {}).items():
        norm = normalize_strategy_symbol(str(sym_key or "").strip()).upper()
        if not norm:
            continue
        bucket = norm_index.setdefault(norm, {"long": 0.0, "short": 0.0})
        for leg in ("long", "short"):
            try:
                ep = float((sides or {}).get(leg) or 0.0)
                if ep > 0:
                    bucket[leg] = ep
            except Exception:
                pass
    for sym in _position_symbol_candidates(symbol):
        norm = normalize_strategy_symbol(sym).upper()
        if norm in norm_index:
            try:
                return float(norm_index[norm].get(side_l) or 0.0)
            except Exception:
                return 0.0
    return 0.0


def rebuild_positions_from_trades(strategy_id: int) -> bool:
    """
    Rebuild local position rows by replaying trade history.

    Best-effort repair when trades were recorded but the position snapshot was
    never written (older workers). For ``execution_mode='live'``, an empty
    position table usually means position sync confirmed the exchange is flat —
    do not call this from the positions API (would recreate ghost rows).
    """
    sid = int(strategy_id)
    if sid <= 0:
        return False
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT COUNT(*) AS c FROM qd_strategy_positions WHERE strategy_id = %s",
            (sid,),
        )
        existing = int((cur.fetchone() or {}).get("c") or 0)
        if existing > 0:
            cur.close()
            return False
        cur.execute(
            """
            SELECT type, symbol, amount, price, market_type, credential_id, inst_id, fill_source,
                   strategy_run_id
            FROM qd_strategy_trades t
            WHERE strategy_id = %s
              AND NOT EXISTS (
                  SELECT 1 FROM qd_external_position_adjustments a
                  WHERE a.strategy_id = t.strategy_id AND a.symbol = UPPER(COALESCE(NULLIF(t.symbol_canonical, ''), t.symbol))
                    AND a.side = split_part(t.type, '_', 2) AND a.through_trade_id >= t.id
              )
            ORDER BY id ASC
            """,
            (sid,),
        )
        trades = cur.fetchall() or []
        cur.close()
    if not trades:
        return False
    from app.services.live_trading.leg_context import LegContext

    for row in trades:
        mt = str(row.get("market_type") or "swap").strip().lower()
        if mt in ("futures", "future", "perp", "perpetual"):
            mt = "swap"
        leg = LegContext(
            market_type=mt or "swap",
            credential_id=int(row.get("credential_id") or 0),
            inst_id=str(row.get("inst_id") or ""),
            fill_source=str(row.get("fill_source") or "replay"),
        )
        apply_fill_to_local_position(
            strategy_id=sid,
            symbol=normalize_strategy_symbol(str(row.get("symbol") or "")) or str(row.get("symbol") or ""),
            signal_type=str(row.get("type") or ""),
            filled=float(row.get("amount") or 0.0),
            avg_price=float(row.get("price") or 0.0),
            leg=leg,
            strategy_run_id=int(row.get("strategy_run_id") or 0),
        )
    return True


def _resolve_write_symbol(current: Dict[str, Any], cur_size: float, input_symbol: str) -> str:
    """Canonical symbol key for qd_strategy_positions (UNIQUE with side)."""
    return normalize_strategy_symbol(input_symbol) or str(input_symbol or "").strip()


def _purge_position_symbol_duplicates(strategy_id: int, side: str, canonical: str) -> None:
    """Remove legacy alias rows (ETHUSDT vs ETH/USDT) after writing the canonical row."""
    canon = normalize_strategy_symbol(canonical) or str(canonical or "").strip()
    if not canon:
        return
    side_l = str(side or "").strip().lower()
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT id, symbol FROM qd_strategy_positions WHERE strategy_id = %s AND side = %s",
            (int(strategy_id), side_l),
        )
        rows = cur.fetchall() or []
        for r in rows:
            sym = str(r.get("symbol") or "").strip()
            if not sym or sym == canon:
                continue
            if normalize_strategy_symbol(sym) == canon:
                cur.execute("DELETE FROM qd_strategy_positions WHERE id = %s", (int(r.get("id") or 0),))
        db.commit()
        cur.close()


def _get_user_id_from_strategy(strategy_id: int) -> int:
    """Get user_id from strategy table. Defaults to 1 if not found."""
    try:
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT user_id FROM qd_strategies_trading WHERE id = %s", (strategy_id,))
            row = cur.fetchone()
            cur.close()
        return int((row or {}).get('user_id') or 1)
    except Exception:
        return 1


def ensure_strategy_trades_close_reason_column() -> None:
    """Backward-compatible alias — prefer ``ensure_position_ledger_schema``."""
    ensure_position_ledger_schema()


def ensure_position_ledger_schema() -> None:
    """Idempotent schema guard for ledger / position redesign columns."""
    statements = (
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS close_reason VARCHAR(64) DEFAULT ''",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS matched_entry_price DECIMAL(20,8) DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS grid_matched_profit DECIMAL(20,8) DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS market_type VARCHAR(20) DEFAULT 'swap'",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS credential_id INTEGER DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS inst_id VARCHAR(80) DEFAULT ''",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS symbol_canonical VARCHAR(50) DEFAULT ''",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS fill_source VARCHAR(64) DEFAULT ''",
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'qd_strategy_trades'
                  AND column_name = 'fill_source'
                  AND character_maximum_length IS NOT NULL
                  AND character_maximum_length < 64
            ) THEN
                ALTER TABLE qd_strategy_trades
                    ALTER COLUMN fill_source TYPE VARCHAR(64);
            END IF;
        END $$
        """,
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS pending_order_id INTEGER DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS grid_order_id INTEGER DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS strategy_run_id INTEGER DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS order_intent_id INTEGER DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS commission_quote DECIMAL(24,8)",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS execution_event_id BIGINT DEFAULT 0",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS exchange_fill_id VARCHAR(160) DEFAULT ''",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS fee_status VARCHAR(24) DEFAULT 'pending'",
        "ALTER TABLE qd_strategy_trades ADD COLUMN IF NOT EXISTS fee_source VARCHAR(24) DEFAULT ''",
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_strategy_trades_execution_event ON qd_strategy_trades(execution_event_id) WHERE execution_event_id > 0",
        "CREATE INDEX IF NOT EXISTS idx_strategy_trades_exchange_fill ON qd_strategy_trades(strategy_id, credential_id, exchange_fill_id) WHERE exchange_fill_id <> ''",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS market_type VARCHAR(20) DEFAULT 'swap'",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS credential_id INTEGER DEFAULT 0",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS inst_id VARCHAR(80) DEFAULT ''",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS symbol_canonical VARCHAR(50) DEFAULT ''",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS strategy_run_id INTEGER DEFAULT 0",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS position_state VARCHAR(24) NOT NULL DEFAULT 'open'",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS tradable_size DECIMAL(24, 8) NOT NULL DEFAULT 0",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS residual_reason VARCHAR(64) NOT NULL DEFAULT ''",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS residual_evidence_json JSONB NOT NULL DEFAULT '{}'::jsonb",
        "ALTER TABLE qd_strategy_positions ADD COLUMN IF NOT EXISTS residual_classified_at TIMESTAMP",
        "CREATE INDEX IF NOT EXISTS idx_strategy_positions_state ON qd_strategy_positions(strategy_id, position_state) WHERE size > 0",
        "ALTER TABLE pending_orders ADD COLUMN IF NOT EXISTS credential_id INTEGER DEFAULT 0",
        "ALTER TABLE pending_orders ADD COLUMN IF NOT EXISTS inst_id VARCHAR(80) DEFAULT ''",
        "ALTER TABLE pending_orders ADD COLUMN IF NOT EXISTS strategy_run_id INTEGER DEFAULT 0",
        "ALTER TABLE pending_orders ADD COLUMN IF NOT EXISTS order_intent_id INTEGER DEFAULT 0",
        "ALTER TABLE pending_orders ADD COLUMN IF NOT EXISTS idempotency_key VARCHAR(180) DEFAULT ''",
        """
        CREATE TABLE IF NOT EXISTS qd_account_positions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
            credential_id INTEGER NOT NULL DEFAULT 0,
            exchange_id VARCHAR(40) NOT NULL DEFAULT '',
            market_type VARCHAR(20) NOT NULL DEFAULT 'swap',
            inst_id VARCHAR(80) NOT NULL DEFAULT '',
            symbol VARCHAR(50) NOT NULL DEFAULT '',
            side VARCHAR(10) NOT NULL DEFAULT '',
            size DECIMAL(24, 8) NOT NULL DEFAULT 0,
            entry_price DECIMAL(24, 8) DEFAULT 0,
            mark_price DECIMAL(24, 8) DEFAULT 0,
            unrealized_pnl DECIMAL(24, 8) DEFAULT 0,
            raw_json JSONB DEFAULT '{}'::jsonb,
            synced_at TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (credential_id, market_type, inst_id, side)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_account_pos_user ON qd_account_positions(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_account_pos_cred ON qd_account_positions(credential_id, market_type)",
        """
        CREATE TABLE IF NOT EXISTS qd_position_reservations (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL DEFAULT 1 REFERENCES qd_users(id) ON DELETE CASCADE,
            credential_id INTEGER NOT NULL DEFAULT 0,
            exchange_id VARCHAR(40) NOT NULL DEFAULT '',
            market_type VARCHAR(20) NOT NULL DEFAULT 'swap',
            inst_id VARCHAR(80) NOT NULL DEFAULT '',
            symbol VARCHAR(50) NOT NULL DEFAULT '',
            symbol_canonical VARCHAR(50) NOT NULL DEFAULT '',
            side VARCHAR(10) NOT NULL DEFAULT '',
            coexistence_mode VARCHAR(20) NOT NULL DEFAULT 'strict',
            manual_reserved_qty DECIMAL(24, 8) NOT NULL DEFAULT 0,
            observed_account_qty DECIMAL(24, 8) NOT NULL DEFAULT 0,
            allocated_qty DECIMAL(24, 8) NOT NULL DEFAULT 0,
            status VARCHAR(32) NOT NULL DEFAULT 'ok',
            drift_reason VARCHAR(80) NOT NULL DEFAULT '',
            last_log_at TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP NOT NULL DEFAULT NOW(),
            UNIQUE (user_id, credential_id, market_type, symbol_canonical, side)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_position_reservation_leg ON qd_position_reservations(credential_id, market_type, symbol_canonical, side)",
        "CREATE INDEX IF NOT EXISTS idx_position_reservation_blocked ON qd_position_reservations(user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_trades_strategy_symbol_canon ON qd_strategy_trades (strategy_id, market_type, symbol_canonical)",
        "CREATE INDEX IF NOT EXISTS idx_strategy_trades_grid_order ON qd_strategy_trades (grid_order_id) WHERE grid_order_id > 0",
        "CREATE INDEX IF NOT EXISTS idx_positions_strategy_leg ON qd_strategy_positions (strategy_id, market_type, symbol_canonical, side)",
        "CREATE INDEX IF NOT EXISTS idx_positions_strategy_run ON qd_strategy_positions (strategy_id, strategy_run_id)",
    )
    for sql in statements:
        try:
            with get_db_connection() as db:
                cur = db.cursor()
                cur.execute(sql)
                db.commit()
                cur.close()
        except Exception:
            pass


def _fill_market_type_aliases(market_type: str) -> List[str]:
    mt = str(market_type or "").strip().lower()
    if mt in ("", "swap", "futures", "future", "perp", "perpetual"):
        return ["swap", "futures", "future", "perp", "perpetual"]
    if mt in ("spot", "crypto"):
        return ["spot", "crypto"]
    return [mt]


def has_recorded_exchange_fill(
    *,
    strategy_id: int,
    exchange_fill_id: str,
    credential_id: Optional[int] = None,
    market_type: str = "",
    symbol: str = "",
    inst_id: str = "",
) -> bool:
    """Return True when an exchange fill identity is already present in the trade ledger."""
    sid = int(strategy_id or 0)
    fill_id = str(exchange_fill_id or "").strip()
    if sid <= 0 or not fill_id:
        return False

    clauses = ["strategy_id = %s", "exchange_fill_id = %s"]
    params: List[Any] = [sid, fill_id]

    if credential_id is not None:
        clauses.append("COALESCE(credential_id, 0) = %s")
        params.append(int(credential_id))

    mt = str(market_type or "").strip()
    if mt:
        clauses.append("LOWER(COALESCE(NULLIF(market_type, ''), 'swap')) = ANY(%s)")
        params.append(_fill_market_type_aliases(mt))

    sym = str(symbol or "").strip()
    if sym:
        norm = normalize_strategy_symbol(sym)
        sym_candidates = {cand.upper() for cand in _position_symbol_candidates(sym)}
        if norm and "/" in norm:
            sym_candidates.add(norm.replace("/", "-").upper())
        if sym_candidates:
            clauses.append("UPPER(COALESCE(NULLIF(symbol_canonical, ''), symbol)) = ANY(%s)")
            params.append(sorted(sym_candidates))

    iid = str(inst_id or "").strip()
    if iid:
        clauses.append("(COALESCE(inst_id, '') = '' OR UPPER(inst_id) = UPPER(%s))")
        params.append(iid)

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"SELECT 1 FROM qd_strategy_trades WHERE {' AND '.join(clauses)} LIMIT 1",
            tuple(params),
        )
        exists = cur.fetchone() is not None
        cur.close()
    return bool(exists)


def record_trade(
    *,
    strategy_id: int,
    symbol: str,
    trade_type: str,
    price: float,
    amount: float,
    commission: float = 0.0,
    commission_ccy: str = "",
    commission_quote: Optional[float] = None,
    profit: Optional[float] = None,
    close_reason: str = "",
    user_id: int = None,
    matched_entry_price: Optional[float] = None,
    grid_matched_profit: Optional[float] = None,
    leg: Optional["LegContext"] = None,
    market_type: str = "",
    credential_id: int = 0,
    inst_id: str = "",
    fill_source: str = "",
    pending_order_id: int = 0,
    grid_order_id: int = 0,
    strategy_run_id: int = 0,
    order_intent_id: int = 0,
    execution_event_id: int = 0,
    exchange_fill_id: str = "",
    fee_status: str = "pending",
    fee_source: str = "",
    fees_by_ccy: Optional[Dict[str, float]] = None,
    exchange_order_id: str = "",
    created_at: Optional[Any] = None,
) -> int:
    value = float(amount or 0.0) * float(price or 0.0)
    if user_id is None:
        user_id = _get_user_id_from_strategy(strategy_id)
    sym_out = normalize_strategy_symbol(symbol) or str(symbol or "").strip()

    mt = str(market_type or "").strip().lower()
    cred = int(credential_id or 0)
    iid = str(inst_id or "").strip()
    fsrc = str(fill_source or "").strip()
    poid = int(pending_order_id or 0)
    if leg is not None:
        mt = mt or leg.normalized_market_type()
        cred = cred or int(leg.credential_id or 0)
        iid = iid or str(leg.inst_id or "")
        fsrc = fsrc or str(leg.fill_source or "")
        poid = poid or int(leg.pending_order_id or 0)
    if mt in ("futures", "future", "perp", "perpetual"):
        mt = "swap"
    if not mt:
        mt = "swap"

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            INSERT INTO qd_strategy_trades
            (user_id, strategy_id, symbol, symbol_canonical, type, price, amount, value, commission,
             commission_ccy, commission_quote, profit, close_reason,
             matched_entry_price, grid_matched_profit,
             market_type, credential_id, inst_id, fill_source, pending_order_id, grid_order_id,
             strategy_run_id, order_intent_id, execution_event_id, exchange_fill_id,
             fee_status, fee_source, commission_breakdown, exchange_order_id, created_at)
            VALUES
            (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, NOW()))
            ON CONFLICT (execution_event_id) WHERE execution_event_id > 0 DO NOTHING
            RETURNING id
            """,
            (
                int(user_id),
                int(strategy_id),
                sym_out,
                sym_out,
                str(trade_type),
                float(price or 0.0),
                float(amount or 0.0),
                float(value),
                float(commission or 0.0),
                str(commission_ccy or ""),
                float(commission_quote) if commission_quote is not None else None,
                profit,
                str(close_reason or "").strip(),
                float(matched_entry_price) if matched_entry_price is not None else 0.0,
                float(grid_matched_profit) if grid_matched_profit is not None else 0.0,
                mt,
                cred,
                iid,
                fsrc,
                poid,
                int(grid_order_id or 0),
                int(strategy_run_id or 0),
                int(order_intent_id or 0),
                int(execution_event_id or 0),
                str(exchange_fill_id or ""),
                str(fee_status or "pending"),
                str(fee_source or ""),
                json.dumps(fees_by_ccy or ({commission_ccy: commission} if commission_ccy and commission_ccy != 'MIXED' else {})),
                str(exchange_order_id or ''),
                created_at,
            ),
        )
        row = cur.fetchone()
        db.commit()
        cur.close()
    return int((row or {}).get("id") or 0)


def _fetch_position(strategy_id: int, symbol: str, side: str) -> Dict[str, Any]:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "SELECT * FROM qd_strategy_positions WHERE strategy_id = %s AND symbol = %s AND side = %s",
            (int(strategy_id), str(symbol), str(side)),
        )
        row = cur.fetchone() or {}
        cur.close()
    return row if isinstance(row, dict) else {}


def _delete_position(strategy_id: int, symbol: str, side: str) -> None:
    side_l = str(side or "").strip().lower()
    seen: Set[str] = set()
    with get_db_connection() as db:
        cur = db.cursor()
        for sym in _position_symbol_candidates(symbol):
            if sym in seen:
                continue
            seen.add(sym)
            cur.execute(
                "DELETE FROM qd_strategy_positions WHERE strategy_id = %s AND symbol = %s AND side = %s",
                (int(strategy_id), str(sym), side_l),
            )
        db.commit()
        cur.close()


def patch_position_markers(
    *,
    strategy_id: int,
    symbol: str,
    side: str,
    current_price: float,
    highest_price: float = 0.0,
    lowest_price: float = 0.0,
) -> bool:
    """
    Update trailing / mark-price fields on an existing local row.

    Never inserts rows — live ``TradingExecutor`` uses this so it cannot
    resurrect a leg that ``PendingOrderWorker`` already closed.
    """
    side_l = str(side or "").strip().lower()
    if side_l not in ("long", "short"):
        return False
    px = float(current_price or 0.0)
    if px <= 0:
        return False

    row, sym_key = _fetch_position_fuzzy(int(strategy_id), symbol, side_l)
    if not row or float(row.get("size") or 0.0) <= 0:
        return False

    size = max(0.0, float(row.get("size") or 0.0))
    entry_price = max(0.0, float(row.get("entry_price") or 0.0))
    unrealized = calc_unrealized_pnl(side_l, entry_price, px, size)
    notional = entry_price * size
    pnl_percent = unrealized / notional * 100.0 if notional > 0 else 0.0
    hp = float(highest_price or 0.0)
    lp = float(lowest_price or 0.0)
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            UPDATE qd_strategy_positions
            SET current_price = %s,
                highest_price = CASE WHEN %s > 0 THEN %s ELSE highest_price END,
                lowest_price = CASE WHEN %s > 0 THEN %s ELSE lowest_price END,
                unrealized_pnl = %s,
                pnl_percent = %s,
                updated_at = NOW()
            WHERE strategy_id = %s AND symbol = %s AND side = %s AND size > 0
              AND size = %s AND entry_price = %s
            """,
            (
                px,
                hp,
                hp,
                lp,
                lp,
                unrealized,
                pnl_percent,
                int(strategy_id),
                str(sym_key),
                side_l,
                row.get("size"),
                row.get("entry_price"),
            ),
        )
        updated = int(getattr(cur, "rowcount", 0) or 0) > 0
        db.commit()
        cur.close()
    return updated


def mark_live_positions(
    strategy_id: int,
    prices: Mapping[str, Any],
) -> int:
    """Mark one strategy ledger from venue-scoped runtime prices."""
    normalized_prices: Dict[str, float] = {}
    ambiguous_symbols: Set[str] = set()
    for instrument_key, raw_price in (prices or {}).items():
        text = str(instrument_key or "").strip()
        if ":" in text:
            text = text.split(":", 1)[-1]
        symbol_key = normalize_strategy_symbol(text.split("@", 1)[0])
        try:
            price = float(raw_price or 0.0)
        except (TypeError, ValueError):
            continue
        if not symbol_key or price <= 0:
            continue
        previous = normalized_prices.get(symbol_key)
        if previous is not None and abs(previous - price) > max(1e-10, abs(previous) * 1e-10):
            ambiguous_symbols.add(symbol_key)
            continue
        normalized_prices[symbol_key] = price
    for symbol_key in ambiguous_symbols:
        normalized_prices.pop(symbol_key, None)
    if not normalized_prices:
        return 0

    updated = 0
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, symbol_canonical, symbol, side, size, entry_price
            FROM qd_strategy_positions
            WHERE strategy_id = %s AND size > 0
            FOR UPDATE
            """,
            (int(strategy_id),),
        )
        rows = cur.fetchall() or []
        for raw in rows:
            row = dict(raw)
            symbol_key = normalize_strategy_symbol(
                str(row.get("symbol_canonical") or row.get("symbol") or "")
            )
            current_price = normalized_prices.get(symbol_key)
            if not current_price:
                continue
            size = max(0.0, float(row.get("size") or 0.0))
            entry_price = max(0.0, float(row.get("entry_price") or 0.0))
            if size <= 0 or entry_price <= 0:
                continue
            side = str(row.get("side") or "long").strip().lower()
            unrealized = calc_unrealized_pnl(side, entry_price, current_price, size)
            notional = entry_price * size
            pnl_percent = unrealized / notional * 100.0 if notional > 0 else 0.0
            cur.execute(
                """
                UPDATE qd_strategy_positions
                SET current_price = %s,
                    highest_price = GREATEST(COALESCE(highest_price, 0), %s),
                    lowest_price = CASE
                        WHEN COALESCE(lowest_price, 0) <= 0 THEN %s
                        ELSE LEAST(lowest_price, %s)
                    END,
                    unrealized_pnl = %s,
                    pnl_percent = %s,
                    updated_at = NOW()
                WHERE id = %s AND strategy_id = %s AND size > 0
                """,
                (
                    current_price,
                    current_price,
                    current_price,
                    current_price,
                    unrealized,
                    pnl_percent,
                    int(row.get("id") or 0),
                    int(strategy_id),
                ),
            )
            updated += int(cur.rowcount or 0)
        db.commit()
        cur.close()
    return updated


def upsert_position(
    *,
    strategy_id: int,
    symbol: str,
    side: str,
    size: float,
    entry_price: float,
    current_price: float,
    highest_price: float = 0.0,
    lowest_price: float = 0.0,
    user_id: int = None,
    leg: Optional["LegContext"] = None,
    market_type: str = "",
    credential_id: int = 0,
    inst_id: str = "",
    strategy_run_id: int = 0,
) -> None:
    if user_id is None:
        user_id = _get_user_id_from_strategy(strategy_id)
    sym_key = normalize_strategy_symbol(symbol) or str(symbol or "").strip()
    mt = str(market_type or "").strip().lower()
    cred = int(credential_id or 0)
    iid = str(inst_id or "").strip()
    if leg is not None:
        mt = mt or leg.normalized_market_type()
        cred = cred or int(leg.credential_id or 0)
        iid = iid or str(leg.inst_id or "")
    if mt in ("futures", "future", "perp", "perpetual"):
        mt = "swap"
    if not mt:
        mt = "swap"

    unrealized = calc_unrealized_pnl(side, entry_price, current_price, size)
    notional = float(entry_price or 0.0) * float(size or 0.0)
    pnl_percent = unrealized / notional * 100.0 if notional > 0 else 0.0
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            INSERT INTO qd_strategy_positions
            (user_id, strategy_id, symbol, symbol_canonical, side, size, entry_price, current_price,
             highest_price, lowest_price, market_type, credential_id, inst_id, strategy_run_id,
             unrealized_pnl, pnl_percent, updated_at)
            VALUES
            (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT(strategy_id, symbol, side) DO UPDATE SET
                symbol_canonical = excluded.symbol_canonical,
                size = excluded.size,
                entry_price = excluded.entry_price,
                current_price = excluded.current_price,
                unrealized_pnl = excluded.unrealized_pnl,
                pnl_percent = excluded.pnl_percent,
                highest_price = CASE WHEN excluded.highest_price > 0 THEN excluded.highest_price ELSE qd_strategy_positions.highest_price END,
                lowest_price = CASE WHEN excluded.lowest_price > 0 THEN excluded.lowest_price ELSE qd_strategy_positions.lowest_price END,
                market_type = excluded.market_type,
                credential_id = CASE WHEN excluded.credential_id > 0 THEN excluded.credential_id ELSE qd_strategy_positions.credential_id END,
                inst_id = CASE WHEN excluded.inst_id <> '' THEN excluded.inst_id ELSE qd_strategy_positions.inst_id END,
                strategy_run_id = CASE WHEN excluded.strategy_run_id > 0 THEN excluded.strategy_run_id ELSE qd_strategy_positions.strategy_run_id END,
                position_state = 'open',
                tradable_size = 0,
                residual_reason = '',
                residual_evidence_json = '{}'::jsonb,
                residual_classified_at = NULL,
                updated_at = NOW()
            """,
            (
                int(user_id),
                int(strategy_id),
                sym_key,
                sym_key,
                str(side),
                float(size or 0.0),
                float(entry_price or 0.0),
                float(current_price or 0.0),
                float(highest_price or 0.0),
                float(lowest_price or 0.0),
                mt,
                cred,
                iid,
                int(strategy_run_id or 0),
                unrealized,
                pnl_percent,
            ),
        )
        db.commit()
        cur.close()
    _purge_position_symbol_duplicates(int(strategy_id), str(side), sym_key)


def apply_fill_to_local_position(
    *,
    strategy_id: int,
    symbol: str,
    signal_type: str,
    filled: float,
    avg_price: float,
    leg: Optional["LegContext"] = None,
    strategy_run_id: int = 0,
) -> Tuple[Optional[float], Optional[Dict[str, Any]], Optional[float]]:
    """
    Apply a fill to the local position snapshot.

    Returns ``(profit, updated_position_row_or_none, matched_entry_price)``.
      * ``profit`` and ``matched_entry_price`` are only populated on close /
        reduce fills (best-effort, based on the local entry_price snapshot).
      * ``matched_entry_price`` is the FIFO-averaged entry price of the leg
        that was (partially) closed by this fill — i.e. the cost basis of the
        matched grid trade. Surfaced so the executor can persist it on the
        trade row and the UI can compute / show "grid profit per match".
    """
    sig = (signal_type or "").strip().lower()
    filled_qty = float(filled or 0.0)
    px = float(avg_price or 0.0)
    if filled_qty <= 0 or px <= 0:
        return None, None, None

    if "long" in sig:
        side = "long"
    elif "short" in sig:
        side = "short"
    else:
        return None, None, None

    is_open = sig.startswith("open_") or sig.startswith("add_")
    is_close = sig.startswith("close_") or sig.startswith("reduce_")

    sid = int(strategy_id)
    current, _matched = _fetch_position_fuzzy(sid, symbol, side)
    cur_size = float(current.get("size") or 0.0)
    cur_entry = float(current.get("entry_price") or 0.0)
    cur_high = float(current.get("highest_price") or 0.0)
    cur_low = float(current.get("lowest_price") or 0.0)
    sym_key = _resolve_write_symbol(current, cur_size, symbol)

    profit: Optional[float] = None
    matched_entry: Optional[float] = None

    if is_open:
        new_size = float(to_decimal(current.get("size") or 0) + to_decimal(filled))
        if new_size <= 0:
            return None, None, None
        # Weighted average entry.
        if cur_size > 0 and cur_entry > 0:
            new_entry = (cur_size * cur_entry + filled_qty * px) / new_size
        else:
            new_entry = px
        new_high = max(cur_high or px, px)
        new_low = min(cur_low or px, px)
        upsert_position(
            strategy_id=sid,
            symbol=sym_key,
            side=side,
            size=new_size,
            entry_price=new_entry,
            current_price=px,
            highest_price=new_high,
            lowest_price=new_low,
            leg=leg,
            strategy_run_id=int(strategy_run_id or 0),
        )
        return None, _fetch_position(sid, sym_key, side), None

    if is_close:
        # Calculate PnL using local entry price.
        if cur_size > 0 and cur_entry > 0:
            close_qty = min(cur_size, filled_qty)
            if side == "long":
                profit = (px - cur_entry) * close_qty
            else:
                profit = (cur_entry - px) * close_qty
            matched_entry = cur_entry

        new_size = float(to_decimal(current.get("size") or 0) - to_decimal(filled))
        # Only absorb binary rounding noise relative to this fill, not real small holdings.
        rounding_noise = 2 * max(math.ulp(cur_size), math.ulp(filled_qty))
        if new_size <= rounding_noise:
            _delete_position(sid, sym_key, side)
            return profit, None, matched_entry
        # Keep entry price for remaining position.
        new_high = max(cur_high or px, px)
        new_low = min(cur_low or px, px)
        upsert_position(
            strategy_id=sid,
            symbol=sym_key,
            side=side,
            size=new_size,
            entry_price=cur_entry if cur_entry > 0 else px,
            current_price=px,
            highest_price=new_high,
            lowest_price=new_low,
            leg=leg,
            strategy_run_id=int(strategy_run_id or 0),
        )
        return profit, _fetch_position(sid, sym_key, side), matched_entry

    return None, None, None
