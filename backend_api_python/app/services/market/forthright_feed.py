"""Bound-account market data. No account, crypto, order or option calls on this path."""
import json
import logging
import re
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo

from .forthright_wire import QuoteError, QuoteWire, pb
from .forthright_stream import read as shared_quotes
from app.utils.request_priority import reading_positions

logger = logging.getLogger(__name__)

_US = (106, 107, 108)
_ASIA = ZoneInfo("Asia/Shanghai")
_NY = ZoneInfo("America/New_York")
_PERIOD = {"1m": 0, "5m": 1, "15m": 2, "30m": 3, "1h": 4, "2h": 5, "1d": 6,
           "1w": 7, "1M": 8, "3h": 11, "4h": 12, "3m": 14}
_MINUTES = {0: 1, 1: 5, 2: 15, 3: 30, 4: 60, 5: 120, 11: 180, 12: 240, 14: 3}
FUTURE_MARKETS = {103, 105, 110, 111, 112, 113, 114, 115, 116, 120, 124, 125, 127, 128, 129, 130}
_SECURITIES = {0, 1, 2, 3, 5, 7, 8, 9, 12, 14, 102, 104, 106, 107, 108, 117, 118, 121, 150}


def _token(binding):
    from app.services.openapi_brokers.forthright import ForthrightClient, ForthrightConfig
    from app.utils.credential_crypto import decrypt_credential_blob

    cfg = json.loads(decrypt_credential_blob(binding.encrypted))
    args = {k: cfg[k] for k in ForthrightConfig.__dataclass_fields__ if k in cfg}
    args["timeout"] = 4
    client = ForthrightClient(ForthrightConfig(**args))
    try:
        data = client._post("/quote/token", {})
        if not data or data.get("app_id") != client.config.app_id or not data.get("quote_token"):
            raise QuoteError()
        return client.config.app_id, data["quote_token"], time.monotonic() + min(3550, int(data["expires_in"]) - 10)
    finally:
        client.session.close()


class Session:
    """One entitlement with separate position and bulk reads. Never cache sockets across forks."""
    def __init__(self):
        self.lock = threading.Lock()
        self.position_lock = threading.Lock()
        self.token_lock = threading.Lock()
        self.refresh_lock = threading.Lock()
        self.stale_pushes = {}
        self.until = self.retry = self.next_history = 0
        self.codes = {}
        self.token = self.app = None

    def refresh_due(self, market, symbol, stamp):
        with self.refresh_lock:
            previous, until = self.stale_pushes.get((market, symbol), (None, 0))
            return previous != stamp or time.monotonic() >= until

    def defer_refresh(self, market, symbol, stamp):
        with self.refresh_lock:
            if len(self.stale_pushes) >= 2048:
                self.stale_pushes.pop(next(iter(self.stale_pushes)))
            self.stale_pushes[market, symbol] = stamp, time.monotonic() + 5

    @contextmanager
    def connect(self, binding, history=False):
        # Separate the two bounded pipelines, preserving one entitlement, token
        # and provider cooldown. Never queue a stop behind a universe download.
        lock = self.position_lock if reading_positions() and not history else self.lock
        if not lock.acquire(timeout=3):
            raise TimeoutError()
        try:
            now = time.monotonic()
            if now < self.retry:
                raise QuoteError(1001)
            if history and now < self.next_history:
                time.sleep(self.next_history - now)
            try:
                with self.token_lock:
                    if time.monotonic() < self.retry:
                        raise QuoteError(1001)
                    if time.monotonic() >= self.until:
                        self.app, self.token, self.until = _token(binding)
                        self.codes.clear()
                    app, token = self.app, self.token
                with socket.create_connection(binding.endpoint, timeout=3) as sock:
                    wire = QuoteWire(sock, time.monotonic() + 5)
                    wire.authenticate(app, token)
                    if history:
                        self.next_history = time.monotonic() + 1.1
                    yield wire
            except Exception as exc:
                with self.token_lock:
                    throttled = isinstance(exc, QuoteError) and exc.code == 1001
                    self.retry = max(self.retry, time.monotonic() + (12 if throttled else 5))
                    if not throttled:
                        self.until = 0
                raise
        finally:
            lock.release()

    def listings(self, wire, markets):
        missing = {m: (100, pb("Markets", data=[pb("Market", id=m)]))
                   for m in markets if m not in self.codes}
        for market, result in wire.batch(missing).items():
            self.codes[market] = {row.code for group in result.data if group.id == market
                                  for row in group.datas.data}
        return {code: m for m in reversed(markets) for code in self.codes.get(m, ())}


@lru_cache(maxsize=128)
def session(prefix):
    return Session()


def _future_markets(code):
    match = re.fullmatch(r"([A-Z0-9]+)[FGHJKMNQUVXZ]\d{1,2}", code)
    if not match:
        return ()
    root = match[1]
    if root in {"CUS", "MCS"}:
        return (124,)
    if root in {"MCA"}:
        return (125,)
    if root in {"HHI", "HSI", "HTI", "MCH", "MHI"}:
        return (120,)
    if root in {"ES", "MES", "NQ", "MNQ", "M2K", "MBT", "MYM", "YM", "RTY"}:
        return (105,)
    if root in {"CL", "HO", "MCL", "NG", "QG", "QM", "RB"}:
        return (111,)
    if root in {"GC", "HG", "MGC", "QC", "SI", "SIL"}:
        return (103,)
    if root in {"ZC", "ZL", "ZM", "ZS", "ZW"}:
        return (129,)
    if root in {"6A", "6B", "6C", "6E", "6J", "6N", "6S"}:
        return (128,)
    return (127,) if root in {"GF", "HE", "LE"} else ()


def _keys(market, symbols, connection, wire):
    result = {}
    listings = connection.listings(wire, _US) if market == "USStock" else {}
    for symbol in symbols:
        code = symbol.strip().upper()
        if market == "HKStock" and re.fullmatch(r"\d{1,5}(\.HK)?", code):
            code, mid = code.split(".")[0].zfill(5), 102
        elif market == "CNStock" and re.fullmatch(r"\d{6}(\.(SS|SH|SZ|BJ))?", code):
            code, _, suffix = code.partition(".")
            mid = {"SS": 1, "SH": 1, "SZ": 0, "BJ": 3}.get(suffix)
            if mid is None:
                mid = 3 if code.startswith(("4", "8", "92")) else int(code.startswith(("5", "6", "9")))
        elif market == "USStock":
            code = code.removesuffix(".US")
            mid = listings.get(code)
        elif market == "Futures":
            choices = _future_markets(code)
            mid = choices[0] if choices else None
        else:
            continue
        if mid is not None:
            result[symbol] = pb("Key", marketid=mid, code=code)
    return result


def _validate(packet, key):
    if (packet.key.marketid != key.marketid or packet.key.code != key.code or packet.key.precise > 10):
        raise QuoteError()
    return 10 ** packet.key.precise


def _ticker(packet, key, symbol, regular=False):
    scale = _validate(packet, key)
    us = key.marketid in _US
    quote = packet.hq.today if us else packet.hq
    field = "newprice"
    if us and not regular:
        if quote.session == 1 and quote.pre:
            field = "pre"
        elif quote.session == 3 and quote.post:
            field = "post"
    if us and field == "newprice" and not quote.newprice and packet.hq.prev:
        quote = packet.hq.prev[0]
    if not getattr(quote, field) or not quote.date:
        return None
    # Gateway epochs encode exchange wall time as Shanghai time, including US sessions.
    stamp = datetime.strptime(f"{quote.date}{quote.time:06}", "%Y%m%d%H%M%S")
    stamp = stamp.replace(tzinfo=_NY if us else _ASIA).timestamp()
    if us and field == "newprice":
        from app.services.market_schedule import _calendar
        calendar = _calendar("USStock")
        if not calendar.is_session(stamp_date := datetime.strptime(str(quote.date), "%Y%m%d")):
            return None
        stamp = min(stamp, calendar.session_close(stamp_date).timestamp())
    if stamp > time.time() + 120:
        return None
    last = getattr(quote, field) / scale
    prev = (quote.newprice if field == "post" else quote.yclose) / scale
    return dict(symbol=symbol, last=last, previousClose=prev, open=quote.open / scale,
                high=quote.high / scale, low=quote.low / scale, volume=quote.volume,
                change=last - prev if prev else None, changePercent=(last / prev - 1) * 100 if prev else None,
                quote_time=stamp, timestamp=stamp, received_at_ms=int(time.time() * 1000),
                source="forthright", quote_source="forthright", session=field)


@lru_cache(maxsize=2048)
def _us_regular_bounds(day):
    from app.services.market_schedule import _calendar

    calendar = _calendar("USStock")
    if not calendar.is_session(day):
        return None
    return int(calendar.session_open(day).timestamp()), int(calendar.session_close(day).timestamp())


def _bar_time(value, period, us):
    if period not in _MINUTES:
        return int(datetime.strptime(str(value), "%Y%m%d").replace(tzinfo=timezone.utc if us else _ASIA).timestamp())
    end = datetime.strptime(f"{value:010}", "%y%m%d%H%M").replace(tzinfo=_NY if us else _ASIA)
    if us and _MINUTES[period] > 30 and end.minute == 0:
        # The closing bucket can be shorter than its resolution, including on half days.
        bounds = _us_regular_bounds(end.date())
        if bounds and end.timestamp() == bounds[1]:
            start, close = bounds
            seconds = _MINUTES[period] * 60
            return start + (close - start - 1) // seconds * seconds
    return int((end - timedelta(minutes=_MINUTES[period])).timestamp())


def _bars(packet, key, period):
    scale = _validate(packet, key)
    if packet.period != period:
        raise QuoteError()
    bars = {}
    for candle in packet.data:
        stamp = _bar_time(candle.time, period, key.marketid in _US)
        if key.marketid in _US and datetime.fromtimestamp(stamp, _NY if period in _MINUTES else timezone.utc).weekday() > 4:
            continue
        if not 0 < candle.low <= min(candle.open, candle.close) <= max(candle.open, candle.close) <= candle.high:
            continue
        bars[stamp] = dict(time=stamp, open=candle.open / scale, high=candle.high / scale,
                           low=candle.low / scale, close=candle.close / scale, volume=candle.volume,
                           source="forthright")
    return [bars[t] for t in sorted(bars)]


class ForthrightFeed:
    def __init__(self, binding, market, fallback):
        self.binding, self.market, self.fallback = binding, market, fallback
        self.connection = session(binding.prefix)

    def get_tickers(self, symbols, *, regular=False):
        symbols = list(dict.fromkeys(symbols))
        if self.market == "Futures":
            from .dated_futures import expired_contract
            symbols = [s for s in symbols if not expired_contract(s)]
        if not symbols:
            return {}
        result = self.snapshots(symbols, regular=regular)
        missing = [s for s in symbols if s not in result]
        if missing:
            try:
                fallback = self._missing_quotes(missing, regular)
                result.update({k: fallback[k] for k in missing if k in fallback})
            except Exception as exc:
                if not result:
                    raise
                logger.debug("Forthright %s fallback unavailable (%s)", self.market, type(exc).__name__)
        return result

    def snapshots(self, symbols, *, regular=False, refresh_if=None):
        """Read broker packets only. Execution can request a direct refresh of old pushes."""
        result = {}
        shared = shared_quotes(self.binding, self.market, symbols)
        for symbol, (packet, received) in shared.items():
            try:
                tick = _ticker(packet, packet.key, symbol, regular)
                if tick:
                    tick["received_at_ms"] = received
                    result[symbol] = tick
            except (QuoteError, ValueError, OverflowError):
                continue
        refresh = {
            s: tick["quote_time"] for s, tick in result.items()
            if refresh_if and refresh_if(s, tick) and self.connection.refresh_due(self.market, s, tick["quote_time"])
        }
        symbols = [s for s in symbols if s not in result or s in refresh]
        if not symbols:
            return result
        try:
            with self.connection.connect(self.binding) as wire:
                keys = _keys(self.market, symbols, self.connection, wire)
                items = list(keys.items())
                for index in range(0, len(items), 32):
                    requests = {s: (204 if k.marketid in _US else 201, pb("Req", key=k, pushflag=False))
                                for s, k in items[index:index + 32]}
                    for symbol, packet in wire.batch(requests).items():
                        try:
                            tick = _ticker(packet, keys[symbol], symbol, regular)
                        except (QuoteError, ValueError, OverflowError):
                            continue
                        if tick:
                            result[symbol] = tick
        except Exception as exc:
            logger.debug("Forthright %s batch incomplete (%s)", self.market, type(exc).__name__)
        # A fresh push or a new observation bypasses the failed snapshot cooldown.
        for symbol, stamp in refresh.items():
            if refresh_if(symbol, result[symbol]):
                self.connection.defer_refresh(self.market, symbol, stamp)
        return result

    def _missing_quotes(self, missing, regular):
        source = self.fallback()
        method = getattr(source, "get_regular_tickers", None) if regular else None
        method = method or getattr(source, "get_tickers", None)
        if callable(method):
            return method(missing) or {}
        if source and len(missing) == 1:
            return {missing[0]: source.get_ticker(missing[0])}
        return {}

    def get_ticker(self, symbol):
        return self.get_tickers([symbol]).get(symbol) or {}

    def history(self, symbol, timeframe, limit, before_time=None, after_time=None):
        period = _PERIOD.get(timeframe if timeframe == "1M" else timeframe.lower())
        if period is None:
            return []
        with self.connection.connect(self.binding, history=True) as wire:
            key = _keys(self.market, [symbol], self.connection, wire).get(symbol)
            if key is None:
                return []
            zone = (_NY if key.marketid in _US else _ASIA) if period in _MINUTES else (timezone.utc if key.marketid in _US else _ASIA)
            end = datetime.fromtimestamp(before_time or time.time(), zone)
            cutoff = int(end.strftime("%y%m%d%H%M" if period in _MINUTES else "%Y%m%d"))
            query = pb("His", key=key, endtime=cutoff, period=period, num=min(3000, limit + 2))
            rows = _bars(wire.query(703, query), key, period)
            return [r for r in rows if (not before_time or r["time"] < before_time)
                    and (not after_time or r["time"] >= after_time)][-limit:]

    def get_kline(self, symbol, timeframe, limit, before_time=None, after_time=None):
        try:
            rows = self.history(symbol, timeframe, limit, before_time, after_time)
            if rows:
                return rows
        except Exception as exc:
            logger.debug("Forthright %s bars unavailable (%s)", self.market, type(exc).__name__)
        return self.fallback().get_kline(symbol, timeframe, limit, before_time, after_time)

    def get_raw_equity_history(self, symbol, timeframe, start, end):
        """Use unadjusted broker OHLCV only when corporate actions align for the full replay."""
        import pandas as pd
        from app.services.strategy_v2.equity_data import _fetch_raw_frame
        loader = getattr(self.fallback(), "get_raw_equity_history", None)
        reference = (loader(symbol, timeframe, start, end) if callable(loader)
                     else _fetch_raw_frame(self.market, symbol, timeframe, start, end))
        if not 0 < len(reference) <= 2998:
            return reference
        try:
            boundary = int(pd.Timestamp(end).tz_localize("UTC").timestamp()) + 1
            bars = self.history(symbol, timeframe, len(reference), boundary)
            if not bars:
                return reference
            prices = pd.DataFrame(bars)
            prices.index = pd.to_datetime(prices["time"], unit="s", utc=True).dt.tz_localize(None)
            if not prices.index.equals(reference.index):
                return reference
            result = reference.copy()
            for column in ("open", "high", "low", "close", "volume"):
                result[column] = prices[column]
            result.attrs["price_source"] = "forthright"
            return result
        except Exception as exc:
            logger.debug("Forthright %s replay unavailable (%s)", self.market, type(exc).__name__)
            return reference


def _depth_rows(entries, scale, descending):
    levels = {}
    for row in entries:
        if row.price > 0 and row.volume > 0:
            levels[row.price] = row.volume
    return [[p / scale, levels[p]] for p in sorted(levels, reverse=descending)[:5]]


def _book_snapshot(packet, key):
    scale = _validate(packet, key)
    us = key.marketid in _US
    quote = packet.hq.today if us else packet.hq
    segment = {1: "before", 3: "after"}.get(quote.session, "book") if us else "book"
    depth = getattr(quote, segment)
    bids = _depth_rows(depth.buy, scale, True)
    asks = _depth_rows(depth.sell, scale, False)
    stamp = None
    if quote.date:
        wall = datetime.strptime(f"{quote.date}{quote.time:06}", "%Y%m%d%H%M%S")
        stamp = int(wall.replace(tzinfo=_NY if us else _ASIA).timestamp())
    age = time.time() - stamp if stamp else None
    return dict(bids=bids, asks=asks, timestamp=stamp, precision=packet.key.precise,
                stale=age is None or not -10 <= age <= 30, source="forthright")


def order_book(market, symbol, credential_id):
    """Only the selected account's current gateway depth. No public or synthetic levels."""
    from app.services.market.entitlements import binding
    from app.services.market_scheduler import market_scheduler
    from .dated_futures import expired_contract

    if not credential_id or market not in {"USStock", "HKStock", "CNStock", "Futures"}:
        raise ValueError("brokerAccounts.invalidOrder")
    symbol = str(symbol or "").strip().upper().removeprefix(market.upper() + ":")
    if (not re.fullmatch(r"[A-Z0-9.-]{1,24}", symbol)
            or (market == "Futures" and expired_contract(symbol))):
        raise ValueError("brokerAccounts.invalidOrder")
    linked = binding(market, credential_id=credential_id)
    if not linked or getattr(linked, "provider", "forthright") != "forthright":
        raise ValueError("brokerAccounts.forthright.quoteDenied")

    def read():
        cached = shared_quotes(linked, market, [symbol]).get(symbol)
        if cached:
            packet, received = cached
            book = _book_snapshot(packet, packet.key)
            return dict(book, received_at_ms=received, streaming=True)
        connection = session(linked.prefix)
        with connection.connect(linked) as wire:
            key = _keys(market, [symbol], connection, wire).get(symbol)
            if key is None:
                return None
            packet = wire.query(204 if key.marketid in _US else 201,
                                pb("Req", key=key, level=1, pushflag=False))
            return _book_snapshot(packet, key)

    return market_scheduler.read(market, "depth", (linked.prefix, symbol), read)


def _detail_time(raw, mid):
    if not raw or mid not in _US:
        return raw
    return int(datetime.fromtimestamp(raw, _ASIA).replace(tzinfo=_NY).timestamp())


def market_detail(params):
    """Serve one bounded snapshot, including the first frame of subscription-only feeds."""
    from .entitlements import binding

    mid = int(params.get("market_id", -1))
    code = str(params.get("symbol", "")).strip()
    operation = params.get("kind")
    count = int(params.get("limit", 100))
    segment = int(params.get("session", 0))
    if mid not in FUTURE_MARKETS | _SECURITIES or not 1 <= count <= 1000 or not 0 <= segment <= 4:
        raise ValueError("brokerAccounts.forthright.unsupportedMarket")
    if not re.fullmatch(r"[a-zA-Z0-9_.$-]{1,32}", code):
        raise ValueError("brokerAccounts.invalidOrder")
    if operation in ("index", "sector") and mid in _US:
        raise ValueError("brokerAccounts.forthright.unsupportedMarket")
    if operation not in ("instrument", "snapshot", "index", "sector", "intraday", "latest", "ticks", "tick-page"):
        raise ValueError("brokerAccounts.invalidOrder")
    selected = binding("Futures" if mid in FUTURE_MARKETS else "USStock")
    if selected is None or getattr(selected, "provider", "forthright") != "forthright":
        raise ValueError("brokerAccounts.forthright.quoteDenied")
    key = pb("Key", marketid=mid, code=code)
    with session(selected.prefix).connect(selected) as wire:
        if operation == "instrument":
            packet = wire.query(100, pb("Markets", data=[pb("Market", id=mid, codes=[code])]))
            return [dict(code=row.code, name=row.name, precision=row.precise, expiry=row.expiry)
                    for group in packet.data if group.id == mid for row in group.datas.data if row.code == code]
        if operation in ("snapshot", "index", "sector"):
            kind = {"index": 202, "sector": 203}.get(operation, 204 if mid in _US else 201)
            return _ticker(wire.query(kind, pb("Req", key=key, pushflag=False)), key, code)
        if operation == "latest":
            period = _PERIOD.get(params.get("timeframe", "1d"))
            if period is None:
                raise ValueError("brokerAccounts.invalidOrder")
            packet = wire.query(701, pb("Reg", key=key, period=period, num=count))
            return _bars(packet, key, period)[-count:]
        if operation == "intraday":
            packet = wire.query(509, pb("Intraday", key=key, pantype=segment, timestamp=True))
            scale = _validate(packet, key)
            return [dict(time=_detail_time(p.time, mid), close=p.close / scale, open=p.open / scale,
                         high=p.high / scale, low=p.low / scale, volume=p.volume) for p in packet.data[-count:]]
        if operation == "tick-page":
            direction = int(params.get("direction", 0))
            if direction not in (0, 1):
                raise ValueError("brokerAccounts.invalidOrder")
            packet = wire.query(802, pb("TradePage", key=key, num=count, timestamp=True, pantype=segment,
                                        index=int(params["index"]), flag=direction))
        else:
            packet = wire.query(801, pb("Trades", key=key, num=count, timestamp=True, pantype=segment))
        scale = _validate(packet, key)
        return dict(index=packet.index, trades=[
            dict(time=_detail_time(t.time, mid), price=t.price / scale, volume=t.volume, side=t.side)
            for t in packet.data[-count:]])
