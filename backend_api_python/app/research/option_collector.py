"""Optional option evidence in the existing public research worker."""

import logging
import os
from concurrent.futures import ThreadPoolExecutor

from . import equity_store, option_history
from .equity_context import allowed, digest, utc
from .option_metrics import option_summary


def _load(market, symbol, provider):
    if market == "HKStock":
        from .hk_option_chain import fetch_hk_options
        chain = fetch_hk_options(symbol)
    elif provider == "marketdata":
        from .option_chains import fetch_marketdata_options
        chain = fetch_marketdata_options(symbol)
    elif market == "USStock":
        from .option_chains import fetch_us_options
        chain = fetch_us_options(symbol)
    else:
        from .option_chains import fetch_crypto_options
        chain = fetch_crypto_options(symbol)
    return option_summary(market, chain, utc())


def collect_options(market, symbol, sources, *, followup=False):
    provider = {"HKStock": "hkex", "USStock": "yahoo", "Crypto": "deribit"}.get(market)
    if market == "USStock" and allowed("SOURCES", "marketdata") and os.getenv("MARKETDATA_API_TOKEN", "").strip():
        provider = "marketdata"
    if not provider or not allowed("SOURCES", provider):
        return {}, {}
    summary = {}
    try:
        ttl = 21600 if provider == "marketdata" else 900
        summary, meta = sources.read(provider, ("options", market, symbol), ttl,
                                     lambda: _load(market, symbol, provider))
        summary = summary or {}
    except Exception as exc:
        logging.warning("Option collection unavailable: %s", type(exc).__name__)
        return {}, {"status": "failed", "provider": provider}
    if summary or (followup and meta.get("status") == "empty"):
        try:
            with equity_store.cursor() as cur:
                summary = option_history.record(cur, market, symbol, summary, utc(), followup=followup)
        except Exception as exc:
            logging.warning("IV history unavailable: %s", type(exc).__name__)
    return summary, {**meta, "provider": provider}


def collect_instrument(market, symbol, sources, option_sources):
    from .equity_collector import collect_equity

    if market == "Crypto":
        options, meta = collect_options(market, symbol, option_sources)
        if not options:
            return None
        data = {"market": market, "symbol": symbol, "collected_at": utc().isoformat(),
                "research_evidence": {"status": "ready", "sources": {}}}
    else:
        # Run optional work alongside the issuer feeds, without moving it to HTTP or trading services.
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix="option-evidence") as pool:
            future = pool.submit(collect_options, market, symbol, option_sources)
            data = collect_equity(market, symbol, sources)
            options, meta = future.result()
    if meta:
        evidence = data["research_evidence"]
        evidence.pop("id", None)
        evidence["sources"]["options"] = meta
        if options:
            data["options"] = options
            data["collected_at"] = utc().isoformat()
            if "as_of" in evidence:
                evidence["as_of"] = data["collected_at"]
        evidence["id"] = digest(data)
    return data
