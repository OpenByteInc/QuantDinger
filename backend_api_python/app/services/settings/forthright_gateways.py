"""Administrator-owned Forthright endpoints shared by HTTP and worker processes."""

import ipaddress
import os
import re
import socket
import threading
from collections import ChainMap
from dataclasses import dataclass
from functools import lru_cache

from . import env_file

GATEWAYS = {
    "sandbox": "https://test-openapi-gw.techfx88.com",
    "live": "https://openapi-gw.forthright-sec.com.hk",
}
SANDBOX_QUOTE = ("test-hqsys-tcp-fd2b.9fh5.com", 30966)
LIVE_API = "FORTHRIGHT_LIVE_GATEWAY_URL"
LIVE_QUOTE = "FORTHRIGHT_QUOTE_ADDRESS"
TEST_API = "FORTHRIGHT_SANDBOX_GATEWAY_URL"
TEST_QUOTE = "FORTHRIGHT_SANDBOX_QUOTE_ADDRESS"
KEYS = (LIVE_API, LIVE_QUOTE, TEST_API, TEST_QUOTE)
_ERROR = "brokerAccounts.forthright.gatewayRequired"


def _legacy_quote(env, sandbox):
    prefix = "FORTHRIGHT_SANDBOX_QUOTE_" if sandbox else "FORTHRIGHT_QUOTE_"
    host, port = SANDBOX_QUOTE if sandbox else ("", "")
    host = str(env.get(prefix + "HOST", host)).strip()
    port = str(env.get(prefix + "PORT", port)).strip()
    if not sandbox and host.lower().rstrip(".") == SANDBOX_QUOTE[0]:
        return None
    return (host, int(port)) if host and len(port) <= 5 and port.isdecimal() and 0 < int(port) < 65536 else None


def placeholders(env):
    def address(sandbox):
        endpoint = _legacy_quote(env, sandbox)
        return f"{endpoint[0]}:{endpoint[1]}" if endpoint else ""

    return {LIVE_API: GATEWAYS["live"], TEST_API: GATEWAYS["sandbox"],
            LIVE_QUOTE: address(False), TEST_QUOTE: address(True)}


def _parse(value, trade):
    pattern = r"https://([a-z0-9.-]+)(?::([0-9]{1,5}))?/?" if trade else r"([a-z0-9.-]+):([0-9]{1,5})"
    match = re.fullmatch(pattern, value, re.IGNORECASE | re.ASCII)
    if not match:
        raise ValueError(_ERROR)
    host, port = match[1].lower().rstrip("."), int(match[2] or 443)
    if not 0 < port < 65536 or len(host) > 253:
        raise ValueError(_ERROR)
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        labels = host.split(".")
        if (len(labels) < 2 or not labels[-1].isalpha() or labels[-1] in {"localhost", "local", "internal"}
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels)):
            raise ValueError(_ERROR) from None
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError(_ERROR)
    return host, port


def _api_url(host, port):
    return f"https://{host}" + (f":{port}" if port != 443 else "")


def validate_updates(env, updates):
    """Validate the combined edit before writing any settings or making broker calls."""
    for key in set(KEYS).intersection(updates):
        value = updates[key].strip()
        updates[key] = ""
        if not value:
            continue
        trade = key in (LIVE_API, TEST_API)
        host, port = _parse(value, trade)
        updates[key] = _api_url(host, port) if trade else f"{host}:{port}"
        if updates[key] != env.get(key):
            addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            if not addresses or any(not ipaddress.ip_address(row[4][0]).is_global for row in addresses):
                raise ValueError(_ERROR)
    _configured(ChainMap(updates, env), strict=True)
    for key, other in ((LIVE_API, TEST_API), (TEST_API, LIVE_API),
                       (LIVE_QUOTE, TEST_QUOTE), (TEST_QUOTE, LIVE_QUOTE)):
        if updates.get(key) and updates[key] == env.get(other):
            raise ValueError(_ERROR)


@dataclass(frozen=True)
class Gateway:
    environment: str
    url: str
    quote: tuple | None


@dataclass(frozen=True)
class Gateways:
    live: Gateway
    sandbox: Gateway
    legacy: Gateway

    def for_account(self, config):
        selection = config.get("gateway_environment")
        if selection is None:
            route = self.legacy
        elif selection in ("live", "sandbox"):
            route = self.live if selection == "live" else self.sandbox
        else:
            raise ValueError("brokerAccounts.forthright.invalidEnvironment")
        if not route.url:
            raise ValueError(_ERROR)
        return route


def _configured(env, strict=False):
    return _routes(env.get(LIVE_API) or GATEWAYS["live"], env.get(TEST_API) or GATEWAYS["sandbox"],
                   env.get(LIVE_QUOTE) or _legacy_quote(env, False),
                   env.get(TEST_QUOTE) or _legacy_quote(env, True),
                   env.get("FORTHRIGHT_GATEWAY_URL", "").strip().rstrip("/"), strict)


def _feed(value):
    if not isinstance(value, str):
        return value
    try:
        return _parse(value, False)
    except ValueError:
        # A malformed feed in a hand-edited file must not break trade reconciliation.
        return None


def _trade(value, forbidden):
    try:
        url = _api_url(*_parse(value, True))
    except ValueError:
        return ""
    return "" if url == forbidden else url


@lru_cache(maxsize=8)
def _routes(live, sandbox, live_quote, sandbox_quote, legacy, strict):
    live = _trade(live, GATEWAYS["sandbox"])
    sandbox = _trade(sandbox, GATEWAYS["live"])
    if live == sandbox:
        live = sandbox = ""
    if strict and not (live and sandbox):
        raise ValueError(_ERROR)
    live_feed, test_feed = _feed(live_quote), _feed(sandbox_quote)
    if live_feed and (live_feed[0] == SANDBOX_QUOTE[0] or live_feed == test_feed):
        if strict:
            raise ValueError(_ERROR)
        if live_feed == test_feed:
            test_feed = None
        live_feed = None
    production = Gateway("live", live, live_feed)
    test = Gateway("sandbox", sandbox, test_feed)
    # A pre-selector account never opts into live just because its label says live.
    if not legacy or legacy in {GATEWAYS["sandbox"], sandbox}:
        old = test
    elif legacy in {GATEWAYS["live"], live}:
        old = production
    else:
        old = Gateway("sandbox", legacy, None)
    return Gateways(production, test, old)


_lock = threading.Lock()
_revision = None
_overrides = {}


def _file_revision(path):
    stat = os.stat(path)
    return path, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size


def current():
    """Read the shared mount on revision changes, including explicit resets to empty."""
    global _revision, _overrides
    path = env_file.ENV_FILE_PATH
    with _lock:
        previous = _overrides if _revision and _revision[0] == path else {}
        try:
            revision = _file_revision(path)
            if revision != _revision:
                values = env_file.read_env_file(path)
                # Settings rewrites the mount in place. A reset keeps the key with an empty value.
                if previous.keys() <= values.keys() and _file_revision(path) == revision:
                    _overrides = {k: values[k] for k in KEYS if k in values}
                    _revision = revision
        except OSError:
            return _configured(ChainMap(previous, os.environ))
        return _configured(ChainMap(_overrides if _revision == revision else previous, os.environ))
