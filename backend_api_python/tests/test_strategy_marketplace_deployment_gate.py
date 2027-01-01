from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.routes import script_source_routes
from app.services.strategy_v2 import deployment
from app.services.strategy_v2 import storage
from app.services.strategy_v2.contract import StrategyV2ContractError
from app.services.strategy_v2.deployment import StrategyV2DeploymentService
from app.services.strategy_v2.models import InstrumentSpec, StrategyManifest, SubscriptionSpec, UniverseSpec
from app.services.strategy_v2.storage import StrategyBacktestRepository


SOURCE = '''
def initialize(context):
    context.set_universe(["USStock:MSFT"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    pass
'''


@pytest.fixture
def owned_source(monkeypatch):
    instrument = InstrumentSpec('USStock', 'MSFT')
    manifest = StrategyManifest(
        2, 'version-hash', 'cta', UniverseSpec('static', instruments=(instrument,)),
        (SubscriptionSpec(instruments=(instrument,)),), (),
    )
    source = {'id': 31, 'name': 'MSFT', 'code': SOURCE, 'metadata': {}}
    service = MagicMock()
    service.get_source.return_value = source
    service.get_latest_version.side_effect = lambda *a, **kw: {**source, 'id': 131, 'source_id': 31}
    monkeypatch.setattr(deployment, 'get_script_source_service', lambda: service)
    monkeypatch.setattr(deployment, 'inspect_strategy_v2', lambda code: SimpleNamespace(manifest=manifest))
    monkeypatch.setattr(deployment, 'is_live_trading_enabled', lambda: True)
    monkeypatch.setattr(deployment, 'is_trading_venue_enabled', lambda _: True)
    monkeypatch.setattr(
        StrategyV2DeploymentService, '_credential_exchange',
        staticmethod(lambda uid, cid: 'alpaca' if (uid, cid) == (7, 9) else ''),
    )
    db = MagicMock()
    cursor = db.__enter__.return_value.cursor.return_value
    cursor.lastrowid = 55
    monkeypatch.setattr(deployment, 'get_db_connection', lambda: db)
    return service, source, cursor


@pytest.mark.parametrize('mode', ['signal', 'live'])
@pytest.mark.parametrize('origin', ['authored', 'purchased', 'adapted', 'legacy_adapted'])
@pytest.mark.parametrize('strategy_id', [None, 55])
def test_configure_owned_sources_without_a_backtest(owned_source, mode, origin, strategy_id):
    service, source, cursor = owned_source
    cursor.fetchone.return_value = {'execution_mode': mode, 'exchange_config': {'credential_id': 9}}
    if origin != 'authored':
        source['metadata']['from_marketplace'] = True
    if origin in ('adapted', 'legacy_adapted'):
        source['metadata'].update(code_hidden=True, marketplace_adaptation={
            'indicator_id': 8, 'target_instrument': 'USStock:MSFT', 'requires_backtest': origin == 'legacy_adapted',
        })
    saved = StrategyV2DeploymentService().save(
        user_id=7, strategy_id=strategy_id,
        payload={'sourceId': 31, 'initialCapital': 10000, 'executionMode': mode,
                 'credentialId': 9 if mode == 'live' else 0},
    )
    assert saved == 55
    service.get_source.assert_called_once_with(31, user_id=7)
    service.get_latest_version.assert_called_once_with(31, user_id=7)
    queries = [call.args[0] for call in cursor.execute.call_args_list]
    assert all('qd_backtest_runs' not in sql for sql in queries)
    assert ('UPDATE qd_strategies_trading' if strategy_id else 'INSERT INTO qd_strategies_trading') in queries[-1]
    if not strategy_id:
        assert "'stopped'" in queries[-1]
    assert mode in cursor.execute.call_args.args[1]


@pytest.mark.parametrize('failure, expected', [
    ('disabled', 'liveTradingDisabled'), ('foreign', 'sourceNotFound'),
    ('credential', 'credentialRequired'), ('capital', 'invalidInitialCapital'),
    ('venue', 'tradingVenueDisabled'),
])
@pytest.mark.parametrize('origin', ['authored', 'legacy_adapted'])
def test_owned_sources_still_enforce_deployment_checks(owned_source, monkeypatch, failure, expected, origin):
    service, source, cursor = owned_source
    if origin == 'legacy_adapted':
        source['metadata'].update(from_marketplace=True, marketplace_adaptation={'requires_backtest': True})
    if failure == 'foreign':
        service.get_source.return_value = None
    monkeypatch.setattr(deployment, 'is_live_trading_enabled', lambda: failure != 'disabled')
    monkeypatch.setattr(deployment, 'is_trading_venue_enabled', lambda _: failure != 'venue')
    with pytest.raises(StrategyV2ContractError, match=expected):
        StrategyV2DeploymentService().save(
            user_id=7, payload={'sourceId': 31, 'executionMode': 'live',
                                'initialCapital': 0 if failure == 'capital' else 10000,
                                'credentialId': 10 if failure == 'credential' else 9},
        )
    cursor.execute.assert_not_called()


class _BacktestCursor:
    def __init__(self, found):
        self.found = found
        self.params = None

    def execute(self, _sql, params=()):
        self.params = tuple(params)

    def fetchone(self):
        return {'id': 1} if self.found else None

    def close(self):
        return None


class _Db:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return self._cursor


@pytest.mark.parametrize('found, expected', [(False, False), (True, True)])
def test_publish_readiness_lookup_is_bound_to_source_and_code(monkeypatch, found, expected):
    cursor = _BacktestCursor(found)
    monkeypatch.setattr(storage, 'get_db_connection', lambda: _Db(cursor))

    result = StrategyBacktestRepository().has_successful_run(
        user_id=7,
        source_id=27,
        code_hash='current-code-hash',
    )

    assert result is expected
    assert cursor.params == (7, 27, 'current-code-hash')


def test_publish_gate_hashes_the_current_source_code(monkeypatch):
    captured = {}

    class _Repository:
        @staticmethod
        def has_successful_run(**kwargs):
            captured.update(kwargs)
            return True

    monkeypatch.setattr(script_source_routes, 'StrategyBacktestRepository', _Repository)

    assert script_source_routes._has_successful_script_backtest(7, 27, 'print("current")') is True
    assert captured['user_id'] == 7
    assert captured['source_id'] == 27
    assert captured['code_hash'] == '30f859eebed5252de0f02a62779f5e27b2c2add6f8c5cf66dbc3dc949d3e18bf'


def test_publish_gate_uses_the_same_fingerprint_as_backtest_compilation(monkeypatch):
    captured = {}

    class _Repository:
        @staticmethod
        def has_successful_run(**kwargs):
            captured.update(kwargs)
            return True

    monkeypatch.setattr(script_source_routes, 'StrategyBacktestRepository', _Repository)

    source_with_editor_whitespace = f'\n{SOURCE}\n\n'
    assert script_source_routes._has_successful_script_backtest(
        7,
        27,
        source_with_editor_whitespace,
    ) is True
    assert captured['code_hash'] == script_source_routes.inspect_strategy_v2(
        source_with_editor_whitespace,
    ).manifest.code_hash
