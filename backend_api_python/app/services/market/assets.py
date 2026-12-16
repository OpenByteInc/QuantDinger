"""Logical market assets and exact runtime instrument resolution."""

from __future__ import annotations

import json
import re
from typing import Any

from app.services.market.instrument_products import PRODUCT_CRYPTO
from app.services.market.names import listing_filter, normalize_catalog_keyword, search_condition
from app.services.market_context import default_crypto_exchange_id
from app.services.openapi_brokers.symbols import equity_symbol
from app.utils.db import get_db_connection


class AssetResolutionError(ValueError):
    """Raised when a logical asset cannot be resolved to one exact product."""


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _json_object(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def normalize_asset_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    result = dict(row)
    result["id"] = int(result.get("id") or result.get("asset_id") or 0)
    result["asset_id"] = result["id"]
    result["market"] = _clean(result.get("market"))
    result["symbol"] = _clean(result.get("symbol")).upper()
    result["name"] = _clean(result.get("name")) or result["symbol"]
    result["asset_class"] = _clean(result.get("asset_class")).lower()
    result["product_type"] = _clean(result.get("product_type")).lower()
    result["underlying_market"] = _clean(result.get("underlying_market"))
    result["underlying_symbol"] = _clean(result.get("underlying_symbol")).upper()
    return result


def normalize_product_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    result = dict(row)
    result["asset_id"] = int(result.get("asset_id") or 0)
    result["exchange_id"] = _clean(result.get("exchange_id") or result.get("exchange")).lower()
    result["market_type"] = _clean(result.get("market_type") or "spot").lower()
    result["instrument_id"] = _clean(result.get("instrument_id"))
    result["settle_currency"] = _clean(result.get("settle_currency")).upper()
    result["product_type"] = _clean(result.get("product_type") or PRODUCT_CRYPTO).lower()
    result["api_family"] = _clean(result.get("api_family") or result["market_type"]).lower()
    result["product_meta"] = _json_object(result.get("product_meta"))
    return result


def get_market_asset(
    *,
    asset_id: int = 0,
    market: str = "",
    symbol: str = "",
    product_type: str = "",
    underlying_market: str = "",
    underlying_symbol: str = "",
) -> dict[str, Any] | None:
    clauses = ["is_active = 1"]
    params: list[Any] = []
    if int(asset_id or 0) > 0:
        clauses.append("id = ?")
        params.append(int(asset_id))
    else:
        clauses.extend(["market = ?", "UPPER(symbol) = UPPER(?)"])
        params.extend([_clean(market), _clean(symbol)])
        if product_type:
            clauses.append("product_type = ?")
            params.append(_clean(product_type).lower())
        if underlying_market:
            clauses.append("underlying_market = ?")
            params.append(_clean(underlying_market))
        if underlying_symbol:
            clauses.append("UPPER(underlying_symbol) = UPPER(?)")
            params.append(_clean(underlying_symbol))

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT id, asset_key, market, symbol, name, asset_class, product_type,
                   underlying_market, underlying_symbol, is_active
            FROM qd_market_assets
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE WHEN product_type = 'crypto' THEN 0 ELSE 1 END, id
            LIMIT 2
            """,
            tuple(params),
        )
        rows = cur.fetchall() or []
        cur.close()
    if not rows and not asset_id and market in {'HKStock','USStock'}:
        from app.services.market.data_scope import canonical_equity_symbol
        canonical = canonical_equity_symbol(market,symbol)
        aliases = {canonical}
        if market == 'HKStock' and canonical.isdigit():
            for code in {canonical,str(int(canonical))}:
                aliases.update({code+'.HK','HK'+code,'HK.'+code})
        elif market == 'USStock':
            aliases.add(canonical.replace('.','-'))
        # Exact IDs and symbols remain stable; aliases never silently merge assets.
        rows = _get_asset_aliases(market,sorted(aliases),product_type,underlying_market,underlying_symbol)
        if len(rows)>1:
            raise AssetResolutionError('market.assetAmbiguous')
    if not rows:
        return None
    if len(rows) > 1 and not product_type and not asset_id:
        raise AssetResolutionError("market.assetAmbiguous")
    return normalize_asset_row(rows[0])


def _get_asset_aliases(market, aliases, product_type, underlying_market, underlying_symbol):
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            placeholders=','.join('?' for _ in aliases)
            cur.execute(f'''SELECT id,asset_key,market,symbol,name,asset_class,product_type,
                underlying_market,underlying_symbol,is_active FROM qd_market_assets
                WHERE is_active=1 AND market=? AND UPPER(symbol) IN ({placeholders})
                AND (?='' OR product_type=?) AND (?='' OR underlying_market=?)
                AND (?='' OR UPPER(underlying_symbol)=UPPER(?)) LIMIT 2''',
                (market,*aliases,product_type,product_type,underlying_market,underlying_market,underlying_symbol,underlying_symbol))
            return cur.fetchall() or []
        finally:
            cur.close()


def search_market_assets(*, market: str, keyword: str, limit: int = 20) -> list[dict[str, Any]]:
    normalized_market = _clean(market)
    normalized_keyword = normalize_catalog_keyword(normalized_market, keyword)
    safe_limit = max(1, min(int(limit or 20), 100))
    if not normalized_market or (not normalized_keyword and normalized_market != 'Futures'):
        return []

    like_value = f"%{normalized_keyword}%"
    futures_clause = ""
    catalog_params = []
    if normalized_market == 'Futures':
        futures_clause = """
            AND s.product_meta::jsonb->>'expiry' ~ '^[0-9]{8}$'
            AND s.product_meta::jsonb->>'expiry' >= TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYYMMDD')
            AND COALESCE(NULLIF(REPLACE(s.product_meta::jsonb->>'last_trade_date', '-', ''), ''), s.product_meta::jsonb->>'expiry') >= TO_CHAR(CURRENT_TIMESTAMP AT TIME ZONE 'UTC', 'YYYYMMDD')
        """
        from app.services.market.dated_futures import futures_products
        if normalized_keyword in {item['symbol'] for item in futures_products()}:
            futures_clause += " AND s.product_meta::jsonb->>'root' = ?"
            catalog_params.append(normalized_keyword)
            like_value = '%%'
    name_clause, name_params = search_condition(
        normalized_market, 'qd_market_assets.symbol',
        ['qd_market_assets.name', 'qd_market_assets.underlying_symbol'], normalized_keyword,
    )
    if like_value == '%%':
        name_clause, name_params = '1 = 1', []
    listing_clause, listing_params = listing_filter(normalized_market, 'qd_market_assets.symbol', 's.exchange')
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT id, asset_key, market, symbol, name, asset_class, product_type,
                   underlying_market, underlying_symbol, is_active
            FROM qd_market_assets
            WHERE market = ? AND is_active = 1
              AND {name_clause}
              AND EXISTS (
                SELECT 1 FROM qd_market_symbols s
                WHERE s.asset_id = qd_market_assets.id AND s.is_active = 1
                {listing_clause}
                {futures_clause}
              )
            ORDER BY
              CASE WHEN UPPER(symbol) = ? THEN 0 WHEN UPPER(symbol) LIKE ? THEN 1 ELSE 2 END,
              symbol, id
            {'' if normalized_market == 'HKStock' else 'LIMIT ?'}
            """,
            (
                normalized_market,
                *name_params,
                *listing_params,
                *catalog_params,
                normalized_keyword,
                f"{normalized_keyword}%",
                *([] if normalized_market == 'HKStock' else [safe_limit]),
            ),
        )
        assets = [normalize_asset_row(row) for row in (cur.fetchall() or [])]
        if normalized_market == 'HKStock':
            # Collapse legacy aliases before pagination while retaining real catalog IDs.
            unique = {}
            for asset in assets:
                if not asset:
                    continue
                symbol = equity_symbol(asset['symbol'], 'HKStock')
                underlying = equity_symbol(asset['underlying_symbol'], asset['underlying_market'])
                key = (symbol, asset['product_type'], asset['underlying_market'], underlying)
                existing = unique.get(key)
                if existing is None or asset['symbol'] == symbol.removesuffix('.HK'):
                    unique[key] = asset
            assets = list(unique.values())[:safe_limit]
            for asset in assets:
                canonical = equity_symbol(asset['symbol'], 'HKStock')
                if re.fullmatch(r'\d{5}\.HK', canonical):
                    asset['symbol'] = canonical[:-3]
        asset_ids = [int(asset["asset_id"]) for asset in assets if asset]
        products_by_asset: dict[int, list[dict[str, Any]]] = {asset_id: [] for asset_id in asset_ids}
        if asset_ids:
            placeholders = ",".join("?" for _ in asset_ids)
            cur.execute(
                f"""
                SELECT asset_id, exchange AS exchange_id, market_type, instrument_id,
                       settle_currency, product_type, api_family, product_meta
                FROM qd_market_symbols
                WHERE asset_id IN ({placeholders}) AND is_active = 1
                ORDER BY asset_id, exchange, market_type, instrument_id
                """,
                tuple(asset_ids),
            )
            for row in cur.fetchall() or []:
                product = normalize_product_row(row)
                products_by_asset.setdefault(int(product["asset_id"]), []).append(product)
        cur.close()

    output: list[dict[str, Any]] = []
    for asset in assets:
        if not asset:
            continue
        products = products_by_asset.get(int(asset["asset_id"]), [])
        asset["market_types"] = sorted({p["market_type"] for p in products if p.get("market_type")})
        asset["exchange_ids"] = sorted({p["exchange_id"] for p in products if p.get("exchange_id")})
        asset["product_count"] = len(products)
        if normalized_market == 'Futures':
            asset['expiry'] = min((p['product_meta'].get('expiry', '') for p in products if p['product_meta'].get('expiry')), default='')
        output.append(asset)
    if normalized_market == 'Futures':
        output.sort(key=lambda item: (item.get('expiry', ''), item['symbol']))
    return output


def get_asset_capabilities(asset_id: int, *, exchange_id: str = "") -> dict[str, Any]:
    asset = get_market_asset(asset_id=int(asset_id or 0))
    if not asset:
        raise AssetResolutionError("market.assetNotFound")
    clauses = ["asset_id = ?", "is_active = 1"]
    params: list[Any] = [asset["asset_id"]]
    if exchange_id:
        clauses.append("LOWER(exchange) = ?")
        params.append(_clean(exchange_id).lower())
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT asset_id, market, symbol, name, exchange AS exchange_id, market_type,
                   instrument_id, settle_currency, asset_class, product_type, api_family,
                   underlying_market, underlying_symbol, product_meta, metadata_updated_at
            FROM qd_market_symbols
            WHERE {' AND '.join(clauses)}
            ORDER BY exchange, CASE market_type WHEN 'spot' THEN 0 WHEN 'swap' THEN 1 ELSE 2 END,
                     instrument_id
            """,
            tuple(params),
        )
        products = [normalize_product_row(row) for row in (cur.fetchall() or [])]
        cur.close()
    return {
        "asset": asset,
        "asset_id": asset["asset_id"],
        "market_types": sorted({p["market_type"] for p in products if p}),
        "exchange_ids": sorted({p["exchange_id"] for p in products if p and p.get("exchange_id")}),
        "contexts": [p for p in products if p],
    }


def active_product_contexts(asset_ids):
    """Resolve a list of logical assets with one catalog query."""
    ids = sorted({int(key) for key in asset_ids if key})
    if not ids:
        return {}
    result = {}
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            f"""
            SELECT s.asset_id, s.market, s.symbol, s.name, s.exchange AS exchange_id, s.market_type,
                   s.instrument_id, s.settle_currency, s.asset_class, s.product_type, s.api_family,
                   s.underlying_market, s.underlying_symbol, s.product_meta, s.metadata_updated_at
            FROM qd_market_symbols s
            JOIN qd_market_assets a ON a.id = s.asset_id AND a.is_active = 1
            WHERE s.is_active = 1 AND s.asset_id IN ({",".join("?" for _ in ids)})
            ORDER BY s.asset_id, s.exchange, s.market_type, s.instrument_id
            """,
            tuple(ids),
        )
        for row in cur.fetchall() or []:
            product = normalize_product_row(row)
            if product:
                result.setdefault(product["asset_id"], []).append(product)
        cur.close()
    return result


def resolve_research_instrument(
    asset_id: int,
    *,
    preferred_exchange_id: str = "",
    preferred_market_type: str = "spot",
) -> dict[str, Any]:
    """Choose a deterministic quote context without persisting it on the watchlist."""
    capabilities = get_asset_capabilities(int(asset_id or 0))
    return choose_research_instrument(capabilities.get("contexts"), preferred_exchange_id, preferred_market_type)


def choose_research_instrument(contexts, preferred_exchange_id="", preferred_market_type="spot"):
    if not contexts:
        raise AssetResolutionError("market.assetHasNoProducts")
    exchange_id = _clean(preferred_exchange_id).lower()
    market_type = _clean(preferred_market_type or "spot").lower()
    # A legacy generic spot entry is not evidence the default venue lists this pair.
    has_placeholder = any(p.get("market") == "Crypto" and not p.get("exchange_id") for p in contexts)
    default_venue = default_crypto_exchange_id() if has_placeholder else None
    ranked = sorted(
        contexts,
        key=lambda product: (
            0 if exchange_id and product.get("exchange_id") == exchange_id else 1,
            0 if product.get("market_type") == market_type else 1,
            0 if product.get("market_type") == "spot" else 1,
            0 if default_venue and product.get("exchange_id") == default_venue else 1,
            1 if has_placeholder and not product.get("exchange_id") else 0,
            product.get("exchange_id") or "",
            product.get("instrument_id") or "",
        ),
    )
    return ranked[0]


def resolve_runtime_instrument(
    *,
    asset_id: int = 0,
    market: str = "",
    symbol: str = "",
    exchange_id: str,
    market_type: str,
    product_type: str = "",
) -> dict[str, Any]:
    """Resolve one logical asset against the selected account and product type."""
    normalized_exchange = _clean(exchange_id).lower()
    normalized_market_type = _clean(market_type).lower()
    if not normalized_exchange:
        raise AssetResolutionError("strategyV2.instrumentVenueRequired")
    if normalized_market_type not in {"spot", "swap"}:
        raise AssetResolutionError("strategyV2.instrumentMarketTypeRequired")
    asset = get_market_asset(
        asset_id=int(asset_id or 0),
        market=market,
        symbol=symbol,
        product_type=product_type,
    )
    if not asset:
        raise AssetResolutionError("market.assetNotFound")

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT asset_id, market, symbol, name, exchange AS exchange_id, market_type,
                   instrument_id, settle_currency, asset_class, product_type, api_family,
                   underlying_market, underlying_symbol, product_meta, metadata_updated_at
            FROM qd_market_symbols
            WHERE asset_id = ? AND LOWER(exchange) = ? AND market_type = ? AND is_active = 1
            ORDER BY metadata_updated_at DESC NULLS LAST, id DESC
            LIMIT 2
            """,
            (asset["asset_id"], normalized_exchange, normalized_market_type),
        )
        rows = cur.fetchall() or []
        cur.close()
    if not rows:
        raise AssetResolutionError("strategyV2.instrumentUnavailableForAccount")
    if len(rows) > 1:
        instrument_ids = {_clean(row.get("instrument_id")) for row in rows}
        if len(instrument_ids) > 1:
            raise AssetResolutionError("strategyV2.instrumentResolutionAmbiguous")
    product = normalize_product_row(rows[0])
    product["asset"] = asset
    return product
