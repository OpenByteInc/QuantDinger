"""Global trading venue visibility controlled by the Settings UI."""

from __future__ import annotations

import os
import threading
from typing import Mapping, Optional, Set


TRADING_VENUE_IDS = (
    "alpaca",
    "ibkr",
    "futu",
    "tiger",
    "webull",
    "forthright",
    "binance",
    "okx",
    "bybit",
    "bitget",
    "gate",
    "htx",
)

_ALIASES = {
    "interactive_brokers": "ibkr",
    "interactivebrokers": "ibkr",
    "gateio": "gate",
    "gate.io": "gate",
    "huobi": "htx",
}


def normalize_trading_venue_id(value: object) -> str:
    venue = str(value or "").strip().lower().replace("-", "_")
    return _ALIASES.get(venue, venue)


_venue_lock = threading.Lock()
_venue_cache = (None, frozenset())


def _configured_venues():
    from app.services.settings.env_file import ENV_FILE_PATH, read_env_file

    global _venue_cache
    with _venue_lock:
        try:
            stat = os.stat(ENV_FILE_PATH)
            revision = (ENV_FILE_PATH, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
        except OSError:
            _venue_cache = (None, frozenset())
            return enabled_trading_venues(read_env_file())
        if revision != _venue_cache[0]:
            values = read_env_file()
            venues = enabled_trading_venues(values)
            if values:
                _venue_cache = (revision, frozenset(venues))
            return venues
        return set(_venue_cache[1])


def enabled_trading_venues(env: Optional[Mapping[str, str]] = None) -> Set[str]:
    """Return enabled venues, defaulting to all only when the key is absent."""
    if env is None:
        return _configured_venues()

    if "ENABLED_TRADING_VENUES" not in env:
        return set(TRADING_VENUE_IDS)

    raw = str(env.get("ENABLED_TRADING_VENUES") or "")
    return {
        venue
        for venue in (normalize_trading_venue_id(item) for item in raw.split(","))
        if venue in TRADING_VENUE_IDS
    }


def is_trading_venue_enabled(venue_id: object, env: Optional[Mapping[str, str]] = None) -> bool:
    return normalize_trading_venue_id(venue_id) in enabled_trading_venues(env)


def trading_venue_options() -> list[dict[str, str]]:
    return [
        {"value": venue_id, "label": venue_id}
        for venue_id in TRADING_VENUE_IDS
    ]
