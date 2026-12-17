"""Bounded public subscriptions for the asynchronous chart service."""
import asyncio
import json
import logging
import math
import os
import re
import time
from collections import Counter
from dataclasses import dataclass

from app.config.redis_urls import cache_key


@dataclass(frozen=True)
class PublicGrant:
    uid: int
    kind: str
    keys: tuple

    @property
    def group(self):
        return self.kind, self.keys

    @classmethod
    def parse(cls, data):
        if not isinstance(data, dict) or data.get("kind") not in ("quotes", "bars"):
            return None
        keys = data.get("keys")
        if (isinstance(keys, list) and 0 < len(keys) <= (1 if data["kind"] == "bars" else 500)
                and all(isinstance(k, str) and re.fullmatch("[a-f0-9]{32}", k) for k in keys)
                and isinstance(data.get("uid"), int)):
            return cls(data["uid"], data["kind"], tuple(keys))
        return None


def offer(queue, payload):
    if queue.full():
        queue.get_nowait()
    queue.put_nowait(payload)


def _decode(kind, row, now):
    if not row:
        return None
    try:
        item = json.loads(row)
        if kind == "bars":
            if not -1000 <= now - int(item["observed"]) < int(item["max_age_ms"]):
                return None
            if item.get("display_at") and now - item["display_at"] > 15000:
                item.pop("display_price", None)
                item.pop("display_at")
                return json.dumps(item).encode()
            return row
        if not 0 < float(item["price"]) < math.inf:
            return None
        received = int(item["received_at_ms"])
        event = int(item.get("event_at_ms") or received)
        if now - received > 15000 or max(received, event) > now + 5000 or item.get("stale"):
            return None
        # Minute snapshots carry the bucket start. Never promote them to a tick.
        if item.get("market") == "USStock" and item.get("source") == "yahoo:minute":
            if not item.get("event_at_ms") or now - event > 90000:
                return None
            item.update(snapshot_only=True, stale=now - event > 15000)
            return json.dumps(item, allow_nan=False).encode()
        return row if now - event <= 15000 else None
    except (KeyError, ValueError, OverflowError, TypeError):
        return None


class PublicRelay:
    """Group identical subscriptions and read every distinct Redis key once per pass."""
    def __init__(self, client):
        self.client = client
        self.groups = {}
        self.users = Counter()
        self.connections = 0
        self.last = {}
        self.limit = max(1, int(os.getenv("PUBLIC_STREAM_CONNECTIONS", "12000")))

    def add(self, grant, queue):
        user = grant.uid, grant.kind
        if self.users[user] >= 3 or self.connections >= self.limit:
            return False
        self.users[user] += 1
        self.connections += 1
        self.groups.setdefault(grant.group, set()).add(queue)
        self.last.pop(grant.group, None)
        return True

    def remove(self, grant, queue):
        user = grant.uid, grant.kind
        self.users[user] -= 1
        self.connections -= 1
        if not self.users[user]:
            del self.users[user]
        listeners = self.groups[grant.group]
        listeners.discard(queue)
        if not listeners:
            self.groups.pop(grant.group)
            self.last.pop(grant.group, None)

    async def distribute(self):
        groups = list(self.groups)
        unique = list(dict.fromkeys((kind, key) for kind, keys in groups for key in keys))
        values = {}
        for offset in range(0, len(unique), 1000):
            chunk = unique[offset:offset + 1000]
            names = [cache_key(("public-bars:" if kind == "bars" else "watchlist-stream:v1:quote:") + key)
                     for kind, key in chunk]
            rows = await self.client.mget(names)
            now = int(time.time() * 1000)
            for pair, row in zip(chunk, rows):
                values[pair] = _decode(pair[0], row, now)
        for group in groups:
            kind, keys = group
            listeners = self.groups.get(group)
            if not listeners:
                continue
            rows = tuple(values[kind, key] for key in keys)
            if rows == self.last.get(group):
                continue
            self.last[group] = rows
            payload = rows[0] if kind == "bars" else b"[" + b",".join(filter(None, rows)) + b"]"
            if payload:
                for queue in listeners:
                    offer(queue, payload)

    async def pump(self):
        while True:
            try:
                await self.distribute()
            except Exception as exc:
                logging.getLogger(__name__).warning("Public stream unavailable (%s)", type(exc).__name__)
            await asyncio.sleep(0.5)
