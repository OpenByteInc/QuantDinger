"""Reasoning controls derived from provider-advertised capabilities, never model names."""

EFFORTS = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max')


def normalize_reasoning(value, provider):
    if not isinstance(value, dict):
        return None
    if provider == 'atlascloud' and value.get('mode') == 'toggle':
        return {'mode': 'toggle', 'options': ['off', 'on']}
    if provider in ('openrouter', 'atlascloud') and value.get('mode') == 'effort':
        options = value.get('options')
        if isinstance(options, list):
            options = [v for v in EFFORTS if v in options]
            if options:
                return {'mode': 'effort', 'options': options}
    return None


def discover_reasoning(row, provider):
    if provider == 'openrouter':
        meta = row.get('reasoning')
        if isinstance(meta, dict) and 'supported_efforts' in meta:
            options = meta['supported_efforts']
            if options is None:
                options = list(EFFORTS)
            if isinstance(options, list) and meta.get('mandatory'):
                options = [v for v in options if v != 'none']
            return normalize_reasoning({'mode': 'effort', 'options': options}, provider)
    if provider == 'atlascloud':
        for output in row.get('output_modalities') or []:
            if not isinstance(output, dict) or output.get('type') != 'text':
                continue
            params = output.get('supported_parameters') or {}
            if not isinstance(params, dict):
                continue
            effort = params.get('reasoning_effort')
            if isinstance(effort, dict):
                supported = normalize_reasoning({'mode': 'effort', 'options': effort.get('enum')}, provider)
                if supported:
                    return supported
            reasoning = params.get('reasoning')
            if isinstance(reasoning, dict) and reasoning.get('type') == 'boolean':
                return normalize_reasoning({'mode': 'toggle'}, provider)
    return None


def request_reasoning_payload(model):
    from flask import g, has_request_context
    from app.services.copilot_agent.model_context import selection
    selected = selection()
    if selected:
        if selected['model'] != model:
            return {}
        choice = selected['reasoning']
        provider = selected['channel']['provider']
    else:
        if not has_request_context() or getattr(g, 'ai_selected_model', None) != model:
            return {}
        choice = getattr(g, 'ai_reasoning_choice', None)
        provider = g.ai_selected_channel.get('provider')
    if not choice:
        return {}
    if provider == 'openrouter':
        return {'reasoning': {'effort': choice}}
    if provider == 'atlascloud':
        if choice in ('off', 'on'):
            return {'thinking': {'type': 'enabled' if choice == 'on' else 'disabled'}}
        return {'reasoning_effort': choice}
    return {}
