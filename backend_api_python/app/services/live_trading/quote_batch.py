"""Bounded parallel reads. Order submission and mutable venue clients stay isolated."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import threading


_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="StrategyQuotes")
_slots = threading.BoundedSemaphore(8)


def read_prices(members, read, client_holder):
    """Read at most four partitions per call, with no backlog behind other strategies."""
    def part(rows, clients):
        return [(index, read(member, clients)) for index, member in rows]

    jobs = list(enumerate(members))
    futures = []
    local = []
    width = min(4, len(jobs)) or 1
    for offset in range(width):
        chunk = jobs[offset::width]
        if not offset or not _slots.acquire(blocking=False):
            local.extend(chunk)
            continue
        try:
            future = _pool.submit(copy_context().run, part, chunk, {})
        except RuntimeError:
            _slots.release()
            local.extend(chunk)
            continue
        future.add_done_callback(lambda _: _slots.release())
        futures.append(future)
    results = part(local, client_holder)
    for future in futures:
        results.extend(future.result())
    return [value for _, value in sorted(results)]
