"""Single-consumer public-data jobs. Imported only by the isolated research worker."""

import logging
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
        if source == "hkex" and isinstance(key, tuple) and key[0] == "di_day":
            source = "hkex_di"
        if source == "hiring" and isinstance(key, tuple) and len(key) == 2:
            source = key[1] if key[1] in {"apple_careers", "tencent_careers"} else "greenhouse"
        if source == "rss" and isinstance(key, tuple) and key[0] in {"news_snippets", "supply_news"}:
            source = "bing_news"
        if source == "rss" and isinstance(key, tuple) and key[0] == "finance_news":
            source = "finance_rss"
        # Keep SEC reads serialized. Archives have a separate quota and may reject
        # an excerpt even when the submissions and companyfacts APIs are healthy.
        archive = source == "sec" and isinstance(key, tuple) and key[:1] == ("filing",)
        with self._limits[source]:
            cache_key = (source, key)
            value, meta = self._read("sec_archive" if archive else source, cache_key, seconds, fn)
            if (source in {"rss", "bing_news", "eastmoney", "finance_rss"} and isinstance(key, tuple)
                    and key[0] in {"news", "news_day", "news_mainland", "news_snippets", "issuer_news", "finance_news"}
                    and meta["status"] in {"failed", "cooldown"}):
                # Refilter original publication dates below. A successful empty response replaces the cache.
                with self._cache_lock:
                    previous = self.cache.get(cache_key)
                if previous and previous[1] and monotonic() - previous[0] <= 86400:
                    return previous[1], {**meta, "cached_at": previous[2]["observed_at"]}
            return value, meta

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
        # A broken optional endpoint must not block prices or profiles.
        # Keep request quotas, minimum spacing and 429 backoff provider-wide.
        key = cache_key[1]
        scope = source
        if isinstance(key, tuple) and key and (source, key[0]) in {
            ("yahoo", "financial_periods"), ("yahoo", "hk_chart"),
            ("eastmoney", "hk_report_periods"), ("eastmoney", "hk_income"), ("eastmoney", "issuer_news"),
            ("tencent", "us_identity"), ("tencent", "us_chart"),
            ("hkex", "supply"), ("bing_news", "supply_news"),
            ("rss", "news_mainland"), ("rss", "news_day"),
        }:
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
            return self._remember(cache_key, seconds if value or source == "marketdata" else 60, value, meta)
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
            elif status == 429 and source in (*self._SEC_BUCKETS, "yahoo", "eastmoney") and retry:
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


def _us_chart(code, count, *, http_get=None):
    import requests
    ticker = "us" + code
    response = (http_get or requests.get)(
        "https://web.ifzq.gtimg.cn/appstock/app/usfqkline/get",
        params={"param": f"{ticker},day,,,{count},qfq"}, timeout=(4, 6), allow_redirects=False,
    )
    response.raise_for_status()
    return response.json()["data"][ticker]


def _us_identity(symbol):
    # Bare symbols can return only two widely separated dates. Resolve the venue first.
    quote = _us_chart(symbol, 1)["qt"]["us" + symbol]
    if quote[2] in {symbol + suffix for suffix in (".OQ", ".N", ".AM")}:
        return {"code": quote[2], "name": quote[1]}
    return {}


def _us_daily_fallback(code):
    """Tencent US daily labels are exchange session dates, independent of server timezone."""
    root = _us_chart(code, 180)
    if root["qt"]["us" + code][2] != code:
        return []
    bars = []
    for row in root.get("qfqday") or root.get("day") or []:
        try:
            stamp = datetime.strptime(row[0], "%Y-%m-%d").replace(tzinfo=timezone.utc)
            bars.append(dict(time=int(stamp.timestamp()), open=row[1], close=row[2],
                             high=row[3], low=row[4], volume=row[5]))
        except (IndexError, TypeError, ValueError, KeyError):
            continue
    return bars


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
    bar_source = provider
    if not hk and not bars:
        identity = fetch("us_identity", "tencent", lambda: _us_identity(code.replace("-", ".")), 86400)
        alternate = None
        if identity:
            company["quote_name"] = identity["name"]
            alternate = fetch("us_chart", "tencent", lambda: _us_daily_fallback(identity["code"]))
        bars, missing = window(market, alternate, 120, utc())
        if bars:
            bar_source = "tencent"
            provenance["daily"] = {**provenance["us_chart"], "primary": provenance["daily"]}
            if "daily" in gaps:
                gaps.remove("daily")
    for bar in bars:
        bar.update(source=bar_source, adjustment="qfq" if bar_source == "tencent" else "yahoo_close")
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
        if company.get("name"):
            company["quote_name"] = company["name"]
        if extras.get("full_name"):
            company["name"] = extras["full_name"]
        if extras.get("english_name"):
            company["english_name"] = extras["english_name"]
        output["fundamental"] = fetch("fundamental", "eastmoney", lambda: fundamentals.fetch_hk_research_indicators(
            ticker), 21600) or {}
        company["source"] = "eastmoney" if extras.get("full_name") else provider
        output["financial_periods"] = collect_periods(batch, market, today, include_hk_reports=True)
        periods = output["financial_periods"]
        if periods:
            latest = periods[0]
            # Keep dated statement ratios separate from the vendor's rolling QoQ indicators.
            ratios = dict(output["fundamental"])
            fields = dict(ratios.get("field_metadata") or {})
            for key, field in (("revenue_growth", "revenue_yoy_pct"), ("profit_margin", "net_margin_pct")):
                if latest.get(field) is not None:
                    ratios[key] = latest[field]
                    fields[key] = {k: latest[k] for k in ("source", "source_url", "period_start",
                                                          "period_type", "period_end") if k in latest}
                    fields[key].update(unit="percent", derived_from=field)
            if fields:
                output["fundamental"] = {**ratios, "field_metadata": fields}
        if not any(row.get("period_type") == "annual" and row.get("total_revenue") is not None for row in periods):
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


def _optional(fn, *args):
    try:
        return fn(*args)
    except Exception as exc:
        logging.warning("Optional research %s unavailable (%s)", fn.__name__, type(exc).__name__)
        return None


def _hiring(market, symbol, sources):
    from .equity_store import hiring_history
    from .hiring import collect_hiring, with_trend

    current, meta = collect_hiring(market, symbol, sources)
    if current:
        history = _optional(hiring_history, market, symbol, current["as_of"]) or []
        current = with_trend(current, history)
    return current, meta


def _company_events(output, batch, today, zone):
    from .capital_events import capital_events, collect_director_interests
    from .supply_chain import hk_supply_notice

    docs = output.get("sec_filings") or output.get("hkex_announcements") or []
    if output["market"] == "HKStock":
        interests = _optional(collect_director_interests, batch, today)
        if interests:
            output = {**output, "director_interests": interests}
        if not any(row.get("supply_passages") for row in docs):
            docs = [*docs, *(_optional(hk_supply_notice, batch, today, zone) or [])]
    return _optional(capital_events, output), docs


def _issuer_headlines(batch, market, subject, aliases):
    from app.data_providers import asset_events

    def fetch(focus=None):
        return asset_events.fetch_news_rss(market, batch.symbol, subject, aliases=aliases, focus=focus)

    rows = batch.fetch("news", "rss", fetch, 300) or []
    feeds = {"news": batch.provenance["news"]}
    if feeds["news"]["status"] not in {"available", "empty"} and not rows:
        return rows, feeds
    # A busy issuer can fill the weekly feed with old stories. For thinly
    # covered HK listings, also check mainland headlines under the Chinese name.
    if len(rows) >= 10:
        focus = "day"
    elif market == "HKStock" and any(value and not value.isascii() for value in (subject, *aliases)):
        focus = "mainland"
    else:
        return rows, feeds
    dataset = "news_" + focus
    more, meta = _optional(batch.sources.read, "rss", (dataset, batch.symbol), 300, lambda: fetch(focus)) or (
        None, {"status": "failed"})
    feeds[dataset] = {**meta, "provider": "rss"}
    return [*(more or []), *rows], feeds


def collect_equity(market, symbol, sources):
    from .supply_chain import supply_chain

    symbol = canonical(market, symbol)
    hk = market == "HKStock"
    zone = ZoneInfo("Asia/Hong_Kong" if hk else "America/New_York")
    now = utc()
    today = now.astimezone(zone).date()
    prices, filings = _Batch(symbol, sources), _Batch(symbol, sources)
    # Overlap independent providers for one instrument without increasing any provider's budget.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="disclosures") as worker:
        disclosures = worker.submit(_disclosures, filings, market, today, zone)
        hiring = worker.submit(_optional, _hiring, market, symbol, sources)
        output, missing = _market_snapshot(prices, market, now, zone)
        quote_name = output["company"].get("quote_name") or output["company"].get("name")
        output.update(disclosures.result())
        jobs, jobs_meta = hiring.result() or (None, {"status": "failed"})
        if jobs:
            output["hiring"] = jobs
        if jobs_meta and jobs_meta.get("status") != "unsupported":
            prices.provenance["hiring"] = {"provider": "hiring", **jobs_meta}

    gaps = prices.gaps
    gaps.extend(filings.gaps)
    provenance = prices.provenance
    provenance.update(filings.provenance)
    output["macro_series"] = prices.fetch("us_macro", "bls", _bls, 86400, True) or []
    if len(output["macro_series"]) < 2:
        gaps.append("us_macro")
    company = output["company"]
    subject = company.get("name") or quote_name or ""
    aliases = (quote_name, company.get("listing_name"), company.get("english_name"))
    extra = _Batch(symbol, sources)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="news") as worker:
        events = worker.submit(_optional, _company_events, output, extra, today, zone)
        pending = worker.submit(sources.read, "rss", ("news_snippets", symbol), 300, lambda: fetch_news_snippets(
            market, symbol, subject, aliases=aliases))
        rows, feeds = _issuer_headlines(prices, market, subject, aliases)
        snippets, meta = pending.result()
        if not _events([*(rows or []), *(snippets or [])], utc(), 7, zone=zone):
            from app.data_providers.asset_events import fetch_issuer_news
            more, extra_meta = _optional(sources.read, "eastmoney", ("issuer_news", symbol), 300, lambda:
                                         fetch_issuer_news(market, symbol, subject, aliases=aliases)) or (
                None, {"status": "failed"})
            feeds["issuer_news"] = {**extra_meta, "provider": "eastmoney"}
            rows = [*rows, *(more or [])]
        if not hk and not snippets and allowed("SOURCES", "yahoo"):
            more, feed = _optional(sources.read, "rss", ("finance_news", symbol), 300, lambda:
                                   fetch_news_snippets(market, symbol, subject, aliases=aliases, finance=True)) or (
                None, {"status": "failed"})
            feeds["finance_news"] = {**feed, "provider": "yahoo"}
            snippets = more or []
        leads, supply_meta = _optional(sources.read, "rss", ("supply_news", symbol), 21600, lambda: fetch_news_snippets(
            market, symbol, subject, aliases=aliases, supply=True)) or (None, {"status": "failed"})
        capital, docs = events.result() or (None, [])
    provenance["news_snippets"] = {**meta, "provider": "rss"}
    news_time = utc()
    candidates = _events([*(snippets or []), *(rows or [])], news_time, 7, zone=zone)
    bars = completed_tail({"kline": output.get("kline"), "research_evidence": {"missing_sessions": missing}})
    output["news"] = rank_events(candidates, market, bars, news_time)
    provenance["supply_news"] = {**supply_meta, "provider": "rss"}
    related = _events([*(leads or []), *candidates], utc(), 45, zone=zone)
    if extra.provenance:
        output["_meta"]["optional_sources"] = extra.provenance
    if capital:
        output["capital_events"] = capital
    if chain := _optional(supply_chain, docs, related, zone):
        output["supply_chain"] = chain
    if output["news"] and "news" in gaps:
        gaps.remove("news")
    if not output["news"]:
        gaps.append("news")
    availability = {"news": output["news"], "macro": output["macro_series"] or output["macro"]}
    output["_meta"]["failed_items"] = [name for name, value in availability.items() if not value]
    feeds["news_snippets"] = provenance["news_snippets"]
    incomplete = any(feed["status"] in {"failed", "cooldown", "budget"} for feed in feeds.values())
    if output["news"]:
        status = "available" if any(row.get("summary") for row in output["news"]) else "headline_only"
    elif incomplete:
        status = "fetch_failed"
    elif any(feed["status"] in ("empty", "available") for feed in feeds.values()):
        status = "checked_empty"
    elif all(feed["status"] == "disabled" for feed in feeds.values()):
        status = "not_checked"
    else:
        status = "fetch_failed"
    output["_meta"]["news_collection"] = {
        "refresh_incomplete": incomplete,
        "status": status, "providers": feeds, "news_window_days": 7,
        "latest_published_at": max((row["datetime"] for row in output["news"] if row.get("datetime")), default=None),
    }
    stamp = utc().isoformat()
    output["collected_at"] = stamp
    output["research_evidence"] = {
        "status": "ready" if output.get("price") and not output["price"]["stale"] else "partial",
        "version": 1, "as_of": stamp, "sources": provenance, "gaps": sorted(set(gaps)), "missing_sessions": missing,
        "currency": "HKD" if hk else "USD", "timezone": str(zone), "instrument_id": market + ":" + symbol,
    }
    output["research_evidence"]["id"] = digest(output)
    return output
