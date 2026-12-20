"""Entitlement-scoped quote demand and streaming, owned by the trading-support leader."""
import json
import logging
import re
import secrets
import select
import socket
import threading
import time
import uuid
from functools import lru_cache

from app.config.redis_urls import cache_key, cache_redis_url
from .forthright_wire import QuoteError, QuoteWire, Subscriptions, pb

logger = logging.getLogger(__name__)
_MAX_SYMBOLS = 128
_MAX_CONNECTIONS = 32
_MAX_CHARTS = 24
_IDLE = 60
_ROOT = "forthright:v1:"
_RENEW = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
return redis.call('EXPIRE', KEYS[1], ARGV[2])
"""


@lru_cache(maxsize=1)
def _redis():
    import redis
    return redis.Redis.from_url(cache_redis_url(), socket_timeout=0.4, socket_connect_timeout=0.4,
                                retry_on_timeout=False, decode_responses=False)


def _label(market, symbol):
    code = symbol.strip().upper()
    if market == "HKStock" and re.fullmatch(r"\d{1,5}(\.HK)?", code):
        code = code.split(".")[0].zfill(5)
    elif market == "USStock":
        code = code.removesuffix(".US")
    elif market == "CNStock" and code.endswith(".SS"):
        code = code.removesuffix(".SS") + ".SH"
    return market + "|" + code


def _root(prefix):
    return cache_key(_ROOT + prefix)


def chart_ticket(market, symbol, timeframe):
    """Issue one short-lived capability for this user's specific chart."""
    from .entitlements import binding
    from .forthright_feed import _PERIOD

    period = _PERIOD.get(timeframe if timeframe == "1M" else timeframe.lower())
    if period is None or not re.fullmatch(r"[a-zA-Z0-9.\-]{1,24}", symbol):
        return None
    linked = binding(market)
    if not linked or not linked.uid or not linked.credential_id:
        return None
    label = f"bar|{period}|" + _label(market, symbol)
    root = _root(linked.prefix)
    owner = f"{linked.uid}|{linked.credential_id}|{linked.prefix}"
    ticket = secrets.token_urlsafe(32)
    expiry = time.time() + _IDLE
    pipe = _redis().pipeline(transaction=False)
    pipe.zadd(cache_key(_ROOT + "active"), {owner: expiry})
    pipe.zadd(root + "charts", {label: expiry})
    pipe.zremrangebyrank(root + "charts", 0, -_MAX_CHARTS - 1)
    pipe.expire(root + "charts", _IDLE + 1)
    grant = [root + "live", root + label]
    if linked.version:
        from .entitlements import version_key
        grant.extend([version_key(linked.uid), linked.version])
    pipe.set(cache_key("chart:ticket:" + ticket), json.dumps(grant), ex=15)
    pipe.execute()
    return ticket


def _encode_chart(packet):
    from .forthright_feed import _bars

    try:
        bars = _bars(packet, packet.key, packet.period)
    except (ValueError, OverflowError, QuoteError):
        return None
    if not bars:
        return None
    bar = bars[-1]
    return json.dumps(dict(timestamp=bar["time"] * 1000, precision=packet.key.precise,
                           **{k: bar[k] for k in ("open", "high", "low", "close", "volume")}),
                      separators=(",", ":")).encode()


def read(binding, market, symbols):
    """Announce bounded demand and read only the current connection generation."""
    if not binding.uid or not binding.credential_id or not symbols:
        return {}
    names = {s: _label(market, s) for s in symbols if re.fullmatch(r"[a-zA-Z0-9.\-]{1,24}", s)}
    if not names:
        return {}
    labels = list(dict.fromkeys(names.values()))
    root = _root(binding.prefix)
    try:
        pipe = _redis().pipeline(transaction=False)
        if len(labels) <= _MAX_SYMBOLS:
            expiry = time.time() + _IDLE
            owner = f"{binding.uid}|{binding.credential_id}|{binding.prefix}"
            pipe.zadd(cache_key(_ROOT + "active"), {owner: expiry})
            pipe.zadd(root + "want", dict.fromkeys(labels, expiry))
            pipe.zremrangebyrank(root + "want", 0, -_MAX_SYMBOLS - 1)
            pipe.expire(root + "want", _IDLE + 1)
        pipe.mget([root + "live", *(root + name for name in labels)])
        generation, *rows = pipe.execute()[-1]
        if not generation:
            return {}
        data = {}
        now = int(time.time() * 1000)
        for name, row in zip(labels, rows):
            if not row:
                continue
            token, received, raw = row.split(b"|", 2)
            if token != generation or not -1000 <= now - int(received) < 15000:
                continue
            packet = pb("USnap" if market == "USStock" else "Snap")
            packet.ParseFromString(raw)
            _, code = name.split("|")
            if packet.key.code != (code.split(".")[0] if market == "CNStock" else code) or packet.key.precise > 10:
                continue
            if market == "USStock":
                from .forthright_feed import _US
                if packet.key.marketid not in _US:
                    continue
            else:
                from .forthright_feed import _keys
                key = _keys(market, [code], None, None).get(code)
                if not key or key.marketid != packet.key.marketid:
                    continue
            data[name] = packet, int(received)
        return {s: data[name] for s, name in names.items() if name in data}
    except Exception as exc:
        logger.debug("Forthright shared read unavailable (%s)", type(exc).__name__)
        return {}


class AccountStream(threading.Thread):
    def __init__(self, owner):
        super().__init__(name="ForthrightQuotes", daemon=True)
        uid, cid, prefix = owner.split("|")
        self.uid, self.cid, self.prefix = int(uid), int(cid), prefix
        self.root = _root(prefix)
        self.closed = threading.Event()
        self.client = _redis()
        self.binding = None
        self.check_at = 0

    def _authorized(self):
        from .entitlements import _bindings, version_key
        now = time.monotonic()
        if self.binding and (not self.binding.is_current() or (
                self.binding.version and self.client.get(version_key(self.uid)) != self.binding.version.encode())):
            self.binding = None
            self.check_at = 0
        if now >= self.check_at:
            self.binding = next((b for b in _bindings(self.uid).values()
                                 if b.credential_id == self.cid and b.prefix == self.prefix), None)
            self.check_at = now + 15
        return self.binding

    def _wanted(self):
        now = time.time()
        pipe = self.client.pipeline(transaction=False)
        pipe.zrevrangebyscore(self.root + "want", "+inf", now, start=0, num=_MAX_SYMBOLS)
        pipe.zrevrangebyscore(self.root + "charts", "+inf", now, start=0, num=_MAX_CHARTS)
        return {v.decode() for entries in pipe.execute() for v in entries}

    def run(self):
        from .forthright_feed import _token
        delay = 1
        while not self.closed.is_set():
            start = time.monotonic()
            try:
                if not self._authorized() or not self._wanted():
                    return
                app, token, expiry = _token(self.binding)
                if not self.binding.is_current():
                    return
                with socket.create_connection(self.binding.endpoint, timeout=3) as sock:
                    wire = QuoteWire(sock, time.monotonic() + 5)
                    wire.authenticate(app, token)
                    self._serve(wire, expiry)
                delay = 1
            except Exception as exc:
                if time.monotonic() - start > 30:
                    delay = 1
                if isinstance(exc, QuoteError) and exc.code == 1001:
                    delay = max(delay, 12)
                logger.warning("Forthright stream interrupted (%s), retry in %ds", type(exc).__name__, delay)
                self.closed.wait(delay)
                delay = min(delay * 2, 30)

    def _serve(self, wire, expiry):
        from .forthright_feed import Session
        codes = Session()
        subs = Subscriptions(wire)
        live = self.root + "live"
        token = uuid.uuid4().hex.encode()
        if not self.client.set(live, token, nx=True, ex=6):
            raise QuoteError()
        refresh = 0
        try:
            while not self.closed.is_set() and time.monotonic() < expiry:
                now = time.monotonic()
                if now >= refresh:
                    wanted = self._wanted()
                    if not wanted or not self._authorized():
                        return
                    if not self.client.eval(_RENEW, 1, live, token, 6):
                        return
                    self._update(subs, wanted, codes)
                    refresh = now + 1
                subs.maintain(time.monotonic())
                if select.select([wire.sock], [], [], 0.2)[0]:
                    self._publish(subs, token)
        finally:
            self.client.eval(_RENEW, 1, live, token, 0)

    def _update(self, subs, wanted, codes):
        from .forthright_feed import _keys, _US, session
        subs.cancel(wanted)
        missing = wanted.difference(entry[0] for entry in subs.active.values())
        groups = {}
        for label in missing:
            *chart, market, symbol = label.split("|")
            groups.setdefault(market, {}).setdefault(symbol, []).append((label, int(chart[1]) if chart else None))
        requests = {}
        for market, symbols in groups.items():
            if market == "USStock" and not codes.codes and subs.active:
                # Never consume a subscription frame in the dictionary query loop.
                with session(self.prefix).connect(self.binding) as lookup:
                    codes.listings(lookup, _US)
            keys = _keys(market, list(symbols), codes, subs.wire)
            for symbol, key in keys.items():
                for label, period in symbols[symbol]:
                    if period is None:
                        requests[label] = (204 if key.marketid in _US else 201,
                                           pb("Req", key=key, level=1, pushflag=True))
                    else:
                        requests[label] = (701, pb("Reg", key=key, period=period, num=2))
        entries = list(requests.items())
        for index in range(0, len(entries), 32):
            subs.send(dict(entries[index:index + 32]))

    def _publish(self, subs, token):
        updates = {}
        for _ in range(64):
            item = subs.receive()
            if item:
                name, packet = item
                received = str(int(time.time() * 1000)).encode()
                raw = _encode_chart(packet) if name.startswith("bar|") else packet.SerializeToString()
                if raw:
                    updates[self.root + name] = b"|".join((token, received, raw))
            if not select.select([subs.wire.sock], [], [], 0)[0]:
                break
        if updates:
            pipe = self.client.pipeline(transaction=False)
            for key, value in updates.items():
                pipe.set(key, value, ex=15)
            pipe.execute()


class SubscriptionPool:
    """Only the existing trading-support leader may start account streams."""

    def __init__(self):
        self.streams = {}

    def tick(self):
        key = cache_key(_ROOT + "active")
        now = time.time()
        pipe = _redis().pipeline(transaction=False)
        pipe.zremrangebyscore(key, "-inf", now)
        pipe.zrevrange(key, 0, _MAX_CONNECTIONS * 4 - 1)
        owners = {v.decode() for v in pipe.execute()[-1]}
        for owner, stream in list(self.streams.items()):
            if owner not in owners:
                stream.closed.set()
            if not stream.is_alive():
                self.streams.pop(owner)
        for owner in owners.difference(self.streams):
            if len(self.streams) >= _MAX_CONNECTIONS:
                break
            stream = AccountStream(owner)
            self.streams[owner] = stream
            stream.start()

    def stop(self):
        for stream in self.streams.values():
            stream.closed.set()
        deadline = time.monotonic() + 1
        for stream in self.streams.values():
            stream.join(max(0, deadline - time.monotonic()))
        self.streams.clear()
