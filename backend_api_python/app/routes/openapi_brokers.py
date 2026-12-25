from __future__ import annotations

import json
from datetime import datetime, timezone
from contextlib import nullcontext

from flask import g, jsonify, request
from app.utils.manual_order_idempotency import manual_order_idempotency

from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.services.openapi_brokers import TigerClient, TigerConfig, WebullClient, WebullConfig, ForthrightClient, ForthrightConfig
from app.services.openapi_brokers.forthright import gateway_url, gateway_environment
from app.services.openapi_brokers.forthright_authorization import (
    bind_authorization_observer, matches_connection, record_authorization, unlock_and_save_password,
)
from app.utils.auth import login_required, trading_required
from app.utils.broker_session import BrokerSessionRegistry
from app.utils.credential_crypto import decrypt_credential_blob, encrypt_credential_blob
from app.utils.db import get_db_connection
from app.utils.logger import get_logger
from app.services.trade_service import trade_service
from app.services.account_service import account_service
from app.utils.broker_order_validation import order_number
from app.utils.trading_venue_visibility import is_trading_venue_enabled

logger = get_logger(__name__)

openapi_brokers_blp = Blueprint("openapi_brokers", __name__)
_BROKERS = {"tiger", "webull", "forthright"}
_sessions = {broker: BrokerSessionRegistry(broker) for broker in _BROKERS}
_PUBLIC_ERROR_KEYS = {
    key: key
    for key in (
        "brokerAccounts.accountSelectionRequired",
        "brokerAccounts.accountUnavailable",
        "brokerAccounts.brokerAccountRequired",
        "brokerAccounts.brokerAccountUnavailable",
        "brokerAccounts.credentialsRequired",
        "brokerAccounts.invalidLimitPrice",
        "brokerAccounts.invalidOrder",
        "brokerAccounts.noAuthorizedAccounts",
        "brokerAccounts.orderUnavailable",
        "brokerAccounts.tiger.invalidEnvironment",
        "brokerAccounts.tiger.invalidPrivateKey",
        "brokerAccounts.tiger.sdkUnavailable",
        "brokerAccounts.tradingVenueDisabled",
        "brokerAccounts.unsupportedBroker",
        "brokerAccounts.unsupportedOrderType",
        "brokerAccounts.webull.invalidEnvironment",
        "brokerAccounts.webull.usStocksOnly",
    )
}


def _public_error(exc: BaseException, fallback: str) -> str:
    value = exc.args[0] if exc.args else None
    if not isinstance(value, str):
        return fallback
    if value in {"brokerAccounts.forthright." + key for key in (
        "tradeDenied", "quoteDenied", "queryDenied",
        "invalidAccountType", "invalidEnvironment", "invalidPrivateKey", "gatewayRequired",
        "closeOrdersPending", "positionChanged", "secondAuthRequired", "unlockRequired", "ipForbidden", "invalidSnapshot",
        "passwordRejected", "smsRejected", "unlockLimited",
        "executionUnknown", "serviceUnavailable", "marketSessionClosed", "lotUnavailable", "belowBoardLot", "wholeBoardLot",
        "unsupportedMarket", "contractRequired", "referencePriceRequired", "contractMetadataRequired", "protectionUnsupported", "canonicalSymbolRequired",
    )}:
        return value
    if value in {"quickTrade.protection.unsupported", "quickTrade.protection.invalidParameters"}:
        return value
    return _PUBLIC_ERROR_KEYS.get(value, fallback)


def _broker_id(value: str) -> str:
    broker = str(value or "").strip().lower()
    if broker not in _BROKERS:
        raise ValueError("brokerAccounts.unsupportedBroker")
    if not is_trading_venue_enabled(broker):
        raise ValueError("brokerAccounts.tradingVenueDisabled")
    return broker


def _hint(value: str) -> str:
    text = str(value or "").strip()
    if len(text) <= 8:
        return f"{text[:2]}***" if text else ""
    return f"{text[:4]}...{text[-4:]}"


def _credential_id() -> int | None:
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


def _rows(user_id: int, broker: str) -> list:
    with get_db_connection() as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, name, api_key_hint, encrypted_config
            FROM qd_exchange_credentials
            WHERE user_id = %s AND exchange_id = %s
            ORDER BY updated_at DESC NULLS LAST, id DESC
            """,
            (int(user_id), broker),
        )
        rows = cur.fetchall() or []
        cur.close()
    return rows


def _load_config(user_id: int, broker: str) -> dict:
    rows = _rows(user_id, broker)
    selected = _credential_id()
    if selected is not None:
        rows = [row for row in rows if int(row.get("id") or 0) == selected]
        if not rows:
            raise ValueError("brokerAccounts.accountUnavailable")
    elif len(rows) > 1:
        raise ValueError("brokerAccounts.accountSelectionRequired")
    if not rows:
        return {}
    try:
        payload = json.loads(decrypt_credential_blob(rows[0].get("encrypted_config")) or "{}")
    except Exception as exc:
        logger.warning("Failed to decrypt %s credential: %s", broker, type(exc).__name__)
        return {}
    if not isinstance(payload, dict):
        return {}
    payload["credential_id"] = int(rows[0].get("id") or 0)
    return payload


def _request_config(broker: str, data: dict) -> dict:
    if broker == "forthright":
        if str(data.get("currency") or "USD") not in {"USD", "HKD"}:
            raise ValueError("brokerAccounts.invalidOrder")
        return {
            "exchange_id": broker,
            "app_id": str(data.get("appId") or data.get("app_id") or "").strip(),
            "account_id": str(data.get("accountId") or data.get("account_id") or "").strip(),
            "private_key": str(data.get("privateKey") or data.get("private_key") or "").strip(),
            "trade_password": str(data.get("tradePassword") or data.get("trade_password") or ""),
            "account_type": str(data.get("accountType") or data.get("account_type") or "securities"),
            "environment": str(data.get("environment") or "sandbox").strip().lower(),
            "gateway_environment": str(data.get("environment") or "sandbox").strip().lower(),
            "currency": str(data.get("currency") or "USD"),
        }
    if broker == "tiger":
        tiger_id = str(data.get("tigerId") or data.get("tiger_id") or "").strip()
        account_id = str(data.get("accountId") or data.get("account_id") or "").strip()
        private_key = str(data.get("privateKey") or data.get("private_key") or "").strip()
        if not tiger_id or not account_id or not private_key:
            raise ValueError("brokerAccounts.credentialsRequired")
        if "BEGIN" not in private_key or "PRIVATE KEY" not in private_key or "END" not in private_key:
            raise ValueError("brokerAccounts.tiger.invalidPrivateKey")
        environment = str(data.get("environment") or "live").strip().lower()
        if environment not in ("live", "paper"):
            raise ValueError("brokerAccounts.tiger.invalidEnvironment")
        return {
            "exchange_id": broker,
            "tiger_id": tiger_id,
            "account_id": account_id,
            "private_key": private_key,
            "license": str(data.get("license") or "").strip(),
            "environment": environment,
            "market_category": "USStock",
            "market_type": "spot",
        }
    app_key = str(data.get("appKey") or data.get("app_key") or "").strip()
    app_secret = str(data.get("appSecret") or data.get("app_secret") or "").strip()
    if not app_key or not app_secret:
        raise ValueError("brokerAccounts.credentialsRequired")
    environment = str(data.get("environment") or "sandbox").strip().lower()
    if environment not in ("live", "sandbox"):
        raise ValueError("brokerAccounts.webull.invalidEnvironment")
    return {
        "exchange_id": broker,
        "app_key": app_key,
        "app_secret": app_secret,
        "access_token": str(data.get("accessToken") or data.get("access_token") or "").strip(),
        "account_id": str(data.get("accountId") or data.get("account_id") or "").strip(),
        "environment": environment,
        "market_category": "USStock",
        "market_type": "spot",
    }


def _client(broker: str, config: dict):
    if broker == "forthright":
        return ForthrightClient(ForthrightConfig(**{
            key: config[key] for key in ForthrightConfig.__dataclass_fields__ if key in config
        }))
    if broker == "tiger":
        return TigerClient(TigerConfig(
            tiger_id=str(config.get("tiger_id") or ""),
            account_id=str(config.get("account_id") or ""),
            private_key=str(config.get("private_key") or ""),
            license=str(config.get("license") or ""),
            environment=str(config.get("environment") or "live"),
        ))
    return WebullClient(WebullConfig(
        app_key=str(config.get("app_key") or ""),
        app_secret=str(config.get("app_secret") or ""),
        access_token=str(config.get("access_token") or ""),
        environment=str(config.get("environment") or "sandbox"),
        account_id=str(config.get("account_id") or ""),
    ))


def _save(user_id: int, broker: str, config: dict, name: str, *, connection=None) -> int:
    public_key = str(config.get("app_id") or config.get("app_key") or config.get("tiger_id") or "")
    account_id = str(config.get("account_id") or "")
    key = f"{public_key}:{account_id}"
    environment = str(config.get("environment") or "live")
    encrypted = encrypt_credential_blob(json.dumps(config, ensure_ascii=False))
    with (nullcontext(connection) if connection is not None else get_db_connection()) as db:
        cur = db.cursor()
        cur.execute(
            """
            SELECT id, encrypted_config FROM qd_exchange_credentials
            WHERE user_id = %s AND exchange_id = %s ORDER BY id DESC
            """,
            (int(user_id), broker),
        )
        target_id = 0
        for row in cur.fetchall() or []:
            try:
                existing = json.loads(decrypt_credential_blob(row.get("encrypted_config")) or "{}")
                existing_public_key = str(existing.get("app_id") or existing.get("app_key") or existing.get("tiger_id") or "")
                existing_key = f"{existing_public_key}:{str(existing.get('account_id') or '')}"
                same_gateway = (gateway_url(existing) == gateway_url(config)) if broker == "forthright" else str(existing.get("environment") or "live") == environment
                if (existing_key == key and same_gateway
                        and existing.get("account_type") == config.get("account_type")):
                    target_id = int(row.get("id") or 0)
                    break
            except Exception:
                continue
        key_hint = f"{_hint(public_key)} ({environment})"
        if broker == "forthright":
            key_hint = f"{_hint(public_key)} · {config.get('account_type')} · {account_id}"
        display_name = str(name or "").strip()[:100] or f"{broker.title()} {environment.title()}"
        if broker == "forthright" and not str(name or "").strip():
            display_name = f"Forthright {account_id}"
        if target_id:
            cur.execute(
                """
                UPDATE qd_exchange_credentials
                SET name = %s, api_key_hint = %s, encrypted_config = %s, updated_at = NOW()
                WHERE id = %s AND user_id = %s
                """,
                (display_name, key_hint, encrypted, target_id, int(user_id)),
            )
            credential_id = target_id
        else:
            cur.execute(
                """
                INSERT INTO qd_exchange_credentials
                    (user_id, name, exchange_id, api_key_hint, encrypted_config, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s, NOW(), NOW()) RETURNING id
                """,
                (int(user_id), display_name, broker, key_hint, encrypted),
            )
            credential_id = int((cur.fetchone() or {}).get("id") or 0)
        if connection is None:
            db.commit()
        cur.close()
    return credential_id


def _cached_client(broker, credential_id, config):
    client = _sessions[broker].get(credential_id)
    if broker == "forthright" and client is not None and not matches_connection(config, client):
        return None
    return client


def _connected_client(broker: str):
    config = _load_config(int(g.user_id), broker)
    if not config:
        return None, (jsonify({"success": False, "error": "brokerAccounts.notConnected"}), 400)
    credential_id = int(config.get("credential_id") or 0)
    client = _cached_client(broker, credential_id, config)
    if client is None or not client.connected:
        try:
            client = _client(broker, config)
            client.connect()
            _sessions[broker].set(client, credential_id)
        except Exception as exc:
            logger.warning("%s reconnect failed: %s", broker, type(exc).__name__)
            return None, (jsonify({
                "success": False,
                "error": _public_error(exc, "brokerAccounts.snapshotConnectionFailed"),
            }), 400)
    if broker == "forthright":
        bind_authorization_observer(client, user_id=int(g.user_id), credential_id=credential_id)
    return client, None


@openapi_brokers_blp.route("/<broker>/accounts", methods=["GET"])
@login_required
def accounts(broker: str):
    try:
        broker = _broker_id(broker)
        result = []
        for row in _rows(int(g.user_id), broker):
            item = {key: row.get(key) for key in ("id", "name", "api_key_hint")}
            if broker == "forthright":
                cfg = json.loads(decrypt_credential_blob(row.get("encrypted_config")) or "{}")
                item.update(account_type=cfg.get("account_type"), account_id=cfg.get("account_id"),
                            environment=gateway_environment(cfg), gateway=gateway_url(cfg))
                item["api_key_hint"] = f"{_hint(cfg.get('app_id'))} · {cfg.get('account_id', '')}"
            result.append(item)
        return jsonify({"success": True, "data": result})
    except ValueError as exc:
        return jsonify({"success": False, "error": _public_error(
            exc, "brokerAccounts.accountLoadFailed"
        )}), 400


@openapi_brokers_blp.route("/<broker>/status", methods=["GET"])
@login_required
def status(broker: str):
    try:
        broker = _broker_id(broker)
        config = _load_config(int(g.user_id), broker)
        if not config:
            return jsonify({"success": True, "data": {"connected": False, "paper": False}})
        credential_id = int(config.get("credential_id") or 0)
        client = _cached_client(broker, credential_id, config)
        if client is None or not client.connected:
            try:
                client = _client(broker, config)
                client.connect()
                _sessions[broker].set(client, credential_id)
            except Exception as exc:
                logger.warning("%s status refresh failed: %s", broker, type(exc).__name__)
                return jsonify({"success": True, "data": {
                    "connected": False,
                    "saved": True,
                    "credential_id": credential_id,
                    "error": _public_error(exc, "brokerAccounts.snapshotConnectionFailed"),
                    "paper": str(config.get("environment") or "").strip().lower() in ("sandbox", "paper", "demo"),
                }})
        data = client.get_connection_status()
        data.update({"saved": True, "credential_id": credential_id})
        return jsonify({"success": True, "data": data})
    except ValueError as exc:
        return jsonify({"success": False, "error": _public_error(
            exc, "brokerAccounts.snapshotConnectionFailed"
        )}), 400


@openapi_brokers_blp.route("/<broker>/connect", methods=["POST"])
@login_required
@trading_required
def connect(broker: str):
    try:
        broker = _broker_id(broker)
        data = request.get_json(silent=True) or {}
        config = _request_config(broker, data)
        if broker == "forthright" and not (data.get("accountType") or data.get("account_type")):
            return _connect_forthright_accounts(config, str(data.get("name") or ""))
        client = _client(broker, config)
        client.connect()
        config["account_id"] = client.account_id
        credential_id = _save(int(g.user_id), broker, config, str(data.get("name") or ""))
        _sessions[broker].set(client, credential_id)
        status_data = client.get_connection_status()
        if broker == "forthright":
            status_data["restrictions"] = client.restriction_summary()
        status_data.update({"saved": True, "credential_id": credential_id})
        return jsonify({"success": True, "message": "brokerAccounts.connectSuccess", "data": status_data})
    except (ValueError, RuntimeError) as exc:
        logger.warning("%s connection failed: %s", broker, type(exc).__name__)
        return jsonify({"success": False, "error": _public_error(
            exc, "brokerAccounts.snapshotConnectionFailed"
        )}), 400
    except Exception as exc:
        logger.error("Broker connection failed (%s)", type(exc).__name__)
        return jsonify({
            "success": False,
            "error": "brokerAccounts.snapshotConnectionFailed",
        }), 500


def _connect_forthright_accounts(config: dict, name: str):
    discovered = _client("forthright", config).discover_accounts()
    saved = []
    clients = []
    with get_db_connection() as db:
        for account in discovered:
            account_config = {**config, **account}
            client = _client("forthright", account_config)
            client.connected = True
            label = f"{name.strip()} · {account['account_id']}" if name.strip() else ""
            credential_id = _save(int(g.user_id), "forthright", account_config, label, connection=db)
            saved.append({**client.get_connection_status(), "saved": True, "credential_id": credential_id})
            clients.append((credential_id, client))
        db.commit()
    from app.services.market.entitlements import invalidate_bindings
    invalidate_bindings(g.user_id)
    for record, (credential_id, client) in zip(saved, clients):
        record["restrictions"] = client.restriction_summary()
        _sessions["forthright"].set(client, credential_id)
    return jsonify({"success": True, "message": "brokerAccounts.connectSuccess",
                    "data": {**saved[0], "accounts": saved}})


@openapi_brokers_blp.route("/<broker>/disconnect", methods=["POST"])
@login_required
@trading_required
def disconnect(broker: str):
    try:
        broker = _broker_id(broker)
        config = _load_config(int(g.user_id), broker)
        if config:
            _sessions[broker].disconnect_current(int(config.get("credential_id") or 0))
        return jsonify({"success": True, "message": "brokerAccounts.disconnectSuccess"})
    except ValueError as exc:
        return jsonify({"success": False, "error": _public_error(
            exc, "brokerAccounts.snapshotConnectionFailed"
        )}), 400


def _record_forthright_authorization(client, state, *, started_at=None):
    return record_authorization(client, state, user_id=int(g.user_id),
                                credential_id=_credential_id(), started_at=started_at)


@openapi_brokers_blp.route("/forthright/authorization", methods=["GET"])
@login_required
def forthright_authorization():
    try:
        cfg = _load_config(int(g.user_id), _broker_id("forthright"))
        if not cfg:
            raise ValueError("brokerAccounts.accountUnavailable")
        return jsonify({"success": True, "data": cfg.get("trade_authorization") or {"state": "unknown"}})
    except ValueError as exc:
        return jsonify({"success": False, "error": _public_error(exc, "brokerAccounts.accountLoadFailed")}), 400


@openapi_brokers_blp.route("/forthright/unlock", methods=["POST"])
@login_required
@trading_required
def forthright_unlock():
    started_at = datetime.now(timezone.utc)
    try:
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict) or _credential_id() is None:
            raise ValueError("brokerAccounts.accountSelectionRequired")
        sms_code = data.get("smsCode", "")
        password = data.get("tradePassword")
        save_password = data.get("saveTradePassword", False)
        if (not isinstance(save_password, bool) or (save_password and not password)
                or not isinstance(sms_code, str) or len(sms_code) > 12
                or (sms_code and not sms_code.strip())
                or ("tradePassword" in data and (sms_code or not isinstance(password, str)
                                                or not password.strip() or len(password) > 256))):
            raise ValueError("brokerAccounts.invalidOrder")
        client, error = _connected_client(_broker_id("forthright"))
        if error:
            return error
        if save_password:
            observed = unlock_and_save_password(client, password, user_id=int(g.user_id), credential_id=_credential_id())
            return jsonify({"success": True, "data": {"unlocked": True, "authorization": observed}})
        if password is None:
            client.unlock(sms_code.strip())
        else:
            client.unlock(trade_password=password)
        observed = _record_forthright_authorization(client, "verified", started_at=started_at)
        return jsonify({"success": True, "data": {"unlocked": observed["state"] == "verified", "authorization": observed}})
    except Exception as exc:
        return jsonify({"success": False, "error": _public_error(exc, "brokerAccounts.orderFailed")}), 400


@openapi_brokers_blp.route("/forthright/contracts", methods=["GET"])
@login_required
def forthright_contracts():
    try:
        client, error = _connected_client(_broker_id("forthright"))
        if error:
            return error
        from app.services.market.dated_futures import future_display_metadata, register_contract_catalog
        rows = client.get_contracts(str(request.args.get("instrument_code") or ""))
        register_contract_catalog(rows)
        return jsonify({"success": True, "data": [{**row, **future_display_metadata(str(row.get("prodCode") or ""))} for row in rows]})
    except Exception as exc:
        return jsonify({"success": False, "error": _public_error(exc, "brokerAccounts.accountLoadFailed")}), 400


@openapi_brokers_blp.route("/<broker>/account", methods=["GET"])
@login_required
@account_service.read()
def account(broker: str):
    try:
        broker = _broker_id(broker)
        client, error = _connected_client(broker)
        if error:
            return error
        extra = {"currency": request.args.get("currency")} if broker == "forthright" else {}
        return jsonify({"success": True, "data": client.get_account_summary(**extra)})
    except Exception as exc:
        logger.warning("%s account summary failed: %s", broker, type(exc).__name__)
        return jsonify({"success": False, "error": _public_error(exc, "brokerAccounts.accountLoadFailed"),
                        "broker_details": getattr(exc, "broker_details", None)}), 500


@openapi_brokers_blp.route("/<broker>/positions", methods=["GET"])
@login_required
@account_service.read()
def positions(broker: str):
    try:
        broker = _broker_id(broker)
        client, error = _connected_client(broker)
        if error:
            return error
        from app.services.market.record_names import enrich_broker_position_names
        return jsonify({"success": True, "data": enrich_broker_position_names(client.get_positions(), broker)})
    except Exception as exc:
        logger.warning("%s positions request failed: %s", broker, type(exc).__name__)
        return jsonify({"success": False, "error": "brokerAccounts.snapshotPositionsFailed"}), 500


@openapi_brokers_blp.route("/<broker>/orders", methods=["GET"])
@login_required
@account_service.read()
def orders(broker: str):
    try:
        broker = _broker_id(broker)
        client, error = _connected_client(broker)
        if error:
            return error
        return jsonify({"success": True, "data": client.get_orders(
            status=str(request.args.get("status") or "all"),
            limit=int(request.args.get("limit") or 100),
            symbol=str(request.args.get("symbol") or ""),
        )})
    except Exception as exc:
        logger.warning("%s orders request failed: %s", broker, type(exc).__name__)
        return jsonify({"success": False, "error": "brokerAccounts.ordersLoadFailed"}), 500


@openapi_brokers_blp.route("/<broker>/fills", methods=["GET"])
@login_required
def fills(broker: str):
    try:
        broker = _broker_id(broker)
        client, error = _connected_client(broker)
        if error:
            return error
        data = None
        if hasattr(client, "get_transactions"):
            try:
                data = client.get_transactions(
                    symbol=str(request.args.get("symbol") or ""),
                    limit=int(request.args.get("limit") or 100),
                )
            except Exception as exc:
                if broker == "forthright":
                    raise
                logger.info("Transaction history unavailable for %s; using filled orders: %s", broker, type(exc).__name__)
        if data is None:
            symbol = str(request.args.get("symbol") or "").strip().upper()
            limit = min(max(int(request.args.get("limit") or 100), 1), 100)
            rows = client.get_orders(status="all", limit=limit, symbol=symbol)
            rows += client.get_orders(status="open", limit=limit, symbol=symbol)
            executions = {}
            for row in rows:
                quantity = float(row.get("filled_qty") or 0)
                key = str(row.get("id") or row.get("order_id") or "")
                if quantity <= 0 or not key:
                    continue
                previous = executions.get(key)
                if previous is None or quantity >= float(previous.get("filled_qty") or 0):
                    executions[key] = row
            data = list(executions.values())
            if symbol and broker != "forthright":
                from app.services.openapi_brokers.symbols import equity_symbols_match
                data = [row for row in data if equity_symbols_match(row.get("symbol"), symbol)]
            data.sort(key=lambda row: str(row.get("filled_at") or row.get("submitted_at") or ""), reverse=True)
            data = data[:limit]
        return jsonify({"success": True, "data": data})
    except Exception as exc:
        logger.warning("%s fills request failed: %s", broker, type(exc).__name__)
        return jsonify({"success": False, "error": "brokerAccounts.ordersLoadFailed"}), 500


@openapi_brokers_blp.route("/<broker>/instrument-rules", methods=["GET"])
@login_required
def forthright_instrument_rules(broker="forthright"):
    try:
        broker = _broker_id(broker)
        if broker not in {"forthright", "tiger"}:
            raise ValueError("brokerAccounts.forthright.unsupportedMarket")
        client, error = _connected_client(broker)
        if error:
            return error
        from app.services.market.hk_board_lots import board_lot_rule
        symbol = str(request.args.get("symbol") or "")
        rule = client.get_instrument_rules(symbol) if broker == "forthright" else board_lot_rule(symbol)
        return jsonify({"success": True, "data": rule})
    except Exception as exc:
        return jsonify({"success": False, "error": _public_error(exc, "brokerAccounts.forthright.lotUnavailable")}), 400


@openapi_brokers_blp.route("/<broker>/order", methods=["POST"])
@login_required
@trading_required
@manual_order_idempotency
@trade_service.command()
def place_order(broker: str):
    try:
        broker = _broker_id(broker)
        client, error = _connected_client(broker)
        if error:
            return error
        data = request.get_json(silent=True) or {}
        symbol = str(data.get("symbol") or "").strip()
        side = str(data.get("side") or "").strip().lower()
        order_type = str(data.get("orderType") or data.get("order_type") or "market").strip().lower()
        quantity = order_number(
            order_number(data.get("quantity"), allow_zero=True)
            or order_number(data.get("size"), allow_zero=True)
        )
        from app.services.quick_trade.protection_policy import validate_manual_protection
        protection = validate_manual_protection(data, exchange_id=broker, market_type=str(data.get("marketType") or "USStock"))
        price = order_number(data.get("price"), allow_zero=True) or order_number(data.get("limitPrice"), allow_zero=True)
        price = order_number(price, allow_zero=order_type != "limit")
        extra = dict(protection) if any(protection.values()) else {}
        if broker == "forthright":
            if "stockOptions" in data:
                client_order_id = request.headers.get("Idempotency-Key")
                if not isinstance(data["stockOptions"], dict) or not client_order_id:
                    raise ValueError("brokerAccounts.invalidOrder")
                extra["stock_options"] = data["stockOptions"]
                extra["client_order_id"] = client_order_id[:64]
            extra["reference_price"] = (
                order_number(data.get("referencePrice"), allow_zero=True)
                or order_number(data.get("reference_price"), allow_zero=True)
                or price
            )
        if not symbol or side not in ("buy", "sell") or quantity <= 0:
            raise ValueError("brokerAccounts.invalidOrder")
        if order_type == "limit":
            if price <= 0:
                raise ValueError("brokerAccounts.invalidLimitPrice")
            result = client.place_limit_order(symbol=symbol, side=side, quantity=quantity, price=price,
                                                market_type=str(data.get("marketType") or "USStock"), **extra)
        elif order_type == "market":
            result = client.place_market_order(symbol=symbol, side=side, quantity=quantity,
                                                 market_type=str(data.get("marketType") or "USStock"), **extra)
        else:
            raise ValueError("brokerAccounts.unsupportedOrderType")
        return jsonify({"success": result.success, "message": result.message, "data": {
            "orderId": result.order_id,
            "filled": result.filled,
            "avgPrice": result.avg_price,
            "status": result.status,
            "raw": result.raw,
            "protection_status": result.raw.get("protection_status", "dispatching") if any(protection.values()) else "not_requested",
            "protection_error": result.raw.get("protection_error", "quickTrade.protection.reviewRequired") if any(protection.values()) else "",
        }})
    except ValueError as exc:
        return jsonify({"success": False, "error": _public_error(
            exc, "brokerAccounts.orderFailed"
        )}), 400
    except Exception as exc:
        logger.warning("%s order failed: %s", broker, type(exc).__name__)
        return jsonify({"success": False, "error": _public_error(
            exc, "brokerAccounts.orderFailed"
        ), "broker_details": getattr(exc, "broker_details", None)}), 502


@openapi_brokers_blp.route("/<broker>/order/<order_id>", methods=["DELETE"])
@login_required
@trading_required
@trade_service.command()
def cancel_order(broker: str, order_id: str):
    try:
        broker = _broker_id(broker)
        client, error = _connected_client(broker)
        if error:
            return error
        return jsonify({"success": bool(client.cancel_order(order_id)), "message": "brokerAccounts.cancelRequested"})
    except Exception as exc:
        logger.warning("%s order cancellation failed: %s", broker, type(exc).__name__)
        return jsonify({"success": False, "error": _public_error(
            exc, "brokerAccounts.orderFailed"
        )}), 502


@openapi_brokers_blp.route("/forthright/close-position", methods=["POST"])
@login_required
@trading_required
@trade_service.command()
def close_forthright_position():
    try:
        client, error = _connected_client(_broker_id("forthright"))
        if error:
            return error
        data = request.get_json(silent=True) or {}
        with get_db_connection() as db:
            cur = db.cursor()
            cur.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s), hashtext(%s)) AS locked",
                        (f"forthright-close:{client.base_url}", client.account_id))
            locked = (cur.fetchone() or {}).get("locked")
            cur.close()
            if not locked:
                raise ValueError("brokerAccounts.forthright.closeOrdersPending")
            result = client.close_futures_position(data.get("symbol"), data.get("expected_quantity"))
            db.commit()
        return jsonify({"success": result.success, "message": result.message,
                        "data": {"orderId": result.order_id, "status": result.status}})
    except Exception as exc:
        return jsonify({"success": False, "error": _public_error(exc, "brokerAccounts.orderFailed"),
                        "broker_details": getattr(exc, "broker_details", None)}), 400 if isinstance(exc, ValueError) else 502


def _forthright_action(action):
    try:
        _broker_id("forthright")
        if _credential_id() is None:
            raise ValueError("brokerAccounts.accountSelectionRequired")
        client, error = _connected_client("forthright")
        if error:
            return error
        return jsonify(success=True, data=action(client))
    except ValueError as exc:
        return jsonify(success=False, error=_public_error(exc, "brokerAccounts.invalidOrder")), 400
    except Exception as exc:
        logger.warning("Forthright request failed: %s", type(exc).__name__)
        return jsonify(success=False, error=_public_error(exc, "brokerAccounts.forthright.serviceUnavailable")), 502


@openapi_brokers_blp.route("/forthright/market-data", methods=["GET"])
@login_required
def forthright_market_data():
    from app.services.market.forthright_feed import market_detail, FUTURE_MARKETS
    from app.services.market_scheduler import market_scheduler
    try:
        _broker_id("forthright")
        query = request.args.to_dict()
        market = "Futures" if int(query.get("market_id", -1)) in FUTURE_MARKETS else "USStock"
        data = market_scheduler.read(market, "detail", tuple(sorted(query.items())), lambda: market_detail(query))
        return jsonify(success=True, data=data)
    except (ValueError, KeyError) as exc:
        return jsonify(success=False, error=_public_error(exc, "brokerAccounts.invalidOrder")), 400
    except Exception as exc:
        return jsonify(success=False, error=_public_error(exc, "brokerAccounts.forthright.unavailable")), 502


@openapi_brokers_blp.route("/forthright/order-book", methods=["GET"])
@login_required
def forthright_order_book():
    from app.services.market.forthright_feed import order_book
    try:
        _broker_id("forthright")
        data = order_book(request.args.get("market"), request.args.get("symbol"), _credential_id())
        return jsonify(success=True, data=data)
    except ValueError as exc:
        return jsonify(success=False, error=_public_error(exc, "brokerAccounts.invalidOrder")), 400
    except Exception as exc:
        logger.debug("Forthright depth unavailable (%s)", type(exc).__name__)
        return jsonify(success=False, error="brokerAccounts.forthright.feedUnavailable"), 502


@openapi_brokers_blp.route("/forthright/restrictions", methods=["GET"])
@login_required
def forthright_restrictions():
    return _forthright_action(lambda client: client.restrictions())


@openapi_brokers_blp.route("/forthright/preview", methods=["POST"])
@login_required
def forthright_preview():
    data = request.get_json(silent=True) or {}
    return _forthright_action(lambda client: client.preview(
        symbol=data.get("symbol"), side=data.get("side"), quantity=data.get("quantity"),
        market_type=data.get("marketType"), order_type=data.get("orderType"),
        price=data.get("price") or data.get("limitPrice"),
        reference_price=data.get("referencePrice") or data.get("reference_price"),
        stock_options=data.get("stockOptions"),
    ))


@openapi_brokers_blp.route("/forthright/strategy-orders", methods=["GET"])
@login_required
def forthright_strategy_orders():
    return _forthright_action(lambda client: client.strategy_orders(request.args))


@openapi_brokers_blp.route("/forthright/strategy-orders/cancel", methods=["POST"])
@login_required
@trading_required
@manual_order_idempotency
@trade_service.command()
def forthright_cancel_strategy():
    data = request.get_json(silent=True) or {}
    if not request.headers.get("Idempotency-Key"):
        return jsonify(success=False, error="brokerAccounts.invalidOrder"), 400
    return _forthright_action(lambda client: client.cancel_strategy_order(
        data.get("strategy_relation_id"), data.get("trade_date")))


@openapi_brokers_blp.route("/forthright/amend", methods=["POST"])
@login_required
@trading_required
@manual_order_idempotency
@trade_service.command()
def forthright_amend():
    data = request.get_json(silent=True) or {}
    if not request.headers.get("Idempotency-Key"):
        return jsonify(success=False, error="brokerAccounts.invalidOrder"), 400
    return _forthright_action(lambda client: client.amend_order(
        data.get("order_id"), data.get("quantity"), data.get("price")))


@openapi_brokers_blp.after_request
def protect_credential_response(response):
    from app.utils.structured_redaction import redact_structured_secrets
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Pragma'] = 'no-cache'
    if response.is_json:
        response.set_data(json.dumps(redact_structured_secrets(response.get_json()), ensure_ascii=False))
    return response
