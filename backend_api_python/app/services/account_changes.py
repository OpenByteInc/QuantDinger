"""Evictable account change hints. Never a source of orders or trading state."""

import json
import hashlib
import threading
import time
import uuid
from functools import lru_cache

from app.config.redis_urls import cache_key, cache_redis_url


@lru_cache(maxsize=1)
def _redis_client():
    import redis
    return redis.Redis.from_url(cache_redis_url(), decode_responses=True,
                                socket_timeout=0.15, socket_connect_timeout=0.15)


class AccountChangeStore:
    def __init__(self, client=None):
        self.client = client if client is not None else _redis_client()
        self.prefix = cache_key("account-changes:v1:")

    def publish(self, user_id, credential_id):
        if int(user_id or 0) > 0 and int(credential_id or 0) > 0:
            self.client.setex(self.prefix + f"revision:{int(user_id)}:{int(credential_id)}",
                              86400, uuid.uuid4().hex)

    def revision(self, user_id, credential_id):
        return self.client.get(self.prefix + f"revision:{int(user_id)}:{int(credential_id)}") or ""

    def touch(self, user_id, credential_id, symbol):
        digest = hashlib.sha256(symbol[:160].encode()).hexdigest()[:16]
        key = f"{int(user_id)}:{int(credential_id)}:{digest}"
        pipe = self.client.pipeline(transaction=False)
        pipe.setex(self.prefix + "demand:" + key, 90, json.dumps({
            "user_id": int(user_id), "credential_id": int(credential_id), "symbol": symbol[:160],
        }))
        pipe.zadd(self.prefix + "active", {key: time.time() + 90})
        pipe.execute()

    def active(self):
        now = time.time()
        self.client.zremrangebyscore(self.prefix + "active", "-inf", now)
        keys = self.client.zrangebyscore(self.prefix + "active", now, "+inf", start=0, num=2000)
        return [json.loads(value) for value in self.client.mget(
            [self.prefix + "demand:" + key for key in keys]) if value] if keys else []


def publish_account_change(user_id, credential_id):
    """Call after durable commit; losing a hint must never fail execution."""
    try:
        from app.services.account_service import account_service
        account_service.invalidate(user_id, credential_id)
    except Exception:
        pass


def publish_order_snapshot_change(previous, status, filled):
    try:
        if previous.get("status") != status or float(previous.get("filled") or 0) != float(filled or 0):
            publish_account_change(previous.get("user_id"), previous.get("credential_id"))
    except Exception:
        pass


def account_events_view():
    from flask import g, jsonify, request
    from app.utils.db import get_db_connection

    credential_id = request.args.get("credential_id", type=int)
    if not credential_id or credential_id <= 0:
        return jsonify(code=0, msg="quickTrade.selectAccount", data=None), 400
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute("SELECT id FROM qd_exchange_credentials WHERE id = %s AND user_id = %s",
                    (credential_id, g.user_id))
        owned = cur.fetchone()
        cur.close()
    if not owned:
        return jsonify(code=0, msg="quickTrade.selectAccount", data=None), 404
    return account_change_response(g.user_id, credential_id, str(request.args.get("symbol") or "")[:160])


def account_change_response(user_id, credential_id, symbol):
    from flask import Response, jsonify
    from app.services.market.quote_stream import (
        QuoteSnapshotStore, acquire_stream_slot, release_stream_slot,
    )

    store = AccountChangeStore()
    sessions = QuoteSnapshotStore(client=store.client)
    slot = acquire_stream_slot()
    lease = None
    try:
        store.touch(user_id, credential_id, symbol)
        first = store.revision(user_id, credential_id)
        if slot:
            lease = sessions.acquire_stream(user_id)
    except Exception:
        if slot:
            release_stream_slot()
        return jsonify(code=0, msg="account_change_feed_unavailable", data=None), 503
    if slot and lease is None:
        release_stream_slot()
        slot = False
    lock = threading.Lock()
    cleaned = False

    def cleanup():
        nonlocal cleaned
        with lock:
            if cleaned:
                return
            cleaned = True
        try:
            if lease:
                sessions.release_stream(lease)
        except Exception:
            pass
        finally:
            if slot:
                release_stream_slot()

    def generate():
        previous = first
        started = touched = heartbeat = time.monotonic()
        try:
            yield f'data: {json.dumps({"revision": first})}\n\n'
            while slot and time.monotonic() - started < 25:
                time.sleep(0.5)
                now = time.monotonic()
                revision = store.revision(user_id, credential_id)
                if revision != previous:
                    yield f'data: {json.dumps({"revision": revision})}\n\n'
                    previous = revision
                if now - heartbeat >= 10:
                    yield ': heartbeat\n\n'
                    heartbeat = now
                if now - touched >= 15:
                    store.touch(user_id, credential_id, symbol)
                    touched = now
        except Exception:
            return
        finally:
            cleanup()

    response = Response(generate(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache, no-store", "X-Accel-Buffering": "no",
        "X-Account-Reconnect-Ms": "1000" if slot else "5000",
        "Access-Control-Expose-Headers": "X-Account-Reconnect-Ms",
    })
    response.call_on_close(cleanup)
    return response
