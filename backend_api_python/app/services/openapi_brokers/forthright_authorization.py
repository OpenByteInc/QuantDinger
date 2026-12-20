"""Persist broker authorization observations across HTTP and trading workers."""

import json
import os
from datetime import datetime, timezone

from app.utils.credential_crypto import decrypt_credential_blob, encrypt_credential_blob
from app.utils.db import get_db_connection
from .base import BrokerApiError
from .forthright import GATEWAYS, gateway_url


def _check_client_identity(cfg, client):
    if (gateway_url(cfg).rstrip("/") != client.base_url.rstrip("/")
            or any(cfg.get(key) != getattr(client.config, key) for key in
                   ("app_id", "account_id", "account_type", "private_key", "trade_password"))):
        raise ValueError("brokerAccounts.accountUnavailable")


def authorization_status(cfg):
    observed = cfg.get("trade_authorization") or {"state": "unknown"}
    if observed.get("state") == "verified":
        previous = cfg.get("trade_authorization_gateway")
        if not previous:
            selection = cfg.get("gateway_environment")
            previous = (GATEWAYS[selection] if selection in GATEWAYS else
                        os.getenv("FORTHRIGHT_GATEWAY_URL", "").strip() or GATEWAYS["sandbox"])
        if previous.rstrip("/") != gateway_url(cfg):
            return {**observed, "state": "unknown"}
    return observed


def authorization_block_reason(*, user_id, credential_id, client=None):
    """Read the durable trade gate without contacting or unlocking the broker."""
    if not user_id or not credential_id:
        raise ValueError("brokerAccounts.accountUnavailable")
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                "SELECT encrypted_config FROM qd_exchange_credentials "
                "WHERE id = %s AND user_id = %s AND exchange_id = %s",
                (int(credential_id), int(user_id), "forthright"),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("brokerAccounts.accountUnavailable")
            cfg = json.loads(decrypt_credential_blob(row["encrypted_config"]))
            if client is not None:
                _check_client_identity(cfg, client)
            observed = authorization_status(cfg)
            if observed.get("state") == "needs_sms":
                return "brokerAccounts.forthright.secondAuthRequired"
            verified = (cfg.get("trade_authorization") or {}).get("state") == "verified"
            if observed.get("state") == "unknown" and (verified or observed.get("checked_at")):
                return "brokerAccounts.forthright.unlockRequired"
            return ""
        finally:
            cur.close()


def require_trade_authorization(client, *, user_id, credential_id):
    reason = authorization_block_reason(user_id=user_id, credential_id=credential_id, client=client)
    if reason:
        raise BrokerApiError(reason)


def record_authorization(client, state, *, user_id, credential_id, started_at=None):
    if state not in {"verified", "needs_sms", "unknown"}:
        raise ValueError("Invalid authorization state")
    if not user_id or not credential_id:
        raise ValueError("brokerAccounts.accountUnavailable")
    with get_db_connection() as db:
        cur = db.cursor()
        try:
            cur.execute(
                "SELECT encrypted_config FROM qd_exchange_credentials "
                "WHERE id = %s AND user_id = %s AND exchange_id = %s FOR UPDATE",
                (int(credential_id), int(user_id), "forthright"),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("brokerAccounts.accountUnavailable")
            cfg = json.loads(decrypt_credential_blob(row["encrypted_config"]))
            _check_client_identity(cfg, client)
            previous = cfg.get("trade_authorization") or {}
            try:
                checked_at = datetime.fromisoformat(previous.get("checked_at", ""))
            except (ValueError, TypeError):
                checked_at = None
            # A late response must not undo a newer authorization observation.
            if started_at and checked_at and checked_at.tzinfo and checked_at > started_at:
                return previous
            observed = {"state": state, "checked_at": datetime.now(timezone.utc).isoformat()}
            cfg["trade_authorization"] = observed
            cfg["trade_authorization_gateway"] = client.base_url
            cur.execute(
                "UPDATE qd_exchange_credentials SET encrypted_config = %s "
                "WHERE id = %s AND user_id = %s AND exchange_id = %s",
                (encrypt_credential_blob(json.dumps(cfg)), int(credential_id), int(user_id), "forthright"),
            )
            db.commit()
            from app.services.market.entitlements import invalidate_bindings
            invalidate_bindings(user_id)
            return observed
        finally:
            cur.close()


def bind_authorization_observer(client, *, user_id, credential_id):
    if not user_id or not credential_id:
        return
    client.authorization_observer = lambda state, started_at: record_authorization(
        client, state, user_id=user_id, credential_id=credential_id, started_at=started_at,
    )
    client.authorization_guard = lambda: require_trade_authorization(
        client, user_id=user_id, credential_id=credential_id,
    )
