"""Local catalog labels for strategy read models; never change trading identities."""

import re

from flask import request

from app.services.market.names import _converter
from app.utils.db import get_db_connection
from app.utils.language import detect_request_language
from app.utils.logger import get_logger


logger = get_logger(__name__)
EQUITY_MARKETS = {"hkstock": "HKStock", "usstock": "USStock", "cnstock": "CNStock"}


def enrich_broker_position_names(rows, broker):
    """Resolve account labels from instrument metadata, without changing broker records."""
    labels = []
    for row in rows:
        market = str(row.get("market") or "").lower()
        symbol = row.get("symbol")
        if broker == "alpaca":
            market = "usstock" if str(row.get("asset_class") or "").lower() == "us_equity" else ""
        elif broker == "ibkr":
            currency = str(row.get("currency") or "").upper()
            market = {"HKD": "hkstock", "USD": "usstock"}.get(currency, "") if row.get("secType") == "STK" else ""
            symbol = row.get("ib_symbol") or symbol
        elif broker == "tiger":
            # The Tiger positions adapter requests SecurityType.STK exclusively.
            market = {"hk": "hkstock", "us": "usstock"}.get(market, market)
            if not market:
                market = {"HKD": "hkstock", "USD": "usstock"}.get(str(row.get("currency") or "").upper(), "")
        elif broker == "webull":
            product = str(row.get("instrument_type") or row.get("asset_class") or "").lower()
            market = "usstock" if product in {"equity", "stock", "us_equity", "etf"} else ""
        elif broker == "futu":
            market = str(row.get("market") or row.get("market_category") or "").lower()
            market = {
                "hk": "hkstock",
                "us": "usstock",
                "hkstock": "hkstock",
                "usstock": "usstock",
            }.get(market, market)
            if not market:
                market = {"HKD": "hkstock", "USD": "usstock"}.get(str(row.get("currency") or "").upper(), "")
        elif broker != "forthright":
            market = ""
        labels.append({"symbol": symbol, "market": market} if market in EQUITY_MARKETS else {})
    enrich_record_names(labels, {})
    return [{**row, **({"symbol_name": label["symbol_name"]} if label.get("symbol_name") else {})}
            for row, label in zip(rows, labels)]


def enrich_backtest_names(result):
    """Attach display metadata at read time, without modifying saved backtest evidence."""
    if not isinstance(result, dict):
        return result
    symbols = set()
    for key in ("closedTrades", "trades", "executions", "rawTrades", "orderLedger", "protectionEvents"):
        for row in result.get(key) or []:
            if isinstance(row, dict) and row.get("symbol"):
                symbols.add(str(row["symbol"]))
    for row in (result.get("attribution") or {}).get("symbols") or []:
        if row.get("symbol"):
            symbols.add(str(row["symbol"]))
    for snapshot in result.get("holdingSnapshots") or []:
        symbols.update((snapshot.get("positions") or {}).keys())
    symbols.update((result.get("reviewCandles") or {}).keys())
    normalized = {symbol: re.sub(r"::(?:long|short)$", "", symbol, flags=re.IGNORECASE) for symbol in symbols}
    rows = [{"symbol": symbol} for symbol in sorted(set(normalized.values()))]
    enrich_record_names(rows, {})
    names = {row["symbol"]: row["symbol_name"] for row in rows if row.get("symbol_name")}
    names.update({symbol: names[key] for symbol, key in normalized.items() if key in names})
    return {**result, "symbolNames": names}


def _identity(row, strategy):
    if str(row.get("type") or "").lower() == "bad_debt":
        return None
    symbol = str(row.get("symbol") or "").strip().upper()
    config = strategy.get("trading_config") or {}
    config = config if isinstance(config, dict) else {}
    market = str(row.get("market") or row.get("market_category") or "").lower()
    if not market:
        market = str(row.get("market_type") or "").lower()
        if market in {"", "spot", "stock"}:
            market = str(strategy.get("market_category") or config.get("market_category")
                         or strategy.get("market") or config.get("market") or "").lower()
    if ":" in symbol:
        prefix, symbol = symbol.split(":", 1)
        market = prefix.lower()
    if market == "astock":
        market = "cnstock"
    if market and market not in EQUITY_MARKETS:
        return None
    if not market and re.fullmatch(r"\d{1,5}\.HK", symbol):
        market = "hkstock"
    if market == "hkstock":
        match = re.fullmatch(r"(?:HK\.?)?(\d{1,5})(?:\.HK)?", symbol)
        return ("HKStock", match[1].zfill(5)) if match else None
    if market == "cnstock" and re.fullmatch(r"[0-9]{6}", symbol):
        return "CNStock", symbol
    if market == "usstock" and re.fullmatch(r"[A-Z][A-Z0-9.-]{0,19}", symbol):
        return "USStock", symbol
    return None


def enrich_record_names(rows, strategy):
    """Add optional localized symbol_name, including grouped fill children, in batches."""
    records = []
    for row in rows:
        records.append(row)
        records.extend(row.get("children") or [])
    keyed = [(row, _identity(row, strategy)) for row in records]
    keys = sorted({key for _, key in keyed if key})
    if not keys:
        return rows
    try:
        language = detect_request_language(request)
        catalog = {}
        with get_db_connection() as db:
            cur = db.cursor()
            try:
                for market in EQUITY_MARKETS.values():
                    symbols = [symbol for m, symbol in keys if m == market]
                    for offset in range(0, len(symbols), 200):
                        batch = symbols[offset:offset + 200]
                        placeholders = ','.join('?' for _ in batch)
                        cur.execute(
                            f"""SELECT symbol, name, name_zh, name_en FROM qd_market_assets
                                WHERE market = ? AND symbol IN ({placeholders})
                                ORDER BY is_active DESC, id DESC""", [market, *batch])
                        for entry in cur.fetchall():
                            preferred = entry.get("name_zh") if language.startswith("zh") else entry.get("name_en")
                            name = str(preferred or entry.get("name") or "").strip()
                            if language.startswith("zh"):
                                name = _converter('s2t' if language == 'zh-TW' else 't2s').convert(name)
                            if name and name.upper() != str(entry["symbol"]).upper():
                                catalog.setdefault((market, entry["symbol"]), name)
            finally:
                cur.close()
        for row, key in keyed:
            if key in catalog:
                row["symbol_name"] = catalog[key]
    except Exception:
        logger.warning("Optional strategy instrument names unavailable", exc_info=True)
    return rows
