import ast
import json
import re
from pathlib import Path

import pandas as pd

from app.services.indicator_params import IndicatorParamsParser
from app.services.strategy_v2 import StrategyV2BacktestRunner, compile_strategy_v2


SEED_PATH = Path(__file__).resolve().parents[1] / "migrations" / "strategy_v2_templates.sql"
ENTRY_PATTERN = re.compile(
    r"\('(?P<key>strategy_v2_[^']+)', "
    r"'(?P<asset_type>script|portfolio_strategy)', .*?, "
    r"\$(?P<tag>[a-z]+)\$(?P<code>.*?)\$(?P=tag)\$, "
    r"'(?P<schema>\{.*?\})'::jsonb",
    re.DOTALL,
)


def _seed_entries():
    sql = SEED_PATH.read_text(encoding="utf-8")
    return [match.groupdict() for match in ENTRY_PATTERN.finditer(sql)]


def test_strategy_v2_seed_has_explicit_cta_and_portfolio_catalogs():
    entries = _seed_entries()
    assert len(entries) == 12
    seed_sql = SEED_PATH.read_text(encoding="utf-8")
    assert seed_sql.count('"source":"system_seed","version":15') == len(entries)
    assert sum(item["asset_type"] == "script" for item in entries) == 8
    assert sum(item["asset_type"] == "portfolio_strategy" for item in entries) == 4

    by_key = {item["key"]: item for item in entries}
    assert by_key["strategy_v2_supertrend"]["asset_type"] == "script"
    assert by_key["strategy_v2_market_cap_barbell"]["asset_type"] == "portfolio_strategy"


def test_strategy_v2_seed_templates_compile_and_expose_parameters():
    for item in _seed_entries():
        schema = json.loads(item["schema"])
        params = schema.get("params") or []
        assert params, item["key"]
        defaults = {p["name"]: p["default"] for p in params}
        declared = IndicatorParamsParser.parse_params(item["code"])
        assert {p["name"]: p["default"] for p in declared} == defaults, item["key"]
        fallbacks = {
            ast.literal_eval(call.args[0]): ast.literal_eval(call.args[1])
            for call in ast.walk(ast.parse(item["code"]))
            if isinstance(call, ast.Call) and ast.unparse(call.func) == "context.params.get"
        }
        assert fallbacks == defaults, item["key"]

        manifest = compile_strategy_v2(item["code"]).manifest
        expected_type = "portfolio" if item["asset_type"] == "portfolio_strategy" else "cta"
        assert manifest.strategy_type == expected_type


def test_strategy_v2_seed_templates_declare_current_direction_contract():
    for item in _seed_entries():
        manifest = compile_strategy_v2(item["code"]).manifest
        expected = "one_way" if item["key"] == "strategy_v2_double_ma" else "long_only"
        assert manifest.direction_mode == expected, item["key"]


def test_swap_seed_template_uses_signed_one_way_position():
    entry = next(
        item for item in _seed_entries()
        if item["key"] == "strategy_v2_double_ma"
    )

    assert 'get_position(g.symbol)' in entry["code"]
    assert "position_side=" not in entry["code"]
    assert "dual_ma_close_short" in entry["code"]
    assert "dual_ma_open_long" in entry["code"]


def test_swap_seed_templates_advertise_account_mode_compatibility():
    seed_sql = SEED_PATH.read_text(encoding="utf-8")

    assert seed_sql.count('"positionModeCompatibility":["one_way","hedge"]') == 2
    assert seed_sql.count('"account-mode-adaptive"') == 2
    assert '"single-position"' in seed_sql


def test_seed_templates_avoid_reconstructable_runtime_state():
    entries = {item["key"]: item["code"] for item in _seed_entries()}

    assert "position.avg_cost" in entries["strategy_v2_turtle"]
    assert "g.entry_price" not in entries["strategy_v2_turtle"]
    assert "PERSIST_RUNTIME_STATE" not in entries["strategy_v2_supertrend"]


def test_talib_seed_templates_use_explicit_081_contracts():
    entries = {item["key"]: item["code"] for item in _seed_entries()}
    seed_sql = SEED_PATH.read_text(encoding="utf-8")

    assert 'indicator("talib:DONCHIAN"' in entries["strategy_v2_turtle"]
    assert 'indicator("talib:ATR"' in entries["strategy_v2_turtle"]
    assert 'indicator("talib:MACD"' in entries["strategy_v2_indicator_resonance"]
    assert 'indicator("talib:RSI"' in entries["strategy_v2_indicator_resonance"]
    assert 'indicator("talib:ADX"' in entries["strategy_v2_indicator_resonance"]
    assert '"talib:KDJ"' in entries["strategy_v2_macd_kdj"]
    assert '"talib:SUPERTREND"' in entries["strategy_v2_supertrend"]
    assert seed_sql.count('"taLibVersion":"0.8.1"') == 4


def test_seed_default_exposure_and_signal_frequency():
    for item in _seed_entries():
        defaults = {p["name"]: p["default"] for p in json.loads(item["schema"])["params"]}
        manifest = compile_strategy_v2(item["code"]).manifest
        expected = "4h" if item["key"] == "strategy_v2_double_ma" else "1d"
        assert manifest.primary_frequency == expected, item["key"]
        if item["asset_type"] == "portfolio_strategy":
            assert 0 < defaults["max_weight"] <= 0.15
        elif "Crypto" in manifest.markets:
            assert 0 < defaults["target_pct"] <= 0.5
        else:
            assert 0 < defaults["target_pct"] <= 0.75


def test_portfolio_templates_use_fixed_ten_symbol_universe():
    portfolios = [item for item in _seed_entries() if item["asset_type"] == "portfolio_strategy"]
    for item in portfolios:
        manifest = compile_strategy_v2(item["code"]).manifest
        assert manifest.universe.kind == "static"
        assert len(manifest.universe.instruments) == 10
        assert all(instrument.market == "USStock" for instrument in manifest.universe.instruments)
        assert "get_universe_stocks()" not in item["code"]


def _template_frame(rank: int, periods: int = 320) -> pd.DataFrame:
    index = pd.date_range("2025-01-01", periods=periods, freq="D")
    prices = []
    for offset in range(periods):
        trend = 80.0 + rank * 7.0 + offset * (0.08 + rank * 0.006)
        cycle = ((offset % 30) - 15) * (0.08 + rank * 0.003)
        prices.append(max(5.0, trend + cycle))
    return pd.DataFrame(
        {
            "open": [price * 0.998 for price in prices],
            "high": [price * 1.012 for price in prices],
            "low": [price * 0.988 for price in prices],
            "close": prices,
            "volume": [1_000_000.0 + rank * 50_000.0] * periods,
            "market_cap": [1_000_000_000.0 * (rank + 1)] * periods,
            "return_on_equity": [0.12 + rank * 0.01] * periods,
            "revenue_growth": [0.08 + rank * 0.008] * periods,
            "debt_to_equity": [0.4 + rank * 0.05] * periods,
        },
        index=index,
    )


def test_every_seed_template_completes_a_synthetic_v2_backtest():
    for item in _seed_entries():
        program = compile_strategy_v2(item["code"])
        frames = {
            instrument.key: _template_frame(index)
            for index, instrument in enumerate(program.manifest.universe.instruments)
        }
        frames.setdefault("USStock:SPY", _template_frame(11))

        result = StrategyV2BacktestRunner(
            code=item["code"],
            frames=frames,
            initial_capital=100_000,
            commission=0,
            slippage=0,
        ).run()

        assert result["engine"]["version"] == "quantdinger-strategy-api-v2", item["key"]
        assert result["manifest"]["apiVersion"] == 2, item["key"]
        assert result["equityCurve"], item["key"]


def test_weekly_portfolios_skip_sub_share_rebalances_on_stable_prices():
    for item in _seed_entries():
        if item["asset_type"] != "portfolio_strategy":
            continue
        manifest = compile_strategy_v2(item["code"]).manifest
        frames = {}
        for rank, instrument in enumerate(manifest.universe.instruments):
            frame = _template_frame(rank)
            price = 100.0 + pd.Series(range(len(frame)), index=frame.index) * 0.001
            for column in ("open", "high", "low", "close"):
                frame[column] = price
            frames[instrument.key] = frame
        frames["USStock:SPY"] = _template_frame(11)
        result = StrategyV2BacktestRunner(
            code=item["code"], frames=frames, initial_capital=10_000, commission=0.0005, slippage=0.0005,
        ).run()
        assert result["totalExecutions"] > 0, item["key"]
        assert not any(event["statusReason"] == "minimum_trade_unit" for event in result["orderLedger"]), item["key"]
