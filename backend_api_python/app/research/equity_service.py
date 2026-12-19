"""Internal authenticated snapshot reader and an independent collector entry point."""

import logging
import os
import secrets
import signal

from flask import Flask, request

from . import equity_store as store
from .equity_context import allowed
from .equity_secrets import credential

api = Flask(__name__, static_folder=None)
api.config["MAX_CONTENT_LENGTH"] = 2048


@api.post("/research/v1/context")
def context():
    token = credential("RESEARCH_TOKEN")
    if not token or not secrets.compare_digest(request.headers.get("Authorization", "").encode(),
                                              ("Bearer " + token).encode()):
        return {"status": "forbidden"}, 403
    params = request.get_json(silent=True)
    if not isinstance(params, dict) or not all(isinstance(v, str) for v in params.values()):
        return {"status": "invalid"}, 400
    try:
        return store.query(**params)
    except (ValueError, TypeError, OverflowError):
        return {"status": "invalid"}, 400
    except store.psycopg2.Error:
        return {"status": "unavailable"}, 503


def run():
    store.initialize()
    if os.getenv("RESEARCH_ENABLED", "true").lower() != "true" or os.getenv("RESEARCH_EGRESS_APPROVED", "").lower() != "true":
        # Keep the disabled service idle even with an automatic restart policy.
        signal.pause()
        return
    from .equity_collector import Sources, collect_equity
    sources = Sources()
    for job in store.jobs():
        payload = None
        try:
            if allowed("MARKETS", job[0]):
                # Leave an expired lease to be reclaimed if a provider SDK hangs.
                signal.alarm(180)
                try:
                    payload = collect_equity(*job[:2], sources)
                finally:
                    signal.alarm(0)
        except Exception as exc:
            logging.warning("Research collection failed: %s", type(exc).__name__)
        store.complete(job, payload)


if __name__ == "__main__":
    run()
