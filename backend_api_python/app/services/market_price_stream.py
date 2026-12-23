"""Reconnectable public market-price stream with bounded REST fallback.

The stream deliberately carries prices only. Private authenticated execution
streams remain responsible for orders and fills, keeping market data failure
independent from account event processing.
"""

from __future__ import annotations

import gzip
import json
import math
import ssl
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, Mapping

from app.services.live_trading.base import _get_requests_verify
from app.utils.logger import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class PriceFeedSnapshot:
    prices: Dict[str, float]
    source: str
    age_ms: int
    connected: bool
    observed_at: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class RestPrices:
    prices: dict[str, float]
    observed_at: float


def _normalized_symbol(value: object) -> str:
    return "".join(char for char in str(value or "").upper() if char.isalnum())


def _json_payload(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, bytes):
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, Mapping):
        return dict(raw)
    try:
        value = json.loads(str(raw or "{}"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


class PublicMarketPriceFeed:
    """Small per-runtime public ticker client for supported crypto venues."""

    SUPPORTED_EXCHANGES = {"binance", "okx", "bybit", "bitget", "gate", "htx"}
    _binance_swap_stream = "markPrice@1s"

    def __init__(
        self,
        *,
        exchange_id: str,
        market_type: str,
        instruments: Iterable[Mapping[str, Any]],
        rest_fallback: Callable[[], Dict[str, float]],
    ) -> None:
        self.exchange_id = str(exchange_id or "").strip().lower()
        self.market_type = str(market_type or "spot").strip().lower()
        self.instruments = [dict(item) for item in instruments]
        self.rest_fallback = rest_fallback
        self._keys = frozenset(str(item.get("key") or "") for item in self.instruments)
        self._aliases: Dict[str, str] = {}
        for item in self.instruments:
            key = str(item.get("key") or "")
            symbol = str(item.get("symbol") or "")
            instrument_id = str(item.get("instrument_id") or "")
            base = symbol.replace("/", "-").upper()
            aliases = {
                _normalized_symbol(symbol),
                _normalized_symbol(base),
                _normalized_symbol(base + ("-SWAP" if self.market_type != "spot" else "")),
                _normalized_symbol(instrument_id),
            }
            for alias in aliases:
                if alias:
                    self._aliases[alias] = key
        self._prices: Dict[str, tuple[float, float]] = {}
        self._event_ms: dict[str, int] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._ws: Any = None
        self._connected = False
        self._subscribed = False
        self._opened_at = 0.0
        self._ping_sent_at = 0.0

    @property
    def supported(self) -> bool:
        has_special_api = any(
            str(item.get("api_family") or self.market_type).strip().lower()
            not in {"spot", "swap"}
            for item in self.instruments
        )
        return self.exchange_id in self.SUPPORTED_EXCHANGES and bool(self.instruments) and not has_special_api

    def start(self) -> None:
        if not self.supported or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name=f"MarketPrice-{self.exchange_id}-{id(self)}",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=max(0.0, float(timeout or 0.0)))
        self._connected = False

    def _current_prices(self, clock, max_age, keys):
        with self._lock:
            return {
                key: pair for key in keys
                if (pair := self._prices.get(key)) is not None and clock - pair[1] <= max_age
            }

    def snapshot(
        self,
        *,
        max_age_seconds: float = 10.0,
        rest_fallback: Callable[[], Dict[str, float] | RestPrices] | None = None,
        requested_keys: frozenset[str] | None = None,
        extra_streams: tuple[tuple[PublicMarketPriceFeed, frozenset[str]], ...] = (),
    ) -> PriceFeedSnapshot:
        max_age = max(0.5, float(max_age_seconds or 0.0))
        primary = requested_keys if requested_keys is not None else self._keys
        keys = primary.union(*(subset for _, subset in extra_streams)) if extra_streams else primary

        def current_stream(clock):
            prices = self._current_prices(clock, max_age, primary)
            for feed, subset in extra_streams:
                prices.update(feed._current_prices(clock, max_age, subset))
            return prices

        now = time.monotonic()
        current = current_stream(now)
        missing = keys.difference(current)
        fallback: Dict[str, float] = {}
        fetched_at = now
        if missing:
            try:
                loaded = (rest_fallback or self.rest_fallback)()
                if isinstance(loaded, RestPrices):
                    fetched_at, loaded = loaded.observed_at, loaded.prices
                for key in missing:
                    try:
                        price = float((loaded or {}).get(key) or 0)
                    except (ValueError, TypeError, OverflowError):
                        continue
                    if price > 0 and math.isfinite(price):
                        fallback[key] = price
            except Exception as exc:
                logger.debug("Market price REST fallback failed exchange=%s: %s", self.exchange_id, exc)
            # New ticks may have arrived while REST was in flight.
            now = time.monotonic()
            current = current_stream(now)
            if now - fetched_at > max_age:
                fallback.clear()
            for key in current:
                fallback.pop(key, None)

        observed_at = dict.fromkeys(fallback, fetched_at)
        observed_at.update({key: pair[1] for key, pair in current.items()})
        stream_prices = {key: pair[0] for key, pair in current.items()}
        prices = {**fallback, **stream_prices}
        if stream_prices and fallback:
            source = "public_websocket+rest_fallback"
        elif stream_prices:
            source = "public_websocket"
        elif fallback:
            source = "rest_fallback"
        else:
            source = "unavailable"
        return PriceFeedSnapshot(
            prices=prices,
            source=source,
            age_ms=int(max((now - ts for ts in observed_at.values()), default=0.0) * 1000),
            observed_at=observed_at,
            connected=bool(self._connected) and all(feed._connected for feed, _ in extra_streams),
        )

    def _run(self) -> None:
        try:
            import websocket
        except ImportError:
            return
        backoff = 1.0
        while not self._stop.is_set():
            connection_stop = threading.Event()
            heartbeat_thread = None
            try:
                def on_open(ws):
                    nonlocal heartbeat_thread
                    self._connected = False
                    self._subscribed = False
                    self._opened_at = time.monotonic()
                    self._ping_sent_at = 0.0
                    for message in self._subscribe_messages():
                        ws.send(json.dumps(message, separators=(",", ":")))
                    heartbeat_thread = threading.Thread(
                        target=self._heartbeat_loop, args=(ws, connection_stop), daemon=True,
                    )
                    heartbeat_thread.start()

                def on_message(ws, raw):
                    self._handle_message(ws, raw)

                def on_error(_ws, error):
                    self._connected = False
                    logger.debug("Public market stream error exchange=%s: %s", self.exchange_id, error)

                def on_close(_ws, _code, _reason):
                    self._connected = False

                self._ws = websocket.WebSocketApp(
                    self._url(),
                    on_open=on_open,
                    on_message=on_message,
                    on_error=on_error,
                    on_close=on_close,
                )
                sslopt: Dict[str, Any] = {}
                verify = _get_requests_verify()
                if verify is False:
                    sslopt = {"cert_reqs": ssl.CERT_NONE, "check_hostname": False}
                elif isinstance(verify, str):
                    sslopt = {"ca_certs": verify}
                self._ws.run_forever(
                    ping_interval=20,
                    ping_timeout=10,
                    sslopt=sslopt,
                    skip_utf8_validation=True,
                )
            except Exception as exc:
                self._connected = False
                logger.debug("Public market stream reconnect exchange=%s: %s", self.exchange_id, exc)
            finally:
                connection_stop.set()
                if heartbeat_thread:
                    heartbeat_thread.join(timeout=1.0)
                if self._connected:
                    backoff = 1.0
                self._connected = False
            if self._stop.wait(backoff):
                break
            backoff = min(30.0, backoff * 2.0)

    def _heartbeat_payload(self) -> Any:
        if self.exchange_id in {"okx", "bitget"}:
            return "ping"
        if self.exchange_id == "bybit":
            return {"op": "ping"}
        return None

    def _heartbeat_loop(self, ws: Any, connection_stop: threading.Event) -> None:
        last_ping = self._opened_at
        while not connection_stop.wait(1.0) and not self._stop.is_set():
            now = time.monotonic()
            if (not self._subscribed and now - self._opened_at > 30) or (
                self._ping_sent_at and now - self._ping_sent_at > 30
            ):
                self._connected = False
                logger.warning("Public market stream acknowledgement timeout exchange=%s", self.exchange_id)
                ws.close()
                return
            heartbeat = self._heartbeat_payload()
            if heartbeat is not None and not self._ping_sent_at and now - last_ping >= 20:
                self._ping_sent_at = now
                last_ping = now
                try:
                    ws.send(heartbeat if isinstance(heartbeat, str) else json.dumps(heartbeat))
                except Exception:
                    ws.close()
                    return

    def _handle_message(self, ws: Any, raw: Any) -> None:
        if raw in ("pong", b"pong"):
            self._ping_sent_at = 0.0
            return
        payload = _json_payload(raw)
        if not payload:
            return
        if payload.get("op") == "pong" or payload.get("ret_msg") == "pong":
            self._ping_sent_at = 0.0
            return
        if payload.get("ping") is not None:
            ws.send(json.dumps({"pong": payload["ping"]}))
            return
        if payload.get("op") == "ping":
            ws.send(json.dumps({"op": "pong", "ts": payload.get("ts")}))
            return
        failed = (
            payload.get("event") == "error" or payload.get("status") == "error"
            or bool(payload.get("error")) or payload.get("success") is False
            or str(payload.get("code") or "0") != "0"
        )
        if failed:
            self._connected = False
            logger.warning("Public market subscription rejected exchange=%s code=%s", self.exchange_id,
                           payload.get("code") or payload.get("err-code") or "subscription_error")
            ws.close()
            return
        if payload.get("event") == "subscribe" or payload.get("op") == "subscribe" or payload.get("subbed"):
            self._subscribed = True
            return
        for message, stamp in self._timestamped_messages(payload):
            try:
                for symbol, price in self._parse(message):
                    self._update(symbol, price, stamp)
            except (TypeError, ValueError, OverflowError):
                logger.debug("Invalid public price payload exchange=%s", self.exchange_id)

    def _timestamped_messages(self, payload):
        if self.exchange_id == "binance":
            row = payload.get("data")
            yield payload, (row if isinstance(row, dict) else payload).get("E")
        elif self.exchange_id == "gate":
            yield payload, payload.get("time_ms", payload.get("time"))
        elif self.exchange_id == "htx":
            tick = payload.get("tick")
            yield payload, payload.get("ts", tick.get("ts") if isinstance(tick, dict) else None)
        else:
            data = payload.get("data")
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        yield {**payload, "data": [item]}, item.get("ts", payload.get("ts"))
            else:
                yield payload, payload.get("ts")

    def _symbols(self) -> list[str]:
        return [
            str(item.get("instrument_id") or item.get("symbol") or "")
            for item in self.instruments
        ]

    def _url(self) -> str:
        swap = self.market_type != "spot"
        if self.exchange_id == "binance":
            streams = "/".join(
                f"{_normalized_symbol(symbol).lower()}@{self._binance_swap_stream if swap else 'ticker'}"
                for symbol in self._symbols()
            )
            host = "wss://fstream.binance.com/market" if swap else "wss://stream.binance.com:9443"
            return f"{host}/stream?streams={streams}"
        if self.exchange_id == "okx":
            return "wss://ws.okx.com/ws/v5/public"
        if self.exchange_id == "bybit":
            return f"wss://stream.bybit.com/v5/public/{'linear' if swap else 'spot'}"
        if self.exchange_id == "bitget":
            return "wss://ws.bitget.com/v3/ws/public"
        if self.exchange_id == "gate":
            return "wss://fx-ws.gateio.ws/v4/ws/usdt" if swap else "wss://api.gateio.ws/ws/v4/"
        return "wss://api.hbdm.com/linear-swap-ws" if swap else "wss://api.huobi.pro/ws"

    def _subscribe_messages(self) -> list[Dict[str, Any]]:
        swap = self.market_type != "spot"
        if self.exchange_id == "okx":
            return [{"op": "subscribe", "args": [
                {
                    "channel": "tickers",
                    "instId": (
                        symbol.replace("/", "-").upper()
                        if symbol.upper().endswith("-SWAP") or not swap
                        else symbol.replace("/", "-").upper() + "-SWAP"
                    ),
                }
                for symbol in self._symbols()
            ]}]
        if self.exchange_id == "bybit":
            return [{"op": "subscribe", "args": [f"tickers.{_normalized_symbol(symbol)}" for symbol in self._symbols()]}]
        if self.exchange_id == "bitget":
            return [{"op": "subscribe", "args": [
                {
                    "instType": "usdt-futures" if swap else "spot",
                    "topic": "ticker",
                    "symbol": _normalized_symbol(symbol),
                }
                for symbol in self._symbols()
            ]}]
        if self.exchange_id == "gate":
            channel = "futures.tickers" if swap else "spot.tickers"
            return [{"time": int(time.time()), "channel": channel, "event": "subscribe", "payload": [
                symbol.replace("/", "_").upper() for symbol in self._symbols()
            ]}]
        if self.exchange_id == "htx":
            return [
                {"sub": f"market.{self._htx_symbol(symbol)}.detail", "id": str(index + 1)}
                for index, symbol in enumerate(self._symbols())
            ]
        return []

    def _htx_symbol(self, symbol: str) -> str:
        compact = _normalized_symbol(symbol)
        if self.market_type == "spot":
            return compact.lower()
        if compact.endswith("USDT"):
            return compact[:-4] + "-USDT"
        return symbol.replace("/", "-").upper()

    def _parse(self, payload: Dict[str, Any]) -> list[tuple[str, float]]:
        if self.exchange_id == "binance":
            data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            price = (
                (data.get("c") or data.get("p"))
                if self.market_type == "spot"
                else (data.get("p") or data.get("c"))
            )
            return [(str(data.get("s") or ""), float(price or 0.0))]
        if self.exchange_id == "okx":
            return [
                (str(item.get("instId") or ""), float(
                    (
                        (item.get("last") or item.get("markPx"))
                        if self.market_type == "spot"
                        else (item.get("markPx") or item.get("last"))
                    ) or 0.0
                ))
                for item in payload.get("data") or [] if isinstance(item, dict)
            ]
        if self.exchange_id == "bybit":
            data = payload.get("data") or {}
            rows = data if isinstance(data, list) else [data]
            return [
                (str(item.get("symbol") or ""), float(
                    (
                        (item.get("lastPrice") or item.get("markPrice"))
                        if self.market_type == "spot"
                        else (item.get("markPrice") or item.get("lastPrice"))
                    ) or 0.0
                ))
                for item in rows if isinstance(item, dict)
            ]
        if self.exchange_id == "bitget":
            return [
                (str(item.get("symbol") or ""), float(
                    (
                        (item.get("lastPr") or item.get("lastPrice") or item.get("markPrice"))
                        if self.market_type == "spot"
                        else (item.get("markPrice") or item.get("lastPr") or item.get("lastPrice"))
                    ) or 0.0
                ))
                for item in payload.get("data") or [] if isinstance(item, dict)
            ]
        if self.exchange_id == "gate":
            result = payload.get("result") or []
            rows = result if isinstance(result, list) else [result]
            return [
                (str(item.get("contract") or item.get("currency_pair") or ""), float(
                    (
                        (item.get("last") or item.get("mark_price"))
                        if self.market_type == "spot"
                        else (item.get("mark_price") or item.get("last"))
                    ) or 0.0
                ))
                for item in rows if isinstance(item, dict)
            ]
        tick = payload.get("tick") or {}
        channel = str(payload.get("ch") or "")
        symbol = channel.split(".")[1] if channel.count(".") >= 2 else ""
        return [(symbol, float(tick.get("close") or tick.get("price") or 0.0))] if isinstance(tick, dict) else []

    def _update(self, symbol: str, price: float, event_time=None) -> None:
        try:
            value = float(price or 0.0)
        except Exception:
            return
        key = self._aliases.get(_normalized_symbol(symbol))
        if not key or not math.isfinite(value) or value <= 0:
            return
        received = time.monotonic()
        event_ms = 0
        if event_time is not None:
            try:
                stamp = float(event_time)
                event_ms = int(stamp * 1000 if stamp < 1e11 else stamp)
            except (TypeError, ValueError, OverflowError):
                return
            lag = time.time() - event_ms / 1000
            if event_ms <= 0 or lag < -1.0:
                return
            received -= max(0.0, lag)
        with self._lock:
            previous = self._event_ms.get(key)
            if previous is not None and event_ms < previous:
                return
            if event_ms:
                self._event_ms[key] = event_ms
            self._prices[key] = (value, received)
        self._subscribed = True
        self._connected = True


class SignalTickerFeed(PublicMarketPriceFeed):
    """Match the last-trade semantics of signal REST tickers, including swaps."""

    SUPPORTED_EXCHANGES = {"binance", "okx"}
    _binance_swap_stream = "ticker"

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self._wire_symbols = frozenset(self._symbols())

    def _parse(self, payload):
        if self.exchange_id == "binance":
            row = payload.get("data", payload)
            if (isinstance(row, dict) and row.get("s") in self._wire_symbols
                    and row.get("E") and row.get("st", 1) in (1, "1")):
                return [(str(row.get("s") or ""), float(row.get("c") or 0))]
        if self.exchange_id == "okx":
            return [
                (str(row.get("instId") or ""), float(row.get("last") or 0))
                for row in payload.get("data") or [] if isinstance(row, dict) and row.get("ts")
                and row.get("instId") in self._wire_symbols
            ]
        return []
