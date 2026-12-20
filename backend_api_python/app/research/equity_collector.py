"""Single-consumer public-data jobs. Imported only by the isolated research worker."""

import math
from datetime import date, datetime, timedelta, timezone
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from threading import Lock
from time import monotonic, sleep
from zoneinfo import ZoneInfo

from .equity_context import allowed, canonical, completed_tail, digest, utc, window
from .event_impact import fetch_news_snippets, rank_events
from .filing_text import enrich_filings, fetch_hk_documents
from .financial_periods import collect_periods
from .macro_changes import _bls, fetch_hibor


class Sources:
    """Per-source minimum spacing, failure backoff and bounded reuse across instruments."""

    _SEC_BUCKETS = ("sec", "sec_archive")

    def __init__(self):
        self.cache = {}
        self._cache_lock = Lock()
        self._limits = defaultdict(Lock)
        self.next_call = {}
        self.failures = {}
        self.calls = defaultdict(deque)

    def _remember(self, key, seconds, value, meta):
        with self._cache_lock:
            if key not in self.cache and len(self.cache) >= 512:
                del self.cache[next(iter(self.cache))]
            self.cache[key] = (monotonic() + seconds, value, meta)
        return value, meta

    def read(self, source, key, seconds, fn):
        if not allowed("SOURCES", source):
            return None, {"status": "disabled"}
        # Directory and issuer disclosures use distinct hosts. A slow PDF must not block identity checks.
        if source == "hkex" and isinstance(key, tuple) and key[0] == "directory":
            source = "hkex_directory"
        if source == "rss" and isinstance(key, tuple) and key[0] == "news_snippets":
            source = "bing_news"
        # Keep SEC reads serialized. Archives have a separate quota and may reject
        # an excerpt even when the submissions and companyfacts APIs are healthy.
        archive = source == "sec" and isinstance(key, tuple) and key[:1] == ("filing",)
        with self._limits[source]:
            return self._read("sec_archive" if archive else source, (source, key), seconds, fn)

    @staticmethod
    def _retry_seconds(header):
        from email.utils import parsedate_to_datetime

        try:
            return (parsedate_to_datetime(header) - utc()).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return 0

    def _read(self, source, cache_key, seconds, fn):
        with self._cache_lock:
            cached = self.cache.get(cache_key)
        if cached and cached[0] > monotonic():
            return cached[1:]
        calls = self.calls[source]
        while calls and calls[0] <= monotonic() - 60:
            calls.popleft()
        if len(calls) >= 10:
            available = utc() + timedelta(seconds=max(0, calls[0] + 60 - monotonic()))
            return None, {"status": "budget", "retry_at": available.isoformat()}
        # Optional HK feeds share Yahoo's quota and spacing with US prices. Only
        # a rate limit on those feeds should put the whole provider on hold.
        key = cache_key[1]
        scope = source
        if source == "yahoo" and isinstance(key, tuple) and key[:1] in (("financial_periods",), ("hk_chart",)):
            scope = (source, key[0])
        wait = max(self.next_call.get(source, 0), self.next_call.get(scope, 0)) - monotonic()
        if wait > 2:
            return None, {"status": "cooldown"}
        sleep(max(wait, 0))
        calls.append(monotonic())
        sec_spacing = 0.5
        try:
            value = fn()
            meta = {"status": "available" if value else "empty", "observed_at": utc().isoformat(),
                    "hash": digest(value)}
            self.failures[scope] = 0
            self.next_call[source] = monotonic() + 0.5
            return self._remember(cache_key, seconds if value else 60, value, meta)
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if status in (404, 410) and (scope != source or source in (*self._SEC_BUCKETS, "cninfo_pdf")):
                # Missing data for one instrument does not imply a provider outage.
                meta = {"status": "empty", "error": str(status), "observed_at": utc().isoformat()}
                self.next_call[source] = monotonic() + 0.5
                return self._remember(cache_key, min(600, seconds), None, meta)
            if source == "cninfo_pdf" and isinstance(exc, (ValueError, TimeoutError)):
                # The local per-file download budget can expire for a large document.
                timed_out = isinstance(exc, TimeoutError)
                meta = {"status": "timeout" if timed_out else "unreadable", "observed_at": utc().isoformat()}
                self.next_call[source] = monotonic() + 0.5
                return self._remember(cache_key, min(600, seconds) if timed_out else seconds, None, meta)
            if status == 429:
                scope = source
            failures = self.failures.get(scope, 0) + 1
            self.failures[scope] = failures
            delay = 3600 if status in (403, 429) else min(900, 15 * 2 ** min(failures, 6))
            retry = str(getattr(getattr(exc, "response", None), "headers", {}).get("Retry-After", ""))
            if retry.isdecimal() and len(retry) < 10:
                delay = max(delay, int(retry))
            elif status == 429 and source in (*self._SEC_BUCKETS, "yahoo") and retry:
                delay = max(delay, self._retry_seconds(retry))
            if scope != source:
                self.next_call[source] = monotonic() + 0.5
            self.next_call[scope] = monotonic() + delay
            if status == 429 and source in self._SEC_BUCKETS:
                sec_spacing = delay
            return None, {"status": "failed", "error": str(status or type(exc).__name__)}
        finally:
            if source in self._SEC_BUCKETS:
                # Minimum spacing and rate-limit responses apply across both SEC hosts.
                earliest = monotonic() + sec_spacing
                for bucket in self._SEC_BUCKETS:
                    self.next_call[bucket] = max(self.next_call.get(bucket, 0), earliest)


def _directory():
    from app.services.market.hk_board_lots import HKEXDirectoryDateError, _download
    try:
        directory = _download()
        return {"date": directory["as_of"], "names": directory["names"]}
    except HKEXDirectoryDateError as exc:
        return {"quarantine": exc.error_code, "date": exc.error_params["sourceDate"]}


def _events(rows, now, days=None, *, zone=None):
    result, seen = [], set()
    today = now.astimezone(zone or ZoneInfo("America/New_York")).date()
    for row in rows or []:
        try:
            stamp = row.get("datetime") or row["filing_date"]
            if len(stamp) == 10:
                published_day = date.fromisoformat(stamp)
                if published_day > today or (days is not None and (today - published_day).days > days):
                    continue
            else:
                published = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
                if published > now or (days is not None and published < now - timedelta(days=days)):
                    continue
        except (KeyError, TypeError, ValueError):
            continue
        key = row.get("accession_number") or row.get("url")
        if not key or key in seen or not str(row.get("url")).startswith("https://"):
            continue
        seen.add(key)
        result.append({**row, "event_id": digest(key), "revision": digest(row),
                       "evidence_depth": row.get("evidence_depth") or "filing_index"})
    return result


def _valid_date(value, today):
    try:
        return date.fromisoformat(str(value)[:10]) <= today
    except ValueError:
        return False


class _Batch:
    def __init__(self, symbol, sources):
        self.symbol = symbol
        self.sources = sources
        self.gaps = []
        self.provenance = {}

    def fetch(self, dataset, source, fn, ttl=900, shared=False):
        key = (dataset, "" if shared else self.symbol)
        value, meta = self.sources.read(source, key, ttl, fn)
        self.provenance[dataset] = {**meta, "provider": source}
        if not value:
            self.gaps.append(dataset)
        return value


def _hk_daily_fallback(code, *, http_get=None):
    """Use one identified HKD series for both quote and bars if the primary feed fails."""
    import requests
    ticker = f"{int(code):04d}.HK"
    response = (http_get or requests.get)(
        "https://query1.finance.yahoo.com/v8/finance/chart/" + ticker,
        params={"interval": "1d", "range": "1y"}, timeout=(4, 6),
        headers={"User-Agent": "Mozilla/5.0"}, allow_redirects=False,
    )
    response.raise_for_status()
    result = response.json()["chart"]["result"][0]
    meta = result["meta"]
    if (meta.get("symbol"), meta.get("exchangeName"), meta.get("currency")) != (ticker, "HKG", "HKD"):
        return {}
    quote = result["indicators"]["quote"][0]
    fields = ("open", "high", "low", "close", "volume")
    bars = [dict(zip(("time", *fields), values))
            for values in zip(result["timestamp"], *(quote[k] for k in fields)) if None not in values]
    return {"quote": {"quote_time": meta["regularMarketTime"], "last": meta["regularMarketPrice"],
                      "name": meta.get("longName") or meta.get("shortName")}, "daily": bars}


def _market_snapshot(batch, market, now, zone):
    from app.services.market_schedule import is_equity_market_open

    fetch, gaps, provenance = batch.fetch, batch.gaps, batch.provenance
    symbol = batch.symbol
    hk = market == "HKStock"
    code = symbol[:5] if hk else symbol
    today = now.astimezone(zone).date()
    company = {}
    output = {"market": market, "symbol": symbol, "timeframe": "1D", "company": company,
              "macro": {}, "_meta": {}, "indicators": {}}
    if hk:
        from app.data_sources import tencent
        provider = "tencent"
        ticker = "hk" + code
        raw = fetch("quote", provider, lambda: tencent.parse_quote_to_ticker(tencent.fetch_quote(ticker)), 60)
        daily = fetch("daily", provider, lambda: tencent.tencent_kline_rows_to_dicts(
            tencent.fetch_kline(ticker, "day", 180, adj="qfq")))
        if raw and str(raw.get("symbol")).zfill(5) != code:
            gaps.append("quote_identity")
            raw = None
        try:
            valid_quote = (0 < float(raw["quote_time"]) <= utc().timestamp()
                           and 0 < float(raw["last"]) < math.inf)
        except (KeyError, TypeError, ValueError, OverflowError):
            valid_quote = False
        if not valid_quote or not daily:
            alternate = fetch("hk_chart", "yahoo", lambda: _hk_daily_fallback(code), 60) or {}
            if alternate.get("quote") and alternate.get("daily"):
                raw, daily, provider = alternate["quote"], alternate["daily"], "yahoo"
                for key in ("quote", "daily"):
                    provenance[key] = {**provenance["hk_chart"], "primary": provenance[key]}
                    if key in gaps:
                        gaps.remove(key)
    else:
        from app.data_sources.us_stock import USStockDataSource
        provider = "yahoo"
        us = USStockDataSource()
        raw = fetch("quote", provider, lambda: us._fetch_yahoo_chart_quote(code), 60)
        daily = fetch("daily", provider, lambda: us._fetch_yahoo_chart(
            code, "1d", now - timedelta(days=270), now, 180))

    now = utc()
    bars, missing = window(market, daily, 120, now)
    for bar in bars:
        bar.update(source=provider, adjustment="qfq" if provider == "tencent" else "yahoo_close")
    output["kline"] = bars
    if missing:
        gaps.append("daily_window")
    try:
        observed_at, last = float(raw["quote_time"]), float(raw["last"])
    except (KeyError, ValueError, TypeError, OverflowError):
        observed_at, last = 0.0, 0.0
    if 0 < observed_at <= now.timestamp() and math.isfinite(last) and last > 0:
        observed = datetime.fromtimestamp(observed_at, timezone.utc)
        last_session = max([x["session"] for x in bars] + missing)
        in_session = is_equity_market_open(market, now)
        stale = observed.astimezone(zone).date().isoformat() < last_session or (
            in_session and (now - observed).total_seconds() > 1200
        )
        output["price"] = {"price": last, "source": provider, "timestamp": observed.isoformat(),
                           "stale": stale, "session": "regular" if in_session else "outside_regular"}
        if hk and provider == "yahoo" and len(bars) >= 2:
            quote_day = observed.astimezone(zone).date().isoformat()
            previous = next((b for b in reversed(bars) if b["session"] < quote_day), None)
            if previous and not any(previous["session"] < day < quote_day for day in missing):
                base = previous["close"]
                raw = {**raw, "previousClose": base, "change": round(last - base, 6),
                       "changePercent": round((last / base - 1) * 100, 4)}
        if (raw.get("previousClose") or 0) > 0:
            output["price"].update(previousClose=raw["previousClose"], change=raw.get("change"),
                                   changePercent=raw.get("changePercent"))
        if stale:
            gaps.append("stale_quote")
        if raw.get("name"):
            company["name"] = raw["name"]
    else:
        gaps.append("quote")

    if hk:
        from app.data_providers import hk_research
        from app.data_sources import cn_hk_fundamentals as fundamentals
        directory = fetch("directory", "hkex", _directory, 21600, True) or {}
        if directory.get("quarantine") or code not in directory.get("names", {}):
            provenance["directory"].update(status="quarantined" if directory.get("quarantine") else "unverified",
                                           effective_date=directory.get("date"))
            gaps.append("directory")
        else:
            company["listing_name"] = directory["names"][code]
        profile = fetch("security", "eastmoney", lambda: hk_research.fetch_hk_security_profile(symbol), 86400) or {}
        if profile.get("symbol") == code:
            output["security_profile"] = {k: v for k, v in profile.items() if k != "listing_date"}
            company.update(isin=profile.get("isin"), source_url=profile.get("source_url"))
            if _valid_date(profile.get("listing_date"), today):
                company["ipo_date"] = profile["listing_date"][:10]
            else:
                gaps.append("security")
        else:
            gaps.append("security")
        # The isolated collector must keep its configured egress for all providers.
        extras = fetch("company", "eastmoney", lambda: fundamentals.fetch_hk_company_extras(
            ticker, use_env_proxy=True), 86400) or {}
        if _valid_date(extras.get("founded_date"), today):
            company["founded_date"] = extras["founded_date"][:10]
            if company.get("ipo_date") and company["founded_date"] > company["ipo_date"]:
                gaps.append("company")
                company.pop("founded_date")
        if extras.get("full_name"):
            company["name"] = extras["full_name"]
        output["fundamental"] = fetch("fundamental", "eastmoney", lambda: fundamentals.fetch_hk_research_indicators(
            ticker), 21600) or {}
        company["source"] = "eastmoney" if extras.get("full_name") else provider
        output["financial_periods"] = collect_periods(batch, market, today)
        if not any(row.get("period_type") == "annual" and row.get("total_revenue") is not None
                   for row in output["financial_periods"]):
            gaps.append("annual_revenue")
        rates = fetch("hibor", "hkma", fetch_hibor, 21600, True) or {}
        has_rates = any(isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)
                        for key, value in rates.items() if key.endswith("_pct") and not key.startswith("previous_"))
        if _valid_date(rates.get("end_of_day"), today) and has_rates:
            output["macro"]["HKMA"] = rates
            if (today - date.fromisoformat(rates["end_of_day"][:10])).days > 5:
                gaps.append("historical_hibor")
        else:
            gaps.append("hibor")
    return output, missing


def _disclosures(batch, market, today, zone):
    fetch, gaps = batch.fetch, batch.gaps
    symbol = batch.symbol
    output = {}
    if market == "HKStock":
        documents = fetch_hk_documents(batch, today, zone)
        output["hkex_announcements"] = enrich_filings(batch, market, documents, {}, today)
        if not documents:
            gaps.append("disclosures")
    else:
        from app.data_providers import company_research, us_research
        code = symbol
        filings = fetch("filings", "sec", lambda: us_research.fetch_sec_research(code, include_reports=True)) or {}
        identity = filings.get("identity") or {}
        if identity.get("ticker") == code and identity.get("cik"):
            output["company"] = {"name": identity.get("company_name"), "cik": identity["cik"],
                                 "source": "sec_edgar",
                                 "source_url": "https://www.sec.gov/edgar/browse/?CIK=" + identity["cik"]}
            output["sec_filings"] = _events(filings.get("sec_filings"), utc())
            annual = fetch("financials", "sec", lambda: company_research.sec_financials(identity["cik"], today),
                           21600) or {}
            output["financial_periods"] = collect_periods(batch, market, today, financials=annual)
            output["sec_filings"] = enrich_filings(batch, market, output["sec_filings"], output["company"], today)
            quarter = annual.get("latest_quarter")
            if quarter:
                from .fundamentals import normalize_fundamentals
                output["fundamental"] = normalize_fundamentals({
                    "source": "sec_edgar", "financial_statements": {"latest_quarter": quarter},
                })
            points = [point for point in annual.get("points", []) if point.get("accession")
                      and _valid_date(point.get("filed"), today) and _valid_date(point.get("period_end"), today)
                      and f"/data/{int(identity['cik'])}/" in point["source_url"]]
            output["annual_revenue"] = {k: v for k, v in annual.items() if k not in ("latest_quarter", "periods")}
            output["annual_revenue"].update(points=points, complete=len(points) == 5)
            if len(points) < 5:
                gaps.append("annual_revenue")
        if not output.get("sec_filings"):
            gaps.append("filings")
        if not output.get("fundamental") and not output.get("financial_periods") and not (output.get("annual_revenue") or {}).get("points"):
            gaps.append("financials")

    return output


def collect_equity(market, symbol, sources):
    from app.data_providers import asset_events

    symbol = canonical(market, symbol)
    hk = market == "HKStock"
    zone = ZoneInfo("Asia/Hong_Kong" if hk else "America/New_York")
    now = utc()
    today = now.astimezone(zone).date()
    prices, filings = _Batch(symbol, sources), _Batch(symbol, sources)
    # Overlap independent providers for one instrument without increasing any provider's budget.
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="disclosures") as worker:
        disclosures = worker.submit(_disclosures, filings, market, today, zone)
        output, missing = _market_snapshot(prices, market, now, zone)
        quote_name = output["company"].get("name")
        output.update(disclosures.result())

    gaps = prices.gaps
    gaps.extend(filings.gaps)
    provenance = prices.provenance
    provenance.update(filings.provenance)
    output["macro_series"] = prices.fetch("us_macro", "bls", _bls, 86400, True) or []
    if len(output["macro_series"]) < 2:
        gaps.append("us_macro")
    subject = quote_name or output["company"].get("name") or ""
    if hk and subject.isascii():
        subject = symbol.split(".")[0]
    rows = prices.fetch("news", "rss", lambda: asset_events.fetch_news_rss(market, symbol, subject))
    snippets, meta = sources.read("rss", ("news_snippets", symbol), 1800, lambda: fetch_news_snippets(
        market, symbol, quote_name or output["company"].get("name") or ""))
    provenance["news_snippets"] = {**meta, "provider": "rss"}
    news_time = utc()
    candidates = _events([*(snippets or []), *(rows or [])], news_time, 7, zone=zone)
    bars = completed_tail({"kline": output.get("kline"), "research_evidence": {"missing_sessions": missing}})
    output["news"] = rank_events(candidates, market, bars, news_time)
    if output["news"] and "news" in gaps:
        gaps.remove("news")
    if not output["news"]:
        gaps.append("news")
    availability = {"news": output["news"], "macro": output["macro_series"] or output["macro"]}
    output["_meta"]["failed_items"] = [name for name, value in availability.items() if not value]
    output["_meta"]["news_collection"] = provenance["news"] if rows or not snippets else provenance["news_snippets"]
    stamp = utc().isoformat()
    output["collected_at"] = stamp
    output["research_evidence"] = {
        "status": "ready" if output.get("price") and not output["price"]["stale"] else "partial",
        "version": 1, "as_of": stamp, "sources": provenance, "gaps": sorted(set(gaps)), "missing_sessions": missing,
        "currency": "HKD" if hk else "USD", "timezone": str(zone), "instrument_id": market + ":" + symbol,
    }
    output["research_evidence"]["id"] = digest(output)
    return output
