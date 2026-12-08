"""Durable human approval gate for proposed trades.

This module records proposals and authenticated decisions only. It never
submits broker orders. A separate risk gate and trading worker must consume
approved proposals before any execution can be considered.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from app.utils.db import get_db_connection


class TradeApprovalError(ValueError):
    """A proposal or decision failed validation."""


def _canonical_json(value: Mapping[str, Any]) -> str:
    try:
        return json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise TradeApprovalError("Proposal snapshot must contain JSON-safe values.") from exc


def _row_value(row: Any, key: str, index: int) -> Any:
    if isinstance(row, Mapping):
        return row.get(key)
    return row[index]


def create_trade_approval_proposal(
    *,
    user_id: int,
    snapshot: Mapping[str, Any],
    idempotency_key: str,
    telegram_chat_id: int,
    telegram_user_id: int,
    expires_in_seconds: int = 180,
) -> dict[str, Any]:
    """Persist an immutable proposal and return a one-time callback secret.

    The caller must deliver callback_secret to the configured Telegram chat
    as opaque callback data. Do not log it or expose it in API responses.
    """
    if int(user_id) <= 0:
        raise TradeApprovalError("A valid application user is required.")
    if not isinstance(snapshot, Mapping) or not snapshot:
        raise TradeApprovalError("A non-empty proposal snapshot is required.")
    if not str(idempotency_key or "").strip() or len(idempotency_key) > 160:
        raise TradeApprovalError("A valid idempotency_key is required.")
    if int(telegram_chat_id) == 0 or int(telegram_user_id) <= 0:
        raise TradeApprovalError("Telegram chat and authorized user IDs are required.")
    if not 30 <= int(expires_in_seconds) <= 1800:
        raise TradeApprovalError("Proposal expiry must be between 30 and 1800 seconds.")

    snapshot_json = _canonical_json(snapshot)
    if len(snapshot_json.encode("utf-8")) > 32_768:
        raise TradeApprovalError("Proposal snapshot exceeds the 32 KiB limit.")

    proposal_key = str(uuid.uuid4())
    callback_secret = secrets.token_urlsafe(32)
    callback_hash = hashlib.sha256(callback_secret.encode("utf-8")).hexdigest()
    snapshot_hash = hashlib.sha256(snapshot_json.encode("utf-8")).hexdigest()
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=int(expires_in_seconds))

    with get_db_connection() as conn:
        cur = conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO qd_trade_approval_proposals (
                    proposal_key, user_id, status, snapshot_json,
                    snapshot_sha256, idempotency_key, callback_token_hash,
                    telegram_chat_id, telegram_user_id, expires_at
                )
                VALUES (%s, %s, 'pending_approval', %s::jsonb, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    proposal_key, int(user_id), snapshot_json, snapshot_hash,
                    idempotency_key.strip(), callback_hash, int(telegram_chat_id),
                    int(telegram_user_id), expires_at,
                ),
            )
            row = cur.fetchone()
            proposal_id = int(_row_value(row, "id", 0))
            cur.execute(
                """
                INSERT INTO qd_trade_approval_events
                    (proposal_id, event_type, actor_type, actor_id, event_json)
                VALUES (%s, 'proposal_created', 'system', 'trade_approval_service',
                        %s::jsonb)
                """,
                (proposal_id, json.dumps({
                    "proposal_key": proposal_key,
                    "snapshot_sha256": snapshot_hash,
                    "expires_at": expires_at.isoformat(),
                })),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()

    return {
        "proposal_id": proposal_id,
        "proposal_key": proposal_key,
        "status": "pending_approval",
        "expires_at": expires_at.isoformat(),
        "snapshot_sha256": snapshot_hash,
        "callback_secret": callback_secret,
    }


def decide_trade_approval_proposal(
    *,
    proposal_key: str,
    decision: str,
    callback_secret: str,
    telegram_chat_id: int,
    telegram_user_id: int,
) -> dict[str, Any]:
    """Atomically accept one authorized, unexpired Telegram decision.

    This function records approval/rejection only. It does not enqueue or
    execute a broker order.
    """
    decision = str(decision or "").strip().lower()
    if decision not in {"approved", "rejected"}:
        raise TradeApprovalError("Decision must be approved or rejected.")
    try:
        normalized_key = str(uuid.UUID(str(proposal_key)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise TradeApprovalError("Invalid proposal identifier.") from exc
    if not callback_secret or len(callback_secret) > 256:
        raise TradeApprovalError("Invalid callback credential.")

    supplied_hash = hashlib.sha256(callback_secret.encode("utf-8")).hexdigest()
    with get_db_connection() as conn:
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT id, status, callback_token_hash, telegram_chat_id,
                       telegram_user_id, expires_at
                FROM qd_trade_approval_proposals
                WHERE proposal_key = %s
                FOR UPDATE
                """,
                (normalized_key,),
            )
            row = cur.fetchone()
            if not row:
                raise TradeApprovalError("Proposal not found.")
            proposal_id = int(_row_value(row, "id", 0))
            status = str(_row_value(row, "status", 1) or "")
            expected_hash = str(_row_value(row, "callback_token_hash", 2) or "")
            expected_chat = int(_row_value(row, "telegram_chat_id", 3) or 0)
            expected_user = int(_row_value(row, "telegram_user_id", 4) or 0)
            expires_at = _row_value(row, "expires_at", 5)

            if not hmac.compare_digest(supplied_hash, expected_hash):
                raise TradeApprovalError("Invalid approval credential.")
            if int(telegram_chat_id) != expected_chat or int(telegram_user_id) != expected_user:
                raise TradeApprovalError("Telegram account is not authorized for this proposal.")
            if status != "pending_approval":
                raise TradeApprovalError("Proposal is no longer pending.")
            now = datetime.now(timezone.utc)
            if expires_at is None or expires_at <= now:
                cur.execute(
                    """
                    UPDATE qd_trade_approval_proposals
                    SET status = 'expired', updated_at = NOW()
                    WHERE id = %s AND status = 'pending_approval'
                    """,
                    (proposal_id,),
                )
                cur.execute(
                    """
                    INSERT INTO qd_trade_approval_events
                        (proposal_id, event_type, actor_type, actor_id, event_json)
                    VALUES (%s, 'proposal_expired', 'system', 'trade_approval_service',
                            '{}'::jsonb)
                    """,
                    (proposal_id,),
                )
                conn.commit()
                return {"proposal_id": proposal_id, "status": "expired"}

            cur.execute(
                """
                UPDATE qd_trade_approval_proposals
                SET status = %s, decided_at = NOW(), decision_user_id = %s,
                    decision_source = 'telegram', updated_at = NOW()
                WHERE id = %s AND status = 'pending_approval'
                RETURNING status
                """,
                (decision, int(telegram_user_id), proposal_id),
            )
            updated = cur.fetchone()
            if not updated:
                raise TradeApprovalError("Proposal decision was already processed.")
            cur.execute(
                """
                INSERT INTO qd_trade_approval_events
                    (proposal_id, event_type, actor_type, actor_id, event_json)
                VALUES (%s, %s, 'telegram', %s, %s::jsonb)
                """,
                (
                    proposal_id, decision, str(telegram_user_id),
                    json.dumps({"chat_id": int(telegram_chat_id)}),
                ),
            )
            conn.commit()
            return {"proposal_id": proposal_id, "status": decision}
        except Exception:
            # A committed expiry transition is intentionally preserved.
            if conn and getattr(conn, "closed", 1) == 0:
                try:
                    if not conn.get_transaction_status():
                        pass
                    else:
                        conn.rollback()
                except Exception:
                    pass
            raise
        finally:
            cur.close()
