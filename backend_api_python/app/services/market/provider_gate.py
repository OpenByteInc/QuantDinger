"""Cross-worker admission control for bulk public-data requests."""
from app.services.fundamental_sync import query


def acquire_batch():
    """One bounded bulk batch across maintenance workers; recover after death."""
    import uuid
    token = uuid.uuid4().hex
    row = query('''INSERT INTO qd_market_provider_gates(provider,next_at,lease_token,lease_until)
        VALUES('equity_bulk',NOW(),%s,NOW()+INTERVAL '4 minutes')
        ON CONFLICT(provider) DO UPDATE SET lease_token=EXCLUDED.lease_token,lease_until=EXCLUDED.lease_until
        WHERE qd_market_provider_gates.next_at<=NOW()
          AND (qd_market_provider_gates.lease_until IS NULL OR qd_market_provider_gates.lease_until<NOW())
        RETURNING provider''', (token,))
    return token if row else None


def release_batch(token):
    query("UPDATE qd_market_provider_gates SET lease_token=NULL,lease_until=NULL WHERE provider='equity_bulk' AND lease_token=%s", (token,))


def admit(provider='equity_bulk'):
    return bool(query('''INSERT INTO qd_market_provider_gates(provider,next_at)
        VALUES(%s,NOW()+INTERVAL '5 seconds') ON CONFLICT(provider) DO UPDATE
        SET next_at=EXCLUDED.next_at WHERE qd_market_provider_gates.next_at<=NOW() RETURNING provider''', (provider,)))


def defer(provider='equity_bulk'):
    query('''INSERT INTO qd_market_provider_gates(provider,next_at) VALUES(%s,NOW()+INTERVAL '5 minutes')
        ON CONFLICT(provider) DO UPDATE SET next_at=GREATEST(qd_market_provider_gates.next_at,EXCLUDED.next_at)''', (provider,))
