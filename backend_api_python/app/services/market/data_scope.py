"""Equity market scopes backed by the existing logical asset master."""
import re

MARKETS = ('HKStock', 'USStock', 'CNStock')


def market_members(market, *, include_funds=False):
    from app.services.fundamental_sync import query
    if market not in MARKETS:
        raise ValueError('fundamentalSync.unsupportedUniverse')
    rows = query('''SELECT a.id AS asset_id,a.market,a.symbol,a.name FROM qd_market_assets a
        WHERE a.market=%s AND a.is_active=1 AND EXISTS (
            SELECT 1 FROM qd_market_symbols s WHERE s.asset_id=a.id AND s.is_active=1
              AND (s.asset_class IN ('stock','equity') OR (%s AND s.asset_class='etf')))
        ORDER BY a.symbol,a.id''', (market, include_funds), True)
    return list({(r['market'], r['symbol']): r for r in rows}.values())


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
