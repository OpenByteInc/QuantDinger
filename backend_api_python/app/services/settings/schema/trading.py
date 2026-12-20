"""Declarative trading settings exposed by the administrator API."""

from app.markets.registry import market_options
from app.services.settings.forthright_gateways import KEYS as FORTHRIGHT_KEYS
from app.utils.trading_venue_visibility import TRADING_VENUE_IDS, trading_venue_options


SCHEMA = {
    'trading': {
        'title': 'settings.group.trading',
        'icon': 'stock',
        'order': 3,
        'items': [
            {
                'key': 'EQUITY_QUOTE_MAX_AGE_MINUTES',
                'label': 'settings.field.EQUITY_QUOTE_MAX_AGE_MINUTES',
                'type': 'number',
                'default': '16',
                'min': 1,
                'max': 60,
                'precision': 0,
                'description': 'settings.desc.EQUITY_QUOTE_MAX_AGE_MINUTES'
            },
            {
                'key': 'AGENT_LIVE_TRADING_ENABLED',
                'label': 'settings.field.AGENT_LIVE_TRADING_ENABLED',
                'type': 'boolean',
                'default': 'True',
                'description': 'settings.desc.AGENT_LIVE_TRADING_ENABLED'
            },
            {
                'key': 'MAKER_WAIT_SEC',
                'label': 'settings.field.MAKER_WAIT_SEC',
                'type': 'number',
                'default': '10',
                'description': 'settings.desc.MAKER_WAIT_SEC'
            },
            {
                'key': 'MAKER_OFFSET_BPS',
                'label': 'settings.field.MAKER_OFFSET_BPS',
                'type': 'number',
                'default': '2',
                'description': 'settings.desc.MAKER_OFFSET_BPS'
            },
        ]
    },

    'strategy_runtime': {
        'title': 'settings.group.strategy_runtime',
        'icon': 'cluster',
        'order': 3.25,
        'items': [
            {
                'key': 'AGENT_JOBS_MAX_WORKERS',
                'label': 'settings.field.AGENT_JOBS_MAX_WORKERS',
                'type': 'number',
                'default': '4',
                'description': 'settings.desc.AGENT_JOBS_MAX_WORKERS'
            },
            {
                'key': 'STRATEGY_MAX_ACTIVE',
                'label': 'settings.field.STRATEGY_MAX_ACTIVE',
                'type': 'number',
                'default': '3000',
                'description': 'settings.desc.STRATEGY_MAX_ACTIVE',
            },
            {
                'key': 'STRATEGY_EVALUATOR_THREADS',
                'label': 'settings.field.STRATEGY_EVALUATOR_THREADS',
                'type': 'number',
                'default': '16',
                'description': 'settings.desc.STRATEGY_EVALUATOR_THREADS',
            },
            {
                'key': 'STRATEGY_EVALUATION_BATCH_SIZE',
                'label': 'settings.field.STRATEGY_EVALUATION_BATCH_SIZE',
                'type': 'number',
                'default': '250',
                'description': 'settings.desc.STRATEGY_EVALUATION_BATCH_SIZE',
            },
            {
                'key': 'STRATEGY_EVALUATOR_BATCH_WORKERS',
                'label': 'settings.field.STRATEGY_EVALUATOR_BATCH_WORKERS',
                'type': 'number',
                'default': '16',
                'description': 'settings.desc.STRATEGY_EVALUATOR_BATCH_WORKERS',
            },
            {
                'key': 'STRATEGY_EVALUATION_TIMEOUT_SEC',
                'label': 'settings.field.STRATEGY_EVALUATION_TIMEOUT_SEC',
                'type': 'number',
                'default': '90',
                'description': 'settings.desc.STRATEGY_EVALUATION_TIMEOUT_SEC',
            },
            {
                'key': 'BAR_CLOSE_EVENT_GRACE_SEC',
                'label': 'settings.field.BAR_CLOSE_EVENT_GRACE_SEC',
                'type': 'number',
                'default': '0.5',
                'description': 'settings.desc.BAR_CLOSE_EVENT_GRACE_SEC',
            },
        ]
    },

    'market_modules': {
        'title': 'Market Modules',
        'icon': 'appstore',
        'order': 3.5,
        'items': [
            {
                'key': 'ENABLED_MARKETS',
                'label': 'Enabled Markets',
                'type': 'market_multiselect',
                'default': '',
                'options': market_options(),
                'description': 'Markets exposed to research, strategy, market data, Agent API, and live-trading entry points. Saved as ENABLED_MARKETS in .env for backward compatibility. Empty = whitelist disabled and legacy SHOW_* flags apply.'
            },
            {
                'key': 'ENABLED_TRADING_VENUES',
                'label': 'Enabled Brokers and Exchanges',
                'type': 'venue_multiselect',
                'default': ','.join(TRADING_VENUE_IDS),
                'options': trading_venue_options(),
                'required': False,
                'description': 'Brokers and exchanges exposed to account management, quick trading, strategy deployment, and order execution. An empty selection disables every live trading venue.'
            },
            *[{
                'key': key, 'type': 'text', 'default': '', 'required': False,
                'label': f'settings.field.{key}', 'description': f'settings.desc.{key}',
            } for key in FORTHRIGHT_KEYS],
        ]
    },
}
