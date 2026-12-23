"""One finite LangGraph step per dispatch, with durable application checkpoints.

Waiting on a backtest releases the AI worker. PostgreSQL owns the state between
invocations; no in-memory LangGraph checkpointer is relied on for recovery.
"""
import time
from typing import TypedDict
from langgraph.graph import StateGraph, END
from app.services.ai_token_meter import agent_balance_depleted, used_agent_wrap_up


class Envelope(TypedDict):
    state: dict


class Cancelled(Exception):
    pass


class ResearchGraph:
    def __init__(self, skills, checkpoint, check_cancelled):
        self.skills, self.checkpoint, self.check_cancelled = skills, checkpoint, check_cancelled
        graph = StateGraph(Envelope)
        for name in ('analyze', 'submit', 'wait', 'compare'):
            graph.add_node(name, getattr(self, name))
            graph.add_edge(name, END)
        graph.set_conditional_entry_point(lambda envelope: envelope['state']['phase'])
        self.graph = graph.compile()

    def persist(self, state, **changes):
        if self.check_cancelled():
            raise Cancelled()
        state.update(changes)
        if not self.checkpoint(state):
            raise Cancelled()
        return {'state': state}

    def run(self, state):
        if self.check_cancelled():
            raise Cancelled()
        if state['version'] != 1:
            return self.persist(state, status='attention', error='researchTask.versionChanged')
        if time.time() >= state['deadline']:
            self.skills.cancel(state)
            return self.persist(state, status='failed', error='researchTask.timeout')
        return self.graph.invoke({'state': dict(state)}, config={'recursion_limit': 4})

    def infer(self, state, compare):
        phase = 'compare' if compare else 'analyze'
        # A process lost after a billable call started must not call it again.
        if state.get('inference_started'):
            return self.persist(state, status='attention', error='researchTask.interrupted')
        events = state['events'] + [{'skill': 'backtest.compare' if compare else 'backtest.analyze', 'at': time.time()}]
        self.persist(state, status='running', inference_started=phase, events=events)
        report = self.skills.analyze(state, compare=compare)
        answer = (report.get('conversation') or [{}])[-1]
        changes = {'inference_started': None, 'final_report' if compare else 'report': report}
        if answer.get('status') != 'ok' or not report.get('history_saved'):
            return self.persist(state, **changes, status='attention',
                                error=answer.get('error_code') or 'researchTask.analysisFailed')
        if compare:
            return self.persist(state, **changes, status='completed')
        if agent_balance_depleted() or used_agent_wrap_up():
            return self.persist(state, **changes, status='completed', outcome='analysis_only')
        proposals = answer.get('experiments') or []
        if not state['request']['validate'] or not proposals:
            return self.persist(state, **changes, status='completed', outcome='analysis_only' if not state['request']['validate'] else 'no_proposal')
        return self.persist(state, **changes, report_id=report['history_id'], proposal=proposals[0], phase='submit')

    def analyze(self, envelope):
        return self.infer(envelope['state'], False)

    def compare(self, envelope):
        return self.infer(envelope['state'], True)

    def submit(self, envelope):
        state = envelope['state']
        self.persist(state, status='running')
        job_id = self.skills.submit(state)
        state['job_id'] = job_id
        try:
            return self.persist(state, phase='wait', status='waiting', events=state['events'] + [
                {'skill': 'strategy.validate_parameters', 'at': time.time(), 'job_id': job_id}])
        except Cancelled:
            self.skills.cancel(state)
            raise

    def wait(self, envelope):
        state = envelope['state']
        job = self.skills.poll(state)
        if not job or job['status'] in ('failed', 'cancelled'):
            return self.persist(state, status='failed', error='researchTask.experimentFailed')
        if job['status'] != 'succeeded':
            return self.persist(state, status='waiting', progress=job.get('progress'))
        result = job.get('result') or {}
        if result.get('kind') != 'backtest_research' or result.get('originalRunId') != state['request']['run_id']:
            return self.persist(state, status='failed', error='researchTask.experimentFailed')
        return self.persist(state, status='running', phase='compare', result=result)
