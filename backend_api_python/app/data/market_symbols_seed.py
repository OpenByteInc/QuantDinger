"""
Market symbols seed data and lookup functions.

Data is stored in PostgreSQL table `qd_market_symbols` (initialized via migrations/init.sql).
This module provides helper functions to query hot symbols, search, and get symbol names.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from app.services.market.names import listing_filter, normalize_catalog_keyword, search_condition
from app.utils.logger import get_logger

logger = get_logger(__name__)


def _searchable_symbols(market: str) -> tuple[str, tuple]:
    """Filter the catalogue before ranking duplicates or applying a page limit."""
    clause, params = listing_filter(market, 'symbol', 'exchange')
    sql = f"""(
    SELECT market, symbol, name, sort_order, is_hot
    FROM (
        SELECT market, symbol, name, sort_order,
               MAX(is_hot) OVER (PARTITION BY market, UPPER(symbol)) AS is_hot,
               ROW_NUMBER() OVER (
                   PARTITION BY market, UPPER(symbol)
                   ORDER BY sort_order DESC, id ASC
               ) AS occurrence
        FROM qd_market_symbols
        WHERE market = ? AND is_active = 1 {clause}
    ) ranked
    WHERE occurrence = 1
)"""
    return sql, (market, *params)


def _get_db_connection():
    """Get database connection, returns None if not available."""
    try:
        from app.utils.db import get_db_connection
        return get_db_connection()
    except Exception:
        return None


def get_hot_symbols(market: str, limit: int = 10) -> List[Dict]:
    """
    Get hot symbols for a market.
    
    Args:
        market: Market name (e.g., 'Crypto', 'USStock', 'Forex')
        limit: Maximum number of results
        
    Returns:
        List of {market, symbol, name} dicts
    """
    market = (market or '').strip()
    if not market:
        return []
    
    catalog, params = _searchable_symbols(market)
    try:
        with _get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"""
                SELECT market, symbol, name FROM {catalog} s
                WHERE is_hot = 1
                ORDER BY sort_order DESC
                LIMIT ?
                """,
                (*params, max(limit, 0))
            )
            rows = cur.fetchall() or []
            cur.close()
            return [{'market': r['market'], 'symbol': r['symbol'], 'name': r.get('name') or ''} for r in rows]
    except Exception as e:
        logger.debug(f"get_hot_symbols from DB failed: {e}")
        return []


def search_symbols(market: str, keyword: str, limit: int = 20) -> List[Dict]:
    """
    Search symbols by keyword.
    
    Args:
        market: Market name
        keyword: Search keyword (matches symbol or name)
        limit: Maximum number of results
        
    Returns:
        List of {market, symbol, name} dicts
    """
    market = (market or '').strip()
    kw = normalize_catalog_keyword(market, keyword)
    if not market or not kw:
        return []
    
    pattern = f'%{kw}%'
    prefix_pattern = f'{kw}%'
    name_clause, name_params = search_condition(market, 's.symbol', ['s.name'], kw)
    catalog, params = _searchable_symbols(market)
    
    try:
        with _get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"""
                SELECT market, symbol, name FROM {catalog} s
                WHERE UPPER(symbol) = UPPER(?)
                LIMIT ?
                """,
                (*params, kw, max(limit, 0))
            )
            exact_rows = cur.fetchall() or []
            if exact_rows:
                cur.close()
                return [
                    {'market': r['market'], 'symbol': r['symbol'], 'name': r.get('name') or ''}
                    for r in exact_rows
                ]

            cur.execute(
                f"""
                SELECT market, symbol, name FROM {catalog} s
                WHERE {name_clause}
                ORDER BY
                  CASE
                    WHEN UPPER(symbol) = UPPER(?) THEN 0
                    WHEN UPPER(symbol) LIKE UPPER(?) THEN 1
                    WHEN UPPER(symbol) LIKE UPPER(?) THEN 2
                    WHEN UPPER(name) LIKE UPPER(?) THEN 3
                    WHEN UPPER(s.symbol) IN (
                      SELECT UPPER(symbol) FROM qd_market_symbol_aliases
                      WHERE market = ? AND is_active = 1 AND UPPER(alias) = UPPER(?)
                    ) THEN 4
                    WHEN UPPER(s.symbol) IN (
                      SELECT UPPER(symbol) FROM qd_market_symbol_aliases
                      WHERE market = ? AND is_active = 1 AND UPPER(alias) LIKE UPPER(?)
                    ) THEN 5
                    ELSE 6
                  END,
                  sort_order DESC,
                  LENGTH(symbol) ASC,
                  symbol ASC
                LIMIT ?
                """,
                (
                    *params,
                    *name_params,
                    kw,
                    prefix_pattern,
                    pattern,
                    prefix_pattern,
                    market,
                    kw,
                    market,
                    prefix_pattern,
                    max(limit, 0),
                )
            )
            rows = cur.fetchall() or []
            cur.close()
            return [{'market': r['market'], 'symbol': r['symbol'], 'name': r.get('name') or ''} for r in rows]
    except Exception as e:
        logger.debug(f"search_symbols from DB failed: {e}")
        return _search_symbols_without_aliases(market, kw, limit)


def _search_symbols_without_aliases(market: str, keyword: str, limit: int) -> List[Dict]:
    pattern = f'%{keyword}%'
    prefix_pattern = f'{keyword}%'
    catalog, params = _searchable_symbols(market)
    try:
        with _get_db_connection() as db:
            cur = db.cursor()
            cur.execute(
                f"""
                SELECT market, symbol, name FROM {catalog} s
                WHERE UPPER(symbol) LIKE UPPER(?) OR UPPER(name) LIKE UPPER(?)
                ORDER BY
                  CASE
                    WHEN UPPER(symbol) = UPPER(?) THEN 0
                    WHEN UPPER(symbol) LIKE UPPER(?) THEN 1
                    WHEN UPPER(symbol) LIKE UPPER(?) THEN 2
                    WHEN UPPER(name) LIKE UPPER(?) THEN 3
                    ELSE 4
                  END,
                  sort_order DESC,
                  LENGTH(symbol) ASC,
                  symbol ASC
                LIMIT ?
                """,
                (
                    *params,
                    pattern,
                    pattern,
                    keyword,
                    prefix_pattern,
                    pattern,
                    prefix_pattern,
                    max(limit, 0),
                )
            )
            rows = cur.fetchall() or []
            cur.close()
            return [{'market': r['market'], 'symbol': r['symbol'], 'name': r.get('name') or ''} for r in rows]
    except Exception as e:
        logger.debug(f"search_symbols fallback failed: {e}")
        return []


def _normalize_for_match(market: str, symbol: str) -> str:
    """Normalize symbol for matching."""
    m = (market or '').strip()
    s = (symbol or '').strip().upper()
    if not m or not s:
        return s

    return s


def get_symbol_name(market: str, symbol: str) -> Optional[str]:
    """
    Get display name for a symbol.
    
    Args:
        market: Market name
        symbol: Symbol (e.g., 'AAPL', 'BTC/USDT', '600519')
        
    Returns:
        Symbol name or None if not found
    """
    m = (market or '').strip()
    if not m:
        return None

    s = _normalize_for_match(m, symbol)
    if not s:
        return None

    # Crypto: allow user to pass BTC (try BTC/USDT) or full pair
    candidate_symbols = [s]
    if m == 'Crypto' and '/' not in s:
        candidate_symbols.append(f"{s}/USDT")

    try:
        with _get_db_connection() as db:
            cur = db.cursor()
            for cand in candidate_symbols:
                cur.execute(
                    "SELECT name FROM qd_market_symbols WHERE market = ? AND UPPER(symbol) = ?",
                    (m, cand.upper())
                )
                row = cur.fetchone()
                if row and row.get('name'):
                    cur.close()
                    return str(row['name'])
            cur.close()
    except Exception as e:
        logger.debug(f"get_symbol_name from DB failed: {e}")
    
    return None
