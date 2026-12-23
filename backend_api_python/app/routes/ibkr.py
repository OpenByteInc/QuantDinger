"""
Interactive Brokers API Routes

Standalone API endpoints for US stock trading.

Server-side TWS/Gateway sessions are administrator-only. Per-user connection
caches do not establish ownership of the accounts exposed by a shared gateway.
"""

from flask import g, jsonify, request
from app.utils.manual_order_idempotency import manual_order_idempotency
from app.services.trade_service import trade_service
from app.services.account_service import account_service
from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.utils.auth import admin_required, login_required, trading_required

from app.utils.logger import get_logger
from app.utils.broker_order_validation import BrokerOrderValidationError, order_number
from app.utils.broker_session import BrokerSessionRegistry
from app.utils.local_brokers import (
    desktop_broker_cloud_reject_message,
    local_desktop_brokers_allowed,
)
from app.services.ibkr_trading import IBKRClient, IBKRConfig
from app.utils.trading_venue_visibility import is_trading_venue_enabled

logger = get_logger(__name__)

ibkr_blp = Blueprint('ibkr', __name__)

# Per-user client cache keyed by (user_id, 'ibkr')
_sessions = BrokerSessionRegistry('ibkr')


@ibkr_blp.before_request
def _require_ibkr_enabled():
    if not is_trading_venue_enabled('ibkr'):
        return jsonify({"success": False, "error": "brokerAccounts.tradingVenueDisabled"}), 403


def _placeholder_status():
    """Return a stable 'not connected' status when no client exists yet."""
    return {
        "connected": False,
        "host": "",
        "port": 0,
        "client_id": 0,
        "account": "",
    }


def _require_connected_client():
    if not local_desktop_brokers_allowed():
        return None, (
            jsonify({"success": False, "error": desktop_broker_cloud_reject_message()}),
            403,
        )
    client = _sessions.get()
    if client is None or not client.connected:
        return None, (jsonify({"success": False, "error": "Not connected to IBKR"}), 400)
    return client, None


# ==================== Connection Management ====================

@ibkr_blp.route('/status', methods=['GET'])
@login_required
@admin_required
def get_status():
    """Get IBKR connection status."""
    try:
        client = _sessions.get()
        if client is None:
            return jsonify({"success": True, "data": _placeholder_status()})
        return jsonify({
            "success": True,
            "data": client.get_connection_status()
        })
    except Exception as e:
        logger.error(f"Get status failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@ibkr_blp.route('/connect', methods=['POST'])
@login_required
@trading_required
@admin_required
def connect():
    """
    Connect to TWS / IB Gateway.

    Request body:
        host (optional, default 127.0.0.1): TWS/Gateway host
        port (optional, default 7497): TWS Live 7496, TWS Paper 7497, Gateway Live 4001, Gateway Paper 4002
        clientId (optional, default 1): Client ID
        account (optional): Account for multi-account setups
        readonly (optional, default false): Read-only mode
    """
    try:
        if not local_desktop_brokers_allowed():
            return jsonify({
                "success": False,
                "error": desktop_broker_cloud_reject_message(),
            }), 403

        data = request.get_json() or {}

        config = IBKRConfig(
            host=data.get('host', '127.0.0.1'),
            port=int(data.get('port', 7497)),
            client_id=int(data.get('clientId', 1)),
            account=data.get('account', ''),
            readonly=data.get('readonly', False),
            owner_user_id=g.user_id,
        )

        from app.services.ibkr_trading.session import prepared_session
        client = prepared_session(config, IBKRClient)
        success = client.connect()

        if success:
            _sessions.set(client)
            return jsonify({
                "success": True,
                "message": "Connected successfully",
                "data": client.get_connection_status()
            })
        else:
            return jsonify({
                "success": False,
                "error": "Connection failed. Please check if TWS/Gateway is running."
            }), 400

    except ImportError:
        return jsonify({
            "success": False,
            "error": "ib_insync not installed. Run: pip install ib_insync"
        }), 500
    except Exception as e:
        logger.error(f"Connection failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@ibkr_blp.route('/disconnect', methods=['POST'])
@login_required
@trading_required
@admin_required
def disconnect():
    """Disconnect from IBKR."""
    try:
        _sessions.disconnect_current()
        return jsonify({
            "success": True,
            "message": "Disconnected"
        })
    except Exception as e:
        logger.error(f"Disconnect failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


# ==================== Account Queries ====================

@ibkr_blp.route('/account', methods=['GET'])
@login_required
@admin_required
@account_service.read()
def get_account():
    """Get IBKR account information."""
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err

        from app.services.live_trading.order_warmup import schedule_connected_broker_warmup
        schedule_connected_broker_warmup(client, str(request.args.get("symbol") or "").strip())

        return jsonify({
            "success": True,
            "data": client.get_account_summary()
        })
    except Exception as e:
        logger.error(f"Get account info failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@ibkr_blp.route('/positions', methods=['GET'])
@login_required
@admin_required
@account_service.read()
def get_positions():
    """Get IBKR positions."""
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err

        from app.services.market.record_names import enrich_broker_position_names
        positions = enrich_broker_position_names(client.get_positions(), "ibkr")
        return jsonify({
            "success": True,
            "data": positions
        })
    except Exception as e:
        logger.error(f"Get positions failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@ibkr_blp.route('/orders', methods=['GET'])
@login_required
@admin_required
@account_service.read()
def get_orders():
    """Get open IBKR orders."""
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err

        orders = client.get_open_orders(raise_on_error=True)
        return jsonify({
            "success": True,
            "data": orders
        })
    except Exception as e:
        logger.error(f"Get orders failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@ibkr_blp.route('/fills', methods=['GET'])
@login_required
@admin_required
@account_service.read()
def get_fills():
    """Read actual executions; open orders are never transaction history."""
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err
        symbol = str(request.args.get('symbol') or '').strip()
        limit = min(max(int(request.args.get('limit') or 100), 1), 500)
        rows = client.get_executions(symbol, raise_on_error=True)
        fills = []
        for row in rows:
            timestamp = row.get('executed_at')
            fills.append({
                **row,
                'id': row['execution_id'],
                'side': {'BOT': 'buy', 'SLD': 'sell'}.get(str(row.get('side') or '').upper(), str(row.get('side') or '').lower()),
                'filled_qty': row['quantity'],
                'filled_avg_price': row['price'],
                'filled_at': timestamp.isoformat() if hasattr(timestamp, 'isoformat') else timestamp,
                'status': 'filled',
            })
        fills.sort(key=lambda row: str(row.get('filled_at') or ''), reverse=True)
        return jsonify({'success': True, 'data': fills[:limit]})
    except Exception as exc:
        logger.warning('IBKR fills request failed: %s', type(exc).__name__)
        return jsonify({'success': False, 'error': 'brokerAccounts.ordersLoadFailed'}), 500


# ==================== Trading ====================

@ibkr_blp.route('/order', methods=['POST'])
@login_required
@trading_required
@admin_required
@manual_order_idempotency
@trade_service.command()
def place_order():
    """
    Place an IBKR order.

    Request body:
        symbol (required): Ticker, e.g. AAPL
        side (required): buy or sell
        quantity (required): Number of shares
        marketType (optional, default USStock): Market type
        orderType (optional, default market): market or limit
        price (required for limit orders): Limit price
    """
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err

        data = request.get_json() or {}

        # Validate parameters
        symbol = data.get('symbol')
        side = data.get('side')
        try:
            quantity = order_number(data.get('quantity'))
        except BrokerOrderValidationError:
            return jsonify({"success": False, "error": "brokerAccounts.invalidOrder"}), 400

        if not symbol:
            return jsonify({"success": False, "error": "Missing symbol"}), 400
        if not side or side.lower() not in ('buy', 'sell'):
            return jsonify({"success": False, "error": "side must be buy or sell"}), 400
        if not quantity or float(quantity) <= 0:
            return jsonify({"success": False, "error": "quantity must be > 0"}), 400

        market_type = data.get('marketType', 'USStock')
        order_type = data.get('orderType', 'market').lower()

        from app.services.quick_trade.protection_policy import protection_error_code, validate_manual_protection
        try:
            protection = validate_manual_protection(data, exchange_id="ibkr", market_type=market_type)
            price = order_number(data.get("price"), allow_zero=order_type != "limit")
        except ValueError as exc:
            return jsonify({"success": False, "error": protection_error_code(exc, "brokerAccounts.invalidOrder")}), 400
        if order_type not in {"market", "limit"}:
            return jsonify({"success": False, "error": "brokerAccounts.unsupportedOrderType"}), 400
        protection_requested = any(protection.values())
        if protection_requested:
            result = client.place_bracket_order(
                symbol=symbol, side=side, quantity=float(quantity), market_type=market_type,
                limit_price=price if order_type == "limit" else 0,
                take_profit_price=protection["tp_price"], stop_loss_price=protection["sl_price"],
                trailing_stop_pct=protection["trailing_stop_pct"],
            )
        elif order_type == "limit":
            result = client.place_limit_order(
                symbol=symbol, side=side, quantity=float(quantity), price=price, market_type=market_type,
            )
        else:
            result = client.place_market_order(
                symbol=symbol, side=side, quantity=float(quantity), market_type=market_type,
            )

        if result.success:
            return jsonify({
                "success": True,
                "message": result.message,
                "data": {
                    "orderId": result.order_id,
                    "filled": result.filled,
                    "avgPrice": result.avg_price,
                    "status": result.status,
                    "raw": result.raw,
                    "protection_status": result.raw.get("protection_status", "dispatching") if protection_requested else "not_requested",
                    "protection_error": result.raw.get("protection_error", "quickTrade.protection.reviewRequired") if protection_requested else ""
                }
            })
        else:
            return jsonify({
                "success": False,
                "error": result.message
            }), 400

    except Exception as e:
        logger.error(f"Place order failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


@ibkr_blp.route('/order/<int:order_id>', methods=['DELETE'])
@login_required
@trading_required
@admin_required
@trade_service.command()
def cancel_order(order_id: int):
    """Cancel an IBKR order by ID."""
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err

        success = client.cancel_order(order_id)

        if success:
            return jsonify({
                "success": True,
                "message": f"Order {order_id} cancelled"
            })
        else:
            return jsonify({
                "success": False,
                "error": f"Order {order_id} not found"
            }), 404

    except Exception as e:
        logger.error(f"Cancel order failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500


# ==================== Market Data ====================

@ibkr_blp.route('/quote', methods=['GET'])
@login_required
@admin_required
def get_quote():
    """Get real-time IBKR quote (query: symbol, marketType)."""
    try:
        client, err = _require_connected_client()
        if err is not None:
            return err

        symbol = request.args.get('symbol')
        market_type = request.args.get('marketType', 'USStock')

        if not symbol:
            return jsonify({"success": False, "error": "Missing symbol"}), 400

        quote = client.get_quote(symbol, market_type)
        return jsonify(quote)

    except Exception as e:
        logger.error(f"Get quote failed: {e}")
        return jsonify({
            "success": False,
            "error": str(e)
        }), 500

# openapi-compat: legacy import name
ibkr_bp = ibkr_blp
