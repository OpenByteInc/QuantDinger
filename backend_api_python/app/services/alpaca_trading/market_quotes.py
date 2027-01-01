"""Account-scoped latest stock trades. Do not initialize an order session."""
from __future__ import annotations

import math
import re
import threading
import time
from functools import lru_cache

from app.data_sources.quote_time import quote_timestamp
from app.observability.market import report
from app.utils.market_http import public_get

from .symbols import normalize_symbol

_URL = "https://data.alpaca.markets/v2/stocks/trades/latest"


class _Budget:
    def __init__(self):
        self.lock = threading.Lock()
        self.retry_at = 0.
        self.tokens = 5.
        self.last = time.monotonic()

    def admit(self):
        with self.lock:
            now = time.monotonic()
            self.tokens = min(5., self.tokens + 2 * (now - self.last))
            self.last = now
            if now < self.retry_at or self.tokens < 1:
                return False
            self.tokens -= 1
            return True

    def pause(self, seconds):
        with self.lock:
            self.retry_at = max(self.retry_at, time.monotonic() + seconds)


@lru_cache(maxsize=256)
def _budget(scope):
    return _Budget()


def latest_trades(symbols, api_key, secret, scope):
    names = {}
    for symbol in symbols:
        code = normalize_symbol(symbol.upper().removesuffix(".US"))
        if re.fullmatch(r"[A-Z0-9][A-Z0-9.-]{0,23}", code):
            names.setdefault(code, []).append(symbol)
    budget = _budget(scope)
    codes = list(names)
    result = {}
    for start in range(0, len(codes), 200):
        if not budget.admit():
            report("alpaca", "batch", "cooldown")
            break
        batch = codes[start:start + 200]
        try:
            response = public_get(
                _URL, params={"symbols": ",".join(batch)}, timeout=(2, 3), allow_redirects=False,
                headers={"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": secret},
            )
            if response.status_code != 200:
                status = response.status_code
                denied = status in (401, 403)
                reason = "access_denied" if denied else "rate_limited" if status == 429 else "error"
                report("alpaca", "batch", reason)
                budget.pause(60 if denied or status == 429 else 5)
                break
            trades = response.json()["trades"]
            if not isinstance(trades, dict):
                raise ValueError()
        except Exception:
            budget.pause(5)
            report("alpaca", "batch", "error")
            break
        for code in batch:
            row = trades.get(code)
            if not isinstance(row, dict):
                continue
            price = row.get("p")
            if type(price) not in (int, float) or not 0 < price < math.inf:
                continue
            observed = quote_timestamp(row.get("t"))
            if observed:
                for symbol in names[code]:
                    result[symbol] = dict(symbol=symbol, last=price, quote_time=observed,
                                          quote_source="alpaca", source="alpaca")
    return result
