"""Small planning observations; detailed diagnosis stays in the specialist service."""
import copy

from app.services.backtest_review import table, trade_profit, sample, clean, provenance_summary


def backtest_context(item, view='summary'):
    item = copy.deepcopy(item)
    keep = ('settings', 'parameters', 'source', 'metrics', 'risk_metrics', 'benchmark_metrics',
            'metric_units', 'executionAssumptions', 'compatibility', 'coverage',
            'stored_trade_summary', 'stored_order_status_counts')
    result = {key: item[key] for key in keep if key in item}
    for key in ('manifest', 'dataProvenance', 'attribution', 'historyStorage'):
        if key in item:
            result[key] = clean(provenance_summary(item[key]))
    if view == 'configuration':
        keys = ('settings', 'parameters', 'executionAssumptions', 'compatibility', 'manifest', 'dataProvenance')
        return {**{key: result[key] for key in keys if key in result}, 'evidence_view': 'configuration',
                'detail_access': 'Only frozen configuration and data provenance are included. Use view=summary for performance or backtest.analyze for diagnosis.'}
    source = result.get('source') or {}
    outline = source.get('outline') or ''
    source['outline'] = outline[:4000]
    source['truncated'] = bool(source.get('truncated') or len(outline) > 4000)
    rows = item.get('closedTrades') or []
    ranked = sorted((i for i, row in enumerate(rows) if trade_profit(row) is not None),
                    key=lambda i: trade_profit(rows[i]))
    indexes = sorted(set(ranked[:3] + ranked[-3:] + list(range(max(0, len(rows) - 2), len(rows)))))
    result['closedTrades'] = table([rows[i] for i in indexes])
    result['equityCurve'] = table(sample(item.get('equityCurve') or [], 4))
    for name in ('closedTrades', 'equityCurve'):
        coverage = result.setdefault('coverage', {}).setdefault(name, {})
        count = len(result[name]['rows'])
        coverage.update(included=count, sampled=bool(coverage.get('sampled') or count < len(item.get(name) or [])))
    result['stored_trade_summary']['selection'] = 'up to 3 worst, 3 best and 2 latest from the bounded stored-trade sample'
    result['detail_access'] = 'Use backtest.analyze with a specific question for full frozen rules and additional saved evidence.'
    return result
