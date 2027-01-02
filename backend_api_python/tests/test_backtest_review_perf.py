import copy
import json
from collections import UserDict

import numpy as np
import pytest

from app.services import backtest_review as br
from app.services.strategy_review_evidence import source_context


def _ref_table(rows):
    columns = sorted({key for row in rows for key in row})
    return {'columns': columns, 'rows': [[row.get(key) for key in columns] for row in rows]}


def _ref_tabular_evidence(item):
    cloned = copy.deepcopy(item)
    for key in (*br.ROW_FIELDS, *br.DETAIL_LIMITS):
        if key in cloned:
            cloned[key] = _ref_table(cloned[key])
    return cloned


def _make_large_run(run_id=1, n_eq=2000, n_trades=300, n_detail=400):
    rng = np.random.default_rng(123 + run_id)
    dates = [f'2025-{(i // 28) % 12 + 1:02d}-{(i % 28) + 1:02d}' for i in range(n_eq)]
    eq = (100000.0 + np.cumsum(rng.normal(0.0, 10.0, n_eq))).tolist()
    dd = (eq - np.maximum.accumulate(eq)).tolist()
    equity_curve = [{'time': d, 'value': float(v), 'drawdown': float(x)} for d, v, x in zip(dates, eq, dd)]
    closed_trades = [
        {
            'symbol': 'BTC/USDT' if i % 3 else 'ETH/USDT',
            'side': 'long' if i % 2 == 0 else 'short',
            'entry_time': f'{dates[i % n_eq]}T00:00:00Z',
            'exit_time': f'{dates[i % n_eq]}T12:00:00Z',
            'entry_price': 90000.0 + (i % 400),
            'exit_price': 90000.0 + (i % 400) + float(rng.normal(0.0, 120.0)),
            'quantity': 0.25,
            'profit': float(rng.normal(1.5, 40.0)),
            'gross_profit': float(rng.normal(2.0, 40.0)),
            'commission': 0.5,
            'close_reason': 'signal' if i % 4 else 'stop_loss',
            'profit_basis': 'account_realized',
            'account_realized_profit': float(rng.normal(1.5, 40.0)),
            'account_entry_time': f'{dates[i % n_eq]}T00:00:00Z',
            'account_avg_entry_price': 90000.0,
            'account_gross_profit': float(rng.normal(2.0, 40.0)),
            'grid_cell_index': i % 15,
            'grid_cycle': i // 30,
        }
        for i in range(n_trades)
    ]
    executions = [dict(closed_trades[i % n_trades], time=dates[i % n_eq], amount=0.25) for i in range(n_detail)]
    order_ledger = [
        dict(closed_trades[i % n_trades], status='filled' if i % 6 else 'rejected', time=dates[i % n_eq])
        for i in range(n_detail)
    ]
    holdings = [{'time': dates[i % n_eq], 'positions': {'BTC/USDT': 0.25}, 'cash': 98000.0} for i in range(n_detail)]
    rebalances = [{'time': dates[i % n_eq], 'turnover': 0.12, 'note': '周期调仓'} for i in range(n_detail)]
    code = f'def on_bar(ctx):\n    return ctx.params.get("p", {run_id})\n'
    return {
        'id': run_id,
        'status': 'success',
        'source_id': 10 + run_id,
        'code_hash': f'{run_id}' * 64,
        'strategy_name': 'DemoGrid',
        'market': 'Crypto',
        'symbol': 'BTC/USDT',
        'market_type': 'swap',
        'timeframe': '1m',
        'start_date': '2025-01-01',
        'end_date': '2025-12-31',
        'initial_capital': 100000.0,
        'commission': 0.001,
        'slippage': 0.0005,
        'leverage': 1,
        'engine_version': '2.0',
        'params': {'p': run_id},
        'result': {
            'resultStatus': 'ok',
            'totalReturn': 14.2,
            'maxDrawdown': -3.5,
            'totalTrades': n_trades,
            'totalExecutions': n_detail,
            'winRate': 55.0,
            'profitFactor': 1.4,
            'sharpeRatio': 1.5,
            'totalCommission': 200.0,
            'finalEquity': 114200.0,
            'initialCapital': 100000.0,
            'equityCurve': equity_curve,
            'closedTrades': closed_trades,
            'executions': executions,
            'orderLedger': order_ledger,
            'holdingSnapshots': holdings,
            'rebalanceRecords': rebalances,
            'aiSourceContext': source_context(code, {'p': run_id}),
        },
    }


@pytest.mark.parametrize(
    'rows',
    [
        [],
        [{}],
        [{'only': 1}, {'only': 2}],
        [{'only': 'abc'}, {'only': 'def'}],
        [{'b': 2, 'a': 1.2345678912345}, {'a': 3.0, 'b': 4}],
        [{'a': 1, 'b': 2}, {'a': 3}, {'b': 4, 'c': 5}],
        [{'a': 1}, {'a': 2, 'b': 3}],
        [UserDict({'x': 10, 'y': 20}), UserDict({'y': 30, 'z': 40})],
    ],
)
def test_table_matches_reference_across_row_shapes(rows):
    assert br.table(rows) == _ref_table(rows)


def test_tabular_evidence_matches_reference_and_never_mutates_input():
    item = {
        'settings': {'id': 1, 'symbol': 'BTC/USDT'},
        'parameters': {'period': 20, 'nested': [1, 2, {'executions': 'keep_as_scalar_list'}]},
        'manifest': {'tags': ['a', 'b'], 'meta': {'k': 'v'}},
        'closedTrades': [{'symbol': 'BTC/USDT', 'profit': 1.2345678912345}, {'symbol': 'ETH/USDT', 'profit': -2.5}],
        'equityCurve': [{'time': '2025-01-01', 'value': 100000.0, 'drawdown': 0.0}],
        'executions': [{'symbol': 'BTC/USDT', 'time': '2025-01-01', 'amount': 0.5}],
        'orderLedger': [],
        'holdingSnapshots': [{'time': '2025-01-01', 'cash': 99000.0}],
        'rebalanceRecords': [{'time': '2025-01-01', 'turnover': 0.1}],
        'custom_nested': {'tuple_val': (1, {'x': [3, 4]}), 'raw': [{'z': 9}]},
    }
    snapshot = copy.deepcopy(item)
    out = br.tabular_evidence(item)
    assert out == _ref_tabular_evidence(snapshot)
    # Nested key named "executions" inside parameters must NOT be converted into a table.
    assert out['parameters']['nested'][2]['executions'] == 'keep_as_scalar_list'

    # Mutating every container in output must leave caller input completely untouched.
    out['settings']['id'] = 999
    out['parameters']['nested'].append('mutated')
    out['parameters']['nested'][2]['executions'] = 'changed'
    out['closedTrades']['rows'][0][0] = 'MUTATED'
    out['custom_nested']['tuple_val'][1]['x'].append(5)
    out['custom_nested']['raw'][0]['z'] = -1
    assert item == snapshot


def test_clean_edge_cases_redaction_bounds_and_subclasses():
    payload = {
        'api_key': 'secret',
        'Authorization': 'Bearer topsecret',
        'nested': {'password': 'p', 'ok': 'keep'},
        'url': 'see https://example.com/a?x=1 and Bearer abc123',
        'kv': 'token=xyz password:123 secret=456',
        'nonfinite': [float('nan'), float('inf'), float('-inf'), np.float64('nan'), np.float64(2.5)],
        'long_str': 'a' * 1500,
        'deep': [[[[[[[[['too_deep']]]]]]]]],
        'many_items': list(range(100)),
        'many_keys': {f'k{i}': i for i in range(70)},
        123: 'non_str_key',
    }
    cleaned = br.clean(payload)
    assert 'api_key' not in cleaned
    assert 'Authorization' not in cleaned
    assert 'password' not in cleaned['nested']
    assert cleaned['nested']['ok'] == 'keep'
    assert 'example.com' not in cleaned['url']
    assert 'abc123' not in cleaned['url']
    assert 'xyz' not in cleaned['kv'] and '123' not in cleaned['kv'] and '456' not in cleaned['kv']
    assert cleaned['nonfinite'] == [None, None, None, None, 2.5]
    assert len(cleaned['long_str']) == 1200
    assert cleaned['deep'][0][0][0][0][0][0][0] is None
    assert len(cleaned['many_items']) == 80
    assert len(cleaned['many_keys']) == 60
    assert cleaned['123'] == 'non_str_key'


def test_trade_samples_and_evidence_handle_ties_non_finite_and_non_dict_rows():
    rows = [{'account_realized_profit': float('nan'), 'profit': 999.0, 'symbol': 'NAN_ROW'}]
    for i in range(120):
        if i % 15 == 0:
            rows.append('corrupt_non_dict_entry')
        elif i % 11 == 0:
            rows.append({'profit': '12.5', 'symbol': f'S{i}'})
        elif i % 13 == 0:
            rows.append({'account_realized_profit': None, 'profit': float('inf'), 'symbol': f'S{i}'})
        else:
            rows.append({'account_realized_profit': float((i % 7) - 3), 'symbol': f'S{i}'})

    run = {
        'id': 1,
        'params': {'p': 1},
        'result': {
            'totalTrades': len(rows),
            'closedTrades': rows,
            'equityCurve': ['bad_row'] + [{'time': f'2025-01-{(i % 28) + 1:02d}', 'value': 100000.0 + i} for i in range(50)],
            'orderLedger': [None, {'status': 'filled'}, {'status': 'filled'}, {'status': None}, {'status': ''}, {'status': 200}, {}],
        },
    }
    src = source_context('', {})
    ev = br.evidence(run, src)
    # NaN in account_realized_profit must NOT fall back to profit=999.0
    assert ev['stored_trade_summary']['best'] == 12.5
    assert ev['stored_trade_summary']['worst'] == -3.0
    assert ev['stored_trade_summary']['rows'] == 113
    assert ev['coverage']['equityCurve']['stored'] == 51
    assert ev['coverage']['equityCurve']['included'] == 16
    assert ev['stored_order_status_counts'] == {'filled': 2, 'unknown': 3, '200': 1}

    # Verify sample tie-breaking and index selection against reference
    valid_rows = [r for r in rows if isinstance(r, dict)]
    ranked = sorted((i for i, r in enumerate(valid_rows) if br.trade_profit(r) is not None),
                    key=lambda i: br.trade_profit(valid_rows[i]))
    expected_idx = sorted(set(ranked[:10] + ranked[-10:]) | {round(i * (len(valid_rows) - 1) / 39) for i in range(40)})
    assert br.trade_samples(rows) == [valid_rows[i] for i in expected_idx]

    # Extreme outcomes located in the first 60 indices must also be retained by evidence()
    early_extreme = [{'account_realized_profit': float(i), 'symbol': f'T{i}'} for i in range(1, 201)]
    early_extreme[12]['account_realized_profit'] = -5000.0
    early_extreme[25]['account_realized_profit'] = 5000.0
    early_syms = {r['symbol'] for r in br.evidence({'id': 1, 'result': {'closedTrades': early_extreme}}, src)['closedTrades']}
    assert 'T13' in early_syms and 'T26' in early_syms


def test_retrieve_evidence_streaming_filters_offsets_and_utf8_byte_budget():
    run1 = _make_large_run(run_id=1, n_eq=600, n_trades=200, n_detail=200)
    run1['result']['equityCurve'].insert(10, 'plain_log_line')
    run1['result']['logs'] = [f'2025-03-{(i % 28) + 1:02d} 日志条目 ' + '测' * 350 for i in range(80)]
    reqs = [
        {'run_id': 1, 'group': 'equityCurve', 'start': '2025-02-01', 'end': '2025-08-15', 'offset': 25},
        {'run_id': 1, 'group': 'closedTrades', 'symbol': 'ETH/USDT', 'offset': 10},
        {'run_id': 1, 'group': 'logs', 'offset': -5},
    ]
    res = br.retrieve_evidence([run1], reqs)
    assert len(res) == 3
    # Query 1: date-filtered equityCurve starting at offset 25, excludes non-dict row without date
    eq_res = res[0]
    assert eq_res['stored'] == 601
    assert eq_res['offset'] == 25
    assert len(eq_res['table']['rows']) == eq_res['included'] == 40
    assert eq_res['next_offset'] == 65
    # Query 2: symbol-filtered closedTrades
    tr_res = res[1]
    assert tr_res['offset'] == 10
    sym_col = tr_res['table']['columns'].index('symbol')
    assert all(row[sym_col] == 'ETH/USDT' for row in tr_res['table']['rows'])
    # Query 3: negative offset clamped to 0 and multi-byte UTF-8 byte budget <= 14000
    log_res = res[2]
    assert log_res['offset'] == 0
    assert log_res['matched'] == 80
    assert log_res['included'] < 40
    assert len(br.encode(log_res['table']).encode('utf-8')) <= 14000

    # Invalid offset defaults to 0; unknown run_id is skipped
    extra = br.retrieve_evidence(
        [run1],
        [
            {'run_id': 1, 'group': 'executions', 'offset': 'not_an_int'},
            {'run_id': 999, 'group': 'equityCurve', 'offset': 0},
        ],
    )
    assert len(extra) == 1
    assert extra[0]['offset'] == 0
    assert 1 <= extra[0]['included'] <= 40
    assert len(br.encode(extra[0]['table']).encode('utf-8')) <= 14000
    assert extra[0]['next_offset'] == extra[0]['included']

    # Out-of-range offset returns empty page with next_offset=None
    oob = br.retrieve_evidence([run1], [{'run_id': 1, 'group': 'closedTrades', 'offset': 99999}])[0]
    assert oob['offset'] == oob['matched'] == 200
    assert oob['included'] == 0
    assert oob['next_offset'] is None
    assert oob['table'] == {'columns': [], 'rows': []}


def test_fit_evidence_incremental_budget_matches_reference_and_keeps_extremes():
    run1 = _make_large_run(run_id=1, n_eq=30, n_trades=60, n_detail=20)
    run2 = _make_large_run(run_id=2, n_eq=30, n_trades=60, n_detail=20)
    for run_obj in (run1, run2):
        for row in run_obj['result']['closedTrades']:
            row['close_reason'] = 'r' * 1150
        for row in run_obj['result']['equityCurve']:
            row['note'] = 'e' * 1150
    src = source_context('def on_bar(ctx):\n    return 1\n', {'p': 1})
    ev1 = br.evidence(run1, src)
    ev2 = br.evidence(run2, src)
    assert len(json.dumps({'current': ev1, 'comparison': ev2}, ensure_ascii=False, default=str).encode('utf-8')) > 90000

    fitted = br.fit_evidence({'current': copy.deepcopy(ev1), 'comparison': copy.deepcopy(ev2)})
    fitted_bytes = len(json.dumps(fitted, ensure_ascii=False, default=str).encode('utf-8'))
    assert fitted_bytes <= 90000
    for side, orig in (('current', ev1), ('comparison', ev2)):
        profits = [r['account_realized_profit'] for r in fitted[side]['closedTrades']]
        orig_profits = [r['account_realized_profit'] for r in orig['closedTrades']]
        assert min(profits) == min(orig_profits)
        assert max(profits) == max(orig_profits)
        assert fitted[side]['coverage']['closedTrades']['included'] == len(profits)
        assert fitted[side]['coverage']['closedTrades']['sampled'] is True


def test_service_source_clone_isolates_caller_mutations():
    service = br.BacktestReviewService()
    run_obj = _make_large_run(run_id=1, n_eq=5, n_trades=2, n_detail=2)
    run_obj['code_hash'] = run_obj['result']['aiSourceContext']['hash']
    s1 = service.source(run_obj, user_id=7)
    s1['available'] = False
    s1['outline'] = 'mutated'
    s2 = service.source(run_obj, user_id=7)
    assert s2['available'] is True
    assert s2['outline'] != 'mutated'
    assert s2 is not run_obj['result']['aiSourceContext']
