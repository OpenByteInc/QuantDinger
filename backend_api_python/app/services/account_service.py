"""Account reads, change notifications and priority for durable fill projection."""

import hashlib
import json
import uuid

from app.utils.cache import CacheManager
from app.utils.request_guard import guarded_cached
from app.utils.request_priority import Priority, request_priority


class AccountService:
    _policies = {"balance": (8, 4), "position": (2, 6)}

    @staticmethod
    def _revision(user_id, credential_id, resource):
        return f"account:v2:{int(user_id)}:{int(credential_id)}:{resource}"

    def invalidate(self, user_id, credential_id):
        if not user_id or not credential_id:
            return
        from app.services.account_changes import AccountChangeStore

        cache = CacheManager()
        if not cache.is_redis:
            cache.set(self._revision(user_id, credential_id, "event"), uuid.uuid4().hex, 120)
        AccountChangeStore().publish(user_id, credential_id)

    def _event_version(self, user_id, credential_id, cache):
        if not cache.is_redis:
            return cache.get(self._revision(user_id, credential_id, "event")) or ""
        from app.services.account_changes import AccountChangeStore
        try:
            return AccountChangeStore().revision(user_id, credential_id)
        except Exception:
            # Unknown event state must never make an older snapshot visible again.
            return uuid.uuid4().hex

    def snapshot(self, resource, loader, *, user_id, credential_id, venue, product, identity, refresh):
        ttl, concurrency = self._policies[resource]
        revision = self._revision(user_id, credential_id, resource)
        cache = CacheManager()
        event = self._event_version(user_id, credential_id, cache)
        if refresh:
            version = uuid.uuid4().hex
            cache.set(revision, version, 120)
        else:
            version = cache.get(revision) or "initial"
        dimensions = json.dumps([venue, product, identity], sort_keys=True, separators=(",", ":"))
        key = f"{revision}:{event}:{version}:" + hashlib.sha256(dimensions.encode()).hexdigest()
        with request_priority(Priority.CRITICAL if refresh else Priority.LIVE_DATA):
            return guarded_cached(
                key, loader, ttl_sec=ttl, timeout_sec=10, namespace=f"quick_trade_{resource}",
                allow_stale=False, max_concurrent=concurrency,
                cache_if=lambda value: not isinstance(value, dict) or not value.get("error"),
            )

    @staticmethod
    def live_positions(loader, client, config, *, symbol, market_type):
        with request_priority():
            return loader(client, config, symbol=symbol, market_type=market_type)

    @staticmethod
    def read():
        return request_priority(Priority.LIVE_DATA)

    @staticmethod
    def projection():
        return request_priority()


account_service = AccountService()
