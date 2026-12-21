"""
Settings API — read and write .env configuration.

Admin-only endpoints for system configuration management.
"""
import os
import re
from flask import jsonify, request
from app.openapi.blueprint import HumanBlueprint as Blueprint
from app.utils.logger import get_logger
from app.utils.config_loader import clear_config_cache
from app.utils.auth import login_required, admin_required
from app.services.settings.branding import build_brand_config
from app.services.settings.env_file import read_env_file, write_env_file
from app.utils.redaction import redact_secrets
from app.services.settings.runtime import reload_runtime_env, refresh_runtime_services
from app.services.settings.capabilities import get_feature_flags
from app.utils.trading_venue_visibility import (
    enabled_trading_venues,
)

from app.services.settings.schema import CONFIG_SCHEMA
from app.services.settings.schema.policy import (
    ADVANCED_KEYS,
    FIXED_TOKEN_IDENTIFIERS,
    DEPLOYMENT_ONLY_SETTINGS,
    RESTART_REQUIRED_SETTINGS,
    STRATEGY_RUNTIME_SETTINGS as STRATEGY_RUNTIME_SETTINGS,
    TRADING_RUNTIME_SETTINGS as TRADING_RUNTIME_SETTINGS,
    AGENT_RUNTIME_SETTINGS as AGENT_RUNTIME_SETTINGS,
)

logger = get_logger(__name__)

settings_blp = Blueprint('settings', __name__)


@settings_blp.route('/ai-token-billing', methods=['GET', 'PUT'])
@login_required
@admin_required
def ai_token_billing_settings():
    from app.services.ai_token_catalog import load_catalog, public_catalog, save_catalog
    from app.services.ai_token_pricing import MeteringError
    try:
        data = save_catalog(request.get_json() or {}) if request.method == 'PUT' else public_catalog(load_catalog())
        return jsonify({'code': 1, 'msg': 'success', 'data': data})
    except MeteringError as exc:
        return jsonify({'code': 0, 'msg': exc.public_code, 'data': exc.details}), 400
    except (ValueError, TypeError, KeyError):
        return jsonify({'code': 0, 'msg': 'invalid_catalog', 'data': None}), 400


@settings_blp.route('/ai-token-billing/discover', methods=['POST'])
@login_required
@admin_required
def ai_token_billing_discover():
    from app.services.ai_token_admin import discover_models
    from app.services.ai_token_pricing import MeteringError, MODEL_DISCOVERY_ERROR_CODES
    try:
        payload = request.get_json() or {}
        data = discover_models(payload.get('channel_id'), payload.get('pricing'), payload.get('draft'))
        return jsonify({'code': 1, 'msg': 'success', 'data': data})
    except MeteringError as exc:
        from app.utils.public_errors import public_error_message
        code = public_error_message(exc, MODEL_DISCOVERY_ERROR_CODES, 'model_discovery_failed')
        return jsonify({'code': 0, 'msg': code, 'data': None}), 400
    except Exception:
        # Provider errors can contain credentials; do not return their bodies.
        return jsonify({'code': 0, 'msg': 'model_discovery_failed', 'data': None}), 400


@settings_blp.route('/ai-token-billing/import', methods=['GET'])
@login_required
@admin_required
def ai_token_billing_import():
    from app.services.ai_token_admin import import_configured_channels
    return jsonify({'code': 1, 'msg': 'success', 'data': import_configured_channels()})


@settings_blp.route('/ai-token-billing/recommend', methods=['POST'])
@login_required
@admin_required
def ai_token_billing_recommend():
    from app.services.ai_token_pricing import recommend_rates, MeteringError
    data = request.get_json() or {}
    try:
        rates = recommend_rates(data['costs'], data['credits_per_usd'], data['markup'], data.get('payment_fee_percent', '0'))
        return jsonify({'code': 1, 'msg': 'success', 'data': rates})
    except (MeteringError, KeyError, TypeError):
        return jsonify({'code': 0, 'msg': 'invalid_pricing_assumption', 'data': None}), 400


@settings_blp.route('/ai-token-billing/usage', methods=['GET'])
@settings_blp.doc(parameters=[
    {'in': 'query', 'name': 'page', 'schema': {'type': 'integer', 'minimum': 1, 'default': 1},
     'description': 'Page number. Supplying either pagination parameter returns items, total, page and page_size; omitting both preserves the legacy latest-50 array.'},
    {'in': 'query', 'name': 'page_size', 'schema': {'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 10},
     'description': 'Records per page, capped at 100. Out-of-range pages resolve to the last available page.'},
])
@login_required
@admin_required
def ai_token_billing_usage():
    """List all users' AI calls; page/page_size opt into full-history pagination."""
    from app.services.ai_token_admin import usage_statement, usage_pagination_options
    return jsonify({'code': 1, 'msg': 'success', 'data': usage_statement(**usage_pagination_options(request.args))})


@settings_blp.route('/ai-token-billing/reconcile', methods=['POST'])
@login_required
@admin_required
def ai_token_billing_reconcile():
    from app.services.ai_token_meter import release_stale_holds
    return jsonify({'code': 1, 'msg': 'success', 'data': {'released': release_stale_holds()}})

def _schema_with_advanced_flags():
    """Return a deep-ish copy of CONFIG_SCHEMA with ``is_advanced`` annotated on
    every item according to ``ADVANCED_KEYS``. Lets the frontend split settings
    into a Basic / Advanced tab without each item needing a manual flag."""
    annotated = {}
    for group_key, group in CONFIG_SCHEMA.items():
        items = []
        for item in group.get('items', []):
            new_item = dict(item)
            new_item['is_advanced'] = item['key'] in ADVANCED_KEYS
            if item['key'] in FIXED_TOKEN_IDENTIFIERS:
                new_item['readonly'] = True
                new_item['source'] = 'deployment'
            items.append(new_item)
        annotated[group_key] = {**group, 'items': items}
    return annotated


def _effective_schema(env_values=None):
    """Return only operator-safe settings curated for the admin UI.

    Deployment, database, container, and observability variables remain in the
    dotenv file because changing them from a running application cannot be
    applied safely or atomically.
    """
    values = env_values if env_values is not None else read_env_file()
    schema = _schema_with_advanced_flags()
    # Connection, model choice and limits have one owner: the AI catalogue.
    ai_runtime_keys = {
        'JEV_ENABLED', 'JEV_API_KEY', 'JEV_BASE_URL', 'JEV_MODEL',
        'JEV_TIMEOUT', 'JEV_TIMEOUT_SECONDS', 'JEV_MIN_CONFIDENCE',
        'AI_DECISION_TIMEOUT_SECONDS', 'AI_DECISION_PROVIDER', 'NACE_API_KEY', 'NACE_DEFAULT_DECISION_MODEL',
        'AI_ANALYSIS_CONSENSUS_TIMEFRAMES', 'ENABLE_AI_ENSEMBLE', 'AI_ENSEMBLE_MODELS',
    }
    if 'ai' in schema:
        schema['ai']['items'] = [item for item in schema['ai']['items']
                                 if item['key'] in ai_runtime_keys or item['key'].startswith('JEV_')]
    if not get_feature_flags(values)['billing_enabled']:
        schema.pop('billing', None)
    return schema


@settings_blp.route('/schema', methods=['GET'])
@login_required
@admin_required
def get_settings_schema():
    """Return settings schema definition (admin only)."""
    return jsonify({
        'code': 1,
        'msg': 'success',
        'data': _effective_schema(read_env_file())
    })


@settings_blp.route('/public-config', methods=['GET'])
@login_required
def get_public_config():
    """Return non-sensitive config values needed by frontend widgets."""
    from app.config.data_sources import CryptoPublicConfig
    env_values = read_env_file()
    feature_flags = get_feature_flags(env_values)
    return jsonify({
        'code': 1,
        'data': {
            'crypto_public_default_exchange': (CryptoPublicConfig.DEFAULT_EXCHANGE or 'binance').lower(),
            'enabled_trading_venues': sorted(enabled_trading_venues(env_values)),
            **feature_flags,
        }
    })


@settings_blp.route('/brand-config', methods=['GET'])
def get_brand_config():
    """Public, no-auth endpoint exposing branding / legal / contact info.

    Drives the frontend's logo, footer, social links, legal modals and version
    label entirely from backend ENV vars so operators can rebrand a deployment
    by editing ``.env`` (or the Settings page) — no frontend rebuild required.

    Empty ENV values fall back to the bundled QuantDinger defaults so a fresh
    install still ships with working links instead of blanks.
    """
    config = build_brand_config()
    try:
        from app.services.settings.advertisements import public_advertisements
        config['advertisements'] = public_advertisements()
    except Exception:
        logger.warning('Advertisement configuration unavailable', exc_info=True)
        config['advertisements'] = []
    return jsonify({
        'code': 1,
        'msg': 'success',
        'data': config
    })


@settings_blp.route('/advertisements', methods=['GET', 'PUT'])
@login_required
@admin_required
def advertisements():
    from app.services.settings.advertisements import read_advertisements, save_advertisements
    try:
        if request.method == 'GET':
            data = read_advertisements()
        else:
            payload = request.get_json(silent=True)
            if not isinstance(payload, dict):
                raise ValueError('advertisements.invalid')
            data = save_advertisements(payload.get('items'), payload.get('revision'))
        return jsonify({'code': 1, 'msg': 'success', 'data': data})
    except ValueError as exc:
        if str(exc) == 'advertisements.conflict':
            return jsonify({'code': 0, 'msg': 'advertisements.conflict', 'data': None}), 409
        return jsonify({'code': 0, 'msg': 'advertisements.invalid', 'data': None}), 400
    except Exception:
        logger.exception('Advertisement settings request failed')
        return jsonify({'code': 0, 'msg': 'advertisements.failed', 'data': None}), 500


@settings_blp.route('/values', methods=['GET'])
@login_required
@admin_required
def get_settings_values():
    """Return current settings values without exposing stored secrets."""
    env_values = read_env_file()
    
    schema = _effective_schema(env_values)
    result = {}
    for group_key, group in schema.items():
        result[group_key] = {}
        for item in group['items']:
            key = item['key']
            if item['type'] == 'password':
                value = env_values.get(key, '')
                result[group_key][key] = ''
                result[group_key][f'{key}_configured'] = bool(value)
            else:
                result[group_key][key] = env_values.get(key, item.get('default', ''))
    
    return jsonify({
        'code': 1,
        'msg': 'success',
        'data': result
    })


@settings_blp.route('/market-catalog', methods=['GET'])
@login_required
@admin_required
def get_market_catalog():
    """Return market catalog coverage and the latest synchronization state."""
    try:
        from app.services.market_catalog_sync import get_market_catalog_overview
        return jsonify({
            'code': 1,
            'msg': 'success',
            'data': get_market_catalog_overview(),
        })
    except Exception as exc:
        logger.error("Failed to load market catalog overview: %s", exc, exc_info=True)
        return jsonify({'code': 0, 'msg': str(exc)}), 500


@settings_blp.route('/market-catalog/sync', methods=['POST'])
@login_required
@admin_required
def sync_market_catalog():
    """Start a non-blocking sync of venue products and instrument specifications."""
    try:
        from app.services.market_catalog_sync import start_market_catalog_sync
        result = start_market_catalog_sync('manual')
        if not result.get('started'):
            return jsonify({
                'code': 0,
                'msg': result.get('reason', 'already_running'),
                'data': result,
            }), 409
        return jsonify({'code': 1, 'msg': 'started', 'data': result}), 202
    except Exception as exc:
        logger.error("Failed to start market catalog sync: %s", exc, exc_info=True)
        return jsonify({'code': 0, 'msg': str(exc)}), 500


@settings_blp.route('/instrument-catalog', methods=['GET'])
@login_required
@admin_required
def instrument_catalog():
    """Get instrument specifications.

    Matches codes, source names and active aliases across Simplified and
    Traditional Chinese. Display names follow X-App-Lang (or language /
    Accept-Language); name_original retains the catalog source name.
    Board lots and other trading specifications remain source-defined.
    """
    from app.services.market.instrument_catalog import list_instrument_catalog
    from app.services.market.names import request_localized_names
    try:
        data = list_instrument_catalog(request.args.get('market', 'Futures'),
                                       request.args.get('keyword', ''),
                                       request.args.get('page', 1), request.args.get('page_size', 30))
        data['items'] = request_localized_names(data['items'])
        return jsonify({'code': 1, 'msg': 'success', 'data': data})
    except ValueError:
        return jsonify({'code': 0, 'msg': 'brokerAccounts.invalidOrder'}), 400
    except Exception:
        logger.exception('Instrument catalog read failed')
        return jsonify({'code': 0, 'msg': 'brokerAccounts.positionsLoadFailed'}), 500


@settings_blp.route('/save', methods=['POST'])
@login_required
@admin_required
def save_settings():
    """Save settings to .env (admin only)."""
    try:
        data = request.get_json()
        if not isinstance(data, dict) or not data:
            return jsonify({'code': 0, 'msg': 'Invalid request payload'}), 400

        requested_keys = {
            key
            for group_values in data.values()
            if isinstance(group_values, dict)
            for key in group_values
        }
        blocked_keys = sorted(DEPLOYMENT_ONLY_SETTINGS.intersection(requested_keys))
        if blocked_keys:
            logger.warning(
                "Rejected settings API update for deployment-only keys: %s",
                ', '.join(blocked_keys),
            )
            return jsonify({
                'code': 0,
                'msg': 'settings.deploymentOnlySetting',
                'data': {'keys': blocked_keys},
            }), 400
        
        current_env = read_env_file()
        effective_schema = _effective_schema(current_env)
        
        updates = {}
        for group_key, group_values in data.items():
            if group_key not in effective_schema:
                continue
            
            for item in effective_schema[group_key]['items']:
                key = item['key']
                if key in group_values:
                    new_value = group_values[key]
                    
                    if new_value is None or new_value == '':
                        if not item.get('required', True):
                            updates[key] = ''
                    else:
                        updates[key] = str(new_value)

        if 'EQUITY_QUOTE_MAX_AGE_MINUTES' in updates:
            from app.services.strategy_runtime.price_freshness import parse_equity_quote_max_age_minutes
            try:
                updates['EQUITY_QUOTE_MAX_AGE_MINUTES'] = str(parse_equity_quote_max_age_minutes(
                    updates['EQUITY_QUOTE_MAX_AGE_MINUTES']
                ))
            except (TypeError, ValueError):
                return jsonify({'code': 0, 'msg': 'settings.invalidEquityQuoteMaxAge'}), 400

        if any(key.startswith('CREDITS_TOPUP_') for key in updates):
            from app.services.billing_purchase import topup_config
            if 'credits_per_usd' not in topup_config({**os.environ, **current_env, **updates}):
                return jsonify({'code': 0, 'msg': 'settings.invalidPositiveValue'}), 400

        if 'REFERRAL_REWARD_RATES' in updates:
            try:
                rate_tokens = [token for token in re.split(r'[,，;；\s]+', updates['REFERRAL_REWARD_RATES']) if token]
                rates = [float(token.rstrip('%')) for token in rate_tokens]
                if not rates or len(rates) > 3 or any(rate < 0 or rate > 100 for rate in rates) or sum(rates) > 100:
                    raise ValueError
            except (TypeError, ValueError):
                return jsonify({'code': 0, 'msg': 'settings.invalidReferralRewardRates'}), 400
        for positive_key in ('FREE_USER_STRATEGY_LIMIT', 'REFERRAL_MIN_WITHDRAWAL_USD'):
            if positive_key in updates:
                try:
                    if float(updates[positive_key]) <= 0:
                        raise ValueError
                except (TypeError, ValueError):
                    return jsonify({'code': 0, 'msg': 'settings.invalidPositiveValue'}), 400
        if 'REFERRAL_REWARD_HOLD_DAYS' in updates:
            try:
                hold_days = int(float(updates['REFERRAL_REWARD_HOLD_DAYS']))
                if hold_days < 0 or hold_days > 365:
                    raise ValueError
            except (TypeError, ValueError):
                return jsonify({'code': 0, 'msg': 'settings.invalidRewardHoldDays'}), 400

        admin_email_sync = None
        if 'ADMIN_EMAIL' in updates:
            requested_admin_email = str(updates.get('ADMIN_EMAIL') or '').strip().lower()
            if requested_admin_email and requested_admin_email != 'admin@example.com':
                if not re.match(r'^[^@\s]+@[^@\s]+\.[^@\s]+$', requested_admin_email):
                    return jsonify({'code': 0, 'msg': 'Invalid admin email'}), 400

                from app.services.user_service import get_user_service
                user_service = get_user_service()
                admin_username = str(
                    updates.get('ADMIN_USER')
                    or current_env.get('ADMIN_USER')
                    or os.getenv('ADMIN_USER')
                    or ''
                ).strip()
                if not admin_username:
                    try:
                        from app.config.settings import Config
                        admin_username = str(Config.ADMIN_USER or 'quantdinger')
                    except Exception:
                        admin_username = 'quantdinger'

                admin_user = user_service.get_user_by_username(admin_username)
                if not admin_user:
                    first_id = user_service.get_first_user_id()
                    admin_user = user_service.get_user_by_id(first_id) if first_id is not None else None

                existing = user_service.get_user_by_email(requested_admin_email)
                if existing and admin_user and int(existing.get('id')) != int(admin_user.get('id')):
                    return jsonify({
                        'code': 0,
                        'msg': 'Admin email is already used by another account'
                    }), 409

        updates = {
            key: value
            for key, value in updates.items()
            if str(current_env.get(key, '')) != str(value)
        }

        if not updates:
            return jsonify({
                'code': 1,
                'msg': 'settings.alreadyUpToDate',
                'data': {
                    'updated_keys': [],
                    'restart_required_keys': [],
                    'hot_reloaded_keys': [],
                    'requires_restart': False,
                    'hot_reloaded': False,
                    'services_refreshed': False,
                }
            })
        
        current_env.update(updates)
        
        if write_env_file(current_env):
            restart_keys = sorted(RESTART_REQUIRED_SETTINGS.intersection(updates))
            hot_reload_keys = sorted(set(updates) - set(restart_keys))

            # Runtime reload preserves process-group security roots. Skip the
            # reload entirely when every changed value requires a restart.
            if hot_reload_keys:
                clear_config_cache()
                reload_runtime_env()
                refresh_runtime_services()

            if 'ADMIN_EMAIL' in updates:
                try:
                    from app.services.user_service import get_user_service
                    admin_email_sync = get_user_service().sync_admin_email_from_config(
                        updates.get('ADMIN_EMAIL'),
                        overwrite_existing=True,
                    )
                except Exception as sync_error:
                    logger.warning(f"Failed to sync admin email after settings save: {sync_error}")
                    admin_email_sync = {
                        'synced': False,
                        'reason': 'error',
                    }

            response_data = {
                'updated_keys': list(updates.keys()),
                'restart_required_keys': restart_keys,
                'hot_reloaded_keys': hot_reload_keys,
                'requires_restart': bool(restart_keys),
                'hot_reloaded': bool(hot_reload_keys),
                'services_refreshed': bool(hot_reload_keys)
            }
            if admin_email_sync is not None:
                response_data['admin_email_sync'] = admin_email_sync
            
            return jsonify({
                'code': 1,
                'msg': 'Settings saved successfully',
                'data': response_data
            })
        else:
            return jsonify({'code': 0, 'msg': 'Failed to save settings'})
    
    except Exception as e:
        logger.error(f"Failed to save settings: {e}")
        return jsonify({'code': 0, 'msg': f'Save failed: {str(e)}'})


@settings_blp.route('/openrouter-balance', methods=['GET'])
@login_required
@admin_required
def get_openrouter_balance():
    """Query OpenRouter account balance (admin only)."""
    try:
        import requests
        from app.config.api_keys import APIKeys
        
        api_key = APIKeys.OPENROUTER_API_KEY
        if not api_key:
            return jsonify({
                'code': 0, 
                'msg': 'OpenRouter API key is not configured.',
                'data': None
            })
        
        # https://openrouter.ai/docs#limits
        resp = requests.get(
            'https://openrouter.ai/api/v1/auth/key',
            headers={
                'Authorization': f'Bearer {api_key}',
                'Content-Type': 'application/json'
            },
            timeout=10
        )
        
        if resp.status_code == 200:
            data = resp.json()
            key_data = data.get('data', {})
            usage = key_data.get('usage', 0)
            limit = key_data.get('limit')  # None means no spending limit.
            limit_remaining = key_data.get('limit_remaining')
            is_free_tier = key_data.get('is_free_tier', False)
            rate_limit = key_data.get('rate_limit', {})
            
            return jsonify({
                'code': 1,
                'msg': 'success',
                'data': {
                    'usage': round(usage, 4),  # USD
                    'limit': limit,
                    'limit_remaining': round(limit_remaining, 4) if limit_remaining is not None else None,
                    'is_free_tier': is_free_tier,
                    'rate_limit': rate_limit,
                    'label': key_data.get('label', '')
                }
            })
        elif resp.status_code == 401:
            return jsonify({
                'code': 0,
                'msg': 'The OpenRouter API key is invalid or expired.',
                'data': None
            })
        else:
            return jsonify({
                'code': 0,
                'msg': f'OpenRouter balance request failed (HTTP {resp.status_code}).',
                'data': None
            })
            
    except requests.exceptions.Timeout:
        return jsonify({
            'code': 0,
            'msg': 'OpenRouter balance request timed out. Check the connection and retry.',
            'data': None
        })
    except Exception as e:
        logger.error("OpenRouter balance request failed (%s)", type(e).__name__)
        return jsonify({
            'code': 0,
            'msg': 'Unable to retrieve the OpenRouter balance.',
            'data': None
        })


@settings_blp.route('/test-connection', methods=['POST'])
@login_required
@admin_required
def test_connection():
    """Test third-party API connectivity (admin only)."""
    try:
        data = request.get_json()
        service = data.get('service')
        
        if service == 'openrouter':
            from app.services.llm import LLMProvider, LLMService
            llm = LLMService(provider=LLMProvider.OPENROUTER)
            ok, detail = llm.test_connection(LLMProvider.OPENROUTER)
            return jsonify({'code': 1 if ok else 0, 'msg': detail})
        
        elif service == 'finnhub':
            import requests
            api_key = data.get('api_key') or os.getenv('FINNHUB_API_KEY')
            if not api_key:
                return jsonify({'code': 0, 'msg': 'API key is not configured'})
            resp = requests.get(
                f'https://finnhub.io/api/v1/quote?symbol=AAPL&token={api_key}',
                timeout=10
            )
            if resp.status_code == 200:
                return jsonify({'code': 1, 'msg': 'Finnhub connection successful'})
            else:
                return jsonify({'code': 0, 'msg': f'Finnhub connection failed: {resp.status_code}'})
        
        return jsonify({'code': 0, 'msg': 'Unknown service'})
    
    except Exception as e:
        # The Finnhub endpoint carries the key as a query parameter, and requests
        # embeds the URL in exception text, so scrub before logging/returning it.
        logger.error(f"Connection test failed: {redact_secrets(e)}")
        return jsonify({'code': 0, 'msg': f'Test failed: {redact_secrets(e)}'})

# openapi-compat: legacy import name
settings_bp = settings_blp
