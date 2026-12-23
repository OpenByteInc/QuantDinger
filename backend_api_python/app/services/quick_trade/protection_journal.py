"""Durable protection submission boundaries; uncertain writes are never replayed."""

import json

from app.utils.db import get_db_connection


def save_protection_metadata(trade_id, metadata):
    from app.services.live_trading.partner_attribution import redact_partner_attribution
    metadata = redact_partner_attribution({key: metadata[key] for key in (
        "native_protection", "native_protection_error", "protection_status", "protected_filled_qty",
    ) if key in metadata})
    if not trade_id:
        raise ValueError("quickTrade.protection.reviewRequired")
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """UPDATE qd_quick_trades
               SET raw_result = jsonb_set(COALESCE(raw_result, '{}'::jsonb),
                   '{_quick_trade}', COALESCE(raw_result->'_quick_trade', '{}'::jsonb) || %s::jsonb), error_msg = %s
               WHERE id = %s""",
            (json.dumps(metadata), str(metadata.get("native_protection_error") or ""), int(trade_id)),
        )
        db.commit()
        cur.close()


def claim_protection_submission(trade_id, previous_metadata, metadata):
    """Commit before sending: a lost acknowledgement requires explicit review."""
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """UPDATE qd_quick_trades
               SET raw_result = jsonb_set(COALESCE(raw_result, '{}'::jsonb),
                   '{_quick_trade}', %s::jsonb)
               WHERE id = %s
                 AND COALESCE(raw_result->'_quick_trade', '{}'::jsonb) = %s::jsonb
               RETURNING id""",
            (json.dumps(metadata), int(trade_id), json.dumps(previous_metadata)),
        )
        claimed = cur.fetchone() is not None
        db.commit()
        cur.close()
        return claimed
