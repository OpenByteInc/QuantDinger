"""Run in the local chart-stream container. Private loopback and disposable Redis keys."""
import argparse
import asyncio
import json
import multiprocessing as mp
import os
from pathlib import Path
import re
import secrets
import time

from aiohttp import ClientSession, TCPConnector, WSMsgType, web
from redis.asyncio import Redis

from app.config.redis_urls import cache_key, cache_redis_url
from app.services.market.chart_relay import make_app


async def serve(pipe):
    runner = web.AppRunner(make_app(), access_log=None, shutdown_timeout=2)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0, backlog=512).start()
    pipe.send(runner.addresses[0][1])
    while not pipe.poll():
        await asyncio.sleep(0.15)
    await runner.cleanup()


def child(pipe):
    asyncio.run(serve(pipe))


def usage(pid):
    stat = Path(f"/proc/{pid}/stat").read_text().split()
    cpu = (int(stat[13]) + int(stat[14])) / os.sysconf("SC_CLK_TCK")
    rss = int(Path(f"/proc/{pid}/status").read_text().split("VmRSS:")[1].split()[0])
    return cpu, round(rss / 1024, 1)


async def exercise(port, pid, levels, groups):
    namespace = cache_key("")
    if not re.fullmatch(r"qd:bench:[0-9a-f]{32}:", namespace):
        raise RuntimeError("Private benchmark namespace required")
    url = f"http://127.0.0.1:{port}/api/indicator/chart-stream"
    client = Redis.from_url(cache_redis_url())
    memory = await client.info("memory")
    if memory["maxmemory"] and memory["maxmemory"] - memory["used_memory"] < 32 * 1024 ** 2:
        raise RuntimeError("Insufficient cache headroom")
    keys = [f"{i:032x}" for i in range(groups * 30)]
    connections = []
    samples = {}
    tasks = []
    initial_evictions = (await client.info("stats"))["evicted_keys"]

    async def publish(seq):
        pipe = client.pipeline(transaction=False)
        for i, key in enumerate(keys):
            row = dict(asset_id=i + 1, market="USStock", symbol=f"SIM{i}", price=100 + seq,
                       change=0.25, changePercent=0.2, source="synthetic", received_at_ms=int(time.time()*1000))
            pipe.setex(cache_key("watchlist-stream:v1:quote:" + key), 90, json.dumps(row))
        await pipe.execute()

    async def receive(i, ws):
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                break
            rows = json.loads(msg.data)
            if len(rows) != 30 or rows[0]["asset_id"] != (i % groups)*30 + 1:
                raise AssertionError("subscription mismatch")
            samples.setdefault(rows[0]["price"], {})[i] = time.time()*1000 - rows[0]["received_at_ms"]

    async def connect(i, token):
        ws = await session.ws_connect(url)
        connections.append(ws)
        await ws.send_str(token)
        tasks.append(asyncio.create_task(receive(i, ws)))

    async def issue(start, stop):
        pipe = client.pipeline(transaction=False)
        grants = []
        for i in range(start, stop):
            offset = i % groups * 30
            token = secrets.token_urlsafe(32)
            grants.append(token)
            grant = dict(uid=i+1, kind="quotes", keys=keys[offset:offset+30])
            pipe.setex(cache_key("chart:ticket:" + token), 15, json.dumps(grant))
        await pipe.execute()
        return grants

    async def wait_frames(price, n):
        async with asyncio.timeout(12):
            while len(samples.get(price, {})) < n:
                await asyncio.sleep(0.025)

    async with ClientSession(connector=TCPConnector(limit=max(levels) + 100)) as session:
        try:
            for stage, n in enumerate(levels, start=1):
                print("Connecting", n, flush=True)
                seq = stage*10
                await publish(seq)
                for start in range(len(connections), n, 100):
                    tokens = await issue(start, min(start+100, n))
                    await asyncio.gather(*(connect(start+j, t) for j, t in enumerate(tokens)))
                await wait_frames(100+seq, n)
                cpu, _ = usage(pid)
                start_time = time.monotonic()
                for step in (1, 2, 3):
                    await publish(seq + step)
                    await wait_frames(100+seq+step, n)
                    await asyncio.sleep(0.5)
                elapsed = time.monotonic() - start_time
                end_cpu, rss = usage(pid)
                latency = sorted(v for j in (1, 2, 3) for v in samples[100+seq+j].values())
                print(json.dumps(dict(clients=n, groups=groups, updates=len(latency),
                                      p95_ms=round(latency[int(len(latency)*0.95)], 1),
                                      max_ms=round(latency[-1], 1), rss_mib=rss,
                                      cpu_one_core_pct=round(100*(end_cpu-cpu)/elapsed, 1))), flush=True)
                if any(task.done() for task in tasks):
                    raise RuntimeError("Socket closed early")
            for start in range(0, len(connections), 100):
                tokens = await issue(start, min(start+100, len(connections)))
                await asyncio.gather(*(connections[start+j].send_str(t) for j, t in enumerate(tokens)))
            await publish(99)
            await wait_frames(199, len(connections))
            print("Renewals verified", len(samples[199]), flush=True)
        finally:
            for start in range(0, len(connections), 250):
                await asyncio.gather(*(ws.close() for ws in connections[start:start+250]), return_exceptions=True)
            await asyncio.gather(*tasks, return_exceptions=True)
            leftovers = [k async for k in client.scan_iter(namespace + "*", count=500)
                         if k.startswith(namespace.encode())]
            for start in range(0, len(leftovers), 500):
                await client.unlink(*leftovers[start:start+500])
            print("Evictions", (await client.info("stats"))["evicted_keys"] - initial_evictions, flush=True)
            await client.aclose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--groups", type=int, default=50)
    parser.add_argument("--levels", type=int, nargs="+", default=[1000, 5000, 10000])
    args = parser.parse_args()
    if not 1 <= args.groups <= 1000:
        parser.error("Expected 1 to 1000 groups of 30 instruments")
    if args.levels != sorted(set(args.levels)) or not 0 < min(args.levels) <= max(args.levels) <= 10000:
        parser.error("Expected increasing positive levels, at most 10000")
    os.environ["REDIS_CACHE_NAMESPACE"] = "qd:bench:" + secrets.token_hex(16)
    a, b = mp.Pipe()
    process = mp.get_context("fork").Process(target=child, args=(b,), daemon=True)
    process.start()
    try:
        if not a.poll(10):
            raise RuntimeError("Loopback service failed to start")
        port = a.recv()
        async def bounded_run():
            async with asyncio.timeout(90):
                await exercise(port, process.pid, args.levels, args.groups)
        asyncio.run(bounded_run())
    finally:
        a.send("stop")
        process.join(5)
        if process.is_alive():
            process.terminate()
            process.join(3)


if __name__ == "__main__":
    main()
