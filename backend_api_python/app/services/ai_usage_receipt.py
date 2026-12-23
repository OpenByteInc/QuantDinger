"""Attach task-local AI receipts to HTTP results without altering billing."""
import json
import logging

from flask import stream_with_context

from app.services.ai_token_meter import current_receipt


def init_ai_usage_receipts(app):
    @app.after_request
    def attach_receipt(response):
        if response.mimetype == 'text/event-stream':
            original = response.response

            @stream_with_context
            def stream():
                emitted = False
                try:
                    for chunk in original:
                        text = chunk.decode('utf-8', errors='replace') if isinstance(chunk, bytes) else chunk
                        terminal = 'event: done' in text or 'event: error' in text or 'data: [DONE]' in text
                        for line in text.splitlines():
                            if line.startswith('data: {'):
                                try:
                                    terminal = terminal or bool(json.loads(line[6:]).get('error'))
                                except (ValueError, AttributeError):
                                    pass
                        if terminal and not emitted:
                            receipt = current_receipt()
                            if receipt:
                                yield 'data: ' + json.dumps({'ai_usage': receipt}) + '\n\n'
                                emitted = True
                        yield chunk
                    if not emitted:
                        receipt = current_receipt()
                        if receipt:
                            yield 'data: ' + json.dumps({'ai_usage': receipt}) + '\n\n'
                finally:
                    close = getattr(original, 'close', None)
                    if close:
                        close()

            response.response = stream()
        elif response.is_json:
            try:
                receipt = current_receipt()
                payload = response.get_json(silent=True)
                if receipt and isinstance(payload, dict):
                    payload['ai_usage'] = receipt
                    data = payload.get('data')
                    if isinstance(data, dict):
                        data['ai_usage'] = receipt
                        if isinstance(data.get('assistant_message'), dict):
                            data['assistant_message']['ai_usage'] = receipt
                    response.set_data(app.json.dumps(payload))
            except Exception:
                logging.getLogger(__name__).exception('Unable to attach AI usage receipt')
        return response
