"""Bounded, attributable asset news and issuer disclosures, independent of LLMs."""
from __future__ import annotations

import html
import io
import json
import re
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import requests

from app.data_providers import get_cached, set_cached


def clean_text(value) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", str(value or "")))).strip()


def published_at(value, local_timezone="UTC") -> str:
    if not value:
        return ""
    try:
        if isinstance(value, (int, float)):
            date = datetime.fromtimestamp(value / 1000 if value > 1e11 else value, timezone.utc)
        else:
            try:
                date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            except ValueError:
                date = parsedate_to_datetime(str(value))
        if date.tzinfo is None:
            date = date.replace(tzinfo=ZoneInfo(local_timezone))
        return date.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, TypeError, OverflowError, OSError):
        return ""


def asset_terms(market, symbol, name="", *, aliases=()) -> list[str]:
    base = str(symbol).split("/")[0].split("@")[0]
    names = [clean_text(value) for value in (name, *aliases)
             if value and value != symbol and not str(value).isdecimal()]
    if market in {"CNStock", "HKStock"}:
        code = "".join(c for c in base.split(".")[0] if c.isdigit())
        for value in names.copy():
            short = re.sub(r"(?:股份)?有限公司$|[-－](?:SW|W|S|B|H|R)$", "", value).strip()
            suffix = re.search(r"[, ](?:holdings? )?(?:inc\.?|limited|ltd\.?)$", short, re.I)
            if suffix:
                short = short[:suffix.start()].rstrip(", ")
            brand = re.sub(r"(?:控股|集团|集團)$", "", short)
            names.extend(term for term in (short, brand) if len(term) >= 3)
        # An unqualified number like "700" is usually not a ticker.
        if market == "HKStock" and code:
            names.extend([code.zfill(5), code.zfill(5) + ".HK", code.lstrip("0") + ".HK"])
        else:
            names.append(code)
    else:
        names.append(base)
        if market == "USStock":
            for value in names.copy():
                suffix = re.search(r"[, ](?:inc\.?|incorporated|corporation|corp\.?|limited|ltd\.?|plc)$", value, re.I)
                if not suffix:
                    continue
                short_name = value[:suffix.start()].rstrip(", ")
                if len(short_name) >= 4:
                    names.append(short_name)
        if market == "Crypto":
            names.append({"BTC": "Bitcoin", "ETH": "Ethereum"}.get(base.upper(), ""))
    return list(dict.fromkeys(term for term in names if term))


def attributable(text, terms) -> bool:
    text = clean_text(text).casefold()
    return any(re.search(r"(?<![\w])" + re.escape(term.casefold()) + r"(?![\w])", text)
               if term.isascii() else term.casefold() in text for term in terms)


def _item(title, date, url, source, *, summary="", kind="news", depth="headline"):
    return {"headline": clean_text(title), "datetime": date, "url": url,
            "source": source, "summary": clean_text(summary)[:6000],
            "asset_relevance": "direct", "event_kind": kind, "evidence_depth": depth,
            "sentiment": "unknown"}


def fetch_news_rss(market, symbol, name, *, aliases=(), http=requests, timeout=6, focus=None):
    terms = asset_terms(market, symbol, name, aliases=aliases)
    subject = name or ({"BTC": "Bitcoin", "ETH": "Ethereum"}.get(symbol.split("/")[0], symbol))
    # Search in the issuer's language; instrument codes alone attract quote/SEO pages.
    edition = market
    query = f'"{subject}" when:7d'
    if market in {"HKStock", "USStock", "CNStock"}:
        names = sorted((term for term in terms if not term.isdecimal() and term != symbol
                        and not term.upper().endswith(".HK")), key=len)
        code = next((term for term in terms if term.isdecimal()), "")
        ticker = (code + ".HK" if market == "HKStock" else code) if code else symbol
        variants = [*names[:3], name, next((s for s in names if s.isascii()), ""), ticker]
        if focus == "day":
            variants = [*names[:1], ticker]
        phrases = [s.replace('"', ' ')[:80] for s in dict.fromkeys(variants) if s]
        if phrases:
            days = 1 if focus == "day" else 7
            query = "(" + " OR ".join(f'"{term}"' for term in phrases) + f") when:{days}d"
        if focus == "mainland" and market == "HKStock":
            # Issuers can also be publishers. Match their name in the headline.
            brand = next((s for s in names if re.search(r"[\u3400-\u9fff]", s)), "")
            if not brand:
                return []
            query = 'intitle:"' + brand.replace('"', ' ')[:80] + '" when:7d'
            edition = "CNStock"
    locale = {"CNStock": ("zh-CN", "CN", "CN:zh-Hans"),
              "HKStock": ("zh-HK", "HK", "HK:zh-Hant")}.get(edition, ("en-US", "US", "US:en"))
    response = http.get("https://news.google.com/rss/search", params={
        "q": query, "hl": locale[0], "gl": locale[1], "ceid": locale[2],
    }, timeout=timeout, allow_redirects=False)
    response.raise_for_status()
    if len(response.content) > 2_000_000 or b"<!DOCTYPE" in response.content.upper():
        raise ValueError("Unsupported news feed")
    root = ElementTree.fromstring(response.content)
    if root.find("channel") is None:
        raise ValueError("Not an RSS news response")
    rows = []
    # Feed order is not chronological. Breaking stories can be in the last items.
    for node in root.findall("./channel/item")[:100]:
        title = node.findtext("title") or ""
        publisher = node.findtext("source") or "Google News RSS"
        if not attributable(title.removesuffix(" - " + publisher), terms):
            continue
        if re.search(r"stock price,|stock price forecast|should you buy|price prediction|quote and history|live price,|price history|\$[A-Z]+.*(?:stake|stock bought|stock purchased|holdings|shares sold)|(?:LLC|Inc\.) (?:acquires|sells) [\d,]+ shares", title, re.I):
            continue
        rows.append(_item(title, published_at(node.findtext("pubDate")), node.findtext("link"), publisher))
    return rows


def fetch_issuer_news(market, symbol, name, *, aliases=(), http=requests, timeout=6):
    """Use only attributed headlines from the publisher search, never execute JSONP."""
    terms = asset_terms(market, symbol, name, aliases=aliases)
    brands = [term for term in terms if re.search(r"[\u3400-\u9fff]", term) and len(term) >= 3]
    keyword = min(brands, key=len, default=symbol.split(".")[0])
    query = {"uid": "", "keyword": keyword[:80], "type": ["cmsArticleWebOld"], "client": "web",
             "clientVersion": "curr", "clientType": "web", "param": {"cmsArticleWebOld": {
                 "searchScope": "title", "sort": "time", "pageIndex": 1, "pageSize": 30,
                 "preTag": "", "postTag": ""}}}
    response = http.get("https://search-api-web.eastmoney.com/search/jsonp", params={
        "cb": "cb", "param": json.dumps(query, ensure_ascii=False),
    }, headers={"Referer": "https://so.eastmoney.com/", "User-Agent": "Mozilla/5.0"},
        timeout=timeout, allow_redirects=False)
    response.raise_for_status()
    if len(response.content) > 2_000_000:
        raise ValueError("Oversized news response")
    body = response.content.decode("utf-8").strip().removesuffix(";")
    if not body.startswith("cb(") or not body.endswith(")"):
        raise ValueError("Invalid news response")
    rows = []
    for item in json.loads(body[3:-1])["result"]["cmsArticleWebOld"][:30]:
        title = clean_text(item.get("title"))
        if re.search(r"传出重大信号|重磅突发|传来大消息|突传大消息", title):
            continue
        url = item.get("url") or ""
        if not re.fullmatch(r"https://[a-z0-9-]+\.eastmoney\.com/a/\d+\.html", url):
            continue
        if not attributable(title, brands or [t for t in terms if not t.isdecimal() and len(t) >= 3]):
            continue
        rows.append(_item(title, published_at(item.get("date"), "Asia/Shanghai"), url,
                          item.get("mediaName") or "Eastmoney"))
    return rows


def fetch_disclosures(market, symbol, *, http=requests, timeout=6, now=None):
    now = now or datetime.now(timezone.utc)
    code = "".join(c for c in symbol.split(".")[0] if c.isdigit())
    code = code.zfill(5 if market == "HKStock" else 6)
    response = http.post("https://www.cninfo.com.cn/new/hisAnnouncement/query", data={
        "pageNum": 1, "pageSize": 20, "column": "hke" if market == "HKStock" else "szse",
        "tabName": "fulltext", "stock": "", "searchkey": code, "isHLtitle": "false",
        "seDate": f"{(now - timedelta(days=30)):%Y-%m-%d}~{now:%Y-%m-%d}",
    }, timeout=timeout)
    response.raise_for_status()
    payload = response.json()
    if "totalAnnouncement" not in payload:
        raise ValueError("Invalid disclosure response")
    rows = []
    for item in payload.get("announcements") or []:
        if str(item.get("secCode") or "").zfill(len(code)) != code:
            continue
        path = str(item.get("adjunctUrl") or "")
        if not re.fullmatch(r"finalpage/\d{4}-\d{2}-\d{2}/\d+\.PDF", path, re.I):
            continue
        rows.append(_item(item.get("announcementTitle"), published_at(item.get("announcementTime")),
                          "https://static.cninfo.com.cn/" + path, "CNINFO", kind="issuer_disclosure"))
    return rows


_HKEX_PDF = re.compile(
    r"https://www1\.hkexnews\.hk/listedco/listconews/(?:sehk|gem)/[0-9]{4}/[0-9]{4}/[0-9]{10,20}(?:_c)?\.pdf",
    re.ASCII | re.I,
)
_CNINFO_PDF = re.compile(
    r"https://static\.cninfo\.com\.cn/finalpage/[0-9]{4}-[0-9]{2}-[0-9]{2}/[0-9]+\.PDF", re.ASCII | re.I,
)
_PDF_BYTES = 5_000_000


def is_disclosure_url(url: str) -> bool:
    return isinstance(url, str) and bool(_HKEX_PDF.fullmatch(url) or _CNINFO_PDF.fullmatch(url))


def read_disclosure(item, *, http=requests, timeout=5, include_operations=False):
    """Read a bounded excerpt from the fixed disclosure host, never arbitrary URLs."""
    pattern = _HKEX_PDF if item.get("source") == "HKEX" else _CNINFO_PDF
    if not pattern.fullmatch(item["url"]):
        raise ValueError("Unsupported disclosure URL")
    deadline = monotonic() + timeout
    with http.get(item["url"], timeout=min(5, timeout), stream=True, allow_redirects=False) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Disclosure redirect is not allowed")
        chunks, size = [], 0
        for chunk in response.iter_content(8192):
            if monotonic() >= deadline:
                raise TimeoutError("Disclosure download budget exceeded")
            size += len(chunk)
            if size > _PDF_BYTES:
                raise ValueError("Disclosure exceeds size limit")
            chunks.append(chunk)
    if monotonic() >= deadline:
        raise TimeoutError("Disclosure download budget exceeded")
    return {**item, **_disclosure_excerpt(b"".join(chunks), deadline, include_operations=include_operations)}


def extract_disclosure_text(body: bytes, *, timeout: float = 5) -> str:
    """Extract an already fetched, verified disclosure under the same limits as read_disclosure."""
    return _disclosure_excerpt(body, monotonic() + timeout)["summary"]


def _disclosure_excerpt(body, deadline, *, include_operations=False):
    from pypdf import PdfReader
    from app.research.disclosure_pdf import prepare_page

    if len(body) > _PDF_BYTES:
        raise ValueError("Disclosure exceeds size limit")
    if monotonic() >= deadline:
        raise TimeoutError("Disclosure parsing budget exceeded")
    document = PdfReader(io.BytesIO(body))
    pages = len(document.pages)
    text, count = "", 0
    while count < min(6, pages) and len(text) < 6000:
        if monotonic() >= deadline:
            raise TimeoutError("Disclosure parsing budget exceeded")
        page = document.pages[count]
        try:
            readable = prepare_page(page)
        except (AttributeError, TypeError, KeyError, IndexError):
            readable = False
        if not readable:
            if not text:
                raise ValueError("Disclosure font encoding is not readable")
            break
        text = (text + " " + clean_text(page.extract_text())).strip()
        count += 1
    if monotonic() >= deadline:
        raise TimeoutError("Disclosure parsing budget exceeded")
    if len(text) < 80:
        raise ValueError("No usable disclosure text")
    letters = [char for char in text if char.isalpha()]
    unexpected = sum(not (char.isascii() or '\u3400' <= char <= '\u9fff' or '\uf900' <= char <= '\ufaff') for char in letters)
    if unexpected > max(5, len(letters) * 0.05):
        raise ValueError("Disclosure font encoding is not readable")
    result = {"summary": text[:6000], "evidence_depth": "document_excerpt",
              "excerpt_pages": count, "document_pages": pages, "excerpt_truncated": True}
    if include_operations:
        from app.research.supply_chain import operating_passages

        extra = operating_passages(document, count, text, deadline)
        if extra:
            result["supply_passages"] = extra
    return result


def collect_asset_events(market, symbol, name=""):
    """Use existing cache infrastructure; failures have a short retry TTL."""
    cache_key = f"asset_events:v3:{market}:{symbol}:{name}"
    cached = get_cached(cache_key)
    if cached is not None:
        return cached
    started = monotonic()
    now = datetime.now(timezone.utc)
    jobs = {"news_rss": lambda: fetch_news_rss(market, symbol, name)}
    if market in {"CNStock", "HKStock"}:
        jobs["cninfo_disclosures"] = lambda: fetch_disclosures(market, symbol, now=now)
    pool = ThreadPoolExecutor(max_workers=len(jobs), thread_name_prefix="asset-events")
    futures = {pool.submit(fn): key for key, fn in jobs.items()}
    done, pending = wait(futures, timeout=9)
    rows, providers = [], {}
    for future in done:
        key = futures[future]
        try:
            items = future.result()
            rows.extend(items)
            providers[key] = {"status": "available" if items else "checked_empty", "count": len(items)}
        except Exception as exc:
            # Status codes/types are safe to expose; upstream responses may contain secrets.
            providers[key] = {"status": "fetch_failed", "error": type(exc).__name__}
    for future in pending:
        future.cancel()
        providers[futures[future]] = {"status": "fetch_failed", "error": "timeout"}
    pool.shutdown(wait=False, cancel_futures=True)
    valid, seen = [], set()
    for row in sorted(rows, key=lambda x: x.get("datetime") or "", reverse=True):
        stamp = published_at(row.get("datetime"))
        if not stamp:
            continue
        date = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        days = 30 if row["event_kind"] == "issuer_disclosure" else 7
        if not now - timedelta(days=days) <= date <= now:
            continue
        identity = clean_text(row["headline"]).casefold()
        if identity in seen:
            continue
        seen.add(identity)
        valid.append(row)
    disclosures = [row for row in valid if row["event_kind"] == "issuer_disclosure"][:8]
    for index, row in enumerate(disclosures[:2]):
        remaining = 16 - (monotonic() - started)
        if remaining < 1:
            break
        try:
            disclosures[index] = read_disclosure(row, timeout=min(5, remaining))
        except Exception as exc:
            providers.setdefault("disclosure_text", {"status": "fetch_failed", "error": type(exc).__name__})
    news = [row for row in valid if row["event_kind"] != "issuer_disclosure"][:10]
    news = (disclosures[:2] + news)[:12]
    succeeded = any(p["status"] != "fetch_failed" for p in providers.values())
    status = "available" if news else "checked_empty" if succeeded else "fetch_failed"
    result = {"news": news, "disclosures": disclosures,
              "collection": {"status": status, "providers": providers,
                             "news_window_days": 7, "disclosure_window_days": 30,
                             "checked_at": now.isoformat().replace("+00:00", "Z")}}
    set_cached(cache_key, result, 600 if succeeded else 60)
    return result
