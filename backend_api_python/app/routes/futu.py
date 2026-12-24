"""
Futu OpenAPI routes — saved credentials, OpenD reconnect, account snapshots.

Strategy live orders still go through pending_orders; these endpoints are for
credential setup and operator health checks. Workbench protocol matches Tiger:
save on connect, address sessions by credential_id, cancel by order id.
"""

from __future__ import annotations

import json

from flask import g, jsonify, request

from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.services.account_service import account_service
from app.services.live_trading.base import LiveTradingError
from app.services.trade_service import trade_service
from app.utils.auth import login_required, trading_required
from app.utils.broker_session import BrokerSessionRegistry
from app.utils.credential_crypto import decrypt_credential_blob, encrypt_credential_blob
from app.utils.db import get_db_connection
from app.utils.local_brokers import desktop_broker_cloud_reject_message, futu_local_broker_allowed
from app.utils.logger import get_logger
from app.utils.trading_venue_visibility import is_trading_venue_enabled
from app.services.futu_trading.config import (
    normalize_security_firm,
    normalize_trade_env,
    normalize_trade_market,
)

logger = get_logger(__name__)

futu_blp = Blueprint("futu", __name__)
_sessions = BrokerSessionRegistry("futu")


@futu_blp.before_request
def _require_futu_enabled():
    if not is_trading_venue_enabled("futu"):
        return jsonify({"success": False, "error": "brokerAccounts.tradingVenueDisabled"}), 403
    return None


def _placeholder_status():
    return {
        "connected": False,
        "host": "",
        "port": 0,
        "trade_env": "demo",
        "trade_market": "HK",
        "acc_id": None,
    }


def _cloud_reject():
    return jsonify({
        "success": False,
        "error": desktop_broker_cloud_reject_message("futu"),
    }), 403


def _config_from_mapping(data: dict) -> dict:
    env = normalize_trade_env(
        data.get("trade_env") or data.get("environment") or data.get("tradeEnv") or "demo",
        default="demo",
    )
    market = normalize_trade_market(
        data.get("trade_market") or data.get("tradeMarket") or data.get("market"),
        market_category=str(data.get("market_category") or data.get("marketCategory") or ""),
    )
    encrypt_raw = data.get("is_encrypt")
    if encrypt_raw is None:
        encrypt_raw = data.get("isEncrypt")
    is_encrypt = None if encrypt_raw in (None, "") else bool(encrypt_raw)
    acc_raw = data.get("acc_id") if data.get("acc_id") not in (None, "") else data.get("accId")
    try:
        acc_id = int(acc_raw or 0)
    except (TypeError, ValueError):
        acc_id = 0
    try:
        port = int(data.get("port") or data.get("futu_port") or 11111)
    except (TypeError, ValueError):
        port = 11111
    return {
        "exchange_id": "futu",
        "futu_host": str(data.get("host") or data.get("futu_host") or "127.0.0.1").strip(),
        "futu_port": port,
        "trade_env": env,
        "environment": env,
        "trade_market": market,
        "security_firm": normalize_security_firm(
            data.get("security_firm") or data.get("securityFirm") or "FUTUSECURITIES"
        ),
        "acc_id": acc_id,
        "unlock_password": str(data.get("unlock_password") or data.get("unlockPassword") or ""),
        "is_encrypt": is_encrypt,
        "market_category": "USStock" if market == "US" else "HKStock",
        "market_type": "spot",
    }


def _identity_key(config: dict) -> str:
    return "|".join((
        str(config.get("futu_host") or ""),
        str(config.get("futu_port") or ""),
        str(config.get("trade_env") or "demo"),
        str(config.get("trade_market") or "HK"),
        str(config.get("security_firm") or "FUTUSECURITIES"),
        str(int(config.get("acc_id") or 0)),
    ))


def _hint(config: dict) -> str:
    return (
        f"{config.get('futu_host')}:{config.get('futu_port')} "
        f"({config.get('trade_env')}/{config.get('trade_market')})"
    )


def _requested_credential_id():
    body = request.get_json(silent=True) or {}
    value = request.args.get("credential_id", body.get("credential_id"))
    if value in (None, ""):
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("brokerAccounts.accountSelectionRequired") from exc
    if parsed <= 0:
        raise ValueError("brokerAccounts.accountSelectionRequired")
    return parsed


def _saved_rows(user_id: int) -> list:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, name, api_key_hint, encrypted_config
            FROM qd_exchange_credentials
            WHERE user_id = %s AND exchange_id = 'futu'
            ORDER BY updated_at DESC NULLS LAST, id DESC
            """,
            (int(user_id),),
        )
        rows = cur.fetchall() or []
        cur.close()
    return rows


def _load_saved_config(user_id: int) -> dict:
    rows = _saved_rows(user_id)
    credential_id = _requested_credential_id()
    if credential_id is not None:
        rows = [row for row in rows if int(row.get("id") or 0) == credential_id]
        if not rows:
            raise ValueError("brokerAccounts.accountUnavailable")
    elif len(rows) > 1:
        raise ValueError("brokerAccounts.accountSelectionRequired")
    if not rows:
        return {}
    row = rows[0]
    try:
        payload = json.loads(decrypt_credential_blob(row.get("encrypted_config")) or "{}")
    except Exception as exc:
        logger.warning("Failed to decrypt Futu credential: %s", type(exc).__name__)
        return {}
    if not isinstance(payload, dict):
        return {}
    payload.update(_config_from_mapping(payload))
    payload["credential_id"] = int(row.get("id") or 0)
    return payload


def _save_or_update(user_id: int, config: dict, name: str = "") -> int:
    vault = dict(config)
    vault.pop("credential_id", None)
    encrypted = encrypt_credential_blob(json.dumps(vault, ensure_ascii=False))
    hint = _hint(vault)
    identity = _identity_key(vault)
    display_name = str(name or "").strip()[:100] or (
        f"Futu {vault.get('trade_env', 'demo').title()} {vault.get('trade_market', 'HK')}"
    )

    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, encrypted_config
            FROM qd_exchange_credentials
            WHERE user_id = %s AND exchange_id = 'futu'
            ORDER BY id DESC
            """,
            (int(user_id),),
        )
        target_id = 0
        for row in cur.fetchall() or []:
            try:
                existing = json.loads(decrypt_credential_blob(row.get("encrypted_config")) or "{}")
                if isinstance(existing, dict) and _identity_key(_config_from_mapping(existing)) == identity:
                    target_id = int(row.get("id") or 0)
                    break
            except Exception:
                continue
        if target_id:
            cur.execute(
                """
                UPDATE qd_exchange_credentials
                SET name = COALESCE(NULLIF(%s, ''), name),
                    api_key_hint = %s,
                    encrypted_config = %s,
                    updated_at = NOW()
                WHERE id = %s AND user_id = %s
                """,
                (display_name if str(name or "").strip() else "", hint, encrypted, target_id, int(user_id)),
            )
            credential_id = target_id
        else:
            cur.execute(
                """
                INSERT INTO qd_exchange_credentials
                    (user_id, name, exchange_id, api_key_hint, encrypted_config, created_at, updated_at)
                VALUES (%s, %s, 'futu', %s, %s, NOW(), NOW())
                RETURNING id
                """,
                (int(user_id), display_name, hint, encrypted),
            )
            credential_id = int((cur.fetchone() or {}).get("id") or 0)
        db.commit()
        cur.close()
    return credential_id


def _acquire_client(config: dict):
    from app.services.live_trading.factory import create_futu_client

    return create_futu_client(config, pooled=True, need_quote=True)


def _client_from_saved(cfg=None):
    user_id = int(getattr(g, "user_id", 1) or 1)
    cfg = cfg if cfg is not None else _load_saved_config(user_id)
    if not cfg:
        return None
    if not futu_local_broker_allowed():
        raise PermissionError(desktop_broker_cloud_reject_message("futu"))
    credential_id = int(cfg.get("credential_id") or 0)
    client = _sessions.get(credential_id)
    if client is not None and getattr(client, "connected", False):
        return client
    client = _acquire_client(cfg)
    _sessions.set(client, credential_id)
    return client


def _require_connected_client():
    try:
        cfg = _load_saved_config(int(g.user_id))
    except ValueError as exc:
        return None, (jsonify({"success": False, "error": str(exc)}), 400)
    try:
        client = _client_from_saved(cfg)
    except PermissionError:
        return None, _cloud_reject()
    except LiveTradingError as exc:
        return None, (jsonify({"success": False, "error": str(exc)}), 400)
    except Exception as exc:
        logger.warning("Futu reconnect failed: %s", type(exc).__name__)
        return None, (jsonify({
            "success": False,
            "error": "brokerAccounts.snapshotConnectionFailed",
        }), 400)
    if client is None or not getattr(client, "connected", False):
        return None, (jsonify({"success": False, "error": "Not connected to FutuOpenD"}), 400)
    return client, None


@futu_blp.route("/accounts", methods=["GET"])
@login_required
def get_saved_accounts():
    rows = _saved_rows(int(g.user_id))
    return jsonify({"success": True, "data": [
        {key: row.get(key) for key in ("id", "name", "api_key_hint")}
        for row in rows
    ]})


@futu_blp.route("/status", methods=["GET"])
@login_required
def get_status():
    """Get FutuOpenD connection status for the selected saved credential."""
    try:
        saved = _load_saved_config(int(g.user_id))
        client = None
        if saved:
            try:
                client = _client_from_saved(saved)
            except PermissionError:
                return _cloud_reject()
            except Exception as exc:
                logger.warning("Futu status refresh failed: %s", type(exc).__name__)
                data = _placeholder_status()
                data.update({
                    "saved": True,
                    "credential_id": saved.get("credential_id") or 0,
                    "error": "brokerAccounts.snapshotConnectionFailed",
                    "paper": str(saved.get("trade_env") or "demo") == "demo",
                    "host": saved.get("futu_host") or "",
                    "port": saved.get("futu_port") or 0,
                    "trade_env": saved.get("trade_env") or "demo",
                    "trade_market": saved.get("trade_market") or "HK",
                })
                return jsonify({"success": True, "data": data})
        if client is None:
            data = _placeholder_status()
            if saved:
                data.update({
                    "saved": True,
                    "credential_id": saved.get("credential_id") or 0,
                    "paper": str(saved.get("trade_env") or "demo") == "demo",
                })
            return jsonify({"success": True, "data": data})
        data = client.get_connection_status()
        data.update({"saved": True, "credential_id": saved.get("credential_id") or 0})
        return jsonify({"success": True, "data": data})
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as e:
        logger.error("Futu get status failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/connect", methods=["POST"])
@login_required
@trading_required
def connect():
    """
    Connect to FutuOpenD, persist the credential, and bind a pooled session.

    Body: name, host, port, trade_env (demo|live), trade_market (HK|US),
    security_firm, acc_id, unlock_password (optional).
    """
    try:
        if not futu_local_broker_allowed():
            return _cloud_reject()

        data = request.get_json() or {}
        config = _config_from_mapping(data)
        client = _acquire_client(config)
        credential_id = _save_or_update(int(g.user_id), config, str(data.get("name") or ""))
        _sessions.set(client, credential_id)
        status = client.get_connection_status()
        status.update({"saved": True, "credential_id": credential_id})
        return jsonify({
            "success": True,
            "message": "Connected successfully",
            "data": status,
        })
    except PermissionError:
        return _cloud_reject()
    except LiveTradingError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except ImportError:
        return jsonify({
            "success": False,
            "error": "futu-api not installed. Run: pip install futu-api",
        }), 500
    except Exception as e:
        logger.error("Futu connection failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/disconnect", methods=["POST"])
@login_required
@trading_required
def disconnect():
    try:
        cfg = _load_saved_config(int(g.user_id))
        if cfg:
            _sessions.disconnect_current(int(cfg.get("credential_id") or 0))
        return jsonify({"success": True, "message": "Disconnected"})
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except Exception as e:
        logger.error("Futu disconnect failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/probe", methods=["POST"])
@login_required
def probe():
    """Connect (or reuse saved session) and return permissions / account probe (no orders)."""
    try:
        if not futu_local_broker_allowed():
            return _cloud_reject()

        data = request.get_json() or {}
        client = None
        try:
            saved = _load_saved_config(int(g.user_id))
        except ValueError:
            saved = {}
        if saved:
            client = _client_from_saved(saved)
        if client is None or not getattr(client, "connected", False):
            config = _config_from_mapping(data)
            client = _acquire_client(config)

        probe_data = client.probe_permissions()
        return jsonify({
            "success": True,
            "data": {
                "status": client.get_connection_status(),
                "probe": probe_data,
            },
        })
    except PermissionError:
        return _cloud_reject()
    except LiveTradingError as e:
        return jsonify({"success": False, "error": str(e)}), 400
    except ImportError:
        return jsonify({
            "success": False,
            "error": "futu-api not installed. Run: pip install futu-api",
        }), 500
    except Exception as e:
        logger.error("Futu probe failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/account", methods=["GET"])
@login_required
@account_service.read()
def get_account():
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err
        return jsonify({"success": True, "data": client.get_account_summary()})
    except Exception as e:
        logger.error("Futu get account failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/positions", methods=["GET"])
@login_required
@account_service.read()
def get_positions():
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err
        from app.services.market.record_names import enrich_broker_position_names
        return jsonify({
            "success": True,
            "data": enrich_broker_position_names(client.get_positions(), "futu"),
        })
    except Exception as e:
        logger.error("Futu get positions failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/orders", methods=["GET"])
@login_required
@account_service.read()
def get_orders():
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err
        return jsonify({"success": True, "data": client.get_open_orders()})
    except Exception as e:
        logger.error("Futu get orders failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/order/<order_id>", methods=["DELETE"])
@login_required
@trading_required
@trade_service.command()
def cancel_order(order_id):
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err
        ok = bool(client.cancel_order(order_id))
        return jsonify({
            "success": ok,
            "message": "brokerAccounts.cancelRequested" if ok else "brokerAccounts.orderFailed",
        })
    except Exception as e:
        logger.error("Futu cancel order failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


@futu_blp.route("/quote", methods=["GET"])
@login_required
def get_quote():
    """Get a snapshot quote (query: symbol, marketType=HKStock|USStock)."""
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err
        symbol = request.args.get("symbol")
        market_type = request.args.get("marketType") or request.args.get("market_type") or "HKStock"
        if not symbol:
            return jsonify({"success": False, "error": "Missing symbol"}), 400
        return jsonify(client.get_quote(symbol, market_type))
    except Exception as e:
        logger.error("Futu get quote failed: %s", e)
        return jsonify({"success": False, "error": str(e)}), 500


# openapi-compat: legacy import name
futu_bp = futu_blp
