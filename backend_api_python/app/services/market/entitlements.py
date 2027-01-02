"""Request/job-scoped market data, optionally pinned to one execution account."""
import hashlib
import json
import logging
import os
import secrets
import time
import threading
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache, wraps

from flask import after_this_request, g, has_request_context, request

from app.utils.db import get_db_connection

_MARKETS = {"USStock", "CNStock", "HKStock", "Futures"}
_scope = ContextVar("market_owner", default=None)


@dataclass(frozen=True)
class Binding:
    prefix: str
    endpoint: tuple
    encrypted: str = field(repr=False)
    uid: int = 0
    credential_id: int = 0
    version: str = field(default="", repr=False)
    provider: str = "forthright"


@lru_cache(maxsize=1)
def _versions():
    import redis
    from app.config.redis_urls import cache_redis_url
    return redis.Redis.from_url(cache_redis_url(), socket_timeout=0.3, socket_connect_timeout=0.3)


def version_key(uid):
    from app.config.redis_urls import cache_key
    return cache_key(f"market:access:v1:{int(uid)}")


def invalidate_bindings(uid):
    """Called after credential commit. An evicted version can never be reused."""
    try:
        _versions().delete(version_key(uid))
    except Exception as exc:
        logging.getLogger(__name__).warning("Permission cache unavailable (%s)", type(exc).__name__)
        _cached_bindings.cache_clear()
    owner = _owner()
    if owner and owner.get("uid") == uid:
        owner.pop("bindings", None)


def _bindings(uid):
    from app.utils.trading_venue_visibility import is_trading_venue_enabled
    if not (is_trading_venue_enabled("forthright") or is_trading_venue_enabled("tiger")):
        return {}
    key = version_key(uid)
    try:
        client = _versions()
        version = client.getex(key, ex=180)
        if not version:
            client.set(key, secrets.token_hex(16), nx=True, ex=180)
            version = client.get(key)
    except Exception:
        version = None
    if not version:
        return _read_bindings(uid)
    return _cached_bindings(int(uid), version.decode(), int(time.monotonic() // 30)).copy()


@lru_cache(maxsize=4096)
def _cached_bindings(uid, version, window):
    return _read_bindings(uid, version)


def _credential_rows(uid, exchange_id):
    with get_db_connection() as db:
        cursor = db.cursor()
        try:
            cursor.execute("""SELECT id, encrypted_config FROM qd_exchange_credentials
                              WHERE user_id = %s AND exchange_id = %s
                              ORDER BY updated_at DESC NULLS LAST, id DESC""", (uid, exchange_id))
            return cursor.fetchall()
        finally:
            cursor.close()


def _read_forthright_bindings(uid, version=""):
    from app.utils.credential_crypto import decrypt_credential_blob
    from app.services.openapi_brokers.forthright import GATEWAYS, gateway_url
    from app.utils.trading_venue_visibility import is_trading_venue_enabled

    if not is_trading_venue_enabled("forthright"):
        return {}
    found = {}
    for row in _credential_rows(uid, "forthright"):
        try:
            encrypted = row["encrypted_config"]
            cfg = json.loads(decrypt_credential_blob(encrypted))
            gateway = gateway_url(cfg).rstrip("/")
            if gateway == GATEWAYS["sandbox"]:
                host = os.getenv("FORTHRIGHT_SANDBOX_QUOTE_HOST", "test-hqsys-tcp-fd2b.9fh5.com")
                port = os.getenv("FORTHRIGHT_SANDBOX_QUOTE_PORT", "30966")
            elif gateway == GATEWAYS["live"]:
                host = os.getenv("FORTHRIGHT_QUOTE_HOST", "")
                port = os.getenv("FORTHRIGHT_QUOTE_PORT", "")
                if host.lower().rstrip(".") == "test-hqsys-tcp-fd2b.9fh5.com":
                    continue
            else:
                continue
            kind = cfg.get("account_type", "securities")
            if not (host and port and cfg.get("account_id") and cfg.get("app_id")
                    and kind in {"securities", "futures"} and 0 < int(port) < 65536):
                continue
            digest = hashlib.sha256(f"{uid}:{row['id']}:{encrypted}:{gateway}:{host}:{port}".encode()).hexdigest()
            entry = Binding(f"fd:{digest[:32]}:", (host, int(port)), encrypted, uid, int(row["id"]), version)
            found.setdefault(kind, entry)
            found[kind, int(row["id"])] = entry
        except (ValueError, TypeError, KeyError):
            continue
    return found


def _read_tiger_bindings(uid, version=""):
    from app.utils.credential_crypto import decrypt_credential_blob
    from app.utils.trading_venue_visibility import is_trading_venue_enabled

    if not is_trading_venue_enabled("tiger"):
        return {}
    found = {}
    for row in _credential_rows(uid, "tiger"):
        try:
            encrypted = row["encrypted_config"]
            cfg = json.loads(decrypt_credential_blob(encrypted))
            tiger_id = str(cfg.get("tiger_id") or "").strip()
            account_id = str(cfg.get("account_id") or "").strip()
            private_key = str(cfg.get("private_key") or "").strip()
            environment = str(cfg.get("environment") or "live").strip().lower()
            if not (tiger_id and account_id and private_key and environment in {"live", "paper"}):
                continue
            digest = hashlib.sha256(
                f"{uid}:{row['id']}:{encrypted}:tiger:{tiger_id}:{account_id}:{environment}".encode()
            ).hexdigest()
            entry = Binding(
                f"tg:{digest[:32]}:", (), encrypted, uid, int(row["id"]), version, "tiger",
            )
            found.setdefault("tiger", entry)
            found["tiger", int(row["id"])] = entry
        except (ValueError, TypeError, KeyError):
            continue
    return found


def _read_bindings(uid, version=""):
    found = _read_forthright_bindings(uid, version)
    tiger = _read_tiger_bindings(uid, version)
    if "tiger" in tiger:
        found.setdefault("securities", tiger["tiger"])
    for key, entry in tiger.items():
        if isinstance(key, tuple) and key[0] == "tiger":
            found["securities", key[1]] = entry
    for key, entry in tiger.items():
        found.setdefault(key, entry)
    return found


def _vary_market_response(response):
    response.vary.add("Authorization")
    if request.headers.get("Authorization") or getattr(g, "user_id", None) or getattr(g, "agent_user_id", None):
        response.cache_control.private = True
        response.cache_control.no_store = True
    return response


def _owner():
    if _scope.get() is not None:
        return _scope.get()
    if not has_request_context():
        return None
    if not hasattr(g, "_market_scope"):
        after_this_request(_vary_market_response)
        uid = getattr(g, "user_id", None) or getattr(g, "agent_user_id", None)
        if not uid:
            # Public chart endpoints also accept anonymous requests.
            from app.utils.auth import verify_token
            scheme, _, token = request.headers.get("Authorization", "").partition(" ")
            if scheme.lower() == "bearer" and token:
                payload = verify_token(token)
                if payload and payload.get("_verified_user_role") in ("admin", "user", "viewer"):
                    uid = payload.get("user_id")
        g._market_scope = {"uid": uid, "lock": threading.Lock()}
    return g._market_scope


def owner_id():
    return (_owner() or {}).get("uid")


def binding(market, *, credential_id=None):
    if market not in _MARKETS:
        return None
    context = _owner()
    if not context or not context["uid"]:
        return None
    if "account" in context:
        broker, selected = context["account"]
        if broker not in {"forthright", "tiger"} or not selected:
            return None
        if credential_id is not None and credential_id != selected:
            return None
        credential_id = selected
    if "bindings" not in context:
        with context["lock"]:
            if "bindings" not in context:
                try:
                    context["bindings"] = _bindings(int(context["uid"]))
                except Exception:
                    context["bindings"] = {}
    available = context["bindings"]
    kind = "futures" if market == "Futures" else "securities"
    linked = available.get((kind, credential_id) if credential_id is not None else kind)
    if linked and "account" in context and linked.provider != broker:
        return None
    if linked and getattr(linked, "provider", "forthright") == "tiger" and market not in {"USStock", "HKStock"}:
        return None
    return linked


@contextmanager
def market_owner(uid, *, account=None):
    context = {"uid": uid, "lock": threading.Lock()}
    if account is not None:
        broker = str(account.get("exchange_id") or account.get("exchangeId") or "").strip().lower()
        selected = account.get("credential_id") or account.get("credentials_id")
        context["account"] = (broker, int(selected or 0))
    token = _scope.set(context)
    try:
        yield
    finally:
        _scope.reset(token)


def owned_reads(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with market_owner(kwargs["user_id"] if "user_id" in kwargs else kwargs.get("uid", args[0] if args else None)):
            return fn(*args, **kwargs)
    return wrapped


def submit_market(pool, fn, *args, **kwargs):
    """Propagate only market scope, never the Flask request or its DB handles."""
    owner = _owner()
    if owner is None:
        return pool.submit(fn, *args, **kwargs)

    def run(*values, **params):
        token = _scope.set(owner)
        try:
            return fn(*values, **params)
        finally:
            _scope.reset(token)

    return pool.submit(run, *args, **kwargs)
