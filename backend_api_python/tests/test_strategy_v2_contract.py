import time

import pytest

from app.services.strategy_v2 import contract as strategy_contract
from app.services.strategy_v2 import StrategyV2ContractError, compile_strategy_v2, parse_instrument


def test_initialize_execution_is_bounded(monkeypatch):
    code = '''
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1d")
    while True:
        pass

def handle_data(context, data):
    pass
'''
    monkeypatch.setattr(strategy_contract, "STRATEGY_COMPILE_TIMEOUT_SECONDS", 0.05)

    started = time.monotonic()
    with pytest.raises(StrategyV2ContractError, match="timed out"):
        compile_strategy_v2(code)
    assert time.monotonic() - started < 3


def test_isolated_initialize_has_a_mandatory_memory_limit():
    code = '''
def initialize(context):
    g.payload = bytearray(256 * 1024 * 1024)
    context.set_universe(["USStock:AAPL"])

def handle_data(context, data):
    pass
'''
    result = strategy_contract.safe_discover_strategy_isolated(
        code,
        timeout=5,
        max_memory_mb=128,
    )

    assert result["success"] is False
    assert "memory" in str(result["error"]).lower() or "resource limit" in str(result["error"]).lower()


def test_strategy_source_size_limit_is_enforced_by_central_compiler(monkeypatch):
    def should_not_start_sandbox(*_args, **_kwargs):
        raise AssertionError("oversized source reached the sandbox")

    monkeypatch.setattr(
        strategy_contract,
        "safe_discover_strategy_isolated",
        should_not_start_sandbox,
    )
    code = "#" * (strategy_contract.MAX_STRATEGY_SOURCE_BYTES + 1)
    with pytest.raises(StrategyV2ContractError, match="strategyV2.codeTooLarge:512KiB"):
        compile_strategy_v2(code)


def test_parent_module_loader_rejects_executable_top_level_code():
    code = '''
values = [item for item in range(10)]

def initialize(context):
    context.set_universe(["USStock:AAPL"])

def handle_data(context, data):
    pass
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.topLevelValueMustBeLiteral"):
        compile_strategy_v2(code)


def test_parent_module_loader_rejects_executable_function_annotations():
    code = '''
def initialize(context: bytearray(256 * 1024 * 1024)):
    context.set_universe(["USStock:AAPL"])

def handle_data(context, data):
    pass
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.functionAnnotationInvalid"):
        compile_strategy_v2(code)


def test_isolated_initialize_state_is_replayed_into_runtime_namespace():
    code = '''
def initialize(context):
    g.symbol = "Crypto:BTC/USDT@spot"
    g.levels = (1, 2, 3)
    context.set_universe([g.symbol])
    context.subscribe(frequency="1m", fields=["close"])
    context.set_warmup(12)

def handle_data(context, data):
    pass
'''
    program = compile_strategy_v2(code)

    assert program.state.symbol == "Crypto:BTC/USDT@spot"
    assert program.state.levels == (1, 2, 3)
    assert program.manifest.warmup_bars == 12

    program.state.levels = program.state.levels + (4,)
    second_program = compile_strategy_v2(code)
    assert second_program.state.levels == (1, 2, 3)


def test_dataframe_result_cannot_be_used_as_a_boolean_condition():
    code = '''
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1m")

def handle_data(context, data):
    bars = get_history(10, "1m", "close", "USStock:AAPL")
    if not bars:
        return
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.dataframeTruthAmbiguous"):
        compile_strategy_v2(code)


def test_dataframe_result_explicit_length_check_is_allowed():
    code = '''
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1m")

def handle_data(context, data):
    bars = get_history(10, "1m", "close", "USStock:AAPL")
    if len(bars) == 0:
        return
'''
    assert compile_strategy_v2(code).manifest.primary_frequency == "1m"


def test_contract_rejects_symbol_in_get_history_count_position():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:ZEC/USDT@swap"])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    symbol = "Crypto:ZEC/USDT@swap"
    get_history(symbol, "30m", ["close"], [symbol])
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.apiCallInvalid:get_history:expectedCountFirst"):
        compile_strategy_v2(code)


def test_contract_rejects_reversed_data_history_arguments():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:ZEC/USDT@spot"])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    symbol = "Crypto:ZEC/USDT@spot"
    data.history(200, symbol, ["close", "high", "low"])
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.apiCallInvalid:data.history:expectedSymbolsThenCount"):
        compile_strategy_v2(code)


def test_contract_rejects_context_passed_to_global_order_helper():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:ZEC/USDT@spot"])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    symbol = "Crypto:ZEC/USDT@spot"
    order_target_percent(context, 1.0, symbol)
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.apiCallInvalid:order_target_percent:expectedSymbolAndValue"):
        compile_strategy_v2(code)


def test_contract_rejects_unsupported_order_protection_keyword():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@swap"])
    context.subscribe(frequency="1m")

def handle_data(context, data):
    order_target_percent("Crypto:BTC/USDT@swap", 0.1, stop_loss=75000)
'''

    with pytest.raises(
        StrategyV2ContractError,
        match="strategyV2.apiCallInvalid:order_target_percent:unsupportedArgument:stop_loss",
    ):
        compile_strategy_v2(code)


def test_contract_rejects_symbol_index_on_single_history_dataframe():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:ZEC/USDT@spot"])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    symbol = "Crypto:ZEC/USDT@spot"
    history_data = get_history(
        count=200,
        frequency="30m",
        field=["close", "high", "low"],
        security_list=[symbol],
    )
    close = history_data[symbol]["close"]
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.apiCallInvalid:history:singleSymbolResultIsDataFrame"):
        compile_strategy_v2(code)


def test_contract_rejects_plural_fields_keyword_for_get_history():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:ZEC/USDT@spot"])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    get_history(
        count=200,
        frequency="30m",
        fields=["close", "high", "low"],
        security_list=["Crypto:ZEC/USDT@spot"],
    )
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.apiCallInvalid:get_history:unsupportedArgument:fields"):
        compile_strategy_v2(code)


def test_contract_rejects_chained_symbol_index_on_single_history_dataframe():
    code = '''
def initialize(context):
    g.symbol = "Crypto:ZEC/USDT@spot"
    context.set_universe([g.symbol])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    bars = get_history(
        80,
        frequency="30m",
        field=None,
        security_list=[g.symbol],
    )[g.symbol]
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.apiCallInvalid:history:singleSymbolResultIsDataFrame"):
        compile_strategy_v2(code)


def test_contract_accepts_canonical_history_and_order_calls():
    code = '''
def initialize(context):
    g.symbol = "Crypto:ZEC/USDT@spot"
    context.set_universe([g.symbol])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    bars = data.history(g.symbol, count=200, fields=["close", "high", "low"])
    if len(bars) < 20:
        return
    order_target_percent(g.symbol, 1.0, reason="entry")
'''
    assert compile_strategy_v2(code).manifest.primary_frequency == "30m"


@pytest.mark.parametrize(
    "invalid_access",
    [
        '"amount" in position',
        'position["amount"] > 0',
        'position.get("amount", 0) > 0',
    ],
)
def test_contract_rejects_dictionary_access_on_position_object(invalid_access):
    code = f'''
def initialize(context):
    context.set_universe(["Crypto:ZEC/USDT@spot"])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    position = get_position("Crypto:ZEC/USDT@spot")
    if {invalid_access}:
        return
'''
    with pytest.raises(StrategyV2ContractError, match="strategyV2.apiCallInvalid:get_position:returnsPositionObject"):
        compile_strategy_v2(code)


def test_contract_accepts_position_object_attributes():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:ZEC/USDT@spot"])
    context.subscribe(frequency="30m")

def handle_data(context, data):
    position = get_position("Crypto:ZEC/USDT@spot")
    if float(position.amount or 0.0) > 0:
        order_target_percent("Crypto:ZEC/USDT@spot", 0.0)
'''
    assert compile_strategy_v2(code).manifest.primary_frequency == "30m"


def test_contract_rejects_undefined_get_current_data_api():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:SOL/USDT@spot"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    price = get_current_data()["Crypto:SOL/USDT@spot"].close
'''
    with pytest.raises(
        StrategyV2ContractError,
        match=r"strategyV2.apiCallInvalid:get_current_data:use:data\.current",
    ):
        compile_strategy_v2(code)


@pytest.mark.parametrize("attribute", ["quantity", "cost_basis"])
def test_contract_rejects_legacy_position_attributes(attribute):
    code = f'''
def initialize(context):
    context.set_universe(["Crypto:SOL/USDT@spot"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    position = get_position("Crypto:SOL/USDT@spot")
    if position.{attribute} > 0:
        return
'''
    with pytest.raises(
        StrategyV2ContractError,
        match=rf"strategyV2.apiCallInvalid:get_position:unsupportedAttribute:{attribute}",
    ):
        compile_strategy_v2(code)


def test_contract_accepts_data_current_for_scalar_price():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:SOL/USDT@spot"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    price = data.current("Crypto:SOL/USDT@spot", "close")
    if price <= 0:
        return
'''
    assert compile_strategy_v2(code).manifest.primary_frequency == "1d"


def test_contract_rejects_other_undefined_global_calls_before_runtime():
    code = '''
def initialize(context):
    context.set_universe(["Crypto:SOL/USDT@spot"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    price = mystery_price("Crypto:SOL/USDT@spot")
'''
    with pytest.raises(
        StrategyV2ContractError,
        match="strategyV2.apiCallInvalid:mystery_price:undefinedGlobal",
    ):
        compile_strategy_v2(code)


def test_contract_accepts_user_defined_helper_calls():
    code = '''
def latest_price(data, symbol):
    return data.current(symbol, "close")

def initialize(context):
    context.set_universe(["Crypto:SOL/USDT@spot"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    price = latest_price(data, "Crypto:SOL/USDT@spot")
    if price <= 0:
        return
'''
    assert compile_strategy_v2(code).manifest.primary_frequency == "1d"


def test_contract_rejects_runtime_params_during_initialize_discovery():
    code = '''
def initialize(context):
    frequency = context.params.get("frequency", "1d")
    context.set_universe(["Crypto:SOL/USDT@spot"])
    context.subscribe(frequency=frequency)

def handle_data(context, data):
    pass
'''
    with pytest.raises(
        StrategyV2ContractError,
        match="strategyV2.initializeParamsUnavailable",
    ):
        compile_strategy_v2(code)


def test_contract_accepts_runtime_params_inside_handler():
    code = '''
# @param target_pct float 0.5 Target allocation
def initialize(context):
    context.set_universe(["Crypto:SOL/USDT@spot"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    target_pct = float(context.params.get("target_pct", 0.5))
    if target_pct > 0:
        order_target_percent("Crypto:SOL/USDT@spot", target_pct)
'''
    assert compile_strategy_v2(code).manifest.primary_frequency == "1d"


def test_instrument_parser_normalizes_ptrade_and_crypto_symbols():
    assert parse_instrument("600519.XSHG").key == "CNStock:600519.SH"
    assert parse_instrument("USStock:MSFT").key == "USStock:MSFT"
    assert parse_instrument("Crypto:BTCUSDT@okx:swap").key == "Crypto:BTC/USDT@okx:swap"
    assert parse_instrument("Crypto:BTC/USDT@swap").key == "Crypto:BTC/USDT@swap"


def test_manifest_discovers_static_multi_asset_strategy_and_schedule():
    code = """
def initialize(context):
    g.sec_dict = {
        "000063.XSHE": {"amount": 10000},
        "600519.XSHG": {"amount": 20000},
    }
    context.set_universe(list(g.sec_dict.keys()))
    context.subscribe(frequency="1d")
    context.set_warmup(60)
    run_daily(rebalance, time="09:35")

def rebalance(context, data=None):
    pass
"""
    compiled = compile_strategy_v2(code)
    manifest = compiled.manifest

    assert manifest.api_version == 2
    assert manifest.strategy_type == "portfolio"
    assert [item.symbol for item in manifest.universe.instruments] == ["000063.SZ", "600519.SH"]
    assert manifest.primary_frequency == "1d"
    assert manifest.warmup_bars == 60
    assert manifest.schedules[0].callback == "rebalance"
    assert manifest.schedules[0].time == "09:35"


def test_manifest_discovers_dynamic_index_universe_and_dependencies():
    code = """
def initialize(context):
    context.set_universe(index="000300.XBHS")
    context.subscribe(frequency="1d")
    run_weekly(rebalance, weekday=1, time="09:40")

def rebalance(context, data):
    scores = factor(["RSI", "ROE"])
    fundamentals = get_fundamentals(["PE", "PB"])
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.strategy_type == "portfolio"
    assert manifest.universe.kind == "dynamic"
    assert manifest.universe.reference == "CNStock:000300.SH"
    assert manifest.factor_dependencies == ("ROE", "RSI")
    assert manifest.fundamental_dependencies == ("PB", "PE")
    assert manifest.schedules[0].frequency == "weekly"


def test_manifest_discovers_named_universe_pool():
    code = """
def initialize(context):
    context.set_universe(pool="sp500")
    context.subscribe(frequency="1d")
    run_weekly(rebalance)

def rebalance(context, data):
    for symbol in get_universe_stocks():
        order_target_percent(symbol, 0.0)
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.strategy_type == "portfolio"
    assert manifest.universe.kind == "dynamic"
    assert manifest.universe.reference == "POOL:sp500"


def test_manifest_preserves_declared_leverage_limit():
    code = """
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@okx:swap"])
    context.subscribe(frequency="1h")
    context.allow_leverage(5)

def handle_data(context, data):
    pass
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.strategy_type == "cta"
    assert manifest.leverage_allowed is True
    assert manifest.max_leverage == 5
    assert manifest.primary_frequency == "1h"


def test_gate_hk_exchange_stock_keeps_canonical_live_identity():
    code = """
def initialize(context):
    context.set_universe(["Crypto:00700/HKD@gate:spot"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    pass
"""
    instrument = compile_strategy_v2(code).manifest.universe.instruments[0]

    assert instrument.key == "Crypto:00700/HKD@gate:spot"
    assert instrument.market == "Crypto"
    assert instrument.symbol == "00700/HKD"
    assert instrument.exchange_id == "gate"
    assert instrument.market_type == "spot"


def test_manifest_declares_direction_capability_from_metadata():
    code = """
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@okx:swap"])
    context.subscribe(frequency="1h")
    context.set_metadata(direction_mode="both")

def handle_data(context, data):
    pass
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.direction_mode == "both"
    assert manifest.metadata()["directionMode"] == "both"


def test_manifest_accepts_one_way_net_position_capability():
    code = """
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@okx:swap"])
    context.subscribe(frequency="1h")
    context.set_metadata(direction_mode="one_way")

def handle_data(context, data):
    pass
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.direction_mode == "one_way"
    assert manifest.metadata()["directionMode"] == "one_way"


def test_set_metadata_accepts_positional_key_value_pair():
    code = """
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@okx:swap"])
    context.subscribe(frequency="1h")
    context.set_metadata("direction_mode", "long_only")
    context.set_metadata({"strategy_family": "trend"})

def handle_data(context, data):
    pass
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.direction_mode == "long_only"
    assert manifest.metadata()["directionMode"] == "long_only"


@pytest.mark.parametrize(
    "strategy_body,expected",
    [
        ("DIRECTION = 1.0", "long_only"),
        ("DIRECTION = -1.0", "short_only"),
        (
            '''
def trade():
    order_target_value("Crypto:BTC/USDT@okx:swap", 10, position_side="long")
    order_target_value("Crypto:BTC/USDT@okx:swap", -10, position_side="short")
''',
            "both",
        ),
    ],
)
def test_manifest_infers_legacy_direction_capability(strategy_body, expected):
    code = f"""
{strategy_body}

def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@okx:swap"])
    context.subscribe(frequency="1h")

def handle_data(context, data):
    pass
"""

    assert compile_strategy_v2(code).manifest.direction_mode == expected


def test_manifest_rejects_invalid_direction_capability():
    code = """
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@okx:swap"])
    context.subscribe(frequency="1h")
    context.set_metadata(direction_mode="sideways")

def handle_data(context, data):
    pass
"""

    with pytest.raises(StrategyV2ContractError, match="strategyV2.directionModeInvalid"):
        compile_strategy_v2(code)


def test_manifest_allows_exchange_agnostic_crypto_swap_leverage():
    code = """
def initialize(context):
    context.set_universe(["Crypto:BTC/USDT@swap"])
    context.subscribe(frequency="4h")
    context.allow_leverage(max_leverage=20)

def handle_data(context, data):
    pass
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.leverage_allowed is True
    assert manifest.max_leverage == 20
    assert manifest.universe.instruments[0].exchange_id == ""
    assert manifest.universe.instruments[0].market_type == "swap"


def test_manifest_rejects_leverage_for_non_crypto_swap_instruments():
    for instrument in ("USStock:SPY", "Crypto:BTC/USDT@spot"):
        code = f"""
def initialize(context):
    context.set_universe(["{instrument}"])
    context.subscribe(frequency="1d")
    context.allow_leverage(2)

def handle_data(context, data):
    pass
"""
        try:
            compile_strategy_v2(code)
        except ValueError as exc:
            assert str(exc) == "strategyV2.leverageCryptoSwapOnly"
        else:
            raise AssertionError(f"leverage should be rejected for {instrument}")


def test_manifest_classifies_known_fundamental_factor_by_required_columns():
    code = """
def initialize(context):
    context.set_universe(index="INDEX:SP500")
    context.subscribe(frequency="1d")
    run_weekly(rebalance)

def rebalance(context, data):
    get_factors(get_index_stocks("INDEX:SP500"), "market_cap")
"""
    manifest = compile_strategy_v2(code).manifest

    assert manifest.factor_dependencies == ()
    assert manifest.fundamental_dependencies == ("MARKET_CAP",)


def test_parse_compile_timeout_seconds_env_bounds_and_fallback(monkeypatch):
    monkeypatch.delenv("STRATEGY_COMPILE_TIMEOUT_SECONDS", raising=False)
    assert strategy_contract._parse_compile_timeout_seconds() == 10.0

    monkeypatch.setenv("STRATEGY_COMPILE_TIMEOUT_SECONDS", "30")
    assert strategy_contract._parse_compile_timeout_seconds() == 30.0

    monkeypatch.setenv("STRATEGY_COMPILE_TIMEOUT_SECONDS", "3")
    assert strategy_contract._parse_compile_timeout_seconds() == 10.0

    for invalid in ("bad", "nan", "inf", ""):
        monkeypatch.setenv("STRATEGY_COMPILE_TIMEOUT_SECONDS", invalid)
        assert strategy_contract._parse_compile_timeout_seconds() == 10.0


def test_concurrent_inspect_strategy_v2_serializes_discovery_and_reuses_cache(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    code = """
def initialize(context):
    context.set_universe(["USStock:AAPL"])
    context.subscribe(frequency="1d")

def handle_data(context, data):
    pass
"""
    calls = 0
    in_flight = 0
    max_in_flight = 0
    counter_lock = threading.Lock()

    def fake_discover(_source, *, timeout, max_memory_mb):
        nonlocal calls, in_flight, max_in_flight
        del timeout, max_memory_mb
        with counter_lock:
            calls += 1
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.05)
            return {
                "success": True,
                "result": {
                    "state": {},
                    "handlers": ["initialize", "handle_data"],
                    "calls": [
                        {"name": "set_universe", "args": [["USStock:AAPL"]], "kwargs": {}},
                        {"name": "subscribe", "args": [], "kwargs": {"frequency": "1d"}},
                    ],
                },
            }
        finally:
            with counter_lock:
                in_flight -= 1

    strategy_contract._discover_strategy_isolated_cached.cache_clear()
    monkeypatch.setattr(strategy_contract, "safe_discover_strategy_isolated", fake_discover)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(strategy_contract.inspect_strategy_v2, code) for _ in range(3)]
        frequencies = [future.result(timeout=5).manifest.primary_frequency for future in futures]

    assert frequencies == ["1d", "1d", "1d"]
    assert calls == 1
    assert max_in_flight == 1
    strategy_contract._discover_strategy_isolated_cached.cache_clear()


def test_parse_discovery_max_concurrency_defaults_and_clamps(monkeypatch):
    monkeypatch.delenv("STRATEGY_DISCOVERY_MAX_CONCURRENCY", raising=False)
    assert strategy_contract._parse_discovery_max_concurrency() == 2

    monkeypatch.setenv("STRATEGY_DISCOVERY_MAX_CONCURRENCY", "4")
    assert strategy_contract._parse_discovery_max_concurrency() == 4

    monkeypatch.setenv("STRATEGY_DISCOVERY_MAX_CONCURRENCY", "0")
    assert strategy_contract._parse_discovery_max_concurrency() == 1

    monkeypatch.setenv("STRATEGY_DISCOVERY_MAX_CONCURRENCY", "invalid")
    assert strategy_contract._parse_discovery_max_concurrency() == 2


def test_cached_source_does_not_wait_on_blocked_discovery_of_another_source(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    def _source(symbol: str, frequency: str) -> str:
        return f"""
def initialize(context):
    context.set_universe(["{symbol}"])
    context.subscribe(frequency="{frequency}")

def handle_data(context, data):
    pass
"""

    code_a = _source("USStock:AAPL", "1d")
    code_b = _source("USStock:MSFT", "1h")
    b_started = threading.Event()
    release_b = threading.Event()
    calls = []
    calls_lock = threading.Lock()

    def fake_discover(source, *, timeout, max_memory_mb):
        del timeout, max_memory_mb
        with calls_lock:
            calls.append(source)
        if "MSFT" in source:
            b_started.set()
            if not release_b.wait(timeout=5):
                return {"success": False, "error": "test.timeout"}
            symbol, frequency = "USStock:MSFT", "1h"
        else:
            symbol, frequency = "USStock:AAPL", "1d"
        return {
            "success": True,
            "result": {
                "state": {},
                "handlers": ["initialize", "handle_data"],
                "calls": [
                    {"name": "set_universe", "args": [[symbol]], "kwargs": {}},
                    {"name": "subscribe", "args": [], "kwargs": {"frequency": frequency}},
                ],
            },
        }

    strategy_contract._discover_strategy_isolated_cached.cache_clear()
    monkeypatch.setattr(strategy_contract, "safe_discover_strategy_isolated", fake_discover)
    try:
        assert strategy_contract.inspect_strategy_v2(code_a).manifest.primary_frequency == "1d"
        with ThreadPoolExecutor(max_workers=1) as pool:
            future_b = pool.submit(strategy_contract.inspect_strategy_v2, code_b)
            assert b_started.wait(timeout=5)
            # Cache hit for A must return immediately while B is blocked in discovery.
            cached_a = strategy_contract.inspect_strategy_v2(code_a)
            assert cached_a.manifest.primary_frequency == "1d"
            assert not future_b.done()
            release_b.set()
            assert future_b.result(timeout=5).manifest.primary_frequency == "1h"
        assert len(calls) == 2
    finally:
        release_b.set()
        strategy_contract._discover_strategy_isolated_cached.cache_clear()


def test_cold_discovery_concurrency_is_bounded_and_cache_hits_bypass_limit(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    coordinator = strategy_contract._DiscoveryCoordinator(maxsize=64, max_concurrency=2)
    monkeypatch.setattr(strategy_contract, "_discover_strategy_isolated_cached", coordinator)
    two_active = threading.Event()
    release_cold = threading.Event()
    counter_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0

    def fake_discover(source, *, timeout, max_memory_mb):
        nonlocal in_flight, max_in_flight
        del timeout, max_memory_mb
        if "warm" in source:
            return {"success": True, "result": {"source": source}}
        with counter_lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            if in_flight == 2:
                two_active.set()
        try:
            if not release_cold.wait(timeout=5):
                return {"success": False, "error": "test.timeout"}
            return {"success": True, "result": {"source": source}}
        finally:
            with counter_lock:
                in_flight -= 1

    monkeypatch.setattr(strategy_contract, "safe_discover_strategy_isolated", fake_discover)
    try:
        assert coordinator("warm", 10.0, 512)["success"] is True
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(coordinator, f"cold-{i}", 10.0, 512) for i in range(4)]
            assert two_active.wait(timeout=5)
            # Both semaphore slots are occupied, yet cached hits still return immediately.
            assert coordinator("warm", 10.0, 512)["result"]["source"] == "warm"
            release_cold.set()
            results = [future.result(timeout=5) for future in futures]
        assert len(results) == 4
        assert max_in_flight == 2
    finally:
        release_cold.set()
        coordinator.cache_clear()


def test_failed_coalesced_discovery_wakes_waiters_and_is_not_cached(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading

    coordinator = strategy_contract._DiscoveryCoordinator(maxsize=64, max_concurrency=2)
    calls = 0
    counter_lock = threading.Lock()
    started = threading.Event()
    release = threading.Event()

    def fake_discover(_source, *, timeout, max_memory_mb):
        nonlocal calls
        del timeout, max_memory_mb
        with counter_lock:
            calls += 1
            attempt = calls
        if attempt == 1:
            started.set()
            if not release.wait(timeout=5):
                return {"success": False, "error": "test.timeout"}
            return {"success": False, "error": "strategyV2.compileFailed"}
        return {"success": True, "result": {"attempt": attempt}}

    monkeypatch.setattr(strategy_contract, "safe_discover_strategy_isolated", fake_discover)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(coordinator, "flaky", 10.0, 512)
            assert started.wait(timeout=5)
            second = pool.submit(coordinator, "flaky", 10.0, 512)
            # Wait deterministically until the second caller registers on the in-flight entry.
            deadline = time.monotonic() + 5.0
            while coordinator.cache_info().hits < 1 and time.monotonic() < deadline:
                time.sleep(0.005)
            assert coordinator.cache_info().hits >= 1
            release.set()
            with pytest.raises(strategy_contract._IsolatedDiscoveryFailure, match="compileFailed"):
                first.result(timeout=5)
            with pytest.raises(strategy_contract._IsolatedDiscoveryFailure, match="compileFailed"):
                second.result(timeout=5)
        assert calls == 1
        assert coordinator("flaky", 10.0, 512)["result"]["attempt"] == 2
        assert calls == 2
    finally:
        release.set()
        coordinator.cache_clear()
