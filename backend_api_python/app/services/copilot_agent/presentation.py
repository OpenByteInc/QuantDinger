"""Separate user-facing proposal names from the exact handles used by tools."""
import re


def present_answer(text, state):
    labels = {}
    request = state.get('request') or {}
    records = [*request.get('resources', []), *state.get('observations', [])]
    for record in records:
        result = record.get('result') or {}
        for proposal in result.get('proposals') or []:
            handle = proposal.get('id')
            # Only known opaque handles are rewritten; run numbers and numeric evidence stay.
            if not isinstance(handle, str) or not re.fullmatch(r'[a-f0-9]{16,64}', handle):
                continue
            label = str(proposal.get('title') or '').strip()
            if not label:
                label = ', '.join(f'{key}: {value}' for key, value in (proposal.get('changes') or {}).items())
            labels[handle] = label
    for handle, label in labels.items():
        text = re.sub(r'((?:proposal|提案|方案))\s*(?:ID|编号|編號)\s*[:：]?\s*`?' + re.escape(handle) + r'`?(?![\w])',
                      lambda match: match[1] + ': ' + label, text, flags=re.IGNORECASE)
        text = re.sub(r'(?<![\w])`?' + re.escape(handle) + r'`?(?![\w])', lambda _: label, text)
    return text


def present_experiment(proposal):
    """Use the same saved parameter values as the pending experiment card."""
    def display(value):
        return str(value).lower() if isinstance(value, bool) else str(value)

    current = proposal.get('current') or {}
    lines = []
    for name, value in proposal['changes'].items():
        before = f'{display(current[name])} → ' if current.get(name) is not None else ''
        lines.append(f'`{name}`: {before}{display(value)}')
    details = '\n'.join(lines)
    title = (proposal.get('title') or '').strip()
    # Keep complete parameter values even when the title is long.
    return f'{title}\n{details}' if title and len(title) + len(details) < 1000 else details
