"""
K-line (OHLCV) API routes.
"""
from flask import jsonify, request
from app.openapi.blueprint import HumanBlueprint as Blueprint
import traceback

from app.config import CacheConfig
from app.services.kline import KlineService
from app.services.indicator_market_data import (
    IndicatorMarketDataService,
    normalize_indicator_data_requests,
)
from app.utils.auth import login_required
from app.utils.logger import get_logger
from app.services.market.watchlist import validate_watchlist_pair
from app.services.market_context import MarketContext, SUPPORTED_CRYPTO_EXCHANGE_IDS
from app.utils.request_guard import RequestGuardError, cache_key, guarded_cached
from app.services.market_data_service import market_data
from app.services.market.public_stream import chart_rows, public_chart

logger = get_logger(__name__)

kline_blp = Blueprint('kline', __name__)
kline_service = KlineService()
indicator_market_data_service = IndicatorMarketDataService(kline_service)


def _latest_kline_ttl(timeframe: str) -> int:
    return CacheConfig.KLINE_CACHE_TTL.get((timeframe or "").strip(), 10)


def _guard_policy(timeframe: str, limit: int, before_time):
    if before_time:
        return {
            'ttl_sec': 300,
            'stale_ttl_sec': 1800,
            'timeout_sec': 25,
            'max_concurrent': 6,
        }
    ttl = _latest_kline_ttl(timeframe)
    if limit <= 10:
        return {
            'ttl_sec': ttl,
            'stale_ttl_sec': max(20, ttl * 4),
            'timeout_sec': 8,
            'max_concurrent': 10,
        }
    return {
        'ttl_sec': ttl,
        'stale_ttl_sec': max(60, ttl * 6),
        'timeout_sec': 25,
        'max_concurrent': 10,
    }


@kline_blp.route('/kline', methods=['GET'])
def get_kline():
    """
    Fetch OHLCV k-line bars.

    Query params:
        market: Market type (Crypto, USStock, Forex, Futures)
        symbol: Symbol or ticker
        timeframe: Bar size (1m, 5m, 15m, 30m, 1H, 4H, 1D, 1W)
        limit: Number of bars (default 300)
        before_time: Return bars before this Unix timestamp (optional)
    """
    try:
        market = (request.args.get('market', 'USStock') or '').strip()
        symbol = (request.args.get('symbol', '') or '').strip()
        timeframe = (request.args.get('timeframe', '1D') or '').strip()
        limit = int(request.args.get('limit', 300))
        limit = max(1, min(1000, limit))
        before_time = request.args.get('before_time') or request.args.get('beforeTime')
        exchange_id = (request.args.get('exchange_id') or request.args.get('exchangeId') or '').strip() or None
        market_type = (request.args.get('market_type') or request.args.get('marketType') or '').strip() or None
        instrument_id = (request.args.get('instrument_id') or request.args.get('instrumentId') or '').strip()
        if not symbol:
            return jsonify({
                'code': 0,
                'msg': 'marketData.symbolRequired',
                'data': None
            }), 400

        context = MarketContext.from_mapping({
            'market': market,
            'symbol': symbol,
            'exchange_id': exchange_id,
            'market_type': market_type,
            'instrument_id': instrument_id,
            'timeframe': timeframe,
        }, apply_crypto_defaults=False)
        if market == 'Crypto':
            if context.exchange_id and context.exchange_id not in SUPPORTED_CRYPTO_EXCHANGE_IDS:
                return jsonify({'code': 0, 'msg': 'marketData.unsupportedCryptoExchange', 'data': None}), 400
            symbol = context.symbol
            exchange_id = context.exchange_id or None
            market_type = context.market_type

        if before_time:
            before_time = int(before_time)

        validation_err = validate_watchlist_pair(market, symbol)
        if validation_err:
            return jsonify({'code': 0, 'msg': validation_err, 'data': None}), 400
        
        logger.info(f"Requesting K-lines: {market}:{symbol}, timeframe={timeframe}, limit={limit}")
        
        policy = _guard_policy(timeframe, limit, before_time)
        prefix = market_data.prefix(market, exchange_id, market_type)
        # Keep history, small refreshes and adapters exact. Crypto uses a 300-row single-page cap.
        tail_limit = {"Crypto": 300, "USStock": 500}.get(market, 0)
        share_tail = not before_time and not prefix and 100 <= limit <= tail_limit
        window = tail_limit if share_tail else limit
        cache_status = {}
        klines = guarded_cached(
            cache_key(
                prefix + "indicator_kline_history_v3",
                market, symbol, timeframe, window, before_time or "",
                exchange_id or "", market_type or "", instrument_id,
            ),
            lambda: kline_service.get_kline(
                market=market,
                symbol=symbol,
                timeframe=timeframe,
                limit=window,
                before_time=before_time,
                exchange_id=exchange_id,
                market_type=market_type,
                instrument_id=instrument_id,
            ),
            ttl_sec=policy['ttl_sec'],
            stale_ttl_sec=policy['stale_ttl_sec'],
            timeout_sec=policy['timeout_sec'],
            namespace="indicator_kline",
            cache_if=bool,
            cache_status=cache_status,
            max_concurrent=policy['max_concurrent'],
        )
        
        if not klines:
            msg = 'No data found'
            if market == 'Futures':
                msg = 'brokerAccounts.forthright.feedUnavailable'
            if market == 'Forex' and timeframe == '1m':
                msg = 'Forex 1-minute data requires Tiingo paid subscription'
            elif market == 'Forex' and timeframe in ('1W', '1M'):
                msg = 'No weekly/monthly data available for this period'
            return jsonify({
                'code': 0,
                'msg': msg,
                'data': [],
                'hint': 'tiingo_subscription' if (market == 'Forex' and timeframe == '1m') else None
            })
        
        public = not before_time and public_chart(market, symbol, timeframe, prefix, instrument_id)
        if public:
            klines = chart_rows(klines, market, timeframe)
        if share_tail:
            klines = klines[-limit:]
        return jsonify({
            'code': 1,
            'msg': 'success',
            'data': klines,
            'meta': {
                'market_context': context.as_dict(),
                'bar_count': len(klines),
                'server_feed': bool(prefix),
                'chart_stream': prefix.startswith("fd:") or public,
                'stale': cache_status.get("stale", False),
                'cache': cache_status.get("cache", "miss"),
            },
        })
        
    except ValueError as e:
        return jsonify({
            'code': 0,
            'msg': str(e),
            'data': None,
        }), 400
    except RequestGuardError as e:
        return jsonify({
            'code': 0,
            'msg': str(e),
            'data': None
        }), e.status_code
    except Exception as e:
        logger.error(f"Failed to fetch K-lines: {str(e)}")
        logger.error(traceback.format_exc())
        return jsonify({
            'code': 0,
            'msg': f'Failed to fetch kline data: {str(e)}',
            'data': None
        }), 500


@kline_blp.route('/chart-stream-ticket', methods=['POST'])
@login_required
def chart_stream_ticket():
    """Grant a single-use subscription to one chart or the current user's watchlist."""
    from flask import g
    from app.services.market.public_stream import bar_ticket, watchlist_ticket
    from app.data_sources import DataSourceFactory
    from app.services.market.forthright_stream import chart_ticket

    payload = request.get_json(silent=True)
    ticket = None
    if isinstance(payload, dict):
        market = (DataSourceFactory.normalize_market(str(payload.get('market') or ''))
                  if payload.get("kind") != "watchlist" else "")
        try:
            symbol = str(payload.get('symbol') or '').strip()
            timeframe = str(payload.get('timeframe') or '').strip()
            if payload.get("kind") == "watchlist":
                ticket = watchlist_ticket(g.user_id)
            elif public_chart(market, symbol, timeframe, market_data.prefix(market),
                              payload.get("instrument_id") or payload.get("instrumentId")):
                ticket = bar_ticket(g.user_id, market, symbol, timeframe)
            else:
                ticket = chart_ticket(market, symbol, timeframe)
        except Exception as exc:
            logger.warning("Chart subscription unavailable (%s)", type(exc).__name__)
    return jsonify(code=1, data={"ticket": ticket}), 200, {"Cache-Control": "private, no-store"}


@kline_blp.route('/multi-kline', methods=['POST'])
@login_required
def get_multi_kline_context():
    """Return bounded same-symbol timeframe data for an indicator runtime."""
    try:
        payload = request.get_json(silent=True) or {}
        market = str(payload.get('market') or 'USStock').strip()
        symbol = str(payload.get('symbol') or '').strip()
        base_timeframe = str(
            payload.get('timeframe') or payload.get('base_timeframe') or '1D'
        ).strip()
        exchange_id = str(
            payload.get('exchange_id') or payload.get('exchangeId') or ''
        ).strip() or None
        market_type = str(
            payload.get('market_type') or payload.get('marketType') or ''
        ).strip() or None
        instrument_id = str(
            payload.get('instrument_id') or payload.get('instrumentId') or ''
        ).strip() or None
        base_count = max(1, min(int(payload.get('base_count') or 300), 1000))
        before_time = payload.get('before_time')
        if before_time is not None:
            if isinstance(before_time, bool) or not isinstance(before_time, (int, float)) or before_time <= 0 or before_time > 253402300799:
                raise ValueError('Invalid before_time')
            before_time = int(before_time)
        requests = normalize_indicator_data_requests(payload.get('requests') or [])

        if not symbol:
            return jsonify({'code': 0, 'msg': 'marketData.symbolRequired', 'data': None}), 400
        if not requests:
            return jsonify({
                'code': 1,
                'msg': 'success',
                'data': {
                    'version': 1,
                    'market': market,
                    'symbol': symbol,
                    'timeframe': base_timeframe,
                    'requests': [],
                    'series': {},
                },
            })

        context = MarketContext.from_mapping({
            'market': market,
            'symbol': symbol,
            'exchange_id': exchange_id,
            'market_type': market_type,
            'instrument_id': instrument_id,
            'timeframe': base_timeframe,
        }, apply_crypto_defaults=False)
        if market == 'Crypto':
            if context.exchange_id and context.exchange_id not in SUPPORTED_CRYPTO_EXCHANGE_IDS:
                return jsonify({
                    'code': 0,
                    'msg': 'marketData.unsupportedCryptoExchange',
                    'data': None,
                }), 400
            symbol = context.symbol
            exchange_id = context.exchange_id or None
            market_type = context.market_type

        validation_err = validate_watchlist_pair(market, symbol)
        if validation_err:
            return jsonify({'code': 0, 'msg': validation_err, 'data': None}), 400

        data = indicator_market_data_service.build_context(
            market=market,
            symbol=symbol,
            base_timeframe=base_timeframe,
            base_count=base_count,
            before_time=before_time,
            requests=requests,
            exchange_id=exchange_id,
            market_type=market_type,
            instrument_id=instrument_id,
        )
        return jsonify({'code': 1, 'msg': 'success', 'data': data})
    except ValueError:
        return jsonify({
            'code': 0,
            'msg': 'marketData.invalidRequest',
            'data': None,
        }), 400
    except Exception:
        logger.exception('Failed to fetch indicator multi-timeframe context')
        return jsonify({
            'code': 0,
            'msg': 'marketData.requestFailed',
            'data': None,
        }), 500


# openapi-compat: legacy import name
kline_bp = kline_blp
