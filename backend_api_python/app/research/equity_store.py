"""Dedicated research database. Never resolve the application DATABASE_URL."""

import os
import secrets
import select
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

import psycopg2
from psycopg2.extras import Json

from .equity_context import allowed, canonical, utc
from .equity_secrets import credential
from .option_history import SCHEMA as OPTION_SCHEMA

_SCHEMA = """
CREATE TABLE IF NOT EXISTS evidence (
    market text NOT NULL, symbol text NOT NULL, snapshot_id text PRIMARY KEY,
    available_at timestamptz NOT NULL DEFAULT clock_timestamp(), payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_lookup ON evidence(market, symbol, available_at DESC);
CREATE TABLE IF NOT EXISTS requests (
    market text NOT NULL, symbol text NOT NULL, due timestamptz NOT NULL DEFAULT now(),
    active_until timestamptz NOT NULL, lease text, failures int NOT NULL DEFAULT 0,
    PRIMARY KEY (market, symbol)
);
CREATE OR REPLACE FUNCTION request_refresh(m text, s text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(482309);
    DELETE FROM requests WHERE active_until < now() AND due < now();
    UPDATE requests SET active_until=now()+interval '30 minutes'
        WHERE market=m AND symbol=s;
    IF NOT FOUND AND (SELECT count(*) FROM requests) < 100 THEN
        INSERT INTO requests(market,symbol,active_until) VALUES(m,s,now()+interval '30 minutes');
        PERFORM pg_notify('equity_refresh', '');
    END IF;
END $$;
REVOKE ALL ON FUNCTION request_refresh(text,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION request_refresh(text,text) TO research_reader;
GRANT SELECT ON evidence TO research_reader;
"""


def _connect(reader=False):
    user = "research_reader" if reader else "research_writer"
    password = credential("RESEARCH_READ_PASSWORD" if reader else "RESEARCH_DB_PASSWORD")
    if not password:
        raise psycopg2.OperationalError("Missing research database credential")
    return psycopg2.connect(host=os.getenv("RESEARCH_DB_HOST", "research-db"),
                            port=int(os.getenv("RESEARCH_DB_PORT", "5432")),
                            dbname="equity_research", user=user, password=password,
                            connect_timeout=2, options="-c statement_timeout=2000 -c lock_timeout=500")


@contextmanager
def cursor(reader=False):
    conn = _connect(reader)
    try:
        with conn, conn.cursor() as cur:
            yield cur
    finally:
        conn.close()


def initialize():
    reader_password = credential("RESEARCH_READ_PASSWORD")
    if not reader_password:
        raise RuntimeError("Missing research reader credential")
    with cursor() as cur:
        cur.execute("SELECT 1 FROM pg_roles WHERE rolname='research_reader'")
        if not cur.fetchone():
            cur.execute("CREATE ROLE research_reader LOGIN")
        cur.execute("ALTER ROLE research_reader PASSWORD %s", (reader_password,))
        cur.execute(_SCHEMA)
        cur.execute(OPTION_SCHEMA)


def hiring_history(market, symbol, observed_at):
    """Use bounded index lookups. Repeated refreshes of the same board are one observation."""
    with cursor() as cur:
        cur.execute("""
            SELECT sample.board FROM (VALUES (1), (7), (30)) AS offsets(days)
            CROSS JOIN LATERAL (
                SELECT payload->'hiring' AS board FROM evidence
                WHERE market=%s AND symbol=%s
                  AND payload ? 'hiring'
                  AND available_at < date_trunc('day', %s::timestamptz, 'UTC')
                                      - (offsets.days - 1) * interval '1 day'
                  AND available_at >= %s::timestamptz - interval '45 days'
                ORDER BY available_at DESC LIMIT 1
            ) AS sample
        """, (market, symbol, observed_at, observed_at))
        return [row[0] for row in cur.fetchall() if row[0]]


def headlines(market, symbols):
    """Read the latest recent snapshot per stock without scheduling bulk refreshes."""
    if (market not in ("HKStock", "USStock") or not allowed("MARKETS", market)
            or not isinstance(symbols, list) or not 1 <= len(symbols) <= 1200
            or not all(isinstance(s, str) and canonical(market, s) == s for s in symbols)):
        raise ValueError("invalid_universe")
    with cursor(reader=True) as cur:
        cur.execute("""
            SELECT sym, e.available_at, e.payload->'news'->0, COALESCE(
                e.payload->'sec_filings'->0, e.payload->'hkex_announcements'->0)
            FROM unnest(%s::text[]) sym CROSS JOIN LATERAL (
                SELECT available_at,payload FROM evidence
                WHERE market=%s AND symbol=sym AND available_at BETWEEN NOW()-INTERVAL '48 hours' AND NOW()
                ORDER BY available_at DESC LIMIT 1
            ) e
        """, (sorted(set(symbols)), market))
        rows = cur.fetchall()
    items = []
    for symbol, stamp, news, filing in rows:
        for kind, event in (("news", news), ("filing", filing)):
            if not isinstance(event, dict) or not event.get("headline"):
                continue
            date = str(event.get("datetime") or event.get("filing_date") or "")[:10]
            if not (stamp.date() - timedelta(days=7)).isoformat() <= date <= stamp.date().isoformat():
                continue
            items.append([symbol, date, kind, str(event["headline"])[:140]])
    return {"coverage": len(rows), "items": sorted(items, key=lambda x: x[1], reverse=True)[:60]}


def query(market, symbol, as_of=None, snapshot_id=None, cached_only=None):
    symbol = canonical(market, symbol)
    if not allowed("MARKETS", market):
        return {"status": "disabled"}
    cutoff = datetime.fromisoformat(as_of.replace("Z", "+00:00")) if as_of else utc()
    if cutoff.tzinfo is None or cutoff > utc():
        raise ValueError("Invalid cutoff")
    with cursor(reader=True) as cur:
        if not as_of and not snapshot_id and not cached_only:
            cur.execute("SELECT request_refresh(%s,%s)", (market, symbol))
        cur.execute("""SELECT payload, available_at FROM evidence
                       WHERE market=%s AND symbol=%s AND available_at<=%s
                         AND (%s IS NULL OR snapshot_id=%s)
                       ORDER BY available_at DESC LIMIT 1""",
                    (market, symbol, cutoff, snapshot_id, snapshot_id))
        result = cur.fetchone()
    if not result:
        return {"status": "unavailable" if as_of or snapshot_id else "pending"}
    payload, available = result
    summary = payload["research_evidence"]
    summary["available_at"] = available.astimezone(timezone.utc).isoformat()
    if not as_of and (utc() - available).total_seconds() > 1200:
        summary["status"] = "stale"
    return {"status": summary["status"], "data": payload}


def jobs(idle_claim=None):
    """Listen before claiming. Timed refreshes and missed notifications still use durable due times."""
    conn = _connect()
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("LISTEN equity_refresh")
            while True:
                conn.notifies.clear()
                job = _claim(cur) or (idle_claim(cur) if idle_claim else None)
                if job:
                    yield job
                    continue
                cur.execute("""SELECT EXTRACT(EPOCH FROM min(due) - now())
                               FROM requests WHERE active_until>now()""")
                delay = cur.fetchone()[0]
                timeout = 60 if delay is None else min(60, max(0.25, float(delay)))
                if not conn.notifies and select.select([conn], [], [], timeout)[0]:
                    conn.poll()
    finally:
        conn.close()


def _claim(cur):
    cur.execute("""WITH job AS (
                    SELECT market,symbol FROM requests WHERE active_until>now() AND due<=now()
                    ORDER BY due LIMIT 1 FOR UPDATE SKIP LOCKED)
                   UPDATE requests r SET lease=%s, due=now()+interval '4 minutes'
                   FROM job WHERE (r.market,r.symbol)=(job.market,job.symbol)
                   RETURNING r.market,r.symbol,r.lease""", (secrets.token_hex(16),))
    return cur.fetchone()


def budget_retry_at(payload):
    sources = (payload or {}).get("research_evidence", {}).get("sources", {})
    required = {"quote", "daily", "filings", "financials", "fundamental", "disclosures"}
    return max((item["retry_at"] for name, item in sources.items()
                if name in required and item["status"] == "budget" and item.get("retry_at")), default=None)


def complete(job, payload):
    with cursor() as cur:
        # Release the job until quota returns. Never replace a snapshot with a locally throttled one.
        if deadline := budget_retry_at(payload):
            cur.execute("""UPDATE requests SET lease=NULL,
                           due=greatest(now()+interval '1 second', %s::timestamptz)
                           WHERE market=%s AND symbol=%s AND lease=%s""", (deadline, *job))
            return
        ok = bool(payload and payload["research_evidence"]["status"] == "ready")
        if ok:
            sources = payload["research_evidence"]["sources"]
            ok = not any(item["status"] in {"failed", "cooldown", "budget"}
                         or (name in ("filings", "disclosures") and item["status"] == "empty")
                         for name, item in sources.items() if name not in {"options", "hiring", "supply_news"})
        cur.execute("""UPDATE requests SET lease=NULL, failures=CASE WHEN %s THEN 0 ELSE failures+1 END,
                       due=now()+CASE WHEN %s THEN interval '10 minutes'
                       ELSE interval '1 minute' * least(10,1+failures) END
                       WHERE market=%s AND symbol=%s AND lease=%s""", (ok, ok, *job))
        if cur.rowcount and payload:
            if (payload["market"], payload["symbol"]) != job[:2]:
                raise ValueError("Mismatched job")
            cur.execute("""SELECT snapshot_id FROM evidence WHERE market=%s AND symbol=%s
                           ORDER BY available_at DESC LIMIT 1""", job[:2])
            previous = cur.fetchone()
            if previous:
                payload = {**payload, "previous_snapshot_id": previous[0]}
            cur.execute("""INSERT INTO evidence(market,symbol,snapshot_id,payload)
                           VALUES(%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                        (*job[:2], payload["research_evidence"]["id"], Json(payload)))
