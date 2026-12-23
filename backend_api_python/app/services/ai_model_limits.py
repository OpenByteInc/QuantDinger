"""Provider-specific corrections for advertised output-token limits."""
import re


def compatible_output_limit(provider, model, limit):
    # AtlasCloud advertises 131072 for GPT-5/6, but its chat endpoint rejects
    # values above the upstream 128000-token limit, including on streaming calls.
    if provider == 'atlascloud' and re.match(r'^openai/gpt-(?:5|6)(?:[.-]|$)', model or ''):
        return min(limit, 128000) if limit is not None else None
    return limit
