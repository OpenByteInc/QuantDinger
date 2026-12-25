"""Internal authenticated snapshot reader and an independent collector entry point."""

import json
import logging
import os
import secrets
import signal

from werkzeug.wrappers import Request, Response

from . import equity_store as store
from .equity_context import allowed
from .equity_secrets import credential


def _reply(data, status=200):
    return Response(json.dumps(data), status=status, mimetype="application/json")


@Request.application
def api(request):
    """Serve the internal reader without browser sessions or cookie authentication."""
    headlines = request.path == "/research/v1/headlines"
    if not headlines and request.path != "/research/v1/context":
        return _reply({"status": "not_found"}, 404)
    if request.method != "POST":
        return Response(status=405, headers={"Allow": "POST"})
    if any(header in request.headers for header in ("Origin", "Cookie", "Sec-Fetch-Site")):
        return _reply({"status": "forbidden"}, 403)
    token = credential("RESEARCH_TOKEN")
    if not token or not secrets.compare_digest(request.headers.get("Authorization", "").encode(),
                                              ("Bearer " + token).encode()):
        return _reply({"status": "forbidden"}, 403)
    request.max_content_length = 16384 if headlines else 2048
    params = request.get_json(silent=True)
    if not isinstance(params, dict) or (not headlines and not all(isinstance(v, str) for v in params.values())):
        return _reply({"status": "invalid"}, 400)
    try:
        if headlines:
            return _reply(store.headlines(**params))
        return _reply(store.query(**params))
    except (ValueError, TypeError, OverflowError):
        return _reply({"status": "invalid"}, 400)
    except store.psycopg2.Error:
        return _reply({"status": "unavailable"}, 503)


def run():
    store.initialize()
    if os.getenv("RESEARCH_ENABLED", "true").lower() != "true" or os.getenv("RESEARCH_EGRESS_APPROVED", "").lower() != "true":
        # Keep the disabled service idle even with an automatic restart policy.
        signal.pause()
        return
    from .equity_collector import Sources
    from .option_collector import collect_instrument, collect_options
    from .option_history import claim_due
    sources = Sources()
    option_sources = Sources()
    for job in store.jobs(idle_claim=claim_due):
        payload = None
        try:
            if allowed("MARKETS", job[0]):
                # Leave an expired lease to be reclaimed if a provider SDK hangs.
                signal.alarm(180)
                try:
                    if job[2] is None:
                        collect_options(*job[:2], option_sources, followup=True)
                    else:
                        payload = collect_instrument(*job[:2], sources, option_sources)
                finally:
                    signal.alarm(0)
        except Exception as exc:
            logging.warning("Research collection failed: %s", type(exc).__name__)
        if job[2] is not None:
            store.complete(job, payload)


if __name__ == "__main__":
    run()
