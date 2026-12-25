"""Exchange product checks for manual entries, independent of position management."""

from copy import copy

from app.services.live_trading.factory import exchange_demo_mode_enabled
from app.services.live_trading.symbols import (
    to_binance_futures_symbol, to_gate_currency_pair, to_htx_contract_code,
    to_htx_spot_symbol, to_okx_spot_inst_id, to_okx_swap_inst_id,
)
from app.services.market_data_service import scope_key
from app.services.quick_trade.entry_quotes import read_public
from app.services.quick_trade.errors import parse_trade_error_hint
from app.utils.cache import CacheManager
from app.utils.logger import get_logger

logger = get_logger(__name__)
UNAVAILABLE = "quickTrade.errorHints.symbolUnavailable"
DEMO_UNAVAILABLE = "quickTrade.errorHints.demoSymbolUnavailable"


def _listed(client, venue, symbol, product):
    """Return None for inconclusive metadata. Never infer missing support from a timeout."""
    spot = product == "spot"
    native = to_binance_futures_symbol(symbol)
    if venue == "binance":
        row = client.get_symbol_filters(symbol=symbol).get("_meta", {})
        if row.get("listed") is False:
            return False
        if row.get("symbol") != native:
            return None
        if spot and row.get("isSpotTradingAllowed") is False:
            return False
        state = row.get("status")
    elif venue == "okx":
        native = to_okx_spot_inst_id(symbol) if spot else to_okx_swap_inst_id(symbol)
        row = client.get_instrument(inst_type=product.upper(), inst_id=native)
        if row.get("instId") != native:
            return None
        state = row.get("state")
    elif venue == "bybit":
        row = client.get_instrument_info(category="spot" if spot else "linear", symbol=native)
        if row.get("symbol") != native:
            return None
        state = row.get("status")
    elif venue == "bitget":
        params = {"category": "SPOT" if spot else "USDT-FUTURES", "symbol": native}
        raw = read_public(client, venue, product, "/api/v3/market/instruments", params)
        rows = raw.get("data") or []
        if isinstance(rows, dict):
            rows = [rows]
        row = next((r for r in rows if r.get("symbol") == native), None)
        if not row:
            return None
        state = row.get("symbolStatus") or row.get("status")
    elif venue == "gate":
        native = to_gate_currency_pair(symbol)
        row = client.get_currency_pair(symbol=symbol) if spot else client.get_contract(contract=native)
        if row.get("id" if spot else "name") != native:
            return None
        if not spot and row.get("in_delisting") is True:
            return False
        state = row.get("trade_status" if spot else "status")
    elif venue == "htx":
        if spot:
            row = client.get_spot_symbol_info(symbol=symbol)
            if row.get("symbol") != to_htx_spot_symbol(symbol):
                return None
            state = row.get("state")
        else:
            row = client.get_contract_info(symbol=symbol)
            if row.get("contract_code") != to_htx_contract_code(symbol):
                return None
            status = row.get("contract_status")
            return str(status) == "1" if status is not None else None
    else:
        return None
    state = str(state or "").lower()
    if state in {"trading", "live", "online", "normal", "tradable", "buyable"}:
        return True
    if state in {
        "break", "halt", "halted", "suspend", "suspended", "offline", "delisted", "pre_trading",
        "prelisting", "preopen", "pre_open", "closed", "settling", "settled", "delivering",
        "delivery", "expired", "untradable", "sellable", "maintain", "restrictedapi", "limit_open",
    }:
        return False
    return None


def entry_hint(client, config, symbol, product, *, cached_only=False):
    """A short-lived, environment-specific advisory. Only definite exclusions block entry."""
    venue = str(config.get("exchange_id") or "").strip().lower()
    if not symbol or config.get("api_family") in {"stock", "reality"}:
        return ""
    demo = exchange_demo_mode_enabled(config)
    key = "quick-trade-product:" + scope_key(
        venue, type(client).__name__, str(getattr(client, "base_url", "")), demo, product, symbol,
        config.get("instrument_id"), config.get("api_family"),
    )
    cache = CacheManager()
    listed = cache.get(key)
    if listed is None and not cached_only:
        try:
            # Avoid a background lookup racing with an order on the same mutable client.
            probe = copy(client)
            probe.timeout_sec = 2
            listed = _listed(probe, venue, symbol, product)
        except Exception as exc:
            if parse_trade_error_hint(str(exc)) != UNAVAILABLE:
                logger.debug("Entry metadata unavailable for %s %s: %s", venue, symbol, type(exc).__name__)
                return ""
            listed = False
        if listed is not None:
            cache.set(key, listed, ttl=30)
    return (DEMO_UNAVAILABLE if demo else UNAVAILABLE) if listed is False else ""
