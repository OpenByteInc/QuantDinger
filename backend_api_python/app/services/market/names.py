"""Localized catalog names and shared, language-independent search matching."""

from functools import lru_cache
import re

from opencc import OpenCC

from app.services.market.data_scope import US_SEARCH_VENUES
from app.utils.db import get_db_connection
from app.utils.language import detect_request_language


@lru_cache(maxsize=4)
def _converter(config):
    return OpenCC(config)


def keyword_variants(keyword):
    value = str(keyword or '').strip()[:80].upper()
    return list(dict.fromkeys([value, _converter('t2s').convert(value), _converter('s2t').convert(value)]))


def normalize_catalog_keyword(market, keyword):
    value = str(keyword or '').strip()[:80].upper()
    if market == 'HKStock' and not value.isdigit():
        match = re.fullmatch(r'(?:HKSTOCK:)?(?:HK\.?)?([0-9]{1,5})(?:\.HK)?', value)
        if match:
            return match[1].zfill(5)
    return value


def listing_filter(market, symbol_column, exchange_column):
    """Apply the same US listing rules before pagination in both catalogues."""
    if market != 'USStock':
        return '', ()
    venues = tuple(sorted(US_SEARCH_VENUES))
    placeholders = ', '.join('?' for _ in venues)
    clause = f"""AND SUBSTR(TRIM({symbol_column}), 1, 1) NOT BETWEEN '0' AND '9'
        AND ({symbol_column} NOT LIKE ? OR UPPER(TRIM({exchange_column})) IN ({placeholders}))"""
    return clause, ('%.%', *venues)


def search_condition(market, symbol_column, name_columns, keyword):
    """Column expressions are internal constants, never supplied by a client."""
    terms, params, patterns = [], [], []
    for value in keyword_variants(keyword):
        pattern = '%' + value.replace('!', '!!').replace('%', '!%').replace('_', '!_') + '%'
        patterns.append(pattern)
        for column in [symbol_column, *name_columns]:
            terms.append(f"UPPER({column}) LIKE ? ESCAPE '!'")
            params.append(pattern)
    # Resolve matching aliases once per market, even when no symbols match.
    matches = ' OR '.join("UPPER(alias) LIKE ? ESCAPE '!'" for _ in patterns)
    terms.append(f"""UPPER({symbol_column}) IN (
        SELECT UPPER(symbol) FROM qd_market_symbol_aliases
        WHERE market = ? AND is_active = 1 AND ({matches}))""")
    params.extend([market, *patterns])
    return '(' + ' OR '.join(terms) + ')', params


def localize_names(rows, language):
    """Decorate API copies without changing identities or the stored source name."""
    rows = [dict(row) for row in rows]
    asset_ids = sorted({int(row.get('asset_id') or 0) for row in rows} - {0})
    if asset_ids:
        with get_db_connection() as db:
            cur = db.cursor()
            placeholders = ','.join('?' for _ in asset_ids)
            cur.execute(f'SELECT id, name_zh, name_en FROM qd_market_assets WHERE id IN ({placeholders})', asset_ids)
            names = {int(row['id']): row for row in cur.fetchall()}
            cur.close()
        for row in rows:
            entry = names.get(int(row.get('asset_id') or 0), {})
            original = row.get('name') or row.get('symbol') or ''
            chinese = entry.get('name_zh') or ''
            english = entry.get('name_en') or ''
            preferred = chinese if language.startswith('zh') else english
            row['name_original'] = original
            row['name'] = preferred or original
            if language.startswith('zh'):
                row['name'] = _converter('s2t' if language == 'zh-TW' else 't2s').convert(row['name'])
    return rows


def request_localized_names(rows):
    from flask import request
    return localize_names(rows, detect_request_language(request))


def persist_chinese_names(rows):
    """Supplement active HK assets; a name feed never creates a tradable instrument."""
    with get_db_connection() as db:
        cur = db.cursor()
        count = 0
        for row in rows:
            if row.market != 'HKStock' or not re.search(r'[\u3400-\u9fff]', row.name):
                continue
            name = _converter('t2s').convert(row.name)
            cur.execute("""UPDATE qd_market_assets a SET name_zh = ?, updated_at = NOW()
                WHERE a.market = 'HKStock' AND a.symbol = ? AND a.is_active = 1
                  AND EXISTS (SELECT 1 FROM qd_market_symbols s
                              WHERE s.asset_id = a.id AND s.exchange = 'HKEX' AND s.is_active = 1)
                RETURNING a.id,a.symbol""", (name, row.symbol))
            asset = cur.fetchone()
            if not asset:
                continue
            cur.execute("""INSERT INTO qd_asset_name_observations(asset_id,source,name,locale)
                VALUES(?, 'akshare_hk_names', ?, 'zh') ON CONFLICT DO NOTHING""", (asset['id'],name))
            cur.execute("""INSERT INTO qd_market_symbol_aliases (market, symbol, alias, is_active, sort_order)
                VALUES ('HKStock', ?, ?, 1, 50) ON CONFLICT (market, symbol, alias) DO NOTHING""", (row.symbol, name))
            count += 1
        db.commit()
        cur.close()
    return count
