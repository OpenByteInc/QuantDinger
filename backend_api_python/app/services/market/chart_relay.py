"""Asynchronous fan-out for authorized charts. Never opens a broker connection."""
import asyncio
import json
import logging
import re
import time

from aiohttp import WSMsgType, web
from redis.asyncio import Redis

from app.config.redis_urls import cache_key, cache_redis_url
from .public_relay import PublicGrant, PublicRelay, offer

logger = logging.getLogger(__name__)
_FIRST_AUTH_SECONDS = 5
_RENEW_SECONDS = 55


def fresh_payload(generation, row, now):
    if not generation or not row:
        return None
    parts = row.split(b"|", 2)
    if len(parts) != 3 or parts[0] != generation or not parts[1].isdigit():
        return None
    if -1000 <= now - int(parts[1]) < 15000:
        return parts[2]
    return None


class ChartRelay:
    def __init__(self, client):
        self.client = client
        self.listeners = {}
        self.connections = 0
        self.private_count = 0
        self.public = PublicRelay(client)

    async def distribute(self):
        channels = list(self.listeners)
        if not channels:
            return
        keys = list(dict.fromkeys(key for channel in channels for key in channel[:3]))
        values = dict(zip(keys, await self.client.mget(keys)))
        now = int(time.time() * 1000)
        for channel in channels:
            live, key = channel[:2]
            if len(channel) == 4 and values[channel[2]] != channel[3].encode():
                continue
            payload = fresh_payload(values[live], values[key], now)
            if not payload:
                continue
            for queue in self.listeners.get(channel, ()):
                offer(queue, payload)

    async def pump(self):
        while True:
            try:
                await self.distribute()
            except Exception as exc:
                logger.warning("Chart cache unavailable (%s)", type(exc).__name__)
                await asyncio.sleep(1)
            await asyncio.sleep(0.2)

    async def authorize(self, message):
        if message.type != WSMsgType.TEXT or not re.fullmatch(r"[A-Za-z0-9_-]{43}", message.data):
            return None
        grant = await self.client.getdel(cache_key("chart:ticket:" + message.data))
        if grant:
            data = json.loads(grant)
            if isinstance(data, list) and len(data) in (2, 4):
                return tuple(data)
            return PublicGrant.parse(data)
        return None

    async def send(self, ws, queue):
        last = None
        while not ws.closed:
            payload = await queue.get()
            if payload != last:
                await asyncio.wait_for(ws.send_str(payload.decode()), 5)
                last = payload

    async def connect(self, request):
        if self.connections >= 1024 + self.public.limit:
            raise web.HTTPServiceUnavailable()
        self.connections += 1
        ws = web.WebSocketResponse(heartbeat=15, max_msg_size=128, compress=False)
        channel = sender = None
        queue = asyncio.Queue(maxsize=1)
        try:
            await ws.prepare(request)
            # Automatic ping/pong frames must never restart the authorization deadline.
            candidate = await self.authorize(await asyncio.wait_for(ws.receive(), _FIRST_AUTH_SECONDS))
            if isinstance(candidate, PublicGrant):
                if not self.public.add(candidate, queue):
                    await ws.close(code=1013)
                    return ws
            elif candidate and self.private_count < 1024:
                self.listeners.setdefault(candidate, set()).add(queue)
                self.private_count += 1
            else:
                await ws.close(code=1008)
                return ws
            channel = candidate
            sender = asyncio.create_task(self.send(ws, queue))
            while not ws.closed:
                grant = await self.authorize(await asyncio.wait_for(ws.receive(), _RENEW_SECONDS))
                if grant != channel or sender.done():
                    await ws.close(code=1008)
                    break
        except asyncio.TimeoutError:
            if ws.prepared:
                await ws.close(code=1008)
        except ConnectionError:
            pass
        finally:
            self.connections -= 1
            if isinstance(channel, PublicGrant):
                self.public.remove(channel, queue)
            elif channel:
                self.private_count -= 1
                listeners = self.listeners[channel]
                listeners.discard(queue)
                if not listeners:
                    del self.listeners[channel]
            if sender:
                sender.cancel()
                await asyncio.gather(sender, return_exceptions=True)
            if ws.prepared:
                await ws.close()
        return ws


def make_app():
    client = Redis.from_url(cache_redis_url(), socket_timeout=1, socket_connect_timeout=1)
    relay = ChartRelay(client)
    app = web.Application()

    async def lifecycle(_app):
        task = asyncio.create_task(relay.pump())
        public = asyncio.create_task(relay.public.pump())
        try:
            yield
        finally:
            task.cancel()
            public.cancel()
            await asyncio.gather(task, public, return_exceptions=True)
            await client.aclose()

    async def health(_request):
        await client.ping()
        return web.Response(text="ok")

    app.cleanup_ctx.append(lifecycle)
    app.router.add_get("/api/indicator/chart-stream", relay.connect)
    app.router.add_get("/health", health)
    return app


if __name__ == "__main__":
    web.run_app(make_app(), host="0.0.0.0", port=5010, access_log=None, shutdown_timeout=3)
