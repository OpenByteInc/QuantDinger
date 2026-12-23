"""Equity market scopes backed by the existing logical asset master."""
import re

MARKETS = ('HKStock', 'USStock', 'CNStock')
US_LISTING_VENUES = (
    'NASDAQ', 'NYSE', 'NYSE AMERICAN', 'NYSE ARCA', 'CBOE BZX', 'IEX',
    'TEXAS STOCK EXCHANGE', 'NYSE TEXAS', 'F', 'M', 'AMEX', 'NYSE MKT',
)
US_SEARCH_VENUES = frozenset({
    'NMS', 'NGM', 'NCM', 'NYQ', 'ASE', 'PCX', 'BTS', 'BATS', 'IEX',
    'PNK', 'OQB', 'OQX', 'OTC', *US_LISTING_VENUES,
})


def us_listing_symbol(symbol):
    """Keep US share classes and exchange issue suffixes distinct from Yahoo country suffixes."""
    value = str(symbol or '').strip().upper()
    return bool(re.fullmatch(r'[A-Z][A-Z0-9]*(?:[.](?:[A-Z]|WS[A-Z]?|RT|PR[A-Z]?)|[-$^+][A-Z0-9]+)?', value))


def market_members(market, *, include_funds=False, symbol=None):
    from app.services.fundamental_sync import query
    if market not in MARKETS:
        raise ValueError('fundamentalSync.unsupportedUniverse')
    symbol_filter = 'AND a.symbol=%s' if symbol is not None else ''
    params = (market, symbol) if symbol is not None else (market,)
    rows = query(f'''SELECT a.id AS asset_id,a.market,a.symbol,a.name FROM qd_market_assets a
        WHERE a.market=%s {symbol_filter} AND a.is_active=1 AND EXISTS (
            SELECT 1 FROM qd_market_symbols s WHERE s.asset_id=a.id AND s.is_active=1
              AND (s.asset_class IN ('stock','equity') OR (%s AND s.asset_class='etf'))
              AND (a.market <> 'USStock' OR (s.market=a.market AND s.market_type='spot'
                   AND UPPER(TRIM(s.exchange))=ANY(%s))))
        ORDER BY a.symbol,a.id''', (*params, include_funds, list(US_LISTING_VENUES)), True)
    if market == 'USStock':
        rows = [row for row in rows if us_listing_symbol(row['symbol'])]
    return list({(r['market'], r['symbol']): r for r in rows}.values())


def eligible_sync_item(market, symbol, scope_market):
    if market != 'USStock':
        return True
    if not us_listing_symbol(symbol):
        return False
    # A single-letter suffix can be a share class or a foreign venue. Older
    # market-wide queues predate the exchange check. Private pools have their own scope.
    if scope_market == 'USStock' and '.' in symbol:
        return bool(market_members(market, symbol=symbol))
    return True


def scope_members(user_id, universe_id=None, market=None):
    if market is not None:
        if universe_id is not None:
            raise ValueError('fundamentalSync.unsupportedUniverse')
        return market_members(market)
    from app.services.fundamental_sync import members_for
    return members_for(user_id, universe_id)


def canonical_equity_symbol(market, symbol):
    value = str(symbol or '').strip().upper()
    if market == 'HKStock':
        match = re.fullmatch(r'(?:HK\.?)?([0-9]{1,5})(?:\.HK)?', value)
        if match:
            return match[1].zfill(5)
    if (market == 'USStock' and len(value) >= 3 and value[-2] in '-.'
            and 'A' <= value[-1] <= 'Z' and value[:-2].isascii() and value[:-2].isalnum()):
        return value.replace('-', '.')
    return value
