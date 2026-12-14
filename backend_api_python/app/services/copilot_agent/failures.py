"""Safe failure categories shared by task status and the chat UI."""
from app.services.llm import LLMAPIError


ERRORS = {
    'max_tokens_exceeded': ('outputLimit', 'The response reached the selected model output limit before completion.'),
    'provider_request_rejected': ('providerRejected', 'The model provider rejected the request (HTTP 400). Completed tool results are retained, but no diagnosis was completed.'),
    'provider_unavailable': ('providerUnavailable', 'The model provider did not complete the request. Completed tool results are retained.'),
    'invalid_model_response': ('invalidResponse', 'The model returned an invalid decision format; no action from that response was executed.'),
    'analysis_unavailable': ('analysisFailed', 'The specialist analysis did not complete or could not be saved. Earlier evidence reads remain available.'),
    'meter_budget_exceeded': ('budgetExceeded', 'This task has reached its credit limit. Completed steps are retained.'),
    'meter_input_limit': ('inputLimit', 'The next model request exceeded the model input limit; it was not sent.'),
    'context_budget_exceeded': ('inputLimit', 'The planning context exceeded its size limit; no further inference was sent.'),
    'insufficient_credits': ('insufficientCredits', 'Available credits were insufficient for the next request.'),
    'meter_attempt_limit': ('stepLimit', 'The model attempt limit was reached.'),
    'meter_model_not_priced': ('modelUnavailable', 'The selected model has no enabled verified price.'),
}


def mark_failure(state, exc):
    if isinstance(exc, LLMAPIError):
        if exc.error_type == 'max_tokens_exceeded' or exc.finish_reason == 'length':
            code = 'max_tokens_exceeded'
        else:
            code = 'provider_request_rejected' if exc.status_code == 400 else 'provider_unavailable'
    else:
        code = str(exc)
    label, meaning = ERRORS.get(code, ('stepFailed', 'The current step failed; completed tool results are retained.'))
    state.update(status='attention', error='researchTask.' + label,
                 failure={'phase': state['phase'], 'code': code if code in ERRORS else 'step_failed', 'meaning': meaning})
    if state.get('request', {}).get('mode') == 'conversation':
        state['answer'] = ''
    if state['phase'] in ('tool', 'await_result') and state.get('events'):
        state['events'][-1]['status'] = 'failed'
    return state
