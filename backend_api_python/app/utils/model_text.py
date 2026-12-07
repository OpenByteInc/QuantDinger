"""Linear-time extraction of model response wrappers."""


def strip_code_fence(value, language='json'):
    text = str(value or '').strip()
    if text.startswith('```'):
        text = text[3:]
        if text[:len(language)].lower() == language.lower():
            text = text[len(language):]
        text = text.lstrip()
    if text.endswith('```'):
        text = text[:-3].rstrip()
    return text


def json_object_text(text):
    """Return the span from the first opening brace to the last closing brace."""
    start = text.find('{')
    end = text.rfind('}')
    return text[start:end + 1] if 0 <= start <= end else None
