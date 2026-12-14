"""Validate a compiled deployment or backtest against the caller's allowlists."""

from app.utils.agent_auth import instrument_allowed, market_allowed
from ._helpers import error


def manifest_error(metadata: dict):
    for market in metadata.get("markets") or []:
        if not market_allowed(market):
            return error(403, f"Market not allowed: {market}", http=403)

    instruments: list[dict] = list((metadata.get("universe") or {}).get("instruments") or [])
    for subscription in metadata.get("subscriptions") or []:
        instruments.extend(subscription.get("instruments") or [])
    if isinstance(metadata.get("benchmark"), dict):
        instruments.append(metadata["benchmark"])

    seen: set[tuple[str, str]] = set()
    for instrument in instruments:
        market = str(instrument.get("market") or "")
        symbol = str(instrument.get("symbol") or "")
        key = (market, symbol)
        if key in seen:
            continue
        seen.add(key)
        if market and not market_allowed(market):
            return error(403, f"Market not allowed: {market}", http=403)
        if symbol and not instrument_allowed(symbol):
            return error(403, f"Instrument not allowed: {symbol}", http=403)

    universe = metadata.get("universe") or {}
    dynamic_references = [str(universe.get("reference") or "").strip()]
    dynamic_references.extend(
        str(item.get("universeReference") or "").strip()
        for item in metadata.get("subscriptions") or []
    )
    if any(dynamic_references) and not instrument_allowed("*"):
        return error(
            403,
            "Dynamic universes require an unrestricted instrument allowlist",
            http=403,
        )

    return None
