"""Daily volatility samples in the isolated research store, never in trading state."""

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from .option_metrics import session_day, with_iv_history

SCHEMA = """
CREATE TABLE IF NOT EXISTS option_iv_daily (
    market text NOT NULL, symbol text NOT NULL, provider text NOT NULL,
    session_day date NOT NULL, observed_at timestamptz NOT NULL, iv30 double precision NOT NULL,
    PRIMARY KEY (market, symbol, provider, session_day)
);
CREATE TABLE IF NOT EXISTS option_followups (
    market text NOT NULL, symbol text NOT NULL, due timestamptz NOT NULL, tracked_until timestamptz NOT NULL,
    PRIMARY KEY (market, symbol)
);
CREATE INDEX IF NOT EXISTS option_followup_due ON option_followups(due);
"""


def claim_due(cur):
    # These optional refreshes only run when the interactive queue is empty.
    cur.execute("""WITH candidate AS (
                   SELECT market,symbol FROM option_followups
                   WHERE due<=now() AND tracked_until>now()
                   ORDER BY due LIMIT 1 FOR UPDATE SKIP LOCKED)
                   UPDATE option_followups o SET due=now()+interval '2 hours'
                   FROM candidate WHERE (o.market,o.symbol)=(candidate.market,candidate.symbol)
                   RETURNING o.market,o.symbol""")
    job = cur.fetchone()
    return (*job, None) if job else None


def next_sample(market, now):
    zone, clock = {"USStock": ("America/New_York", time(17)), "HKStock": ("Asia/Hong_Kong", time(19)),
                   "Crypto": ("UTC", time(23, 45))}[market]
    local = now.astimezone(ZoneInfo(zone))
    due = datetime.combine(local.date(), clock, local.tzinfo)
    if due <= local:
        due += timedelta(days=1)
    while market != "Crypto" and due.weekday() >= 5:
        due += timedelta(days=1)
    return due.astimezone(timezone.utc)


def record(cur, market, symbol, summary, now, *, followup=False):
    due = next_sample(market, now)
    if followup:
        cur.execute("UPDATE option_followups SET due=%s WHERE market=%s AND symbol=%s", (due, market, symbol))
    elif summary:
        cur.execute("""INSERT INTO option_followups(market,symbol,due,tracked_until)
                       VALUES(%s,%s,%s,now()+interval '30 days')
                       ON CONFLICT(market,symbol) DO UPDATE SET tracked_until=excluded.tracked_until""",
                    (market, symbol, due))
    if not summary.get("iv_30d_pct"):
        return summary
    key = (market, symbol, summary["source"], session_day(market, summary))
    cur.execute("""INSERT INTO option_iv_daily(market,symbol,provider,session_day,observed_at,iv30)
                   VALUES(%s,%s,%s,%s,%s,%s)
                   ON CONFLICT(market,symbol,provider,session_day) DO UPDATE
                   SET observed_at=excluded.observed_at, iv30=excluded.iv30
                   WHERE option_iv_daily.observed_at<excluded.observed_at""",
                (*key, summary["as_of"], summary["iv_30d_pct"]))
    cur.execute("""SELECT iv30 FROM option_iv_daily WHERE market=%s AND symbol=%s AND provider=%s
                   AND session_day<%s AND session_day>=%s""", (*key, key[-1] - timedelta(days=365)))
    return with_iv_history(summary, [r[0] for r in cur.fetchall()])
