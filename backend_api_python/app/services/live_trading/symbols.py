"""
Symbol normalization helpers.

Input symbols may come from UI or strategy configuration in canonical shape:
- "SOL/USDT:USDT"
- "SOL/USDT"

We convert them into exchange-specific identifiers.
"""

from __future__ import annotations

from typing import Tuple


def ticker_for_symbol(data, native: str, field: str = "symbol") -> dict:
    """Select a filtered ticker, including single-row endpoints without an echoed symbol."""
    rows = data if isinstance(data, list) else [data]
    for row in rows:
        if not isinstance(row, dict):
            continue
        identity = str(row.get(field) or "").strip()
        if (identity and identity.upper() == native.upper()) or (not identity and len(rows) == 1):
            return row
    return {}


def _split_base_quote(symbol: str) -> Tuple[str, str]:
    """Split a delimited pair or recognize a common quote suffix in a compact pair.

    Both BTC/USDT:USDT and BTCUSDT resolve to BTC and USDT. Return an
    empty quote when the symbol has no delimiter or recognized suffix.
    """
    s = (symbol or "").strip()
    if ":" in s:
        s = s.split(":", 1)[0]
    if "/" not in s:
        s_upper = s.upper()
        common_quotes = ['USDT', 'USD', 'BTC', 'ETH', 'BUSD', 'USDC', 'BNB']
        for quote in common_quotes:
            if s_upper.endswith(quote) and len(s_upper) > len(quote):
                base = s_upper[:-len(quote)]
                if base:
                    return base, quote
        return s_upper, ""
    base, quote = s.split("/", 1)
    return base.strip().upper(), quote.strip().upper()


def to_binance_futures_symbol(symbol: str) -> str:
    base, quote = _split_base_quote(symbol)
    if not quote:
        return (symbol or "").replace("/", "").replace(":", "").upper()
    return f"{base}{quote}"


def to_okx_swap_inst_id(symbol: str) -> str:
    base, quote = _split_base_quote(symbol)
    if not base or not quote:
        return symbol
    # OKX perpetual swap instrument id: BASE-QUOTE-SWAP
    return f"{base}-{quote}-SWAP"


def to_okx_spot_inst_id(symbol: str) -> str:
    base, quote = _split_base_quote(symbol)
    if not base or not quote:
        return symbol
    return f"{base}-{quote}"


def to_bitget_um_symbol(symbol: str) -> str:
    base, quote = _split_base_quote(symbol)
    if not quote:
        return (symbol or "").replace("/", "").replace(":", "").upper()
    return f"{base}{quote}"


def to_bybit_symbol(symbol: str) -> str:
    """
    Bybit symbol format (v5): typically concatenated, e.g. BTCUSDT.
    """
    return to_binance_futures_symbol(symbol)


def to_gate_currency_pair(symbol: str) -> str:
    """
    Gate spot/futures currency_pair/contract format: BASE_QUOTE, e.g. BTC_USDT.
    """
    base, quote = _split_base_quote(symbol)
    if not base or not quote:
        return symbol
    return f"{base}_{quote}"


def to_htx_spot_symbol(symbol: str) -> str:
    """
    HTX spot symbol format: lowercase concatenated, e.g. btcusdt.
    """
    base, quote = _split_base_quote(symbol)
    if not base or not quote:
        return str(symbol or "").replace("/", "").replace(":", "").lower()
    return f"{base}{quote}".lower()


def to_htx_contract_code(symbol: str) -> str:
    """
    HTX USDT-margined swap contract code: BASE-QUOTE, e.g. BTC-USDT.
    """
    s = str(symbol or "").strip()
    if not s:
        return s
    if "-" in s and "/" not in s:
        return s.upper()
    base, quote = _split_base_quote(symbol)
    if not base or not quote:
        return s.replace("/", "-").replace(":", "-").upper()
    return f"{base}-{quote}"
