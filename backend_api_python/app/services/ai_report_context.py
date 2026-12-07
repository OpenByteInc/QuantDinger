"""Bounded report evidence and identity matching for conversational follow-ups."""
from __future__ import annotations

import json
import re


def as_object(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return {}
    return value if isinstance(value, dict) else {}


def report_artifact(row):
    envelope = as_object(row.get('report') or row.get('report_json'))
    return as_object(envelope.get('report') or envelope.get('professional_report') or envelope)


def report_target(row):
    artifact = report_artifact(row)
    instrument = as_object(artifact.get('instrument'))
    fallback = as_object(row.get('report_target') or row.get('report_target_json'))
    return {
        'market': instrument.get('market') or artifact.get('market') or fallback.get('market'),
        'symbol': instrument.get('canonical_symbol') or instrument.get('symbol') or artifact.get('symbol') or fallback.get('symbol'),
        'name': instrument.get('name'),
        'currency': instrument.get('quote_currency'),
    }


def target_key(target):
    market = str(target.get('market') or '').lower()
    symbol = str(target.get('symbol') or '').upper().strip()
    if market == 'cnstock':
        symbol = re.sub(r'\.(SS|SH|SZ)$', '', symbol)
    elif market == 'hkstock':
        symbol = symbol.removesuffix('.HK').lstrip('0') or symbol
    return market, symbol


def select_report(rows, targets):
    """Choose the latest exact target match, never a cross-symbol fallback."""
    keys = {target_key(target) for target in targets if target.get('symbol')}
    if len(keys) != 1:
        return None
    for row in rows:
        if report_artifact(row) and target_key(report_target(row)) in keys:
            return row
    return None


def _bounded(value, depth=0):
    if depth > 4:
        return None
    if isinstance(value, str):
        return value[:600]
    if isinstance(value, dict):
        return {str(k): _bounded(v, depth + 1) for k, v in list(value.items())[:20]}
    if isinstance(value, list):
        return [_bounded(v, depth + 1) for v in value[:8]]
    return value


def _pick(value, keys):
    data = as_object(value)
    return {key: _bounded(data[key]) for key in keys if data.get(key) is not None}


def compact_v1_report(row):
    report = report_artifact(row)
    if not report.get('instrument') or 'decision_profile' not in report:
        return None
    snapshot = as_object(report.get('evidence_snapshot'))
    result = {
        'message_id': row.get('id'),
        'target': report_target(row),
        'generated_at': report.get('generated_at') or row.get('created_at'),
        'as_of': report.get('as_of') or snapshot.get('as_of'),
        'timeframe': snapshot.get('timeframe'),
        'summary': str(report.get('executive_summary') or '')[:1200],
        'decision_profile': _pick(report.get('decision_profile'), (
            'decision', 'market_bias', 'confidence', 'confidence_kind', 'horizon',
            'rationale', 'quality_gate_reasons', 'conclusion_strength')),
        'levels': _pick(report.get('price_chart'), ('timeframe', 'support', 'resistance')),
        'risk_plan': _pick(report.get('risk_plan'), (
            'decision', 'valid', 'entry_price', 'stop_loss', 'take_profit',
            'net_risk_reward', 'invalidation_conditions', 'max_position_pct',
            'recommended_position_pct', 'candidate_setup', 'warnings')),
        'scenarios': [_pick(item, ('case', 'thesis', 'trigger', 'triggers', 'target_price',
                       'invalidation', 'currency', 'evidence_refs'))
                      for item in (report.get('scenarios') or [])[:3]],
        'data_quality': _pick(report.get('data_quality'), (
            'missing_metrics', 'stale_evidence_ids', 'conflicting_metrics', 'quality_flags',
            'directional_conclusion_allowed', 'warnings')),
        'warnings': _bounded(report.get('warnings') or []),
        'evidence': [],
    }
    # Bound verbose narrative independently so it cannot crowd out numeric evidence.
    for key in ('warnings', 'data_quality', 'scenarios'):
        if len(json.dumps(result, ensure_ascii=False, default=str)) > 9000:
            result[key] = [] if key != 'data_quality' else {}
    if len(json.dumps(result, ensure_ascii=False, default=str)) > 9000:
        result['decision_profile'] = _pick(report.get('decision_profile'), (
            'decision', 'market_bias', 'confidence', 'confidence_kind', 'horizon'))
        result['risk_plan'] = _pick(report.get('risk_plan'), (
            'decision', 'valid', 'entry_price', 'stop_loss', 'take_profit',
            'net_risk_reward', 'max_position_pct', 'recommended_position_pct'))
    observations = [item for item in (snapshot.get('observations') or []) if isinstance(item, dict)]
    # Prioritize usable prices/indicators, retaining provenance without raw bars/news.
    def priority(item):
        metric = str(item.get('metric') or '')
        if metric in {'quote.price', 'quote.changePercent'} or metric.startswith('indicator.'):
            return 0
        return 1
    for observation in sorted(observations, key=priority):
        if isinstance(observation.get('value'), (list, dict)):
            continue
        item = _pick(observation, ('evidence_id', 'metric', 'value', 'unit', 'currency',
                                  'period', 'period_end', 'source', 'as_of', 'quality_flags'))
        result['evidence'].append(item)
        if len(json.dumps(result, ensure_ascii=False, default=str)) > 14000:
            result['evidence'].pop()
            break
        if len(result['evidence']) >= 32:
            break
    result['evidence_scope'] = {
        'included': len(result['evidence']), 'available': len(observations),
        'note': 'Saved report snapshot, not a live quote. Omitted evidence is not proof of absence.',
    }
    return result
