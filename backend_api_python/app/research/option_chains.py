"""Public option snapshots for research. No order, account, or broker API dependencies."""

import json
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from statistics import median
from threading import Lock
from time import monotonic
from zoneinfo import ZoneInfo

import requests

from .equity_context import canonical
from .fundamentals import finite_number

_DERIBIT = "https://www.deribit.com/api/v2/public/"
_MARKETDATA = "https://api.marketdata.app/v1/options/chain/"
_MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
_YAHOO_LOCK = Lock()


def _measurements(raw, *, inverse=False):
    if inverse:
        fields = {"bid": raw.get("bid_price"), "ask": raw.get("ask_price"), "volume": raw.get("volume"),
                  "open_interest": raw.get("open_interest")}
        iv = finite_number(raw.get("mark_iv"))
    else:
        fields = {"bid": raw.get("bid"), "ask": raw.get("ask"), "volume": raw.get("volume"),
                  "open_interest": raw.get("openInterest")}
        iv = finite_number(raw.get("impliedVolatility", raw.get("iv")))
        if iv:
            iv *= 100
    values = {k: n for k, value in fields.items() if (n := finite_number(value)) is not None and n >= 0}
    if iv and 0.1 <= iv <= 600:
        values["iv_pct"] = iv
    return values


def _snapshot(session, url, params, deadline, headers=None):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Option request budget exhausted")
    with session.get(url, params=params, headers=headers, timeout=remaining, stream=True,
                     allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code not in (200, 203):
            return {}
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > 3_000_000 or monotonic() > deadline:
                return {}
    payload = json.loads(data)
    return payload if isinstance(payload, dict) and not payload.get("error") and not payload.get("testnet") else {}


def fetch_crypto_options(symbol, *, timeout=5):
    """Use only inverse BTC/ETH options. The option forward is not a spot quote."""
    match = re.fullmatch(r"(BTC|ETH)(?:/?USD[TC]?)?", str(symbol).strip().upper())
    if not match:
        return {}
    coin = match[1]
    deadline = monotonic() + timeout
    with requests.Session() as session:
        index = _snapshot(session, _DERIBIT + "get_index_price", {"index_name": coin.lower() + "_usd"}, deadline)
        prices = index.get("result")
        spot = finite_number(prices.get("index_price")) if isinstance(prices, dict) else None
        index_time = finite_number(index.get("usOut"))
        if not spot or spot < 0 or not index_time or not 0 < index_time <= 4_102_444_800_000_000:
            return {}
        books = _snapshot(session, _DERIBIT + "get_book_summary_by_currency",
                          {"currency": coin, "kind": "option"}, deadline)
    rows = []
    stamps = []
    for raw in books.get("result") or []:
        if not isinstance(raw, dict) or raw.get("base_currency") != coin or raw.get("quote_currency") != coin:
            continue
        parts = re.fullmatch(r"(BTC|ETH)-(\d{1,2})([A-Z]{3})(\d{2})-(\d{1,9})-([CP])",
                             str(raw.get("instrument_name")))
        stamp = finite_number(raw.get("creation_timestamp"))
        if not parts or parts[1] != coin or not stamp or abs(index_time / 1000 - stamp) > 120_000:
            continue
        try:
            expiry = date(2000 + int(parts[4]), _MONTHS.index(parts[3]) + 1, int(parts[2]))
        except ValueError:
            continue
        rows.append({"expiry": expiry.isoformat(), "strike": int(parts[5]),
                     "side": "call" if parts[6] == "C" else "put",
                     **_measurements(raw, inverse=True)})
        stamps.append(stamp)
    if not rows:
        return {}
    return {
        "source": "deribit", "source_url": _DERIBIT + "get_book_summary_by_currency?currency=" + coin + "&kind=option",
        "as_of": datetime.fromtimestamp(min(stamps) / 1000, timezone.utc).isoformat(),
        "as_of_basis": "book_summary_time", "spot": spot, "spot_basis": "index_price",
        "price_basis": "mark_iv", "open_interest_unit": coin, "open_interest_delay_hours": 8,
        "volume_window_hours": 24, "premium_currency": coin, "rows": rows,
    }


def _expiries(dates, observed):
    selected = {}
    for expiry in dates:
        try:
            gap = (date.fromisoformat(expiry) - observed).days
        except (TypeError, ValueError):
            continue
        if 3 <= gap <= 93:
            selected[gap] = expiry
    left = max((d for d in selected if d <= 30), default=None)
    right = min((d for d in selected if d >= 30), default=None)
    return [selected[d] for d in sorted({left, right} - {None}, key=lambda d: (abs(d - 30), d))]


def _us_contract(raw, root, side, expiry):
    strike = finite_number(raw.get("strike"))
    if not strike or not 0 < strike < 100000 or side not in ("call", "put"):
        return None
    expected = f"{root}{side[0].upper()}{round(strike * 1000):08d}"
    if raw.get("contractSymbol", raw.get("optionSymbol")) != expected:
        return None
    return {"side": side, "expiry": expiry, "strike": strike, **_measurements(raw)}


def _marketdata_chain(code, payload):
    if payload.get("s") != "ok":
        return {}
    columns = {key: val for key, val in payload.items() if isinstance(val, list)}
    size = len(columns.get("optionSymbol", []))
    if not size or size > 10000 or any(len(col) != size for col in columns.values()):
        return {}
    rows, spots, timestamps = [], [], []
    for i in range(size):
        raw = {key: col[i] for key, col in columns.items()}
        if raw.get("underlying") != code:
            continue
        spot = finite_number(raw.get("underlyingPrice"))
        ts = finite_number(raw.get("updated"))
        expiration = finite_number(raw.get("expiration"))
        if not spot or spot < 0 or not ts or not expiration or not 0 < ts < expiration <= 4_102_444_800:
            continue
        end = datetime.fromtimestamp(expiration, timezone.utc).date()
        root = code.replace("-", "") + end.strftime("%y%m%d")
        row = _us_contract(raw, root, raw.get("side"), end.isoformat())
        if row:
            rows.append(row)
            spots.append(spot)
            timestamps.append(ts)
    if not rows or max(timestamps) != min(timestamps) or max(spots) > min(spots) * 1.001:
        return {}
    return {
        "source": "marketdata", "source_url": _MARKETDATA + code + "/?mode=historical&dte=20,30,40",
        "as_of": datetime.fromtimestamp(timestamps[0], timezone.utc).isoformat(),
        "as_of_basis": "historical_close", "spot": median(spots), "spot_basis": "underlying_price",
        "price_basis": "provider_iv", "premium_currency": "USD", "open_interest_unit": "contracts", "rows": rows,
    }


def fetch_marketdata_options(symbol, *, timeout=5):
    """Opt-in only. One historical request, never a per-contract live request."""
    token = os.getenv("MARKETDATA_API_TOKEN", "").strip()
    if not token:
        return {}
    try:
        code = canonical("USStock", symbol)
    except ValueError:
        return {}
    try:
        with requests.Session() as session:
            payload = _snapshot(session, _MARKETDATA + code + "/", {"mode": "historical", "dte": "20,30,40"},
                                monotonic() + timeout, headers={"Authorization": "Bearer " + token})
    except requests.RequestException as exc:
        # Never propagate a PreparedRequest with authorization headers into diagnostics.
        status = getattr(exc.response, "status_code", None)
        if status:
            raise _status_error(status) from None
        raise requests.RequestException("Historical options unavailable") from None
    return _marketdata_chain(code, payload)


def _status_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(f"Option source returned HTTP {status}", response=response)


def _yahoo_rows(chain, code, expiry):
    # Validate the OCC root, date, side and strike. Exclude adjusted contracts and minis.
    root = code.replace("-", "") + date.fromisoformat(expiry).strftime("%y%m%d")
    for side, frame in (("call", chain.calls), ("put", chain.puts)):
        if frame is None:
            continue
        for raw in frame.to_dict(orient="records"):
            if raw.get("contractSize") != "REGULAR" or raw.get("currency") != "USD":
                continue
            if row := _us_contract(raw, root, side, expiry):
                yield row


def _yahoo(code, deadline):
    import yfinance
    from yfinance.exceptions import YFRateLimitError

    from app.data_providers.us_research import _configure_yfinance_cache

    _configure_yfinance_cache(yfinance)
    ticker = yfinance.Ticker(code)
    try:
        nearest = ticker.option_chain()
        quote = nearest.underlying or {}
        spot = finite_number(quote.get("regularMarketPrice"))
        stamp = finite_number(quote.get("regularMarketTime"))
        if (not spot or spot < 0 or not stamp or not 0 < stamp <= 4_102_444_800
                or quote.get("symbol") != code or quote.get("currency") != "USD"):
            return {}
        observed = datetime.fromtimestamp(stamp, timezone.utc)
        dates = ticker.options
        rows = []
        for expiry in _expiries(dates, observed.astimezone(ZoneInfo("America/New_York")).date()):
            if monotonic() > deadline:
                break
            chain = nearest if expiry == dates[0] else ticker.option_chain(expiry)
            update = chain.underlying or {}
            observed_at = finite_number(update.get("regularMarketTime"))
            if (update.get("symbol") == code and update.get("currency") == "USD"
                    and observed_at and abs(stamp - observed_at) < 120):
                rows.extend(_yahoo_rows(chain, code, expiry))
    except YFRateLimitError as error:
        # The shared collector uses the HTTP status to cool down the provider.
        raise _status_error(429) from error
    if not rows:
        return {}
    return {
        "source": "yahoo", "source_url": f"https://finance.yahoo.com/quote/{code}/options/",
        "as_of": observed.isoformat(), "as_of_basis": "underlying_quote_time",
        "spot": spot, "spot_basis": "regular_market_price", "price_basis": "provider_iv",
        "premium_currency": "USD", "open_interest_unit": "contracts", "rows": rows,
    }


def fetch_us_options(symbol, *, timeout=5):
    """Bound yfinance's blocking option_chain call without altering its global session."""
    try:
        code = canonical("USStock", symbol)
    except ValueError:
        return {}

    def run(deadline):
        if not _YAHOO_LOCK.acquire(blocking=False):
            return {}
        try:
            return _yahoo(code, deadline)
        finally:
            _YAHOO_LOCK.release()

    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="option-chain")
    try:
        job = pool.submit(run, monotonic() + timeout)
        return job.result(timeout=timeout)
    finally:
        pool.shutdown(wait=False)
