"""Logical-asset watchlist business logic."""

import re
from typing import Optional

from app.services.market.assets import AssetResolutionError, active_product_contexts, get_asset_capabilities, get_market_asset
from app.utils.db import get_db_connection

VALID_MARKETS = frozenset({
    "Crypto", "USStock", "CNStock", "HKStock", "Forex", "Futures", "MOEX",
})
CN_A_SHARE_PATTERN = re.compile(r"^\d{6}$")


def normalize_symbol(symbol: str) -> str:
    return (symbol or "").strip().upper()


def validate_watchlist_pair(market: str, symbol: str) -> Optional[str]:
    """Validate a market/symbol pair before resolving it to a logical asset."""
    if market not in VALID_MARKETS:
        return f"Unsupported market '{market}'. Must be one of: {', '.join(sorted(VALID_MARKETS))}"
    if not symbol:
        return "Empty symbol"
    if CN_A_SHARE_PATTERN.match(symbol) and market != "CNStock":
        return f"Symbol '{symbol}' looks like a Chinese A-share code; market must be CNStock, not {market}"
    if symbol.endswith(".HK") and market != "HKStock":
        return f"Symbol '{symbol}' looks like a Hong Kong stock; market must be HKStock, not {market}"
    if market == "Crypto" and "/" not in symbol:
        return f"Crypto symbol '{symbol}' must be a BASE/QUOTE pair (e.g. BTC/USDT)."
    return None


def list_watchlist(user_id: int) -> list[dict]:
    """Return user-selected logical assets without venue or product bindings."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT w.id, w.asset_id, a.asset_key, a.market, a.symbol, a.name,
                   a.asset_class, a.product_type, a.underlying_market,
                   a.underlying_symbol, w.sort_order, w.created_at, w.updated_at
            FROM qd_watchlist w
            JOIN qd_market_assets a ON a.id = w.asset_id AND a.is_active = 1
            WHERE w.user_id = ?
            ORDER BY w.sort_order ASC NULLS LAST, w.id DESC
            """,
            (user_id,),
        )
        rows = [dict(row) for row in (cur.fetchall() or [])]
        cur.close()

    products = active_product_contexts(row["asset_id"] for row in rows)
    for row in rows:
        contexts = products.get(int(row["asset_id"]), [])
        row["market_types"] = sorted({p["market_type"] for p in contexts})
        row["exchange_ids"] = sorted({p["exchange_id"] for p in contexts if p["exchange_id"]})
        row["product_count"] = len(contexts)
    return rows


def add_watchlist_item(
    user_id: int,
    *,
    asset_id: int = 0,
) -> tuple[bool, str]:
    """Persist one catalog-backed logical asset."""
    if int(asset_id or 0) <= 0:
        return False, "market.assetIdRequired"

    try:
        asset = get_market_asset(asset_id=int(asset_id))
    except AssetResolutionError as exc:
        from app.utils.public_errors import public_error_message
        return False, public_error_message(exc, {"market.assetAmbiguous", "market.assetNotFound"}, "market.assetNotFound")
    if not asset:
        return False, "market.assetNotFound"
    if asset.get('market') == 'Futures':
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime('%Y%m%d')
        contexts = get_asset_capabilities(int(asset['asset_id'])).get('contexts') or []
        def active_contract(context):
            meta = context.get('product_meta') or {}
            expiry = str(meta.get('expiry') or '')
            last_trade = str(meta.get('last_trade_date') or expiry).replace('-', '')
            return bool(re.fullmatch(r'\d{8}', expiry) and expiry >= today and last_trade >= today)
        if not any(active_contract(context) for context in contexts):
            return False, "market.assetNotFound"

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            INSERT INTO qd_watchlist (user_id, asset_id, sort_order, created_at, updated_at)
            VALUES (
                ?, ?,
                COALESCE((SELECT MIN(sort_order) FROM qd_watchlist WHERE user_id = ?), 0) - 1,
                NOW(), NOW()
            )
            ON CONFLICT (user_id, asset_id) DO UPDATE SET updated_at = NOW()
            """,
            (user_id, asset["asset_id"], user_id),
        )
        db.commit()
        cur.close()
    return True, "success"


def remove_watchlist_item(
    user_id: int,
    *,
    asset_id: int = 0,
) -> bool:
    """Remove one logical asset from the user's watchlist."""
    resolved_asset_id = int(asset_id or 0)
    if resolved_asset_id <= 0:
        return False

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            "DELETE FROM qd_watchlist WHERE user_id = ? AND asset_id = ?",
            (user_id, resolved_asset_id),
        )
        deleted = int(cur.rowcount or 0)
        db.commit()
        cur.close()
    return deleted > 0


def get_user_watchlist_pairs(user_id: int) -> list[dict]:
    """Return logical assets for quote-source resolution."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT a.id AS asset_id, a.market, a.symbol, a.product_type,
                   a.underlying_market, a.underlying_symbol
            FROM qd_watchlist w
            JOIN qd_market_assets a ON a.id = w.asset_id AND a.is_active = 1
            WHERE w.user_id = ?
            ORDER BY w.sort_order ASC NULLS LAST, w.id DESC
            """,
            (user_id,),
        )
        rows = [dict(row) for row in (cur.fetchall() or [])]
        cur.close()
    return rows


def reorder_watchlist(user_id: int, asset_ids: list) -> int:
    """Persist the manual display order of one user's watchlist.

    Only assets already saved by this user are touched, so a stale or hostile
    payload cannot reorder another account's rows. Returns the number of rows
    whose stored order actually changed.
    """
    ids: list[int] = []
    for raw in asset_ids or []:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            continue
        if value > 0 and value not in ids:
            ids.append(value)
    if not ids:
        return 0

    updated = 0
    with get_db_connection() as db:
        cur = db.cursor()
        for position, asset_id in enumerate(ids):
            cur.execute(
                """
                UPDATE qd_watchlist
                SET sort_order = ?, updated_at = NOW()
                WHERE user_id = ? AND asset_id = ? AND COALESCE(sort_order, -2147483648) <> ?
                """,
                (position, user_id, asset_id, position),
            )
            updated += int(cur.rowcount or 0)
        db.commit()
        cur.close()
    return updated
